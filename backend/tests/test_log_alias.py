"""The request log records the alias a client used next to the real public model."""
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, delete, select

from app import db, proxy
from app.main import app
from app.models import Endpoint, Model, RequestLog
from app.router import health


@pytest.fixture(scope="module")
def client():
    db.init_db()
    return TestClient(app)


@pytest.fixture(autouse=True)
def clean_logs(monkeypatch):
    def handler(request: httpx.Request):
        body = json.loads(request.content)
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "model": body["model"], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                                         "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}]})
    monkeypatch.setattr(proxy, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    yield
    with Session(db.engine) as s:
        s.exec(delete(RequestLog)); s.commit()


def logs(gid=None, field="alias"):
    with Session(db.engine) as s:
        return [(r.public_model, getattr(r, field)) for r in s.exec(select(RequestLog).where(RequestLog.gateway_id == gid).order_by(RequestLog.id)).all()]


def test_alias_in_request_log(client):
    with Session(db.engine) as s:
        ep = Endpoint(name="al-ep", base_url="http://fake/v1", status="online"); s.add(ep); s.commit(); s.refresh(ep)
        m = Model(endpoint_id=ep.id, upstream_id="up", capabilities=["chat"], max_slots=4, context_length=32000); s.add(m); s.commit(); s.refresh(m)
        ep_id, m_id = ep.id, m.id
    health.status[ep_id] = "online"
    slug = f"al-{time.time_ns()}"
    g = client.post("/api/gateways", json={"name": "Al GW", "slug": slug, "models": [{"public_name": "real", "aliases": ["gpt-x"], "members": [{"model_id": m_id}]}]}).json()
    chat = lambda url, model: client.post(url, json={"model": model, "messages": [{"role": "user", "content": "hi"}]})  # noqa: E731
    base = f"/api/admin-gw/{slug}/v1/chat/completions"
    assert chat(base, "real").status_code == 200 and chat(base, "gpt-x").status_code == 200
    assert logs(g["id"]) == [("real", None), ("real", "gpt-x")]   # the public model is always logged; the alias only when one was used

    client.put("/api/unified", json={"enabled": True, "gateways": [{"id": g["id"], "aliases": ["uni-alias"]}]})
    with Session(db.engine) as s:
        s.exec(delete(RequestLog).where(RequestLog.gateway_id == g["id"])); s.commit()
    u = "/unified/v1/chat/completions"
    for name in ("Al GW", "uni-alias", "gpt-x"):
        assert chat(u, name).status_code == 200, name
    assert logs(g["id"]) == [("real", None), ("real", "uni-alias"), ("real", "gpt-x")]   # gateway name = no alias; unified and gateway aliases are recorded
    client.put("/api/unified", json={"enabled": False, "gateways": []})


def test_request_log_records_api_type(client):
    with Session(db.engine) as s:
        ep = Endpoint(name="api-ep", base_url="http://fake/v1", status="online"); s.add(ep); s.commit(); s.refresh(ep)
        m = Model(endpoint_id=ep.id, upstream_id="up", capabilities=["chat"], max_slots=4, context_length=32000); s.add(m); s.commit(); s.refresh(m)
        ep_id, m_id = ep.id, m.id
    health.status[ep_id] = "online"
    slug = f"api-{time.time_ns()}"
    g = client.post("/api/gateways", json={"name": "Api GW", "slug": slug, "models": [{"public_name": "real", "members": [{"model_id": m_id}]}]}).json()
    base = f"/api/admin-gw/{slug}/v1"
    client.post(f"{base}/chat/completions", json={"model": "real", "messages": [{"role": "user", "content": "hi"}]})
    client.post(f"{base}/messages", json={"model": "real", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
    client.post(f"{base}/responses", json={"model": "real", "input": "hi"})
    assert [a for _, a in logs(g["id"], "api")] == ["openai", "anthropic", "codex"]
    assert client.get("/api/logs", params={"gateway_id": g["id"]}).json()[0]["api"] == "codex"   # newest first, field is in the log API
