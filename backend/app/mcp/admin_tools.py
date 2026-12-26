"""Tools of the admin MCP server (/mcp-admin): manage gateways, model endpoints, MCP endpoints / gateways, the unified endpoint, filters and settings.

Every tool calls the same functions as the admin REST API (`app/api/*`), so validation, hidden-gateway rules and side effects stay in one place.
Scopes: read | write | delete | keys | logs | test | unified-keys | settings | filters. A key may also be limited to some gateways (`allowed_gateways`).
Safety helpers: `dry_run` (preview without saving), `revision` / `if_revision` (refuse to overwrite a change made meanwhile), typed `confirm` for deletes.
Nothing here returns a secret except the one-time plaintext of a freshly created key (scopes `keys` / `unified-keys`)."""
import asyncio
import fnmatch
import hashlib
import inspect
import json
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Optional

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError
from sqlmodel import Session, select

from .. import config, guardrails, proxy, settings_store as st
from ..api import (content_filters as cf_api, endpoints as ep_api, gateways as gw_api, maintenance as maint_api, mcp_endpoints as mep_api,
                   mcp_gateways as mgw_api, settings as settings_api, stats as stats_api, unified as uni_api)
from ..api.maintenance import LOG_COLS
from ..db import session
from ..models import (AdminMcpKey, ApiKey, ContentFilter, Endpoint, FilterGroup, Gateway, GatewayModel, McpApiKey, McpEndpoint, McpGateway,
                      McpGatewayMember, Member, Model, RequestLog)
from ..router import health
from ..unified import HIDDEN_SLUGS
from . import registry
from .server import _SECRET

log = logging.getLogger("smartgateway")
SCOPES = ("read", "write", "delete", "keys", "logs", "test", "unified-keys", "settings", "filters")
MAX_OUT = 120_000   # characters of one tool result

current_key: ContextVar[Optional[AdminMcpKey]] = ContextVar("admin_mcp_key", default=None)   # the key of the call being served (survives asyncio.to_thread)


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
    dry: bool = False    # supports dry_run


TOOLS: dict[str, Tool] = {}
DRY = {"type": "boolean", "description": "true = validate and report what would change, without saving anything"}
REV = {"type": "string", "description": "The `revision` you read; the call is refused if the item changed since"}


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


def tool(name: str, description: str, scope: str, schema: dict, mutates: bool = False, destructive: bool = False, target: str = "", dry: bool = False):
    def deco(fn):
        sch = {**schema, "properties": {**schema["properties"], "dry_run": DRY}} if dry else schema
        TOOLS[name] = Tool(name, description + (" Supports dry_run." if dry else ""), scope, sch, fn, mutates, destructive, target, dry)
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


def _origin(url: str) -> tuple:
    from urllib.parse import urlsplit
    u = urlsplit(str(url).strip())
    return (u.scheme.lower(), (u.hostname or "").lower(), u.port or {"http": 80, "https": 443}.get(u.scheme.lower()))


def _confirm(a: dict, expected: str):
    if str(a.get("confirm", "")).strip() != str(expected):
        raise ToolError(f"Deletion not confirmed: pass confirm='{expected}' to delete this item")


def _plain(x):
    return json.loads(json.dumps(x, default=str))


def _dry(a: dict) -> bool:
    return a.get("dry_run") is True


def _denull(x):
    """Agents hand back what a get_* returned, which has nulls where a list is expected: treat null as 'not set'."""
    if isinstance(x, dict):
        return {k: _denull(v) for k, v in x.items() if v is not None}
    if isinstance(x, list):
        return [_denull(v) for v in x]
    return x


def _without(a: dict, *drop: str) -> dict:
    out = {k: v for k, v in a.items() if k not in drop and k not in ("dry_run", "if_revision")}
    for k in ("models", "members"):
        if k in out:
            out[k] = _denull(out[k])
    return out


# ------------------------------------------------------------------ who is calling: allowed gateways and scopes
def _patterns() -> Optional[list]:
    k = current_key.get()
    return list(k.allowed_gateways) if k is not None and k.allowed_gateways else None


def gateway_ok(slug: str) -> bool:
    p = _patterns()
    return p is None or any(fnmatch.fnmatchcase(slug, x) for x in p)


def need_slug(slug: str) -> None:
    if not gateway_ok(slug):
        raise ToolError(f"This key may not use gateway '{slug}' (it is limited to: {', '.join(_patterns() or [])})")


def need_global(what: str) -> None:
    if _patterns() is not None:
        raise ToolError(f"{what} is global: a key limited to specific gateways cannot use it")


def has_scope(scope: str) -> bool:
    k = current_key.get()
    return k is not None and scope in (k.scopes or [])


def _allowed_gateway_ids(s: Session) -> Optional[list]:
    """Ids of the gateways the key may see (None = no limit)."""
    if _patterns() is None:
        return None
    return [g.id for g in s.exec(select(Gateway)).all() if g.slug not in HIDDEN_SLUGS and gateway_ok(g.slug)]


def _visible_gateway(s: Session, gw_id: int) -> Gateway:
    gw = s.get(Gateway, gw_id)
    if not gw or gw.slug in HIDDEN_SLUGS:   # the internal unified / council gateways are not manageable
        raise ToolError(f"Gateway {gw_id} not found")
    need_slug(gw.slug)
    return gw


def _council_gate(s: Session, body) -> None:
    """A council calls the gateways named in its roles without any API key of theirs, so a gateway-limited key may only name gateways it may use itself."""
    if _patterns() is None or not getattr(body, "council", None):
        return
    c = body.council
    roles = [*(c.get("councillors") or []), *([c["chairman"]] if c.get("chairman") else []),
             *(c["reviewers"] if isinstance(c.get("reviewers"), list) else [])]
    for r in roles:
        if isinstance(r, dict) and r.get("gateway_id") not in (None, ""):
            try:
                _visible_gateway(s, int(r["gateway_id"]))
            except (TypeError, ValueError):
                raise ToolError("A council role needs a valid gateway_id")


