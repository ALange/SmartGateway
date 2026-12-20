import { useEffect, useState } from "react";
import { ShieldCheck, RefreshCw, Check as Tick, AlertTriangle } from "lucide-react";
import { api } from "../api";
import { PageHeader } from "../components/ui";
import { Check, Section } from "../components/FinetuneForm";

const MODES: [string, string][] = [["off", "Off"], ["log", "Log only (change nothing)"], ["redact", "Redact (mask the findings)"], ["block", "Block the response"]];
const CHECKS: [string, string, string][] = [
  ["injection", "Injected instructions", "Text that tells the model to ignore its rules, reveal its prompt or send data away."],
  ["secrets", "Leaked credentials", "API keys, tokens, private keys and password assignments."],
  ["links", "Tracking and exfiltration links", "Images or links that carry data in the address, and javascript: links."],
  ["hidden", "Hidden characters", "Invisible characters that can carry instructions a person cannot see."],
  ["pii", "Personal data", "Emails, phone and card numbers, IBAN and similar. Off by default: tools often return these on purpose."],
];
const when = (t?: number | null) => (t ? new Date(t * 1000).toLocaleString() : "");

function Flags({ flags }: { flags: any[] }) {
  return <>{(flags || []).map((f) => <span key={f.rule} className="chip mr-1" style={{ color: f.severity === "high" ? "#f87171" : "#e0a458", background: f.severity === "high" ? "#f871711f" : "#e0a4581f" }}>{f.rule.replace(/_/g, " ")}</span>)}</>;
}

