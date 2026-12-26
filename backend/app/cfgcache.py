"""A short-lived in-memory cache for configuration read on every request (gateways, keys, models, members).

Any commit that adds, changes or deletes one of the configuration tables bumps a version number, which makes every
cached value stale at once, so an admin's change (a disabled key, a removed model) applies to the very next request.
A TTL is kept as a backstop. Writes that only touch ApiKey.last_used (every request does) do not invalidate.
"""
import threading
import time
from typing import Any, Callable

from sqlalchemy import event, inspect
from sqlmodel import Session

TTL = 30.0
_version = 0
_lock = threading.Lock()
_store: dict = {}
_MAX = 2000   # bounded: entries are keyed by gateway / key / model ids a client can name, so never let it grow without limit


def bump() -> None:
    global _version
    with _lock:
        _version += 1
        _store.clear()


def get(key, loader: Callable[[], Any]):
    """The cached value for `key`, loading it when missing, stale or invalidated. The loader's result must not be mutated."""
    now = time.monotonic()
    hit = _store.get(key)
    if hit and hit[0] == _version and hit[1] > now:
        return hit[2]
    v = _version          # read the version BEFORE loading: a commit during the load leaves this entry stale, so it is reloaded
    val = loader()
    with _lock:
        if len(_store) >= _MAX:
            _store.clear()
        if v == _version:
            _store[key] = (v, now + TTL, val)
    return val


def put(key, val) -> None:
    with _lock:
        if len(_store) >= _MAX:
            _store.clear()
        _store[key] = (_version, time.monotonic() + TTL, val)


def peek(key):
    hit = _store.get(key)
    if hit and hit[0] == _version and hit[1] > time.monotonic():
        return hit[2]
    return None


_TABLES: set = set()
_IGNORE_ONLY = {"ApiKey": {"last_used"}, "Endpoint": {"last_checked", "last_error"}}


def _relevant(obj, deleted: bool = False) -> bool:
    name = type(obj).__name__
    if name not in _TABLES:
        return False
    if deleted:
        return True
    state = inspect(obj)
    if state.persistent:   # an updated row: only a real change to a column that matters counts
        changed = {a.key for a in state.attrs if a.history.has_changes()}
        return bool(changed - _IGNORE_ONLY.get(name, set()))
    return True


_installed = False


def install() -> None:
    global _installed
    if _installed:
        return
    _installed = True
    from . import models
    _TABLES.update({m.__name__ for m in (models.Gateway, models.GatewayModel, models.Member, models.Model, models.Endpoint, models.ApiKey)})

    @event.listens_for(Session, "after_flush")
    def _flushed(session, _ctx):
        if session.info.get("cfg_dirty"):
            return
        if any(_relevant(o) for o in session.new) or any(_relevant(o) for o in session.dirty) or any(_relevant(o, True) for o in session.deleted):
            session.info["cfg_dirty"] = True

    @event.listens_for(Session, "after_commit")
    def _committed(session):
        if session.info.pop("cfg_dirty", False):
            bump()

    @event.listens_for(Session, "after_rollback")
    def _rolled_back(session):
        session.info.pop("cfg_dirty", None)
