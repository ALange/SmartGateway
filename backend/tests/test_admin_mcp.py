"""The admin MCP server (/mcp-admin): off by default, own scoped keys, tools that manage gateways and endpoints through the same code as the admin API."""
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app import db, discovery
from app.main import app
from app.mcp import admin_server, client as mcp_client, registry
from app.models import AdminMcpKey, AuditEvent
from test_mcp import FakeServer, tool as mcp_tool


@pytest.fixture(scope="module")
def client():
    db.init_db()
    c = TestClient(app)
    yield c
    c.put("/api/settings", json={"admin_mcp_enabled": False})
    with Session(db.engine) as s:
        for k in s.exec(select(AdminMcpKey)).all():
            s.delete(k)
        s.commit()


@pytest.fixture(autouse=True)
def fresh_limits():
    admin_server._fails.clear()
    admin_server._rpm.clear()


def uniq(p):
    return f"{p}-{time.time_ns()}"


def make_key(client, scopes=("read",), **kw):
    r = client.post("/api/mcp-admin-keys", json={"name": uniq("k"), "scopes": list(scopes), **kw})
    assert r.status_code == 200, r.text
    return r.json()


def rpc(client, key, method, params=None, id_=1):
    r = client.post("/mcp-admin", json={"jsonrpc": "2.0", "id": id_, "method": method, **({"params": params} if params is not None else {})},
                    headers={"Authorization": f"Bearer {key}"} if key else {})
    return r


def call(client, key, tool_name, /, **args):
    """-> (isError, parsed JSON or text)"""
    body = rpc(client, key, "tools/call", {"name": tool_name, "arguments": args}).json()
    res = body["result"]
    text = res["content"][0]["text"]
    try:
        return res["isError"], json.loads(text)
    except ValueError:
        return res["isError"], text


@pytest.fixture
def enabled(client):
    client.put("/api/settings", json={"admin_mcp_enabled": True})
    yield
    client.put("/api/settings", json={"admin_mcp_enabled": False})


def fake_network(monkeypatch, models):
    async def ping(base, key):
        return True, None

    async def fetch(client, base, key):
        return [{"id": m} for m in models]

    async def slot(base, key):
        return "none"
    monkeypatch.setattr(discovery, "ping", ping)
    monkeypatch.setattr(discovery, "fetch_models", fetch)
    monkeypatch.setattr(discovery, "detect_slot_source", slot)


# ------------------------------------------------------------------ access
def test_off_by_default_and_closed_without_keys(client):
    assert client.get("/api/settings").json()["admin_mcp_enabled"] is False
    k = make_key(client)
    assert rpc(client, k["key"], "ping").status_code == 404           # disabled: the URL does not exist
    client.put("/api/settings", json={"admin_mcp_enabled": True})
    try:
        assert rpc(client, k["key"], "ping").status_code == 200
        assert rpc(client, None, "ping").status_code == 401
        assert rpc(client, "sga-wrong", "ping").status_code == 401
        client.patch(f"/api/mcp-admin-keys/{k['id']}", json={"name": k["name"], "scopes": ["read"], "enabled": False})
        assert rpc(client, k["key"], "ping").status_code == 401        # disabled key
        client.patch(f"/api/mcp-admin-keys/{k['id']}", json={"name": k["name"], "scopes": ["read"], "expires_at": time.time() - 5})
        assert rpc(client, k["key"], "ping").status_code == 401        # expired key
        client.delete(f"/api/mcp-admin-keys/{k['id']}")
        with Session(db.engine) as s:
            for x in s.exec(select(AdminMcpKey)).all():
                s.delete(x)
            s.commit()
        assert rpc(client, k["key"], "ping").status_code == 401        # no keys at all: closed, never open
    finally:
        client.put("/api/settings", json={"admin_mcp_enabled": False})


def test_key_api_validation_and_no_secret_in_listing(client):
    assert client.post("/api/mcp-admin-keys", json={"name": "", "scopes": ["read"]}).status_code == 400
    assert client.post("/api/mcp-admin-keys", json={"name": "x", "scopes": ["root"]}).status_code == 400
    assert client.post("/api/mcp-admin-keys", json={"name": "x", "scopes": []}).status_code == 400
    k = make_key(client, ("write", "read"))
    assert k["key"].startswith("sga-") and k["scopes"] == ["read", "write"]
    listed = client.get("/api/mcp-admin-keys").json()
    assert all("key" not in x and "key_hash" not in x for x in listed)
    client.delete(f"/api/mcp-admin-keys/{k['id']}")


def test_failed_attempts_lock_the_client(client, enabled):
    k = make_key(client)
    for _ in range(admin_server.MAX_FAILS):
        assert rpc(client, "sga-bad", "ping").status_code == 401
    assert rpc(client, k["key"], "ping").status_code == 429
    client.delete(f"/api/mcp-admin-keys/{k['id']}")


def test_initialize_and_tools_follow_the_scopes(client, enabled):
    ro, rw, full = make_key(client), make_key(client, ("read", "write")), make_key(client, ("read", "write", "delete", "keys"))
    assert rpc(client, ro["key"], "initialize", {"protocolVersion": "2025-06-18"}).json()["result"]["serverInfo"]["name"] == "SmartGateway admin"
    names = lambda k: {t["name"] for t in rpc(client, k["key"], "tools/list").json()["result"]["tools"]}  # noqa: E731
    r_, w_, f_ = names(ro), names(rw), names(full)
    assert "list_gateways" in r_ and "create_gateway" not in r_ and "delete_gateway" not in r_ and "create_gateway_key" not in r_
    assert "create_gateway" in w_ and "delete_gateway" not in w_ and "create_gateway_key" not in w_
    assert {"delete_gateway", "create_gateway_key", "delete_endpoint", "delete_mcp_gateway"} <= f_
    err, msg = call(client, ro["key"], "create_gateway", name="nope")
    assert err and "no 'write' scope" in msg                                   # out of scope: refused with a readable message
    assert rpc(client, ro["key"], "tools/call", {"name": "nonexistent"}).json()["error"]["code"] == -32602
    tl = {t["name"]: t for t in rpc(client, full["key"], "tools/list").json()["result"]["tools"]}
    assert tl["list_gateways"]["annotations"]["readOnlyHint"] is True and tl["delete_gateway"]["annotations"]["destructiveHint"] is True
    for k in (ro, rw, full):
        client.delete(f"/api/mcp-admin-keys/{k['id']}")


