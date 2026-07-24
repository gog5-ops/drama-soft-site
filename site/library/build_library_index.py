#!/usr/bin/env python3
"""Build searchable A-Z drama library index for the soft delivery site."""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

DB = Path("/opt/opshub/state/drama/drama-library.db")
NARTO = Path("/opt/opshub/state/drama/downloads/narto")
SOFT_SITE = Path(
    "/opt/opshub/state/drama/subtitles/the-devil-s-little-prince-is-hiding-again/delivery-soft"
)
OUT = SOFT_SITE / "library"
TITLES_DIR = SOFT_SITE / "titles"


def letter_of(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return "#"
    # normalize accents
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    ch = s[0].upper()
    if "A" <= ch <= "Z":
        return ch
    # Chinese/other: put under #
    return "#"


def soft_ep_count(catalog: dict) -> int:
    """How many episodes are covered by soft batches (prefer catalog.local_eps)."""
    try:
        n = int(catalog.get("local_eps") or 0)
    except Exception:
        n = 0
    if n > 0:
        return n
    # fallback: parse EP11-EP20 style batch ids
    mx = 0
    for b in catalog.get("batches") or []:
        bid = str(b.get("id") or "")
        nums = [int(x) for x in re.findall(r"(\d+)", bid)]
        if nums:
            mx = max(mx, max(nums))
    return mx


def read_counts(catalog: dict) -> tuple[int, int, int]:
    """Read real (not placeholder) episode subtitle counts from a title catalog.

    `episode_counts` is written by publish_singles.py (runtime, not in this repo)
    and already excludes placeholder/invalid subtitles from `playable_subtitled` —
    we only read it, never re-derive subtitle validity here.
    """

    def _int(v: object) -> int:
        try:
            return int(v or 0)
        except Exception:
            return 0

    ec = catalog.get("episode_counts") or {}
    ready = _int(ec.get("playable_subtitled"))
    pending = _int(ec.get("playable_pending_subtitle"))
    missing = _int(ec.get("missing"))
    return ready, pending, missing


def classify_coverage(ready: int, pending: int) -> str:
    """Normalize subtitle coverage per issue#2 definitions.

    playable = ready + pending (NOT total; total also includes missing/no-media eps).
    Titles with no playable media are never "full" — they keep the no_media bucket.
    """
    playable = ready + pending
    if playable == 0:
        return "no_media"
    if ready == 0:
        return "none"
    if pending == 0:
        return "full"
    return "partial"


def effective_soft_eps(catalog: dict, ready: int, pending: int) -> int:
    """Singles-mode catalogs have no local_eps/batches, so soft_ep_count() alone
    undercounts (renders "0 集") even when playable episodes exist. Use the larger
    of the batch-derived count and the real playable count.
    """
    return max(soft_ep_count(catalog), ready + pending)


def load_soft_players() -> dict:
    """Discover soft-ready titles from titles/registry.json and titles/*/catalog.json."""
    players = {}
    reg_path = TITLES_DIR / "registry.json"
    if reg_path.exists():
        try:
            reg = json.loads(reg_path.read_text(encoding="utf-8"))
            for rid, meta in (reg.get("titles") or {}).items():
                players[rid] = {
                    "play_url": f"../play/?id={rid}",
                    "name": meta.get("title") or rid,
                    "tags": ["soft-ready", "player"],
                    "batch_count": int(meta.get("batch_count") or 0),
                    "soft_eps": int(meta.get("local_eps") or meta.get("soft_eps") or 0),
                    "soft_bytes": 0,
                }
        except Exception:
            pass
    # also scan catalogs (authoritative for soft-ready + episode coverage)
    if TITLES_DIR.exists():
        for p in TITLES_DIR.glob("*/catalog.json"):
            try:
                c = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            rid = c.get("id") or p.parent.name
            ready, pending, missing = read_counts(c)
            soft_eps = effective_soft_eps(c, ready, pending)
            # sum soft mp4 sizes if present (via symlink targets under titles/<slug>/EP*)
            soft_bytes = 0
            for b in c.get("batches") or []:
                rel = (b.get("video") or "").lstrip("/")
                if not rel:
                    continue
                mp4 = SOFT_SITE / rel
                try:
                    if mp4.exists():
                        soft_bytes += mp4.stat().st_size
                except Exception:
                    pass
            players[rid] = {
                "play_url": f"../play/?id={rid}",
                "name": c.get("title") or rid,
                "tags": ["soft-ready", "player"],
                "batch_count": len(c.get("batches") or []),
                "soft_eps": soft_eps,
                "soft_bytes": soft_bytes,
                "subtitle_ready": ready,
                "subtitle_pending": pending,
                "subtitle_total": ready + pending,
                "subtitle_coverage": classify_coverage(ready, pending),
            }
    return players


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    soft_players = load_soft_players()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    ep_stats = {}
    for row in cur.execute(
        """
        SELECT slug,
               COUNT(*) AS n,
               COALESCE(SUM(size),0) AS bytes,
               MAX(seen) AS last_seen,
               MIN(path) AS sample_path
        FROM episodes
        GROUP BY slug
        """
    ):
        ep_stats[row["slug"]] = dict(row)

    by_slug = {}
    for row in cur.execute("SELECT slug, name, platform, first_seen FROM dramas"):
        st = ep_stats.get(row["slug"], {})
        by_slug[row["slug"]] = {
            "slug": row["slug"],
            "name": row["name"] or row["slug"],
            "platform": row["platform"] or "",
            "first_seen": row["first_seen"] or "",
            "episodes": int(st.get("n") or 0),
            "bytes": int(st.get("bytes") or 0),
            "last_seen": st.get("last_seen") or "",
            "sample_path": st.get("sample_path") or "",
            "local_eps": 0,
            "play_url": "",
            "tags": [],
        }

    for slug, st in ep_stats.items():
        if slug in by_slug:
            continue
        by_slug[slug] = {
            "slug": slug,
            "name": slug.replace("-", " ").title(),
            "platform": "",
            "first_seen": "",
            "episodes": int(st.get("n") or 0),
            "bytes": int(st.get("bytes") or 0),
            "last_seen": st.get("last_seen") or "",
            "sample_path": st.get("sample_path") or "",
            "local_eps": 0,
            "play_url": "",
            "tags": ["episodes-only"],
        }

    if NARTO.exists():
        for d in NARTO.iterdir():
            if not d.is_dir():
                continue
            local_eps = len(list(d.glob("ep*.mp4")))
            if d.name in by_slug:
                by_slug[d.name]["local_eps"] = local_eps
                tags = set(by_slug[d.name]["tags"])
                tags.add("local-narto")
                by_slug[d.name]["tags"] = sorted(tags)
                if by_slug[d.name]["episodes"] == 0:
                    by_slug[d.name]["episodes"] = local_eps
            else:
                by_slug[d.name] = {
                    "slug": d.name,
                    "name": d.name.replace("-", " ").title(),
                    "platform": "narto",
                    "first_seen": "",
                    "episodes": local_eps,
                    "bytes": 0,
                    "last_seen": "",
                    "sample_path": f"local:narto/{d.name}",
                    "local_eps": local_eps,
                    "play_url": "",
                    "tags": ["local-narto", "local-only"],
                }

    for slug, meta in soft_players.items():
        soft_eps = int(meta.get("soft_eps") or 0)
        soft_bytes = int(meta.get("soft_bytes") or 0)
        subtitle_fields = {
            "subtitle_ready": int(meta.get("subtitle_ready") or 0),
            "subtitle_pending": int(meta.get("subtitle_pending") or 0),
            "subtitle_total": int(meta.get("subtitle_total") or 0),
            "subtitle_coverage": meta.get("subtitle_coverage") or "no_media",
        }
        if slug not in by_slug:
            by_slug[slug] = {
                "slug": slug,
                "name": meta["name"],
                "platform": "narto",
                "first_seen": "",
                "episodes": soft_eps,
                "bytes": soft_bytes,
                "last_seen": "",
                "sample_path": f"soft:titles/{slug}",
                # UI "集" uses local_eps — for soft-ready, this means playable soft eps
                "local_eps": soft_eps,
                "play_url": meta["play_url"],
                "tags": list(meta["tags"]),
                **subtitle_fields,
            }
        else:
            by_slug[slug]["play_url"] = meta["play_url"]
            by_slug[slug]["name"] = by_slug[slug]["name"] or meta["name"]
            tags = set(by_slug[slug]["tags"])
            tags.update(meta["tags"])
            by_slug[slug]["tags"] = sorted(tags)
            # Soft packages often delete source narto ep*.mp4 after packaging.
            # Prefer soft coverage so the library doesn't show "0 集" for playable titles.
            if soft_eps > int(by_slug[slug].get("local_eps") or 0):
                by_slug[slug]["local_eps"] = soft_eps
            if soft_eps > int(by_slug[slug].get("episodes") or 0):
                # keep DB inventory if larger; only fill zeros/undercounts
                if int(by_slug[slug].get("episodes") or 0) == 0:
                    by_slug[slug]["episodes"] = soft_eps
            if soft_bytes > 0 and int(by_slug[slug].get("bytes") or 0) == 0:
                by_slug[slug]["bytes"] = soft_bytes
            by_slug[slug].update(subtitle_fields)

    items = []
    for d in by_slug.values():
        # non-soft-player entries (no catalog.json) never got subtitle counts above
        d.setdefault("subtitle_ready", 0)
        d.setdefault("subtitle_pending", 0)
        d.setdefault("subtitle_total", 0)
        d.setdefault("subtitle_coverage", "no_media")
        d["mb"] = round((d.get("bytes") or 0) / 1e6, 1)
        d["letter"] = letter_of(d.get("name") or d.get("slug") or "")
        d["search"] = " ".join(
            [
                str(d.get("name") or ""),
                str(d.get("slug") or "").replace("-", " "),
                str(d.get("platform") or ""),
                " ".join(d.get("tags") or []),
                str(d.get("sample_path") or ""),
                d["letter"],
            ]
        ).lower()
        items.append(d)

    # A-Z default sort by letter then name
    items.sort(
        key=lambda x: (
            0 if x.get("letter") != "#" else 1,
            x.get("letter") or "#",
            (x.get("name") or "").lower(),
        )
    )

    letters = {}
    for it in items:
        letters.setdefault(it["letter"], 0)
        letters[it["letter"]] += 1

    coverage_counts = {"none": 0, "partial": 0, "full": 0, "no_media": 0}
    for it in items:
        cov = it.get("subtitle_coverage") or "no_media"
        coverage_counts[cov] = coverage_counts.get(cov, 0) + 1

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(items),
        "playable": sum(1 for x in items if x.get("play_url")),
        "letters": letters,
        "coverage_counts": coverage_counts,
        "items": items,
    }
    (OUT / "library.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    print(
        f"OK count={payload['count']} playable={payload['playable']} letters={len(letters)} -> {OUT/'library.json'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
