"""Tools of the admin MCP server (/mcp-admin): manage gateways, model endpoints, MCP endpoints / gateways and the unified endpoint.

Every tool calls the same functions as the admin REST API (`app/api/*`), so validation, hidden-gateway rules and side effects stay in one place.
Scopes: read | write | delete | keys. Nothing here returns a secret except the one-time plaintext of a freshly created gateway key (scope `keys`)."""
import asyncio
import inspect
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError
from sqlmodel import Session, select

from ..api import endpoints as ep_api, gateways as gw_api, mcp_endpoints as mep_api, mcp_gateways as mgw_api, stats as stats_api, unified as uni_api
from ..api.maintenance import LOG_COLS
from ..db import session
from ..models import ApiKey, Gateway, McpApiKey, McpEndpoint, McpGateway, RequestLog
from ..unified import HIDDEN_SLUGS

log = logging.getLogger("smartgateway")
SCOPES = ("read", "write", "delete", "keys")
MAX_OUT = 120_000   # characters of one tool result


class ToolError(Exception):
    """A failure the agent should read and fix (shown as a tool result with isError)."""


@dataclass
class Tool:
    name: str
    description: str
    scope: str
    schema: dict
    fn: Callable
    mutates: bool = False
    destructive: bool = False
    target: str = ""     # audit target type


TOOLS: dict[str, Tool] = {}


def _props(model: type[BaseModel], extra: Optional[dict] = None, required: Optional[list] = None, drop_required: bool = False) -> dict:
    sch = model.model_json_schema()
    props = {**(extra or {}), **sch.get("properties", {})}
    req = list(required or []) + ([] if drop_required else sch.get("required", []))
    out = {"type": "object", "properties": props, "required": sorted(set(req)), "additionalProperties": False}
    if "$defs" in sch:
        out["$defs"] = sch["$defs"]
    return out


def _obj(props: Optional[dict] = None, required: Optional[list] = None) -> dict:
    return {"type": "object", "properties": props or {}, "required": required or [], "additionalProperties": False}


INT = {"type": "integer"}
CONFIRM = {"type": "string", "description": "Repeat the exact slug / name of the item to confirm the deletion"}


def tool(name: str, description: str, scope: str, schema: dict, mutates: bool = False, destructive: bool = False, target: str = ""):
    def deco(fn):
        TOOLS[name] = Tool(name, description, scope, schema, fn, mutates, destructive, target)
        return fn
    return deco