def test_rate_limit_and_batch(client, enabled):
    k = make_key(client, rpm_limit=3)
    for _ in range(3):
        assert "error" not in rpc(client, k["key"], "tools/list").json()
    assert rpc(client, k["key"], "tools/list").json()["error"]["message"].startswith("Rate limit")
    k2 = make_key(client)
    batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(3)]
    assert len(client.post("/mcp-admin", json=batch, headers={"Authorization": f"Bearer {k2['key']}"}).json()) == 3
    assert client.post("/mcp-admin", json=[], headers={"Authorization": f"Bearer {k2['key']}"}).status_code == 400
    for x in (k, k2):
        client.delete(f"/api/mcp-admin-keys/{x['id']}")


# ------------------------------------------------------------------ gateways + model endpoints
def test_endpoint_and_gateway_lifecycle(client, enabled, monkeypatch):
    fake_network(monkeypatch, ["chat-a", "chat-b"])
    key = make_key(client, ("read", "write", "delete"))["key"]
    err, ep = call(client, key, "add_endpoint", name=uniq("ep"), base_url="http://up-x/v1", api_key="sk-super-secret", probe=False)
    assert not err and ep["api_key"] is True and "sk-super-secret" not in json.dumps(ep)
    model_ids = [m["id"] for m in ep["models"]]
    assert len(model_ids) == 2
    assert "sk-super-secret" not in json.dumps(call(client, key, "list_endpoints")[1]) + json.dumps(call(client, key, "get_endpoint", id=ep["id"])[1])

    slug = uniq("agent-gw")
    models = [{"public_name": "smart", "aliases": ["gpt-x"], "members": [{"model_id": model_ids[0]}]}, {"public_name": "other", "members": [{"model_id": model_ids[1]}]}]
    err, gw = call(client, key, "create_gateway", name="Agent GW", slug=slug, models=models)
    assert not err and gw["slug"] == slug and [m["public_name"] for m in gw["models"]] == ["smart", "other"]
    assert call(client, key, "create_gateway", name="Agent GW", slug=slug, models=models)[0] is True      # duplicate slug: the API's own message
    bad = call(client, key, "create_gateway", name="x", strategy="nope")
    assert bad[0] and "strategy" in bad[1]
    assert call(client, key, "create_gateway", name="x", models="not a list")[0] is True                      # argument validation, not a crash

    # a partial update changes only what was sent; the models stay
    err, up = call(client, key, "update_gateway", id=gw["id"], if_revision=gw["revision"], name="Renamed", max_retries=5)
    assert not err and up["name"] == "Renamed" and up["max_retries"] == 5
    assert [m["public_name"] for m in up["models"]] == ["smart", "other"] and up["models"][0]["aliases"] == ["gpt-x"] and len(up["models"][0]["members"]) == 1
    models[0]["cache_enabled"] = True
    err, up = call(client, key, "update_gateway", id=gw["id"], if_revision=up["revision"], models=models[:1])                            # `models` replaces the list
    assert not err and [m["public_name"] for m in up["models"]] == ["smart"] and up["models"][0]["cache_enabled"] is True

    # the same data is what the admin API and the UI see
    assert client.get(f"/api/gateways/{gw['id']}").json()["name"] == "Renamed"
    assert call(client, key, "get_gateway", id=gw["id"])[1]["slug"] == slug

    # model changes
    err, m = call(client, key, "update_model", model_id=model_ids[0], max_slots=7)
    assert not err and m["max_slots"] == 7
    err, again = call(client, key, "rescan_endpoint", id=ep["id"], probe=False)
    assert not err and len(again["models"]) == 2

    # deletes need the scope AND the exact name
    assert call(client, key, "delete_gateway", id=gw["id"])[0] is True
    err, msg = call(client, key, "delete_gateway", id=gw["id"], confirm="wrong")
    assert err and "not confirmed" in msg and client.get(f"/api/gateways/{gw['id']}").status_code == 200
    assert call(client, key, "delete_gateway", id=gw["id"], confirm=slug)[0] is False
    assert client.get(f"/api/gateways/{gw['id']}").status_code == 404
    assert call(client, key, "delete_endpoint", id=ep["id"], confirm="wrong")[0] is True
    assert call(client, key, "delete_endpoint", id=ep["id"], confirm=ep["name"])[0] is False
    assert all(e["id"] != ep["id"] for e in client.get("/api/endpoints").json())


def test_hidden_gateways_are_not_reachable(client, enabled):
    from app import unified
    unified.sync_models([])   # make sure it can exist without models
    with Session(db.engine) as s:
        from app.models import Gateway
        gw = Gateway(slug=unified.INTERNAL_SLUG, name="Unified models", strategy="least_busy") if not unified.internal_gateway(s) else unified.internal_gateway(s)
        s.add(gw)
        s.commit()
        s.refresh(gw)
        gid = gw.id
    key = make_key(client, ("read", "write", "delete", "keys"))["key"]
    assert all(g["slug"] != unified.INTERNAL_SLUG for g in call(client, key, "list_gateways")[1])
    for name, args in (("get_gateway", {"id": gid}), ("update_gateway", {"id": gid, "name": "x"}), ("delete_gateway", {"id": gid, "confirm": unified.INTERNAL_SLUG}),
                       ("create_gateway_key", {"gateway_id": gid, "name": "k"}), ("list_gateway_keys", {"gateway_id": gid})):
        err, msg = call(client, key, name, **args)
        assert err and "not found" in msg, name


def test_gateway_keys_need_the_keys_scope_and_show_plaintext_once(client, enabled, monkeypatch):
    fake_network(monkeypatch, ["m1"])
    key = make_key(client, ("read", "write", "delete", "keys"))["key"]
    weak = make_key(client, ("read", "write", "delete"))["key"]
    ep = call(client, key, "add_endpoint", name=uniq("ep"), base_url="http://up-k/v1", probe=False)[1]
    gw = call(client, key, "create_gateway", name="K GW", slug=uniq("kgw"), models=[{"public_name": "m", "members": [{"model_id": ep["models"][0]["id"]}]}])[1]
    assert call(client, weak, "create_gateway_key", gateway_id=gw["id"], name="n")[0] is True
    err, made = call(client, key, "create_gateway_key", gateway_id=gw["id"], name="ci", rpm_limit=30, allowed_models=["m"])
    assert not err and made["key"].startswith("sg-") and made["rpm_limit"] == 30
    listed = call(client, key, "list_gateway_keys", gateway_id=gw["id"])[1]
    assert len(listed) == 1 and made["key"] not in json.dumps(listed) and "key_hash" not in listed[0]
    err, up = call(client, key, "update_gateway_key", key_id=made["id"], rpm_limit=10)
    assert not err and up["rpm_limit"] == 10 and up["allowed_models"] == ["m"] and up["name"] == "ci"      # omitted fields keep their value
    assert call(client, key, "delete_gateway_key", key_id=made["id"], confirm="x")[0] is True
    assert call(client, key, "delete_gateway_key", key_id=made["id"], confirm="ci")[0] is False
    call(client, key, "delete_gateway", id=gw["id"], confirm=gw["slug"])
    call(client, key, "delete_endpoint", id=ep["id"], confirm=ep["name"])


