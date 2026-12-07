import { useEffect, useState } from "react";
import { Bot, Copy, KeyRound, Pencil, Plus, Trash2 } from "lucide-react";
import { api } from "../api";
import { Modal } from "./ui";

const SCOPES: [string, string][] = [
  ["read", "Read: list and inspect gateways, endpoints, MCP endpoints/gateways and the unified endpoint"],
  ["write", "Write: create and change gateways, endpoints, MCP endpoints/gateways and the unified endpoint"],
  ["delete", "Delete: remove gateways and endpoints (each call must repeat the item's name)"],
  ["keys", "Keys: create and manage the API keys of gateways (a new key's value is returned to the agent once)"],
  ["logs", "Logs: read stats, the request log (metadata only), MCP call stats and the audit log"],
  ["test", "Test: send a small test request through a gateway and check endpoints (uses upstream quota)"],
  ["settings", "Settings: read and change cache, retention and per-IP limit settings, clear the cache"],
  ["filters", "Filters: manage content filters and groups, and change a gateway model's guardrails"],
  ["unified-keys", "Unified keys: create and list the API keys of the unified endpoint (a new key's value is returned once; deleting also needs the delete scope)"],
];

function KeyForm({ init, onClose, onDone }: { init?: any; onClose: () => void; onDone: (created?: any) => void }) {
  const [f, setF] = useState<any>({ name: init?.name || "", scopes: init?.scopes || ["read"], rpm_limit: init?.rpm_limit ?? 60, expires_days: "", gateways: (init?.allowed_gateways || []).join(", ") });
  const [err, setErr] = useState("");
  const save = async () => {
    const body = { name: f.name, scopes: f.scopes, enabled: init?.enabled ?? true, rpm_limit: f.rpm_limit === "" ? null : +f.rpm_limit, allowed_gateways: f.gateways.split(",").map((x: string) => x.trim()).filter(Boolean),
      expires_at: f.expires_days ? Date.now() / 1000 + +f.expires_days * 86400 : init?.expires_at ?? null };
    try {
      const r = init ? await api(`/api/mcp-admin-keys/${init.id}`, { method: "PATCH", json: body }) : await api("/api/mcp-admin-keys", { method: "POST", json: body });
      onDone(init ? undefined : r); onClose();
    } catch (e: any) { setErr(e.message); }
  };
  const toggle = (s: string, on: boolean) => setF({ ...f, scopes: on ? [...f.scopes, s] : f.scopes.filter((x: string) => x !== s) });
  return (
    <Modal title={init ? `Edit key · ${init.name}` : "New admin MCP key"} onClose={onClose}>
      <div className="space-y-4">
        <div><label className="lbl">Name</label><input className="input" value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} placeholder="e.g. claude-code" autoFocus /></div>
        <div><label className="lbl">What this key may do</label>
          <div className="space-y-1.5">{SCOPES.map(([s, d]) => (
            <label key={s} className="flex cursor-pointer items-start gap-2 text-sm"><input className="mt-1" type="checkbox" checked={f.scopes.includes(s)} onChange={(e) => toggle(s, e.target.checked)} /><span><span className="mono">{s}</span> <span className="text-[#8e8e9a]">{d.split(": ")[1]}</span></span></label>))}</div></div>
        <div className="grid grid-cols-2 gap-3">
          <div><label className="lbl">Requests / minute</label><input type="number" min={1} className="input" value={f.rpm_limit} onChange={(e) => setF({ ...f, rpm_limit: e.target.value })} /></div>
          <div><label className="lbl">Expires in (days)</label><input type="number" min={1} className="input" placeholder={init?.expires_at ? "keep current" : "never"} value={f.expires_days} onChange={(e) => setF({ ...f, expires_days: e.target.value })} /></div>
        </div>
        <div><label className="lbl">Allowed gateways <span className="normal-case text-[#787884]">(empty = all)</span></label><input className="input mono" value={f.gateways} onChange={(e) => setF({ ...f, gateways: e.target.value })} placeholder="e.g. team-a-*, support-bot" />
          <p className="mt-1 text-xs text-[#787884]">Slugs or patterns with *. The key can only see and change matching gateways (and MCP gateways) and cannot use the global tools (unified endpoint, settings, audit log).</p></div>
        {err && <div className="rounded-md border border-red-400/30 bg-red-400/10 p-2.5 text-sm text-red-300">{err}</div>}
        <div className="flex justify-end gap-2"><button className="btn" onClick={onClose}>Cancel</button><button className="btn primary" disabled={!f.name || !f.scopes.length} onClick={save}>{init ? "Save" : "Create key"}</button></div>
      </div>
    </Modal>
  );
}

