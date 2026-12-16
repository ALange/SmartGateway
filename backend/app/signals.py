"""Free, objective quality signals of a captured conversation (no model needed).

`turn_flags` returns, per assistant turn (1-based ordinal), the reasons why that turn must not be trained on. A flagged turn and everything
after it is cut off by curate.py, so a conversation is only used up to its last clean turn.
"""
import json
import re
from typing import Optional

_CORRECTION = re.compile(
    r"(that'?s|this is|it'?s) (wrong|incorrect|not right|not what)|\b(wrong|incorrect)\b|not what i (asked|meant|wanted)|doesn'?t work|does not work|still (fail|broken|not work|error)"
    r"|try again|you (misunderstood|are wrong|were wrong)|\bnope\b|to nie to|nieprawda|źle|zle\b|nie działa|nie dziala|błędn|bledn|jeszcze raz|nadal (nie|błąd)", re.I)
_FENCE = re.compile(r"^\s*```(?:json)?\s*([\s\S]*?)\s*```\s*$")


def _text(c) -> str:
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
    return "" if c is None else str(c)


def _tool_schemas(tools) -> dict:
    out = {}
    for t in tools or []:
        fn = (t or {}).get("function") or {}
        if fn.get("name"):
            out[fn["name"]] = fn.get("parameters") or {}
    return out


def _call_problem(tc: dict, schemas: dict) -> Optional[str]:
    fn = tc.get("function") or {}
    name, raw = fn.get("name"), fn.get("arguments")
    if not name:
        return "bad_tool_call"
    if schemas and name not in schemas:
        return "unknown_tool"
    try:
        args = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
    except ValueError:
        return "bad_tool_args"
    if not isinstance(args, dict):
        return "bad_tool_args"
    sch = schemas.get(name) or {}
    if any(k not in args for k in sch.get("required") or []):
        return "missing_tool_arg"
    props = sch.get("properties")
    if props and sch.get("additionalProperties") is False and any(k not in props for k in args):
        return "unknown_tool_arg"
    return None


def turn_flags(rec: dict) -> dict[int, list[str]]:
    msgs = rec.get("messages") or []
    schemas = _tool_schemas(rec.get("tools"))
    meta = rec.get("meta") or {}
    rf = ((meta.get("params") or {}).get("response_format") or {}).get("type")
    flags: dict[int, list[str]] = {}
    seen_calls: set = set()
    ordinal = 0
    last = max((i for i, m in enumerate(msgs) if m.get("role") == "assistant"), default=-1)
    for i, m in enumerate(msgs):
        if m.get("role") != "assistant":
            continue
        ordinal += 1
        f: list[str] = []
        calls = m.get("tool_calls") or []
        body = _text(m.get("content")).strip()
        if not calls and len(body) < 2:
            f.append("empty_turn")
        for tc in calls:
            p = _call_problem(tc, schemas)
            if p:
                f.append(p)
            sig = ((tc.get("function") or {}).get("name"), re.sub(r"\s+", "", str((tc.get("function") or {}).get("arguments"))))
            if sig in seen_calls:
                f.append("repeated_call")   # the same call with the same arguments again: a loop, not progress
            seen_calls.add(sig)
        nxt = msgs[i + 1] if i + 1 < len(msgs) else None
        if nxt and nxt.get("role") == "user" and _CORRECTION.search(_text(nxt.get("content"))[:300]):
            f.append("user_correction")
        if i == last:
            if meta.get("finish_reason") == "length":
                f.append("cut_off")
            if rf in ("json_object", "json_schema") and not calls:
                m_ = _FENCE.match(body)
                try:
                    json.loads(m_.group(1) if m_ else body)
                except ValueError:
                    f.append("invalid_json")
        if f:
            flags[ordinal] = sorted(set(f))
    return flags
