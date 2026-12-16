"""Removes personal data and secrets from a captured record before it is judged or released (reuses the guardrail detectors)."""
import copy
import re

from .guardrails import pii

KINDS = [k for k in pii.KINDS if k != "ip"]   # IP addresses are mostly examples in code and docs; redacting them would damage useful data
_ASSIGN = re.compile(r"(?i)\b((?:api[_-]?key|secret|token|passwd|password|authorization)[\"']?\s*[:=]\s*[\"']?)(?:Bearer\s+)?([A-Za-z0-9_\-./+=]{8,})")
_BEARER = re.compile(r"\b(Bearer\s+)[A-Za-z0-9_\-./+=]{16,}")


def _clean(text: str, red: "pii.Redactor", n: list) -> str:
    if not text:
        return text
    found = pii.scan(text, KINDS)
    if found:
        n[0] += len(found)
        text = red.apply(text, found)

    def assign(m):
        n[0] += 1
        return m.group(1) + "[SECRET]"
    text = _ASSIGN.sub(assign, text)
    return _BEARER.sub(lambda m: (n.__setitem__(0, n[0] + 1) or m.group(1) + "[SECRET]"), text)


def scrub_record(rec: dict) -> tuple[dict, int]:
    """(copy of the record without PII and secrets, number of replacements). Tool definitions and meta are left alone."""
    out = copy.deepcopy(rec)
    n, red = [0], pii.Redactor()
    for m in out.get("messages") or []:
        c = m.get("content")
        if isinstance(c, str):
            m["content"] = _clean(c, red, n)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    p["text"] = _clean(p["text"], red, n)
        if isinstance(m.get("reasoning_content"), str):
            m["reasoning_content"] = _clean(m["reasoning_content"], red, n)
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            if isinstance(fn.get("arguments"), str):
                fn["arguments"] = _clean(fn["arguments"], red, n)
    return out, n[0]