def _scoped_upstream_ids(s: Session) -> tuple[set, set]:
    """(model ids, MCP endpoint ids) already used by the gateways this key may manage."""
    gws = {g.id for g in s.exec(select(Gateway)).all() if g.slug not in HIDDEN_SLUGS and gateway_ok(g.slug)}
    gms = [gm.id for gm in s.exec(select(GatewayModel)).all() if gm.gateway_id in gws]
    models = {m.model_id for m in s.exec(select(Member)).all() if m.gateway_model_id in gms}
    mgws = {g.id for g in s.exec(select(McpGateway)).all() if gateway_ok(g.slug)}
    eps = {m.endpoint_id for m in s.exec(select(McpGatewayMember)).all() if m.gateway_id in mgws}
    return models, eps


def _upstream_gate(s: Session, body) -> None:
    """Upstream models and MCP endpoints are global and carry the operator's stored credentials. A gateway-limited key may only reuse the ones its own
    gateways already use; adding a new upstream to a team's gateway is an admin decision (an unlimited key)."""
    if _patterns() is None:
        return
    models, _ = _scoped_upstream_ids(s)
    wanted = {m.model_id for gm in body.models for m in gm.members}
    c = body.council or {}
    for r in [*(c.get("councillors") or []), *([c["chairman"]] if c.get("chairman") else []), *(c["reviewers"] if isinstance(c.get("reviewers"), list) else [])]:
        if isinstance(r, dict) and r.get("model_id") not in (None, ""):
            try:
                wanted.add(int(r["model_id"]))
            except (TypeError, ValueError):
                raise ToolError("A council role needs a valid model_id")
    if wanted - models:
        raise ToolError("A key limited to specific gateways can only use models its gateways already use. Ask an admin to add a new model to the gateway.")


def _mcp_upstream_gate(s: Session, body) -> None:
    if _patterns() is None:
        return
    _, eps = _scoped_upstream_ids(s)
    if {m.endpoint_id for m in body.members} - eps:
        raise ToolError("A key limited to specific gateways can only use MCP endpoints its MCP gateways already use. Ask an admin to add a new endpoint to the gateway.")


def _mcp_gateway(s: Session, gw_id: int) -> McpGateway:
    gw = s.get(McpGateway, gw_id)
    if not gw:
        raise ToolError("MCP gateway not found")
    need_slug(gw.slug)
    return gw


# ------------------------------------------------------------------ revisions (change detection)
def _rev(obj: Any) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _check_rev(a: dict, current: str, required: bool) -> None:
    given = a.get("if_revision")
    if given in (None, ""):
        if required and not _dry(a):
            raise ToolError(f"'if_revision' is required: read the item first (get_*) and pass its `revision` (now {current}). It protects changes made in the UI meanwhile.")
        return
    if str(given) != current:
        raise ToolError(f"It changed since you read it (revision is now {current}, you sent {given}): read it again and re-apply your change.")


def _gateway_models_in(out: dict) -> list:
    """The current models of a gateway in the shape GatewayIn accepts (so an update can leave them untouched)."""
    models = []
    for gm in out["models"]:
        d = {k: gm[k] for k in gw_api.GatewayModelIn.model_fields if gm.get(k) is not None and k != "members"}
        d["members"] = [{k: m[k] for k in gw_api.MemberIn.model_fields if m.get(k) is not None} for m in gm["members"]]
        models.append(d)
    return models


def _gw_base(cur: dict) -> dict:
    return {"name": cur["name"], "slug": cur["slug"], "strategy": cur["strategy"], "queue_timeout": cur["queue_timeout"], "max_retries": cur["max_retries"],
            "kind": cur["kind"], "council": cur.get("council"), "finetune": cur.get("finetune"), "models": _gateway_models_in(cur)}


def _gw_view(out: dict) -> dict:
    return {**out, "revision": _rev(gw_api.GatewayIn(**_gw_base(out)).model_dump())}


def _mgw_base(cur: dict) -> dict:
    return {"name": cur["name"], "slug": cur["slug"], "description": cur.get("description"), "session_scope": cur.get("session_scope", "shared"),
            "members": [{k: m[k] for k in mgw_api.MemberIn.model_fields if m.get(k) is not None} for m in cur.get("members", [])]}


def _mgw_view(out: dict) -> dict:
    d = mgw_api.GatewayIn(**_mgw_base(out)).model_dump()
    d["members"] = sorted(d["members"], key=lambda m: m["endpoint_id"])
    return {**out, "revision": _rev(d)}


def _ep_view(out: dict) -> dict:
    return {**out, "revision": _rev({"name": out.get("name"), "base_url": out.get("base_url")})}


def _mep_view(out: dict) -> dict:
    return {**out, "revision": _rev({"name": out.get("name"), "url": out.get("url"), "transport": out.get("transport"), "headers": out.get("header_names")})}


def _model_rev(m: Model) -> str:
    return _rev({"capabilities": sorted(m.capabilities or []), "max_slots": m.max_slots, "enabled": m.enabled})


# ------------------------------------------------------------------ dry-run helpers
def _diff_gateway(old: gw_api.GatewayIn, new: gw_api.GatewayIn) -> dict:
    o, n = old.model_dump(), new.model_dump()
    top = {k: {"from": o[k], "to": n[k]} for k in o if k != "models" and o[k] != n[k]}
    om, nm = {m["public_name"]: m for m in o["models"]}, {m["public_name"]: m for m in n["models"]}
    changed = {}
    for name in om.keys() & nm.keys():
        d = {k: {"from": om[name][k], "to": nm[name].get(k)} for k in om[name] if om[name][k] != nm[name].get(k)}
        if d:
            changed[name] = d
    return {"fields": top, "models_added": sorted(nm.keys() - om.keys()), "models_removed": sorted(om.keys() - nm.keys()), "models_changed": changed}


