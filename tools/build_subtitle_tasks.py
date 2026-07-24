#!/usr/bin/env python3
"""Build a read-only episode-level missing-subtitle task snapshot for the queue page.

This is a thin, repo-owned adapter over the *existing* runtime subtitle queue
truth (`localize_drive.pending_episodes()` under DRAMA_SOFT_QUEUE_DIR). It does
not create a second queue, does not enqueue/mutate anything, and does not
re-derive subtitle validity — `pending_episodes()` already dedupes by
(slug, ep), excludes compilations, and excludes real-subtitled/placeholder
episodes via the runtime `is_real_subtitle()` validator.

Run as part of the existing refresh chain (after publish_singles.py and
build_library_index.py), never on a UI filter click:

    python3 tools/build_subtitle_tasks.py

Output: <soft-site>/queue/subtitle-tasks.json (atomic tmp+replace).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_QUEUE_DIR = "/opt/opshub/state/drama/soft-queue"
SOFT_SITE = Path(
    "/opt/opshub/state/drama/subtitles/the-devil-s-little-prince-is-hiding-again/delivery-soft"
)
OUT_DIR = SOFT_SITE / "queue"

LEASE_TTL = 2400  # seconds; matches the runtime lease's advisory freshness window
MAX_ATTEMPTS = 4  # matches the runtime backoff threshold for "blocked"
RECENT_COMPLETE_WINDOW_SEC = 24 * 3600  # bounded recent window (issue#2 refinement)
RECENT_COMPLETE_MAX = 50
RECENT_COMPLETE_TAIL_LINES = 5000  # cap how much of the log we read per refresh

_UPGRADED_RE = re.compile(
    r"^(?P<ts>\S+) UPGRADED slug=(?P<slug>\S+) ep=(?P<ep>\d+) cues=(?P<cues>\d+)"
)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_pending(pending) -> list[dict]:
    """Coerce localize_drive.pending_episodes() output into a uniform shape.

    The runtime function isn't in this repo, so we accept either dicts
    (``{"slug":..., "ep":..., "subtitle_status":...}``) or plain
    ``(slug, ep[, subtitle_status])`` tuples/lists, defaulting subtitle_status
    to "playable_pending_subtitle" (the only status this snapshot carries).
    """
    out = []
    for item in pending or []:
        if isinstance(item, dict):
            slug = item.get("slug")
            ep = item.get("ep", item.get("episode"))
            status = item.get("subtitle_status") or "playable_pending_subtitle"
        else:
            slug = item[0] if len(item) > 0 else None
            ep = item[1] if len(item) > 1 else None
            status = item[2] if len(item) > 2 else "playable_pending_subtitle"
        if slug is None or ep is None:
            continue
        out.append({"slug": str(slug), "ep": int(ep), "subtitle_status": str(status)})
    return out


def dedup_by_slug_ep(items: list[dict]) -> list[dict]:
    """Keep the first occurrence of each (slug, ep) — Narto-first identity,
    per canonical_drive_ref's platform preference upstream."""
    seen: dict[tuple[str, int], dict] = {}
    for item in items:
        key = (item["slug"], item["ep"])
        if key not in seen:
            seen[key] = item
    return list(seen.values())


def lease_path(leases_dir: Path, slug: str, ep: int) -> Path:
    return Path(leases_dir) / f"{slug}#ep{ep:02d}.lease"


def _lease_mtime(leases_dir: Path, slug: str, ep: int) -> float | None:
    try:
        return lease_path(leases_dir, slug, ep).stat().st_mtime
    except OSError:
        return None


def is_leased(leases_dir: Path, slug: str, ep: int, now: float, lease_ttl: int = LEASE_TTL) -> bool:
    mtime = _lease_mtime(leases_dir, slug, ep)
    if mtime is None:
        return False
    return (now - mtime) <= lease_ttl


def lease_worker(leases_dir: Path, slug: str, ep: int) -> str | None:
    """Best-effort worker id from the lease file content, written by
    singles_lane.claim() as ``"<wid> pid=<pid> <iso timestamp>"``. Read-only —
    never claims/creates/touches the lease."""
    try:
        content = lease_path(leases_dir, slug, ep).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    parts = content.split()
    return parts[0] if parts else None


def attempts_for(state_data: dict, slug: str, ep: int) -> int:
    entry = (state_data or {}).get(f"{slug}#ep{ep:02d}") or {}
    try:
        return int(entry.get("attempts") or 0)
    except Exception:
        return 0


def last_error_at(state_data: dict, slug: str, ep: int) -> str | None:
    entry = (state_data or {}).get(f"{slug}#ep{ep:02d}") or {}
    return entry.get("last_error_at")


def task_updated_at(
    state: str, leases_dir: Path, state_data: dict, slug: str, ep: int
) -> str | None:
    """Best available read-only timestamp for the '更新时间' column: the lease's
    claim time while leased, else the last recorded attempt/backoff time."""
    if state == "leased":
        mtime = _lease_mtime(leases_dir, slug, ep)
        if mtime is not None:
            return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
    return last_error_at(state_data, slug, ep)


def classify_state(
    leases_dir: Path,
    state_data: dict,
    slug: str,
    ep: int,
    now: float,
    lease_ttl: int = LEASE_TTL,
    max_attempts: int = MAX_ATTEMPTS,
) -> str:
    if is_leased(leases_dir, slug, ep, now, lease_ttl):
        return "leased"
    if attempts_for(state_data, slug, ep) >= max_attempts:
        return "blocked"
    return "pending"