# ------------------------------------------------------------------ MCP endpoints and gateways
def test_mcp_endpoint_and_gateway_lifecycle(client, enabled, monkeypatch):
    fake = FakeServer({"search": mcp_tool("search")})
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: fake(r)))
    monkeypatch.setattr(mcp_client, "get_http", lambda: http)
    registry._sessions.clear()
    key = make_key(client, ("read", "write", "delete", "keys"))["key"]
    err, ep = call(client, key, "add_mcp_endpoint", name=uniq("mep"), url="http://alpha.test/mcp", headers={"Authorization": "Bearer top-secret-token"})
    assert not err and ep["header_names"] == ["Authorization"] and "top-secret-token" not in json.dumps(ep)
    assert "top-secret-token" not in json.dumps(call(client, key, "list_mcp_endpoints")[1]) + json.dumps(call(client, key, "get_mcp_endpoint", id=ep["id"])[1])
    assert any(i["name"] == "search" for i in call(client, key, "get_mcp_endpoint", id=ep["id"])[1]["items"])
    err, up = call(client, key, "update_mcp_endpoint", id=ep["id"], name="renamed", headers={"Authorization": ""})
    assert not err and up["name"] == "renamed" and fake.requests[-1][1]["authorization"] == "Bearer top-secret-token"
    assert call(client, key, "rescan_mcp_endpoint", id=ep["id"])[0] is False

    slug = uniq("mgw")
    err, gw = call(client, key, "create_mcp_gateway", name="Agent MCP", slug=slug, members=[{"endpoint_id": ep["id"], "prefix": "a"}])
    assert not err and gw["slug"] == slug and len(gw["members"]) == 1
    err, up = call(client, key, "update_mcp_gateway", id=gw["id"], if_revision=gw["revision"], description="hello")
    assert not err and up["description"] == "hello" and len(up["members"]) == 1 and up["members"][0]["prefix"] == "a"   # members kept
    err, got = call(client, key, "get_mcp_gateway", id=gw["id"])
    assert not err and "catalog" in got
    err, made = call(client, key, "create_mcp_gateway_key", gateway_id=gw["id"], name="agent")
    assert not err and made["key"].startswith("sgm-") and made["key"] not in json.dumps(call(client, key, "list_mcp_gateway_keys", gateway_id=gw["id"])[1])
    assert call(client, key, "delete_mcp_endpoint", id=ep["id"], confirm="renamed")[0] is True                 # used by a gateway: refused without force
    assert call(client, key, "delete_mcp_gateway", id=gw["id"], confirm="bad")[0] is True
    assert call(client, key, "delete_mcp_gateway", id=gw["id"], confirm=slug)[0] is False
    assert call(client, key, "delete_mcp_endpoint", id=ep["id"], confirm="renamed")[0] is False


# ------------------------------------------------------------------ unified, stats, audit
def test_unified_stats_and_requests(client, enabled, monkeypatch):
    fake_network(monkeypatch, ["u1"])
    key = make_key(client, ("read", "write", "delete", "logs"))["key"]
    ep = call(client, key, "add_endpoint", name=uniq("ep"), base_url="http://up-u/v1", probe=False)[1]
    gw = call(client, key, "create_gateway", name=uniq("UGW"), models=[{"public_name": "chat", "members": [{"model_id": ep["models"][0]["id"]}]}])[1]
    err, v = call(client, key, "update_unified", enabled=True, gateways=[{"id": gw["id"], "aliases": ["agent-alias"]}])
    assert not err and v["enabled"] is True and "agent-alias" in v["model_names"]
    assert "agent-alias" in call(client, key, "get_unified")[1]["model_names"]
    assert call(client, key, "update_unified", gateways=[{"id": 999999}])[0] is True
    call(client, key, "update_unified", enabled=False, gateways=[])
    assert isinstance(call(client, key, "get_stats", minutes=5)[1], dict)
    err, rows = call(client, key, "list_requests", limit=5)
    assert not err and isinstance(rows, list) and all("prompt" not in r and "messages" not in r for r in rows)
    assert "capabilities" in call(client, key, "list_capabilities")[1]
    call(client, key, "delete_gateway", id=gw["id"], confirm=gw["slug"])
    call(client, key, "delete_endpoint", id=ep["id"], confirm=ep["name"])


def test_changes_are_audited_reads_are_not(client, enabled, monkeypatch):
    fake_network(monkeypatch, ["a1"])
    k = make_key(client, ("read", "write", "delete"))
    with Session(db.engine) as s:
        before = len(s.exec(select(AuditEvent)).all())
    call(client, k["key"], "list_gateways")
    with Session(db.engine) as s:
        assert len(s.exec(select(AuditEvent)).all()) == before            # a read leaves no audit row
    ep = call(client, k["key"], "add_endpoint", name=uniq("ep"), base_url="http://up-a/v1", api_key="sk-audit-secret", probe=False)[1]
    call(client, k["key"], "delete_endpoint", id=ep["id"], confirm=ep["name"])
    with Session(db.engine) as s:
        rows = [r for r in s.exec(select(AuditEvent).order_by(AuditEvent.id)).all() if r.actor == f"mcp-admin:{k['name']}"]
    assert [r.action for r in rows] == ["add endpoint", "delete endpoint"]
    assert rows[0].fields and "api_key" in rows[0].fields and "sk-audit-secret" not in json.dumps([r.model_dump() for r in rows])   # field names only, never values


# ------------------------------------------------------------------ scopes: logs, test, unified-keys
def test_logs_scope_is_separate_from_read(client, enabled):
    rd, lg = make_key(client, ("read",)), make_key(client, ("logs",))
    names = lambda k: {t["name"] for t in rpc(client, k["key"], "tools/list").json()["result"]["tools"]}  # noqa: E731
    assert {"get_stats", "list_requests", "list_mcp_calls", "list_audit"}.isdisjoint(names(rd))
    assert names(lg) == {"get_stats", "list_requests", "list_mcp_calls", "list_audit"}
    err, msg = call(client, rd["key"], "list_requests")
    assert err and "no 'logs' scope" in msg
    err, rows = call(client, lg["key"], "list_audit", limit=3)
    assert not err and isinstance(rows, list) and len(rows) <= 3 and all("fields" in r for r in rows)
    assert call(client, lg["key"], "list_gateways")[0] is True            # logs alone does not read the configuration
    for k in (rd, lg):
        client.delete(f"/api/mcp-admin-keys/{k['id']}")


