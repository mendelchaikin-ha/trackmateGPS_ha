"""TrackmateGPS client – direct HTTP login with FlareSolverr fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from .const import BASE_URL, LOGIN_URL, MAP_URL

_LOGGER = logging.getLogger(__name__)

TRACKING_PAGE_URL = f"{BASE_URL}/en/Tracking"
LATEST_URL = f"{BASE_URL}/en/Tracking/GetLatestPositionsForUser"
HUB_URL = f"{BASE_URL}/signalr/trackingUpdates"
# SignalR's record separator ends every hub frame.
RS = "\x1e"
PING_FRAME = json.dumps({"type": 6}) + RS
# The server pings every 15 s; the client pings back on the same beat.
PING_INTERVAL = 15
# With no message at all for this long the connection counts as dead.
POLL_TIMEOUT = 60
HANDSHAKE_TIMEOUT = 15
POSITION_TARGETS = {"updatepositions", "updatebatchpositions"}


class TrackmateError(Exception):
    """Base error."""

class TrackmateConnectionError(TrackmateError):
    """Cannot reach service."""

class TrackmateAuthError(TrackmateError):
    """Login failed."""


def _parse_html(html: str):
    from bs4 import BeautifulSoup  # noqa: E402
    return BeautifulSoup(html, "html.parser")


class TrackmateClient:
    def __init__(self, fs_url: str, username: str,
                 password: str) -> None:
        self._fs_url = fs_url
        self._username = username
        self._password = password
        self._cookies: dict[str, str] = {}
        self._user_agent: str = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36")
        self._logged_in: bool = False
        self._http: aiohttp.ClientSession | None = None
        self._use_flaresolverr: bool = False
        # Live SignalR connection state
        self._connect_lock = asyncio.Lock()
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._stale_ws: list[aiohttp.ClientWebSocketResponse] = []
        self._ws_buffer: str = ""
        self._last_rx: float = 0.0
        self._last_tx: float = 0.0
        self._points: dict[Any, dict] = {}
        self._assets: dict[str, dict[str, Any]] = {}

    async def _ensure_http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        return self._http

    async def close(self) -> None:
        await self._abort_live()
        if self._http and not self._http.closed:
            await self._http.close()

    # ── Direct HTTP login (fast, no FlareSolverr) ─────────────────────────

    async def _direct_login(self) -> bool:
        """Try logging in with plain aiohttp. Fast path."""
        _LOGGER.info("Trying direct login for %s***",
                     self._username[:3])
        session = await self._ensure_http()
        headers = {"User-Agent": self._user_agent}

        try:
            # 1) GET login page
            async with session.get(
                LOGIN_URL, headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
                allow_redirects=True,
            ) as resp:
                _LOGGER.debug("Direct GET login -> %s", resp.status)
                if resp.status == 403:
                    _LOGGER.info(
                        "Cloudflare blocked direct access, "
                        "will use FlareSolverr")
                    return False
                if resp.status != 200:
                    _LOGGER.debug(
                        "Login page status %s", resp.status)
                    return False
                html = await resp.text()

                # Check for Cloudflare challenge
                if ("cf-browser-verification" in html
                        or "challenge-platform" in html
                        or "Just a moment" in html):
                    _LOGGER.info(
                        "Cloudflare challenge detected, "
                        "will use FlareSolverr")
                    return False

                # Grab cookies from response
                get_cookies = {
                    k: v.value
                    for k, v in resp.cookies.items()
                }

            # 2) Parse form
            soup = _parse_html(html)
            token_el = soup.select_one(
                "input[name='__RequestVerificationToken']")
            token = token_el["value"] if token_el else ""

            uname_field = "Username"
            pwd_field = "Password"
            form = soup.select_one(
                "form[action*='Login'], form#loginForm, "
                "form[method='post']")
            if form:
                for inp in form.select(
                    "input[type='text'], input[type='email']"
                ):
                    if n := inp.get("name"):
                        uname_field = n
                        break
                for inp in form.select("input[type='password']"):
                    if n := inp.get("name"):
                        pwd_field = n
                        break

            _LOGGER.debug("Form: %s / %s, token=%s",
                          uname_field, pwd_field,
                          "yes" if token else "no")

            # 3) POST login
            post_data: dict[str, str] = {
                uname_field: self._username,
                pwd_field: self._password,
            }
            if token:
                post_data["__RequestVerificationToken"] = token

            async with session.post(
                LOGIN_URL,
                data=post_data,
                headers={
                    "User-Agent": self._user_agent,
                    "Referer": LOGIN_URL,
                },
                cookies=get_cookies,
                timeout=aiohttp.ClientTimeout(total=20),
                allow_redirects=True,
            ) as resp2:
                final_url = str(resp2.url).lower()
                _LOGGER.debug("Post-login URL: %s (status %s)",
                              final_url, resp2.status)

                # Collect all cookies
                all_cookies = dict(get_cookies)
                for k, v in resp2.cookies.items():
                    all_cookies[k] = v.value
                # Also get from cookie jar
                for cookie in session.cookie_jar:
                    all_cookies[cookie.key] = cookie.value

                if "account/login" in final_url:
                    html2 = await resp2.text()
                    if ("cf-browser-verification" in html2
                            or "challenge-platform" in html2):
                        _LOGGER.info(
                            "Cloudflare on POST, "
                            "will use FlareSolverr")
                        return False
                    _LOGGER.debug("Still on login page")
                    return False

                self._cookies = all_cookies
                self._logged_in = True
                self._use_flaresolverr = False
                _LOGGER.info(
                    "Direct login OK - %d cookies",
                    len(self._cookies))
                return True

        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            _LOGGER.debug("Direct login failed: %s", e)
            return False

    # ── FlareSolverr login (slow fallback) ────────────────────────────────

    async def _fs_request(self, body: dict,
                          timeout: int = 120) -> dict:
        session = await self._ensure_http()
        try:
            async with session.post(
                self._fs_url, json=body,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise TrackmateConnectionError(
                        f"FlareSolverr {resp.status}: {text[:300]}")
                return await resp.json()
        except TrackmateConnectionError:
            raise
        except aiohttp.ClientConnectorError as e:
            raise TrackmateConnectionError(
                f"Cannot reach FlareSolverr at "
                f"{self._fs_url}") from e
        except aiohttp.ClientError as e:
            raise TrackmateConnectionError(str(e)) from e
        except (TimeoutError, asyncio.CancelledError) as e:
            raise TrackmateConnectionError(
                f"Timeout connecting to FlareSolverr") from e
        except Exception as e:
            _LOGGER.exception("FlareSolverr error")
            raise TrackmateConnectionError(str(e)) from e

    async def _flaresolverr_login(self) -> bool:
        _LOGGER.info("FlareSolverr login for %s***",
                     self._username[:3])

        # GET login page
        resp = await self._fs_request({
            "cmd": "request.get",
            "url": LOGIN_URL,
            "maxTimeout": 60000,
        })
        if resp.get("status") != "ok":
            raise TrackmateConnectionError(
                resp.get("message", "FS GET failed"))

        sol = resp["solution"]
        html = sol.get("response", "")
        self._user_agent = sol.get("userAgent", self._user_agent)
        get_cookies = sol.get("cookies", [])

        soup = _parse_html(html)
        token_el = soup.select_one(
            "input[name='__RequestVerificationToken']")
        token = token_el["value"] if token_el else ""

        uname_field = "Username"
        pwd_field = "Password"
        form = soup.select_one(
            "form[action*='Login'], form#loginForm, "
            "form[method='post']")
        if form:
            for inp in form.select(
                "input[type='text'], input[type='email']"
            ):
                if n := inp.get("name"):
                    uname_field = n
                    break
            for inp in form.select("input[type='password']"):
                if n := inp.get("name"):
                    pwd_field = n
                    break

        # POST login
        parts = []
        if token:
            parts.append(
                f"__RequestVerificationToken={quote(token)}")
        parts.append(
            f"{quote(uname_field)}={quote(self._username)}")
        parts.append(
            f"{quote(pwd_field)}={quote(self._password)}")

        resp2 = await self._fs_request({
            "cmd": "request.post",
            "url": LOGIN_URL,
            "postData": "&".join(parts),
            "cookies": get_cookies,
            "maxTimeout": 60000,
        })
        if resp2.get("status") != "ok":
            raise TrackmateAuthError(
                resp2.get("message", "FS POST failed"))

        sol2 = resp2["solution"]
        final_url = sol2.get("url", "").lower()

        if "account/login" in final_url:
            raise TrackmateAuthError("Invalid credentials")

        self._cookies = {
            c["name"]: c["value"]
            for c in sol2.get("cookies", [])
        }
        self._logged_in = True
        self._use_flaresolverr = True
        _LOGGER.info("FlareSolverr login OK - %d cookies",
                     len(self._cookies))
        return True

    # ── Login (tries direct first) ────────────────────────────────────────

    async def login(self) -> bool:
        _LOGGER.info("Logging into TrackmateGPS for %s***",
                     self._username[:3])
        try:
            if await self._direct_login():
                return True
            _LOGGER.info("Direct login failed, trying FlareSolverr")
            return await self._flaresolverr_login()
        except (TrackmateConnectionError, TrackmateAuthError):
            self._logged_in = False
            raise
        except Exception as e:
            self._logged_in = False
            raise TrackmateError(f"Login error: {e}") from e

    @property
    def logged_in(self) -> bool:
        return self._logged_in

    # ── Live SignalR connection ───────────────────────────────────────────
    #
    # TrackMate's site runs ASP.NET Core SignalR (since Dec 17, 2026).
    # One WebSocket to the trackingUpdates hub stays open for as long as
    # the integration runs. When it opens, the latest position of every
    # vehicle is read once over HTTP, because the hub only pushes changes.
    # The server pings every 15 s; the client pings back on the same beat.

    @property
    def live(self) -> bool:
        """True while a hub connection is open."""
        return self._ws is not None and not self._ws.closed

    def reset_live(self) -> None:
        """Forget the current connection; it is closed on the next connect."""
        if self._ws is not None:
            self._stale_ws.append(self._ws)
        self._ws = None
        self._ws_buffer = ""

    async def _close_stale(self) -> None:
        while self._stale_ws:
            ws = self._stale_ws.pop()
            if ws.closed:
                continue
            try:
                await asyncio.wait_for(ws.close(), 5)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                _LOGGER.debug("Hub close error: %s", e)

    async def _abort_live(self) -> None:
        """Close the current connection, best effort."""
        self.reset_live()
        await self._close_stale()

    async def disconnect_live(self) -> None:
        """Close the current connection, if any."""
        await self._abort_live()

    def _store_points(self, pts: list[dict]) -> bool:
        stored = False
        for pt in pts:
            if isinstance(pt, dict):
                self._points[pt.get("IdAsset", 0)] = pt
                stored = True
        return stored

    def vehicles(self) -> dict[str, dict[str, Any]]:
        """Every vehicle on the account, with its latest known position.

        Vehicles the server has not sent a position for yet (parked buses
        overnight) are listed without coordinates, so their trackers keep
        their last known spot instead of going unavailable.
        """
        found = _parse_motus({"Points": list(self._points.values())})
        for vid, asset in self._assets.items():
            if vid not in found:
                found[vid] = {
                    "id": vid,
                    "asset_id": asset["asset_id"],
                    "name": asset["name"],
                    "latitude": None,
                    "longitude": None,
                    "speed": None,
                    "heading": None,
                    "last_update": None,
                    "source": "vehicle_list",
                }
        return found

    async def connect_live(self) -> dict[str, dict[str, Any]]:
        """Open a fresh connection and return the current vehicles."""
        async with self._connect_lock:
            await self._abort_live()
            if not self._logged_in:
                await self.login()
            await self._open_live()
            _LOGGER.debug("Hub connection open, %d vehicles",
                          len(self._points))
            return self.vehicles()

    def _xhr_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self._user_agent,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": BASE_URL,
            "Referer": TRACKING_PAGE_URL,
        }

    async def fetch_latest(self) -> bool:
        """Read every vehicle's latest position over HTTP.

        Returns True when positions came back. Raises TrackmateAuthError
        style session loss as TrackmateConnectionError with the login flag
        cleared, so the caller logs in again.
        """
        session = await self._ensure_http()
        try:
            async with session.post(
                LATEST_URL, headers=self._xhr_headers(), data=b"",
                timeout=aiohttp.ClientTimeout(total=20),
                allow_redirects=True,
            ) as resp:
                text = await resp.text()
                status = resp.status
                final_url = str(resp.url).lower()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise TrackmateConnectionError(
                f"Latest positions error: {e}") from e
        if "login" in final_url or (
                "login" in text[:2000].lower()
                and not text.lstrip().startswith("{")):
            self._logged_in = False
            raise TrackmateConnectionError("Session expired")
        if status != 200:
            raise TrackmateConnectionError(
                f"Latest positions -> {status}")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise TrackmateConnectionError(
                f"Latest positions bad JSON: {e}") from e
        if not isinstance(data, dict) or data.get("ErrorCode") != 200:
            code = data.get("ErrorCode") if isinstance(data, dict) else None
            raise TrackmateConnectionError(
                f"Latest positions error code {code}")
        motus = data.get("MotusObject")
        return self._store_points(_points_from_motus(motus))

    async def _open_live(self, _retried: bool = False) -> None:
        session = await self._ensure_http()

        # Step 1: visit the tracking page (starts the server session and
        # lists the account's vehicles).
        try:
            async with session.get(
                TRACKING_PAGE_URL,
                headers={"User-Agent": self._user_agent},
                timeout=aiohttp.ClientTimeout(total=20),
                allow_redirects=True,
            ) as resp:
                page_html = await resp.text()
                final_url = str(resp.url).lower()
                _LOGGER.debug("Tracking page -> %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise TrackmateConnectionError(
                f"Tracking page error: {e}") from e

        if "login" in final_url:
            if _retried:
                raise TrackmateAuthError("Session lost after re-login")
            _LOGGER.info("Trackmate session expired, logging in again")
            self._logged_in = False
            await self.login()
            await self._open_live(_retried=True)
            return

        assets = _parse_asset_list(page_html)
        if assets:
            self._assets = assets
        del page_html

        # Step 2: the latest position of every vehicle, parked ones too.
        try:
            await self.fetch_latest()
        except TrackmateConnectionError as e:
            if not self._logged_in:
                raise
            _LOGGER.debug("Latest positions unavailable: %s", e)

        # Step 3: negotiate with the hub.
        try:
            async with session.post(
                f"{HUB_URL}/negotiate?negotiateVersion=1",
                headers=self._xhr_headers(), data=b"",
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200 or \
                        "json" not in resp.headers.get("Content-Type", ""):
                    raise TrackmateConnectionError(
                        f"SignalR negotiate failed ({resp.status})")
                neg = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError,
                json.JSONDecodeError) as e:
            raise TrackmateConnectionError(
                f"SignalR negotiate error: {e}") from e

        if neg.get("error"):
            raise TrackmateConnectionError(
                f"SignalR negotiate refused: {neg['error']}")
        token = neg.get("connectionToken") or neg.get("connectionId")
        if not token:
            raise TrackmateConnectionError("SignalR gave no token")
        transports = {t.get("transport")
                      for t in neg.get("availableTransports") or []
                      if isinstance(t, dict)}
        if transports and "WebSockets" not in transports:
            raise TrackmateConnectionError(
                "SignalR offers no WebSocket transport")

        # Step 4: open the WebSocket and complete the handshake.
        ws_url = (HUB_URL.replace("https://", "wss://", 1)
                  + f"?id={quote(token, safe='')}")
        try:
            ws = await session.ws_connect(
                ws_url,
                headers={"User-Agent": self._user_agent,
                         "Origin": BASE_URL},
                timeout=aiohttp.ClientWSTimeout(ws_close=5),
                autoping=True,
                max_msg_size=0,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise TrackmateConnectionError(
                f"SignalR WebSocket error: {e}") from e

        self._ws = ws
        self._ws_buffer = ""
        try:
            await ws.send_str(json.dumps(
                {"protocol": "json", "version": 1}) + RS)
            frames = await self._read_frames(HANDSHAKE_TIMEOUT)
        except TrackmateConnectionError:
            self.reset_live()
            await self._close_stale()
            raise
        if not frames:
            self.reset_live()
            await self._close_stale()
            raise TrackmateConnectionError("SignalR handshake timed out")
        hs = frames.pop(0)
        if hs.get("error"):
            self.reset_live()
            await self._close_stale()
            raise TrackmateConnectionError(
                f"SignalR handshake refused: {hs['error']}")
        now = time.monotonic()
        self._last_rx = now
        self._last_tx = now
        # Anything that arrived with the handshake answer.
        self._handle_frames(frames)

    async def _read_frames(self, timeout: float) -> list[dict]:
        """Wait up to `timeout` s for one WebSocket message.

        Returns the hub frames it held (empty on timeout). Raises
        TrackmateConnectionError when the socket closed.
        """
        ws = self._ws
        if ws is None:
            raise TrackmateConnectionError("No open SignalR connection")
        try:
            msg = await ws.receive(timeout=timeout)
        except asyncio.TimeoutError:
            return []
        except (aiohttp.ClientError, OSError) as e:
            self.reset_live()
            raise TrackmateConnectionError(
                f"SignalR receive error: {e}") from e
        if msg.type == aiohttp.WSMsgType.TEXT:
            self._last_rx = time.monotonic()
            self._ws_buffer += msg.data
            *done, self._ws_buffer = self._ws_buffer.split(RS)
            frames: list[dict] = []
            for part in done:
                if not part.strip():
                    continue
                try:
                    frame = json.loads(part)
                except json.JSONDecodeError:
                    _LOGGER.debug("SignalR bad frame: %.80s", part)
                    continue
                if isinstance(frame, dict):
                    frames.append(frame)
            return frames
        if msg.type == aiohttp.WSMsgType.BINARY:
            self._last_rx = time.monotonic()
            return []
        # CLOSE, CLOSING, CLOSED or ERROR
        self.reset_live()
        raise TrackmateConnectionError(
            f"SignalR connection closed ({msg.type.name}"
            f"{': ' + str(msg.extra) if msg.extra else ''})")

    def _handle_frames(self, frames: list[dict]) -> bool:
        """Apply hub frames. True if new positions arrived."""
        new = False
        for frame in frames:
            kind = frame.get("type")
            if kind == 1:
                if str(frame.get("target", "")).lower() in POSITION_TARGETS:
                    pts = _points_from_motus(frame.get("arguments"))
                    new = self._store_points(pts) or new
            elif kind == 7:
                self.reset_live()
                reason = frame.get("error") or "no reason given"
                if new:
                    return True
                raise TrackmateConnectionError(
                    f"SignalR server closed the connection: {reason}")
        return new

    async def poll_live(self) -> bool:
        """Wait up to one ping interval for the next push.

        Returns True when new positions arrived. Raises
        TrackmateConnectionError when the connection has to be reopened.
        """
        if not self.live:
            raise TrackmateConnectionError("No open SignalR connection")
        now = time.monotonic()
        if now - self._last_rx > POLL_TIMEOUT:
            self.reset_live()
            raise TrackmateConnectionError(
                f"Nothing from SignalR for {POLL_TIMEOUT} s")
        if now - self._last_tx >= PING_INTERVAL:
            try:
                await self._ws.send_str(PING_FRAME)
            except (aiohttp.ClientError, ConnectionError, OSError) as e:
                self.reset_live()
                raise TrackmateConnectionError(
                    f"SignalR ping failed: {e}") from e
            self._last_tx = time.monotonic()
        wait = max(1.0, PING_INTERVAL - (time.monotonic() - self._last_tx))
        frames = await self._read_frames(wait)
        return self._handle_frames(frames)

    async def get_vehicles(self) -> dict[str, dict[str, Any]]:
        """One-off fetch: reuse the open connection when there is one."""
        if self.live and self._points:
            return self.vehicles()
        vehicles = await self.connect_live()
        if not vehicles:
            _LOGGER.warning("No vehicles found for %s***",
                            self._username[:3])
        return vehicles

    # ── Validate (config flow) ────────────────────────────────────────────

    async def validate(self) -> bool:
        """Check FlareSolverr is reachable."""
        result = await self._fs_request(
            {"cmd": "sessions.list"}, timeout=10)
        if result.get("status") != "ok":
            raise TrackmateConnectionError(
                "FlareSolverr not responding")
        return True


# ══════════════════════════════════════════════════════════════════════════

def _points_from_motus(value: Any) -> list[dict]:
    """Collect vehicle Points from hub arguments or a MotusObject list.

    The hub sends updatePositions with one MotusObject ({Points: [...]})
    and updateBatchPositions with a list of them. GetLatestPositionsForUser
    answers with a list of MotusObjects too.
    """
    points: list[dict] = []
    if isinstance(value, dict):
        pts = value.get("Points")
        if isinstance(pts, list):
            points.extend(p for p in pts if isinstance(p, dict))
    elif isinstance(value, list):
        for item in value:
            points.extend(_points_from_motus(item))
    return points


def _slug(text: str) -> str:
    t = re.sub(r"[^\w\s-]", "", (text or "").lower().strip())
    return re.sub(r"[\s_-]+", "_", t).strip("_") or "unknown"


def _parse_asset_list(page_html: str) -> dict[str, dict[str, Any]]:
    """Read the account's vehicle list from the tracking page."""
    m = re.search(r'var\s+allUserVehicles\s*=\s*"(\[.+?\])"\s*;',
                  page_html or "", re.DOTALL)
    if not m:
        return {}
    try:
        # The list sits inside a JavaScript string, with its quotes escaped
        # as \" on the old page and as \u0022 since TrackMate's Dec 2026
        # update. Reading it as a JSON string undoes either escape.
        asset_list = json.loads(json.loads(f'"{m.group(1)}"'))
    except json.JSONDecodeError as e:
        _LOGGER.debug("Vehicle list parse failed: %s", e)
        return {}
    assets: dict[str, dict[str, Any]] = {}
    for asset in asset_list:
        if not isinstance(asset, dict):
            continue
        aid = asset.get("Id", 0)
        vid = _slug(str(aid))
        assets[vid] = {"asset_id": aid,
                       "name": str(asset.get("AssetName") or f"Vehicle {aid}")}
    return assets


