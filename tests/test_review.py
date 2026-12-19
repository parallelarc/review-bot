"""Run the review pipeline with synthetic diffs and deterministic model responses."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from review_bot.projects import Failure, Policy
from review_bot.publication import notes
from review_bot.review import checks, codex, context, worker

BASE, FIRST, NEXT = "a" * 40, "b" * 40, "c" * 40
ISSUE = {
    "id": "",
    "status": "new",
    "priority": "P2",
    "title": "Missing guard",
    "file": "parse.py",
    "line": 2,
    "detail": "Empty input raises.",
}


class Inputs(unittest.TestCase):
    def test_snapshot_uses_base_rules_and_the_card_linked_to_changed_code(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = root / "files"
        (files / "cards").mkdir(parents=True)
        (files / "AGENTS.md").symlink_to("rules.md")
        (files / "rules.md").write_text("base rules")
        (files / "cards/guide.md").write_text("[parser](../parse.py)")
        project = Mock(id=7, policy=Policy("team/demo", 7, cards_dir="cards"))
        with patch.object(context, "DATA", root):
            repo = context.Snapshot(project)

        def tree():
            repo.git(f"--work-tree={files}", "add", "-A")
            return repo.git("write-tree").strip()

        base = tree()
        (files / "rules.md").write_text("proposed rules")
        (files / "parse.py").write_text("value = 1")
        head = tree()
        (files / "parse.py").write_text("unsaved")
        changed, _ = repo.changes(base, head)
        docs, _ = repo.context(base, head, changed)
        self.assertEqual(docs["base/AGENTS.md"], "base rules")
        self.assertIn("head/cards/guide.md", docs)
        self.assertEqual(docs["head/parse.py"], "value = 1")

    def test_model_is_read_only_and_receives_no_repository_tokens(self):
        def fake_codex(cmd, *, env, **kwargs):
            self.assertNotIn("GITHUB_TOKEN_7", env)
            self.assertNotIn("GITLAB_BOT_TOKEN_7", env)
            self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
            self.assertEqual(cmd[cmd.index("shell_tool") - 1], "--disable")
            Path(cmd[cmd.index("-o") + 1]).write_text('{"issues": [], "limits": ""}')

        with (
            patch.dict(os.environ, GITHUB_TOKEN_7="dummy", GITLAB_BOT_TOKEN_7="dummy"),
            patch.object(codex, "review_prompt", return_value="synthetic"),
            patch.object(codex.subprocess, "run", side_effect=fake_codex) as run,
        ):
            codex.run_codex({})
            run.assert_called_once()


class Review(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        policy = Policy(
            "team/demo", 7, auto_review=True, review_mrs="all", provider="github"
        )
        self.project = Mock(policy=policy, id=policy.key)
        self.project.versions.return_value = []
        self.snapshot = self.enterContext(patch.object(worker, "Snapshot"))
        self.snapshot.return_value.changes.return_value = (["parse.py"], "patch")
        self.snapshot.return_value.context.return_value = ({"AGENTS.md": "rules"}, [])
        self.model = self.enterContext(patch.object(worker, "run_codex"))

    def review(self, head, *issues, base=BASE):
        versions = self.project.versions.return_value
        versions.append(
            {"id": len(versions) + 1, "head_commit_sha": head, "base_commit_sha": base}
        )
        self.model.return_value = {"issues": list(issues), "limits": "mock"}
        path = self.root / f"{head}.md"
        worker.review(self.project, "1", head, path)
        return path

    def test_incremental_history_suppresses_duplicates_and_preserves_finding_id(self):
        self.review(FIRST, ISSUE)
        self.snapshot.assert_called_once_with(self.project, BASE, BASE, FIRST)
        fixed = dict(
            ISSUE, status="fixed", id="V1-1", detail="Empty input now returns."
        )
        path = self.review(NEXT, ISSUE, fixed)
        self.snapshot.assert_called_with(self.project, BASE, FIRST, NEXT)
        data = self.model.call_args.args[0]
        self.assertEqual(data["history"]["V1-1"]["title"], ISSUE["title"])
        self.assertEqual(data["context"]["AGENTS.md"], "rules")
        (finding,) = notes.Plan(self.project, 1, NEXT, path).items
        self.assertEqual(
            (finding.key, finding.kind, finding.detail),
            ("V1-1", "已修复", fixed["detail"]),
        )

    def test_changed_merge_base_forces_full_review_and_repeat_is_a_noop(self):
        self.review(FIRST)
        new_base = "d" * 40
        path = self.review(NEXT, base=new_base)
        self.snapshot.assert_called_with(self.project, new_base, new_base, NEXT)
        worker.review(self.project, "1", NEXT, path)
        self.assertEqual(self.model.call_count, 2)

    def test_push_during_checks_stops_model_call(self):
        def push(*args, **_kwargs):
            self.project.require_head.assert_called_once_with("1", FIRST)
            self.project.require_head.side_effect = Failure("superseded_head")
            return {"sha": FIRST, "status": "通过"}

        with (
            patch.object(checks, "verify", side_effect=push),
            self.assertRaisesRegex(Failure, "superseded_head"),
        ):
            self.review(FIRST)
        self.model.assert_not_called()
        self.assertFalse((self.root / f"{FIRST}.md").exists())

    def test_unavailable_environment_reports_static_review_without_leaking_reason(self):
        with (
            patch.object(checks, "image_for", side_effect=Failure("private-path")),
            patch.object(checks, "execute") as execute,
        ):
            proof = checks.run_checks(7, FIRST, None, {"commands": ["check"]}, None)
            execute.assert_not_called()
        with (
            patch.object(checks, "verify", return_value=proof),
            self.assertLogs("review", level="ERROR") as logs,
        ):
            path = self.review(FIRST)
        summary = notes.Plan(self.project, 1, FIRST, path).summary()
        self.assertIn("CHECKS_UNAVAILABLE", logs.output[0])
        self.assertIn("仅静态审查，未执行测试", summary)
        self.assertNotIn("private-path", summary)
        self.assertNotIn("reason", self.model.call_args.args[0]["verification"])

    def test_failed_fork_check_only_compares_the_trusted_base(self):
        self.review(FIRST)
        self.project.policy.fork_approvals["1"] = NEXT
        results = [{"sha": NEXT, "status": "失败"}, {"sha": BASE, "status": "通过"}]
        with patch.object(checks, "verify", side_effect=results) as verify:
            self.review(NEXT)
        self.assertEqual([call.args[2] for call in verify.call_args_list], [NEXT, BASE])
        evidence = self.model.call_args.args[0]["verification"]
        self.assertEqual(evidence["comparison"]["status"], "通过")

    def test_untrusted_lock_does_not_trigger_a_build(self):
        digest = "d" * 64
        directory = self.root / "trusted-deps" / "7" / digest
        directory.mkdir(parents=True)
        (directory / "uv.lock").write_text("changed")
        (directory / "manifest.json").write_text("{}")
        with (
            patch.object(checks, "CONFIG", self.root / "checks.toml"),
            patch.object(checks.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(Failure, "锁摘要不匹配"):
                checks.prepare_image(7, digest, "unused")
            run.assert_not_called()
