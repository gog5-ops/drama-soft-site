#!/usr/bin/env python3
"""Soft-process priority queue for drama library automation.

Queue file: /opt/opshub/state/drama/soft-queue/queue.json
Jobs: enqueue local titles for ASR/translate/soft package/register.

Commands:
  status
  list
  enqueue --slug SLUG [--priority N] [--source ui|auto|manual]
  recommend-today
  rebuild-index
  worker-once
  worker-loop
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/opt/opshub/state/drama")
QUEUE_DIR = ROOT / "soft-queue"
QUEUE_FILE = QUEUE_DIR / "queue.json"
JOBS_DIR = QUEUE_DIR / "jobs"
LOGS_DIR = QUEUE_DIR / "logs"
WORK_DIR = QUEUE_DIR / "work"
NARTO = ROOT / "downloads" / "narto"
SUB_ROOT = ROOT / "subtitles"
SOFT_SITE = SUB_ROOT / "the-devil-s-little-prince-is-hiding-again" / "delivery-soft"
# soft site is currently nested under first title; keep shared site root stable
SITE_ROOT = SOFT_SITE
DB = ROOT / "drama-library.db"
LIBRARY_BUILD = SITE_ROOT / "library" / "build_library_index.py"

BATCH = 10
MAX_EPS_DEFAULT = 50


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_dirs() -> None:
    for p in (QUEUE_DIR, JOBS_DIR, LOGS_DIR, WORK_DIR, SITE_ROOT / "titles", SITE_ROOT / "downloads"):
        p.mkdir(parents=True, exist_ok=True)
    if not QUEUE_FILE.exists():
        # write initial queue without calling save_queue (avoid recursion)
        init = {"version": 1, "updated_at": utcnow(), "items": []}
        QUEUE_FILE.write_text(json.dumps(init, ensure_ascii=False, indent=2), encoding="utf-8")
        pub = SITE_ROOT / "queue-status.json"
        pub.write_text(
            json.dumps(
                {
                    "updated_at": init["updated_at"],
                    "counts": {"queued": 0, "running": 0, "done": 0, "failed": 0, "blocked": 0},
                    "items": [],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


def load_queue() -> dict:
    ensure_dirs()
    return json.loads(QUEUE_FILE.read_text(encoding="utf-8"))


def save_queue(q: dict) -> None:
    # dirs only, no recursive init
    for p in (QUEUE_DIR, SITE_ROOT):
        p.mkdir(parents=True, exist_ok=True)
    q["updated_at"] = utcnow()
    tmp = QUEUE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(q, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(QUEUE_FILE)
    # public status snapshot for website
    pub = SITE_ROOT / "queue-status.json"
    items = q.get("items") or []
    pub.write_text(
        json.dumps(
            {
                "updated_at": q["updated_at"],
                "counts": {
                    "queued": sum(1 for i in items if i.get("status") == "queued"),
                    "running": sum(1 for i in items if i.get("status") == "running"),
                    "done": sum(1 for i in items if i.get("status") == "done"),
                    "failed": sum(1 for i in items if i.get("status") == "failed"),
                    "blocked": sum(1 for i in items if i.get("status") == "blocked"),
                },
                "items": items[:200],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def local_eps(slug: str) -> list[Path]:
    d = NARTO / slug
    if not d.exists():
        return []
    files = sorted(d.glob("ep*.mp4"), key=lambda p: p.name)
    return files


def title_soft_ready(slug: str) -> bool:
    cat = SITE_ROOT / "titles" / slug / "catalog.json"
    return cat.exists()


def enqueue(slug: str, priority: int = 100, source: str = "manual", note: str = "") -> dict:
    ensure_dirs()
    q = load_queue()
    items = q.setdefault("items", [])
    for it in items:
        if it.get("slug") == slug and it.get("status") in {"queued", "running"}:
            it["priority"] = min(int(it.get("priority", 100)), int(priority))
            it["note"] = note or it.get("note", "")
            it["source"] = source or it.get("source", "manual")
            it["updated_at"] = utcnow()
            save_queue(q)
            return it
    # if already soft ready, mark done
    status = "done" if title_soft_ready(slug) else "queued"
    item = {
        "id": f"{slug}-{int(time.time())}",
        "slug": slug,
        "priority": int(priority),
        "status": status,
        "source": source,
        "note": note,
        "created_at": utcnow(),
        "updated_at": utcnow(),
        "attempts": 0,
        "error": "",
        "progress": "soft-ready" if status == "done" else "queued",
        "local_eps": len(local_eps(slug)),
    }
    if status == "done":
        item["finished_at"] = utcnow()
    items.append(item)
    # sort: lower priority number first, then created
    items.sort(key=lambda x: (0 if x.get("status") == "running" else 1 if x.get("status") == "queued" else 2, int(x.get("priority", 100)), x.get("created_at", "")))
    save_queue(q)
    return item


def recommend_today() -> dict:
    """Recommend today's download + soft-process targets."""
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # fallback to latest task_date
    row = cur.execute("SELECT MAX(task_date) FROM task_items").fetchone()
    task_date = row[0] or today

    tasks = []
    for r in cur.execute(
        """
        SELECT name, canonical_slug, platform, state, found, downloaded, skipped, failed, last_error, task_date
        FROM task_items
        WHERE task_date = ?
        ORDER BY
          CASE state
            WHEN 'queued' THEN 0
            WHEN 'cooldown' THEN 1
            WHEN 'report_needed' THEN 2
            ELSE 3
          END,
          downloaded DESC, found DESC, name
        """,
        (task_date,),
    ):
        tasks.append(dict(r))

    # local complete-ish titles without soft
    local_candidates = []
    if NARTO.exists():
        for d in NARTO.iterdir():
            if not d.is_dir():
                continue
            eps = local_eps(d.name)
            if len(eps) < 10:
                continue
            local_candidates.append(
                {
                    "slug": d.name,
                    "name": d.name.replace("-", " ").title(),
                    "local_eps": len(eps),
                    "soft_ready": title_soft_ready(d.name),
                }
            )
    local_candidates.sort(key=lambda x: (-x["local_eps"], x["slug"]))
    need_soft = [x for x in local_candidates if not x["soft_ready"]]

    # auto enqueue top need_soft with medium priority if not already
    auto_added = []
    for i, x in enumerate(need_soft[:8]):
        it = enqueue(x["slug"], priority=50 + i, source="auto-recommend", note="today recommend local complete")
        auto_added.append(it["slug"])

    rec = {
        "generated_at": utcnow(),
        "task_date": task_date,
        "download_tasks": tasks,
        "local_need_soft": need_soft[:30],
        "auto_enqueued": auto_added,
        "disk": {
            "opt_avail": shutil.disk_usage("/opt").free,
            "root_avail": shutil.disk_usage("/").free,
        },
    }
    out = SITE_ROOT / "today-recommend.json"
    out.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    (QUEUE_DIR / "today-recommend.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    return rec


def rebuild_index() -> None:
    # refresh titles registry
    reg = {"titles": {}}
    titles_dir = SITE_ROOT / "titles"
    titles_dir.mkdir(parents=True, exist_ok=True)
    for p in titles_dir.glob("*/catalog.json"):
        try:
            c = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        rid = c.get("id") or p.parent.name
        reg["titles"][rid] = {
            "id": rid,
            "title": c.get("title") or rid,
            "catalog": f"titles/{p.parent.name}/catalog.json",
            "batch_count": len(c.get("batches") or []),
        }
    (titles_dir / "registry.json").write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    if LIBRARY_BUILD.exists():
        subprocess.check_call([sys.executable, str(LIBRARY_BUILD)])


def log_job(slug: str, msg: str) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{utcnow()} {msg}\n"
    with (LOGS_DIR / f"{slug}.log").open("a", encoding="utf-8") as f:
        f.write(line)
    print(line, end="", flush=True)


def probe_duration_ms(path: Path) -> int:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        text=True,
        timeout=30,
    ).strip()
    return int(float(out) * 1000)


