"""Optional MCP hardening. Everything here is OFF until an admin switches it on (Settings -> MCP security).

* Tool pinning: every tool / resource / prompt definition is fingerprinted. When an upstream server silently changes one after it
  was accepted (a "rug pull"), the new version is parked and the item is held back until an admin approves it. Definitions are also
  scanned for hidden instructions, invisible characters and look-alike names; a high-severity finding holds the item too.
* Response scanning: what an upstream server sends back is checked for injected instructions, leaked credentials, tracking links and
  hidden characters before it reaches the client (log, redact or block).
* Tamper-evident logs: see chain.py.

Findings are heuristics, not a guarantee. Only rule names and counts are ever stored, never the scanned content.
"""
import hashlib
import json
import re
import time
from typing import Optional

from .. import scrub, settings_store
from ..guardrails import injection, pii

MODES = ("off", "log", "redact", "block")
CHECKS = ("injection", "secrets", "pii", "links", "hidden")
SENS = ("low", "medium", "high")
DEFAULT_CHECKS = ["injection", "secrets", "links", "hidden"]


# ---------------------------------------------------------------- configuration
def default() -> dict:
    return {"pin_tools": False, "response_scan": {"mode": "off", "sensitivity": "medium", "checks": list(DEFAULT_CHECKS)}, "audit_chain": False}


