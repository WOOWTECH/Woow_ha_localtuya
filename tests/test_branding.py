"""The native image response must not turn into a four-hour proxy cache entry."""

import asyncio
from types import SimpleNamespace

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from custom_components.localtuya import branding

_CREATE_TASK = asyncio.create_task
_GET_RUNNING_LOOP = asyncio.get_running_loop


@pytest.fixture(autouse=True)
def real_asyncio(monkeypatch):
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _GET_RUNNING_LOOP)


class NativeBrandView:
    async def get(self, request, domain, image):
        if request.query.get("token") != "fixture-token":
            raise web.HTTPForbidden()
        return web.Response(body=f"{domain}/{image}".encode(), content_type="image/png")


async def test_native_route_keeps_auth_and_bytes_but_disables_own_brand_cache():
    native = NativeBrandView()
    scoped = branding._brand_view_type(NativeBrandView)()
    app = web.Application()

    async def generic(request):
        return await native.get(request, **request.match_info)

    async def own(request):
        return await scoped.get(request, **request.match_info)

    # As in HA, the native dynamic route is registered before our specific one.
    app.router.add_get("/api/brands/integration/{domain}/{image}", generic)
    app.router.add_get(scoped.url, own)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        for image in ("icon.png", "icon@2x.png", "logo.png", "logo@2x.png",
                      "dark_icon.png", "dark_icon@2x.png", "dark_logo.png", "dark_logo@2x.png"):
            path = f"/api/brands/integration/localtuya/{image}"
            async with session.get(server.make_url(path), params={"token": "fixture-token"}) as response:
                assert response.status == 200
                assert await response.read() == f"localtuya/{image}".encode()
                assert "no-store" in response.headers.get("Cache-Control", "")
                assert response.headers["CDN-Cache-Control"] == "no-store"
            async with session.get(server.make_url(path), params={"token": "wrong-token"}) as response:
                assert response.status == 403
        async with session.get(server.make_url("/api/brands/integration/hue/icon.png"), params={"token": "fixture-token"}) as response:
            assert await response.read() == b"hue/icon.png"
            assert "CDN-Cache-Control" not in response.headers


def test_older_ha_without_native_brands_does_not_register_a_view(monkeypatch):
    registered = []
    hass = SimpleNamespace(config=SimpleNamespace(components={"frontend"}),
                           http=SimpleNamespace(register_view=registered.append))
    monkeypatch.setattr(branding, "async_at_started", lambda h, cb: cb(h))
    branding.async_setup_branding(hass)
    assert registered == []
