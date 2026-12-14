"""The Codex client version the gateway presents: auto-detected from the newest release, pinned by environment, never below the floor, never blocking."""
import asyncio
import time

import httpx
import pytest

from app.accounts import catalog, codex_adapter, codex_version as cv


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.delenv("SG_CODEX_CLIENT_VERSION", raising=False)
    monkeypatch.setenv("SG_CODEX_VERSION_CHECK", "on")
    cv._state.update(value=cv.FLOOR, checked=0.0, ok=False, task=None)
    yield
    cv._state.update(value=cv.FLOOR, checked=0.0, ok=False, task=None)


def test_parse_tag():
    assert cv.parse_tag("rust-v0.177.4") == "0.177.4" and cv.parse_tag("v1.2.3") == "1.2.3" and cv.parse_tag("0.9.10") == "0.9.10"
    assert cv.parse_tag("rust-v0.178.0-alpha.5") is None and cv.parse_tag("") is None and cv.parse_tag("latest") is None


def test_fetch_reads_the_latest_release_and_ignores_prereleases(monkeypatch):
    seen = {}

    def handler(request: httpx.Request):
        seen["ua"], seen["auth"], seen["url"] = request.headers["user-agent"], request.headers.get("authorization"), str(request.url)
        return httpx.Response(200, json=seen.get("body", {"tag_name": "rust-v0.180.2", "prerelease": False}))
    real = httpx.AsyncClient
    monkeypatch.setattr(cv.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert asyncio.run(cv._fetch()) == "0.180.2"
    assert seen["ua"] == "SmartGateway" and seen["auth"] is None and seen["url"].startswith("https://api.github.com/repos/openai/codex/")   # nothing about the user is sent
    seen["body"] = {"tag_name": "rust-v0.181.0", "prerelease": True}
    assert asyncio.run(cv._fetch()) is None


def test_refresh_adopts_a_newer_version_and_caches_it(monkeypatch):
    calls = []

    async def fake():
        calls.append(1)
        return "0.190.1"
    monkeypatch.setattr(cv, "_fetch", fake)
    assert asyncio.run(cv.refresh()) == "0.190.1" and cv.current() == "0.190.1"
    asyncio.run(cv.refresh())
    assert len(calls) == 1                                        # cached: no second lookup within the TTL
    asyncio.run(cv.refresh(force=True))
    assert len(calls) == 2


def test_never_goes_below_the_floor_and_survives_failures(monkeypatch):
    async def older():
        return "0.100.0"
    monkeypatch.setattr(cv, "_fetch", older)
    assert asyncio.run(cv.refresh(force=True)) == cv.FLOOR

    async def boom():
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(cv, "_fetch", boom)
    cv._state["value"] = "0.185.0"
    assert asyncio.run(cv.refresh(force=True)) == "0.185.0"        # keeps the last good value when offline
    assert cv._state["ok"] is False and time.time() - cv._state["checked"] < 5   # and retries sooner than a full TTL (RETRY)

    async def nothing():
        return None
    monkeypatch.setattr(cv, "_fetch", nothing)
    assert asyncio.run(cv.refresh(force=True)) == "0.185.0"


def test_env_pins_the_version_and_can_switch_the_lookup_off(monkeypatch):
    async def fake():
        raise AssertionError("must not look up")
    monkeypatch.setattr(cv, "_fetch", fake)
    monkeypatch.setenv("SG_CODEX_CLIENT_VERSION", "0.150.0")
    assert cv.current() == "0.150.0" and asyncio.run(cv.refresh(force=True)) == "0.150.0" and cv.user_agent(" (x)") == "codex_cli_rs/0.150.0 (x)"
    monkeypatch.setenv("SG_CODEX_CLIENT_VERSION", "not-a-version")   # junk is ignored
    monkeypatch.setenv("SG_CODEX_VERSION_CHECK", "off")
    assert cv.pinned() is None and asyncio.run(cv.refresh(force=True)) == cv.FLOOR


def test_current_never_blocks_and_schedules_one_background_refresh(monkeypatch):
    calls = []

    async def fake():
        calls.append(1)
        return "0.200.0"
    monkeypatch.setattr(cv, "_fetch", fake)

    async def run():
        first = cv.current()                       # stale: returns the cached value at once ...
        cv.current()                               # ... and does not start a second refresh while one is running
        await asyncio.sleep(0.05)
        return first, cv.current()
    first, later = asyncio.run(run())
    assert first == cv.FLOOR and later == "0.200.0" and len(calls) == 1
    assert cv.current() == "0.200.0"               # outside an event loop it simply answers (no crash)


# ---- the model list uses it
def _fake_backend(monkeypatch, rows_by_version):
    from app import proxy
    from app.accounts import tokens
    seen = []

    async def fresh_access(endpoint_id, force=False):
        return "tok", "acct"

    def handler(request: httpx.Request):
        ver = request.url.params["client_version"]
        seen.append((ver, request.headers["user-agent"]))
        return httpx.Response(200, json={"models": rows_by_version(ver)})
    monkeypatch.setattr(tokens, "fresh_access", fresh_access)
    monkeypatch.setattr(proxy, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return seen


def test_discovery_reports_the_detected_version_and_lists_what_the_backend_returns(monkeypatch):
    async def latest():
        return "0.190.0"
    monkeypatch.setattr(cv, "_fetch", latest)
    rows = lambda ver: ([{"slug": "gpt-6-sol", "visibility": "list", "context_window": 500000}, {"slug": "gpt-9", "visibility": "list"}, {"slug": "secret", "visibility": "hide"}]  # noqa: E731
                        if tuple(map(int, ver.split("."))) >= (0, 160, 0) else [{"slug": "codex-auto-review", "visibility": "hide"}])
    seen = _fake_backend(monkeypatch, rows)
    found = asyncio.run(catalog.discover(1, "codex-oauth"))
    assert seen == [("0.190.0", "codex_cli_rs/0.190.0")]
    by = {d.upstream_id: d for d in found}
    assert set(by) == {"gpt-6-sol", "gpt-9"} and by["gpt-6-sol"].context_length == 500000 and by["gpt-9"].context_length == 272000   # the account's own window wins; unknown ids get the default


def test_empty_list_falls_back_to_current_builtin_models_and_warns(monkeypatch, caplog):
    monkeypatch.setenv("SG_CODEX_CLIENT_VERSION", "0.99.0")        # an old version: the backend lists nothing visible
    _fake_backend(monkeypatch, lambda ver: [{"slug": "codex-auto-review", "visibility": "hide"}])
    with caplog.at_level("WARNING", logger="smartgateway.accounts"):
        found = asyncio.run(catalog.discover(1, "codex-oauth"))
    assert [d.upstream_id for d in found] == [m["id"] for m in codex_adapter.BUILTIN_MODELS]
    assert "gpt-6-luna" in {d.upstream_id for d in found} and not {"gpt-5.5", "gpt-5.4"} & {d.upstream_id for d in found}
    assert "no visible models" in caplog.text and "SG_CODEX_CLIENT_VERSION" in caplog.text


def test_request_headers_follow_the_detected_version(monkeypatch):
    from app.accounts import upstream
    cv._state.update(value="0.188.0", checked=time.time(), ok=True)
    url, headers, body, chunker = upstream._codex("tok", None, {"model": "gpt-6-sol", "messages": [{"role": "user", "content": "hi"}]})
    assert headers["User-Agent"] == "codex_cli_rs/0.188.0 (SmartGateway)"
