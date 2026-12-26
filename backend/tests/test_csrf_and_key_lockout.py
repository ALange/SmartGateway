import time

import pytest
from fastapi.testclient import TestClient

from app import authlimit, config, db, main
from app.main import app

PW = "pw-for-csrf-test"
EVIL = {"Origin": "http://evil.example:8081", "Sec-Fetch-Site": "same-site"}      # another port on the same host
SAME = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}


@pytest.fixture()
def admin(monkeypatch):
    db.init_db()
    monkeypatch.setattr(config, "ADMIN_PASSWORD", PW)
    monkeypatch.setattr(config, "PASSWORD_SOURCE", "env")
    main._fails.clear()
    c = TestClient(app)
    assert c.post("/api/login", json={"username": "admin", "password": PW}).status_code == 200
    yield c
    main._fails.clear()


def test_foreign_origin_cannot_change_anything(admin):
    for path in ("/api/maintenance/prune", "/api/maintenance/vacuum", "/api/cache/clear"):
        r = admin.post(path, headers=EVIL)
        assert r.status_code == 403 and "Cross-site" in r.text, path
    assert admin.post("/api/cache/clear", headers={"Origin": "http://evil.example"}).status_code == 403          # no Sec-Fetch-Site: Origin vs Host
    assert admin.post("/api/cache/clear", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert admin.post("/api/cache/clear", headers={"Origin": "null"}).status_code == 403
    assert admin.delete("/api/gateways/999999", headers=EVIL).status_code == 403
    assert admin.post("/api/logout", headers=EVIL).status_code == 403                                           # and the session survives
    assert admin.get("/api/session").json()["authenticated"] is True


def test_own_pages_scripts_and_reads_still_work(admin):
    assert admin.post("/api/cache/clear", headers=SAME).status_code == 200
    assert admin.post("/api/cache/clear", headers={"Sec-Fetch-Site": "none"}).status_code == 200                # typed into the address bar
    assert admin.post("/api/cache/clear", headers={"Origin": "http://testserver"}).status_code == 200           # older browser: Origin matches Host
    assert admin.post("/api/cache/clear").status_code == 200                                                    # curl / scripts send neither header
    assert admin.get("/api/gateways", headers=EVIL).status_code == 200                                          # reading is not changing (and CORS blocks reading it)
    r = admin.post("/api/maintenance/vacuum", headers={**EVIL, "Authorization": f"Bearer {PW}"})                # an explicit credential is not ambient
    assert r.status_code == 200


def test_foreign_origin_cannot_open_the_live_feed(admin):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with admin.websocket_connect("/api/ws", headers=EVIL) as ws:
            ws.receive_text()
    with admin.websocket_connect("/api/ws", headers=SAME) as ws:
        assert '"snapshot"' in ws.receive_text()


# ------------------------------------------------------------------ wrong gateway keys
@pytest.fixture()
def gw_client():
    db.init_db()
    authlimit.clear()
    c = TestClient(app)
    import os
    os.environ.pop("SG_NOPE", None)
    yield c
    authlimit.clear()


def _keyed_gateway(c, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "")      # the management API is open in this test
    gw = c.post("/api/gateways", json={"name": "lk", "slug": f"lk-{time.time_ns()}", "models": []}).json()
    key = c.post(f"/api/gateways/{gw['id']}/keys", json={"name": "k"}).json()["key"]
    return gw, key


def test_wrong_keys_lock_the_address_but_working_clients_continue(gw_client, monkeypatch):
    gw, key = _keyed_gateway(gw_client, monkeypatch)
    url = f"/gw/{gw['slug']}/v1/models"
    good = {"Authorization": f"Bearer {key}"}
    assert gw_client.get(url, headers=good).status_code == 200                              # this key works from this address
    for i in range(authlimit.MAX_FAILS):
        assert gw_client.get(url, headers={"Authorization": f"Bearer sg-wrong-{i}"}).status_code == 401
    r = gw_client.get(url, headers={"Authorization": "Bearer sg-wrong-again"})
    assert r.status_code == 429 and r.headers["retry-after"]
    assert gw_client.get(url, headers=good).status_code == 200                              # the client that was already working carries on
    assert gw_client.get(url).status_code in (401, 200)                                     # no key at all is not a guess, so it is not counted or blocked


def test_a_new_key_is_refused_only_while_locked(gw_client, monkeypatch):
    gw, key = _keyed_gateway(gw_client, monkeypatch)
    url = f"/gw/{gw['slug']}/v1/models"
    for i in range(authlimit.MAX_FAILS):
        gw_client.get(url, headers={"Authorization": f"Bearer sg-wrong-{i}"})
    assert gw_client.get(url, headers={"Authorization": f"Bearer {key}"}).status_code == 429   # never used from this address: not trusted while locked
    authlimit._fails.clear()                                                                   # the window passes
    assert gw_client.get(url, headers={"Authorization": f"Bearer {key}"}).status_code == 200


def test_the_tables_are_bounded():
    authlimit.clear()
    for i in range(authlimit.MAX_TRACKED + 50):
        authlimit.fail(f"10.0.{i // 250}.{i % 250}-{i}")
        authlimit.good(f"10.1.{i // 250}.{i % 250}-{i}", "k")
    assert len(authlimit._fails) <= authlimit.MAX_TRACKED and len(authlimit._good) <= authlimit.MAX_TRACKED
    authlimit.clear()