def build_tasks(
    pending_raw,
    leases_dir: Path,
    state_data: dict,
    canonical_fn,
    now: float,
    lease_ttl: int = LEASE_TTL,
    max_attempts: int = MAX_ATTEMPTS,
) -> tuple[list[dict], dict]:
    """Classify pending episodes into the read-only task snapshot.

    Only ``playable_pending_subtitle`` episodes become tasks — ``missing``
    (no video at all) is download work, not subtitle work, and is excluded.
    """
    normalized = dedup_by_slug_ep(normalize_pending(pending_raw))

    tasks = []
    counts = {"pending": 0, "leased": 0, "blocked": 0}
    slugs: set[str] = set()
    for item in normalized:
        if item["subtitle_status"] != "playable_pending_subtitle":
            continue
        slug, ep = item["slug"], item["ep"]
        state = classify_state(leases_dir, state_data, slug, ep, now, lease_ttl, max_attempts)
        counts[state] = counts.get(state, 0) + 1
        slugs.add(slug)
        mtime = _lease_mtime(leases_dir, slug, ep) if state == "leased" else None
        tasks.append(
            {
                "slug": slug,
                "ep": ep,
                "canonical": canonical_fn(slug, ep),
                "subtitle_status": item["subtitle_status"],
                "state": state,
                "attempts": attempts_for(state_data, slug, ep),
                "worker": lease_worker(leases_dir, slug, ep) if state == "leased" else None,
                "lease_age_sec": (round(now - mtime) if mtime is not None else None),
                "updated_at": task_updated_at(state, leases_dir, state_data, slug, ep),
            }
        )

    tasks.sort(key=lambda t: (t["slug"], t["ep"]))
    counts["titles"] = len(slugs)
    return tasks, counts


def _load_state_data(logs_dir: Path) -> dict:
    p = Path(logs_dir) / "localize-drive-state.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _default_canonical_fn(ld_module):
    """Wrap localize_drive.canonical_drive_ref(slug, ep) -> (folder_rel, filename) | None
    into the {"platform","folder","file"} shape used by the snapshot. Platform is
    inferred from the folder's trailing `_<platform>` suffix (this repo's existing
    sample_path convention, e.g. `B/some-slug_narto/ep01.mp4`); defaults to "narto"
    since Narto is currently the only supported source. ``canonical_drive_ref`` can
    return None when the episodes table has no usable Drive source for (slug, ep)
    (e.g. inventory not yet indexed) — degrade to empty fields rather than crash.
    """

    def fn(slug: str, ep: int) -> dict:
        ref = ld_module.canonical_drive_ref(slug, ep)
        if not ref:
            return {"platform": "", "folder": "", "file": ""}
        folder, filename = ref
        platform = "narto"
        tail = str(folder).rsplit("/", 1)[-1]
        if "_" in tail:
            platform = tail.rsplit("_", 1)[-1] or platform
        return {"platform": platform, "folder": folder, "file": filename}

    return fn


def parse_recent_complete(
    log_path: Path,
    now: float,
    window_sec: int = RECENT_COMPLETE_WINDOW_SEC,
    max_items: int = RECENT_COMPLETE_MAX,
    tail_lines: int = RECENT_COMPLETE_TAIL_LINES,
) -> list[dict]:
    """Bounded, read-only tail of localize-drive.log's ``UPGRADED`` lines — a
    display convenience for the "最近完成" bucket. This never feeds back into
    pending/leased/blocked classification and is not a second execution
    authority; it is just a recent window over the worker's own log.
    """
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    by_key: dict[tuple[str, int], dict] = {}
    for line in lines[-tail_lines:]:
        m = _UPGRADED_RE.match(line)
        if not m:
            continue
        try:
            ts = datetime.fromisoformat(m.group("ts"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = now - ts.timestamp()
        if age < 0 or age > window_sec:
            continue
        slug, ep = m.group("slug"), int(m.group("ep"))
        by_key[(slug, ep)] = {
            "slug": slug,
            "ep": ep,
            "cues": int(m.group("cues")),
            "completed_at": ts.isoformat(),
        }

    items = sorted(by_key.values(), key=lambda x: x["completed_at"], reverse=True)
    return items[:max_items]


def main(only_slug: str | None = None) -> int:
    queue_dir = Path(os.environ.get("DRAMA_SOFT_QUEUE_DIR", DEFAULT_QUEUE_DIR))
    if not queue_dir.exists():
        print(
            f"SKIP subtitle-tasks: runtime queue dir not found (this host has no VM state): {queue_dir}",
            file=sys.stderr,
        )
        return 0

    sys.path.insert(0, str(queue_dir))
    try:
        import localize_drive as LD  # runtime-only module; not shipped in this repo
    except ImportError as exc:
        print(
            f"SKIP subtitle-tasks: localize_drive not importable from {queue_dir} ({exc})",
            file=sys.stderr,
        )
        return 0

    pending_raw = LD.pending_episodes(only_slug) if only_slug else LD.pending_episodes()
    leases_dir = queue_dir / "leases"
    state_data = _load_state_data(queue_dir / "logs")
    now = time.time()

    tasks, counts = build_tasks(
        pending_raw, leases_dir, state_data, _default_canonical_fn(LD), now
    )
    recent_complete = parse_recent_complete(queue_dir / "logs" / "localize-drive.log", now)
    counts["recent_complete"] = len(recent_complete)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": utcnow(),
        "counts": counts,
        "tasks": tasks,
        "recent_complete": recent_complete,
    }
    out_path = OUT_DIR / "subtitle-tasks.json"
    tmp_path = OUT_DIR / "subtitle-tasks.json.tmp"
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(out_path)
    print(f"OK tasks={len(tasks)} counts={counts} -> {out_path}")
    return 0


if __name__ == "__main__":
    only = sys.argv[1] if len(sys.argv) > 1 else None
    raise SystemExit(main(only))
