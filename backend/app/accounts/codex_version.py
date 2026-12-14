"""The Codex CLI version the gateway presents to the ChatGPT backend.

The backend only lists the models a client version supports (each model has a `minimal_client_version`), so a stale version hides new models such as the GPT-6 series.
The newest released Codex CLI is looked up on GitHub (public, no account data sent) and cached; if that fails the last known value or the pinned floor is used.
SG_CODEX_CLIENT_VERSION pins a version and turns the lookup off; SG_CODEX_VERSION_CHECK=off turns only the lookup off."""
import asyncio
import logging
import os
import re
import time
from typing import Optional

import httpx

log = logging.getLogger("smartgateway.accounts")
FLOOR = "0.177.4"                    # the newest version known when this was written; never go below it
RELEASES_URL = os.environ.get("SG_CODEX_RELEASES_URL", "https://api.github.com/repos/openai/codex/releases/latest")
TTL = 6 * 3600                       # look again after this long
RETRY = 900                          # after a failed lookup, wait this long
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_state = {"value": FLOOR, "checked": 0.0, "ok": False, "task": None}


def pinned() -> Optional[str]:
    v = os.environ.get("SG_CODEX_CLIENT_VERSION", "").strip()
    return v if _VERSION.match(v) else None


def enabled() -> bool:
    return pinned() is None and os.environ.get("SG_CODEX_VERSION_CHECK", "on").strip().lower() not in ("off", "0", "false", "no")


def parse_tag(tag: str) -> Optional[str]:
    """'rust-v0.177.4' / 'v0.177.4' / '0.177.4' -> '0.177.4'; pre-releases ('0.178.0-alpha.5') and anything else -> None."""
    m = re.search(r"(\d+\.\d+\.\d+)$", (tag or "").strip())
    return m.group(1) if m else None


def _key(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


async def _fetch() -> Optional[str]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0)) as c:   # its own client: nothing about the user or the gateway is sent
        r = await c.get(RELEASES_URL, headers={"Accept": "application/vnd.github+json", "User-Agent": "SmartGateway"})
    if r.status_code != 200:
        return None
    data = r.json()
    if not isinstance(data, dict) or data.get("prerelease") or data.get("draft"):
        return None
    return parse_tag(str(data.get("tag_name") or ""))


def current() -> str:
    """The version to present now, without waiting for the network. A stale value schedules a background refresh."""
    p = pinned()
    if p:
        return p
    stale = time.time() - _state["checked"] > (TTL if _state["ok"] else RETRY)
    if stale and enabled() and _state["task"] is None:
        try:
            _state["task"] = asyncio.get_running_loop().create_task(refresh())
        except RuntimeError:   # no event loop (a sync caller): the next async caller refreshes
            pass
    return _state["value"]


async def refresh(force: bool = False) -> str:
    """Look up the newest release when the cached value is old (or `force`); always returns a usable version."""
    p = pinned()
    if p:
        return p
    if not enabled():
        return _state["value"]
    if not force and time.time() - _state["checked"] <= (TTL if _state["ok"] else RETRY):
        return _state["value"]
    try:
        found = await _fetch()
        _state["ok"] = bool(found)
        if found and _key(found) >= _key(FLOOR):
            if found != _state["value"]:
                log.info("Codex client version is now %s", found)
            _state["value"] = found
        elif not found:
            log.info("could not read the latest Codex version; keeping %s", _state["value"])
    except Exception as e:  # noqa: BLE001 - offline or rate limited: keep what we have
        _state["ok"] = False
        log.info("Codex version lookup failed (%s); keeping %s", type(e).__name__, _state["value"])
    finally:
        _state["checked"] = time.time()
        _state["task"] = None
    return _state["value"]


def user_agent(suffix: str = "") -> str:
    return f"codex_cli_rs/{current()}{suffix}"