def _dry_gateway(s: Session, body: gw_api.GatewayIn, gw: Optional[Gateway] = None, old: Optional[gw_api.GatewayIn] = None) -> dict:
    errors: list = []
    try:
        gw_api.validate(body, s, gw.id if gw else None)
    except HTTPException as e:
        errors.append(_message(e))
    slug = gw_api.slugify(body.slug or (gw.slug if gw else body.name))
    other = s.exec(select(Gateway).where(Gateway.slug == slug)).first()
    if other and (gw is None or other.id != gw.id):
        errors.append(f"Slug '{slug}' already in use")
    for m in body.models:
        for mi in m.members:
            if not s.get(Model, mi.model_id):
                errors.append(f"Unknown model id {mi.model_id}")
        missing = guardrails.library.missing_refs(s, m.guardrails)
        if missing:
            errors.append(f"Guardrails of '{m.public_name}' reference unknown content filters: {', '.join(missing)}")
    res = {"dry_run": True, "valid": not errors, "errors": errors}
    if old is not None:
        res["changes"] = _diff_gateway(old, body)
    else:
        res["would_create"] = {**body.model_dump(), "slug": slug}
    return res


def _guardrails_gate(body: gw_api.GatewayIn, current: Optional[dict] = None) -> None:
    """Changing a model's guardrails needs the `filters` scope, so protection cannot be weakened with plain `write`."""
    old = {m["public_name"]: m.get("guardrails") or None for m in (current or {}).get("models", [])}
    for m in body.models:
        if json.dumps(m.guardrails or None, sort_keys=True) != json.dumps(old.get(m.public_name), sort_keys=True) and not has_scope("filters"):
            raise ToolError(f"Changing the guardrails of '{m.public_name}' needs the 'filters' scope on this key")


def _finetune_gate(body: gw_api.GatewayIn, current: Optional[dict] = None) -> None:
    """Switching prompt/answer capture on, off or changing it needs the `filters` scope: it decides what is stored about users' data."""
    if json.dumps(body.finetune or None, sort_keys=True) != json.dumps((current or {}).get("finetune") or None, sort_keys=True) and not has_scope("filters"):
        raise ToolError("Changing the fine-tuning capture of a gateway needs the 'filters' scope on this key")


# ------------------------------------------------------------------ gateways
@tool("list_gateways", "List the gateways (public models, members, strategy, caching, guardrails) with a `revision` each. Hidden internal gateways are not listed.", "read", _obj())
def list_gateways(a, s):
    return [_gw_view(g) for g in gw_api.list_gateways(False, s) if gateway_ok(g["slug"])]


@tool("get_gateway", "Read one gateway with its models, aliases and members, and its `revision` (needed to update it).", "read", _obj({"id": INT}, ["id"]))
def get_gateway(a, s):
    return _gw_view(gw_api.gw_out(_visible_gateway(s, _need(a, "id")), s))


@tool("create_gateway", "Create a gateway. `models` lists its public models; each has `members` = [{model_id,...}] (ids come from list_endpoints). For a council gateway set kind='council'.",
      "write", _props(gw_api.GatewayIn), True, target="gateways", dry=True)
def create_gateway(a, s):
    body = _parse(gw_api.GatewayIn, _without(a))
    need_slug(gw_api.slugify(body.slug or body.name))
    _council_gate(s, body)
    _upstream_gate(s, body)
    _guardrails_gate(body)
    _finetune_gate(body)
    if _dry(a):
        return _dry_gateway(s, body)
    return _gw_view(gw_api.create_gateway(body, s))


@tool("update_gateway", "Change a gateway. Only the fields you send change; if you send `models` they REPLACE all models (send the full list, e.g. from get_gateway), if you omit it the models stay as they are. "
                        "`if_revision` (from get_gateway) is required so a change made meanwhile is never overwritten.",
      "write", _props(gw_api.GatewayIn, {"id": INT, "if_revision": REV}, ["id", "if_revision"], drop_required=True), True, target="gateways", dry=True)
def update_gateway(a, s):
    gw = _visible_gateway(s, _need(a, "id"))
    cur = gw_api.gw_out(gw, s)
    base = _gw_base(cur)
    old = gw_api.GatewayIn(**base)
    _check_rev(a, _rev(old.model_dump()), required=True)
    patch = _without(a, "id")
    body = _parse(gw_api.GatewayIn, {**base, **patch})
    if "slug" in patch:
        need_slug(gw_api.slugify(body.slug or gw.slug))
    _council_gate(s, body)
    _upstream_gate(s, body)
    _guardrails_gate(body, cur)
    _finetune_gate(body, cur)
    if _dry(a):
        return _dry_gateway(s, body, gw, old)
    return _gw_view(gw_api.update_gateway(gw.id, body, s))


@tool("delete_gateway", "Delete a gateway and its API keys. `confirm` must equal the gateway's slug. A gateway used by a council needs force=true.",
      "delete", _obj({"id": INT, "confirm": CONFIRM, "force": {"type": "boolean"}}, ["id", "confirm"]), True, True, "gateways", dry=True)
def delete_gateway(a, s):
    gw = _visible_gateway(s, _need(a, "id"))
    _confirm(a, gw.slug)
    if _dry(a):
        from .. import council
        gms = s.exec(select(GatewayModel).where(GatewayModel.gateway_id == gw.id)).all()
        users = council.used_by(s, gw.id)
        return {"dry_run": True, "valid": not users or bool(a.get("force")), "would_delete": {
            "slug": gw.slug, "models": [g.public_name for g in gms], "api_keys": len(s.exec(select(ApiKey).where(ApiKey.gateway_id == gw.id)).all()),
            "used_by_councils": users, "needs_force": bool(users)}}
    return gw_api.delete_gateway(gw.id, bool(a.get("force")), s)


# ------------------------------------------------------------------ gateway API keys (scope: keys)
@tool("list_gateway_keys", "List the API keys of a gateway (never the key values).", "keys", _obj({"gateway_id": INT}, ["gateway_id"]))
def list_gateway_keys(a, s):
    return gw_api.list_keys(_visible_gateway(s, _need(a, "gateway_id")).id, s)


@tool("create_gateway_key", "Create an API key for a gateway. The plaintext key is returned ONCE in this result.", "keys",
      _props(gw_api.KeyIn, {"gateway_id": INT}, ["gateway_id"]), True, target="keys")
def create_gateway_key(a, s):
    gw = _visible_gateway(s, _need(a, "gateway_id"))
    return gw_api.create_key(gw.id, _parse(gw_api.KeyIn, _without(a, "gateway_id")), s)


