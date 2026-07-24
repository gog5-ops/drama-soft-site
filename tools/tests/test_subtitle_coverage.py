#!/usr/bin/env python3
"""Pure unit tests for issue#2 subtitle coverage + task snapshot semantics.

No pytest — plain functions + asserts, run directly:

    python3 tools/tests/test_subtitle_coverage.py

Exits 0 iff all tests pass; prints each test name as it runs and a summary.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


bli = _load_module("build_library_index", REPO_ROOT / "site" / "library" / "build_library_index.py")
bst = _load_module("build_subtitle_tasks", REPO_ROOT / "tools" / "build_subtitle_tasks.py")


# ---------------------------------------------------------------------------
# A. library.json coverage semantics (classify_coverage / read_counts)
# ---------------------------------------------------------------------------

def test_classify_coverage_matrix():
    cases = [
        (0, 5, "none"),      # test matrix #1: no ready eps, some pending
        (3, 2, "partial"),   # #2: mixed
        (8, 0, "full"),      # #3: all ready
        (0, 0, "no_media"),  # #4: no playable media at all
    ]
    for ready, pending, expected in cases:
        got = bli.classify_coverage(ready, pending)
        assert got == expected, f"classify_coverage({ready},{pending}) = {got!r}, want {expected!r}"


def test_read_counts_absent_episode_counts_is_no_media():
    # #4: batches-only / legacy titles with no episode_counts key at all
    ready, pending, missing = bli.read_counts({})
    assert (ready, pending, missing) == (0, 0, 0)
    assert bli.classify_coverage(ready, pending) == "no_media"


def test_read_counts_missing_only_is_no_media_not_full():
    # #5: missing-only (no playable video) must never read as "full"
    catalog = {"episode_counts": {"playable_subtitled": 0, "playable_pending_subtitle": 0, "missing": 6}}
    ready, pending, missing = bli.read_counts(catalog)
    assert (ready, pending, missing) == (0, 0, 6)
    assert bli.classify_coverage(ready, pending) == "no_media"


def test_read_counts_never_counts_placeholders_as_ready():
    # #9: publish_singles/is_real_subtitle (runtime) already excludes placeholder
    # subtitles from playable_subtitled -- our reader must not re-inflate "ready".
    # A placeholder episode surfaces upstream as playable_pending_subtitle, so a
    # title with one real + one placeholder-still-pending episode reads partial,
    # never full.
    catalog = {"episode_counts": {"playable_subtitled": 1, "playable_pending_subtitle": 1, "missing": 0}}
    ready, pending, _ = bli.read_counts(catalog)
    assert ready == 1 and pending == 1
    assert bli.classify_coverage(ready, pending) == "partial"


def test_singles_undercount_fix():
    # Singles-mode catalogs have no local_eps/batches, so soft_ep_count() alone
    # would render "0 集" for a playable title. effective_soft_eps must not
    # undercount below the real playable total.
    catalog = {"id": "x", "title": "X"}  # no local_eps, no batches
    ready, pending = 3, 2
    assert bli.soft_ep_count(catalog) == 0
    assert bli.effective_soft_eps(catalog, ready, pending) == 5

    # a larger batch-derived count must not be clobbered downward
    catalog_batches = {"local_eps": 10}
    assert bli.effective_soft_eps(catalog_batches, ready=1, pending=1) == 10


def test_coverage_transition_after_publish():
    # #10: partial 3/5 -> publish one -> 4/5 still partial -> publish last -> full
    assert bli.classify_coverage(3, 2) == "partial"
    assert bli.classify_coverage(4, 1) == "partial"
    assert bli.classify_coverage(5, 0) == "full"


# ---------------------------------------------------------------------------
# B. subtitle-tasks.json snapshot (build_subtitle_tasks)
# ---------------------------------------------------------------------------

def _canonical_fn(slug: str, ep: int) -> dict:
    return {"platform": "narto", "folder": f"D/{slug}_narto", "file": f"ep{ep:02d}.mp4"}


def test_build_tasks_dedup_states_and_missing_exclusion():
    with tempfile.TemporaryDirectory() as td:
        leases_dir = Path(td) / "leases"
        leases_dir.mkdir()
        now = 1_800_000_000.0

        # ep7: duplicate entries (e.g. seen via two inventory passes) -> dedup to 1
        # ep8: fresh lease -> leased
        # ep9: attempts >= MAX_ATTEMPTS -> blocked
        # ep10: subtitle_status == missing -> excluded entirely (download work)
        pending_raw = [
            {"slug": "demo", "ep": 7, "subtitle_status": "playable_pending_subtitle"},
            {"slug": "demo", "ep": 7, "subtitle_status": "playable_pending_subtitle"},
            {"slug": "demo", "ep": 8, "subtitle_status": "playable_pending_subtitle"},
            {"slug": "demo", "ep": 9, "subtitle_status": "playable_pending_subtitle"},
            {"slug": "demo", "ep": 10, "subtitle_status": "missing"},
        ]

        lease_file = bst.lease_path(leases_dir, "demo", 8)
        lease_file.write_text("x", encoding="utf-8")
        os.utime(lease_file, (now, now))

        state_data = {"demo#ep09": {"attempts": bst.MAX_ATTEMPTS}}

        tasks, counts = bst.build_tasks(pending_raw, leases_dir, state_data, _canonical_fn, now)

        keys = [(t["slug"], t["ep"]) for t in tasks]
        assert len(keys) == len(set(keys)), "duplicate (slug,ep) leaked into tasks"
        assert ("demo", 10) not in keys, "missing/no-media episode must not become a subtitle task"
        assert all(t["subtitle_status"] == "playable_pending_subtitle" for t in tasks)

        by_ep = {t["ep"]: t for t in tasks}
        assert by_ep[7]["state"] == "pending"
        assert by_ep[8]["state"] == "leased"
        assert by_ep[9]["state"] == "blocked"
        assert counts["pending"] == 1
        assert counts["leased"] == 1
        assert counts["blocked"] == 1
        assert counts["titles"] == 1


def test_build_tasks_leased_task_has_worker_and_lease_age():
    # queue-refinement: rows must show Worker/lease + a bounded lease age so the
    # UI can render "处理中" with something more useful than just the state name.
    with tempfile.TemporaryDirectory() as td:
        leases_dir = Path(td) / "leases"
        leases_dir.mkdir()
        now = 1_800_000_000.0
        claimed_at = now - 120  # claimed 2 minutes ago

        lease_file = bst.lease_path(leases_dir, "demo", 8)
        lease_file.write_text(f"lane0 pid=4242 2026-07-24T10:00:00+00:00\n", encoding="utf-8")
        os.utime(lease_file, (claimed_at, claimed_at))

        pending_raw = [{"slug": "demo", "ep": 8, "subtitle_status": "playable_pending_subtitle"}]
        tasks, _ = bst.build_tasks(pending_raw, leases_dir, {}, _canonical_fn, now)

        assert tasks[0]["state"] == "leased"
        assert tasks[0]["worker"] == "lane0"
        assert tasks[0]["lease_age_sec"] == 120
        assert tasks[0]["updated_at"] is not None


def test_build_tasks_pending_and_blocked_updated_at_from_state():
    # non-leased rows surface the last recorded attempt time as '更新时间'.
    with tempfile.TemporaryDirectory() as td:
        leases_dir = Path(td) / "leases"
        leases_dir.mkdir()
        now = 1_800_000_000.0
        state_data = {
            "demo#ep09": {"attempts": bst.MAX_ATTEMPTS, "last_error_at": "2026-07-24T09:00:00+00:00"},
        }
        pending_raw = [
            {"slug": "demo", "ep": 7, "subtitle_status": "playable_pending_subtitle"},
            {"slug": "demo", "ep": 9, "subtitle_status": "playable_pending_subtitle"},
        ]
        tasks, _ = bst.build_tasks(pending_raw, leases_dir, state_data, _canonical_fn, now)
        by_ep = {t["ep"]: t for t in tasks}
        assert by_ep[7]["state"] == "pending"
        assert by_ep[7]["updated_at"] is None  # never attempted -> no signal yet
        assert by_ep[9]["state"] == "blocked"
        assert by_ep[9]["updated_at"] == "2026-07-24T09:00:00+00:00"
        assert by_ep[7]["worker"] is None
        assert by_ep[7]["lease_age_sec"] is None


def test_default_canonical_fn_handles_missing_drive_source():
    # localize_drive.canonical_drive_ref() can legitimately return None when the
    # episodes table has no usable Drive source yet -- must degrade, not crash.
    class _FakeLD:
        @staticmethod
        def canonical_drive_ref(slug, ep):
            return None

    fn = bst._default_canonical_fn(_FakeLD)
    assert fn("demo", 1) == {"platform": "", "folder": "", "file": ""}


def test_build_tasks_dedup_across_two_sources_keeps_first():
    # test matrix #6: same (slug,ep) seen from two platform sources -> 1 task,
    # first-seen ("Narto-first" per upstream ordering) identity wins.
    with tempfile.TemporaryDirectory() as td:
        leases_dir = Path(td) / "leases"
        leases_dir.mkdir()
        now = 1_800_000_000.0
        pending_raw = [
            ("demo", 3, "playable_pending_subtitle"),
            ("demo", 3, "playable_pending_subtitle"),
        ]
        tasks, counts = bst.build_tasks(pending_raw, leases_dir, {}, _canonical_fn, now)
        assert len(tasks) == 1
        assert tasks[0]["canonical"]["platform"] == "narto"


def test_build_tasks_transition_after_publish():
    # #10 (queue side): publishing an episode removes it from the next snapshot.
    with tempfile.TemporaryDirectory() as td:
        leases_dir = Path(td) / "leases"
        leases_dir.mkdir()
        now = 1_800_000_000.0

        before = [
            {"slug": "demo", "ep": 5, "subtitle_status": "playable_pending_subtitle"},
            {"slug": "demo", "ep": 6, "subtitle_status": "playable_pending_subtitle"},
        ]
        tasks_before, _ = bst.build_tasks(before, leases_dir, {}, _canonical_fn, now)
        assert len(tasks_before) == 2

        # ep5 published -> pending_episodes() (runtime) no longer returns it
        after = [{"slug": "demo", "ep": 6, "subtitle_status": "playable_pending_subtitle"}]
        tasks_after, _ = bst.build_tasks(after, leases_dir, {}, _canonical_fn, now)
        assert len(tasks_after) == 1
        assert tasks_after[0]["ep"] == 6


def test_build_tasks_empty_pending_yields_empty_snapshot():
    with tempfile.TemporaryDirectory() as td:
        leases_dir = Path(td) / "leases"
        leases_dir.mkdir()
        tasks, counts = bst.build_tasks([], leases_dir, {}, _canonical_fn, 1_800_000_000.0)
        assert tasks == []
        assert counts["pending"] == 0 and counts["leased"] == 0 and counts["blocked"] == 0
        assert counts["titles"] == 0


def test_normalize_pending_accepts_tuples_and_dicts():
    normalized = bst.normalize_pending(
        [
            ("a", 1),
            ["b", 2, "playable_pending_subtitle"],
            {"slug": "c", "ep": 3},
        ]
    )
    assert normalized == [
        {"slug": "a", "ep": 1, "subtitle_status": "playable_pending_subtitle"},
        {"slug": "b", "ep": 2, "subtitle_status": "playable_pending_subtitle"},
        {"slug": "c", "ep": 3, "subtitle_status": "playable_pending_subtitle"},
    ]


# ---------------------------------------------------------------------------
# C. recent-complete snapshot (bounded log tail, queue-refinement "最近完成")
# ---------------------------------------------------------------------------

def _iso(dt: datetime) -> str:
    return dt.isoformat()


def test_parse_recent_complete_window_dedup_and_sort():
    with tempfile.TemporaryDirectory() as td:
        log_path = Path(td) / "localize-drive.log"
        now_dt = datetime(2026, 7, 24, 12, 0, 0, tzinfo=timezone.utc)
        now = now_dt.timestamp()

        lines = [
            # inside window, older
            f"{_iso(now_dt - timedelta(hours=2))} UPGRADED slug=demo ep=1 cues=40",
            # inside window, newer duplicate of (demo, 1) -> must win over the older line
            f"{_iso(now_dt - timedelta(hours=1))} UPGRADED slug=demo ep=1 cues=41",
            f"{_iso(now_dt - timedelta(minutes=5))} UPGRADED slug=other ep=2 cues=10",
            # outside the bounded window -> excluded
            f"{_iso(now_dt - timedelta(hours=48))} UPGRADED slug=stale ep=9 cues=5",
            # unrelated log line -> ignored
            f"{_iso(now_dt)} lane0 CLAIM demo#ep02",
        ]
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        items = bst.parse_recent_complete(log_path, now, window_sec=24 * 3600)

        keys = [(it["slug"], it["ep"]) for it in items]
        assert ("stale", 9) not in keys, "entries outside the bounded window must be excluded"
        assert keys.count(("demo", 1)) == 1, "duplicate (slug,ep) must collapse to the latest"
        by_key = {(it["slug"], it["ep"]): it for it in items}
        assert by_key[("demo", 1)]["cues"] == 41
        # newest-first ordering
        assert items[0]["slug"] == "other" and items[0]["ep"] == 2


def test_parse_recent_complete_caps_to_max_items():
    with tempfile.TemporaryDirectory() as td:
        log_path = Path(td) / "localize-drive.log"
        now_dt = datetime(2026, 7, 24, 12, 0, 0, tzinfo=timezone.utc)
        now = now_dt.timestamp()
        lines = [
            f"{_iso(now_dt - timedelta(minutes=i))} UPGRADED slug=demo ep={i} cues=10"
            for i in range(10)
        ]
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        items = bst.parse_recent_complete(log_path, now, window_sec=24 * 3600, max_items=3)
        assert len(items) == 3


def test_parse_recent_complete_missing_log_degrades_to_empty():
    items = bst.parse_recent_complete(Path("/nonexistent/localize-drive.log"), 1_800_000_000.0)
    assert items == []


def test_main_skips_gracefully_when_runtime_absent():
    # Required: adapter must not crash when VM runtime state (localize_drive,
    # /opt/opshub/state/drama/soft-queue) is absent, e.g. dev/CI without the VM.
    old = os.environ.get("DRAMA_SOFT_QUEUE_DIR")
    os.environ["DRAMA_SOFT_QUEUE_DIR"] = "/nonexistent/path/for/tests/soft-queue"
    try:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = bst.main()
        assert rc == 0
        assert "SKIP" in buf.getvalue()
    finally:
        if old is None:
            os.environ.pop("DRAMA_SOFT_QUEUE_DIR", None)
        else:
            os.environ["DRAMA_SOFT_QUEUE_DIR"] = old


TESTS = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]


def main() -> int:
    failures = []
    for fn in TESTS:
        try:
            fn()
            print(f"ok   {fn.__name__}")
        except AssertionError as e:
            failures.append(fn.__name__)
            print(f"FAIL {fn.__name__}: {e}")
    print(f"\n{len(TESTS) - len(failures)}/{len(TESTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
