import asyncio
import json
import os
import re
import time

import pytest

from app import curate, finetune, release, scrub, signals


def rec(msgs, rid, answer="A good answer.", tools=None, **meta):
    r = {"messages": [*msgs, {"role": "assistant", "content": answer}], "meta": {"id": rid, "ts": time.time(), "upstream_model": "big", **meta}}
    if tools:
        r["tools"] = tools
    return r


U = lambda t: {"role": "user", "content": t}
A = lambda t: {"role": "assistant", "content": t}
CALL = lambda name, args, i="c1": {"role": "assistant", "content": None, "tool_calls": [{"id": i, "type": "function", "function": {"name": name, "arguments": args}}]}
TOOLS = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object", "required": ["q"], "properties": {"q": {"type": "string"}}}}}]
CFG = {"enabled": True, "gateway_id": 1, "model": "m", "rubric": None, "min_score": 4, "keep_top_pct": 100, "max_calls": 500, "teacher_models": [], "scrub": True,
       "release": finetune.normalize_release({"min_records": 3})}


# ---------------------------------------------------------------- free filters and signals
def test_dedupe_keeps_the_longest_conversation_and_drops_prefixes_and_copies():
    r1 = rec([U("hi there")], "1", "Hello!")
    r2 = rec([U("hi there"), A("Hello!"), U("and then?")], "2", "Then this.")
    r3 = rec([U("hi there"), A("Hello!"), U("and then?"), A("Then this."), U("ok")], "3", "Fine.")
    r4 = rec([U("hi there")], "4", "Hello!")
    r5 = rec([U("something else")], "5")
    r6 = rec([U("hi there")], "6", "A different sample")
    keep, drop = curate.dedupe([r1, r2, r3, r4, r5, r6])
    assert keep == [2, 4, 5] and drop == {0: "duplicate", 1: "duplicate", 3: "duplicate"}


def test_prefilter():
    assert curate.prefilter(rec([U(" ")], "x")) == "too_short"
    assert curate.prefilter(rec([U("do it")], "x", "Error: boom")) == "empty_or_error"
    assert curate.prefilter(rec([U("do it")], "x", "Done, here you go.")) is None


def test_signals():
    f = signals.turn_flags(rec([U("find it"), CALL("search", "{}"), {"role": "tool", "tool_call_id": "c1", "content": "x"}], "1", tools=TOOLS))
    assert f == {1: ["missing_tool_arg"]}
    assert signals.turn_flags(rec([U("q"), CALL("search", "{not json")], "1", tools=TOOLS))[1] == ["bad_tool_args"]
    assert signals.turn_flags(rec([U("q"), CALL("nope", "{}")], "1", tools=TOOLS))[1] == ["unknown_tool"]
    loop = rec([U("q"), CALL("search", '{"q":"a"}'), {"role": "tool", "tool_call_id": "c1", "content": "Error: boom"}, CALL("search", '{"q": "a"}', "c2")], "1", tools=TOOLS)
    assert signals.turn_flags(loop) == {2: ["repeated_call"]}                      # an error alone is natural; repeating the same call is a loop
    corr = rec([U("q"), A("42"), U("that's wrong, try again")], "1", "Sorry, 43")
    assert signals.turn_flags(corr) == {1: ["user_correction"]}
    assert signals.turn_flags(rec([U("zadanie"), A("x1"), U("to nie to, jeszcze raz")], "1", "ok")) == {1: ["user_correction"]}
    assert signals.turn_flags(rec([U("q")], "1", "half an ans", finish_reason="length")) == {1: ["cut_off"]}
    js = rec([U("give json")], "1", "not json", params={"response_format": {"type": "json_object"}})
    assert signals.turn_flags(js) == {1: ["invalid_json"]}
    assert signals.turn_flags(rec([U("give json")], "1", '```json\n{"a":1}\n```', params={"response_format": {"type": "json_object"}})) == {}
    assert signals.turn_flags(rec([U("q")], "1", " ")) == {1: ["empty_turn"]}
    assert signals.turn_flags(rec([U("q"), CALL("search", '{"q":"a"}')], "1", tools=TOOLS, finish_reason="stop")) == {}