@tool("update_gateway_key", "Change a gateway API key (limits, expiry, allowed models, enabled). Fields you omit keep their value.", "keys",
      _props(gw_api.KeyIn, {"key_id": INT}, ["key_id"], drop_required=True), True, target="keys")
def update_gateway_key(a, s):
    k = s.get(ApiKey, _need(a, "key_id"))
    if not k:
        raise ToolError("Key not found")
    _visible_gateway(s, k.gateway_id)
    base = {f: getattr(k, f) for f in gw_api.KeyIn.model_fields}
    base["allowed_models"] = base["allowed_models"] or []
    return gw_api.update_key(k.id, _parse(gw_api.KeyIn, {**base, **_without(a, "key_id")}), s)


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
    need_global("Model endpoints")
    return [_ep_view(e) for e in ep_api.list_endpoints(s)]


@tool("get_endpoint", "Read one model endpoint with its models.", "read", _obj({"id": INT}, ["id"]))
def get_endpoint(a, s):
    need_global("Model endpoints")
    ep = s.get(Endpoint, _need(a, "id"))
    if not ep:
        raise ToolError("Endpoint not found")
    return _ep_view(ep_api.ep_out(ep, s))


@tool("add_endpoint", "Add a model endpoint (OpenAI-compatible server) and discover its models. The api_key is write-only.", "write", _props(ep_api.EndpointIn), True, target="endpoints")
async def add_endpoint(a, s):
    need_global("Model endpoints")
    return _ep_view(await ep_api.add_endpoint(_parse(ep_api.EndpointIn, a), s))


@tool("update_endpoint", "Rename an endpoint or change its URL / API key (the key is write-only; send an empty string to clear it). Optional `if_revision` guards against a change made meanwhile.", "write",
      _props(ep_api.EndpointPatch, {"id": INT, "if_revision": REV}, ["id"]), True, target="endpoints")
def update_endpoint(a, s):
    need_global("Model endpoints")
    ep = s.get(Endpoint, _need(a, "id"))
    if not ep:
        raise ToolError("Endpoint not found")
    _check_rev(a, _ep_view(ep_api.ep_out(ep, s))["revision"], required=False)
    if ep.api_key and a.get("base_url") and "api_key" not in a and _origin(a["base_url"]) != _origin(ep.base_url):
        raise ToolError("Changing the address of an endpoint that has a stored API key needs the key sent again (api_key; an empty string clears it), "
                        "so the stored key is never sent to a new server by accident")
    return _ep_view(ep_api.patch_endpoint(ep.id, _parse(ep_api.EndpointPatch, _without(a, "id")), s))


@tool("rescan_endpoint", "Ask the endpoint for its models again and refresh capabilities.", "write", _obj({"id": INT, "probe": {"type": "boolean"}}, ["id"]), True, target="endpoints")
async def rescan_endpoint(a, s):
    need_global("Model endpoints")
    return _ep_view(await ep_api.rescan(_need(a, "id"), a.get("probe", True) is not False, s))


@tool("delete_endpoint", "Delete a model endpoint and its models (removes them from any gateway). `confirm` must equal the endpoint's name.", "delete",
      _obj({"id": INT, "confirm": CONFIRM}, ["id", "confirm"]), True, True, "endpoints", dry=True)
def delete_endpoint(a, s):
    need_global("Model endpoints")
    ep = s.get(Endpoint, _need(a, "id"))
    if not ep:
        raise ToolError("Endpoint not found")
    _confirm(a, ep.name)
    if _dry(a):
        ids = [m.id for m in s.exec(select(Model).where(Model.endpoint_id == ep.id)).all()]
        used = sorted({s.get(Gateway, gm.gateway_id).slug for mem in s.exec(select(Member).where(Member.model_id.in_(ids))).all() if ids
                       for gm in [s.get(GatewayModel, mem.gateway_model_id)] if gm and s.get(Gateway, gm.gateway_id)})
        return {"dry_run": True, "valid": True, "would_delete": {"endpoint": ep.name, "models": len(ids), "members_removed_from_gateways": used}}
    return ep_api.delete_endpoint(ep.id, s)


@tool("update_model", "Change one discovered model: capabilities, max concurrent slots or enabled. Optional `if_revision` (the model's revision from get_endpoint).", "write",
      _props(ep_api.ModelPatch, {"model_id": INT, "if_revision": REV}, ["model_id"]), True, target="models", dry=True)
def update_model(a, s):
    need_global("Models")
    m = s.get(Model, _need(a, "model_id"))
    if not m:
        raise ToolError("Model not found")
    _check_rev(a, _model_rev(m), required=False)
    patch = _parse(ep_api.ModelPatch, _without(a, "model_id"))
    if _dry(a):
        new = {k: v for k, v in patch.model_dump().items() if v is not None}
        cur = {"capabilities": sorted(m.capabilities or []), "max_slots": m.max_slots, "enabled": m.enabled}
        return {"dry_run": True, "valid": True, "changes": {k: {"from": cur[k], "to": v} for k, v in new.items() if cur[k] != (sorted(v) if k == "capabilities" else v)}}
    out = ep_api.patch_model(m.id, patch, s)
    return {**out, "revision": _model_rev(s.get(Model, m.id))}


@tool("refresh_voices", "Ask a text-to-speech model's upstream for its voice list again.", "write", _obj({"model_id": INT}, ["model_id"]), True, target="models")
async def refresh_voices(a, s):
    need_global("Models")
    return await ep_api.refresh_voices(_need(a, "model_id"), s)


# ------------------------------------------------------------------ MCP endpoints
@tool("list_mcp_endpoints", "List the MCP endpoints (external MCP servers the gateway connects to). Header values are never shown.", "read", _obj())
def list_mcp_endpoints(a, s):
    need_global("MCP endpoints")
    return [_mep_view(e) for e in mep_api.list_endpoints(s)]


@tool("get_mcp_endpoint", "Read one MCP endpoint including the tools / resources / prompts it offers.", "read", _obj({"id": INT}, ["id"]))
def get_mcp_endpoint(a, s):
    need_global("MCP endpoints")
    i = _need(a, "id")
    return {**_mep_view(mep_api.get_endpoint(i, s)), "items": mep_api.endpoint_items(i, s)}