def _parse_motus(data: dict) -> dict[str, dict[str, Any]]:
    """Parse MotusObject.Points into vehicle dict."""
    vehicles: dict[str, dict[str, Any]] = {}

    motus = data.get("MotusObject") or data
    points = motus.get("Points", [])

    if not points and isinstance(data, list):
        points = data

    if not points:
        _LOGGER.debug("No Points found. Keys: %s",
                       list(data.keys())[:15])
        return vehicles

    _LOGGER.debug("Parsing %d vehicle points", len(points))

    for pt in points:
        if not isinstance(pt, dict):
            continue

        lat = pt.get("Latitude")
        lng = pt.get("Longitude")
        if lat is None or lng is None:
            continue
        try:
            la, lo = float(lat), float(lng)
        except (ValueError, TypeError):
            continue
        if not (-90 <= la <= 90 and -180 <= lo <= 180):
            continue

        asset_id = pt.get("IdAsset", 0)
        name = (pt.get("VehicleDescription")
                or pt.get("Id")
                or f"Vehicle {asset_id}")
        vid = _slug(str(asset_id) or str(name))

        vehicles[vid] = {
            "id": vid,
            "asset_id": asset_id,
            "name": str(name),
            "latitude": la,
            "longitude": lo,
            "speed": pt.get("Speed"),
            "heading": pt.get("Direction"),
            "last_update": (pt.get("DateTimeRecord")
                            or pt.get("DeviceDateTime")),
            "imei": pt.get("Imei"),
            "main_power": pt.get("MainPower"),
            "odometer": pt.get("OdoMeter"),
            "satellites": pt.get("SatelittesCount"),
            "status_id": pt.get("StatusId"),
            "icon": pt.get("IconImage"),
            "info_html": pt.get("InfoHTML"),
            "idle_start": pt.get("IdleStart") or None,
            "stop_time": pt.get("StopTime") or None,
            "recent_movement": pt.get("RecentMovement"),
            "battery_level": pt.get("BatteryLevelPercent"),
            "battery_charging": pt.get("BatteryCharging"),
            "altitude": pt.get("Altitude"),
            "css_class": pt.get("CssClasses"),
            "source": "signalr",
        }

        _LOGGER.debug("  Vehicle: %s at %.5f,%.5f spd=%s",
                       name, la, lo, pt.get("Speed"))

    return vehicles
