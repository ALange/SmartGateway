"""Throttle repeated wrong API keys from one client address on the gateway URLs (/gw, /v1, /unified, /mcp).

Keys are long random values, so guessing is not a realistic attack; this keeps a misbehaving or hostile client from hammering the key
lookup and the log. After MAX_FAILS wrong keys within WINDOW seconds an address is locked: it gets 429 for any key it has not used
successfully in the last GOOD_TTL seconds, so clients that were already working from the same address (a shared NAT) carry on.
"""
import time
from collections import defaultdict, deque

MAX_FAILS = 20
WINDOW = 300
GOOD_TTL = 3600
MAX_TRACKED = 5000

_fails: dict[str, deque] = defaultdict(deque)
_good: dict[tuple, float] = {}


def _prune_fails(ip: str, now: float) -> deque:
    q = _fails[ip]
    while q and q[0] < now - WINDOW:
        q.popleft()
    if not q:
        _fails.pop(ip, None)
    return q


def blocked(ip: str, key_id: str) -> bool:
    """True when this address is locked and has not recently used this key successfully."""
    now = time.time()
    if ip not in _fails or len(_prune_fails(ip, now)) < MAX_FAILS:
        return False
    return _good.get((ip, key_id), 0) < now - GOOD_TTL


def fail(ip: str) -> None:
    now = time.time()
    if ip not in _fails and len(_fails) >= MAX_TRACKED:
        for k in [k for k in _fails if not _prune_fails(k, now)]:
            _fails.pop(k, None)
        while len(_fails) >= MAX_TRACKED:   # still full: forget the oldest address, so the table has a hard cap
            _fails.pop(next(iter(_fails)))
    _fails[ip].append(now)


def good(ip: str, key_id: str) -> None:
    now = time.time()
    if len(_good) >= MAX_TRACKED and (ip, key_id) not in _good:
        for k in [k for k, t in _good.items() if t < now - GOOD_TTL]:
            _good.pop(k, None)
        while len(_good) >= MAX_TRACKED:
            _good.pop(next(iter(_good)))
    _good[(ip, key_id)] = now


def clear() -> None:
    _fails.clear()
    _good.clear()