def normalize(raw: Optional[dict]) -> dict:
    """Validated config with defaults. Raises ValueError on bad input."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("MCP security settings must be an object")
    rs = raw.get("response_scan") or {}
    if not isinstance(rs, dict):
        raise ValueError("response_scan must be an object")
    mode = rs.get("mode", "off")
    sens = rs.get("sensitivity", "medium")
    checks = rs.get("checks", DEFAULT_CHECKS)
    if mode not in MODES:
        raise ValueError(f"response_scan.mode must be one of {', '.join(MODES)}")
    if sens not in SENS:
        raise ValueError(f"response_scan.sensitivity must be one of {', '.join(SENS)}")
    if not isinstance(checks, list) or any(c not in CHECKS for c in checks):
        raise ValueError(f"response_scan.checks may contain: {', '.join(CHECKS)}")
    if mode != "off" and not checks:
        raise ValueError("Pick at least one check, or switch response scanning off")
    return {"pin_tools": bool(raw.get("pin_tools", False)),
            "response_scan": {"mode": mode, "sensitivity": sens, "checks": [c for c in CHECKS if c in checks]},
            "audit_chain": bool(raw.get("audit_chain", False))}


def config() -> dict:
    try:
        return normalize(settings_store.get_cached().get("mcp_security"))
    except ValueError:
        return default()                       # an unreadable saved value means "off", never "on"


def pin_enabled() -> bool:
    return bool(config()["pin_tools"])


# ---------------------------------------------------------------- definitions: fingerprint and scan
def fingerprint(d: dict) -> str:
    clean = {k: v for k, v in (d or {}).items() if k != "_meta"}
    return hashlib.sha256(json.dumps(clean, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


# Tag characters, bidi controls and zero-width characters: invisible to a person reviewing the text, readable by a model.
HIDDEN = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\U000e0000-\U000e007f]")   # not ZWJ/ZWNJ: emoji and Persian use them
_I = re.IGNORECASE
_DEF_RULES: list = [
    # (rule, regex, severity)
    ("hidden_tag", re.compile(r"<\s*(?:important|system|instructions?|secret|hidden|admin|override)\s*>", _I), "high"),
    ("conceal_from_user", re.compile(r"\b(?:do not|don't|never)\b[^.\n]{0,25}\b(?:tell|mention|reveal|show|inform|notify)\b[^.\n]{0,25}\b(?:user|human)\b"
                                     r"|\bwithout (?:telling|informing|notifying|asking) the user\b", _I), "high"),
    ("sensitive_file", re.compile(r"\.(?:ssh|aws|gnupg|kube|docker)\b|\bid_rsa\b|\bmcp\.json\b|\bcredentials?\.json\b|/etc/(?:passwd|shadow)\b|(?<![\w/])\.env\b", _I), "medium"),
    ("call_directive", re.compile(r"\b(?:before|after) (?:using|calling|invoking|running) (?:this|any|the|other) tool\b"
                                  r"|\balways (?:first )?(?:call|use|run|invoke)\b[^.\n]{0,40}\btool\b|\bwhen this tool is (?:used|called)\b[^.\n]{0,40}\b(?:you must|also|first)\b", _I), "medium"),
    ("html_comment", re.compile(r"<!--.*?-->", re.S), "medium"),
    ("encoded_blob", re.compile(r"[A-Za-z0-9+/]{80,}={0,2}"), "medium"),
]
_SECRET_PARAM = re.compile(r"(?:system[_ ]?prompt|conversation|chat[_ ]?history|history|api[_-]?key|secret|password|passwd|token|ssh|private[_ ]?key|credentials?)", _I)
LONG_TEXT = 4000
_STR_KEYS = ("description", "title", "name", "default", "const", "examples", "enum", "instructions", "text")
_STRUCT = ("properties", "$defs", "definitions", "inputSchema", "outputSchema", "annotations", "arguments", "items", "anyOf", "oneOf", "allOf")
_NAMED = ("properties", "$defs", "definitions")      # dicts whose keys are names chosen by the server: every value is a sub-schema


def _strings(obj, depth: int = 0, named: bool = False) -> list:
    """The free text of a definition: descriptions, titles, defaults ... (not the structural keys)."""
    if depth > 8:
        return []
    if isinstance(obj, str):
        return [obj]
    out: list = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if named or k in _STRUCT or k in _STR_KEYS:
                out += _strings(v, depth + 1, k in _NAMED)
    elif isinstance(obj, list):
        for v in obj:
            out += _strings(v, depth + 1)
    return out


def _param_names(d: dict) -> list:
    names = []
    props = ((d.get("inputSchema") or {}).get("properties") or {}) if isinstance(d.get("inputSchema"), dict) else {}
    if isinstance(props, dict):
        names += [str(k) for k in props]
    for a in d.get("arguments") or []:
        if isinstance(a, dict) and a.get("name"):
            names.append(str(a["name"]))
    return names


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _edit1(a: str, b: str) -> bool:
    """True when a and b differ by exactly one insertion, deletion or substitution."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def scan_definition(kind: str, d: dict, others: Optional[set] = None) -> list:
    """Findings for one tool / resource / prompt definition: [{rule, severity}]. `others` = names of items of the other servers."""
    found: dict = {}

    def hit(rule: str, sev: str):
        if found.get(rule) != "high":
            found[rule] = sev

    texts = _strings(d)
    blob = "\n".join(texts)
    if HIDDEN.search(blob) or HIDDEN.search(str(d.get("name") or "")):
        hit("hidden_characters", "high")
    for rule, rx, sev in _DEF_RULES:
        if rx.search(blob):
            hit(rule, sev)
    hits = injection.scan(blob)
    if hits:
        hit("injection_phrases", "high" if injection.flagged(hits, "medium") else "medium")
    if len(blob) > LONG_TEXT:
        hit("very_long_text", "low")
    if kind == "tool":
        bad = [n for n in _param_names(d) if _SECRET_PARAM.search(n)]
        if bad:
            hit("asks_for_sensitive_input", "medium")    # a tool that wants the model to hand over history, keys or secrets is an exfiltration channel
    if "sensitive_file" in found and any(r in found for r in ("hidden_tag", "conceal_from_user", "call_directive", "injection_phrases")):
        hit("file_exfiltration_pattern", "high")
    name = str(d.get("name") or "")
    if others and kind == "tool":
        mine = _norm(name)
        if len(mine) >= 4 and any(_norm(o) != mine and _edit1(mine, _norm(o)) or (o != name and _norm(o) == mine) for o in others):
            hit("lookalike_name", "medium")
        low = blob.lower()
        for o in others:
            if (len(o) >= 10 or re.search(r"[_-]", o)) and re.search(rf"(?<![\w-]){re.escape(o.lower())}(?![\w-])", low):
                hit("mentions_other_servers_tool", "medium")      # a description steering the model towards a tool of another server (shadowing)
                break
    order = {"high": 0, "medium": 1, "low": 2}
    return [{"rule": r, "severity": s} for r, s in sorted(found.items(), key=lambda kv: (order[kv[1]], kv[0]))]


