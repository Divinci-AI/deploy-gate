"""Unit tests for deploy-gate parsing + coverage."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from deploy_gate import core as dg  # noqa: E402


class ParseTargetTests(unittest.TestCase):
    def test_cloud_run(self) -> None:
        self.assertEqual(
            dg.parse_target("./scripts/deploy-to-cloud-run.sh public-api staging"),
            "cloud-run:public-api:staging",
        )
        self.assertEqual(
            dg.parse_target(
                "with-host-heavy-lock -- ./scripts/deploy-to-cloud-run.sh public-api stage --rebuild-base"
            ),
            "cloud-run:public-api:staging",
        )

    def test_web_client(self) -> None:
        self.assertEqual(
            dg.parse_target("./scripts/deploy-web-client.sh stage"),
            "web-client:staging",
        )
        self.assertEqual(
            dg.parse_target("bash scripts/deploy-web-client.sh production"),
            "web-client:production",
        )

    def test_wrangler(self) -> None:
        self.assertEqual(
            dg.parse_target("wrangler deploy --env staging"),
            "wrangler:staging",
        )

    def test_non_deploy(self) -> None:
        self.assertIsNone(dg.parse_target("pnpm test"))
        self.assertFalse(dg.is_deploy_command("echo hello"))


class CoverageTests(unittest.TestCase):
    def test_equal_sha_empty_files_covers(self) -> None:
        bulletin = dg.BulletinRecord(
            target="web-client:staging",
            status="inflight",
            started_at=1.0,
            pid=1,
            git_sha="abc",
            dirty=False,
            files_touched=[],
        )
        with mock.patch.object(
            dg,
            "collect_git_state",
            return_value={
                "git_sha": "abc",
                "git_branch": "main",
                "dirty": False,
                "files_touched": [],
            },
        ), mock.patch.object(dg, "is_ancestor", return_value=True):
            self.assertTrue(dg.coverage_covers(bulletin))

    def test_dirty_never_covers(self) -> None:
        bulletin = dg.BulletinRecord(
            target="web-client:staging",
            status="inflight",
            started_at=1.0,
            pid=1,
            git_sha="abc",
            dirty=False,
            files_touched=["a.ts"],
        )
        with mock.patch.object(
            dg,
            "collect_git_state",
            return_value={
                "git_sha": "abc",
                "git_branch": "main",
                "dirty": True,
                "files_touched": ["a.ts"],
            },
        ):
            self.assertFalse(dg.coverage_covers(bulletin))

    def test_subset_files_covers(self) -> None:
        bulletin = dg.BulletinRecord(
            target="cloud-run:public-api:staging",
            status="inflight",
            started_at=1.0,
            pid=1,
            git_sha="aaa",
            dirty=False,
            files_touched=["a.ts", "b.ts", "c.ts"],
        )
        with mock.patch.object(
            dg,
            "collect_git_state",
            return_value={
                "git_sha": "bbb",
                "git_branch": "main",
                "dirty": False,
                "files_touched": ["a.ts", "b.ts"],
            },
        ), mock.patch.object(dg, "is_ancestor", return_value=True):
            self.assertTrue(dg.coverage_covers(bulletin))

    def test_extra_needed_file_not_covered(self) -> None:
        bulletin = dg.BulletinRecord(
            target="cloud-run:public-api:staging",
            status="inflight",
            started_at=1.0,
            pid=1,
            git_sha="aaa",
            dirty=False,
            files_touched=["a.ts"],
        )
        with mock.patch.object(
            dg,
            "collect_git_state",
            return_value={
                "git_sha": "bbb",
                "git_branch": "main",
                "dirty": False,
                "files_touched": ["a.ts", "other.ts"],
            },
        ), mock.patch.object(dg, "is_ancestor", return_value=True):
            self.assertFalse(dg.coverage_covers(bulletin))


class CheckFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        os.environ["DEPLOY_BULLETIN_DIR"] = self._tmpdir.name
        os.environ["DEPLOY_GATE"] = "1"

    def test_allow_when_no_active(self) -> None:
        result = dg.check_command("./scripts/deploy-web-client.sh stage")
        self.assertEqual(result.decision, "allow")
        self.assertEqual(result.target, "web-client:staging")

    def test_deny_when_inflight_not_covered(self) -> None:
        rec = dg.BulletinRecord(
            target="web-client:staging",
            status="inflight",
            started_at=1.0,
            pid=1,
            agent="claude",
            cmd="./scripts/deploy-web-client.sh stage",
            git_sha="aaa",
            dirty=False,
            files_touched=["old.ts"],
        )
        dg.write_active(rec)
        with mock.patch.object(dg, "coverage_covers", return_value=False), mock.patch.object(
            dg, "_pid_alive", return_value=True
        ):
            result = dg.check_command("./scripts/deploy-web-client.sh stage")
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.code, "DENY")
        self.assertIn("DEPLOY_GATE DENY", result.reason)

    def test_skip_when_covered(self) -> None:
        rec = dg.BulletinRecord(
            target="web-client:staging",
            status="inflight",
            started_at=1.0,
            pid=1,
            agent="cursor",
            cmd="./scripts/deploy-web-client.sh stage",
            git_sha="aaa",
            dirty=False,
            files_touched=["a.ts"],
        )
        dg.write_active(rec)
        with mock.patch.object(dg, "coverage_covers", return_value=True), mock.patch.object(
            dg, "_pid_alive", return_value=True
        ):
            result = dg.check_command("./scripts/deploy-web-client.sh stage")
        self.assertEqual(result.decision, "skip")
        self.assertEqual(result.code, "ALREADY_COVERED")

    def test_start_finish_roundtrip(self) -> None:
        with mock.patch.object(
            dg,
            "collect_git_state",
            return_value={
                "git_sha": "deadbeef",
                "git_branch": "main",
                "dirty": False,
                "files_touched": ["x.ts"],
            },
        ):
            started = dg.start_command(
                "./scripts/deploy-to-cloud-run.sh public-api staging"
            )
        self.assertEqual(started.status, "inflight")
        self.assertTrue(dg._active_path(started.target).exists())
        finished = dg.finish_command(target=started.target, status="success")
        self.assertIsNotNone(finished)
        assert finished is not None
        self.assertEqual(finished.status, "success")
        self.assertIsNone(dg.read_active(started.target))
        hist = Path(self._tmpdir.name) / "history.jsonl"
        self.assertTrue(hist.exists())
        row = json.loads(hist.read_text(encoding="utf-8").strip().splitlines()[-1])
        self.assertEqual(row["git_sha"], "deadbeef")

    def test_stale_pid_cleared(self) -> None:
        rec = dg.BulletinRecord(
            target="web-client:staging",
            status="inflight",
            started_at=1.0,
            pid=99999999,
            git_sha="aaa",
        )
        dg.write_active(rec)
        self.assertIsNone(dg.read_active("web-client:staging"))

    def test_eperm_pid_treated_alive(self) -> None:
        rec = dg.BulletinRecord(
            target="web-client:staging",
            status="inflight",
            started_at=1.0,
            pid=1,
            git_sha="aaa",
            dirty=False,
            files_touched=["old.ts"],
        )
        dg.write_active(rec)
        with mock.patch.object(
            os,
            "kill",
            side_effect=PermissionError("[Errno 1] Operation not permitted"),
        ):
            self.assertTrue(dg._pid_alive(1))
            self.assertIsNotNone(dg.read_active("web-client:staging"))


if __name__ == "__main__":
    unittest.main()
