#!/usr/bin/env python3
"""detector-state moves while Paper 4h is running; the save must still land.

copy_hl rewrites the branch during the paper pass. A shallow fetch without
'+' rejects that update (non-fast-forward) and the paper save aborts.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent


def run(cmd, cwd, env=None, check=True):
    merged = os.environ.copy()
    merged.update(env or {})
    merged.setdefault("GIT_AUTHOR_NAME", "test")
    merged.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    merged.setdefault("GIT_COMMITTER_NAME", "test")
    merged.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    result = subprocess.run(cmd, cwd=cwd, env=merged, text=True, capture_output=True)
    if check and result.returncode != 0:
        raise AssertionError(
            f"{cmd} -> {result.returncode}\n{result.stdout}\n{result.stderr}"
        )
    return result


def commit_all(cwd, message):
    run(["git", "add", "-A"], cwd)
    run(["git", "commit", "-m", message], cwd)


def show(bare, path):
    tip = run(["git", "rev-parse", "refs/heads/detector-state"], bare).stdout.strip()
    data = subprocess.check_output(["git", "show", f"{tip}:{path}"], cwd=bare)
    return data


class DetectorStateRaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="state-race-"))
        self.bare = self.tmp / "origin.git"
        self.seed = self.tmp / "seed"
        self.work = self.tmp / "work"
        run(["git", "init", "--bare", "-b", "detector-state", str(self.bare)], self.tmp)
        run(["git", "init", "-b", "detector-state", str(self.seed)], self.tmp)
        (self.seed / "data").mkdir()
        (self.seed / "copy_hl").mkdir()
        (self.seed / "data" / "detector_state.json").write_text(
            json.dumps({"marks": [], "last_fire": {}, "wakes": {}}), encoding="utf-8"
        )
        (self.seed / "data" / "trend4h").mkdir()
        (self.seed / "data" / "trend4h" / "open.json").write_text(
            json.dumps({"positions": [], "last_run": "seed"}), encoding="utf-8"
        )
        (self.seed / "copy_hl" / "state.json").write_text(
            json.dumps({"version": 1, "marker": "copy-v1"}), encoding="utf-8"
        )
        commit_all(self.seed, "estado inicial")
        run(["git", "remote", "add", "origin", str(self.bare)], self.seed)
        run(["git", "push", "origin", "detector-state"], self.seed)
        run(["git", "clone", str(self.bare), str(self.work)], self.tmp)
        # Same ref restore_state.sh leaves behind before the paper pass.
        run(
            ["git", "fetch", "--no-tags", "--depth=1", "origin",
             "refs/heads/detector-state:refs/remotes/origin/detector-state"],
            self.work,
        )
        scripts = self.work / "scripts"
        scripts.mkdir()
        pkg = self.work / "seg_live"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        shutil.copy(REPO / "seg_live" / "state_io.py", pkg / "state_io.py")
        shutil.copy(REPO / "scripts" / "save_state.sh", scripts / "save_state.sh")
        shutil.copy(REPO / "scripts" / "copy_hl_save_state.sh", scripts / "copy_hl_save_state.sh")
        shutil.copy(REPO / "scripts" / "seg_live_save_state.sh", scripts / "seg_live_save_state.sh")
        (self.seed / "seg_live").mkdir()
        (self.seed / "seg_live" / "state.json").write_text(
            json.dumps({"version": 1, "marker": "seg-v1"}), encoding="utf-8"
        )
        (self.seed / "seg_guard").mkdir()
        (self.seed / "seg_guard" / "state.json").write_text(
            json.dumps({"version": 1, "marker": "guard-v1", "closes": []}), encoding="utf-8"
        )
        shutil.copy(REPO / "scripts" / "seg_guard_save_state.sh", scripts / "seg_guard_save_state.sh")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def advance_remote_copy_hl(self, marker):
        """Unrelated tip, as copy_hl or a rewritten paper commit would publish."""
        run(["git", "checkout", "--orphan", "rewrite"], self.seed)
        (self.seed / "copy_hl" / "state.json").write_text(
            json.dumps({"version": 1, "marker": marker}), encoding="utf-8"
        )
        commit_all(self.seed, f"avance {marker}")
        run(["git", "push", "--force", "origin", "HEAD:detector-state"], self.seed)

    def test_paper_save_keeps_copy_hl_after_remote_moves(self):
        self.advance_remote_copy_hl("copy-v2")
        (self.work / "data" / "detector_state.json").write_text(
            json.dumps({"marks": ["paper-pass"], "last_fire": {}, "wakes": {}}),
            encoding="utf-8",
        )
        (self.work / "data" / "trend4h").mkdir(parents=True, exist_ok=True)
        (self.work / "data" / "trend4h" / "open.json").write_text(
            json.dumps({"positions": [], "last_run": "paper-pass"}), encoding="utf-8"
        )
        result = run(
            ["bash", "scripts/save_state.sh"],
            self.work,
            env={"GITHUB_ACTIONS": "true"},
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Estado guardado en la rama detector-state", result.stdout)
        state = json.loads(show(self.bare, "data/detector_state.json"))
        self.assertEqual(state["marks"], ["paper-pass"])
        book = json.loads(show(self.bare, "data/trend4h/open.json"))
        self.assertEqual(book["last_run"], "paper-pass")
        copied = json.loads(show(self.bare, "copy_hl/state.json"))
        self.assertEqual(copied["marker"], "copy-v2")
        seg = json.loads(show(self.bare, "seg_live/state.json"))
        self.assertEqual(seg["marker"], "seg-v1")
        guard = json.loads(show(self.bare, "seg_guard/state.json"))
        self.assertEqual(guard["marker"], "guard-v1")

    def test_copy_hl_save_keeps_paper_after_paper_rewrites(self):
        self.test_paper_save_keeps_copy_hl_after_remote_moves()
        base = self.tmp / "copy_hl_state"
        base.mkdir()
        (base / "state.json").write_text(
            json.dumps({"version": 1, "marker": "copy-v3"}), encoding="utf-8"
        )
        result = run(
            ["bash", "scripts/copy_hl_save_state.sh"],
            self.work,
            env={"GITHUB_ACTIONS": "true", "COPY_HL_BASE": str(base)},
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("copy_hl guardado en detector-state", result.stdout)
        copied = json.loads(show(self.bare, "copy_hl/state.json"))
        self.assertEqual(copied["marker"], "copy-v3")
        book = json.loads(show(self.bare, "data/trend4h/open.json"))
        self.assertEqual(book["last_run"], "paper-pass")
        state = json.loads(show(self.bare, "data/detector_state.json"))
        self.assertEqual(state["marks"], ["paper-pass"])
        seg = json.loads(show(self.bare, "seg_live/state.json"))
        self.assertEqual(seg["marker"], "seg-v1")
        guard = json.loads(show(self.bare, "seg_guard/state.json"))
        self.assertEqual(guard["marker"], "guard-v1")

    def test_seg_live_save_keeps_paper_and_copy_hl(self):
        self.test_copy_hl_save_keeps_paper_after_paper_rewrites()
        base = self.tmp / "seg_state"
        base.mkdir()
        (base / "state.json").write_text(
            json.dumps({"version": 1, "marker": "seg-v2", "positions": []}),
            encoding="utf-8",
        )
        result = run(
            ["bash", "scripts/seg_live_save_state.sh"],
            self.work,
            env={"GITHUB_ACTIONS": "true", "SEG_LIVE_BASE": str(base)},
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("seg_live guardado en detector-state", result.stdout)
        seg = json.loads(show(self.bare, "seg_live/state.json"))
        self.assertEqual(seg["marker"], "seg-v2")
        copied = json.loads(show(self.bare, "copy_hl/state.json"))
        self.assertEqual(copied["marker"], "copy-v3")
        book = json.loads(show(self.bare, "data/trend4h/open.json"))
        self.assertEqual(book["last_run"], "paper-pass")
        guard = json.loads(show(self.bare, "seg_guard/state.json"))
        self.assertEqual(guard["marker"], "guard-v1")

    def test_seg_guard_save_keeps_the_other_books(self):
        self.test_seg_live_save_keeps_paper_and_copy_hl()
        base = self.tmp / "guard_state"
        base.mkdir()
        (base / "state.json").write_text(
            json.dumps({"marker": "guard-v2", "closes": [{"event_id": "e1"}]}),
            encoding="utf-8",
        )
        result = run(
            ["bash", "scripts/seg_guard_save_state.sh"],
            self.work,
            env={"GITHUB_ACTIONS": "true", "SEG_GUARD_BASE": str(base)},
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("seg_guard guardado en detector-state", result.stdout)
        guard = json.loads(show(self.bare, "seg_guard/state.json"))
        self.assertEqual(guard["marker"], "guard-v2")
        seg = json.loads(show(self.bare, "seg_live/state.json"))
        self.assertEqual(seg["marker"], "seg-v2")
        copied = json.loads(show(self.bare, "copy_hl/state.json"))
        self.assertEqual(copied["marker"], "copy-v3")


if __name__ == "__main__":
    unittest.main()
