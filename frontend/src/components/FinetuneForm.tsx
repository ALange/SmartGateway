import { ReactNode } from "react";

/** Shared pieces of the Fine-tuning pages: form state <-> API config, and the "Recording" and "Clean-up" sections. */
export const REL = { enabled: true, min_records: 100, every_days: 7, val_pct: 3, max_per_cluster: 5 };
const CUR = { enabled: true, gateway_id: 0, model: "", rubric: "", min_score: 4, keep_top_pct: 80, max_calls: 500, teacher_models: "", scrub: true, release: REL };
export const DEF: any = { enabled: true, include_reasoning: true, only_complete: true, sample_rate: 1, max_mb: 1024, curate: CUR };

export const PRESETS = [
  { key: "lenient", label: "Lenient", hint: "Keeps everything that is not clearly bad", min_score: 3, keep_top_pct: 100 },
  { key: "balanced", label: "Balanced", hint: "Recommended", min_score: 4, keep_top_pct: 80 },
  { key: "strict", label: "Strict", hint: "Only the best half of each day", min_score: 4, keep_top_pct: 50 },
];
export const SAMPLES: [number, string][] = [[1, "Every conversation"], [0.5, "Half of them"], [0.25, "A quarter"], [0.1, "One in ten"]];

export function toForm(c: any) {
  const cur = c?.curate;
  return {
    ...DEF, ...(c || {}),
    curate: {
      ...CUR, ...(cur || {}), enabled: cur ? !!cur.enabled : !c, rubric: cur?.rubric || "",
      teacher_models: Array.isArray(cur?.teacher_models) ? cur.teacher_models.join(", ") : cur?.teacher_models || "",
      release: { ...REL, ...(cur?.release || {}) },
    },
  };
}

export function toPayload(f: any) {
  const c = f.curate;
  return {
    enabled: !!f.enabled, include_reasoning: !!f.include_reasoning, only_complete: !!f.only_complete, sample_rate: +f.sample_rate, max_mb: Math.max(1, Math.round(+f.max_mb)),
    curate: c.enabled || c.gateway_id ? {
      enabled: !!c.enabled, gateway_id: +c.gateway_id || 0, model: c.model, rubric: c.rubric, min_score: +c.min_score, keep_top_pct: +c.keep_top_pct, max_calls: +c.max_calls,
      teacher_models: c.teacher_models, scrub: !!c.scrub,
      release: { enabled: !!c.release.enabled, min_records: +c.release.min_records, every_days: +c.release.every_days, val_pct: +c.release.val_pct, max_per_cluster: +c.release.max_per_cluster },
    } : null,
  };
}

/** Why the form cannot be saved yet (null = fine). */
export const problem = (f: any): string | null => (f.curate.enabled && (!f.curate.gateway_id || !f.curate.model) ? "Choose the model that cleans up the dataset, or switch the clean-up off." : null);

export function Check({ checked, onChange, title, children }: { checked: boolean; onChange: (v: boolean) => void; title: string; children?: ReactNode }) {
  return (
    <label className="flex items-start gap-2.5 text-sm"><input type="checkbox" className="mt-1" checked={checked} onChange={(e) => onChange(e.target.checked)} />
      <span>{title}{children && <span className="block text-xs text-[#787884]">{children}</span>}</span></label>
  );
}

export function Section({ title, sub, children }: { title: string; sub?: string; children: ReactNode }) {
  return (
    <div className="card card-pad mb-5">
      <h3 className="text-base font-semibold">{title}</h3>
      {sub && <p className="mt-1 text-sm text-[#8e8e9a]">{sub}</p>}
      <div className="mt-4 grid gap-4">{children}</div>
    </div>
  );
}