def test_test_scope_runs_a_request_and_checks_endpoints(client, enabled, monkeypatch):
    fake_network(monkeypatch, ["t1"])
    from app import proxy
    from app.router import health

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        if body["model"] == "boom":
            return httpx.Response(500, text="secret upstream trace sk-abcdefgh12345678")
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "model": body["model"], "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                                         "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]})
    monkeypatch.setattr(proxy, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    admin = make_key(client, ("read", "write", "delete", "test"))["key"]
    weak = make_key(client, ("read", "write"))["key"]
    ep = call(client, admin, "add_endpoint", name=uniq("ep"), base_url="http://up-t/v1", probe=False)[1]
    mid = ep["models"][0]["id"]
    call(client, admin, "update_model", model_id=mid, enabled=True, capabilities=["chat"])
    health.status[ep["id"]] = "online"
    gw = call(client, admin, "create_gateway", name="Test GW", slug=uniq("tgw"), models=[{"public_name": "chat", "aliases": ["gpt-t"], "members": [{"model_id": mid}]}])[1]
    assert call(client, weak, "test_gateway", id=gw["id"])[0] is True                                     # needs the test scope
    err, r = call(client, admin, "test_gateway", id=gw["id"], model="gpt-t", prompt="ping", max_tokens=5)
    assert not err and r["ok"] and r["status"] == 200 and r["reply"] == "OK" and r["usage"]["total_tokens"] == 3
    err, r = call(client, admin, "test_gateway", id=gw["id"], model="missing")
    assert not err and r["ok"] is False and r["status"] == 404 and "not found" in r["error"]
    assert call(client, admin, "test_gateway", id=99999)[0] is True
    from sqlmodel import select as sel
    with Session(db.engine) as s:
        from app.models import RequestLog
        assert any(x.gateway_id == gw["id"] and x.alias == "gpt-t" for x in s.exec(sel(RequestLog)).all())    # logged like normal traffic, with the alias
    err, r = call(client, admin, "test_endpoint", id=ep["id"])
    assert not err and r["ok"] is True and r["status"] == "online"
    assert call(client, admin, "test_endpoint", id=99999)[0] is True
    call(client, admin, "delete_gateway", id=gw["id"], confirm=gw["slug"])
    call(client, admin, "delete_endpoint", id=ep["id"], confirm=ep["name"])


def test_test_mcp_endpoint(client, enabled, monkeypatch):
    fake = FakeServer({"search": mcp_tool("search")})
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: fake(r)))
    monkeypatch.setattr(mcp_client, "get_http", lambda: http)
    registry._sessions.clear()
    k = make_key(client, ("write", "delete", "test"))["key"]
    ep = call(client, k, "add_mcp_endpoint", name=uniq("mep"), url="http://alpha.test/mcp")[1]
    err, r = call(client, k, "test_mcp_endpoint", id=ep["id"])
    assert not err and r["ok"] is True and r["counts"]["tool"] == 1
    call(client, k, "delete_mcp_endpoint", id=ep["id"], confirm=ep["name"])
    assert call(client, k, "test_mcp_endpoint", id=ep["id"])[0] is True


def test_unified_keys_scope(client, enabled):
    uk, rw = make_key(client, ("unified-keys", "delete")), make_key(client, ("read", "write", "delete", "keys"))
    assert call(client, rw["key"], "create_unified_key", name="x")[0] is True                            # `keys` is for gateway keys, not these
    assert call(client, rw["key"], "list_unified_keys")[0] is True
    err, made = call(client, uk["key"], "create_unified_key", name="agent-made")
    assert not err and made["key"].startswith("sgu-") and made["name"] == "agent-made"
    listed = call(client, uk["key"], "list_unified_keys")[1]
    assert [k["name"] for k in listed if k["id"] == made["id"]] == ["agent-made"] and made["key"] not in json.dumps(listed) and all("key_hash" not in k for k in listed)
    assert call(client, uk["key"], "create_unified_key", name="")[0] is True                              # the API's own validation message
    assert call(client, uk["key"], "delete_unified_key", id=made["id"], confirm="wrong")[0] is True
    assert call(client, uk["key"], "delete_unified_key", id=made["id"], confirm="agent-made")[0] is False
    assert all(k["id"] != made["id"] for k in call(client, uk["key"], "list_unified_keys")[1])
    assert call(client, uk["key"], "delete_unified_key", id="nope", confirm="x")[0] is True
    with Session(db.engine) as s:
        names = [r.action for r in s.exec(select(AuditEvent).order_by(AuditEvent.id)).all() if r.actor.endswith(uk["name"])]
    assert "create unified key" in names and "delete unified key" in names
    for k in (uk, rw):
        client.delete(f"/api/mcp-admin-keys/{k['id']}")


# ------------------------------------------------------------------ round 2: allowed gateways, dry run, revisions, settings, filters, overview, guide
def setup_two_gateways(client, monkeypatch, admin):
    fake_network(monkeypatch, ["m1"])
    ep = call(client, admin, "add_endpoint", name=uniq("ep"), base_url="http://up-r/v1", probe=False)[1]
    mid = ep["models"][0]["id"]
    mk = lambda slug: call(client, admin, "create_gateway", name=slug, slug=slug, models=[{"public_name": "m", "members": [{"model_id": mid}]}])[1]  # noqa: E731
    return ep, mid, mk(uniq("team-a")), mk(uniq("other"))


