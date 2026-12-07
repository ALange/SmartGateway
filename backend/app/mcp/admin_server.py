"""The admin MCP server (Streamable HTTP, stateless): POST /mcp-admin. EXPERIMENTAL: tools and scopes may change. Optional (setting `admin_mcp_enabled`), own keys with scopes.

Lets an agent manage gateways, model endpoints, MCP endpoints / gateways and the unified endpoint through the same code as the admin API.
Closed unless enabled AND at least one key exists; every change is written to the audit log as `mcp-admin:<key name>`."""
import asyncio
import time
from collections import defaultdict, deque
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlmodel import select

from .. import audit, settings_store
from ..crypto import hash_key
from ..db import session
from ..models import AdminMcpKey
from . import admin_guide, admin_tools as tools
from .server import MAX_BATCH, SUPPORTED, _rpc_err, _token

router = APIRouter()
_rpm: dict[int, deque] = defaultdict(deque)
_fails: dict[str, deque] = defaultdict(deque)   # failed key attempts per client IP (a locked IP is refused before any hashing work)
MAX_FAILS = 10


def _http_err(status: int, message: str, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(_rpc_err(None, -32001 if status == 401 else -32600, message), status_code=status, headers=headers)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _locked(ip: str) -> bool:
    q, now = _fails[ip], time.time()
    while q and q[0] < now - 300:
        q.popleft()
    return len(q) >= MAX_FAILS


def authenticate(request: Request):
    """(key, error). The server does not exist while disabled; with no keys it is closed (never open like a data gateway)."""
    if not settings_store.get_cached().get("admin_mcp_enabled"):
        return None, _http_err(404, "Not found")
    ip = _client_ip(request)
    if _locked(ip):
        return None, _http_err(429, "Too many failed attempts, try again in a few minutes")
    tok = _token(request)
    with session() as s:
        keys = s.exec(select(AdminMcpKey)).all()
        key = next((k for k in keys if tok and k.key_hash == hash_key(tok)), None)
        if key is None or not key.enabled or (key.expires_at and key.expires_at < time.time()):
            _fails[ip].append(time.time())
            return None, _http_err(401, "A valid admin MCP key is required", {"WWW-Authenticate": 'Bearer realm="smartgateway-admin"'})
        key.last_used = time.time()
        s.add(key)
        s.commit()
        s.refresh(key)
        return key, None


def _over_rpm(key) -> bool:
    if not key.rpm_limit:
        return False
    q, now = _rpm[key.id], time.time()
    while q and q[0] < now - 60:
        q.popleft()
    if len(q) >= key.rpm_limit:
        return True
    q.append(now)
    return False


def _result(id_, data=None, text: Optional[str] = None, error: bool = False) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": {"content": [{"type": "text", "text": text if text is not None else tools.render(data)}], "isError": error}}


async def handle(key: AdminMcpKey, msg: dict, ip: str = "") -> Optional[dict]:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _rpc_err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid request")
    method, id_, params = msg.get("method"), msg.get("id"), msg.get("params")
    if id_ is not None and (isinstance(id_, bool) or not isinstance(id_, (str, int, float))):
        return _rpc_err(None, -32600, "Invalid request: id must be a string or a number")
    if not isinstance(method, str):
        return _rpc_err(id_, -32600, "Invalid request: method must be a string")
    if id_ is None and "id" not in msg:
        return None
    if params is None:
        params = {}
    if not isinstance(params, dict) or not isinstance(params.get("arguments"), (dict, type(None))):
        return _rpc_err(id_, -32602, "Invalid params")
    scopes = [x for x in (key.scopes or []) if x in tools.SCOPES]
    if method == "initialize":
        want = params.get("protocolVersion")
        return {"jsonrpc": "2.0", "id": id_, "result": {
            "protocolVersion": want if want in SUPPORTED else SUPPORTED[0], "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}, "prompts": {"listChanged": False}},
            "serverInfo": {"name": "SmartGateway admin", "version": "1.0-experimental"},
            "instructions": "EXPERIMENTAL. Manage SmartGateway: gateways, model endpoints, MCP endpoints/gateways and the unified endpoint. Read first (list_*/get_*), change with the write tools; "
                            "changes can be previewed with dry_run, updates of gateways need if_revision, deletes need confirm=<name or slug>. Secrets are never returned. "
                            "Read the smartgateway://guide/* resources for concepts and safety rules."}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": id_, "result": {}}
    if _over_rpm(key):
        return _rpc_err(id_, -32000, "Rate limit exceeded for this key")
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": id_, "result": {"resources": admin_guide.resource_list()}}
    if method == "resources/read":
        res = admin_guide.resource_read(str(params.get("uri") or ""))
        return _rpc_err(id_, -32002, f"Resource not found: {params.get('uri')}") if res is None else {"jsonrpc": "2.0", "id": id_, "result": res}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": id_, "result": {"prompts": admin_guide.prompt_list()}}
    if method == "prompts/get":
        try:
            res = admin_guide.prompt_get(str(params.get("name") or ""), params.get("arguments") or {})
        except ValueError as e:
            return _rpc_err(id_, -32602, str(e))
        return _rpc_err(id_, -32602, f"Unknown prompt: {params.get('name')}") if res is None else {"jsonrpc": "2.0", "id": id_, "result": res}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": id_, "result": {"tools": [tools.definition(t) for t in tools.visible(scopes)]}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        t = tools.TOOLS.get(name)
        if t is None:
            return _rpc_err(id_, -32602, f"Unknown tool: {name}")
        if t.scope not in scopes:
            return _result(id_, text=f"This key has no '{t.scope}' scope, so '{name}' is not allowed. Ask the admin for a key with that scope.", error=True)
        args = params.get("arguments") or {}
        try:
            data = await tools.execute(t, args, key)
        except tools.ToolError as e:
            return _result(id_, text=str(e), error=True)
        if t.mutates and args.get("dry_run") is not True:   # a dry run changes nothing, so it leaves no audit row
            ident = args.get("id") or args.get("model_id") or args.get("key_id") or args.get("gateway_id") or ""
            audit.record(f"mcp-admin:{key.name or key.id}", ip, name.replace("_", " "), t.target, str(ident), 200, "MCP", "/mcp-admin", sorted(args.keys())[:40], name)
        return _result(id_, data)
    return _rpc_err(id_, -32601, f"Method not found: {method}")


async def safe_handle(key, msg, ip):
    try:
        return await handle(key, msg, ip)
    except Exception:  # noqa: BLE001
        return _rpc_err(msg.get("id") if isinstance(msg, dict) and isinstance(msg.get("id"), (str, int)) else None, -32603, "Internal error")


@router.api_route("/mcp-admin", methods=["GET", "POST", "DELETE"])
@router.api_route("/mcp-admin/", methods=["GET", "POST", "DELETE"])
async def admin_mcp_route(request: Request):
    key, e = authenticate(request)
    if e:
        return e
    if request.method == "DELETE":
        return Response(status_code=200)
    if request.method == "GET":
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(_rpc_err(None, -32700, "Parse error"), status_code=400)
    ip = _client_ip(request)
    if isinstance(body, list):
        if not body or len(body) > MAX_BATCH:
            return JSONResponse(_rpc_err(None, -32600, "Invalid batch: send between 1 and %d messages" % MAX_BATCH), status_code=400)
        out = []
        for m in body:   # one at a time: these calls change configuration, so keep their order
            r = await safe_handle(key, m, ip)
            if r is not None:
                out.append(r)
        return JSONResponse(out) if out else Response(status_code=202)
    res = await safe_handle(key, body, ip)
    return JSONResponse(res) if res is not None else Response(status_code=202)
