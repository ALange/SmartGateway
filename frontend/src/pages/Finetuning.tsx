import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Pause, Play, Plus, GraduationCap, Settings2 } from "lucide-react";
import { api } from "../api";
import { PageHeader, fmt } from "../components/ui";
import { toForm, toPayload } from "../components/FinetuneForm";

export const size = (b: number) => (b >= 1073741824 ? (b / 1073741824).toFixed(1) + " GB" : b >= 1048576 ? (b / 1048576).toFixed(1) + " MB" : Math.round(b / 1024) + " KB");

export function StateChip({ o }: { o: any }) {
  const on = o.enabled;
  return <span className="chip" style={{ color: on ? "#4ade80" : "#e0a458", background: on ? "#4ade801f" : "#e0a4581f" }}>{on ? "● Recording" : "❚❚ Paused"}</span>;
}

export default function Finetuning() {
  const [items, setItems] = useState<any[] | null>(null);
  const [err, setErr] = useState("");
  const nav = useNavigate();
  const load = () => api("/api/finetune").then(setItems).catch((e) => setErr(e.message));
  useEffect(() => { load(); const t = setInterval(load, 10000); return () => clearInterval(t); }, []);
  const toggle = async (o: any) => {
    try { await api(`/api/gateways/${o.id}/finetune/config`, { method: "PUT", json: { ...toPayload(toForm(o.config)), enabled: !o.enabled } }); load(); } catch (e: any) { setErr(e.message); }
  };
  return (
    <div className="fadein">
      <PageHeader title="Fine-tuning" sub="Turn the conversations of a gateway into a clean dataset for training a smaller, better model."
        actions={<button className="btn primary" onClick={() => nav("/finetuning/new")}><Plus size={16} /> New fine-tuning</button>} />
      {err && <div className="mb-4 rounded-md border border-red-400/30 bg-red-400/10 p-3 text-sm text-red-300">{err}</div>}
      {items && items.length === 0 && (
        <div className="card card-pad">
          <div className="flex items-center gap-3"><GraduationCap size={26} className="text-[#a79cff]" /><h3 className="text-lg font-semibold">Build a training dataset from real use</h3></div>
          <div className="mt-5 grid gap-4 md:grid-cols-3">
            {[["1", "Record", "Pick a gateway. Its conversations, with roles, tools and the model's thinking, are saved in the standard chat format."],
              ["2", "Clean up", "Every day a model of your choice removes duplicates, rubbish and personal data, and keeps only good answers. No manual review."],
              ["3", "Download", "Get numbered releases with train and validation files, ready for your trainer."]].map(([n, t, d]) => (
              <div key={n} className="rounded-xl border border-white/10 p-4"><div className="text-xs text-[#a79cff]">Step {n}</div><div className="mt-1 font-semibold">{t}</div><div className="mt-1 text-sm text-[#8e8e9a]">{d}</div></div>))}
          </div>
          <button className="btn primary mt-5" onClick={() => nav("/finetuning/new")}><Plus size={16} /> Set up the first one</button>
        </div>
      )}
      <div className="grid gap-5 xl:grid-cols-2">
        {(items || []).map((o) => (
          <div key={o.id} className="card card-pad">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <Link to={`/finetuning/${o.id}`} className="text-base font-semibold hover:text-[#a79cff]">{o.name}</Link>
                <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-[#8e8e9a]"><StateChip o={o} />{o.curation ? <span>Daily clean-up on</span> : <span>No clean-up</span>}{o.curating && <span className="text-[#a79cff]">cleaning up now…</span>}</div>
              </div>
              <div className="flex gap-2">
                <button className="btn" onClick={() => toggle(o)}>{o.enabled ? <><Pause size={15} /> Pause</> : <><Play size={15} /> Resume</>}</button>
                <Link to={`/finetuning/${o.id}`} className="btn"><Settings2 size={15} /> Open</Link>
              </div>
            </div>
            <div className="mt-4 grid grid-cols-4 gap-3 text-center">
              {[["Recorded", fmt(o.raw.records), size(o.raw.bytes)], ["Kept", fmt(o.curated.records), "after clean-up"], ["Rejected", fmt(o.rejected.records), "with reasons"], ["Releases", String(o.releases), o.last_release ? `v${o.last_release.version}: ${fmt(o.last_release.counts.train)} train` : "none yet"]].map(([l, v, s]) => (
                <div key={l} className="rounded-lg bg-black/20 p-2"><div className="text-xs text-[#8e8e9a]">{l}</div><div className="text-xl font-medium">{v}</div><div className="text-[11px] text-[#787884]">{s}</div></div>))}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