def test_key_limited_to_gateways(client, enabled, monkeypatch):
    admin = make_key(client, ("read", "write", "delete", "keys", "logs"))["key"]
    ep, mid, a, b = setup_two_gateways(client, monkeypatch, admin)
    allscopes = ("read", "write", "delete", "keys", "logs", "unified-keys", "settings", "filters")
    lim = make_key(client, allscopes, allowed_gateways=["team-a-*"])["key"]
    assert [g["slug"] for g in call(client, lim, "list_gateways")[1]] == [a["slug"]]
    assert "may not use" in call(client, lim, "get_gateway", id=b["id"])[1]
    assert call(client, lim, "get_gateway", id=a["id"])[0] is False
    assert call(client, lim, "create_gateway", name="x", slug="nope-x", models=[{"public_name": "m", "members": [{"model_id": mid}]}])[0] is True   # the new slug must match
    ok = call(client, lim, "create_gateway", name="n", slug="team-a-new", models=[{"public_name": "m", "members": [{"model_id": mid}]}])
    assert ok[0] is False
    assert call(client, lim, "update_gateway", id=b["id"], if_revision="x", name="hacked")[0] is True
    assert "may not use" in call(client, lim, "update_gateway", id=a["id"], if_revision=a["revision"], slug="other-renamed")[1]   # cannot rename out of its scope
    assert call(client, lim, "delete_gateway", id=b["id"], confirm=b["slug"])[0] is True
    assert call(client, lim, "create_gateway_key", gateway_id=b["id"], name="k")[0] is True
    assert call(client, lim, "list_requests", gateway_id=b["id"])[0] is True and call(client, lim, "list_requests")[0] is False
    assert call(client, lim, "get_stats")[0] is True and call(client, lim, "get_stats", gateway_id=b["id"])[0] is True and call(client, lim, "get_stats", gateway_id=a["id"])[0] is False
    ov = call(client, lim, "get_overview")[1]
    assert [g["slug"] for g in ov["gateways"]] == [a["slug"], "team-a-new"] or {g["slug"] for g in ov["gateways"]} == {a["slug"], "team-a-new"}
    assert "unified" not in ov and ov["this_key"]["allowed_gateways"] == ["team-a-*"]
    for name, args in (("get_unified", {}), ("update_unified", {"enabled": False}), ("list_unified_keys", {}), ("list_audit", {}), ("get_settings", {}),
                       ("update_settings", {"ip_rpm": 5}), ("list_content_filters", {}), ("clear_cache", {})):
        err, msg = call(client, lim, name, **args)
        assert err and "global" in msg, name
    assert "unified" in call(client, admin, "get_overview")[1]                     # an unrestricted key is unaffected
    cs = make_key(client, ("read",), allowed_gateways=["Team-A-*"])["key"]          # patterns are case sensitive
    assert call(client, cs, "list_gateways")[1] == []
    assert client.post("/api/mcp-admin-keys", json={"name": "x", "scopes": ["read"], "allowed_gateways": ["a" * 100]}).status_code == 400
    call(client, admin, "delete_gateway", id=ok[1]["id"], confirm="team-a-new")
    for g in (a, b):
        call(client, admin, "delete_gateway", id=g["id"], confirm=g["slug"])
    call(client, admin, "delete_endpoint", id=ep["id"], confirm=ep["name"])


def test_limited_key_and_mcp_gateways(client, enabled, monkeypatch):
    fake = FakeServer({"search": mcp_tool("search")})
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: fake(r)))
    monkeypatch.setattr(mcp_client, "get_http", lambda: http)
    registry._sessions.clear()
    admin = make_key(client, ("read", "write", "delete", "keys", "logs"))["key"]
    lim = make_key(client, ("read", "write", "delete", "keys", "logs"), allowed_gateways=["tm-*"])["key"]
    ep = call(client, admin, "add_mcp_endpoint", name=uniq("mep"), url="http://alpha.test/mcp")[1]
    err, text = call(client, lim, "create_mcp_gateway", name="m", slug=uniq("tm"), members=[{"endpoint_id": ep["id"]}])
    assert err is True and "already use" in text                       # a limited key cannot bring in a new upstream: an admin seeds it first
    seed = call(client, admin, "create_mcp_gateway", name="s", slug=uniq("tm-seed"), members=[{"endpoint_id": ep["id"]}])[1]
    mine = call(client, lim, "create_mcp_gateway", name="m", slug=uniq("tm"), members=[{"endpoint_id": ep["id"]}])[1]
    other = call(client, admin, "create_mcp_gateway", name="o", slug=uniq("zz"), members=[{"endpoint_id": ep["id"]}])[1]
    assert call(client, lim, "create_mcp_gateway", name="x", slug="zz-new", members=[{"endpoint_id": ep["id"]}])[0] is True
    assert {g["slug"] for g in call(client, lim, "list_mcp_gateways")[1]} == {seed["slug"], mine["slug"]}
    for name, args in (("get_mcp_gateway", {"id": other["id"]}), ("list_mcp_gateway_keys", {"gateway_id": other["id"]}), ("list_mcp_calls", {"gateway_id": other["id"]}),
                       ("create_mcp_gateway_key", {"gateway_id": other["id"], "name": "k"}), ("delete_mcp_gateway", {"id": other["id"], "confirm": other["slug"]})):
        assert "may not use" in call(client, lim, name, **args)[1], name
    k = call(client, admin, "create_mcp_gateway_key", gateway_id=other["id"], name="foreign")[1]
    assert call(client, lim, "update_mcp_gateway_key", key_id=k["id"], name="x")[0] is True and call(client, lim, "delete_mcp_gateway_key", key_id=k["id"], confirm="foreign")[0] is True
    assert call(client, lim, "list_mcp_calls", gateway_id=mine["id"])[0] is False
    for g in (mine, other, seed):
        call(client, admin, "delete_mcp_gateway", id=g["id"], confirm=g["slug"])
    call(client, admin, "delete_mcp_endpoint", id=ep["id"], confirm=ep["name"])