def _parse(model: type[BaseModel], data: dict):
    try:
        return model(**data)
    except ValidationError as e:
        raise ToolError("Invalid arguments: " + "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:8]))


def _need(a: dict, key: str, typ=int):
    v = a.get(key)
    if isinstance(v, bool) or not isinstance(v, typ):
        raise ToolError(f"'{key}' is required")
    return v


def _confirm(a: dict, expected: str):
    if str(a.get("confirm", "")).strip() != str(expected):
        raise ToolError(f"Deletion not confirmed: pass confirm='{expected}' to delete this item")


def _visible_gateway(s: Session, gw_id: int) -> Gateway:
    gw = s.get(Gateway, gw_id)
    if not gw or gw.slug in HIDDEN_SLUGS:   # the internal unified / council gateways are not manageable
        raise ToolError(f"Gateway {gw_id} not found")
    return gw


def _plain(x):
    return json.loads(json.dumps(x, default=str))


# ------------------------------------------------------------------ gateways
@tool("list_gateways", "List the gateways (public models, members, strategy, caching, guardrails). Hidden internal gateways are not listed.", "read", _obj())
def list_gateways(a, s):
    return gw_api.list_gateways(False, s)


@tool("get_gateway", "Read one gateway with its models, aliases and members.", "read", _obj({"id": INT}, ["id"]))
def get_gateway(a, s):
    return gw_api.gw_out(_visible_gateway(s, _need(a, "id")), s)


@tool("create_gateway", "Create a gateway. `models` lists its public models; each has `members` = [{model_id,...}] (ids come from list_endpoints). For a council gateway set kind='council'.",
      "write", _props(gw_api.GatewayIn), True, target="gateways")
def create_gateway(a, s):
    return gw_api.create_gateway(_parse(gw_api.GatewayIn, a), s)


def _gateway_models_in(out: dict) -> list:
    """The current models of a gateway in the shape GatewayIn accepts (so an update can leave them untouched)."""
    models = []
    for gm in out["models"]:
        d = {k: gm[k] for k in gw_api.GatewayModelIn.model_fields if gm.get(k) is not None and k != "members"}
        d["members"] = [{k: m[k] for k in gw_api.MemberIn.model_fields if m.get(k) is not None} for m in gm["members"]]
        models.append(d)
    return models


@tool("update_gateway", "Change a gateway. Only the fields you send change; if you send `models` they REPLACE all models (send the full list, e.g. from get_gateway), if you omit it the models stay as they are.",
      "write", _props(gw_api.GatewayIn, {"id": INT}, ["id"], drop_required=True), True, target="gateways")
def update_gateway(a, s):
    gw = _visible_gateway(s, _need(a, "id"))
    cur = gw_api.gw_out(gw, s)
    base = {"name": cur["name"], "slug": cur["slug"], "strategy": cur["strategy"], "queue_timeout": cur["queue_timeout"], "max_retries": cur["max_retries"],
            "kind": cur["kind"], "council": cur.get("council"), "models": _gateway_models_in(cur)}
    patch = {k: v for k, v in a.items() if k != "id"}
    return gw_api.update_gateway(gw.id, _parse(gw_api.GatewayIn, {**base, **patch}), s)


@tool("delete_gateway", "Delete a gateway and its API keys. `confirm` must equal the gateway's slug. A gateway used by a council needs force=true.",
      "delete", _obj({"id": INT, "confirm": CONFIRM, "force": {"type": "boolean"}}, ["id", "confirm"]), True, True, "gateways")
def delete_gateway(a, s):
    gw = _visible_gateway(s, _need(a, "id"))
    _confirm(a, gw.slug)
    return gw_api.delete_gateway(gw.id, bool(a.get("force")), s)


# ------------------------------------------------------------------ gateway API keys (scope: keys)
@tool("list_gateway_keys", "List the API keys of a gateway (never the key values).", "keys", _obj({"gateway_id": INT}, ["gateway_id"]))
def list_gateway_keys(a, s):
    gw = _visible_gateway(s, _need(a, "gateway_id"))
    return gw_api.list_keys(gw.id, s)


@tool("create_gateway_key", "Create an API key for a gateway. The plaintext key is returned ONCE in this result.", "keys",
      _props(gw_api.KeyIn, {"gateway_id": INT}, ["gateway_id"]), True, target="keys")
def create_gateway_key(a, s):
    gw = _visible_gateway(s, _need(a, "gateway_id"))
    return gw_api.create_key(gw.id, _parse(gw_api.KeyIn, {k: v for k, v in a.items() if k != "gateway_id"}), s)


@tool("update_gateway_key", "Change a gateway API key (limits, expiry, allowed models, enabled). Fields you omit keep their value.", "keys",
      _props(gw_api.KeyIn, {"key_id": INT}, ["key_id"], drop_required=True), True, target="keys")
def update_gateway_key(a, s):
    k = s.get(ApiKey, _need(a, "key_id"))
    if not k:
        raise ToolError("Key not found")
    _visible_gateway(s, k.gateway_id)
    base = {f: getattr(k, f) for f in gw_api.KeyIn.model_fields}
    base["allowed_models"] = base["allowed_models"] or []
    return gw_api.update_key(k.id, _parse(gw_api.KeyIn, {**base, **{x: v for x, v in a.items() if x != "key_id"}}), s)


@tool("delete_gateway_key", "Delete a gateway API key. `confirm` must equal the key's name.", "delete", _obj({"key_id": INT, "confirm": CONFIRM}, ["key_id", "confirm"]), True, True, "keys")
def delete_gateway_key(a, s):
    k = s.get(ApiKey, _need(a, "key_id"))
    if not k:
        raise ToolError("Key not found")
    _visible_gateway(s, k.gateway_id)
    _confirm(a, k.name)
    return gw_api.delete_key(k.id, s)


# ------------------------------------------------------------------ model endpoints
@tool("list_endpoints", "List the model endpoints (upstream servers) with their discovered models, capabilities and status. API keys are never shown (only whether one is set).", "read", _obj())
def list_endpoints(a, s):
    return ep_api.list_endpoints(s)


@tool("get_endpoint", "Read one model endpoint with its models.", "read", _obj({"id": INT}, ["id"]))
def get_endpoint(a, s):
    from ..models import Endpoint
    ep = s.get(Endpoint, _need(a, "id"))
    if not ep:
        raise ToolError("Endpoint not found")
    return ep_api.ep_out(ep, s)


@tool("add_endpoint", "Add a model endpoint (OpenAI-compatible server) and discover its models. The api_key is write-only.", "write", _props(ep_api.EndpointIn), True, target="endpoints")
async def add_endpoint(a, s):
    return await ep_api.add_endpoint(_parse(ep_api.EndpointIn, a), s)


@tool("update_endpoint", "Rename an endpoint or change its URL / API key (the key is write-only; send an empty string to clear it).", "write",
      _props(ep_api.EndpointPatch, {"id": INT}, ["id"]), True, target="endpoints")
def update_endpoint(a, s):
    return ep_api.patch_endpoint(_need(a, "id"), _parse(ep_api.EndpointPatch, {k: v for k, v in a.items() if k != "id"}), s)


@tool("rescan_endpoint", "Ask the endpoint for its models again and refresh capabilities.", "write", _obj({"id": INT, "probe": {"type": "boolean"}}, ["id"]), True, target="endpoints")
async def rescan_endpoint(a, s):
    return await ep_api.rescan(_need(a, "id"), a.get("probe", True) is not False, s)


@tool("delete_endpoint", "Delete a model endpoint and its models (removes them from any gateway). `confirm` must equal the endpoint's name.", "delete",
      _obj({"id": INT, "confirm": CONFIRM}, ["id", "confirm"]), True, True, "endpoints")
def delete_endpoint(a, s):
    from ..models import Endpoint
    ep = s.get(Endpoint, _need(a, "id"))
    if not ep:
        raise ToolError("Endpoint not found")
    _confirm(a, ep.name)
    return ep_api.delete_endpoint(ep.id, s)


@tool("update_model", "Change one discovered model: capabilities, max concurrent slots or enabled.", "write", _props(ep_api.ModelPatch, {"model_id": INT}, ["model_id"]), True, target="models")
def update_model(a, s):
    return ep_api.patch_model(_need(a, "model_id"), _parse(ep_api.ModelPatch, {k: v for k, v in a.items() if k != "model_id"}), s)


@tool("refresh_voices", "Ask a text-to-speech model's upstream for its voice list again.", "write", _obj({"model_id": INT}, ["model_id"]), True, target="models")
async def refresh_voices(a, s):
    return await ep_api.refresh_voices(_need(a, "model_id"), s)


# ------------------------------------------------------------------ MCP endpoints
@tool("list_mcp_endpoints", "List the MCP endpoints (external MCP servers the gateway connects to). Header values are never shown.", "read", _obj())
def list_mcp_endpoints(a, s):
    return mep_api.list_endpoints(s)


@tool("get_mcp_endpoint", "Read one MCP endpoint including the tools / resources / prompts it offers.", "read", _obj({"id": INT}, ["id"]))
def get_mcp_endpoint(a, s):
    i = _need(a, "id")
    return {**mep_api.get_endpoint(i, s), "items": mep_api.endpoint_items(i, s)}


@tool("add_mcp_endpoint", "Connect an external MCP server (url, transport auto|http|sse, optional headers such as Authorization; header values are write-only).", "write",
      _props(mep_api.EndpointIn), True, target="mcp-endpoints")
async def add_mcp_endpoint(a, s):
    return await mep_api.create_endpoint(_parse(mep_api.EndpointIn, a), s)


@tool("update_mcp_endpoint", "Change an MCP endpoint (name, url, transport, headers). Omitted headers are removed; an empty value keeps the saved value of that header.", "write",
      _props(mep_api.EndpointPatch, {"id": INT}, ["id"]), True, target="mcp-endpoints")
async def update_mcp_endpoint(a, s):
    return await mep_api.update_endpoint(_need(a, "id"), _parse(mep_api.EndpointPatch, {k: v for k, v in a.items() if k != "id"}), s)


@tool("rescan_mcp_endpoint", "Reconnect to an MCP endpoint and refresh its tools, resources and prompts.", "write", _obj({"id": INT}, ["id"]), True, target="mcp-endpoints")
async def rescan_mcp_endpoint(a, s):
    return await mep_api.rescan_endpoint(_need(a, "id"), s)


@tool("delete_mcp_endpoint", "Delete an MCP endpoint. `confirm` must equal its name. One used by MCP gateways needs force=true.", "delete",
      _obj({"id": INT, "confirm": CONFIRM, "force": {"type": "boolean"}}, ["id", "confirm"]), True, True, "mcp-endpoints")
async def delete_mcp_endpoint(a, s):
    ep = s.get(McpEndpoint, _need(a, "id"))
    if not ep:
        raise ToolError("MCP endpoint not found")
    _confirm(a, ep.name)
    return await mep_api.delete_endpoint(ep.id, bool(a.get("force")), s)


# ------------------------------------------------------------------ MCP gateways
@tool("list_mcp_gateways", "List the MCP gateways (several MCP endpoints behind one MCP URL).", "read", _obj())
def list_mcp_gateways(a, s):
    return mgw_api.list_gateways(s)


@tool("get_mcp_gateway", "Read one MCP gateway with its members and the tool catalog it serves.", "read", _obj({"id": INT}, ["id"]))
def get_mcp_gateway(a, s):
    i = _need(a, "id")
    return {**mgw_api.get_gateway(i, s), "catalog": mgw_api.catalog(i, s)}


@tool("create_mcp_gateway", "Create an MCP gateway from MCP endpoints (members = [{endpoint_id, prefix?, enabled_items?}]).", "write", _props(mgw_api.GatewayIn), True, target="mcp-gateways")
def create_mcp_gateway(a, s):
    return mgw_api.create_gateway(_parse(mgw_api.GatewayIn, a), s)


@tool("update_mcp_gateway", "Change an MCP gateway. Only the fields you send change; `members`, when sent, replaces all members.", "write",
      _props(mgw_api.GatewayIn, {"id": INT}, ["id"], drop_required=True), True, target="mcp-gateways")
def update_mcp_gateway(a, s):
    cur = mgw_api.get_gateway(_need(a, "id"), s)
    base = {"name": cur["name"], "slug": cur["slug"], "description": cur.get("description"), "session_scope": cur.get("session_scope", "shared"),
            "members": [{k: m[k] for k in mgw_api.MemberIn.model_fields if m.get(k) is not None} for m in cur.get("members", [])]}
    return mgw_api.update_gateway(cur["id"], _parse(mgw_api.GatewayIn, {**base, **{k: v for k, v in a.items() if k != "id"}}), s)


@tool("delete_mcp_gateway", "Delete an MCP gateway and its keys. `confirm` must equal its slug.", "delete", _obj({"id": INT, "confirm": CONFIRM}, ["id", "confirm"]), True, True, "mcp-gateways")
def delete_mcp_gateway(a, s):
    gw = s.get(McpGateway, _need(a, "id"))
    if not gw:
        raise ToolError("MCP gateway not found")
    _confirm(a, gw.slug)
    return mgw_api.delete_gateway(gw.id, s)


@tool("list_mcp_gateway_keys", "List the API keys of an MCP gateway (never the key values).", "keys", _obj({"gateway_id": INT}, ["gateway_id"]))
def list_mcp_gateway_keys(a, s):
    return mgw_api.list_keys(_need(a, "gateway_id"), s)


@tool("create_mcp_gateway_key", "Create an API key for an MCP gateway. The plaintext key is returned ONCE in this result.", "keys",
      _props(mgw_api.KeyIn, {"gateway_id": INT}, ["gateway_id"]), True, target="mcp-keys")
def create_mcp_gateway_key(a, s):
    return mgw_api.create_key(_need(a, "gateway_id"), _parse(mgw_api.KeyIn, {k: v for k, v in a.items() if k != "gateway_id"}), s)


@tool("update_mcp_gateway_key", "Change an MCP gateway key. Fields you omit keep their value.", "keys", _props(mgw_api.KeyIn, {"key_id": INT}, ["key_id"]), True, target="mcp-keys")
def update_mcp_gateway_key(a, s):
    k = s.get(McpApiKey, _need(a, "key_id"))
    if not k:
        raise ToolError("Key not found")
    base = {f: getattr(k, f) for f in mgw_api.KeyIn.model_fields}
    return mgw_api.update_key(k.id, _parse(mgw_api.KeyIn, {**base, **{x: v for x, v in a.items() if x != "key_id"}}), s)


@tool("delete_mcp_gateway_key", "Delete an MCP gateway key. `confirm` must equal the key's name (or its id when it has no name).", "delete",
      _obj({"key_id": INT, "confirm": CONFIRM}, ["key_id", "confirm"]), True, True, "mcp-keys")
def delete_mcp_gateway_key(a, s):
    k = s.get(McpApiKey, _need(a, "key_id"))
    if not k:
        raise ToolError("Key not found")
    _confirm(a, k.name or str(k.id))
    return mgw_api.delete_key(k.id, s)


# ------------------------------------------------------------------ unified endpoint
@tool("get_unified", "Read the unified endpoint (/unified/v1) settings: which gateways and upstream models it exposes, their aliases and the names clients can use. Its API keys are not managed here.", "read", _obj())
def get_unified(a, s):
    return uni_api.view()


@tool("update_unified", "Change the unified endpoint. Only the parts you send change: `enabled`, `gateways` (replaces the exposed gateways) and `models` (replaces the directly exposed upstream models).",
      "write", _props(uni_api.UnifiedIn), True, target="unified")
def update_unified(a, s):
    return uni_api.put_unified(_parse(uni_api.UnifiedIn, a))


# ------------------------------------------------------------------ stats and logs (read-only, metadata only)
@tool("get_stats", "Traffic statistics for the last N minutes (requests, errors, latency percentiles, tokens), optionally for one gateway.", "read",
      _obj({"minutes": {"type": "integer", "minimum": 1}, "gateway_id": INT}))
def get_stats(a, s):
    return stats_api.stats(int(a.get("minutes") or 60), a.get("gateway_id"), None, s)


_LOG_FIELDS = [*LOG_COLS, "requirements", "council_run_id"]


@tool("list_requests", "Recent gateway requests (metadata only: model, alias, API type, status, timings, tokens, outcome; never prompts or answers).", "read",
      _obj({"limit": {"type": "integer", "minimum": 1, "maximum": 200}, "gateway_id": INT, "only_errors": {"type": "boolean"}, "problems": {"type": "boolean"}}))
def list_requests(a, s):
    q = select(RequestLog).order_by(RequestLog.id.desc()).limit(max(1, min(int(a.get("limit") or 50), 200)))
    if a.get("gateway_id"):
        q = q.where(RequestLog.gateway_id == a["gateway_id"])
    if a.get("only_errors"):
        q = q.where(RequestLog.ok == False)  # noqa: E712
    if a.get("problems"):
        q = q.where(RequestLog.outcome.in_(["cut_by_limit", "cut_in_reasoning", "no_answer", "truncated", "stream_error", "filtered", "empty", "blocked", "invalid_output"]))
    return [{f: getattr(r, f, None) for f in _LOG_FIELDS if hasattr(r, f)} for r in s.exec(q).all()]


@tool("list_mcp_calls", "Recent calls served by an MCP gateway and per-tool counts of the last 24 hours (never arguments or results).", "read",
      _obj({"gateway_id": INT, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, ["gateway_id"]))
def list_mcp_calls(a, s):
    return mgw_api.calls(_need(a, "gateway_id"), int(a.get("limit") or 50), s)


@tool("list_capabilities", "The capability names a model can have (chat, vision, tts, ...) and the routing strategies a gateway can use.", "read", _obj())
def list_capabilities(a, s):
    return ep_api.capabilities()


# ------------------------------------------------------------------ execution
def visible(scopes: list) -> list[Tool]:
    return [t for t in TOOLS.values() if t.scope in scopes]


def definition(t: Tool) -> dict:
    return {"name": t.name, "description": t.description, "inputSchema": t.schema,
            "annotations": {"readOnlyHint": not t.mutates, "destructiveHint": t.destructive, "idempotentHint": not t.mutates, "openWorldHint": False}}


def _message(e: HTTPException) -> str:
    d = e.detail
    if isinstance(d, dict):
        d = d.get("message") or json.dumps(d)
    return str(d or f"HTTP {e.status_code}")


def _run_sync(fn, a):
    with session() as s:
        return fn(a, s)


async def execute(t: Tool, args: dict) -> Any:
    """Run one tool and return JSON-able data. Raises ToolError for problems the agent can fix."""
    try:
        if inspect.iscoroutinefunction(t.fn):
            with session() as s:
                out = await t.fn(args, s)
        else:
            out = await asyncio.to_thread(_run_sync, t.fn, args)
    except ToolError:
        raise
    except HTTPException as e:
        raise ToolError(_message(e))
    except Exception:  # noqa: BLE001
        log.exception("admin MCP tool %s failed", t.name)
        raise ToolError("The tool failed unexpectedly; see the server log")
    return _plain(out)


def render(data: Any) -> str:
    text = json.dumps(data, ensure_ascii=False, indent=1)
    return text if len(text) <= MAX_OUT else text[:MAX_OUT] + "\n... (truncated; narrow the request)"
