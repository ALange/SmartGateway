import json
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app import config, db, finetune, proxy, retention
from app.main import app
from app.models import Endpoint, Model
from app.router import health


@pytest.fixture(scope="module")
def client():
    db.init_db()
    return TestClient(app)


class Fake:
    def __init__(self):
        self.status = 200
        self.finish = "stop"
        self.bodies = []
        self.reply = None   # fixed answer text (a judge verdict) instead of "Hello"


@pytest.fixture
def fake(monkeypatch):
    f = Fake()

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        f.bodies.append(body)
        if f.status != 200:
            return httpx.Response(f.status, text="boom")
        if body.get("stream"):
            ch = lambda d, fin=None: {"id": "c", "object": "chat.completion.chunk", "model": "up", "choices": [{"index": 0, "delta": d, "finish_reason": fin}]}
            parts = [ch({"role": "assistant", "reasoning_content": "think "}), ch({"reasoning_content": "hard"}), ch({"content": "Hel"}),
                     ch({"content": "lo"}, f.finish), {"id": "c", "choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 2}}]
            sse = "".join(f"data: {json.dumps(p)}\n\n" for p in parts) + "data: [DONE]\n\n"
            return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "model": "up",
                                         "choices": [{"index": 0, "message": {"role": "assistant", "content": f.reply or "Hello", "reasoning_content": "think hard"}, "finish_reason": f.finish}],
                                         "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}})

    monkeypatch.setattr(proxy, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return f


def make(client, ft=None, name=None, **model_kw):
    with Session(db.engine) as s:
        ep = Endpoint(name="ft-ep", base_url="http://fake/v1", status="online")
        s.add(ep); s.commit(); s.refresh(ep)
        m = Model(endpoint_id=ep.id, upstream_id="up", capabilities=["chat"], max_slots=8, context_length=32000)
        s.add(m); s.commit(); s.refresh(m)
        ep_id, m_id = ep.id, m.id
    health.status[ep_id] = "online"
    r = client.post("/api/gateways", json={"name": name or f"ft-{time.time_ns()}", "finetune": ft,
                                           "models": [{"public_name": "m", "members": [{"model_id": m_id}], **model_kw}]})
    assert r.status_code == 200, r.text
    return r.json()


def chat(client, gw, content="hi", **kw):
    return client.post(f"/api/admin-gw/{gw['slug']}/v1/chat/completions", json={"model": "m", "messages": [{"role": "user", "content": content}], **kw})


def lines(gw):
    out = []
    for chunk in finetune.iter_export(gw["slug"]):
        out += [json.loads(x) for x in chunk.decode().splitlines()]
    return out


def settle():
    time.sleep(0.3)   # the write runs in a background task


def test_off_by_default_writes_nothing(client, fake):
    gw = make(client)
    assert gw["finetune"] is None
    assert chat(client, gw).status_code == 200
    settle()
    assert lines(gw) == []


def test_non_stream_record(client, fake):
    gw = make(client, {"enabled": True})
    assert chat(client, gw, temperature=0.2, tools=[{"type": "function", "function": {"name": "f"}}]).status_code == 200
    settle()
    (rec,) = lines(gw)
    assert [m["role"] for m in rec["messages"]] == ["user", "assistant"]
    assert rec["messages"][-1] == {"role": "assistant", "content": "Hello", "reasoning_content": "think hard"}
    assert rec["tools"][0]["function"]["name"] == "f"
    assert rec["meta"]["params"]["temperature"] == 0.2 and rec["meta"]["finish_reason"] == "stop" and rec["meta"]["gateway"] == gw["slug"]
    assert "key" not in json.dumps(rec["meta"]).lower().replace("key_id", "")


def test_stream_record_and_system_prompt(client, fake):
    gw = make(client, {"enabled": True}, system_prompt="be brief")
    r = chat(client, gw, stream=True)
    assert r.status_code == 200 and "Hel" in r.text
    settle()
    (rec,) = lines(gw)
    assert [m["role"] for m in rec["messages"]] == ["system", "user", "assistant"]
    assert rec["messages"][-1]["content"] == "Hello" and rec["messages"][-1]["reasoning_content"] == "think hard"
    assert rec["meta"]["usage"]["completion_tokens"] == 2


def test_reasoning_can_be_left_out(client, fake):
    gw = make(client, {"enabled": True, "include_reasoning": False})
    chat(client, gw); settle()
    assert "reasoning_content" not in lines(gw)[0]["messages"][-1]


def test_failed_and_truncated_are_skipped(client, fake):
    gw = make(client, {"enabled": True})
    fake.status = 500
    chat(client, gw); fake.status = 200
    fake.finish = "length"
    chat(client, gw); chat(client, gw, stream=True)
    settle()
    assert lines(gw) == []
    gw2 = make(client, {"enabled": True, "only_complete": False})
    chat(client, gw2); settle()
    assert len(lines(gw2)) == 1


def test_sample_rate_zero_and_size_cap(client, fake):
    gw = make(client, {"enabled": True, "sample_rate": 0})
    chat(client, gw); settle()
    assert lines(gw) == []
    assert finetune.normalize({"enabled": True, "max_mb": 1})["max_mb"] == 1
    rec = {"messages": [{"role": "user", "content": "x"}], "meta": {"ts": time.time()}}
    assert finetune.write("capslug", rec, 1) is True
    big = {**rec, "messages": [{"role": "user", "content": "x" * (1024 * 1024)}]}
    assert finetune.write("capslug", big, 1) is False
    finetune.clear("capslug")


def test_only_the_chosen_gateway_captures(client, fake):
    a, b = make(client, {"enabled": True}), make(client)
    chat(client, a); chat(client, b); settle()
    assert len(lines(a)) == 1 and lines(b) == []
    assert not os.path.exists(finetune._dir(b["slug"]))


def test_anthropic_route_is_recorded_as_chat(client, fake):
    gw = make(client, {"enabled": True})
    r = client.post(f"/api/admin-gw/{gw['slug']}/v1/messages", json={"model": "m", "max_tokens": 50, "system": "sys", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    settle()
    (rec,) = lines(gw)
    assert [m["role"] for m in rec["messages"]] == ["system", "user", "assistant"] and rec["meta"]["api"] == "anthropic"


def test_pii_redaction_is_what_gets_recorded(client, fake):
    gw = make(client, {"enabled": True}, guardrails={"pii": {"mode": "redact", "types": ["email"]}})
    chat(client, gw, "mail me at john.doe@example.com"); settle()
    assert "john.doe@example.com" not in json.dumps(lines(gw))


def test_validation(client, fake):
    for bad in ({"enabled": True, "sample_rate": 2}, {"enabled": True, "max_mb": 0}, {"enabled": True, "sample_rate": "x"}):
        r = client.post("/api/gateways", json={"name": f"bad-{time.time_ns()}", "finetune": bad, "models": []})
        assert r.status_code == 400, bad
    off = finetune.normalize({"enabled": False, "sample_rate": 0.5})
    assert off["enabled"] is False and off["sample_rate"] == 0.5 and finetune.active(type("G", (), {"finetune": off})) is None   # paused: settings are kept
    assert finetune.normalize(None) is None


def test_api_stats_download_clear_and_prune(client, fake):
    gw = make(client, {"enabled": True})
    chat(client, gw); chat(client, gw, stream=True); settle()
    st = client.get(f"/api/gateways/{gw['id']}/finetune/stats").json()
    assert st["records"] == 2 and st["files"] == 1 and st["enabled"] is True
    d = client.get(f"/api/gateways/{gw['id']}/finetune/download")
    assert d.status_code == 200 and len(d.text.splitlines()) == 2
    assert client.get(f"/api/gateways/{gw['id']}/finetune/download?since=bad").status_code == 400
    old = os.path.join(finetune._dir(gw["slug"]), "2000-01-01.jsonl")
    open(old, "w").write("{}\n")
    assert retention.prune_once({"finetune_retention_days": 30})["finetune_files"] >= 1 and not os.path.exists(old)
    assert client.delete(f"/api/gateways/{gw['id']}/finetune").json()["deleted_files"] == 1
    assert client.get(f"/api/gateways/{gw['id']}/finetune/stats").json()["records"] == 0


def test_write_failure_does_not_break_the_response(client, fake, monkeypatch):
    gw = make(client, {"enabled": True})
    monkeypatch.setattr(config, "DATA_DIR", "/proc/nonexistent")
    r = chat(client, gw)
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Hello"
    settle()


def test_curation_validation_api_and_download_sets(client, fake):
    judge = make(client)
    gw = make(client, {"enabled": True, "curate": {"enabled": True, "gateway_id": judge["id"], "model": "m"}})
    assert gw["finetune"]["curate"]["gateway_id"] == judge["id"]
    bad = lambda c: client.post("/api/gateways", json={"name": f"b-{time.time_ns()}", "finetune": {"enabled": True, "curate": c}, "models": []}).status_code
    assert bad({"enabled": True, "gateway_id": judge["id"], "model": "nope"}) == 400
    assert bad({"enabled": True, "gateway_id": 99999, "model": "m"}) == 400
    capturing = make(client, {"enabled": True})
    assert bad({"enabled": True, "gateway_id": capturing["id"], "model": "m"}) == 400      # a judge that records its own prompts
    chat(client, gw); settle()
    st = client.get(f"/api/gateways/{gw['id']}/finetune/stats").json()
    assert st["records"] == 1 and st["curated"]["records"] == 0 and st["curating"] is False
    assert client.get(f"/api/gateways/{gw['id']}/finetune/download?set=nope").status_code == 400
    assert client.get(f"/api/gateways/{gw['id']}/finetune/download?set=curated").text == ""
    assert client.post(f"/api/gateways/{capturing['id']}/finetune/curate", json={}).status_code == 400
    assert client.post(f"/api/gateways/{gw['id']}/finetune/curate", json={"day": "bad"}).status_code == 400


def test_curation_end_to_end_through_a_judge_gateway(client, fake):
    judge = make(client)
    gw = make(client, {"enabled": True, "curate": {"enabled": True, "gateway_id": judge["id"], "model": "m", "min_score": 4}})
    day = "2020-03-04"
    d = finetune._dir(gw["slug"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, day + ".jsonl"), "w") as f:
        f.write(json.dumps({"messages": [{"role": "user", "content": "explain tcp"}, {"role": "assistant", "content": "TCP is..."}], "meta": {"id": "z1"}}) + "\n")
    fake.reply = '{"turns": [{"turn": 1, "score": 5, "tags": ["clear"], "reason": "good"}]}'
    assert client.post(f"/api/gateways/{gw['id']}/finetune/curate", json={"day": day}).status_code == 202   # (the test client drops its background task, so run it here)
    import asyncio
    from app import curate
    res = asyncio.run(curate.run_gateway(gw["slug"], finetune.active(type("G", (), {"finetune": gw["finetune"]}))["curate"], [day]))
    assert res[0]["complete"] and res[0]["kept"] == 1
    out = client.get(f"/api/gateways/{gw['id']}/finetune/download?set=curated").text.splitlines()
    assert len(out) == 1 and json.loads(out[0])["meta"]["curation"]["score"] == 5 and json.loads(out[0])["meta"]["curation"]["tags"] == ["clear"]
    assert any("tcp" in json.dumps(b).lower() and "fine-tuning dataset" in json.dumps(b) for b in fake.bodies)   # the judge got the rubric prompt
    assert finetune.prune(30) >= 3 and finetune.stats(gw["slug"], "curated")["records"] == 0   # old curation files follow the retention setting


def test_release_api(client, fake):
    judge = make(client)
    plain = make(client, {"enabled": True})
    assert client.post(f"/api/gateways/{plain['id']}/finetune/releases").status_code == 400
    gw = make(client, {"enabled": True, "curate": {"enabled": True, "gateway_id": judge["id"], "model": "m", "release": {"min_records": 2}}})
    assert client.get(f"/api/gateways/{gw['id']}/finetune/releases").json() == []
    r = client.post(f"/api/gateways/{gw['id']}/finetune/releases").json()
    assert r["built"] is False and "at least 2" in r["reason"]
    d = finetune._dir(gw["slug"], "curated")
    os.makedirs(d, exist_ok=True)
    recs = [{"messages": [{"role": "user", "content": f"unique subject {w} {w} {w}"}, {"role": "assistant", "content": "answer"}], "meta": {"id": w, "ts": time.time(), "curation": {"score": 5, "tags": []}}} for w in ("aa", "bb", "cc")]
    open(os.path.join(d, "2020-05-05.jsonl"), "w").write("".join(json.dumps(x) + "\n" for x in recs))
    open(os.path.join(d, "2020-05-05.state.json"), "w").write('{"done": true}')
    r = client.post(f"/api/gateways/{gw['id']}/finetune/releases").json()
    assert r["built"] and r["version"] == 1
    assert [m["version"] for m in client.get(f"/api/gateways/{gw['id']}/finetune/releases").json()] == [1]
    t = client.get(f"/api/gateways/{gw['id']}/finetune/releases/1/train.jsonl")
    v = client.get(f"/api/gateways/{gw['id']}/finetune/releases/1/val.jsonl")
    assert t.status_code == 200 and len((t.text + v.text).splitlines()) == 3
    assert client.get(f"/api/gateways/{gw['id']}/finetune/releases/1/secret.txt").status_code == 404
    assert client.get(f"/api/gateways/{gw['id']}/finetune/releases/7/train.jsonl").status_code == 404


def test_setup_api_pause_keep_settings_and_gateway_edit_leaves_it_alone(client, fake):
    gw = make(client)
    judge = make(client)
    assert gw["finetune"] is None
    assert all(o["id"] != gw["id"] for o in client.get("/api/finetune").json())            # no setup yet -> not listed
    cfg = {"enabled": True, "sample_rate": 0.5, "curate": {"enabled": True, "gateway_id": judge["id"], "model": "m", "keep_top_pct": 60}}
    o = client.put(f"/api/gateways/{gw['id']}/finetune/config", json=cfg).json()
    assert o["enabled"] and o["curation"] and o["config"]["curate"]["keep_top_pct"] == 60 and o["raw"]["records"] == 0
    assert [x["slug"] for x in client.get("/api/finetune").json() if x["id"] == gw["id"]] == [gw["slug"]]
    # editing the gateway itself (the old editor sends no finetune field) must not wipe or change the setup
    full = client.get(f"/api/gateways/{gw['id']}").json()
    body = {k: full[k] for k in ("name", "slug", "strategy", "queue_timeout", "max_retries")}
    body["models"] = [{"public_name": "m", "members": [{"model_id": full["models"][0]["members"][0]["model_id"]}]}]
    assert client.put(f"/api/gateways/{gw['id']}", json=body).status_code == 200
    assert client.get(f"/api/gateways/{gw['id']}/finetune").json()["config"]["sample_rate"] == 0.5
    # pause: capture stops, the settings stay
    paused = client.put(f"/api/gateways/{gw['id']}/finetune/config", json={**o["config"], "enabled": False}).json()
    assert paused["configured"] and not paused["enabled"] and not paused["curation"] and paused["config"]["curate"]["keep_top_pct"] == 60
    chat(client, gw); settle()
    assert lines(gw) == []
    # bad input and unusable judges are refused with a readable message
    assert client.put(f"/api/gateways/{gw['id']}/finetune/config", json={"enabled": True, "sample_rate": 3}).status_code == 400
    assert client.put(f"/api/gateways/{gw['id']}/finetune/config", json={"enabled": True, "curate": {"enabled": True, "gateway_id": gw["id"], "model": "m"}}).status_code == 400
    # remove deletes the setup and its data
    client.put(f"/api/gateways/{gw['id']}/finetune/config", json={"enabled": True})
    chat(client, gw); settle()
    assert len(lines(gw)) == 1
    assert client.delete(f"/api/gateways/{gw['id']}/finetune/setup").json()["deleted_files"] == 1
    assert client.get(f"/api/gateways/{gw['id']}/finetune").json()["configured"] is False and lines(gw) == []
    assert client.put("/api/gateways/99999/finetune/config", json={"enabled": True}).status_code == 404
