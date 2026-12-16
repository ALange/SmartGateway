import { useEffect, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { Download, Eraser, Pause, Play, Save, Sparkles, Trash2 } from "lucide-react";
import { api, gwUrl } from "../api";
import { PageHeader, Stat, fmt } from "../components/ui";
import { Tabs, useTab } from "../components/Tabs";
import { Check, CleanupSection, RecordingSection, Section, problem, toForm, toPayload } from "../components/FinetuneForm";
import { StateChip, size } from "./Finetuning";

const STEPS = ["Gateway", "Recording", "Clean-up"];

export default function FinetuneEditor() {
  const { id } = useParams();
  const [sp] = useSearchParams();
  const nav = useNavigate();
  const isNew = !id;
  const [gws, setGws] = useState<any[]>([]);
  const [ov, setOv] = useState<any>(null);
  const [rels, setRels] = useState<any[]>([]);
  const [f, setF] = useState<any>(toForm(null));
  const [gid, setGid] = useState<number>(+(sp.get("gateway") || 0));
  const [step, setStep] = useState(0);
  const [ack, setAck] = useState(false);
  const [err, setErr] = useState("");
  const [note, setNote] = useState("");
  const [dl, setDl] = useState("curated");
  const [tab, setTab] = useTab(["data", "settings"]);
  const set = (p: any) => setF((x: any) => ({ ...x, ...p }));
  const setCur = (p: any) => setF((x: any) => ({ ...x, curate: { ...x.curate, ...p } }));

  const load = (first = false) => {
    if (!id) return;
    api(`/api/gateways/${id}/finetune`).then((o) => { setOv(o); if (first) setF(toForm(o.config)); }).catch((e) => setErr(e.message));
    api(`/api/gateways/${id}/finetune/releases`).then(setRels).catch(() => {});
  };
  useEffect(() => { api("/api/gateways").then(setGws).catch(() => {}); }, []);
  useEffect(() => { load(true); const t = setInterval(() => load(), 8000); return () => clearInterval(t); }, [id]);

  const candidates = gws.filter((g) => (g.kind || "router") === "router" && !g.finetune);
  const chosen = gws.find((g) => g.id === (isNew ? gid : +id!));
  const bad = problem(f);

  const put = async (payload: any, gw: number) => api(`/api/gateways/${gw}/finetune/config`, { method: "PUT", json: payload });
  const start = async () => {
    setErr("");
    try { await put(toPayload({ ...f, enabled: true }), gid); nav(`/finetuning/${gid}`); } catch (e: any) { setErr(e.message); }
  };
  const save = async () => {
    setErr(""); setNote("");
    try { const o = await put(toPayload(f), +id!); setOv(o); setNote("Saved."); } catch (e: any) { setErr(e.message); }
  };
  const toggle = async () => {
    setErr("");
    try { const o = await put({ ...toPayload(toForm(ov.config)), enabled: !ov.enabled }, +id!); setOv(o); setF(toForm(o.config)); } catch (e: any) { setErr(e.message); }
  };
  const act = async (path: string, init: RequestInit & { json?: any }, ok: (r: any) => string) => {
    setErr(""); setNote("");
    try { const r = await api(`/api/gateways/${id}/finetune${path}`, init); setNote(ok(r)); setTimeout(() => load(), 1200); } catch (e: any) { setErr(e.message); }
  };
  const clearData = () => confirm("Delete the recorded data, the cleaned data and all releases of this gateway? The setup stays. This cannot be undone.") && act("", { method: "DELETE" }, () => "Data deleted.");
  const remove = async () => {
    if (!confirm("Remove this fine-tuning setup AND delete everything collected with it (recordings, cleaned data, releases)? This cannot be undone.")) return;
    try { await api(`/api/gateways/${id}/finetune/setup`, { method: "DELETE" }); nav("/finetuning"); } catch (e: any) { setErr(e.message); }
  };

  const error = err && <div className="mb-4 rounded-md border border-red-400/30 bg-red-400/10 p-3 text-sm text-red-300">{err}</div>;

  // ------------------------------------------------------------------ new: a three step guide
  if (isNew) {
    const canNext = step === 0 ? !!gid : true;
    return (
      <div className="fadein">
        <PageHeader back="/finetuning" crumb={["Fine-tuning"]} title="New fine-tuning" sub="Three short steps. You can change everything later." />
        <div className="mb-5 flex flex-wrap gap-2">{STEPS.map((s, i) => <button key={s} className={`pill ${i === step ? "on" : ""}`} disabled={i > 0 && !gid} onClick={() => setStep(i)}>{i + 1}. {s}</button>)}</div>
        {error}
        {step === 0 && (
          <Section title="Which gateway should be recorded?" sub="Its conversations become the training data. Other gateways are not affected.">
            {candidates.length === 0 ? <div className="text-sm text-[#8e8e9a]">Every smart gateway already has a fine-tuning setup, or none exists yet. Create a gateway first under Gateways.</div> : (
              <div className="grid gap-2 md:grid-cols-2">
                {candidates.map((g) => (
                  <button key={g.id} type="button" onClick={() => setGid(g.id)} className={`rounded-xl border p-3 text-left transition ${gid === g.id ? "border-[#6c5ce7] bg-[#6c5ce7]/10" : "border-white/10 hover:bg-white/5"}`}>
                    <div className="font-semibold">{g.name}</div>
                    <div className="mono mt-0.5 text-xs text-[#8e8e9a]">{gwUrl(g.slug)}</div>
                    <div className="mt-1 text-xs text-[#787884]">{g.models.map((m: any) => m.public_name).join(", ") || "no models"}</div>
                  </button>))}
              </div>)}
          </Section>)}
        {step === 1 && <RecordingSection f={f} set={set} />}
        {step === 2 && (
          <>
            <CleanupSection f={f} setCur={setCur} gateways={gws} selfId={gid} />
            <div className="card card-pad mb-5">
              <Check checked={ack} onChange={setAck} title="I understand that full prompts and answers will be stored in plain text on this server">Only record conversations you are allowed to use for training. You can pause, download or delete the data at any time.</Check>
            </div>
          </>)}
        <div className="flex flex-wrap items-center gap-2">
          {step > 0 && <button className="btn" onClick={() => setStep(step - 1)}>Back</button>}
          {step < 2 && <button className="btn primary" disabled={!canNext} onClick={() => setStep(step + 1)}>Next</button>}
          {step === 2 && <button className="btn primary" disabled={!ack || !!bad || !gid} onClick={start}><Play size={15} /> Start recording{chosen ? ` ${chosen.name}` : ""}</button>}
          {step === 2 && bad && <span className="text-xs text-[#d1a553]">{bad}</span>}
        </div>
      </div>
    );
  }

  // ------------------------------------------------------------------ existing setup
  if (!ov) return <div className="fadein">{error}</div>;
  const cur = ov.config?.curate;
  const first = ov.raw.records === 0;
  return (
    <div className="fadein">
      <PageHeader back="/finetuning" crumb={["Fine-tuning"]} title={ov.name} sub="Recorded conversations, daily clean-up and ready-to-train releases of this gateway."
        actions={<><StateChip o={ov} /><button className="btn" onClick={toggle}>{ov.enabled ? <><Pause size={15} /> Pause recording</> : <><Play size={15} /> Resume recording</>}</button></>} />
      {error}
      {note && <div className="mb-4 rounded-md border border-emerald-400/30 bg-emerald-400/10 p-3 text-sm text-emerald-300">{note}</div>}
      <Tabs items={[["data", "Dataset"], ["settings", "Settings"]]} value={tab} onChange={setTab} />

      {tab === "data" && (
        <>
          <div className="mb-5 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <Stat label="Recorded" value={fmt(ov.raw.records)} sub={`${size(ov.raw.bytes)}${ov.raw.first_day ? ` · since ${ov.raw.first_day}` : ""}`} />
            <Stat label="Kept after clean-up" value={fmt(ov.curated.records)} tone="ok" sub={ov.curation ? "good answers" : "clean-up is off"} />
            <Stat label="Rejected" value={fmt(ov.rejected.records)} sub="kept aside with reasons" />
            <Stat label="Releases" value={String(ov.releases)} sub={ov.last_release ? `v${ov.last_release.version}: ${fmt(ov.last_release.counts.train)} train / ${fmt(ov.last_release.counts.val)} val` : "none yet"} />
          </div>
          {first && ov.enabled && <div className="card card-pad mb-5 text-sm text-[#8e8e9a]">Waiting for the first conversation. Send a request to <span className="mono text-[#a79cff]">{gwUrl(ov.slug)}</span> and it appears here.</div>}
          {ov.curation && <div className="mb-5 text-sm text-[#8e8e9a]">The clean-up runs by itself after each UTC day ends{ov.curating ? " (running now…)" : ""}. A release is prepared once there are at least {cur.release.min_records} clean records{cur.release.enabled ? "" : " (releases are switched off)"}.</div>}
          <Section title="Actions">
            <div className="flex flex-wrap items-center gap-2">
              <select className="input !w-auto" value={dl} onChange={(e) => setDl(e.target.value)} aria-label="Dataset to download">
                <option value="curated">Cleaned (kept)</option><option value="raw">Raw recordings</option><option value="rejected">Rejected</option></select>
              <a className="btn" href={`/api/gateways/${id}/finetune/download?set=${dl}`} download><Download size={15} /> Download JSONL</a>
              {ov.curation && <button className="btn" disabled={!ov.raw.records || ov.curating} onClick={() => act("/curate", { method: "POST", json: {} }, () => "Clean-up started for all finished days that are not done yet.")}><Sparkles size={15} /> {ov.curating ? "Cleaning up…" : "Clean up now"}</button>}
              {ov.curation && <button className="btn" disabled={!ov.curated.records} onClick={() => act("/releases", { method: "POST" }, (r) => (r.built ? `Built release v${r.version}.` : r.reason))}>Build a release now</button>}
              <button className="btn danger" onClick={clearData} disabled={!ov.raw.records}><Eraser size={15} /> Delete data</button>
            </div>
          </Section>
          {rels.length > 0 && (
            <Section title="Releases" sub="Numbered, never overwritten. Train and validation files hold only messages and tools, the shape trainers expect.">
              {[...rels].reverse().map((r) => (
                <div key={r.version} className="rounded-lg border border-white/10 p-3 text-sm">
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                    <b>v{r.version}</b><span className="text-[#8e8e9a]">{new Date(r.created * 1000).toLocaleString()} · {r.first_day} → {r.last_day}</span>
                    <span>{fmt(r.counts.train)} train · {fmt(r.counts.val)} val · ≈{fmt(r.tokens_estimate)} tokens · mean score {r.score.mean}</span>
                  </div>
                  <div className="mt-2 flex flex-wrap gap-4">
                    {[["train.jsonl", "Train"], ["val.jsonl", "Validation"], ["meta.jsonl", "Details"], ["manifest.json", "Summary"]].map(([fl, l]) => <a key={fl} className="text-[#a79cff] hover:underline" href={`/api/gateways/${id}/finetune/releases/${r.version}/${fl}`} download>{l}</a>)}
                  </div>
                </div>))}
            </Section>)}
        </>)}

      {tab === "settings" && (
        <>
          <RecordingSection f={f} set={set} />
          <CleanupSection f={f} setCur={setCur} gateways={gws} selfId={+id!} />
          <div className="mb-8 flex flex-wrap items-center gap-3">
            <button className="btn primary" onClick={save} disabled={!!bad}><Save size={15} /> Save settings</button>
            {bad && <span className="text-xs text-[#d1a553]">{bad}</span>}
          </div>
          <Section title="Remove" sub="Stops recording and deletes the setup together with everything collected. To keep the data, pause recording instead.">
            <div><button className="btn danger" onClick={remove}><Trash2 size={15} /> Remove fine-tuning of this gateway</button></div>
          </Section>
        </>)}
    </div>
  );
}