def fmt_ts(ms: int, vtt: bool = False) -> str:
    if ms < 0:
        ms = 0
    h = ms // 3600000
    ms %= 3600000
    m = ms // 60000
    ms %= 60000
    s = ms // 1000
    f = ms % 1000
    if vtt:
        return f"{h:02d}:{m:02d}:{s:02d}.{f:03d}"
    return f"{h:02d}:{m:02d}:{s:02d},{f:03d}"


def parse_srt(text: str):
    import re

    blocks = re.split(r"\n\s*\n", text.strip())
    cues = []
    for b in blocks:
        lines = [ln.rstrip() for ln in b.splitlines() if ln.strip() != ""]
        if len(lines) < 2:
            continue
        if re.match(r"^\d+$", lines[0]) and "-->" in lines[1]:
            tline, body = lines[1], "\n".join(lines[2:])
        elif "-->" in lines[0]:
            tline, body = lines[0], "\n".join(lines[1:])
        else:
            continue
        m = re.match(
            r"(\d{2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{1,3})",
            tline.strip(),
        )
        if not m or not body.strip():
            continue

        def ms(h, mi, s, f):
            f = (f + "000")[:3]
            return ((int(h) * 60 + int(mi)) * 60 + int(s)) * 1000 + int(f)

        cues.append((ms(*m.group(1, 2, 3, 4)), ms(*m.group(5, 6, 7, 8)), body.strip()))
    return cues


