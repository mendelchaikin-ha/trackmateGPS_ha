"""Live connection against a fake ASP.NET Core SignalR hub.

All coordinates here are made up.
"""

from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.trackmate import api
from custom_components.trackmate.api import (
    TrackmateClient,
    TrackmateConnectionError,
)



RS = "\x1e"
PAGE = ('<script>var allUserVehicles = "[{\\u0022Id\\u0022:11,'
        '\\u0022AssetName\\u0022:\\u0022Bus A\\u0022},{\\u0022Id\\u0022:22,'
        '\\u0022AssetName\\u0022:\\u0022Bus B\\u0022}]";</script>')


def _pt(aid, lat, lng, speed=0, when="12/18/26 09:00 AM"):
    return {"IdAsset": aid, "Latitude": lat, "Longitude": lng,
            "Speed": speed, "Direction": 90, "DateTimeRecord": when,
            "VehicleDescription": f"Bus {aid}"}


class FakeSite:
    def __init__(self):
        self.pushes: list[str] = []
        self.received: list[dict] = []
        self.latest_login = False
        self.handshake_error = None
        self.app = web.Application()
        self.app.router.add_get("/en/Tracking", self.page)
        self.app.router.add_post(
            "/en/Tracking/GetLatestPositionsForUser", self.latest)
        self.app.router.add_post(
            "/signalr/trackingUpdates/negotiate", self.negotiate)
        self.app.router.add_get("/signalr/trackingUpdates", self.hub)
        self.ws = None

    async def page(self, request):
        return web.Response(text=PAGE, content_type="text/html")

    async def latest(self, request):
        if self.latest_login:
            return web.Response(text="<html>Login</html>",
                                content_type="text/html")
        return web.json_response({"ErrorCode": 200, "MotusObject": [
            {"Points": [_pt(11, 10.0, 20.0)]},
            {"Points": [_pt(22, 11.0, 21.0)]},
        ]})

    async def negotiate(self, request):
        assert request.query.get("negotiateVersion") == "1"
        return web.json_response({
            "negotiateVersion": 1, "connectionId": "c1",
            "connectionToken": "tok/1+",
            "availableTransports": [
                {"transport": "WebSockets",
                 "transferFormats": ["Text", "Binary"]}]})

    async def hub(self, request):
        assert request.query.get("id") == "tok/1+"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws = ws
        msg = await ws.receive()
        hs = json.loads(msg.data.rstrip(RS))
        assert hs == {"protocol": "json", "version": 1}
        if self.handshake_error:
            await ws.send_str(json.dumps({"error": self.handshake_error}) + RS)
            await ws.close()
            return ws
        await ws.send_str("{}" + RS)
        for p in self.pushes:
            await ws.send_str(p)
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                for part in msg.data.split(RS):
                    if part:
                        self.received.append(json.loads(part))
        return ws


@pytest.fixture
async def site(monkeypatch, socket_enabled):
    fake = FakeSite()
    server = TestServer(fake.app)
    await server.start_server()
    base = str(server.make_url("")).rstrip("/")
    monkeypatch.setattr(api, "BASE_URL", base)
    monkeypatch.setattr(api, "TRACKING_PAGE_URL", f"{base}/en/Tracking")
    monkeypatch.setattr(
        api, "LATEST_URL", f"{base}/en/Tracking/GetLatestPositionsForUser")
    monkeypatch.setattr(api, "HUB_URL", f"{base}/signalr/trackingUpdates")
    yield fake
    await server.close()


@pytest.fixture
async def client():
    c = TrackmateClient("http://fs", "user", "pw")
    c._logged_in = True
    yield c
    await c.close()


def _invoke(target, *args):
    return json.dumps({"type": 1, "target": target,
                       "arguments": list(args)}) + RS


async def test_connect_reads_vehicles_and_latest(site, client):
    vehicles = await client.connect_live()
    assert client.live
    assert set(vehicles) == {"11", "22"}
    assert vehicles["11"]["latitude"] == 10.0
    assert vehicles["22"]["name"] == "Bus 22"