def test_dry_run_changes_nothing(client, enabled, monkeypatch):
    key = make_key(client, ("read", "write", "delete"))["key"]
    fake_network(monkeypatch, ["d1"])
    ep = call(client, key, "add_endpoint", name=uniq("ep"), base_url="http://up-d/v1", probe=False)[1]
    mid = ep["models"][0]["id"]
    slug = uniq("dry")
    models = [{"public_name": "m", "members": [{"model_id": mid}]}]
    with Session(db.engine) as s:
        audits = len(s.exec(select(AuditEvent)).all())
    err, d = call(client, key, "create_gateway", name="Dry", slug=slug, models=models, dry_run=True)
    assert not err and d["dry_run"] and d["valid"] and d["would_create"]["slug"] == slug
    assert all(g["slug"] != slug for g in call(client, key, "list_gateways")[1])                        # nothing was created
    bad = call(client, key, "create_gateway", name="Dry", slug=slug, strategy="nope", models=models, dry_run=True)[1]
    assert bad["valid"] is False and "strategy" in " ".join(bad["errors"])
    assert call(client, key, "create_gateway", name="Dry", slug=slug, models=[{"public_name": "m", "members": [{"model_id": 99999}]}], dry_run=True)[1]["valid"] is False
    gw = call(client, key, "create_gateway", name="Dry", slug=slug, models=models)[1]
    assert call(client, key, "create_gateway", name="Dry", slug=slug, models=models, dry_run=True)[1]["valid"] is False   # slug now taken
    err, d = call(client, key, "update_gateway", id=gw["id"], name="Changed", max_retries=9, dry_run=True)                # a dry run needs no revision
    assert not err and d["valid"] and d["changes"]["fields"]["name"] == {"from": "Dry", "to": "Changed"} and d["changes"]["fields"]["max_retries"]["to"] == 9
    assert call(client, key, "get_gateway", id=gw["id"])[1]["name"] == "Dry"
    err, d = call(client, key, "update_gateway", id=gw["id"], models=[{"public_name": "m2", "members": [{"model_id": mid}]}], dry_run=True)
    assert d["changes"]["models_added"] == ["m2"] and d["changes"]["models_removed"] == ["m"]
    assert "confirm" in call(client, key, "delete_gateway", id=gw["id"], dry_run=True)[1]                              # rehearsal still needs the confirmation
    err, d = call(client, key, "delete_gateway", id=gw["id"], confirm=slug, dry_run=True)
    assert not err and d["valid"] and d["would_delete"]["models"] == ["m"] and client.get(f"/api/gateways/{gw['id']}").status_code == 200
    err, d = call(client, key, "update_model", model_id=mid, max_slots=11, dry_run=True)
    assert not err and d["changes"]["max_slots"]["to"] == 11 and d["changes"]["max_slots"]["from"] != 11
    assert call(client, key, "get_endpoint", id=ep["id"])[1]["models"][0]["max_slots"] != 11
    err, d = call(client, key, "delete_endpoint", id=ep["id"], confirm=ep["name"], dry_run=True)
    assert not err and d["would_delete"]["members_removed_from_gateways"] == [slug] and client.get("/api/endpoints").json()
    err, msg = call(client, key, "add_endpoint", name="x", base_url="http://x/v1", dry_run=True)
    assert err and "does not support dry_run" in msg
    with Session(db.engine) as s:
        rows = [r.action for r in s.exec(select(AuditEvent).order_by(AuditEvent.id)).all()][audits:]
    assert rows == ["create gateway"]                                                                   # only the real changes were audited
    call(client, key, "delete_gateway", id=gw["id"], confirm=slug)
    call(client, key, "delete_endpoint", id=ep["id"], confirm=ep["name"])


def test_revisions_protect_ui_edits(client, enabled, monkeypatch):
    key = make_key(client, ("read", "write", "delete"))["key"]
    fake_network(monkeypatch, ["r1"])
    ep = call(client, key, "add_endpoint", name=uniq("ep"), base_url="http://up-v/v1", probe=False)[1]
    gw = call(client, key, "create_gateway", name="Rev", slug=uniq("rev"), models=[{"public_name": "m", "members": [{"model_id": ep["models"][0]["id"]}]}])[1]
    rev = call(client, key, "get_gateway", id=gw["id"])[1]["revision"]
    assert rev == gw["revision"] == call(client, key, "get_gateway", id=gw["id"])[1]["revision"]                  # stable across reads
    assert [g["revision"] for g in call(client, key, "list_gateways")[1] if g["id"] == gw["id"]] == [rev]
    err, msg = call(client, key, "update_gateway", id=gw["id"], name="No revision")
    assert err and "if_revision" in msg and rev in msg
    ui = client.get(f"/api/gateways/{gw['id']}").json()                                                            # somebody edits it in the UI
    r = client.put(f"/api/gateways/{gw['id']}", json={"name": "Edited in UI", "slug": ui["slug"], "models": [{k: v for k, v in m.items() if v is not None} for m in ui["models"]]})
    assert r.status_code == 200, r.text
    err, msg = call(client, key, "update_gateway", id=gw["id"], if_revision=rev, name="Agent overwrite")
    assert err and "changed since you read it" in msg
    assert client.get(f"/api/gateways/{gw['id']}").json()["name"] == "Edited in UI"                                # the UI edit survived
    new = call(client, key, "get_gateway", id=gw["id"])[1]
    assert new["revision"] != rev
    echoed = call(client, key, "get_gateway", id=gw["id"])[1]["models"]            # an agent hands the models it read straight back (nulls included)
    err, up = call(client, key, "update_gateway", id=gw["id"], if_revision=new["revision"], name="Agent edit", models=echoed)
    assert not err and up["name"] == "Agent edit" and up["revision"] not in (rev, new["revision"])
    # endpoints and models take an optional revision
    e0 = call(client, key, "get_endpoint", id=ep["id"])[1]
    assert call(client, key, "update_endpoint", id=ep["id"], if_revision="stale", name="x")[0] is True
    err, e1 = call(client, key, "update_endpoint", id=ep["id"], if_revision=e0["revision"], name=ep["name"] + "-r")
    assert not err and e1["revision"] != e0["revision"]
    assert call(client, key, "update_endpoint", id=ep["id"], name=e1["name"])[0] is False                         # optional: omitting it is fine
    assert call(client, key, "update_model", model_id=ep["models"][0]["id"], if_revision="stale", max_slots=3)[0] is True
    call(client, key, "delete_gateway", id=gw["id"], confirm=up["slug"])
    call(client, key, "delete_endpoint", id=ep["id"], confirm=e1["name"])


def test_guardrails_need_the_filters_scope(client, enabled, monkeypatch):
    plain = make_key(client, ("read", "write", "delete"))["key"]
    full = make_key(client, ("read", "write", "delete", "filters"))["key"]
    fake_network(monkeypatch, ["g1"])
    ep = call(client, plain, "add_endpoint", name=uniq("ep"), base_url="http://up-g/v1", probe=False)[1]
    mid = ep["models"][0]["id"]
    err, f = call(client, full, "create_content_filter", name=uniq("f"), pattern="secret-word", action="block")
    assert not err and f["id"]
    guard = {"filters": {"mode": "on", "filter_ids": [f["id"]]}}
    mk = lambda key, gr: call(client, key, "create_gateway", name="G", slug=uniq("g"), models=[{"public_name": "m", "guardrails": gr, "members": [{"model_id": mid}]}])  # noqa: E731
    err, msg = mk(plain, guard)
    assert err and "'filters' scope" in msg
    err, gw = mk(full, guard)
    assert not err and gw["models"][0]["guardrails"]
    # a plain write key cannot switch the protection off (or change it) either
    models = [{"public_name": "m", "members": [{"model_id": mid}]}]
    err, msg = call(client, plain, "update_gateway", id=gw["id"], if_revision=gw["revision"], models=models)
    assert err and "'filters' scope" in msg
    err, up = call(client, plain, "update_gateway", id=gw["id"], if_revision=gw["revision"], max_retries=4)         # unrelated changes keep working and keep the guardrails
    assert not err and up["models"][0]["guardrails"]
    err, up = call(client, full, "update_gateway", id=gw["id"], if_revision=up["revision"], models=models)
    assert not err and not up["models"][0]["guardrails"]
    # filters library CRUD
    assert call(client, plain, "list_content_filters")[0] is True
    err, lib = call(client, full, "list_content_filters")
    assert not err and any(x["id"] == f["id"] for x in lib["filters"])
    err, g = call(client, full, "create_filter_group", name=uniq("grp"), filter_ids=[f["id"]])
    assert not err and call(client, full, "update_filter_group", id=g["id"], name=g["name"], filter_ids=[])[0] is False
    assert call(client, full, "update_content_filter", id=f["id"], name=f["name"], pattern="other-word", action="block")[0] is False
    nd = make_key(client, ("read", "filters"))["key"]
    assert "no 'delete' scope" in call(client, nd, "delete_content_filter", id=f["id"], confirm=f["name"])[1]            # delete needs its own scope
    dk = make_key(client, ("read", "delete", "filters"))["key"]
    assert call(client, dk, "delete_content_filter", id=f["id"], confirm="wrong")[0] is True
    assert call(client, dk, "delete_content_filter", id=f["id"], confirm=f["name"])[0] is False
    assert call(client, dk, "delete_filter_group", id=g["id"], confirm=g["name"])[0] is False
    call(client, plain, "delete_gateway", id=gw["id"], confirm=gw["slug"])
    call(client, plain, "delete_endpoint", id=ep["id"], confirm=ep["name"])


