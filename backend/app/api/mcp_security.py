"""Admin API for the optional MCP security features (tool pinning, response scanning, tamper-evident logs). All are off by default."""
import asyncio
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session, select

from .. import chain, settings_store as st
from ..db import get_session, session
from ..mcp import registry, security
from ..models import McpEndpoint, McpItem, McpSecurityEvent

router = APIRouter(prefix="/api")
_tasks: set = set()


class ConfigIn(BaseModel):
    pin_tools: Optional[bool] = None
    response_scan: Optional[dict] = None       # {mode, sensitivity, checks}; omitted keys keep their value
    audit_chain: Optional[bool] = None


def _spawn(coro) -> None:
    t = asyncio.get_running_loop().create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def rescan_all() -> int:
    """Re-discover every MCP endpoint now (this is also where definitions get fingerprinted and scanned)."""
    with session() as s:
        ids = [e.id for e in s.exec(select(McpEndpoint)).all()]
    await asyncio.gather(*(registry.sync_endpoint(i) for i in ids), return_exceptions=True)
    return len(ids)


def _text(d: Optional[dict], n: int = 600) -> str:
    return str((d or {}).get("description") or "")[:n]


def held_view(it: McpItem, ep_name: str) -> dict:
    changed = it.pending is not None
    return {"id": it.id, "endpoint_id": it.endpoint_id, "endpoint": ep_name, "kind": it.kind, "name": it.name,
            "state": "changed" if changed else "suspicious",
            "flags": (it.pending_flags if changed else it.flags) or [],
            "changes": security.changed_keys(it.definition, it.pending) if changed else [],
            "before": _text(it.definition) if changed else "", "after": _text(it.pending if changed else it.definition),
            "held_at": it.held_at}


def held_items(s: Session) -> list:
    if not security.pin_enabled():
        return []
    eps = {e.id: e.name for e in s.exec(select(McpEndpoint)).all()}
    rows = s.exec(select(McpItem).where((McpItem.pending != None) | (McpItem.approved_fp == None))).all()  # noqa: E711
    return [held_view(i, eps.get(i.endpoint_id, "?")) for i in rows if security.held(i)]


@router.get("/mcp-security")
def overview(s: Session = Depends(get_session)):
    since = time.time() - 86400
    rows = s.exec(select(McpSecurityEvent.kind, McpSecurityEvent.action, func.count()).where(McpSecurityEvent.ts >= since).group_by(McpSecurityEvent.kind, McpSecurityEvent.action)).all()
    return {"config": security.config(), "held": len(held_items(s)),
            "events_24h": [{"kind": k, "action": a, "count": c} for k, a, c in rows]}


@router.put("/mcp-security/config")
async def put_config(body: ConfigIn):
    cur = security.config()
    new = {**cur, **{k: v for k, v in body.model_dump().items() if v is not None and k != "response_scan"}}
    if body.response_scan is not None:
        new["response_scan"] = {**cur["response_scan"], **body.response_scan}
    try:
        cfg = security.normalize(new)
    except ValueError as e:
        raise HTTPException(400, str(e))
    st.update({"mcp_security": cfg})
    if cfg["pin_tools"] and not cur["pin_tools"]:
        _spawn(rescan_all())                    # take the baseline now instead of waiting for the next discovery round
    return {"config": cfg}


@router.post("/mcp-security/scan")
async def scan_now():
    if not security.pin_enabled():
        raise HTTPException(400, "Tool pinning is off. Switch it on first.")
    n = await rescan_all()
    with session() as s:
        return {"endpoints": n, "held": len(held_items(s))}


@router.get("/mcp-security/held")
def held(s: Session = Depends(get_session)):
    return held_items(s)


@router.post("/mcp-security/held/{item_id}/approve")
def approve(item_id: int, s: Session = Depends(get_session)):
    it = s.get(McpItem, item_id)
    if not it or not (it.pending is not None or it.approved_fp is None):
        raise HTTPException(404, "Nothing to approve for this item")
    security.approve(it)
    s.add(it)
    s.commit()
    security.record_events([{"kind": "approval", "action": "approved", "severity": "low", "endpoint_id": it.endpoint_id, "name": f"{it.kind}:{it.name}"[:200]}])
    return {"ok": True}


@router.get("/mcp-security/events")
def events(limit: int = 100, before_id: Optional[int] = None, kind: Optional[str] = None, s: Session = Depends(get_session)):
    q = select(McpSecurityEvent).order_by(McpSecurityEvent.id.desc()).limit(max(1, min(limit, 500)))
    if before_id:
        q = q.where(McpSecurityEvent.id < before_id)
    if kind:
        q = q.where(McpSecurityEvent.kind == kind)
    return [e.model_dump(exclude={"prev_hash"}) for e in s.exec(q).all()]


@router.get("/mcp-security/chain")
def chain_status():
    """Check the tamper-evident chains of the admin audit log, the MCP call log and the MCP security log."""
    return {"enabled": chain.enabled(), "tables": chain.verify_all()}