export function RecordingSection({ f, set }: { f: any; set: (p: any) => void }) {
  const known = SAMPLES.some(([v]) => v === +f.sample_rate);
  return (
    <Section title="What to record" sub="Every conversation through this gateway is saved with its roles (system, user, assistant, tool), tools and the model's answer.">
      <Check checked={f.include_reasoning} onChange={(v) => set({ include_reasoning: v })} title="Include the model's thinking">Saved as <span className="mono">reasoning_content</span> next to the answer. Switch off if your trainer does not use it.</Check>
      <Check checked={f.only_complete} onChange={(v) => set({ only_complete: v })} title="Only successful, finished answers">Skips errors, blocked requests, answers cut off by the length limit and aborted streams.</Check>
      <div className="grid gap-4 md:grid-cols-2">
        <div><label className="lbl">How much to record</label>
          <select className="input" value={f.sample_rate} onChange={(e) => set({ sample_rate: +e.target.value })}>
            {SAMPLES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}{!known && <option value={f.sample_rate}>{Math.round(f.sample_rate * 100)}% of them</option>}</select>
          <div className="mt-1 text-xs text-[#787884]">A random share, useful on busy gateways.</div></div>
        <div><label className="lbl">Stop recording at (GB)</label>
          <input type="number" min={0.1} step={0.5} className="input" value={+(f.max_mb / 1024).toFixed(2)} onChange={(e) => set({ max_mb: Math.max(1, Math.round(+e.target.value * 1024)) })} />
          <div className="mt-1 text-xs text-[#787884]">A safety limit so the disk cannot fill up.</div></div>
      </div>
    </Section>
  );
}