def write_srt(cues, path: Path):
    parts = []
    for i, (st, en, body) in enumerate(cues, 1):
        parts.append(f"{i}\n{fmt_ts(st)} --> {fmt_ts(en)}\n{body}\n")
    path.write_text("\n".join(parts), encoding="utf-8")


def write_vtt(cues, path: Path):
    parts = ["WEBVTT\n"]
    for st, en, body in cues:
        parts.append(f"{fmt_ts(st, True)} --> {fmt_ts(en, True)}\n{body}\n")
    path.write_text("\n".join(parts), encoding="utf-8")


def find_existing_srt(slug: str, ep: int) -> Path | None:
    # common locations
    cands = [
        SUB_ROOT / slug / "alignment-fix-v3" / "zh-CN" / f"ep{ep:02d}.zh-CN.srt",
        SUB_ROOT / slug / "alignment-fix-v3" / "canonical" / f"ep{ep:02d}.zh-CN.srt",
        SUB_ROOT / slug / "localize-work" / "zh-CN" / f"ep{ep:02d}.zh-CN.srt",
        SUB_ROOT / slug / "zh-CN" / f"ep{ep:02d}.zh-CN.srt",
        SUB_ROOT / slug / f"ep{ep:02d}.zh-CN.srt",
        NARTO / slug / f"ep{ep:02d}.zh-CN.srt",
        NARTO / slug / "subs" / f"ep{ep:02d}.zh-CN.srt",
    ]
    for c in cands:
        if c.exists() and c.stat().st_size > 20:
            return c
    return None