def test_scrub_removes_pii_and_secrets_but_keeps_code_ips():
    r = rec([U("mail john.doe@example.com, key sk-abcdefghijklmnopqrstuvwxyz123456, password=hunter2hunter2, server 10.0.0.1")], "1", "ok john.doe@example.com")
    r["messages"][1]["reasoning_content"] = "he is john.doe@example.com"
    out, n = scrub.scrub_record(r)
    blob = json.dumps(out)
    assert n >= 4 and "john.doe" not in blob and "sk-abc" not in blob and "hunter2" not in blob and "10.0.0.1" in blob
    assert "[EMAIL_1]" in out["messages"][0]["content"] and "john.doe" in json.dumps(r)   # the input is not modified


# ---------------------------------------------------------------- judge plumbing
def test_parse_verdicts_and_render():
    ok = curate.parse_verdicts('Sure {"turns":[{"turn":1,"score":4.4,"tags":["ok"],"reason":"fine"},{"turn":2,"score":9}]}', [1, 2])
    assert ok[1] == {"score": 4, "tags": ["ok"], "reason": "fine"} and ok[2]["score"] == 5
    assert curate.parse_verdicts('{"turns":[{"turn":1,"score":3}]}', [1, 2]) is None       # a missing turn makes the answer unusable
    assert curate.parse_verdicts("no json", [1]) is None and curate.parse_verdicts('{"turns":[{"turn":1,"score":"x"}]}', [1]) is None
    r = rec([U("q" * 30000), A("first"), U("followup"), A("second"), U("thanks!")], "x", "final")
    txt = curate.render(r, [2, 3])
    assert "[assistant] first" in txt and "[assistant - TURN 2] second" in txt and "[assistant - TURN 3] final" in txt   # the earlier turn is context only
    assert len(txt) < 25000 and curate.render(r, [1]).count("[after the judged turns") == 2   # evidence after the turn: the next two messages


def test_decide_cuts_at_the_first_bad_turn():
    r = rec([U("a"), A("one"), U("b"), A("two"), U("c"), A("three")], "x", "four")
    v = lambda *s: {i + 1: {"score": x, "tags": [f"t{i}"], "reason": f"r{i}"} for i, x in enumerate(s)}
    out, why = curate.decide(r, {}, v(5, 5, 2, 5), 4)
    assert len(out["messages"]) == 4
    assert out["messages"][-1]["content"] == "two" and out["meta"]["curation"]["truncated_at"] == 3 and why == "low_score"
    assert out["meta"]["curation"]["score"] == 5 and out["meta"]["curation"]["turn_scores"] == [5, 5]
    out, why = curate.decide(r, {2: ["user_correction"]}, v(5, 5, 5, 5), 4)
    assert len(out["messages"]) == 2 and why == "signal:user_correction"
    assert curate.decide(r, {}, v(2, 5, 5, 5), 4) == (None, "low_score")
    out, _ = curate.decide(r, {}, v(4, 5, 4, 5), 4)
    assert len(out["messages"]) == 7 and out["meta"]["curation"]["truncated_at"] is None and out["meta"]["curation"]["score"] == 4.5


# ---------------------------------------------------------------- one day
def fake_judge(seen=None):
    async def judge(messages):
        if seen is not None:
            seen.append(messages)
        wanted = [int(x) for x in re.search(r"exactly these turns: ([\d, ]+)\.", messages[0]["content"]).group(1).replace(" ", "").split(",")]
        body = messages[1]["content"]
        out = []
        for t in wanted:
            m = re.search(rf"\[assistant - TURN {t}\] (.*?)(?:\n\n|$)", body, re.S)
            out.append({"turn": t, "score": 1 if m and "bad" in m.group(1).lower() else 5, "tags": ["x"], "reason": "r"})
        return json.dumps({"turns": out})
    return judge


def write_day(slug, day, recs):
    d = finetune._dir(slug)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, day + ".jsonl"), "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in recs)


def lines(slug, sub, day=None):
    return [json.loads(x) for x in b"".join(finetune.iter_export(slug, since=day, until=day, sub=sub)).decode().splitlines()]