async def test_update_positions_push(site, client):
    site.pushes = [_invoke("updatePositions",
                           {"Points": [_pt(11, 12.5, 22.5, speed=18)]})]
    await client.connect_live()
    new = await client.poll_live()
    assert new is True
    v = client.vehicles()["11"]
    assert (v["latitude"], v["speed"]) == (12.5, 18)


async def test_batch_push_split_over_messages(site, client):
    frame = _invoke("updateBatchPositions", [
        {"Points": [_pt(11, 1.0, 2.0)]}, {"Points": [_pt(22, 3.0, 4.0)]}])
    # A frame split across two WebSocket messages, plus a ping.
    site.pushes = [json.dumps({"type": 6}) + RS + frame[:20], frame[20:]]
    await client.connect_live()
    assert await client.poll_live() is False  # ping + half a frame
    assert await client.poll_live() is True
    v = client.vehicles()
    assert v["11"]["latitude"] == 1.0 and v["22"]["latitude"] == 3.0


async def test_other_targets_ignored(site, client):
    site.pushes = [_invoke("refreshConnectionCounter"),
                   _invoke("alertNotification", {"Points": [_pt(11, 5, 5)]})]
    await client.connect_live()
    assert await client.poll_live() is False
    assert client.vehicles()["11"]["latitude"] == 10.0


async def test_server_close_frame(site, client):
    site.pushes = [json.dumps({"type": 7, "error": "bye"}) + RS]
    await client.connect_live()
    with pytest.raises(TrackmateConnectionError, match="bye"):
        await client.poll_live()
    assert not client.live


async def test_socket_closed(site, client):
    await client.connect_live()
    await site.ws.close()
    with pytest.raises(TrackmateConnectionError):
        for _ in range(3):
            await client.poll_live()
    assert not client.live


async def test_pings_and_dead_connection(site, client, monkeypatch):
    monkeypatch.setattr(api, "PING_INTERVAL", 0.2)
    await client.connect_live()
    client._last_tx -= 1
    assert await client.poll_live() is False
    await asyncio.sleep(0.1)
    assert {"type": 6} in site.received
    monkeypatch.setattr(api, "POLL_TIMEOUT", 0.5)
    client._last_rx -= 1
    with pytest.raises(TrackmateConnectionError, match="Nothing from"):
        await client.poll_live()


async def test_handshake_refused(site, client):
    site.handshake_error = "nope"
    with pytest.raises(TrackmateConnectionError, match="nope"):
        await client.connect_live()
    assert not client.live


async def test_latest_session_expired(site, client):
    site.latest_login = True
    with pytest.raises(TrackmateConnectionError, match="expired"):
        await client.fetch_latest()
    assert client.logged_in is False


async def test_reconnect_closes_old_socket(site, client):
    await client.connect_live()
    first = client._ws
    client.reset_live()
    await client.connect_live()
    assert first.closed and client.live


NEW_PAGE = ('<script>var allUserVehicles = "[{\\u0022Id\\u0022:11,'
            '\\u0022AssetName\\u0022:\\u0022Bus A \\ud83d\\ude8c\\u0022},'
            '{\\u0022Id\\u0022:22,\\u0022AssetName\\u0022:'
            '\\u0022Bus B\\u0022}]";</script>')


@pytest.mark.parametrize("page", [NEW_PAGE, NEW_PAGE.replace(
    "\\u0022", '\\"')], ids=["unicode-escaped", "backslash-escaped"])
def test_vehicle_list_reads_both_page_formats(page):
    """TrackMate's Dec 2026 page escapes quotes as \\u0022, not \\"."""
    assets = api._parse_asset_list(page)
    assert set(assets) == {"11", "22"}
    assert assets["22"]["name"] == "Bus B"
    assert assets["11"]["asset_id"] == 11
