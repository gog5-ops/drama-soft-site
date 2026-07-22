#!/usr/bin/env python3
"""Offline tests for publish_soft_to_drive.py.

These exercise the pure catalog logic and the CLI's dry-run / rollback paths.
The rclone/Drive upload path needs a live VM and is intentionally not covered
here (see the module docstring). No network, no rclone, no API key required.

Run:  python3 -m unittest tools.test_publish_soft_to_drive   (or via pytest)
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MOD_PATH = Path(__file__).with_name("publish_soft_to_drive.py")
_spec = importlib.util.spec_from_file_location("publish_soft_to_drive", MOD_PATH)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def _make_site(tmp: Path, video_rel: str, *, with_file: bool = True,
               extra: dict | None = None) -> Path:
    """Build a minimal site tree + catalog; return the catalog path."""
    site = tmp / "site"
    cat_dir = site / "titles" / "foo"
    cat_dir.mkdir(parents=True)
    if with_file and not mod.is_http(video_rel):
        vid = site / video_rel
        vid.parent.mkdir(parents=True, exist_ok=True)
        vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")  # tiny fake mp4
    batch = {"id": "EP01-EP10", "video": video_rel,
             "vtt": "titles/foo/EP01-EP10/x.zh-CN.vtt",
             "srt": "titles/foo/EP01-EP10/x.zh-CN.srt"}
    if extra:
        batch.update(extra)
    catalog = {"id": "foo", "title": "Foo", "batches": [batch]}
    cat_path = cat_dir / "catalog.json"
    cat_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    return cat_path


class PureLogic(unittest.TestCase):
    def test_is_http(self):
        self.assertTrue(mod.is_http("http://x"))
        self.assertTrue(mod.is_http("https://x"))
        self.assertTrue(mod.is_http("  HTTPS://x  "))
        self.assertFalse(mod.is_http("titles/foo/x.mp4"))
        self.assertFalse(mod.is_http(""))
        self.assertFalse(mod.is_http(None))

    def test_video_url_with_key(self):
        u = mod.video_url("FID123", "AIzaKEY")
        self.assertEqual(
            u, "https://www.googleapis.com/drive/v3/files/FID123?alt=media&key=AIzaKEY")

    def test_video_url_without_key(self):
        u = mod.video_url("FID123", "")
        self.assertEqual(u, "https://drive.google.com/uc?export=download&id=FID123")

    def test_redact_query_param_and_raw_key(self):
        url = "https://www.googleapis.com/drive/v3/files/F?alt=media&key=AIzaSECRET"
        r = mod.redact(url, "AIzaSECRET")
        self.assertNotIn("AIzaSECRET", r)
        self.assertIn("key=***", r)
        self.assertIn("alt=media", r)  # untouched

    def test_redact_access_token_and_bare_key(self):
        r = mod.redact("x?access_token=SEKRET", "SEKRET")
        self.assertNotIn("SEKRET", r)
        self.assertIn("access_token=***", r)
        # raw key embedded outside a query string is still scrubbed
        self.assertEqual(mod.redact("prefix-AIza999-suffix", "AIza999"),
                         "prefix-***-suffix")
        self.assertEqual(mod.redact("", "k"), "")

    def test_atomic_write_json_roundtrip_no_tmp(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "catalog.json"
            data = {"id": "foo", "n": "值"}  # non-ascii must be preserved
            mod.atomic_write_json(p, data)
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), data)
            self.assertTrue(p.read_text(encoding="utf-8").endswith("\n"))
            self.assertIn("值", p.read_text(encoding="utf-8"))  # ensure_ascii=False
            leftovers = [f for f in Path(d).iterdir() if f.name != "catalog.json"]
            self.assertEqual(leftovers, [], f"temp files left behind: {leftovers}")

    def test_rollback_catalog(self):
        cat = {"batches": [
            {"id": "A", "video": "https://drive/x", "video_local": "titles/a.mp4"},
            {"id": "B", "video": "titles/b.mp4"},               # no video_local
            {"id": "C", "video": "titles/c.mp4", "video_local": "titles/c.mp4"},  # already local
        ]}
        n = mod.rollback_catalog(cat)
        self.assertEqual(n, 1)
        self.assertEqual(cat["batches"][0]["video"], "titles/a.mp4")
        self.assertEqual(cat["batches"][1]["video"], "titles/b.mp4")
        # video_local kept for re-publish
        self.assertEqual(cat["batches"][0]["video_local"], "titles/a.mp4")
        # idempotent
        self.assertEqual(mod.rollback_catalog(cat), 0)


class PublishFunction(unittest.TestCase):
    def test_dry_run_no_change_and_no_network(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            rel = "titles/foo/EP01-EP10/x.mp4"
            cat_path = _make_site(tmp, rel)
            catalog = json.loads(cat_path.read_text(encoding="utf-8"))
            changed = mod.publish(catalog, tmp / "site", "foo", only_batch="",
                                  api_key="KEY", drive_dest="gdrive:x",
                                  force=False, dry_run=True)
            self.assertFalse(changed)
            self.assertEqual(catalog["batches"][0]["video"], rel)  # untouched

    def test_skip_already_http_without_force(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cat_path = _make_site(tmp, "https://drive.google.com/uc?id=x",
                                  with_file=False)
            catalog = json.loads(cat_path.read_text(encoding="utf-8"))
            changed = mod.publish(catalog, tmp / "site", "foo", only_batch="",
                                  api_key="KEY", drive_dest="gdrive:x",
                                  force=False, dry_run=False)
            self.assertFalse(changed)  # skipped, no rclone called

    def test_vtt_srt_left_untouched_on_dry_run(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cat_path = _make_site(tmp, "titles/foo/EP01-EP10/x.mp4")
            catalog = json.loads(cat_path.read_text(encoding="utf-8"))
            vtt0 = catalog["batches"][0]["vtt"]
            srt0 = catalog["batches"][0]["srt"]
            mod.publish(catalog, tmp / "site", "foo", only_batch="", api_key="",
                        drive_dest="gdrive:x", force=False, dry_run=True)
            self.assertEqual(catalog["batches"][0]["vtt"], vtt0)
            self.assertEqual(catalog["batches"][0]["srt"], srt0)


class Cli(unittest.TestCase):
    def _run(self, cat_path: Path, *extra: str):
        cmd = [sys.executable, str(MOD_PATH), "--catalog", str(cat_path), *extra]
        return subprocess.run(cmd, capture_output=True, text=True)

    def test_cli_dry_run_unchanged_and_no_secret(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cat_path = _make_site(tmp, "titles/foo/EP01-EP10/x.mp4")
            before = cat_path.read_bytes()
            r = self._run(cat_path, "--site-root", str(tmp / "site"),
                          "--api-key", "SUPERSECRETKEY", "--dry-run")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(cat_path.read_bytes(), before)  # byte-identical
            self.assertNotIn("SUPERSECRETKEY", r.stdout + r.stderr)  # no secret logs

    def test_cli_rollback_restores_video(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cat_path = _make_site(
                tmp, "https://www.googleapis.com/drive/v3/files/F?alt=media&key=K",
                with_file=False,
                extra={"video_local": "titles/foo/EP01-EP10/x.mp4",
                       "video_drive_id": "F"})
            r = self._run(cat_path, "--rollback")
            self.assertEqual(r.returncode, 0, r.stderr)
            cat = json.loads(cat_path.read_text(encoding="utf-8"))
            self.assertEqual(cat["batches"][0]["video"],
                             "titles/foo/EP01-EP10/x.mp4")
            # rollback needs neither --site-root nor --api-key
            self.assertNotIn("K", r.stdout.replace("EP01", ""))  # key not echoed

    def test_cli_rollback_dry_run_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cat_path = _make_site(
                tmp, "https://drive/x", with_file=False,
                extra={"video_local": "titles/foo/EP01-EP10/x.mp4"})
            before = cat_path.read_bytes()
            r = self._run(cat_path, "--rollback", "--dry-run")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(cat_path.read_bytes(), before)

    def test_cli_missing_catalog_returns_2(self):
        r = self._run(Path("/nonexistent/catalog.json"))
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