@pytest.fixture
def slug():
    s = f"cur-{time.time_ns()}"
    yield s
    finetune.clear(s)


def test_curate_day_judges_turns_truncates_and_scrubs(slug):
    day = "2020-01-02"
    multi = rec([U("question one"), A("good first"), U("mail me at a.b@example.com"), A("this is BAD"), U("ok")], "m", "good last")
    write_day(slug, day, [rec([U("question two")], "a", "great"), rec([U("question three")], "b", "bad answer"), multi, rec([U("hi")], "d", "Error: nope")])
    seen = []
    res = asyncio.run(curate.curate_day(slug, day, CFG, fake_judge(seen)))
    assert res["complete"] and res["kept"] == 2 and res["rejected"] == 2 and res["truncated"] == 1
    kept, rej = {r["meta"]["id"]: r for r in lines(slug, "curated")}, {r["meta"]["id"]: r for r in lines(slug, "rejected")}
    assert set(kept) == {"a", "m"} and set(rej) == {"b", "d"}
    assert [m["content"] for m in kept["m"]["messages"]][-1] == "mail me at [EMAIL_1]" or kept["m"]["messages"][-1]["content"] == "good first"
    assert kept["m"]["messages"][-1]["content"] == "good first" and kept["m"]["meta"]["curation"]["truncated_at"] == 2
    assert rej["b"]["meta"]["curation"]["reason"] == "low_score" and rej["d"]["meta"]["curation"]["reason"] == "empty_or_error"
    assert "a.b@example.com" not in json.dumps(seen) and "a.b@example.com" not in json.dumps(kept)     # the judge never sees the raw data
    assert len(lines(slug, "raw")) == 4 and curate.is_done(slug, day)
    assert len(seen) == 3          # 'multi' has 3 assistant turns in ONE call


def test_flagged_turn_is_not_judged_and_cuts_the_conversation(slug):
    day = "2020-01-03"
    r = rec([U("find"), CALL("search", '{"q":"a"}'), {"role": "tool", "tool_call_id": "c1", "content": "res"}, A("here"), U("that's wrong")], "s", "sorry", tools=TOOLS)
    write_day(slug, day, [r])
    seen = []
    res = asyncio.run(curate.curate_day(slug, day, CFG, fake_judge(seen)))
    # turns: 1 = tool call (ok), 2 = "here" (the user said it is wrong -> flagged), 3 = "sorry" is after it and never judged
    assert res["kept"] == 1 and len(seen) == 1 and "TURN 2" not in seen[0][0]["content"].split("Judge exactly these turns: ")[1][:6]
    out = lines(slug, "curated")[0]
    assert out["messages"][-1].get("tool_calls") and out["meta"]["curation"]["cut_reason"] == "signal:user_correction"


def test_judge_failure_is_retried_without_paying_twice_and_changed_rubric_rejudges(slug):
    day = "2020-01-04"
    write_day(slug, day, [rec([U("question one")], "a", "ok"), rec([U("question two")], "b", "ok2"), rec([U("question three")], "c", "ok3")])
    fail, calls = {"on": True}, []
    good = fake_judge(calls)

    async def judge(messages):
        if fail["on"] and "question three" in messages[1]["content"]:
            calls.append("fail")
            raise RuntimeError("down")
        return await good(messages)

    res = asyncio.run(curate.curate_day(slug, day, CFG, judge))
    assert not res["complete"] and res["judge_errors"] == 1 and not curate.is_done(slug, day)
    assert {r["meta"]["id"] for r in lines(slug, "curated")} == {"a", "b"}
    fail["on"] = False
    calls.clear()
    res = asyncio.run(curate.curate_day(slug, day, CFG, judge))
    assert res["complete"] and len(calls) == 1 and res["kept"] == 3
    calls.clear()
    asyncio.run(curate.curate_day(slug, day, {**CFG, "rubric": "something new"}, judge))
    assert len(calls) == 3          # a new rubric means new verdicts