export default function McpSecurity() {
  const [ov, setOv] = useState<any>(null);
  const [held, setHeld] = useState<any[]>([]);
  const [events, setEvents] = useState<any[]>([]);
  const [chain, setChain] = useState<any>(null);
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const [note, setNote] = useState("");

  const load = async () => {
    try {
      const o = await api("/api/mcp-security");
      setOv(o);
      const [h, e] = await Promise.all([api("/api/mcp-security/held"), api("/api/mcp-security/events?limit=50")]);
      setHeld(h); setEvents(e);
    } catch (e: any) { setErr(e.message); }
  };
  useEffect(() => { load(); const t = setInterval(load, 10000); return () => clearInterval(t); }, []);

  const save = async (patch: any) => {
    setErr(""); setNote("");
    try { await api("/api/mcp-security/config", { method: "PUT", json: patch }); await load(); } catch (e: any) { setErr(e.message); }
  };
  const run = async (name: string, fn: () => Promise<any>) => {
    setBusy(name); setErr(""); setNote("");
    try { await fn(); } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  };
  const scan = () => run("scan", async () => { const r = await api("/api/mcp-security/scan", { method: "POST" }); setNote(`Checked ${r.endpoints} MCP server(s). ${r.held} item(s) held back.`); await load(); });
  const approve = (id: number) => run("a" + id, async () => { await api(`/api/mcp-security/held/${id}/approve`, { method: "POST" }); await load(); });
  const verify = () => run("verify", async () => setChain(await api("/api/mcp-security/chain")));

  if (!ov) return <div className="fadein"><PageHeader title="MCP security" />{err ? <div className="text-sm text-red-300">{err}</div> : <div className="text-sm text-[#8e8e9a]">Loading…</div>}</div>;
  const c = ov.config, rs = c.response_scan;
  const setRs = (p: any) => save({ response_scan: p });
  const toggleCheck = (k: string, on: boolean) => setRs({ checks: on ? [...rs.checks, k] : rs.checks.filter((x: string) => x !== k) });

  return (
    <div className="fadein">
      <PageHeader title="MCP security" sub="Optional protection for the MCP servers behind your MCP gateways. Everything here is off until you switch it on." />
      {err && <div className="mb-4 rounded-md border border-red-400/30 bg-red-400/10 p-3 text-sm text-red-300">{err}</div>}
      {note && <div className="mb-4 rounded-md border border-emerald-400/30 bg-emerald-400/10 p-3 text-sm text-emerald-300">{note}</div>}

      <Section title="Tool pinning" sub="Remember what every tool, resource and prompt looked like when you accepted it. If a server quietly changes one later, or offers one with hidden instructions, it is held back from your gateways until you approve it.">
        <Check checked={c.pin_tools} onChange={(v) => save({ pin_tools: v })} title="Hold back changed and suspicious tools">
          The first time you switch this on, what your servers offer now becomes the accepted version. Checks are heuristics, not a guarantee.
        </Check>
        {c.pin_tools && (
          <>
            <div><button className="btn" disabled={busy === "scan"} onClick={scan}><RefreshCw size={15} className={busy === "scan" ? "animate-spin" : ""} /> Check the servers now</button></div>
            {held.length === 0 ? <div className="flex items-center gap-2 text-sm text-emerald-300"><ShieldCheck size={16} /> Nothing is held back.</div> : (
              <div className="grid gap-3">
                {held.map((h) => (
                  <div key={h.id} className="rounded-xl border border-amber-400/30 bg-amber-400/5 p-4">
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div>
                        <div className="flex items-center gap-2 font-semibold"><AlertTriangle size={16} className="text-amber-300" />{h.endpoint} · {h.kind} <code>{h.name}</code></div>
                        <div className="mt-1 text-xs text-[#8e8e9a]">{h.state === "changed" ? `Changed after you accepted it (${h.changes.join(", ")}) · ${when(h.held_at)}` : "Its description looks suspicious"}</div>
                        <div className="mt-2"><Flags flags={h.flags} /></div>
                      </div>
                      <button className="btn primary" disabled={busy === "a" + h.id} onClick={() => approve(h.id)}><Tick size={15} /> Approve and serve it</button>
                    </div>
                    {h.state === "changed" && h.before !== h.after && (
                      <div className="mt-3 grid gap-2 md:grid-cols-2 text-xs">
                        <div><div className="mb-1 text-[#8e8e9a]">Before</div><pre className="whitespace-pre-wrap rounded-lg bg-black/30 p-2">{h.before || "(no description)"}</pre></div>
                        <div><div className="mb-1 text-[#8e8e9a]">Now</div><pre className="whitespace-pre-wrap rounded-lg bg-black/30 p-2">{h.after || "(no description)"}</pre></div>
                      </div>
                    )}
                    {h.state === "suspicious" && <pre className="mt-3 whitespace-pre-wrap rounded-lg bg-black/30 p-2 text-xs">{h.after || "(no description)"}</pre>}
                  </div>
                ))}
              </div>
            )}
          </>
        )}
      </Section>

      <Section title="Response scanning" sub="Check what a server sends back before your client sees it. Content is never stored: only the names of the rules that fired.">
        <label className="grid gap-1 text-sm">What to do with a flagged response
          <select className="input !w-auto" value={rs.mode} onChange={(e) => setRs({ mode: e.target.value })}>{MODES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select>
        </label>
        {rs.mode !== "off" && (
          <>
            <div className="grid gap-3">{CHECKS.map(([k, t, d]) => <Check key={k} checked={rs.checks.includes(k)} onChange={(v) => toggleCheck(k, v)} title={t}>{d}</Check>)}</div>
            <label className="grid gap-1 text-sm">How strict for injected instructions
              <select className="input !w-auto" value={rs.sensitivity} onChange={(e) => setRs({ sensitivity: e.target.value })}>
                <option value="low">Low (only clear attacks)</option><option value="medium">Medium</option><option value="high">High (flag anything suspicious)</option>
              </select>
            </label>
            {rs.mode === "block" && <p className="text-xs text-[#8e8e9a]">A blocked tool call returns an error to the client instead of the server's answer. Start with "Log only" to see what would be caught.</p>}
          </>
        )}
      </Section>

      <Section title="Tamper-evident logs" sub="Seal each new entry of the admin audit log, the MCP call log and this page's event log into a chain. Changing or removing an old entry then shows up when you verify.">
        <Check checked={c.audit_chain} onChange={(v) => save({ audit_chain: v })} title="Seal new log entries">
          Entries written before you switch this on stay as they are. The seal uses a key derived from this instance's secret, so editing the database file is not enough to hide a change. Cutting off the newest entries cannot be detected: note the "head" value now and then.
        </Check>
        <div><button className="btn" disabled={busy === "verify"} onClick={verify}><ShieldCheck size={15} /> Verify the logs now</button></div>
        {chain && (
          <table className="w-full text-sm"><thead><tr className="text-left text-xs text-[#8e8e9a]"><th className="py-1">Log</th><th>Sealed entries</th><th>Not sealed (inside)</th><th>Result</th></tr></thead>
            <tbody>{Object.entries<any>(chain.tables).map(([k, r]) => (
              <tr key={k} className="border-t border-white/5"><td className="py-1.5">{({ audit: "Admin audit log", mcp_calls: "MCP call log", mcp_security: "Security events" } as any)[k] || k}</td><td>{r.sealed}</td><td>{r.unsealed_inside}</td>
                <td>{r.ok ? <span className="text-emerald-300">{r.sealed ? "Intact" : "Nothing sealed yet"}</span> : <span className="text-red-300">Broken at entry #{r.broken_at}: {r.reason}</span>}
                  {r.ok && r.head && <div className="font-mono text-[10px] text-[#787884]" title="Head of the chain: note it to detect cut-off entries later">head {r.head.slice(0, 16)}…</div>}</td></tr>))}</tbody></table>
        )}
      </Section>

      <Section title="Recent activity" sub="Newest first. Rule names only.">
        {events.length === 0 ? <div className="text-sm text-[#8e8e9a]">Nothing yet.</div> : (
          <table className="w-full text-sm"><thead><tr className="text-left text-xs text-[#8e8e9a]"><th className="py-1">When</th><th>What</th><th>Item</th><th>Rules</th></tr></thead>
            <tbody>{events.map((e) => (
              <tr key={e.id} className="border-t border-white/5 align-top"><td className="py-1.5 whitespace-nowrap text-xs text-[#8e8e9a]">{when(e.ts)}</td>
                <td className="whitespace-nowrap">{e.kind} · {e.action}</td><td className="break-all"><code>{e.name}</code></td>
                <td className="text-xs">{(e.rules || []).join(", ")}{e.detail && <div className="text-[#787884]">{e.detail}</div>}</td></tr>))}</tbody></table>
        )}
      </Section>
    </div>
  );
}
