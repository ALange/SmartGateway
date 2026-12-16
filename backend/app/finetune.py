"""Per-gateway capture of chat interactions as a fine-tuning dataset (OpenAI chat JSONL, one file per day and gateway).

Off by default. It stores prompts and answers in plaintext under DATA_DIR/finetune/<gateway slug>/, so it is opt-in per gateway
(Gateway.finetune). Writing is best effort: a failure is logged and never reaches the client.
"""
import copy
import json
import logging
import os
import random
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from typing import Iterator, Optional

from . import config

log = logging.getLogger("smartgateway.finetune")
DONE_FINISH = ("stop", "tool_calls")
PARAM_KEYS = ("temperature", "top_p", "max_tokens", "max_completion_tokens", "seed", "stop", "reasoning_effort", "response_format")
_lock = threading.Lock()
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")


def root() -> str:
    return os.path.join(config.DATA_DIR, "finetune")


SETS = ("raw", "curated", "rejected")   # raw = what was captured; curated / rejected = the result of curate.py (raw is never changed)


def _dir(slug: str, sub: str = "") -> str:
    base = os.path.join(root(), re.sub(r"[^a-z0-9._-]+", "_", slug.lower()) or "_")
    return os.path.join(base, sub) if sub and sub != "raw" else base


def normalize(raw: Optional[dict]) -> Optional[dict]:
    """Validated config (kept with enabled=False when capture is paused, so its settings survive), or None when there is none.
    Raises ValueError on bad input."""
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ValueError("finetune must be an object")
    try:
        rate = float(raw.get("sample_rate", 1.0))
        cap = int(raw.get("max_mb", 1024))
    except (TypeError, ValueError):
        raise ValueError("sample_rate must be a number and max_mb an integer")
    if not 0.0 <= rate <= 1.0:
        raise ValueError("sample_rate must be between 0 and 1")
    if not 1 <= cap <= 1024 * 1024:
        raise ValueError("max_mb must be between 1 and 1048576")
    return {"enabled": bool(raw.get("enabled")), "include_reasoning": bool(raw.get("include_reasoning", True)),
            "only_complete": bool(raw.get("only_complete", True)), "sample_rate": rate, "max_mb": cap,
            "curate": normalize_curate(raw.get("curate"))}


DEFAULT_RUBRIC = ("The goal is to make a smaller model better and stronger in all areas by learning from these answers. Reward a correct, helpful, "
                  "complete answer that follows the instructions exactly, reasons soundly where reasoning is needed, uses tools correctly, and is "
                  "clear and well organised. Penalise factual or logical errors, ignored instructions, padding, hedging without need, unsafe advice, "
                  "and answers that only repeat the prompt. Greetings and tests with no real task are worthless.")


def normalize_release(raw: Optional[dict]) -> dict:
    """Settings of the automatic dataset releases (release.py). Always a dict; `enabled` says whether they are built."""
    raw = raw or {}
    try:
        out = {"enabled": bool(raw.get("enabled", True)), "min_records": int(raw.get("min_records", 100)), "every_days": int(raw.get("every_days", 7)),
               "val_pct": int(raw.get("val_pct", 3)), "max_per_cluster": int(raw.get("max_per_cluster", 5))}
    except (TypeError, ValueError):
        raise ValueError("release settings must be integers")
    for k, lo, hi in (("min_records", 1, 10_000_000), ("every_days", 1, 365), ("val_pct", 0, 20), ("max_per_cluster", 1, 1000)):
        if not lo <= out[k] <= hi:
            raise ValueError(f"release {k} must be between {lo} and {hi}")
    return out


def normalize_curate(raw: Optional[dict]) -> Optional[dict]:
    """Settings of the daily curation (curate.py); kept with enabled=False when it is switched off. None when never configured."""
    if not raw:
        return None
    enabled = bool(raw.get("enabled"))
    try:
        gid, score, calls = int(raw.get("gateway_id") or 0), int(raw.get("min_score", 4)), int(raw.get("max_calls", 500))
        top = int(raw.get("keep_top_pct", 80))
    except (TypeError, ValueError):
        raise ValueError("curation: gateway_id, min_score, keep_top_pct and max_calls must be integers")
    model, rubric = str(raw.get("model") or "").strip(), str(raw.get("rubric") or "").strip()
    if enabled and (gid <= 0 or not model):
        raise ValueError("curation needs a judge gateway and one of its models")
    if not 1 <= score <= 5:
        raise ValueError("curation min_score must be between 1 and 5")
    if not 1 <= top <= 100:
        raise ValueError("curation keep_top_pct must be between 1 and 100")
    if not 1 <= calls <= 100000:
        raise ValueError("curation max_calls must be between 1 and 100000")
    if len(rubric) > 4000:
        raise ValueError("curation rubric is too long (4000 characters at most)")
    teachers = raw.get("teacher_models") or []
    if isinstance(teachers, str):
        teachers = [t for t in re.split(r"[,\n]", teachers)]
    teachers = [str(t).strip() for t in teachers if str(t).strip()][:50]
    return {"enabled": enabled, "gateway_id": gid, "model": model, "rubric": rubric or None, "min_score": score, "keep_top_pct": top, "max_calls": calls,
            "teacher_models": teachers, "scrub": bool(raw.get("scrub", True)), "release": normalize_release(raw.get("release"))}


def active(gw) -> Optional[dict]:
    """The gateway's capture config when capture is on (paused, missing or malformed counts as off)."""
    try:
        cfg = normalize(getattr(gw, "finetune", None))
    except ValueError:
        return None
    return cfg if cfg and cfg["enabled"] else None


