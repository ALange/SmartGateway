"""Fine-tuning dataset of a gateway: stats, download, clear and curation (capture itself is configured on the gateway, see finetune.py)."""
import asyncio
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
from sqlmodel import Session, select

from .. import curate, finetune, release
from ..db import get_session
from ..models import Gateway
from ..unified import HIDDEN_SLUGS
from .gateways import validate_finetune

router = APIRouter(prefix="/api")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_tasks: set = set()


class CurateIn(BaseModel):
    day: Optional[str] = None   # one day (YYYY-MM-DD, also today or an old one); default: every closed day that is not done yet


def _gw(gw_id: int, s: Session) -> Gateway:
    gw = s.get(Gateway, gw_id)
    if not gw:
        raise HTTPException(404)
    return gw


def overview(gw: Gateway) -> dict:
    """Everything the Fine-tuning page shows about one gateway."""
    try:
        cfg = finetune.normalize(gw.finetune)
    except ValueError:
        cfg = None
    rels = release.list_releases(gw.slug)
    return {"id": gw.id, "name": gw.name, "slug": gw.slug, "configured": cfg is not None, "enabled": bool(cfg and cfg["enabled"]),
            "curation": bool(cfg and cfg["enabled"] and cfg["curate"] and cfg["curate"]["enabled"]), "config": cfg,
            "raw": finetune.stats(gw.slug), "curated": finetune.stats(gw.slug, "curated"), "rejected": finetune.stats(gw.slug, "rejected"),
            "releases": len(rels), "last_release": rels[-1] if rels else None, "curating": curate.running(gw.slug)}


@router.get("/finetune")
def list_setups(s: Session = Depends(get_session)):
    """Every gateway that has a fine-tuning setup (running or paused)."""
    return [overview(g) for g in s.exec(select(Gateway)).all() if g.finetune and g.slug not in HIDDEN_SLUGS]


@router.get("/gateways/{gw_id}/finetune")
def get_setup(gw_id: int, s: Session = Depends(get_session)):
    return overview(_gw(gw_id, s))


@router.put("/gateways/{gw_id}/finetune/config")
def save_config(gw_id: int, body: dict, s: Session = Depends(get_session)):
    """Create or change the fine-tuning setup of a gateway (nothing else about the gateway is touched)."""
    gw = _gw(gw_id, s)
    if gw.kind != "router" or gw.slug in HIDDEN_SLUGS:
        raise HTTPException(400, "Fine-tuning works on smart (router) gateways")
    gw.finetune = validate_finetune(body, s, gw.id)
    s.add(gw)
    s.commit()
    s.refresh(gw)
    return overview(gw)


@router.delete("/gateways/{gw_id}/finetune/setup")
def remove_setup(gw_id: int, s: Session = Depends(get_session)):
    """Remove the setup and delete everything collected with it."""
    gw = _gw(gw_id, s)
    gw.finetune = None
    s.add(gw)
    s.commit()
    return {"deleted_files": finetune.clear(gw.slug)}


@router.get("/gateways/{gw_id}/finetune/stats")
def stats(gw_id: int, s: Session = Depends(get_session)):
    gw = _gw(gw_id, s)
    return {**finetune.stats(gw.slug), "enabled": finetune.active(gw) is not None, "curated": finetune.stats(gw.slug, "curated"),
            "rejected": finetune.stats(gw.slug, "rejected"), "curating": curate.running(gw.slug)}


@router.get("/gateways/{gw_id}/finetune/download")
def download(gw_id: int, since: Optional[str] = None, until: Optional[str] = None, set: str = "raw", s: Session = Depends(get_session)):
    gw = _gw(gw_id, s)
    for d in (since, until):
        if d and not DAY.match(d):
            raise HTTPException(400, "since/until must be YYYY-MM-DD")
    if set not in finetune.SETS:
        raise HTTPException(400, f"set must be one of {finetune.SETS}")
    return StreamingResponse(finetune.iter_export(gw.slug, since, until, set), media_type="application/x-ndjson",
                             headers={"Content-Disposition": f'attachment; filename="{gw.slug}-finetune{"" if set == "raw" else "-" + set}.jsonl"'})


@router.post("/gateways/{gw_id}/finetune/curate", status_code=202)
async def run_curation(gw_id: int, body: CurateIn, s: Session = Depends(get_session)):
    gw = _gw(gw_id, s)
    cur = finetune.curation(gw)
    if not cur:
        raise HTTPException(400, "Curation is not switched on for this gateway")
    if body.day and not DAY.match(body.day):
        raise HTTPException(400, "day must be YYYY-MM-DD")
    if curate.running(gw.slug):
        raise HTTPException(409, "Curation of this gateway is already running")
    t = asyncio.create_task(curate.run_gateway(gw.slug, cur, [body.day] if body.day else None))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return {"started": True}


@router.get("/gateways/{gw_id}/finetune/releases")
def releases(gw_id: int, s: Session = Depends(get_session)):
    return release.list_releases(_gw(gw_id, s).slug)


@router.post("/gateways/{gw_id}/finetune/releases")
async def build_release(gw_id: int, s: Session = Depends(get_session)):
    gw = _gw(gw_id, s)
    cur = finetune.curation(gw)
    if not cur:
        raise HTTPException(400, "Curation is not switched on for this gateway")
    return await asyncio.to_thread(release.build, gw.slug, cur["release"], cur)


@router.get("/gateways/{gw_id}/finetune/releases/{version}/{name}")
def release_file(gw_id: int, version: int, name: str, s: Session = Depends(get_session)):
    gw = _gw(gw_id, s)
    p = release.file_path(gw.slug, version, name)
    if not p:
        raise HTTPException(404)
    return FileResponse(p, media_type="application/json" if name.endswith(".json") else "application/x-ndjson", filename=f"{gw.slug}-v{version}-{name}")


@router.delete("/gateways/{gw_id}/finetune")
def clear(gw_id: int, s: Session = Depends(get_session)):
    return {"deleted_files": finetune.clear(_gw(gw_id, s).slug)}
