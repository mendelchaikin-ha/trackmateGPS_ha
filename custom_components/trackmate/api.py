"""TrackmateGPS client – direct HTTP login with FlareSolverr fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import quote

import aiohttp

from .const import BASE_URL, LOGIN_URL, MAP_URL

_LOGGER = logging.getLogger(__name__)

TRACKING_URL = f"{BASE_URL}/en-US/Tracking/GetLatestPositions"
# How long a poll may wait for a push before the connection is
# treated as dead. SignalR answers an idle long poll within ~110 s.
POLL_TIMEOUT = 150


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
        self._lp_base: dict[str, str] | None = None
        self._lp_headers: dict[str, str] = {}
        self._msg_id: str | None = None
        self._groups_token: str | None = None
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
    # One SignalR long-poll connection stays open for as long as the
    # integration runs. The tracking page is downloaded and the connection
    # negotiated only when (re)connecting; after that each poll simply
    # waits for the server to push the next batch of positions.

    @property
    def live(self) -> bool:
        """True while a SignalR connection is open."""
        return self._lp_base is not None

    def reset_live(self) -> None:
        """Forget the current connection (without telling the server)."""
        self._lp_base = None
        self._msg_id = None
        self._groups_token = None

    def _lp_url(self, endpoint: str,
                extra: dict[str, str] | None = None) -> str:
        params = dict(self._lp_base or {})
        if extra:
            params.update(extra)
        return (f"{BASE_URL}/signalr/{endpoint}?"
                + "&".join(f"{k}={quote(str(v))}"
                           for k, v in params.items()))

    async def _abort_live(self) -> None:
        """Tell the server to drop the current connection, best effort."""
        if self._lp_base is None:
            return
        url = self._lp_url("abort")
        self.reset_live()
        if self._http is None or self._http.closed:
            return
        try:
            async with self._http.post(
                url, headers=self._lp_headers,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                _LOGGER.debug("SignalR abort -> %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            _LOGGER.debug("SignalR abort error: %s", e)

    async def disconnect_live(self) -> None:
        """Close the current connection, if any."""
        await self._abort_live()

    def _merge(self, msg: dict) -> bool:
        """Store a SignalR message's state and points. True if new points."""
        if msg.get("C"):
            self._msg_id = msg["C"]
        if msg.get("G"):
            self._groups_token = msg["G"]
        pts = _extract_signalr_points(msg)
        for pt in pts:
            if isinstance(pt, dict):
                self._points[pt.get("IdAsset", 0)] = pt
        return bool(pts)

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
            if self.live:
                _LOGGER.debug("SignalR connection open, %d vehicles",
                              len(self._points))
            return self.vehicles()

    async def _open_live(self, _retried: bool = False) -> None:
        session = await self._ensure_http()
        tracking_page_url = f"{BASE_URL}/en/Tracking"

        # Step 1: visit the tracking page (starts the server session).
        try:
            async with session.get(
                tracking_page_url,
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

        # Step 2: negotiate.
        connection_data = json.dumps([
            {"name": "trackingupdates"},
            {"name": "alertshub"},
            {"name": "taskrouteshub"},
        ])
        self._lp_headers = {
            "User-Agent": self._user_agent,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": tracking_page_url,
        }
        negotiate_url = (
            f"{BASE_URL}/signalr/negotiate?clientProtocol=2.1"
            f"&connectionData={quote(connection_data)}")
        try:
            async with session.get(
                negotiate_url, headers=self._lp_headers,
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

        token = neg.get("ConnectionToken")
        if not token:
            raise TrackmateConnectionError("SignalR gave no token")
        self._lp_base = {
            "transport": "longPolling",
            "clientProtocol": "2.1",
            "connectionToken": token,
            "connectionData": connection_data,
        }

        # Step 3: connect. The answer carries the current position of
        # every vehicle, parked ones included.
        try:
            async with session.get(
                self._lp_url("connect"), headers=self._lp_headers,
                timeout=aiohttp.ClientTimeout(total=30, sock_read=25),
            ) as resp:
                text = await resp.text()
                _LOGGER.debug("LP connect -> %s (%d chars)",
                              resp.status, len(text))
                if resp.status == 200 and text.strip():
                    self._merge(json.loads(text))
        except asyncio.TimeoutError:
            _LOGGER.debug("LP connect timeout")
        except (aiohttp.ClientError, json.JSONDecodeError) as e:
            self.reset_live()
            raise TrackmateConnectionError(
                f"SignalR connect error: {e}") from e

        # Step 4: start.
        try:
            async with session.get(
                self._lp_url("start"), headers=self._lp_headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                await resp.read()
                _LOGGER.debug("LP start -> %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            _LOGGER.debug("LP start error: %s", e)

    async def poll_live(self) -> bool:
        """Wait for the next push from the server.

        Returns True when new positions arrived. Raises
        TrackmateConnectionError when the connection has to be reopened.
        """
        if not self.live:
            raise TrackmateConnectionError("No open SignalR connection")
        session = await self._ensure_http()
        extra: dict[str, str] = {}
        if self._msg_id:
            extra["messageId"] = self._msg_id
        if self._groups_token:
            extra["groupsToken"] = self._groups_token
        try:
            async with session.get(
                self._lp_url("poll", extra), headers=self._lp_headers,
                timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=15, sock_read=POLL_TIMEOUT),
            ) as resp:
                text = await resp.text()
                ct = resp.headers.get("Content-Type", "")
                status = resp.status
        except asyncio.TimeoutError:
            # Nothing pushed for a long time: the connection may be dead.
            self.reset_live()
            raise TrackmateConnectionError("SignalR poll timed out")
        except aiohttp.ClientError as e:
            self.reset_live()
            raise TrackmateConnectionError(f"SignalR poll error: {e}") from e

        if status != 200 or "json" not in ct:
            # Expired connection or session (often an HTML login page).
            self.reset_live()
            if "login" in text[:2000].lower():
                self._logged_in = False
            raise TrackmateConnectionError(
                f"SignalR poll -> {status} ({ct or 'no type'})")
        if not text.strip():
            return False
        try:
            msg = json.loads(text)
        except json.JSONDecodeError as e:
            self.reset_live()
            raise TrackmateConnectionError(
                f"SignalR poll bad JSON: {e}") from e

        new = self._merge(msg)
        if msg.get("T") == 1 or msg.get("D") == 1:
            # Server asks the client to reconnect or disconnect.
            self.reset_live()
            if new:
                return True
            raise TrackmateConnectionError("SignalR asked to reconnect")
        if delay := msg.get("L"):
            await asyncio.sleep(min(float(delay), 30000) / 1000)
        return new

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

def _extract_signalr_points(msg: dict) -> list[dict]:
    """Extract vehicle Points from a SignalR longPoll message.

    The server sends:
      {M: [{H: "trackingUpdates",
            M: "updateBatchPositions",
            A: [[{Points: [pt1, pt2, ...]}, ...]]}]}

    A[0] is a list of batch objects, each with a Points array.
    We flatten all Points into a single list.
    """
    points: list[dict] = []
    for m in msg.get("M", []):
        method = m.get("M", "")
        if "position" not in method.lower() and \
           "batch" not in method.lower() and \
           "send" not in method.lower():
            continue
        for arg in m.get("A", []):
            if isinstance(arg, list):
                # arg = [{Points: [...]}, ...]
                for batch in arg:
                    if isinstance(batch, dict):
                        pts = batch.get("Points", [])
                        if isinstance(pts, list):
                            points.extend(pts)
            elif isinstance(arg, dict):
                pts = arg.get("Points", [])
                if isinstance(pts, list):
                    points.extend(pts)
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
        asset_list = json.loads(m.group(1).replace('\\"', '"'))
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