def make_placeholder_srt(ep: int, dur_ms: int, path: Path) -> None:
    # Minimal cue so soft package can still ship; worker will prefer real ASR later.
    end = min(3000, max(1000, dur_ms // 10))
    write_srt([(0, end, f"[EP{ep:02d}] 字幕生成中 / subtitle pending")], path)


def process_slug(slug: str, max_eps: int = MAX_EPS_DEFAULT) -> dict:
    """Create soft batches + title catalog for a local slug. Softsub only (no hardsub)."""
    log_job(slug, f"PROCESS_START slug={slug}")
    free = shutil.disk_usage("/opt").free
    if free < 2_000_000_000:
        raise RuntimeError(f"disk too low on /opt: {free} bytes free")

    eps_files = local_eps(slug)
    if len(eps_files) < 1:
        raise RuntimeError("no local ep*.mp4")
    eps_files = eps_files[:max_eps]
    n = len(eps_files)
    log_job(slug, f"LOCAL_EPS {n}")

    title_dir = SUB_ROOT / slug
    title_dir.mkdir(parents=True, exist_ok=True)
    soft_dir = title_dir / "soft-batches"
    soft_dir.mkdir(parents=True, exist_ok=True)
    zh_dir = title_dir / "zh-CN"
    zh_dir.mkdir(parents=True, exist_ok=True)

    # ensure per-ep srt (existing or placeholder)
    for i, mp4 in enumerate(eps_files, 1):
        # parse ep number from name if possible
        ep_num = i
        name = mp4.stem.lower()
        if name.startswith("ep"):
            try:
                ep_num = int("".join(ch for ch in name[2:] if ch.isdigit()) or i)
            except Exception:
                ep_num = i
        srt = find_existing_srt(slug, ep_num)
        dest = zh_dir / f"ep{ep_num:02d}.zh-CN.srt"
        if srt:
            try:
                if Path(srt).resolve() != dest.resolve():
                    shutil.copy2(srt, dest)
            except Exception:
                # if same-file or race, keep dest
                if not dest.exists():
                    shutil.copy2(srt, dest)
        elif not dest.exists():
            dur = probe_duration_ms(mp4)
            make_placeholder_srt(ep_num, dur, dest)

    # build 10-ep soft batches
    batches_meta = []
    # map ep num -> paths
    ep_map = {}
    for p in eps_files:
        stem = p.stem.lower()
        num = None
        if stem.startswith("ep"):
            digits = "".join(ch for ch in stem[2:] if ch.isdigit())
            if digits:
                num = int(digits)
        if num is None:
            # sequential fallback
            num = len(ep_map) + 1
        ep_map[num] = p

    ordered = sorted(ep_map.items())
    for start_idx in range(0, len(ordered), BATCH):
        chunk = ordered[start_idx : start_idx + BATCH]
        if not chunk:
            continue
        a, b = chunk[0][0], chunk[-1][0]
        batch_name = f"EP{a:02d}-EP{b:02d}"
        bdir = soft_dir / batch_name
        bdir.mkdir(parents=True, exist_ok=True)
        work = bdir / "_work"
        work.mkdir(exist_ok=True)

        # concat list
        concat = work / "concat.txt"
        offset = 0
        all_cues = []
        lines = []
        for ep_num, mp4 in chunk:
            dur = probe_duration_ms(mp4)
            srt_path = zh_dir / f"ep{ep_num:02d}.zh-CN.srt"
            cues = parse_srt(srt_path.read_text(encoding="utf-8", errors="replace")) if srt_path.exists() else []
            for st, en, body in cues:
                st2 = max(0, min(st, dur))
                en2 = max(st2 + 200, min(en, dur))
                all_cues.append((st2 + offset, en2 + offset, body))
            lines.append(f"file '{mp4}'\n")
            offset += dur
        concat.write_text("".join(lines), encoding="utf-8")

        srt_out = bdir / f"{batch_name}.full.zh-CN.srt"
        vtt_out = bdir / f"{batch_name}.full.zh-CN.vtt"
        write_srt(all_cues, srt_out)
        write_vtt(all_cues, vtt_out)
        # basename matched
        shutil.copy2(srt_out, bdir / f"{batch_name}.full.zh-CN.softsub.zh-CN.srt")
        shutil.copy2(vtt_out, bdir / f"{batch_name}.full.zh-CN.softsub.zh-CN.vtt")

        concat_mp4 = work / f"{batch_name}.concat.mp4"
        soft_mp4 = bdir / f"{batch_name}.full.zh-CN.softsub.mp4"
        # remux concat + soft mov_text
        if not soft_mp4.exists() or soft_mp4.stat().st_size < 1_000_000:
            log_job(slug, f"SOFTSUB_BUILD {batch_name}")
            subprocess.check_call(
                [
                    "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat),
                    "-c", "copy", "-movflags", "+faststart", str(concat_mp4),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.check_call(
                [
                    "ffmpeg", "-y", "-i", str(concat_mp4), "-i", str(srt_out),
                    "-map", "0:v?", "-map", "0:a?", "-map", "1:0",
                    "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
                    "-metadata:s:s:0", "language=zho",
                    "-metadata:s:s:0", "title=简体中文",
                    "-disposition:s:0", "default",
                    "-movflags", "+faststart",
                    str(soft_mp4),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        batches_meta.append(
            {
                "id": batch_name,
                "title": batch_name.replace("-", "–"),
                "meta": f"EP{a:02d}–EP{b:02d}",
                "video": f"{batch_name}/{batch_name}.full.zh-CN.softsub.mp4",
                "vtt": f"{batch_name}/{batch_name}.full.zh-CN.softsub.zh-CN.vtt",
                "srt": f"{batch_name}/{batch_name}.full.zh-CN.softsub.zh-CN.srt",
                "zip": f"downloads/{slug}-{batch_name}.zip",
            }
        )
        # per batch zip under site downloads
        zpath = SITE_ROOT / "downloads" / f"{slug}-{batch_name}.zip"
        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED) as zf:
            for p in [soft_mp4, srt_out, vtt_out]:
                if p.exists():
                    zf.write(p, arcname=p.name)

    # publish into site root for generic player: either symlink batches at site root titles only
    # Player resolves video paths relative to site root via catalog paths.
    # Put batch folders under titles/<slug>/ and point catalog paths there.
    title_pub = SITE_ROOT / "titles" / slug
    title_pub.mkdir(parents=True, exist_ok=True)
    # copy/symlink batch dirs into titles/<slug>/
    for bm in batches_meta:
        src = soft_dir / bm["id"]
        dst = title_pub / bm["id"]
        if dst.exists() or dst.is_symlink():
            if dst.is_symlink() or dst.is_file():
                dst.unlink()
            else:
                shutil.rmtree(dst)
        # use symlink to save space
        try:
            dst.symlink_to(src, target_is_directory=True)
        except Exception:
            shutil.copytree(src, dst)

    # rewrite catalog paths relative to site root for player asset()
    cat_batches = []
    for bm in batches_meta:
        cat_batches.append(
            {
                "id": bm["id"],
                "title": bm["title"],
                "meta": bm["meta"],
                "video": f"titles/{slug}/{bm['id']}/{bm['id']}.full.zh-CN.softsub.mp4",
                "vtt": f"titles/{slug}/{bm['id']}/{bm['id']}.full.zh-CN.softsub.zh-CN.vtt",
                "srt": f"titles/{slug}/{bm['id']}/{bm['id']}.full.zh-CN.softsub.zh-CN.srt",
                "zip": bm["zip"],
            }
        )
    catalog = {
        "id": slug,
        "title": slug.replace("-", " ").title(),
        "source": "soft-queue-auto",
        "all_zip": f"downloads/{slug}-all.zip",
        "batches": cat_batches,
        "generated_at": utcnow(),
        "local_eps": n,
    }
    (title_pub / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")

    # all zip
    all_zip = SITE_ROOT / "downloads" / f"{slug}-all.zip"
    with zipfile.ZipFile(all_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        for bm in batches_meta:
            bdir = soft_dir / bm["id"]
            for p in bdir.glob("*"):
                if p.is_file() and p.suffix.lower() in {".mp4", ".srt", ".vtt"}:
                    zf.write(p, arcname=f"{bm['id']}/{p.name}")

    rebuild_index()
    log_job(slug, f"PROCESS_DONE batches={len(batches_meta)}")
    return {"slug": slug, "batches": len(batches_meta), "eps": n}


def worker_once() -> dict | None:
    ensure_dirs()
    free = shutil.disk_usage("/opt").free
    if free < 1_500_000_000:
        print(f"BLOCKED disk free={free}", flush=True)
        return None
    q = load_queue()
    items = q.get("items") or []
    # pick highest priority queued with local files
    cand = [i for i in items if i.get("status") == "queued"]
    cand.sort(key=lambda x: (int(x.get("priority", 100)), x.get("created_at", "")))
    job = None
    for it in cand:
        if local_eps(it["slug"]):
            job = it
            break
        else:
            it["status"] = "blocked"
            it["error"] = "no local ep*.mp4"
            it["updated_at"] = utcnow()
    if not job:
        save_queue(q)
        print("NO_JOB", flush=True)
        return None
    job["status"] = "running"
    job["attempts"] = int(job.get("attempts") or 0) + 1
    job["updated_at"] = utcnow()
    job["progress"] = "running"
    save_queue(q)
    try:
        result = process_slug(job["slug"])
        # reload queue and update
        q = load_queue()
        for it in q["items"]:
            if it.get("id") == job["id"]:
                it["status"] = "done"
                it["progress"] = f"done batches={result.get('batches')}"
                it["error"] = ""
                it["finished_at"] = utcnow()
                it["updated_at"] = utcnow()
                it["result"] = result
        save_queue(q)
        return result
    except Exception as e:
        q = load_queue()
        for it in q["items"]:
            if it.get("id") == job["id"]:
                it["status"] = "failed" if int(it.get("attempts") or 0) >= 3 else "queued"
                it["error"] = str(e)[:500]
                it["progress"] = "error"
                it["updated_at"] = utcnow()
                # deprioritize failures a bit
                it["priority"] = int(it.get("priority") or 100) + 20
        save_queue(q)
        log_job(job["slug"], f"PROCESS_FAIL {e}")
        print("JOB_FAIL", job["slug"], e, flush=True)
        return None


def worker_loop(max_jobs: int = 0, sleep_s: int = 20) -> None:
    n = 0
    while True:
        r = worker_once()
        if r:
            n += 1
            if max_jobs and n >= max_jobs:
                break
        else:
            # also refresh recommendations occasionally
            if int(time.time()) % 300 < sleep_s:
                try:
                    recommend_today()
                except Exception as e:
                    print("recommend_fail", e, flush=True)
            time.sleep(sleep_s)


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("list")
    p_en = sub.add_parser("enqueue")
    p_en.add_argument("--slug", required=True)
    p_en.add_argument("--priority", type=int, default=100)
    p_en.add_argument("--source", default="manual")
    p_en.add_argument("--note", default="")
    sub.add_parser("recommend-today")
    sub.add_parser("rebuild-index")
    sub.add_parser("worker-once")
    p_loop = sub.add_parser("worker-loop")
    p_loop.add_argument("--max-jobs", type=int, default=0)
    p_loop.add_argument("--sleep", type=int, default=20)

    args = ap.parse_args()
    ensure_dirs()

    if args.cmd == "status":
        q = load_queue()
        items = q.get("items") or []
        counts = {}
        for it in items:
            counts[it.get("status", "?")] = counts.get(it.get("status", "?"), 0) + 1
        print(json.dumps({"updated_at": q.get("updated_at"), "counts": counts, "total": len(items)}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "list":
        print(json.dumps(load_queue(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "enqueue":
        it = enqueue(args.slug, args.priority, args.source, args.note)
        print(json.dumps(it, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "recommend-today":
        rec = recommend_today()
        print(json.dumps({"task_date": rec["task_date"], "tasks": len(rec["download_tasks"]), "need_soft": len(rec["local_need_soft"]), "auto_enqueued": rec["auto_enqueued"]}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "rebuild-index":
        rebuild_index()
        print("OK")
        return 0
    if args.cmd == "worker-once":
        r = worker_once()
        print(json.dumps(r or {"result": None}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "worker-loop":
        worker_loop(max_jobs=args.max_jobs, sleep_s=args.sleep)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