def curation(gw) -> Optional[dict]:
    """The daily curation settings when capture and curation are both on."""
    cfg = active(gw)
    cur = cfg and cfg.get("curate")
    return cur if cur and cur["enabled"] else None


def snapshot(body: dict) -> dict:
    """Detached copy of the request as the model will see it, taken before lossy compression can rewrite it."""
    return copy.deepcopy({k: body.get(k) for k in ("messages", "tools", "tool_choice", *PARAM_KEYS) if body.get(k) is not None})


def build_record(cfg: dict, req: dict, message: dict, *, gateway: str, public_model: str, upstream_model: Optional[str],
                 rid: str, api: str, usage: Optional[dict], finish_reason: Optional[str], ts: Optional[float] = None) -> Optional[dict]:
    msgs = [m for m in (req.get("messages") or []) if isinstance(m, dict)]
    if not msgs:
        return None
    ans = {"role": "assistant", "content": message.get("content")}
    if message.get("tool_calls"):
        ans["tool_calls"] = message["tool_calls"]
    if cfg["include_reasoning"]:
        for k in ("reasoning_content", "reasoning"):
            if message.get(k):
                ans["reasoning_content"] = message[k]
                break
    if not ans["content"] and not ans.get("tool_calls"):
        return None
    rec: dict = {"messages": [*msgs, ans]}
    if req.get("tools"):
        rec["tools"] = req["tools"]
    rec["meta"] = {"ts": ts or time.time(), "id": rid, "gateway": gateway, "public_model": public_model, "upstream_model": upstream_model,
                   "api": api, "finish_reason": finish_reason, "usage": usage or {},
                   "params": {k: req[k] for k in PARAM_KEYS if k in req}}
    return rec


def wanted(cfg: dict, finish_reason: Optional[str]) -> bool:
    if cfg["only_complete"] and finish_reason not in DONE_FINISH:
        return False
    return cfg["sample_rate"] >= 1.0 or random.random() < cfg["sample_rate"]


def _size(d: str) -> int:
    return sum(os.path.getsize(os.path.join(d, f)) for f in os.listdir(d) if _DAY.match(f)) if os.path.isdir(d) else 0


def write(slug: str, rec: dict, max_mb: int) -> bool:
    """Append one record. False when the gateway's size cap is reached or the write failed (never raises)."""
    try:
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
        d = _dir(slug)
        day = datetime.fromtimestamp(rec["meta"]["ts"], timezone.utc).strftime("%Y-%m-%d")
        with _lock:
            os.makedirs(d, mode=0o700, exist_ok=True)
            if _size(d) + len(line.encode()) > max_mb * 1024 * 1024:
                log.warning("fine-tuning capture of '%s' stopped: size cap of %d MB reached", slug, max_mb)
                return False
            fd = os.open(os.path.join(d, day + ".jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
        return True
    except Exception as e:  # noqa: BLE001 - capture must never break serving
        log.warning("fine-tuning capture failed: %s", e)
        return False


def capture(gw, cfg: dict, req: dict, message: dict, *, finish_reason: Optional[str], **meta) -> bool:
    """Filter, build and write one record. Meant to run in a worker thread."""
    if not wanted(cfg, finish_reason):
        return False
    rec = build_record(cfg, req, message, gateway=gw.slug, finish_reason=finish_reason, **meta)
    return bool(rec) and write(gw.slug, rec, cfg["max_mb"])


def _files(slug: str, since: Optional[str] = None, until: Optional[str] = None, sub: str = "") -> list[str]:
    d = _dir(slug, sub)
    if not os.path.isdir(d):
        return []
    return [os.path.join(d, f) for f in sorted(os.listdir(d)) if _DAY.match(f) and (not since or f[:10] >= since) and (not until or f[:10] <= until)]


def stats(slug: str, sub: str = "") -> dict:
    files = _files(slug, sub=sub)
    records = 0
    for p in files:
        with open(p, "rb") as f:
            while chunk := f.read(1 << 20):
                records += chunk.count(b"\n")
    return {"files": len(files), "records": records, "bytes": sum(os.path.getsize(p) for p in files),
            "first_day": os.path.basename(files[0])[:10] if files else None, "last_day": os.path.basename(files[-1])[:10] if files else None}


def iter_export(slug: str, since: Optional[str] = None, until: Optional[str] = None, sub: str = "") -> Iterator[bytes]:
    for p in _files(slug, since, until, sub):
        with open(p, "rb") as f:
            while chunk := f.read(1 << 20):
                yield chunk


def clear(slug: str) -> int:
    d = _dir(slug)
    n = len(_files(slug))
    with _lock:
        shutil.rmtree(d, ignore_errors=True)
    return n


def prune(days: int, now: Optional[float] = None) -> int:
    """Delete day files older than `days` (0 = keep everything). Returns the number removed."""
    if days <= 0 or not os.path.isdir(root()):
        return 0
    cutoff = datetime.fromtimestamp((now or time.time()) - days * 86400, timezone.utc).strftime("%Y-%m-%d")
    removed = 0
    with _lock:
        for slug in os.listdir(root()):
            for d in (os.path.join(root(), slug, x) for x in ("", "curated", "rejected")):
                for f in os.listdir(d) if os.path.isdir(d) else []:
                    if re.match(r"^\d{4}-\d{2}-\d{2}\.", f) and f[:10] < cutoff:   # day files, and the curation markers next to them
                        os.remove(os.path.join(d, f))
                        removed += 1
    return removed