def test_percentile_call_cap_and_teacher_filter(slug):
    day = "2020-01-05"
    recs = [rec([U(f"distinct question number {i}")], f"r{i}", "fine " * (i + 1)) for i in range(25)]
    recs[0]["meta"]["upstream_model"] = "small"
    write_day(slug, day, recs)
    asyncio.run(curate.curate_day(slug, day, {**CFG, "teacher_models": ["big"]}, fake_judge()))
    rej = {r["meta"]["id"]: r["meta"]["curation"]["reason"] for r in lines(slug, "rejected")}
    assert rej == {"r0": "not_teacher"} and len(lines(slug, "curated")) == 24
    finetune.clear(slug)
    write_day(slug, day, recs)
    n = []

    async def j(messages):
        n.append(1)
        return await fake_judge()(messages)

    res = asyncio.run(curate.curate_day(slug, day, {**CFG, "keep_top_pct": 40, "max_calls": 20}, j))
    assert len(n) == 20 and res["kept"] == 8         # 20 judged, all equal -> 40% of 20 kept; 5 were over the call cap
    reasons = sorted(r["meta"]["curation"]["reason"] for r in lines(slug, "rejected"))
    assert reasons.count("not_judged_cap") == 5 and reasons.count("below_percentile") == 12
    day2 = "2020-01-06"                                # a small day is not cut by percentile
    write_day(slug, day2, recs[:5])
    assert asyncio.run(curate.curate_day(slug, day2, {**CFG, "keep_top_pct": 20}, fake_judge()))["kept"] == 5


def test_run_gateway_picks_closed_days_only(slug):
    today = time.strftime("%Y-%m-%d", time.gmtime())
    yesterday = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
    write_day(slug, today, [rec([U("hello world")], "t")])
    write_day(slug, yesterday, [rec([U("hello again")], "y")])
    write_day(slug, "2020-01-02", [rec([U("old one")], "o")])
    assert curate.closed_days(slug) == [yesterday]
    res = asyncio.run(curate.run_gateway(slug, CFG, judge=fake_judge()))
    assert [r["day"] for r in res] == [yesterday] and asyncio.run(curate.run_gateway(slug, CFG, judge=fake_judge())) == []   # done days are skipped
    assert asyncio.run(curate.run_gateway(slug, CFG, ["2020-01-02"], fake_judge()))[0]["day"] == "2020-01-02"


# ---------------------------------------------------------------- config
def test_normalize_curate():
    ok = finetune.normalize({"enabled": True, "curate": {"enabled": True, "gateway_id": 3, "model": "m", "teacher_models": "a, b\nc"}})["curate"]
    assert ok["min_score"] == 4 and ok["keep_top_pct"] == 80 and ok["max_calls"] == 500 and ok["scrub"] and ok["teacher_models"] == ["a", "b", "c"]
    assert ok["release"] == {"enabled": True, "min_records": 100, "every_days": 7, "val_pct": 3, "max_per_cluster": 5}
    assert finetune.normalize(finetune.normalize({"enabled": True, "curate": ok}))["curate"] == ok     # idempotent
    assert finetune.normalize({"enabled": True, "curate": {"enabled": False, "keep_top_pct": 60}})["curate"]["enabled"] is False
    assert finetune.curation(type("G", (), {"finetune": {"enabled": True, "curate": {"enabled": False}}})) is None
    for bad in ({"enabled": True, "model": "m"}, {"enabled": True, "gateway_id": 1, "model": "m", "min_score": 9}, {"enabled": True, "gateway_id": 1, "model": "m", "keep_top_pct": 0},
                {"enabled": True, "gateway_id": 1, "model": "m", "release": {"val_pct": 50}}):
        with pytest.raises(ValueError):
            finetune.normalize({"enabled": True, "curate": bad})


# ---------------------------------------------------------------- releases
def curated_day(slug, day, recs):
    """Pretend a day was curated: write the curated file and the done marker."""
    for r in recs:
        r.setdefault("meta", {})["curation"] = {"score": r["meta"].pop("score", 5), "tags": ["t"], "turn_scores": [5], "truncated_at": None}
    d = finetune._dir(slug, "curated")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, day + ".jsonl"), "w").write("".join(json.dumps(r) + "\n" for r in recs))
    open(os.path.join(d, day + ".state.json"), "w").write(json.dumps({"done": True}))


