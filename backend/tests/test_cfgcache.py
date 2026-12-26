import time

import pytest
from fastapi.testclient import TestClient

from app import cfgcache, db
from app.main import app


@pytest.fixture(scope="module")
def client():
    db.init_db()
    return TestClient(app)


def _gw(client, name):
    return client.post("/api/gateways", json={"name": name, "slug": f"{name}-{time.time_ns()}", "models": []}).json()


def test_key_changes_apply_to_the_next_request(client):
    gw = _gw(client, "cc")
    k = client.post(f"/api/gateways/{gw['id']}/keys", json={"name": "k"}).json()
    h = {"Authorization": f"Bearer {k['key']}"}
    url = f"/gw/{gw['slug']}/v1/models"
    assert client.get(url, headers=h).status_code == 200
    assert client.get(url, headers=h).status_code == 200            # served from the cache
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.patch(f"/api/keys/{k['id']}", json={"name": "k", "enabled": False}).status_code == 200
    assert client.get(url, headers=h).status_code == 401             # disabled: refused at once
    assert client.patch(f"/api/keys/{k['id']}", json={"name": "k", "enabled": True}).status_code == 200
    assert client.get(url, headers=h).status_code == 200
    assert client.delete(f"/api/keys/{k['id']}").status_code in (200, 204)
    assert client.get(url, headers=h).status_code in (200, 401)      # an open gateway is allowed once its last key is gone...
    k2 = client.post(f"/api/gateways/{gw['id']}/keys", json={"name": "k2"}).json()
    assert client.get(url, headers=h).status_code == 401             # ...and locked again by the next one
    assert client.get(url, headers={"Authorization": f"Bearer {k2['key']}"}).status_code == 200


def test_key_usage_does_not_invalidate_the_cache(client):
    gw = _gw(client, "cu")
    k = client.post(f"/api/gateways/{gw['id']}/keys", json={"name": "k"}).json()
    h = {"Authorization": f"Bearer {k['key']}"}
    url = f"/gw/{gw['slug']}/v1/chat/completions"
    client.post(url, headers=h, json={"model": "x", "messages": []})   # logs a request row and bumps last_used
    time.sleep(0.2)
    v = cfgcache._version
    for _ in range(3):
        client.post(url, headers=h, json={"model": "x", "messages": []})
    time.sleep(0.3)
    assert cfgcache._version == v


def test_live_snapshot_sees_a_new_gateway(client):
    before = client.get("/api/live").json()["queue"]
    gw = _gw(client, "lv")
    assert str(gw["id"]) in client.get("/api/live").json()["queue"] and str(gw["id"]) not in before