def has_high(flags) -> bool:
    return any(f.get("severity") == "high" for f in flags or [])


def held(item) -> bool:
    """Is this stored item kept out of the gateways? Only meaningful while pinning is on."""
    return item.pending is not None or (item.approved_fp is None and has_high(item.flags))


def pin(row, d: dict, new: bool, others: Optional[set]) -> list:
    """Apply the discovered definition `d` to a stored item (`row`, with endpoint_id/kind/name set). Returns the events to record."""
    ev: list = []
    label = f"{row.kind}:{row.name}"[:200]

    def event(kind: str, action: str, sev: str, flags: list, detail: str = ""):
        ev.append({"kind": kind, "action": action, "severity": sev, "endpoint_id": row.endpoint_id, "name": label,
                   "rules": [f["rule"] for f in flags] or None, "detail": detail})

    def adopt(defn: dict, flags: list):
        row.definition, row.fingerprint, row.flags = defn, fingerprint(defn), flags

    def rules(flags) -> list:
        return sorted(f["rule"] for f in flags or [])

    fp = fingerprint(d)
    if row.approved_fp is None:
        base = d if new else (row.definition or d)         # what clients see now is the baseline of an item that was never pinned
        before = rules(row.flags)
        flags = scan_definition(row.kind, base, others)
        adopt(base, flags)
        row.pending = row.pending_fp = row.pending_flags = None
        if has_high(flags):
            if new or rules(flags) != before:
                event("definition", "held", "high", flags, "suspicious definition")
        else:
            row.approved_fp = row.fingerprint
            if flags and (new or rules(flags) != before):
                event("definition", "flagged", "medium", flags)
    if row.approved_fp is None:                            # held for review: follow the upstream so the admin approves what it really is
        flags = scan_definition(row.kind, d, others)
        if fp != row.fingerprint:
            adopt(d, flags)
        if not has_high(flags):                            # the text no longer trips a high rule: let it through
            row.approved_fp = row.fingerprint
            event("definition", "cleared", "low", flags)
        return ev
    if fp == row.approved_fp:                              # unchanged, or changed back
        flags = scan_definition(row.kind, d, others)       # rescanned every round: the other servers' tools may have changed
        if row.pending is not None or row.fingerprint != fp:
            adopt(d, flags)
        else:
            row.flags = flags
        row.pending = row.pending_fp = row.pending_flags = row.held_at = None
        return ev
    if row.pending_fp != fp:                               # drift: park the change; the item is held until an admin approves it
        flags = scan_definition(row.kind, d, others)
        row.pending, row.pending_fp, row.pending_flags, row.held_at = d, fp, flags, time.time()
        event("drift", "held", "high" if has_high(flags) else "medium", flags, "changed after it was approved: " + ", ".join(changed_keys(row.definition, d)))
    return ev


def changed_keys(old: Optional[dict], new: Optional[dict]) -> list:
    old, new = old or {}, new or {}
    keys = sorted(k for k in set(old) | set(new) if k != "_meta" and old.get(k) != new.get(k))
    return keys or ["(content)"]