def test_simhash_clusters_near_duplicates():
    t = lambda text: release.simhash(release._prompt_text(rec([U(text)], "x")))
    a, b = t("please summarise the quarterly report for team number 12 and list the risks"), t("please summarise the quarterly report for team number 57 and list the risks")
    c = t("write a haiku about the autumn sea and an old lighthouse keeper")
    assert a == b and release.clusters([a, b, c]) == [0, 0, 2]


def test_release_dedupes_caps_clusters_splits_and_versions(slug):
    rc = finetune.normalize_release({"min_records": 5, "val_pct": 20, "max_per_cluster": 2})
    distinct = [rec([U(f"completely different topic {w} about {w * 3}")], f"d{i}", f"answer {i}", score=4 + (i % 2) * 0.5) for i, w in enumerate(["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"])]
    templated = [rec([U(f"please summarise the quarterly report for team number {i} and list the risks")], f"t{i}", f"sum {i}", score=3 + i * 0.1) for i in range(6)]
    curated_day(slug, "2020-02-01", distinct[:5] + templated[:3])
    curated_day(slug, "2020-02-02", distinct[5:] + templated[3:] + [dict(distinct[0])])     # the same record again on the next day
    out = release.build(slug, rc)
    assert out["built"] and out["version"] == 1
    m = out["manifest"]
    assert m["counts"]["curated_in"] == 17 and m["counts"]["after_dedupe"] == 16 and m["counts"]["after_cluster_cap"] == 12      # 10 distinct + 2 of the 6 templated
    assert m["counts"]["train"] + m["counts"]["val"] == 12 and m["first_day"] == "2020-02-01" and m["last_day"] == "2020-02-02"
    d = os.path.join(release.releases_dir(slug), "v1")
    train = [json.loads(x) for x in open(os.path.join(d, "train.jsonl"))]
    val = [json.loads(x) for x in open(os.path.join(d, "val.jsonl"))]
    meta = [json.loads(x) for x in open(os.path.join(d, "meta.jsonl"))]
    assert len(train) + len(val) == 12 == len(meta) and set(train[0]) == {"messages"}
    assert {x["id"] for x in meta if x["set"] == "train"}.isdisjoint({x["id"] for x in meta if x["set"] == "val"})
    kept_templated = {x["id"] for x in meta if x["id"].startswith("t")}
    assert kept_templated == {"t5", "t4"}                                       # the best-scored two of the cluster
    assert release.build(slug, rc)["version"] == 2                              # deterministic split, new version number
    meta2 = [json.loads(x) for x in open(os.path.join(release.releases_dir(slug), "v2", "meta.jsonl"))]
    assert {(x["id"], x["set"]) for x in meta2} == {(x["id"], x["set"]) for x in meta}
    assert [r["version"] for r in release.list_releases(slug)] == [1, 2]
    assert release.file_path(slug, 1, "train.jsonl") and release.file_path(slug, 1, "../x") is None and release.file_path(slug, 9, "train.jsonl") is None


def test_release_too_small_and_due(slug):
    rc = finetune.normalize_release({"min_records": 5, "every_days": 7})
    assert release.due(slug, rc) is False
    curated_day(slug, "2020-02-01", [rec([U(f"distinct topic {w} {w}")], f"x{w}", "a") for w in ("one", "two")])
    assert release.due(slug, rc) is False                                       # fewer than min_records curated
    assert release.build(slug, rc)["built"] is False and not os.path.exists(release.releases_dir(slug))
    curated_day(slug, "2020-02-02", [rec([U(f"another unique subject {w} {w}")], f"y{w}", "a") for w in ("three", "four", "five", "six")])
    assert release.due(slug, rc) is True
    assert release.build(slug, rc)["built"]
    assert release.due(slug, rc) is False                                       # nothing new since, and not a week yet
    assert release.due(slug, rc, now=time.time() + 8 * 86400) is False          # a week later but still no new curated day
    curated_day(slug, "2020-02-03", [rec([U("a brand new subject entirely")], "z", "a")])
    assert release.due(slug, rc, now=time.time() + 8 * 86400) is True
    assert release.due(slug, {**rc, "enabled": False}) is False