export function CleanupSection({ f, setCur, gateways, selfId }: { f: any; setCur: (p: any) => void; gateways: any[]; selfId?: number }) {
  const c = f.curate;
  const judges = gateways.filter((g) => (g.kind || "router") === "router" && g.id !== selfId && !g.finetune?.enabled);
  const judge = judges.find((g) => g.id === c.gateway_id);
  const models: string[] = judge ? judge.models.filter((m: any) => m.enabled !== false).map((m: any) => m.public_name) : [];
  const preset = PRESETS.find((p) => p.min_score === +c.min_score && p.keep_top_pct === +c.keep_top_pct)?.key || "custom";
  const setRel = (p: any) => setCur({ release: { ...c.release, ...p } });
  return (
    <Section title="Clean-up and releases" sub="After each day ends, a model of your choice removes rubbish so you do not have to review anything. Raw recordings are never changed.">
      <Check checked={c.enabled} onChange={(v) => setCur({ enabled: v })} title="Clean up the dataset automatically (recommended)">
        Duplicates, empty and error chats are removed, personal data and secrets are masked, every answer is scored by the model you pick, and only good answers are kept.</Check>
      {c.enabled && (
        <>
          <div className="grid gap-4 md:grid-cols-2">
            <div><label className="lbl">Model that does the clean-up</label>
              <select className="input" value={c.gateway_id} onChange={(e) => setCur({ gateway_id: +e.target.value, model: "" })}>
                <option value={0}>Choose a gateway…</option>{judges.map((g) => <option key={g.id} value={g.id}>{g.name}</option>)}</select></div>
            <div><label className="lbl">Which model of that gateway</label>
              <select className="input" value={c.model} onChange={(e) => setCur({ model: e.target.value })} disabled={!judge}>
                <option value="">Choose…</option>{models.map((m) => <option key={m} value={m}>{m}</option>)}</select></div>
          </div>
          <div className="rounded-md border border-[#d1a553]/30 bg-[#d1a553]/5 p-3 text-xs text-[#d1a553]">This model reads your recorded conversations (after personal data is masked). Pick one you trust, ideally a stronger model than the one answering.
            A gateway that is itself recording cannot be chosen.</div>
          <div>
            <label className="lbl">How picky should it be?</label>
            <div className="flex flex-wrap gap-2">
              {PRESETS.map((p) => <button key={p.key} type="button" className={`pill ${preset === p.key ? "on" : ""}`} onClick={() => setCur({ min_score: p.min_score, keep_top_pct: p.keep_top_pct })} title={p.hint}>{p.label}{p.key === "balanced" ? " (recommended)" : ""}</button>)}
              {preset === "custom" && <span className="pill on">Custom</span>}
            </div>
            <div className="mt-1 text-xs text-[#787884]">{PRESETS.find((p) => p.key === preset)?.hint || "Custom values set under Advanced."}</div>
          </div>
          <Check checked={c.release.enabled} onChange={(v) => setRel({ enabled: v })} title="Prepare ready-to-train releases automatically">
            Once there is enough clean data, it is merged into a numbered release with <span className="mono">train.jsonl</span> and <span className="mono">val.jsonl</span> you can download. Older releases are kept.</Check>
          <details>
            <summary className="cursor-pointer text-sm text-[#a79cff]">Advanced</summary>
            <div className="mt-4 grid gap-4 md:grid-cols-2">
              <div><label className="lbl">Every kept answer must score at least (1–5)</label><input type="number" min={1} max={5} className="input" value={c.min_score} onChange={(e) => setCur({ min_score: e.target.value })} />
                <div className="mt-1 text-xs text-[#787884]">A conversation is used up to its last good answer.</div></div>
              <div><label className="lbl">Keep the best … % of each day</label><input type="number" min={1} max={100} className="input" value={c.keep_top_pct} onChange={(e) => setCur({ keep_top_pct: e.target.value })} />
                <div className="mt-1 text-xs text-[#787884]">Judges are generous, so a relative cut is added. 100 = off. Days with fewer than 20 candidates are not cut.</div></div>
              <div><label className="lbl">Only learn from these models (optional)</label><input className="input mono" value={c.teacher_models} onChange={(e) => setCur({ teacher_models: e.target.value })} placeholder="all models" />
                <div className="mt-1 text-xs text-[#787884]">For distilling a strong model into a small one: upstream model ids, comma separated.</div></div>
              <div><label className="lbl">Judge calls per day (max)</label><input type="number" min={1} className="input" value={c.max_calls} onChange={(e) => setCur({ max_calls: e.target.value })} />
                <div className="mt-1 text-xs text-[#787884]">Limits the cost. Conversations beyond it are not judged that day.</div></div>
              <div className="md:col-span-2"><Check checked={c.scrub} onChange={(v) => setCur({ scrub: v })} title="Mask personal data and secrets">Emails, phones, cards, IBANs, SSN/PESEL, API keys, tokens and passwords become placeholders before the model reads a record and before release.</Check></div>
              <div className="md:col-span-2"><label className="lbl">What counts as a good answer (optional)</label>
                <textarea className="input" rows={3} value={c.rubric} onChange={(e) => setCur({ rubric: e.target.value })} placeholder="Default: correct, helpful, complete answers that follow instructions, reason soundly and use tools correctly. Penalises errors, padding and unsafe advice." /></div>
              {c.release.enabled && <>
                <div><label className="lbl">Release at most every (days)</label><input type="number" min={1} className="input" value={c.release.every_days} onChange={(e) => setRel({ every_days: e.target.value })} /></div>
                <div><label className="lbl">Minimum records for a release</label><input type="number" min={1} className="input" value={c.release.min_records} onChange={(e) => setRel({ min_records: e.target.value })} /></div>
                <div><label className="lbl">Validation share (%)</label><input type="number" min={0} max={20} className="input" value={c.release.val_pct} onChange={(e) => setRel({ val_pct: e.target.value })} /></div>
                <div><label className="lbl">Max records per similar prompt</label><input type="number" min={1} className="input" value={c.release.max_per_cluster} onChange={(e) => setRel({ max_per_cluster: e.target.value })} />
                  <div className="mt-1 text-xs text-[#787884]">Stops one repetitive client from dominating the dataset.</div></div>
              </>}
            </div>
          </details>
        </>
      )}
    </Section>
  );
}
