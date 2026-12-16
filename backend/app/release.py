"""Versioned, ready-to-train releases of a gateway's curated dataset.

A release merges every finished curated day, removes duplicates across days, caps near-identical conversations (so one repetitive client
cannot dominate), and splits train / validation deterministically by conversation cluster (near-duplicates never straddle the split).
Files in releases/vN/: train.jsonl and val.jsonl (only `messages` and `tools`, the shape trainers expect), meta.jsonl (one line per
record of train then val, with score, source model and cluster) and manifest.json (counts, score distribution, tokens, models, settings).
"""
import hashlib
import json
import os
import re
import shutil
import time
from typing import Optional

from . import curate, finetune

BANDS, HAMMING = 8, 7   # 8 bands of 8 bits: two hashes that differ in at most 7 bits share at least one band (about 93% similar text)
FILES = ("train.jsonl", "val.jsonl", "meta.jsonl", "manifest.json")


def releases_dir(slug: str) -> str:
    return finetune._dir(slug, "releases")


# ---------------------------------------------------------------- near-duplicates
def _prompt_text(rec: dict) -> str:
    users = [curate._text(m.get("content")) for m in rec["messages"] if m.get("role") == "user"]
    t = (users[0][:1000] + " || " + users[-1][:1000]) if users else ""
    return re.sub(r"\d+", "0", re.sub(r"\s+", " ", t.lower())).strip()


def simhash(text: str) -> int:
    words = re.findall(r"\w+", text)
    shingles = [" ".join(words[i:i + 3]) for i in range(max(1, len(words) - 2))] or [text]
    v = [0] * 64
    for sh in shingles:
        h = int.from_bytes(hashlib.blake2b(sh.encode(), digest_size=8).digest(), "big")
        for b in range(64):
            v[b] += 1 if (h >> b) & 1 else -1
    return sum(1 << b for b in range(64) if v[b] > 0)