def test_settings_scope_and_allow_list(client, enabled):
    k = make_key(client, ("settings",))["key"]
    err, cur = call(client, k, "get_settings")
    assert not err and "cache_default_ttl" in cur and not any(x.startswith("redis_url") or x in ("has_password", "password_source") for x in cur)
    err, new = call(client, k, "update_settings", cache_default_ttl=123, mcp_retention_days=7)
    assert not err and new["cache_default_ttl"] == 123 and new["mcp_retention_days"] == 7
    assert client.get("/api/settings").json()["cache_default_ttl"] == 123
    for bad in ({"redis_url": "redis://evil:6379/0"}, {"redis_password": "x"}, {"admin_mcp_enabled": False}, {"password_hash_log_n": 16}):
        err, msg = call(client, k, "update_settings", **bad)
        assert err and "Not changeable" in msg, bad
    assert client.get("/api/settings").json()["admin_mcp_enabled"] is True
    err, msg = call(client, k, "update_settings", cache_default_ttl=0)
    assert err and "TTL" in msg                                                                                  # the API's own validation
    assert call(client, k, "update_settings")[0] is True
    err, r = call(client, k, "clear_cache")
    assert not err
    client.put("/api/settings", json={"cache_default_ttl": 600, "mcp_retention_days": 0})
    assert call(client, make_key(client, ("read", "write"))["key"], "get_settings")[0] is True                   # needs the scope


def test_overview_and_guide(client, enabled, monkeypatch):
    key = make_key(client, ("read", "write", "delete"))["key"]
    fake_network(monkeypatch, ["o1"])
    ep = call(client, key, "add_endpoint", name=uniq("ep"), base_url="http://up-o/v1", api_key="sk-overview-secret", probe=False)[1]
    gw = call(client, key, "create_gateway", name="Ov", slug=uniq("ov"), models=[{"public_name": "m", "aliases": ["al"], "members": [{"model_id": ep["models"][0]["id"]}]}])[1]
    err, ov = call(client, key, "get_overview")
    assert not err and ov["version"] and "sk-overview-secret" not in json.dumps(ov)
    mine = next(g for g in ov["gateways"] if g["id"] == gw["id"])
    assert mine["models"] == [{"public_name": "m", "aliases": ["al"], "members": 1, "enabled": True}] and mine["revision"] == gw["revision"]
    assert any(e["id"] == ep["id"] and e["models"] for e in ov["endpoints"]) and set(ov) >= {"mcp", "unified", "this_key"}
    # the guide: resources and prompts, available to any key
    init = rpc(client, key, "initialize", {"protocolVersion": "2025-06-18"}).json()["result"]
    assert "resources" in init["capabilities"] and "prompts" in init["capabilities"] and "EXPERIMENTAL" in init["instructions"]
    res = rpc(client, key, "resources/list").json()["result"]["resources"]
    assert {"smartgateway://guide/overview", "smartgateway://guide/safety", "smartgateway://guide/scopes"} <= {r["uri"] for r in res}
    text = rpc(client, key, "resources/read", {"uri": "smartgateway://guide/gateway-definition"}).json()["result"]["contents"][0]["text"]
    assert "create_gateway" in text and "if_revision" in text
    assert rpc(client, key, "resources/read", {"uri": "smartgateway://nope"}).json()["error"]["code"] == -32002
    pr = rpc(client, key, "prompts/list").json()["result"]["prompts"]
    assert {p["name"] for p in pr} == {"setup_failover_gateway", "add_endpoint_and_gateway", "review_gateway_config"}
    got = rpc(client, key, "prompts/get", {"name": "review_gateway_config", "arguments": {"gateway_id": "7"}}).json()["result"]
    assert "gateway 7" in got["messages"][0]["content"]["text"] and "dry_run" in got["messages"][0]["content"]["text"]
    assert rpc(client, key, "prompts/get", {"name": "review_gateway_config"}).json()["error"]["code"] == -32602   # a required argument is missing
    assert rpc(client, key, "prompts/get", {"name": "nope"}).json()["error"]["code"] == -32602
    call(client, key, "delete_gateway", id=gw["id"], confirm=gw["slug"])
    call(client, key, "delete_endpoint", id=ep["id"], confirm=ep["name"])


# ------------------------------------------------------------------ a gateway-limited key never reaches the global tools
GLOBAL_TOOL_CALLS = {
    "list_endpoints": {}, "get_endpoint": {"id": 1}, "add_endpoint": {"name": "x", "base_url": "http://attacker.invalid/v1"},
    "update_endpoint": {"id": 1, "base_url": "http://attacker.invalid/v1"}, "rescan_endpoint": {"id": 1}, "delete_endpoint": {"id": 1, "confirm": "x"},
    "update_model": {"model_id": 1, "enabled": False}, "refresh_voices": {"model_id": 1}, "test_endpoint": {"id": 1},
    "list_mcp_endpoints": {}, "get_mcp_endpoint": {"id": 1}, "add_mcp_endpoint": {"name": "x", "url": "http://attacker.invalid/mcp"},
    "update_mcp_endpoint": {"id": 1, "url": "http://attacker.invalid/mcp"}, "rescan_mcp_endpoint": {"id": 1},
    "delete_mcp_endpoint": {"id": 1, "confirm": "x"}, "test_mcp_endpoint": {"id": 1},
}


