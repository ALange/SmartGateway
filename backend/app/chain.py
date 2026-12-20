"""Tamper-evident logs: each sealed row carries a keyed hash (HMAC) over its own content and the hash of the row before it.

Editing a row, deleting one from the middle, or reordering rows breaks the chain and `verify` reports where. The key is derived
from the instance secret, so someone who can only write to the database cannot recompute the hashes. What a chain cannot show
is that the newest rows were cut off: note the `head` hash from time to time (or export it) to catch that.

Off by default: rows are written exactly as before until an admin switches it on. Rows written while it was off are not sealed.
"""
import hashlib
import hmac
import json
import threading
from typing import Optional

from sqlmodel import select

from . import crypto
from .db import session
from .models import AuditEvent, McpCallLog, McpSecurityEvent

TABLES = {
    "audit": (AuditEvent, ["ts", "actor", "ip", "action", "target_type", "target_id", "method", "path", "status", "fields", "summary"]),
    "mcp_calls": (McpCallLog, ["ts", "gateway_id", "key_id", "endpoint_id", "method", "name", "ok", "total_ms", "error"]),
    "mcp_security": (McpSecurityEvent, ["ts", "kind", "action", "severity", "gateway_id", "endpoint_id", "name", "rules", "detail"]),
}
_BY_TABLE = {cls.__tablename__: (key, fields) for key, (cls, fields) in TABLES.items()}
_lock = threading.Lock()
BATCH = 2000


def enabled() -> bool:
    from .mcp import security
    return bool(security.config()["audit_chain"])


def digest(row, prev: str) -> str:
    _, fields = _BY_TABLE[row.__tablename__]
    payload = json.dumps([row.id, prev, *[getattr(row, f) for f in fields]], sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(crypto.derive_key("sg-log-chain-v1"), payload.encode(), hashlib.sha256).hexdigest()


def _head(s, cls) -> str:
    last = s.exec(select(cls.row_hash).where(cls.row_hash != "").order_by(cls.id.desc()).limit(1)).first()
    return last or ""


def add(s, row) -> None:
    """Save `row` and commit; sealed into its table's chain when the feature is on."""
    if not enabled():
        s.add(row)
        s.commit()
        return
    with _lock:                       # one writer at a time, so two rows never share a predecessor
        prev = _head(s, type(row))
        s.add(row)
        s.flush()                     # the id is part of the hash
        row.prev_hash = prev
        row.row_hash = digest(row, prev)
        s.add(row)
        s.commit()


def verify(key: str) -> dict:
    """Walk one chain in id order. -> {table, sealed, unsealed_inside, ok, broken_at, reason, head}."""
    cls = TABLES[key][0]
    out: dict = {"table": key, "sealed": 0, "unsealed_inside": 0, "ok": True, "broken_at": None, "reason": "", "head": ""}
    prev_hash: Optional[str] = None
    last = 0
    while True:
        with session() as s:
            rows = s.exec(select(cls).where(cls.id > last).order_by(cls.id).limit(BATCH)).all()
        if not rows:
            break
        for r in rows:
            last = r.id
            if not r.row_hash:
                if prev_hash is not None:
                    out["unsealed_inside"] += 1       # written while the feature was off (or inserted behind its back)
                continue
            if not hmac.compare_digest(r.row_hash, digest(r, r.prev_hash)):
                return {**out, "ok": False, "broken_at": r.id, "reason": "this row was changed after it was written"}
            if prev_hash is not None and r.prev_hash != prev_hash:
                return {**out, "ok": False, "broken_at": r.id, "reason": "a row before this one was removed or the order was changed"}
            prev_hash = r.row_hash
            out["sealed"] += 1
    out["head"] = prev_hash or ""
    return out


def verify_all() -> dict:
    return {k: verify(k) for k in TABLES}