@tool("add_mcp_endpoint", "Connect an external MCP server (url, transport auto|http|sse, optional headers such as Authorization; header values are write-only).", "write",
      _props(mep_api.EndpointIn), True, target="mcp-endpoints")
async def add_mcp_endpoint(a, s):
    need_global("MCP endpoints")
    return _mep_view(await mep_api.create_endpoint(_parse(mep_api.EndpointIn, a), s))


@tool("update_mcp_endpoint", "Change an MCP endpoint (name, url, transport, headers). Omitted headers are removed; an empty value keeps the saved value of that header. Optional `if_revision`.", "write",
      _props(mep_api.EndpointPatch, {"id": INT, "if_revision": REV}, ["id"]), True, target="mcp-endpoints")
async def update_mcp_endpoint(a, s):
    need_global("MCP endpoints")
    i = _need(a, "id")
    _check_rev(a, _mep_view(mep_api.get_endpoint(i, s))["revision"], required=False)
    cur = s.get(McpEndpoint, i)
    if cur and a.get("url") and _origin(a["url"]) != _origin(cur.url) and any(v == "" for v in (a.get("headers") or {}).values()):
        raise ToolError("Changing the address of an MCP endpoint cannot keep its saved header values (an empty value keeps the saved one): "
                        "send each header value again, or leave the header out to remove it, so saved credentials are never sent to a new server")
    return _mep_view(await mep_api.update_endpoint(i, _parse(mep_api.EndpointPatch, _without(a, "id")), s))


@tool("rescan_mcp_endpoint", "Reconnect to an MCP endpoint and refresh its tools, resources and prompts.", "write", _obj({"id": INT}, ["id"]), True, target="mcp-endpoints")
async def rescan_mcp_endpoint(a, s):
    need_global("MCP endpoints")
    return _mep_view(await mep_api.rescan_endpoint(_need(a, "id"), s))


@tool("delete_mcp_endpoint", "Delete an MCP endpoint. `confirm` must equal its name. One used by MCP gateways needs force=true.", "delete",
      _obj({"id": INT, "confirm": CONFIRM, "force": {"type": "boolean"}}, ["id", "confirm"]), True, True, "mcp-endpoints", dry=True)
async def delete_mcp_endpoint(a, s):
    need_global("MCP endpoints")
    ep = s.get(McpEndpoint, _need(a, "id"))
    if not ep:
        raise ToolError("MCP endpoint not found")
    _confirm(a, ep.name)
    if _dry(a):
        used = mep_api.ep_out(ep, s)["used_by"]
        return {"dry_run": True, "valid": not used or bool(a.get("force")), "would_delete": {"endpoint": ep.name, "used_by_mcp_gateways": used, "needs_force": bool(used)}}
    return await mep_api.delete_endpoint(ep.id, bool(a.get("force")), s)


# ------------------------------------------------------------------ MCP gateways
@tool("list_mcp_gateways", "List the MCP gateways (several MCP endpoints behind one MCP URL), each with a `revision`.", "read", _obj())
def list_mcp_gateways(a, s):
    return [_mgw_view(g) for g in mgw_api.list_gateways(s) if gateway_ok(g["slug"])]


@tool("get_mcp_gateway", "Read one MCP gateway with its members, the tool catalog it serves and its `revision`.", "read", _obj({"id": INT}, ["id"]))
def get_mcp_gateway(a, s):
    gw = _mcp_gateway(s, _need(a, "id"))
    return {**_mgw_view(mgw_api.gw_out(gw, s)), "catalog": mgw_api.catalog(gw.id, s)}


def _dry_mcp_gateway(s: Session, body: mgw_api.GatewayIn, gw: Optional[McpGateway] = None, old: Optional[mgw_api.GatewayIn] = None) -> dict:
    errors: list = []
    try:
        mgw_api._validate(body, s)
    except HTTPException as e:
        errors.append(_message(e))
    slug = mgw_api.slugify(body.slug or (gw.slug if gw else body.name))
    other = s.exec(select(McpGateway).where(McpGateway.slug == slug)).first()
    if other and (gw is None or other.id != gw.id):
        errors.append(f"Slug '{slug}' already in use")
    res = {"dry_run": True, "valid": not errors, "errors": errors}
    if old is not None:
        o, n = old.model_dump(), body.model_dump()
        res["changes"] = {k: {"from": o[k], "to": n[k]} for k in o if o[k] != n[k]}
    else:
        res["would_create"] = {**body.model_dump(), "slug": slug}
    return res


@tool("create_mcp_gateway", "Create an MCP gateway from MCP endpoints (members = [{endpoint_id, prefix?, enabled_items?}]).", "write", _props(mgw_api.GatewayIn), True, target="mcp-gateways", dry=True)
def create_mcp_gateway(a, s):
    body = _parse(mgw_api.GatewayIn, _without(a))
    need_slug(mgw_api.slugify(body.slug or body.name))
    _mcp_upstream_gate(s, body)
    if _dry(a):
        return _dry_mcp_gateway(s, body)
    return _mgw_view(mgw_api.create_gateway(body, s))


@tool("update_mcp_gateway", "Change an MCP gateway. Only the fields you send change; `members`, when sent, replaces all members. `if_revision` (from get_mcp_gateway) is required.", "write",
      _props(mgw_api.GatewayIn, {"id": INT, "if_revision": REV}, ["id", "if_revision"], drop_required=True), True, target="mcp-gateways", dry=True)
def update_mcp_gateway(a, s):
    gw = _mcp_gateway(s, _need(a, "id"))
    cur = mgw_api.gw_out(gw, s)
    base = _mgw_base(cur)
    _check_rev(a, _mgw_view(cur)["revision"], required=True)
    body = _parse(mgw_api.GatewayIn, {**base, **_without(a, "id")})
    if "slug" in a:
        need_slug(mgw_api.slugify(body.slug or gw.slug))
    _mcp_upstream_gate(s, body)
    if _dry(a):
        return _dry_mcp_gateway(s, body, gw, mgw_api.GatewayIn(**base))
    return _mgw_view(mgw_api.update_gateway(gw.id, body, s))


