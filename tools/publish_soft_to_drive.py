#!/usr/bin/env python3
"""Publish a soft batch's merged mp4 to Google Drive and repoint catalog `video`.

Goal: serve the big soft video from Google Drive (no VM egress) while the tiny
`.vtt` stays same-origin, so the player shows subtitles while the video streams
from Drive. Only the batch `video` field is repointed to a Drive URL; the
`vtt` / `srt` fields (same-origin relative paths) are left untouched.

Per target batch (publish):
  1) resolve the batch's local merged mp4 (its current same-origin `video`)
  2) rclone copy it to Drive under <drive-dest>/<slug>/
  3) rclone link it (anyone-with-link) and read the Drive file ID
  4) rewrite catalog `video` -> Drive alt=media URL, stash the original in
     `video_local` and the Drive id in `video_drive_id` (rollback metadata),
     leaving `vtt`/`srt` as-is

Rollback (--rollback): restore each batch's `video` from `video_local`. This is
metadata-only (touches nothing on Drive) and needs no API key or --site-root.

Usage:
  DRAMA_DRIVE_API_KEY=AIza... \
    python3 tools/publish_soft_to_drive.py \
      --catalog /path/site/titles/<slug>/catalog.json \
      --site-root /path/site

  # dry-run everything first (changes nothing, no network)
  python3 tools/publish_soft_to_drive.py --catalog ... --site-root ... --dry-run
  # only one batch, and re-upload even if already on Drive
  python3 tools/publish_soft_to_drive.py --catalog ... --site-root ... \
      --batch EP01-EP10 --force
  # undo: repoint video back to the same-origin local copy
  python3 tools/publish_soft_to_drive.py --catalog ... --rollback

Notes:
  - Requires rclone configured with the same Drive remote used elsewhere.
  - The .vtt must stay same-origin (served by the gateway); do NOT move it to
    Drive — browsers block a cross-origin <track> (CORS).
  - The .vtt timing must match the video uploaded here: upload the MERGED soft
    batch mp4 (not single raw episodes), matching the merged soft .vtt.
  - Google Drive has a per-file download quota; fine for small audiences.
  - The API key is written into the catalog `video` URL (the browser needs it
    to fetch alt=media) but is never printed to logs.
  - Live uploads: validate on the VM. The rclone/Drive path is not exercised
    offline; the pure catalog logic (see test_publish_soft_to_drive.py) is.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def is_http(s: str) -> bool:
    return bool(s) and s.strip().lower().startswith(("http://", "https://"))


def resolve_local(site_root: Path, rel: str) -> Path:
    return (site_root / rel.lstrip("/")).resolve()


_KEY_RE = re.compile(r"([?&](?:key|api_key|access_token)=)[^&\s]+", re.IGNORECASE)


def redact(text: str, api_key: str = "") -> str:
    """Strip secrets before logging: any key=/access_token= query value, and the
    exact API key string if it appears anywhere (e.g. embedded in a path)."""
    if not text:
        return text
    out = _KEY_RE.sub(r"\1***", text)
    if api_key:
        out = out.replace(api_key, "***")
    return out


def video_url(file_id: str, api_key: str) -> str:
    if api_key:
        return f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&key={api_key}"
    # Fallback: works for < ~100MB files; larger ones hit Drive's scan
    # interstitial, so an API key is strongly recommended for merged batches.
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def atomic_write_json(path: Path, data: object) -> None:
    """Write JSON atomically: temp file in the same dir, fsync, then os.replace
    (atomic on POSIX) so a crash never leaves a half-written catalog."""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def rollback_catalog(catalog: dict) -> int:
    """Restore each batch's same-origin `video` from `video_local`.

    Returns the number of batches changed. Leaves `video_local` /
    `video_drive_id` in place so a later re-publish still has its source.
    """
    n = 0
    for b in catalog.get("batches") or []:
        local = b.get("video_local")
        if local and b.get("video") != local:
            b["video"] = local
            n += 1
    return n


def drive_file_id(remote_path: str) -> "str | None":
    """Read the Drive file ID for a copied file via `rclone lsjson`."""
    res = run(["rclone", "lsjson", remote_path])
    if res.returncode != 0:
        log(f"  ! rclone lsjson failed: {res.stderr.strip()[:200]}")
        return None
    try:
        for entry in json.loads(res.stdout or "[]"):
            if entry.get("ID"):
                return entry["ID"]
    except json.JSONDecodeError:
        pass
    return None


def ensure_public_link(remote_path: str) -> "str | None":
    """`rclone link` sets anyone-with-link sharing and returns a link."""
    res = run(["rclone", "link", remote_path])
    if res.returncode != 0:
        log(f"  ! rclone link failed: {res.stderr.strip()[:200]}")
        return None
    return (res.stdout or "").strip() or None


def publish(catalog: dict, site_root: Path, slug: str, *, only_batch: str,
            api_key: str, drive_dest: str, force: bool, dry_run: bool) -> bool:
    """Upload matching batches and repoint their `video`. Returns True if the
    in-memory catalog was changed (always False on dry-run)."""
    changed = False
    for b in catalog.get("batches") or []:
        bid = b.get("id") or ""
        if only_batch and bid != only_batch:
            continue
        current = b.get("video") or b.get("stream") or ""
        if is_http(current) and not force:
            log(f"[{bid}] already Drive-hosted, skip (use --force to re-upload)")
            continue

        local_rel = b.get("video_local") or current
        if is_http(local_rel):
            log(f"[{bid}] no local source to upload (video is a URL and no video_local); skip")
            continue
        local = resolve_local(site_root, local_rel)
        if not local.is_file():
            log(f"[{bid}] local mp4 missing: {local}; skip")
            continue

        dest = f"{drive_dest}/{slug}/{local.name}"
        if dry_run:
            log(f"[{bid}] DRY: rclone copyto {local} {dest}; link; repoint video "
                f"(keep vtt={b.get('vtt', '-')})")
            continue

        log(f"[{bid}] uploading {local.name} -> {dest}")
        cp = run(["rclone", "copyto", str(local), dest, "--retries", "3", "-q"])
        if cp.returncode != 0:
            log(f"  ! rclone copyto failed: {cp.stderr.strip()[:200]}; skip")
            continue
        ensure_public_link(dest)
        fid = drive_file_id(dest)
        if not fid:
            log(f"  ! could not resolve Drive file ID for {dest}; skip")
            continue

        b.setdefault("video_local", local_rel)  # same-origin fallback
        b["video_drive_id"] = fid                # rollback / traceability
        b["video"] = video_url(fid, api_key)
        changed = True
        log(f"  ok id={fid}  video -> {redact(b['video'], api_key)}")
    return changed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--catalog", required=True, help="Path to titles/<slug>/catalog.json")
    ap.add_argument("--site-root", default="",
                    help="Site root that batch `video` relative paths resolve against (required to publish)")
    ap.add_argument("--batch", default="", help="Only this batch id (default: all)")
    ap.add_argument("--drive-dest",
                    default=os.environ.get("DRAMA_DRIVE_PLAY_ROOT", "gdrive:Hermes/drama-library/soft-play"),
                    help="Drive remote:path base (default env DRAMA_DRIVE_PLAY_ROOT)")
    ap.add_argument("--api-key", default=os.environ.get("DRAMA_DRIVE_API_KEY", ""),
                    help="Google API key for alt=media URLs (default env DRAMA_DRIVE_API_KEY)")
    ap.add_argument("--force", action="store_true", help="Re-upload even if video is already an http URL")
    ap.add_argument("--rollback", action="store_true",
                    help="Repoint video back to video_local (undo publish); no Drive/network/API key needed")
    ap.add_argument("--dry-run", action="store_true", help="Print planned actions, change nothing")
    args = ap.parse_args()

    catalog_path = Path(args.catalog).resolve()
    if not catalog_path.is_file():
        log(f"catalog not found: {catalog_path}")
        return 2

    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if not (catalog.get("batches") or []):
        log("no batches in catalog")
        return 1

    if args.rollback:
        n = rollback_catalog(catalog)
        if args.dry_run:
            log(f"dry-run: would restore {n} batch(es) from video_local; catalog unchanged")
            return 0
        if not n:
            log("nothing to roll back (no video_local set)")
            return 0
        atomic_write_json(catalog_path, catalog)
        log(f"rolled back {n} batch(es); updated {catalog_path}")
        return 0

    if not args.site_root:
        log("--site-root is required to publish (or pass --rollback)")
        return 2
    site_root = Path(args.site_root).resolve()
    if not args.api_key and not args.dry_run:
        log("WARNING: no --api-key/DRAMA_DRIVE_API_KEY; falling back to uc?export "
            "links (unreliable for large merged mp4). Recommended: set an API key.")

    slug = catalog.get("id") or catalog_path.parent.name
    changed = publish(catalog, site_root, slug, only_batch=args.batch,
                      api_key=args.api_key, drive_dest=args.drive_dest,
                      force=args.force, dry_run=args.dry_run)

    if args.dry_run:
        log("dry-run: catalog unchanged")
        return 0
    if not changed:
        log("no batches changed")
        return 0
    atomic_write_json(catalog_path, catalog)
    log(f"updated {catalog_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