def clusters(hashes: list[int]) -> list[int]:
    """Cluster id (the index of the cluster's first member) of every hash; hashes within HAMMING bits are joined."""
    parent = list(range(len(hashes)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for band in range(BANDS):
        buckets: dict[int, list[int]] = {}
        for i, h in enumerate(hashes):
            buckets.setdefault((h >> (8 * band)) & 0xFF, []).append(i)
        for members in buckets.values():
            for a in range(len(members)):
                for b in range(a + 1, len(members)):
                    if bin(hashes[members[a]] ^ hashes[members[b]]).count("1") <= HAMMING:
                        ra, rb = find(members[a]), find(members[b])
                        if ra != rb:
                            parent[max(ra, rb)] = min(ra, rb)
    return [find(i) for i in range(len(hashes))]


# ---------------------------------------------------------------- build
def _load(slug: str) -> tuple[list[dict], list[str]]:
    recs, days = [], []
    for p in finetune._files(slug, sub="curated"):
        day = os.path.basename(p)[:10]
        if curate.is_done(slug, day):
            days.append(day)
            recs += curate._read(p)
    return recs, days


def list_releases(slug: str) -> list[dict]:
    d = releases_dir(slug)
    out = []
    for name in sorted(os.listdir(d) if os.path.isdir(d) else [], key=lambda n: int(n[1:]) if re.fullmatch(r"v\d+", n) else 0):
        try:
            with open(os.path.join(d, name, "manifest.json")) as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            continue
    return out


def due(slug: str, rcfg: dict, now: Optional[float] = None) -> bool:
    if not rcfg.get("enabled"):
        return False
    last = (list_releases(slug) or [None])[-1]
    days = [os.path.basename(p)[:10] for p in finetune._files(slug, sub="curated") if curate.is_done(slug, os.path.basename(p)[:10])]
    if not days:
        return False
    if finetune.stats(slug, "curated")["records"] < rcfg["min_records"]:
        return False   # too little to be worth a release (and not worth rebuilding every hour to find that out)
    if last is None:
        return True
    return (now or time.time()) - last["created"] >= rcfg["every_days"] * 86400 and days[-1] > (last.get("last_day") or "")


def build(slug: str, rcfg: dict, curate_cfg: Optional[dict] = None) -> dict:
    """Build the next release. Returns {"built": bool, "version"?, "reason"?, "manifest"?}; nothing is written when it would be too small."""
    recs, days = _load(slug)
    n_in = len(recs)
    keep, _ = curate.dedupe(recs)
    recs = [recs[i] for i in keep]
    hashes = [simhash(_prompt_text(r)) for r in recs]
    roots = clusters(hashes)
    groups: dict[int, list[int]] = {}
    for i, r in enumerate(roots):
        groups.setdefault(r, []).append(i)
    score = lambda i: (recs[i].get("meta") or {}).get("curation", {}).get("score", 0)
    chosen: list[int] = []
    for members in groups.values():
        members.sort(key=lambda i: (-score(i), -len(recs[i]["messages"]), i))
        chosen += members[:rcfg["max_per_cluster"]]
    if len(chosen) < rcfg["min_records"]:
        return {"built": False, "reason": f"only {len(chosen)} usable records after de-duplication, at least {rcfg['min_records']} are needed"}
    train, val, meta_t, meta_v = [], [], [], []
    for i in sorted(chosen):
        r = recs[i]
        gkey = str(min(hashes[j] for j in groups[roots[i]]))     # stable per cluster: a conversation family stays on one side of the split
        is_val = int(hashlib.sha1(gkey.encode()).hexdigest(), 16) % 100 < rcfg["val_pct"]
        line = json.dumps({"messages": r["messages"], **({"tools": r["tools"]} if r.get("tools") else {})}, ensure_ascii=False, separators=(",", ":")) + "\n"
        m = r.get("meta") or {}
        ml = json.dumps({"set": "val" if is_val else "train", "id": m.get("id"), "day": time.strftime("%Y-%m-%d", time.gmtime(m.get("ts") or 0)), "score": score(i),
                         "model": m.get("upstream_model"), "gateway": m.get("gateway"), "cluster": gkey}, separators=(",", ":")) + "\n"
        (val if is_val else train).append(line)
        (meta_v if is_val else meta_t).append(ml)
    existing = [int(n[1:]) for n in os.listdir(releases_dir(slug)) if re.fullmatch(r"v\d+", n)] if os.path.isdir(releases_dir(slug)) else []
    version = max(existing, default=0) + 1
    scores = sorted(score(i) for i in chosen)
    pick = lambda q: scores[min(len(scores) - 1, int(q * len(scores)))]
    models: dict = {}
    tags: dict = {}
    for i in chosen:
        models[(recs[i].get("meta") or {}).get("upstream_model") or "?"] = models.get((recs[i].get("meta") or {}).get("upstream_model") or "?", 0) + 1
        for t in (recs[i].get("meta") or {}).get("curation", {}).get("tags", []):
            tags[t] = tags.get(t, 0) + 1
    chars = sum(len(json.dumps(recs[i]["messages"], ensure_ascii=False)) for i in chosen)
    manifest = {"version": version, "created": time.time(), "first_day": days[0], "last_day": days[-1],
                "counts": {"curated_in": n_in, "after_dedupe": len(recs), "clusters": len(groups), "after_cluster_cap": len(chosen), "train": len(train), "val": len(val)},
                "score": {"mean": round(sum(scores) / len(scores), 2), "p10": pick(0.1), "p50": pick(0.5), "p90": pick(0.9)},
                "assistant_turns": sum(sum(1 for m in recs[i]["messages"] if m.get("role") == "assistant") for i in chosen),
                "tokens_estimate": chars // 4, "source_models": models, "top_tags": dict(sorted(tags.items(), key=lambda kv: -kv[1])[:10]),
                "settings": {**{k: rcfg[k] for k in ("val_pct", "max_per_cluster")},
                             **({"judge_model": curate_cfg["model"], "min_score": curate_cfg["min_score"], "keep_top_pct": curate_cfg["keep_top_pct"],
                                 "teacher_models": curate_cfg["teacher_models"], "scrubbed": curate_cfg["scrub"],
                                 "rubric_sha1": hashlib.sha1((curate_cfg.get("rubric") or finetune.DEFAULT_RUBRIC).encode()).hexdigest()[:10]} if curate_cfg else {})}}
    final = os.path.join(releases_dir(slug), f"v{version}")
    tmp = final + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    for name, lines in (("train.jsonl", train), ("val.jsonl", val), ("meta.jsonl", meta_t + meta_v), ("manifest.json", [json.dumps(manifest, indent=1)])):
        curate._write_atomic(os.path.join(tmp, name), lines)
    os.replace(tmp, final)
    return {"built": True, "version": version, "manifest": manifest}


def file_path(slug: str, version: int, name: str) -> Optional[str]:
    if name not in FILES:
        return None
    p = os.path.join(releases_dir(slug), f"v{int(version)}", name)
    return p if os.path.isfile(p) else None