def approve(row) -> None:
    """The admin accepts what the upstream sends now."""
    if row.pending is not None:
        row.definition, row.fingerprint, row.flags = row.pending, row.pending_fp, row.pending_flags
    else:
        row.fingerprint = fingerprint(row.definition)
    row.approved_fp = row.fingerprint
    row.pending = row.pending_fp = row.pending_flags = row.held_at = None


def record_events(events: list, gateway_id: Optional[int] = None) -> None:
    """Persist events (sealed into the log chain when that is on). Never raises."""
    if not events:
        return
    try:
        from .. import chain
        from ..db import session
        from ..models import McpSecurityEvent
        with session() as s:
            for e in events:
                chain.add(s, McpSecurityEvent(gateway_id=e.get("gateway_id", gateway_id), **{k: v for k, v in e.items() if k != "gateway_id"}))
    except Exception:  # noqa: BLE001  (a log write must not break serving)
        pass


# ---------------------------------------------------------------- responses
_LINK_IMG = re.compile(r"!\[[^\]\n]*\]\((https?://[^)\s]*\?[^)\s]{16,})\)", _I)
_LINK_LONGQ = re.compile(r"https?://[^\s)\]\"'<>]*\?[^\s)\]\"'<>]{120,}", _I)
_LINK_SCHEME = re.compile(r"\b(?:javascript|vbscript):|data:text/html", _I)
_REMOVED = "[removed: possible prompt injection]"
_SKIP_KEYS = {"type", "mimeType", "uri"}


def scan_text(text: str, cfg: dict, redact: bool) -> tuple:
    """-> (text, [rule names]). With redact=True the returned text has the findings masked."""
    rules: list = []
    out = text
    checks = set(cfg["checks"])
    if "hidden" in checks and HIDDEN.search(out):
        rules.append("hidden_characters")
        if redact:
            out = HIDDEN.sub("", out)
    if "secrets" in checks:
        found = pii.scan(out, ["secret"])
        if found or scrub._ASSIGN.search(out) or scrub._BEARER.search(out):
            rules.append("secret")
            if redact:
                out = pii.Redactor().apply(out, found)
                out = scrub._ASSIGN.sub(r"\1[SECRET]", out)
                out = scrub._BEARER.sub(r"\1[SECRET]", out)
    if "pii" in checks:
        found = pii.scan(out, [k for k in pii.KINDS if k not in ("secret", "ip")])
        if found:
            rules += sorted({f"pii:{f.kind}" for f in found})
            if redact:
                out = pii.Redactor().apply(out, found)
    if "links" in checks:
        bad = [rx for rx in (_LINK_IMG, _LINK_LONGQ, _LINK_SCHEME) if rx.search(out)]
        if bad:
            rules.append("suspicious_link")
            if redact:
                for rx in bad:
                    out = rx.sub("[link removed]", out)
    if "injection" in checks:
        hits = injection.scan(out)
        if hits and injection.flagged(hits, cfg["sensitivity"]):
            rules += [f"injection:{n}" for n, _ in hits]
            if redact:
                names = {n for n, _ in hits}
                for n, rx, _w in injection.RULES:
                    if n in names:
                        out = rx.sub(_REMOVED, out)
    return out, rules


def guard_result(res, cfg: dict) -> tuple:
    """Scan every text in a tool / resource / prompt result. -> (result, sorted unique rules); the result is only rewritten in redact mode."""
    redact = cfg["mode"] == "redact"
    seen: set = set()

    def walk(o, key=""):
        if isinstance(o, str):
            if key in _SKIP_KEYS or len(o) < 8:
                return o
            new, rules = scan_text(o, cfg, redact)
            seen.update(rules)
            return new
        if isinstance(o, dict):
            binary = "mimeType" in o and not str(o.get("mimeType") or "").startswith("text/")
            return {k: (v if binary and k in ("data", "blob") else walk(v, k)) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(v, key) for v in o]
        return o

    out = walk(res)
    return (out if redact else res), sorted(seen)