@tool("delete_mcp_gateway", "Delete an MCP gateway and its keys. `confirm` must equal its slug.", "delete", _obj({"id": INT, "confirm": CONFIRM}, ["id", "confirm"]), True, True, "mcp-gateways", dry=True)
def delete_mcp_gateway(a, s):
    gw = _mcp_gateway(s, _need(a, "id"))
    _confirm(a, gw.slug)
    if _dry(a):
        return {"dry_run": True, "valid": True, "would_delete": {"slug": gw.slug, "members": len(s.exec(select(McpGatewayMember).where(McpGatewayMember.gateway_id == gw.id)).all()),
                                                                   "api_keys": len(s.exec(select(McpApiKey).where(McpApiKey.gateway_id == gw.id)).all())}}
    return mgw_api.delete_gateway(gw.id, s)


@tool("list_mcp_gateway_keys", "List the API keys of an MCP gateway (never the key values).", "keys", _obj({"gateway_id": INT}, ["gateway_id"]))
def list_mcp_gateway_keys(a, s):
    return mgw_api.list_keys(_mcp_gateway(s, _need(a, "gateway_id")).id, s)


@tool("create_mcp_gateway_key", "Create an API key for an MCP gateway. The plaintext key is returned ONCE in this result.", "keys",
      _props(mgw_api.KeyIn, {"gateway_id": INT}, ["gateway_id"]), True, target="mcp-keys")
def create_mcp_gateway_key(a, s):
    gw = _mcp_gateway(s, _need(a, "gateway_id"))
    return mgw_api.create_key(gw.id, _parse(mgw_api.KeyIn, _without(a, "gateway_id")), s)


@tool("update_mcp_gateway_key", "Change an MCP gateway key. Fields you omit keep their value.", "keys", _props(mgw_api.KeyIn, {"key_id": INT}, ["key_id"]), True, target="mcp-keys")
def update_mcp_gateway_key(a, s):
    k = s.get(McpApiKey, _need(a, "key_id"))
    if not k:
        raise ToolError("Key not found")
    _mcp_gateway(s, k.gateway_id)
    base = {f: getattr(k, f) for f in mgw_api.KeyIn.model_fields}
    return mgw_api.update_key(k.id, _parse(mgw_api.KeyIn, {**base, **_without(a, "key_id")}), s)


@tool("delete_mcp_gateway_key", "Delete an MCP gateway key. `confirm` must equal the key's name (or its id when it has no name).", "delete",
      _obj({"key_id": INT, "confirm": CONFIRM}, ["key_id", "confirm"]), True, True, "mcp-keys")
def delete_mcp_gateway_key(a, s):
    k = s.get(McpApiKey, _need(a, "key_id"))
    if not k:
        raise ToolError("Key not found")
    _mcp_gateway(s, k.gateway_id)
    _confirm(a, k.name or str(k.id))
    return mgw_api.delete_key(k.id, s)


# ------------------------------------------------------------------ unified endpoint
@tool("get_unified", "Read the unified endpoint (/unified/v1) settings: which gateways and upstream models it exposes, their aliases and the names clients can use. Its API keys are not shown here.", "read", _obj())
def get_unified(a, s):
    need_global("The unified endpoint")
    return uni_api.view()


@tool("update_unified", "Change the unified endpoint. Only the parts you send change: `enabled`, `gateways` (replaces the exposed gateways) and `models` (replaces the directly exposed upstream models).",
      "write", _props(uni_api.UnifiedIn), True, target="unified")
def update_unified(a, s):
    need_global("The unified endpoint")
    return uni_api.put_unified(_parse(uni_api.UnifiedIn, a))


# ------------------------------------------------------------------ unified endpoint keys (scope: unified-keys)
@tool("list_unified_keys", "List the API keys of the unified endpoint (never the key values).", "unified-keys", _obj())
def list_unified_keys(a, s):
    need_global("The unified endpoint's keys")
    return [{"id": k["id"], "name": k["name"], "prefix": k["prefix"], "created_at": k["created_at"]} for k in st.get_all()["unified_keys"]]


@tool("create_unified_key", "Create an API key for the unified endpoint. The plaintext key is returned ONCE in this result.", "unified-keys",
      _props(uni_api.KeyIn), True, target="unified-keys")
def create_unified_key(a, s):
    need_global("The unified endpoint's keys")
    return uni_api.create_key(_parse(uni_api.KeyIn, a))


@tool("delete_unified_key", "Delete a unified endpoint key. `confirm` must equal the key's name.", "delete",
      _obj({"id": {"type": "string"}, "confirm": CONFIRM}, ["id", "confirm"]), True, True, "unified-keys")
def delete_unified_key(a, s):
    need_global("The unified endpoint's keys")
    k = next((x for x in st.get_all()["unified_keys"] if x["id"] == a.get("id")), None)
    if not k:
        raise ToolError("Key not found")
    _confirm(a, k["name"])
    return uni_api.delete_key(k["id"])


# ------------------------------------------------------------------ stats and logs (scope: logs; read-only, metadata only)
@tool("get_stats", "Traffic statistics for the last N minutes (requests, errors, latency percentiles, tokens), optionally for one gateway.", "logs",
      _obj({"minutes": {"type": "integer", "minimum": 1}, "gateway_id": INT}))
def get_stats(a, s):
    if _patterns() is not None:   # a limited key sees its own gateways only
        _visible_gateway(s, _need(a, "gateway_id"))
    return stats_api.stats(int(a.get("minutes") or 60), a.get("gateway_id"), None, s)


_LOG_FIELDS = [*LOG_COLS, "requirements", "council_run_id"]


@tool("list_requests", "Recent gateway requests (metadata only: model, alias, API type, status, timings, tokens, outcome; never prompts or answers).", "logs",
      _obj({"limit": {"type": "integer", "minimum": 1, "maximum": 200}, "gateway_id": INT, "only_errors": {"type": "boolean"}, "problems": {"type": "boolean"}}))
