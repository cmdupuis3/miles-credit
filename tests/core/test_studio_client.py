"""``StudioClient`` (core/studio.py) and ``StudioDelegateTransport``: one ``StudioEndpoint`` finds the studio and
calls it, and each maps the studio's answers to its own errors."""

from __future__ import annotations

import os

import httpx2
import pytest

from credit_mcp.core.delegate import StudioDelegateTransport, StudioEndpoint, write_studio_info
from credit_mcp.core.settings import HostProfile, ensure_token
from credit_mcp.core.studio import StudioClient
from credit_mcp.core.transport import TransportError
from credit_mcp.service_api import ServiceError

pytestmark = pytest.mark.anyio

URL = "http://127.0.0.1:8765"


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


def factory(handler, seen: list | None = None):
    def make(timeout: float) -> httpx2.AsyncClient:
        if seen is not None:
            seen.append(timeout)
        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), timeout=timeout)

    return make


def up(home) -> str:
    """A live studio: studio.json naming this (live) process, and a token."""
    token = ensure_token(home)
    write_studio_info(home, URL + "/", pid=os.getpid())
    return token


async def test_no_studio_is_needs_studio_without_a_request(home):
    calls = []
    client = StudioClient(StudioEndpoint(home, factory(lambda r: calls.append(r))))
    with pytest.raises(ServiceError) as e:
        await client.get_approval("appr-1")
    assert e.value.code == "needs_studio" and "isn't running" in e.value.message and "credit-studio" in e.value.fix
    write_studio_info(home, URL, pid=os.getpid())  # studio.json but no token: still nobody to ask
    with pytest.raises(ServiceError) as e:
        await client.list_approvals()
    assert e.value.code == "needs_studio" and not calls
    ctx = await client.studio_context()  # these two don't raise without a studio
    assert not ctx.studio and not ctx.gui_open
    assert (await client.record_activity("agent", "tool", "x")) == {"id": None, "unseen": 0, "latest_user": 0,
                                                                    "latest_text": None}  # fmt: skip


async def test_requests_carry_the_token_and_studio_errors_keep_their_code(home):
    token = up(home)
    seen, timeouts = [], []

    def handler(r: httpx2.Request) -> httpx2.Response:
        seen.append(r)
        if r.url.path == "/api/approvals/appr-1":
            return httpx2.Response(404, json={"error": {"code": "not_found", "message": "Unknown approval 'appr-1'",
                                                        "fix": "f", "data": {"x": 1}}})  # fmt: skip
        if r.url.path in ("/api/studio/guide", "/api/studio/context"):
            return httpx2.Response(500, text="boom")
        if r.url.path == "/api/studio/show":
            return httpx2.Response(200, json={"shown": True, "gui_open": False})
        return httpx2.Response(200, json=[{"approval_id": "appr-2"}])

    client = StudioClient(StudioEndpoint(home, factory(handler, timeouts)))
    assert await client.list_approvals(["pending", "running"]) == [{"approval_id": "appr-2"}]
    assert seen[-1].method == "GET" and str(seen[-1].url) == URL + "/api/approvals?states=pending,running"
    assert seen[-1].headers["Authorization"] == f"Bearer {token}"
    with pytest.raises(ServiceError) as e:
        await client.get_approval("appr-1")
    assert (e.value.code, e.value.message, e.value.fix, e.value.data) == ("not_found", "Unknown approval 'appr-1'",
                                                                          "f", {"x": 1})  # fmt: skip
    with pytest.raises(ServiceError) as e:  # not the studio's error shape
        await client.get_guide()
    assert e.value.code == "internal" and e.value.message == "HTTP 500"
    with pytest.raises(ServiceError) as e:  # studio_context only swallows "no studio"
        await client.studio_context()
    assert e.value.code == "internal"
    assert (await client.show_in_studio(run_id="r", note="n"))["shown"]
    assert seen[-1].method == "POST" and timeouts[-1] == 10


async def test_a_studio_that_does_not_answer(home):
    up(home)

    def handler(r: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=r)

    client = StudioClient(StudioEndpoint(home, factory(handler)))
    with pytest.raises(ServiceError) as e:
        await client.request_approval("start_run", {"plan_id": "p"})
    assert e.value.code == "needs_studio" and e.value.message == "CREDIT Studio did not answer (ConnectError)."
    assert (await client.record_activity("agent", "tool", "x"))["id"] is None
    assert not (await client.studio_context()).studio


async def test_only_the_studio_browser_decides(home):
    client = StudioClient(StudioEndpoint(home))
    with pytest.raises(ServiceError) as e:
        await client.decide_approval("appr-1", True)
    assert (e.value.code, e.value.message) == ("approval_required", "Only CREDIT Studio's browser tab can approve.")
    for call in (client.set_focus({}), client.pop_guide("g-1")):
        with pytest.raises(ServiceError) as e:
            await call
        assert e.value.code == "unsupported"


async def test_the_delegate_transport_uses_the_same_endpoint(home):
    prof = HostProfile(name="casper", transport="inproc", ssh="u@casper")
    seen = []

    def handler(r: httpx2.Request) -> httpx2.Response:
        seen.append(r)
        if r.url.path == "/api/remote/casper":
            return httpx2.Response(200, json={"ok": True, "result": {}})
        raise httpx2.ReadTimeout("slow", request=r)

    t = StudioDelegateTransport(prof, home, client_factory=factory(handler))
    assert (await t.status()).state == "needs_login"  # no studio: no request
    with pytest.raises(TransportError) as e:
        await t.call("hello", {})
    assert e.value.kind == "needs_login" and not seen
    token = up(home)
    assert await t.call("hello", {}) == {"ok": True, "result": {}}
    assert seen[-1].headers["Authorization"] == f"Bearer {token}" and str(seen[-1].url) == URL + "/api/remote/casper"
    assert (await t.status()).detail.endswith("(CREDIT Studio did not answer)")