export default function AdminMcp() {
  const [on, setOn] = useState<boolean | null>(null);
  const [keys, setKeys] = useState<any[]>([]);
  const [form, setForm] = useState<any>(null);
  const [created, setCreated] = useState<any>(null);
  const [err, setErr] = useState("");
  const load = () => { api("/api/settings").then((s) => setOn(!!s.admin_mcp_enabled)); api("/api/mcp-admin-keys").then(setKeys); };
  useEffect(() => { load(); }, []);
  const flip = async () => { setErr(""); try { await api("/api/settings", { method: "PUT", json: { admin_mcp_enabled: !on } }); load(); } catch (e: any) { setErr(e.message); } };
  const toggle = async (k: any) => { await api(`/api/mcp-admin-keys/${k.id}`, { method: "PATCH", json: { ...k, enabled: !k.enabled } }); load(); };
  const del = async (k: any) => { if (confirm(`Delete key "${k.name}"?`)) { await api(`/api/mcp-admin-keys/${k.id}`, { method: "DELETE" }); load(); } };
  const url = `${location.origin}/mcp-admin`;
  return (
    <div className="card card-pad mt-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h3 className="flex items-center gap-2 text-base font-semibold"><Bot size={17} /> Agent control (admin MCP) <span className="chip" style={{ color: "#d1a553", background: "#d1a5531f" }} title="Experimental: the tools and their behaviour may change">Experimental</span></h3>
          <p className="mt-1 text-sm text-[#8e8e9a]">An MCP server that lets AI agents manage this gateway: gateways, model endpoints, MCP endpoints and gateways, the unified endpoint, and read stats. Experimental and off by default: the tools may change between versions. It has its own keys, never the admin password, and every change is written to the audit log. An agent that reads untrusted text can be steered into using its tools, so give keys only the scopes they need.</p>
        </div>
        <label className="btn cursor-pointer whitespace-nowrap"><input type="checkbox" checked={!!on} disabled={on === null} onChange={flip} /> {on ? "Enabled" : "Disabled"}</label>
      </div>
      {err && <div className="mt-3 rounded-md border border-red-400/30 bg-red-400/10 p-2.5 text-sm text-red-300">{err}</div>}
      <div className="mt-4 flex items-center justify-between">
        <h4 className="flex items-center gap-2 text-sm font-semibold"><KeyRound size={15} /> Keys</h4>
        <button className="btn" onClick={() => setForm({})}><Plus size={15} /> New key</button>
      </div>
      {keys.length === 0 ? <p className="mt-2 text-sm text-[#8e8e9a]">No keys yet: even when enabled, nobody can connect until you create one.</p> : (
        <table className="mt-2 w-full text-sm"><tbody>{keys.map((k) => (
          <tr key={k.id} className="border-t border-white/5">
            <td className="py-2.5 pr-3 font-medium">{k.name}</td><td className="mono pr-3 text-xs text-[#8e8e9a]">{k.key_prefix}</td>
            <td className="pr-3">{(k.scopes || []).map((s: string) => <span key={s} className="chip mr-1" style={s === "read" ? undefined : { color: "#d1a553", background: "#d1a5531f" }}>{s}</span>)}</td>
            <td className="pr-3 text-xs text-[#8e8e9a]">{[k.allowed_gateways?.length && `gateways: ${k.allowed_gateways.join(", ")}`, k.rpm_limit && `${k.rpm_limit} rpm`, k.expires_at && `expires ${new Date(k.expires_at * 1000).toLocaleDateString()}`, k.last_used && `used ${new Date(k.last_used * 1000).toLocaleString()}`].filter(Boolean).join(" · ")}</td>
            <td className="pr-3"><input type="checkbox" checked={k.enabled} onChange={() => toggle(k)} title="Enabled" /></td>
            <td className="text-right"><button className="btn !p-1.5" onClick={() => setForm(k)}><Pencil size={14} /></button> <button className="btn danger !p-1.5" onClick={() => del(k)}><Trash2 size={14} /></button></td>
          </tr>))}</tbody></table>)}
      {form && <KeyForm init={form.id ? form : undefined} onClose={() => setForm(null)} onDone={(c) => { load(); if (c) setCreated(c); }} />}
      {created && (
        <Modal title="Copy your new key" onClose={() => setCreated(null)}>
          <div className="space-y-3">
            <div className="rounded-md border border-[#d1a553]/30 bg-[#d1a553]/10 p-3 text-sm text-[#e6c27a]">This is the only time the key is shown. Store it somewhere safe.</div>
            <div className="mono flex items-center justify-between gap-2 rounded-md border border-white/10 bg-black/30 px-3 py-2 text-xs"><span className="break-all">{created.key}</span>
              <button className="btn !p-1.5" onClick={() => navigator.clipboard?.writeText(created.key)}><Copy size={14} /></button></div>
            <pre className="mono scroll-thin overflow-x-auto rounded-md bg-black/40 p-3 text-[11px] text-[#a79cff]">{`claude mcp add --transport http smartgateway-admin ${url} \\\n  --header "Authorization: Bearer ${created.key}"`}</pre>
            {!on && <p className="text-sm text-[#d1a553]">The admin MCP server is still disabled: switch it on above.</p>}
            <div className="flex justify-end"><button className="btn primary" onClick={() => setCreated(null)}>Done</button></div>
          </div>
        </Modal>
      )}
    </div>
  );
}