def list_requests(a, s):
    q = select(RequestLog).order_by(RequestLog.id.desc()).limit(max(1, min(int(a.get("limit") or 50), 200)))
    allowed = _allowed_gateway_ids(s)
    if a.get("gateway_id"):
        if allowed is not None and a["gateway_id"] not in allowed:
            raise ToolError(f"This key may not use gateway {a['gateway_id']}")
        q = q.where(RequestLog.gateway_id == a["gateway_id"])
    elif allowed is not None:
        q = q.where(RequestLog.gateway_id.in_(allowed))
    if a.get("only_errors"):
        q = q.where(RequestLog.ok == False)  # noqa: E712
    if a.get("problems"):
        q = q.where(RequestLog.outcome.in_(["cut_by_limit", "cut_in_reasoning", "no_answer", "truncated", "stream_error", "filtered", "empty", "blocked", "invalid_output"]))
    return [{f: getattr(r, f, None) for f in _LOG_FIELDS if hasattr(r, f)} for r in s.exec(q).all()]


@tool("list_mcp_calls", "Recent calls served by an MCP gateway and per-tool counts of the last 24 hours (never arguments or results).", "logs",
      _obj({"gateway_id": INT, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, ["gateway_id"]))
def list_mcp_calls(a, s):
    gw = _mcp_gateway(s, _need(a, "gateway_id"))
    return mgw_api.calls(gw.id, int(a.get("limit") or 50), s)


@tool("list_audit", "The audit log: who changed what in the admin interface and through the admin MCP (field names only, never values).", "logs",
      _obj({"limit": {"type": "integer", "minimum": 1, "maximum": 200}, "before_id": INT, "action": {"type": "string"}, "target_type": {"type": "string"}, "actor": {"type": "string"}}))
def list_audit(a, s):
    need_global("The audit log")
    return maint_api.audit_list(max(1, min(int(a.get("limit") or 50), 200)), a.get("before_id"), None, None, a.get("action"), a.get("target_type"), a.get("actor"), s)


@tool("list_capabilities", "The capability names a model can have (chat, vision, tts, ...) and the routing strategies a gateway can use.", "read", _obj())
def list_capabilities(a, s):
    return ep_api.capabilities()


# ------------------------------------------------------------------ overview (scope: read)
def _clean_err(text) -> Optional[str]:
    return None if text is None else _SECRET.sub("[redacted]", str(text))[:300]


@tool("get_overview", "One-call picture of this SmartGateway: version, model endpoints and their health, gateways (models, aliases, strategy), unified endpoint, MCP endpoints / gateways, and what this key may do.", "read", _obj())
def get_overview(a, s):
    key = current_key.get()
    eps = []
    for e in (ep_api.list_endpoints(s) if _patterns() is None else []):   # endpoints are global: a gateway-limited key does not see them
        eps.append({"id": e["id"], "name": e["name"], "status": e.get("status"), "last_error": _clean_err(e.get("last_error")),
                    "models": [{"id": m["id"], "upstream_id": m["upstream_id"], "capabilities": m["capabilities"], "enabled": m["enabled"]} for m in e["models"]]})
    gws = [{"id": g["id"], "slug": g["slug"], "name": g["name"], "kind": g["kind"], "strategy": g["strategy"], "has_keys": g["has_keys"], "revision": g["revision"],
            "models": [{"public_name": m["public_name"], "aliases": m.get("aliases") or [], "members": len(m["members"]), "enabled": m["enabled"]} for m in g["models"]]}
           for g in list_gateways({}, s)]
    out = {"version": config.VERSION, "endpoints": eps, "gateways": gws,
           "mcp": {"endpoints": [{"id": e["id"], "name": e["name"], "status": e.get("status")} for e in (mep_api.list_endpoints(s) if _patterns() is None else [])],
                   "gateways": [{"id": g["id"], "slug": g["slug"], "name": g["name"]} for g in list_mcp_gateways({}, s)]},
           "this_key": {"name": key.name if key else None, "scopes": list(key.scopes or []) if key else [], "allowed_gateways": _patterns()}}
    if _patterns() is None:
        u = uni_api.view()
        out["unified"] = {"enabled": u["enabled"], "names": u["model_names"]}
    return out


# ------------------------------------------------------------------ settings (scope: settings; an allow-list, never Redis or credentials)
SETTINGS_WRITE = ("cache_default_ttl", "cache_max_entry_kb", "cache_fallback_memory", "log_retention_days", "compression_retention_days", "stress_retention_days",
                  "audit_retention_days", "council_retention_days", "mcp_retention_days", "ip_rpm")
SETTINGS_READ = (*SETTINGS_WRITE, "ip_rpm_env", "redis_enabled")


def _settings_view() -> dict:
    v = settings_api.view()
    return {k: v[k] for k in SETTINGS_READ if k in v}


@tool("get_settings", "Read the cache, retention and per-IP limit settings (no Redis address or credentials).", "settings", _obj())
def get_settings(a, s):
    need_global("Settings")
    return _settings_view()


@tool("update_settings", "Change cache TTL / entry size / memory fallback, the retention periods (days, 0 = keep) or the per-IP request limit. Redis, the admin password and the admin MCP switch cannot be changed here.",
      "settings", {"type": "object", "additionalProperties": False, "required": [],
                   "properties": {k: v for k, v in settings_api.SettingsIn.model_json_schema()["properties"].items() if k in SETTINGS_WRITE}}, True, target="settings")
async def update_settings(a, s):
    need_global("Settings")
    bad = sorted(k for k in a if k not in SETTINGS_WRITE)
    if bad:
        raise ToolError(f"Not changeable through the admin MCP: {', '.join(bad)}. Allowed: {', '.join(SETTINGS_WRITE)}")
    if not a:
        raise ToolError("Send at least one setting")
    try:
        await settings_api.put_settings(_parse(settings_api.SettingsIn, a))
    except HTTPException as e:
        raise ToolError(_message(e))
    return _settings_view()


@tool("clear_cache", "Empty the response cache (all gateways).", "settings", _obj(), True, True, "cache")
async def clear_cache(a, s):
    need_global("The response cache")
    return await settings_api.cache_clear()


# ------------------------------------------------------------------ content filters (scope: filters)
@tool("list_content_filters", "List the content filter library: filters (regex rules) and groups, with where they are used.", "filters", _obj())
def list_content_filters(a, s):
    need_global("The content filter library")
    return cf_api.list_library(s)


@tool("create_content_filter", "Create a content filter (regex `pattern`, stage input|output|both, action block|redact|flag, optional validator).", "filters", _props(cf_api.FilterIn), True, target="content-filters")
def create_content_filter(a, s):
    need_global("The content filter library")
    return cf_api.create_filter(_parse(cf_api.FilterIn, a), s)


@tool("update_content_filter", "Replace a content filter's definition (send all fields).", "filters", _props(cf_api.FilterIn, {"id": INT}, ["id"]), True, target="content-filters")
def update_content_filter(a, s):
    need_global("The content filter library")
    return cf_api.update_filter(_need(a, "id"), _parse(cf_api.FilterIn, _without(a, "id")), s)


@tool("create_filter_group", "Create a group of content filters.", "filters", _props(cf_api.GroupIn), True, target="content-filters")
def create_filter_group(a, s):
    need_global("The content filter library")
    return cf_api.create_group(_parse(cf_api.GroupIn, a), s)


@tool("update_filter_group", "Replace a content filter group (send all fields).", "filters", _props(cf_api.GroupIn, {"id": INT}, ["id"]), True, target="content-filters")
def update_filter_group(a, s):
    need_global("The content filter library")
    return cf_api.update_group(_need(a, "id"), _parse(cf_api.GroupIn, _without(a, "id")), s)


@tool("delete_content_filter", "Delete a content filter. `confirm` must equal its name. One used by gateway models needs force=true.", "delete",
      _obj({"id": INT, "confirm": CONFIRM, "force": {"type": "boolean"}}, ["id", "confirm"]), True, True, "content-filters")
def delete_content_filter(a, s):
    need_global("The content filter library")
    f = s.get(ContentFilter, _need(a, "id"))
    if not f:
        raise ToolError("Filter not found")
    _confirm(a, f.name)
    return cf_api.delete_filter(f.id, bool(a.get("force")), s)


@tool("delete_filter_group", "Delete a content filter group. `confirm` must equal its name. One used by gateway models needs force=true.", "delete",
      _obj({"id": INT, "confirm": CONFIRM, "force": {"type": "boolean"}}, ["id", "confirm"]), True, True, "content-filters")
def delete_filter_group(a, s):
    need_global("The content filter library")
    g = s.get(FilterGroup, _need(a, "id"))
    if not g:
        raise ToolError("Group not found")
    _confirm(a, g.name)
    return cf_api.delete_group(g.id, bool(a.get("force")), s)


# ------------------------------------------------------------------ tests (scope: test; they use upstream quota and are logged like normal traffic)
@tool("test_gateway", "Send one small chat request through a gateway and report the answer, status and timing. Uses upstream quota and shows in the request log.", "test",
      _obj({"id": INT, "model": {"type": "string", "description": "Public model or alias (optional when the gateway has one model)"},
            "prompt": {"type": "string"}, "max_tokens": {"type": "integer", "minimum": 1, "maximum": 256}}, ["id"]), True, target="tests")
async def test_gateway(a, s):
    gw = _visible_gateway(s, _need(a, "id"))
    body = {"model": str(a.get("model") or ""), "messages": [{"role": "user", "content": str(a.get("prompt") or "Reply with the single word OK.")[:2000]}],
            "max_tokens": max(1, min(int(a.get("max_tokens") or 32), 256)), "stream": False}
    t0 = time.time()
    resp = await proxy.dispatch(gw, None, "chat/completions", body, None, {})
    ms = int((time.time() - t0) * 1000)
    try:
        data = json.loads(bytes(resp.body))
    except Exception:  # noqa: BLE001
        data = {}
    ok = resp.status_code < 400
    msg = None if ok else ((data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else str(data.get("error") or ""))
    reply = None
    if ok:
        try:
            reply = data["choices"][0]["message"].get("content")
        except Exception:  # noqa: BLE001
            reply = None
    return {"ok": ok, "status": resp.status_code, "ms": ms, "model": data.get("model"), "reply": reply, "usage": data.get("usage"), "error": _clean_err(msg)}


@tool("test_endpoint", "Check that a model endpoint answers (GET /models) and refresh its online/offline status. No model is called, no quota used.", "test",
      _obj({"id": INT}, ["id"]), True, target="tests")
async def test_endpoint(a, s):
    need_global("Model endpoints")
    i = _need(a, "id")
    if not s.get(Endpoint, i):
        raise ToolError("Endpoint not found")
    await health.check_endpoint(i)
    s.expire_all()
    ep = s.get(Endpoint, i)
    return {"ok": ep.status == "online", "status": ep.status, "error": _clean_err(ep.last_error), "checked_at": ep.last_checked}


@tool("test_mcp_endpoint", "Connect to an MCP endpoint, list what it offers and close the connection (nothing is called or saved).", "test",
      _obj({"id": INT}, ["id"]), True, target="tests")
async def test_mcp_endpoint(a, s):
    need_global("MCP endpoints")
    ep = s.get(McpEndpoint, _need(a, "id"))
    if not ep:
        raise ToolError("MCP endpoint not found")
    res = await registry.probe(ep.url, registry.headers_of(ep), ep.transport)
    return {**res, **({"error": _clean_err(res.get("error"))} if res.get("error") else {})}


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


async def execute(t: Tool, args: dict, key: Optional[AdminMcpKey] = None) -> Any:
    """Run one tool and return JSON-able data. Raises ToolError for problems the agent can fix."""
    if args.get("dry_run") is not None and not t.dry:
        raise ToolError(f"'{t.name}' does not support dry_run (supported: {', '.join(sorted(x.name for x in TOOLS.values() if x.dry))})")
    token = current_key.set(key)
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
    finally:
        current_key.reset(token)
    return _plain(out)


def render(data: Any) -> str:
    text = json.dumps(data, ensure_ascii=False, indent=1)
    return text if len(text) <= MAX_OUT else text[:MAX_OUT] + "\n... (truncated; narrow the request)"