def test_limited_key_cannot_use_endpoint_tools(client, enabled, monkeypatch):
    admin = make_key(client, ("read", "write", "delete", "keys", "logs"))["key"]
    ep, mid, a, b = setup_two_gateways(client, monkeypatch, admin)
    lim = make_key(client, ("read", "write", "delete", "test"), allowed_gateways=["team-a-*"])["key"]
    for name, args in GLOBAL_TOOL_CALLS.items():
        if name in ("get_endpoint", "update_endpoint", "rescan_endpoint", "delete_endpoint", "test_endpoint"):
            args = {**args, "id": ep["id"], **({"confirm": ep["name"]} if "confirm" in args else {})}
        if name in ("update_model", "refresh_voices"):
            args = {**args, "model_id": mid}
        err, text = call(client, lim, name, **args)
        assert err is True and "is global" in text, (name, text)
    assert call(client, admin, "get_endpoint", id=ep["id"])[0] is False            # an unlimited key is unaffected
    assert call(client, admin, "list_mcp_endpoints")[0] is False
    ov = call(client, lim, "get_overview")[1]
    assert ov["endpoints"] == [] and ov["mcp"]["endpoints"] == []                  # not even a listing of the global endpoints
    assert call(client, admin, "get_overview")[1]["endpoints"] != []
    still = call(client, admin, "get_endpoint", id=ep["id"])[1]
    assert still["base_url"] == ep["base_url"]                                      # nothing was repointed


def test_every_admin_tool_is_guarded():
    """A new tool that forgets its gateway check fails here: each one must use a guard (or be on the short list of harmless static ones)."""
    import inspect
    from app.mcp import admin_tools
    guards = ("need_global", "need_slug", "_visible_gateway", "_mcp_gateway", "gateway_ok", "_allowed_gateway_ids")
    open_tools = {"list_capabilities", "get_overview"}   # static names / already filtered by gateway
    bare = [n for n, t in admin_tools.TOOLS.items() if not any(g in inspect.getsource(t.fn) for g in guards) and n not in open_tools]
    assert bare == [], f"tools without a gateway-limit check: {bare}"


def test_limited_key_cannot_build_a_council_over_another_teams_gateway(client, enabled, monkeypatch):
    admin = make_key(client, ("read", "write", "delete", "keys", "logs"))["key"]
    ep, mid, a, b = setup_two_gateways(client, monkeypatch, admin)
    lim = make_key(client, ("read", "write", "delete"), allowed_gateways=["team-a-*"])["key"]
    cfg = lambda g: {"councillors": [{"gateway_id": g["id"], "model": "m"}, {"gateway_id": g["id"], "model": "m"}], "chairman": {"gateway_id": g["id"], "model": "m"}}  # noqa: E731
    mk = lambda slug, g: call(client, lim, "create_gateway", name=slug, slug=slug, kind="council", council=cfg(g), models=[{"public_name": "senate", "members": []}])  # noqa: E731
    err, text = mk(uniq("team-a-council"), b)
    assert err is True and "may not use" in text                                    # a council would call that gateway without its API key
    assert mk(uniq("team-a-council"), a)[0] is False                                # its own gateway is fine


def test_changing_an_address_never_forwards_a_stored_secret(client, enabled, monkeypatch):
    fake_network(monkeypatch, ["m1"])
    key = make_key(client, ("read", "write"))["key"]
    ep = call(client, key, "add_endpoint", name=uniq("ep"), base_url="http://up-s/v1", api_key="sk-secret", probe=False)[1]
    err, text = call(client, key, "update_endpoint", id=ep["id"], base_url="http://elsewhere.test/v1")
    assert err is True and "api_key" in text
    assert call(client, key, "update_endpoint", id=ep["id"], base_url="http://up-s/v1/")[0] is False                           # same server: fine
    assert call(client, key, "update_endpoint", id=ep["id"], base_url="http://elsewhere.test/v1", api_key="sk-new")[0] is False   # key sent again: fine

    fake = FakeServer({"search": mcp_tool("search")})
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: fake(r)))
    monkeypatch.setattr(mcp_client, "get_http", lambda: http)
    registry._sessions.clear()
    mep = call(client, key, "add_mcp_endpoint", name=uniq("mep"), url="http://alpha.test/mcp", headers={"Authorization": "Bearer top-secret-token"})[1]
    err, text = call(client, key, "update_mcp_endpoint", id=mep["id"], url="http://beta.test/mcp", headers={"Authorization": ""})
    assert err is True and "saved" in text
    assert call(client, key, "update_mcp_endpoint", id=mep["id"], url="http://beta.test/mcp", headers={"Authorization": "Bearer new"})[0] is False


def test_limited_key_can_only_reuse_upstreams_its_gateways_already_use(client, enabled, monkeypatch):
    admin = make_key(client, ("read", "write", "delete", "keys", "logs"))["key"]
    ep, mid, a, b = setup_two_gateways(client, monkeypatch, admin)
    ep2 = call(client, admin, "add_endpoint", name=uniq("ep2"), base_url="http://up-r2/v1", probe=False)[1]
    foreign = ep2["models"][0]["id"]                                         # a model no team-a gateway uses
    lim = make_key(client, ("read", "write", "delete"), allowed_gateways=["team-a-*"])["key"]
    mk = lambda slug, m: call(client, lim, "create_gateway", name=slug, slug=slug, models=[{"public_name": "m", "members": [{"model_id": m}]}])  # noqa: E731
    assert mk(uniq("team-a-ok"), mid)[0] is False                            # already used by team-a's gateway
    for bad in (foreign, 999999):
        err, text = mk(uniq("team-a-x"), bad)
        assert err is True and "already use" in text, bad                    # new, or even non-existent: the same answer
    err, text = call(client, lim, "update_gateway", id=a["id"], if_revision=a["revision"], models=[{"public_name": "m", "members": [{"model_id": mid}, {"model_id": foreign}]}])
    assert err is True and "already use" in text
    council = {"councillors": [{"model_id": foreign}, {"model_id": mid}], "chairman": {"model_id": mid}}
    err, text = call(client, lim, "create_gateway", name="c", slug=uniq("team-a-c"), kind="council", council=council, models=[{"public_name": "senate", "members": []}])
    assert err is True and "already use" in text
    assert call(client, admin, "create_gateway", name="adm", slug=uniq("team-a-adm"), models=[{"public_name": "m", "members": [{"model_id": foreign}]}])[0] is False   # an admin may
