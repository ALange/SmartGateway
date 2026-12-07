"""Admin API for the keys of the admin MCP server (/mcp-admin)."""
import secrets
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from ..crypto import hash_key
from ..db import get_session
from ..mcp.admin_tools import SCOPES
from ..models import AdminMcpKey

router = APIRouter(prefix="/api")


class KeyIn(BaseModel):
    name: str
    scopes: list[str] = ["read"]
    enabled: bool = True
    expires_at: Optional[float] = None
    rpm_limit: Optional[int] = 60
    allowed_gateways: Optional[list[str]] = None   # slugs / patterns such as team-*; empty or None = every gateway


def _clean(body: KeyIn) -> dict:
    name = body.name.strip()
    if not name or len(name) > 60:
        raise HTTPException(400, "Give the key a name (1-60 characters)")
    bad = [x for x in body.scopes if x not in SCOPES]
    if bad:
        raise HTTPException(400, f"Unknown scope: {', '.join(bad)} (use {', '.join(SCOPES)})")
    scopes = [x for x in SCOPES if x in body.scopes]
    if not scopes:
        raise HTTPException(400, "Pick at least one scope")
    if body.rpm_limit is not None and not (1 <= body.rpm_limit <= 100_000):
        raise HTTPException(400, "Requests per minute must be between 1 and 100000")
    pats = [p.strip() for p in (body.allowed_gateways or []) if p and p.strip()]
    if len(pats) > 50 or any(len(p) > 80 for p in pats):
        raise HTTPException(400, "Allowed gateways: at most 50 slugs or patterns of up to 80 characters")
    return {"name": name, "scopes": scopes, "enabled": body.enabled, "expires_at": body.expires_at, "rpm_limit": body.rpm_limit, "allowed_gateways": pats or None}


def key_out(k: AdminMcpKey) -> dict:
    return k.model_dump(exclude={"key_hash"})


@router.get("/mcp-admin-keys")
def list_keys(s: Session = Depends(get_session)):
    return [key_out(k) for k in s.exec(select(AdminMcpKey).order_by(AdminMcpKey.id)).all()]


@router.post("/mcp-admin-keys")
def create_key(body: KeyIn, s: Session = Depends(get_session)):
    plain = "sga-" + secrets.token_urlsafe(28)
    k = AdminMcpKey(key_hash=hash_key(plain), key_prefix=plain[:8] + "…", created_at=time.time(), **_clean(body))
    s.add(k)
    s.commit()
    s.refresh(k)
    return {**key_out(k), "key": plain}   # the only time the plaintext is returned


@router.patch("/mcp-admin-keys/{key_id}")
def update_key(key_id: int, body: KeyIn, s: Session = Depends(get_session)):
    k = s.get(AdminMcpKey, key_id)
    if not k:
        raise HTTPException(404)
    for f, v in _clean(body).items():
        setattr(k, f, v)
    s.add(k)
    s.commit()
    s.refresh(k)
    return key_out(k)


@router.delete("/mcp-admin-keys/{key_id}")
def delete_key(key_id: int, s: Session = Depends(get_session)):
    k = s.get(AdminMcpKey, key_id)
    if not k:
        raise HTTPException(404)
    s.delete(k)
    s.commit()
    return {"ok": True}
