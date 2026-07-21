#!/usr/bin/env python3
"""Extend soft catalogs beyond EP01-EP10 using Drive-stored narto episodes.

Strategy (disk-safe):
  for each soft-ready title with more DB eps than catalog coverage:
    1) compute next missing 10-ep window (e.g. 11-20)
    2) rclone copy only that window from gdrive → local downloads/narto/<slug>/
    3) build soft batch for those eps (reuse soft_queue helpers)
    4) merge into existing catalog.json (do not wipe EP01-EP10)
    5) delete local source ep*.mp4 for that window (keep soft-batches)

Usage:
  python3 extend_soft_from_drive.py --once
  python3 extend_soft_from_drive.py --max-titles 5 --max-batches 1
  python3 extend_soft_from_drive.py --slug the-hidden-queen-strikes-back --max-batches 3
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
DB = ROOT / "drama-library.db"
NARTO = ROOT / "downloads" / "narto"
SUB_ROOT = ROOT / "subtitles"
SITE_ROOT = SUB_ROOT / "the-devil-s-little-prince-is-hiding-again" / "delivery-soft"
DRIVE_ROOT = os.environ.get("DRAMA_DRIVE_ROOT", "gdrive:Hermes/drama-library")
LOG = Path("/opt/opshub/state/drama/soft-queue/logs/extend-soft.log")
BATCH = 10
FREE_MIN = int(float(os.environ.get("SOFT_FREE_MIN_GB", "3")) * 1e9)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import soft_queue as sq  # type: ignore


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = f"{utcnow()} {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def free_bytes() -> int:
    return shutil.disk_usage("/opt").free


def letter_and_remote(slug: str) -> tuple[str, str]:
    """Return (letter, remote_dir) for a slug from DB path or convention."""
    con = sqlite3.connect(DB)
    row = con.execute(
        "SELECT path FROM episodes WHERE slug=? AND path IS NOT NULL AND path!='' LIMIT 1",
        (slug,),
    ).fetchone()
    con.close()
    if row and row[0]:
        # e.g. T/the-hidden-queen-strikes-back_narto/ep01.mp4
        parts = Path(row[0]).parts
        if len(parts) >= 2:
            letter = parts[0]
            folder = parts[1]
            return letter, f"{DRIVE_ROOT}/{letter}/{folder}"
    letter = (slug[0].upper() if slug and slug[0].isalpha() else "#")
    if letter == "#":
        letter = "0-9" if False else "T"
    return letter, f"{DRIVE_ROOT}/{letter}/{slug}_narto"


def db_max_ep(slug: str) -> int:
    con = sqlite3.connect(DB)
    m = con.execute("SELECT max(ep) FROM episodes WHERE slug=?", (slug,)).fetchone()[0]
    con.close()
    return int(m or 0)


def catalog_path(slug: str) -> Path:
    return SITE_ROOT / "titles" / slug / "catalog.json"


def load_catalog(slug: str) -> dict:
    p = catalog_path(slug)
    if not p.exists():
        return {
            "id": slug,
            "title": slug.replace("-", " ").title(),
            "source": "soft-queue-auto",
            "batches": [],
            "all_zip": f"downloads/{slug}-all.zip",
        }
    return json.loads(p.read_text(encoding="utf-8"))


def covered_max_ep(cat: dict) -> int:
    mx = 0
    for b in cat.get("batches") or []:
        bid = b.get("id") or ""
        # EP11-EP20 / EP03-EP13
        import re

        nums = [int(x) for x in re.findall(r"(\d+)", bid)]
        if nums:
            mx = max(mx, max(nums))
    return mx


def list_candidates(only_slug: str | None = None) -> list[dict]:
    out = []
    titles = SITE_ROOT / "titles"
    if not titles.exists():
        return out
    for d in sorted(titles.iterdir()):
        if not d.is_dir() or not (d / "catalog.json").exists():
            continue
        slug = d.name
        if only_slug and slug != only_slug:
            continue
        cat = load_catalog(slug)
        mx = db_max_ep(slug)
        cov = covered_max_ep(cat)
        if mx <= cov:
            continue
        out.append(
            {
                "slug": slug,
                "title": cat.get("title") or slug,
                "db_max": mx,
                "covered": cov,
                "batches": len(cat.get("batches") or []),
                "need_from": cov + 1,
            }
        )
    # prioritize almost-done / high covered first? prefer user-visible gaps: low covered
    out.sort(key=lambda x: (x["covered"], -x["db_max"], x["slug"]))
    return out


def rclone_pull(slug: str, start: int, end: int) -> list[Path]:
    letter, remote = letter_and_remote(slug)
    dest = NARTO / slug
    dest.mkdir(parents=True, exist_ok=True)
    pulled: list[Path] = []
    for ep in range(start, end + 1):
        name = f"ep{ep:02d}.mp4"
        local = dest / name
        if local.exists() and local.stat().st_size > 100_000:
            pulled.append(local)
            continue
        src = f"{remote}/{name}"
        # also try unpadded
        src2 = f"{remote}/ep{ep}.mp4"
        ok = False
        for s in (src, src2):
            cmd = ["rclone", "copyto", s, str(local), "--retries", "2", "--low-level-retries", "2", "-q"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if r.returncode == 0 and local.exists() and local.stat().st_size > 100_000:
                ok = True
                break
            if local.exists() and local.stat().st_size <= 100_000:
                local.unlink(missing_ok=True)
        if ok:
            pulled.append(local)
            log(f"PULL_OK {slug} {name} size={local.stat().st_size}")
        else:
            log(f"PULL_MISS {slug} {name} remote={remote}")
    return pulled


def ensure_zh_srt(slug: str, ep: int, mp4: Path) -> Path:
    """Prefer real localized srt; else placeholder."""
    zh_dir = SUB_ROOT / slug / "zh-CN"
    zh_dir.mkdir(parents=True, exist_ok=True)
    dest = zh_dir / f"ep{ep:02d}.zh-CN.srt"
    # search real
    cands = [
        SUB_ROOT / slug / "localize-work" / "zh-CN" / f"ep{ep:02d}.zh-CN.srt",
        SUB_ROOT / slug / "zh-CN" / f"ep{ep:02d}.zh-CN.srt",
        SUB_ROOT / slug / "alignment-fix-v3" / "zh-CN" / f"ep{ep:02d}.zh-CN.srt",
    ]
    for c in cands:
        if c.exists() and c.stat().st_size > 20:
            if c.resolve() != dest.resolve():
                shutil.copy2(c, dest)
            return dest
    if not dest.exists() or dest.stat().st_size < 20:
        dur = sq.probe_duration_ms(mp4)
        sq.make_placeholder_srt(ep, dur, dest)
    return dest


def build_batch(slug: str, ep_files: list[tuple[int, Path]]) -> dict | None:
    if not ep_files:
        return None
    soft_dir = SUB_ROOT / slug / "soft-batches"
    soft_dir.mkdir(parents=True, exist_ok=True)
    a, b = ep_files[0][0], ep_files[-1][0]
    batch_name = f"EP{a:02d}-EP{b:02d}"
    bdir = soft_dir / batch_name
    bdir.mkdir(parents=True, exist_ok=True)
    work = bdir / "_work"
    work.mkdir(exist_ok=True)

    concat = work / "concat.txt"
    offset = 0
    all_cues = []
    lines = []
    for ep_num, mp4 in ep_files:
        dur = sq.probe_duration_ms(mp4)
        srt_path = ensure_zh_srt(slug, ep_num, mp4)
        cues = sq.parse_srt(srt_path.read_text(encoding="utf-8", errors="replace")) if srt_path.exists() else []
        for st, en, body in cues:
            st2 = max(0, min(st, dur))
            en2 = max(st2 + 200, min(en, dur))
            all_cues.append((st2 + offset, en2 + offset, body))
        lines.append(f"file '{mp4}'\n")
        offset += dur
    concat.write_text("".join(lines), encoding="utf-8")

    srt_out = bdir / f"{batch_name}.full.zh-CN.srt"
    vtt_out = bdir / f"{batch_name}.full.zh-CN.vtt"
    sq.write_srt(all_cues, srt_out)
    sq.write_vtt(all_cues, vtt_out)
    shutil.copy2(srt_out, bdir / f"{batch_name}.full.zh-CN.softsub.zh-CN.srt")
    shutil.copy2(vtt_out, bdir / f"{batch_name}.full.zh-CN.softsub.zh-CN.vtt")

    concat_mp4 = work / f"{batch_name}.concat.mp4"
    soft_mp4 = bdir / f"{batch_name}.full.zh-CN.softsub.mp4"
    if not soft_mp4.exists() or soft_mp4.stat().st_size < 1_000_000:
        log(f"SOFTSUB_BUILD {slug} {batch_name}")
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
        # free intermediate
        concat_mp4.unlink(missing_ok=True)

    # publish symlink
    title_pub = SITE_ROOT / "titles" / slug
    title_pub.mkdir(parents=True, exist_ok=True)
    dst = title_pub / batch_name
    if dst.exists() or dst.is_symlink():
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        else:
            shutil.rmtree(dst)
    try:
        dst.symlink_to(bdir, target_is_directory=True)
    except Exception:
        shutil.copytree(bdir, dst)

    # zip
    SITE_ROOT.joinpath("downloads").mkdir(parents=True, exist_ok=True)
    zpath = SITE_ROOT / "downloads" / f"{slug}-{batch_name}.zip"
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED) as zf:
        for p in [soft_mp4, srt_out, vtt_out]:
            if p.exists():
                zf.write(p, arcname=p.name)

    return {
        "id": batch_name,
        "title": batch_name.replace("-", "–"),
        "meta": f"EP{a:02d}–EP{b:02d}",
        "video": f"titles/{slug}/{batch_name}/{batch_name}.full.zh-CN.softsub.mp4",
        "vtt": f"titles/{slug}/{batch_name}/{batch_name}.full.zh-CN.softsub.zh-CN.vtt",
        "srt": f"titles/{slug}/{batch_name}/{batch_name}.full.zh-CN.softsub.zh-CN.srt",
        "zip": f"downloads/{slug}-{batch_name}.zip",
        "soft_mp4": str(soft_mp4),
        "size": soft_mp4.stat().st_size if soft_mp4.exists() else 0,
    }


def merge_catalog(slug: str, new_batch: dict, local_eps_count: int) -> dict:
    cat = load_catalog(slug)
    batches = cat.get("batches") or []
    # de-dupe by id
    by_id = {b.get("id"): b for b in batches if b.get("id")}
    # store without soft_mp4/size internal fields
    pub = {k: v for k, v in new_batch.items() if k not in {"soft_mp4", "size"}}
    by_id[pub["id"]] = pub

    def sort_key(b):
        import re

        nums = [int(x) for x in re.findall(r"(\d+)", b.get("id") or "")]
        return nums[0] if nums else 0

    merged = sorted(by_id.values(), key=sort_key)
    cat["batches"] = merged
    cat["generated_at"] = utcnow()
    cat["local_eps"] = max(int(cat.get("local_eps") or 0), local_eps_count, covered_max_ep(cat))
    cat["id"] = slug
    cat["all_zip"] = f"downloads/{slug}-all.zip"
    catalog_path(slug).write_text(json.dumps(cat, ensure_ascii=False, indent=2), encoding="utf-8")

    # rebuild all zip lightly (may be large)
    all_zip = SITE_ROOT / "downloads" / f"{slug}-all.zip"
    soft_dir = SUB_ROOT / slug / "soft-batches"
    try:
        with zipfile.ZipFile(all_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            for b in merged:
                bdir = soft_dir / b["id"]
                if not bdir.exists():
                    continue
                for p in bdir.glob("*"):
                    if p.is_file() and p.suffix.lower() in {".mp4", ".srt", ".vtt"}:
                        zf.write(p, arcname=f"{b['id']}/{p.name}")
    except Exception as e:
        log(f"ALL_ZIP_WARN {slug} {e}")

    # registry / library refresh best-effort
    try:
        sq.rebuild_index()
    except Exception as e:
        log(f"REBUILD_WARN {e}")
    return cat


def cleanup_source_eps(slug: str, start: int, end: int) -> None:
    d = NARTO / slug
    if not d.exists():
        return
    for ep in range(start, end + 1):
        for name in (f"ep{ep:02d}.mp4", f"ep{ep}.mp4"):
            p = d / name
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass


def process_one_window(slug: str, start: int, end: int) -> dict:
    if free_bytes() < FREE_MIN:
        raise RuntimeError(f"disk too low free={free_bytes()}")
    log(f"WINDOW_START {slug} EP{start:02d}-EP{end:02d} free={free_bytes()}")
    pulled = rclone_pull(slug, start, end)
    if not pulled:
        return {"slug": slug, "ok": False, "error": "no_eps_pulled", "start": start, "end": end}
    # map ep numbers
    ep_files = []
    for p in pulled:
        stem = p.stem.lower()
        digits = "".join(ch for ch in stem[2:] if ch.isdigit()) if stem.startswith("ep") else ""
        if not digits:
            continue
        ep_files.append((int(digits), p))
    ep_files.sort(key=lambda x: x[0])
    # only continuous-enough chunk
    if not ep_files:
        return {"slug": slug, "ok": False, "error": "parse_fail"}
    batch = build_batch(slug, ep_files)
    if not batch:
        return {"slug": slug, "ok": False, "error": "build_fail"}
    cat = merge_catalog(slug, batch, covered_max_ep(load_catalog(slug)))
    cleanup_source_eps(slug, start, end)
    log(f"WINDOW_DONE {slug} {batch['id']} size={batch.get('size')} batches={len(cat.get('batches') or [])}")
    return {"slug": slug, "ok": True, "batch": batch["id"], "batches": len(cat.get("batches") or [])}


def extend_slug(slug: str, max_batches: int) -> list[dict]:
    results = []
    for _ in range(max_batches):
        cat = load_catalog(slug)
        cov = covered_max_ep(cat)
        mx = db_max_ep(slug)
        if cov >= mx:
            break
        start = cov + 1
        end = min(mx, start + BATCH - 1)
        # align to nicer 10-windows when possible
        if start % 10 == 1:
            end = min(mx, start + 9)
        try:
            results.append(process_one_window(slug, start, end))
        except Exception as e:
            log(f"WINDOW_FAIL {slug} {start}-{end} {type(e).__name__}: {e}")
            results.append({"slug": slug, "ok": False, "error": str(e), "start": start, "end": end})
            break
        if free_bytes() < FREE_MIN:
            log(f"STOP_LOW_DISK free={free_bytes()}")
            break
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", default="")
    ap.add_argument("--max-titles", type=int, default=50)
    ap.add_argument("--max-batches", type=int, default=1, help="batches per title this run")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()
    cands = list_candidates(args.slug or None)
    if args.list:
        print(json.dumps(cands, ensure_ascii=False, indent=2))
        return 0
    if not cands:
        log("NO_CANDIDATES")
        print(json.dumps({"ok": True, "done": 0}))
        return 0
    cands = cands[: args.max_titles]
    all_res = []
    for c in cands:
        log(f"TITLE {c['slug']} covered={c['covered']} db_max={c['db_max']}")
        all_res.extend(extend_slug(c["slug"], args.max_batches))
        if free_bytes() < FREE_MIN:
            break
    ok = sum(1 for r in all_res if r.get("ok"))
    print(json.dumps({"ok": True, "windows_ok": ok, "results": all_res}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
