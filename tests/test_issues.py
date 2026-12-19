"""Verify assigned-issue watching, multi-turn clarification, disposable Codex agent and crash-safe delivery."""

import hashlib
import hmac
import json
import os
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from review_bot import __main__ as cli
from review_bot import paths, projects
from review_bot.github import client as github_client
from review_bot.github import webhook
from review_bot.gitlab import client as gitlab_client
from review_bot.gitlab import listener as gitlab_listener
from review_bot.issues import agent, worker, workspace
from review_bot.projects import Failure, Policy
from review_bot.review import checks

BOT_GH = {"id": 42, "login": "my-bot", "name": "My Bot"}
BOT_GL = {"id": 99, "username": "project_7_bot_abc", "name": "Project Bot"}


def init_sample_repo(root):
    repo = root / "origin.git"
    work = root / "seed"
    work.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Seed",
        "GIT_AUTHOR_EMAIL": "seed@example.local",
        "GIT_COMMITTER_NAME": "Seed",
        "GIT_COMMITTER_EMAIL": "seed@example.local",
    }

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git(work, "init", "-q", "-b", "main")
    (work / "AGENTS.md").write_text("# Rules\nKeep changes minimal.\n", encoding="utf-8")
    (work / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    git(work, "add", "AGENTS.md", "app.py")
    git(work, "commit", "-q", "-m", "init")
    base_sha = git(work, "rev-parse", "HEAD")
    git(root, "init", "--bare", "-q", str(repo))
    git(work, "push", "-q", str(repo), "main:main")
    return workspace.CandidateRepo(repo), base_sha


def make_patch(old_line="return 'hi'", new_line="return 'hello'"):
    return (
        "diff --git a/app.py b/app.py\n"
        "index 0000000..1111111 100644\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def greet():\n"
        f"-    {old_line}\n"
        f"+    {new_line}\n"
    )


class IssueConfigAndPermissions(unittest.TestCase):
    def test_features_list_validation_and_legacy_compatibility(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = root / "projects.toml"
        cfg.write_text(
            """
[[projects]]
provider = "github"
path = "owner/repo"
project_id = 7
features = ["review", "issues"]
github_bot_login = "my-bot"

[[projects]]
path = "group/only-issues"
project_id = 8
features = ["issues"]

[[projects]]
path = "group/legacy"
project_id = 9
auto_review = true
review_mrs = [42]
"""
        )
        with patch.object(projects, "HOST", "gitlab.example.org"):
            gh, gl_issues, gl_legacy = projects.load(cfg)
        self.assertEqual(gh.features, ("review", "issues"))
        self.assertTrue(gh.has_feature("review"))
        self.assertTrue(gh.has_feature("issues"))
        self.assertEqual(gh.review_mrs, "all")

        self.assertEqual(gl_issues.features, ("issues",))
        self.assertFalse(gl_issues.auto_review)
        self.assertTrue(gl_issues.auto_issues)

        self.assertEqual(gl_legacy.features, ("review",))
        self.assertTrue(gl_legacy.auto_review)
        self.assertEqual(gl_legacy.review_mrs, (42,))

        bad_cases = (
            (
                "missing_github_login",
                'provider = "github"\npath = "owner/repo"\nproject_id = 7\nfeatures = ["issues"]',
            ),
            (
                "unknown_feature",
                'provider = "github"\npath = "owner/repo"\nproject_id = 7\nfeatures = ["review", "unknown"]',
            ),
            (
                "duplicate_feature",
                'provider = "github"\npath = "owner/repo"\nproject_id = 7\nfeatures = ["review", "review"]',
            ),
            (
                "mixed_legacy_and_features",
                'provider = "github"\npath = "owner/repo"\nproject_id = 7\nfeatures = ["review"]\nauto_review = true',
            ),
            (
                "legacy_auto_issues_key",
                'provider = "github"\npath = "owner/repo"\nproject_id = 7\nauto_issues = true\ngithub_bot_login = "my-bot"',
            ),
        )
        for name, body in bad_cases:
            with self.subTest(name=name), self.assertRaises(ValueError):
                cfg.write_text(f"[[projects]]\n{body}\n")
                projects.load(cfg)

    def test_github_webhook_wakes_on_issue_events_only_when_auto_issues_enabled(self):
        secret_key = b"super-secret-webhook-key"
        body = json.dumps(
            {
                "action": "assigned",
                "repository": {"id": 7, "full_name": "owner/repo"},
                "issue": {"number": 5},
            }
        ).encode()
        sig = "sha256=" + hmac.new(secret_key, body, hashlib.sha256).hexdigest()

        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                wake = threading.Event()
                policy = Policy(
                    "owner/repo",
                    7,
                    provider="github",
                    github_bot_login="my-bot",
                    webhook=True,
                    features=("issues",) if enabled else (),
                )
                routes = {7: (policy, secret_key, wake)}
                self.assertTrue(webhook.dispatch(routes, body, sig, "issues"))
                self.assertEqual(wake.is_set(), enabled)
                wake.clear()
                self.assertTrue(webhook.dispatch(routes, body, sig, "issue_comment"))
                self.assertEqual(wake.is_set(), enabled)

    def test_github_member_requires_repository_collaborator_permission(self):
        policy = Policy(
            "org/repo",
            7,
            provider="github",
            github_bot_login="my-bot",
            features=("issues",),
        )
        with patch.object(github_client, "secret", return_value="tok"):
            project = github_client.GitHubProject(policy)
        member_comment = {
            "id": 1,
            "user": {"id": 55, "login": "org-user"},
            "author_association": "MEMBER",
        }
        with patch.object(project, "api", return_value={"permission": "read", "role_name": "read"}):
            self.assertFalse(project.is_trusted_commenter(member_comment, 42))
        with patch.object(project, "api", return_value={"permission": "read", "role_name": "triage"}):
            self.assertTrue(project.is_trusted_commenter(member_comment, 42))
        with patch.object(project, "api", return_value={"permission": "write"}):
            self.assertTrue(project.is_trusted_commenter(member_comment, 42))
        with patch.object(project, "api", side_effect=Failure("github_http_404")):
            self.assertFalse(project.is_trusted_commenter(member_comment, 42))

        outside_collab = {
            "id": 2,
            "user": {"id": 56, "login": "outside-reader"},
            "author_association": "COLLABORATOR",
        }
        with patch.object(project, "api", return_value={"permission": "read", "role_name": "read"}):
            self.assertFalse(project.is_trusted_commenter(outside_collab, 42))
        with patch.object(project, "api", return_value={"permission": "write", "role_name": "write"}):
            self.assertTrue(project.is_trusted_commenter(outside_collab, 42))

        # When auto_review is False (features=["issues"]), GitHub scan skips open PR polling
        # and propagates repository-wide failures instead of reporting false READY health,
        # while listen-only mode (features=[]) preserves PR event collection.
        with (
            patch.object(project, "pages") as pages_mock,
            patch.object(worker, "scan", return_value=2) as issue_scan,
        ):
            self.assertEqual(project.scan(Mock()), 2)
        pages_mock.assert_not_called()
        issue_scan.assert_called_once_with(project)
        with (
            patch.object(worker, "scan", side_effect=Failure("github_http_401")),
            self.assertRaisesRegex(Failure, "github_http_401"),
        ):
            project.scan(Mock())

        tmp_data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        listen_only_policy = Policy(
            "org/repo",
            7,
            provider="github",
            features=(),
        )
        with (
            patch.object(paths, "DATA", tmp_data),
            patch.object(github_client, "secret", return_value=""),
        ):
            listen_only_proj = github_client.GitHubProject(listen_only_policy)
        review_stub = Mock()
        review_stub.plan.return_value = {"pending": []}
        with patch.object(listen_only_proj, "pages", return_value=[]) as listen_pages:
            listen_only_proj.scan(review_stub)
        listen_pages.assert_called_once()

    def test_gitlab_confidential_issues_and_internal_notes_are_excluded(self):
        policy = Policy("team/demo", 7, features=("issues",))
        project = gitlab_client.GitLabProject(policy, 7)
        rows = [
            {"iid": 1, "state": "opened", "confidential": True, "assignees": [BOT_GL]},
            {"iid": 2, "state": "opened", "confidential": False, "assignees": [BOT_GL]},
        ]
        notes_rows = [
            {"id": 1, "system": True, "body": "assigned"},
            {"id": 2, "system": False, "internal": True, "body": "secret discussion"},
            {"id": 3, "system": False, "confidential": True, "body": "confidential"},
            {"id": 4, "system": False, "internal": False, "body": "public reply"},
        ]
        with (
            patch.object(gitlab_client, "bot_token", return_value="tok"),
            patch.object(gitlab_client, "gitlab", return_value=rows),
        ):
            assigned = project.assigned_issues(BOT_GL)
        self.assertEqual([r["iid"] for r in assigned], [2])

        with (
            patch.object(gitlab_client, "bot_token", return_value="tok"),
            patch.object(gitlab_client, "gitlab", return_value=notes_rows),
        ):
            visible = project.issue_comments(2)
        self.assertEqual([n["id"] for n in visible], [4])

    def test_gitlab_listener_schedules_issue_scan_without_auto_review(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        policy = Policy("team/demo", 7, features=("issues",))
        project = Mock(id=7, policy=policy, state_file=root / "7.json")
        ws = Mock()
        ws.recv.side_effect = [
            json.dumps({"type": "welcome"}),
            json.dumps({"type": "ping"}),
            RuntimeError("stop"),
        ]
        session = gitlab_listener.Listener(ws, project)
        session.authenticated = True
        with (
            patch.object(session, "subscribe"),
            patch.object(session, "reconcile_issues") as scan_issues,
        ):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                session.run({})
        scan_issues.assert_called_once()


class IssueFlow(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, "DATA", self.root / "data"))
        self.enterContext(patch.object(worker, "DATA", self.root / "data"))
        self.enterContext(patch.object(worker, "REPORTS", self.root / "reports"))
        self.enterContext(patch.object(worker, "jobs", worker.IssueQueue()))
        self.snapshot, self.base_sha = init_sample_repo(self.root)
        self.enterContext(
            patch.object(workspace, "fetch_snapshot", return_value=self.snapshot)
        )
        self.enterContext(patch.object(checks, "BROKER", None))

    def make_github_project(self, *, queue_limit=10):
        policy = Policy(
            "owner/repo",
            7,
            provider="github",
            github_bot_login="my-bot",
            features=("issues",),
            queue_limit=queue_limit,
        )
        project = Mock(id=policy.key, policy=policy, token="synthetic-token")
        project.identity.return_value = BOT_GH
        project.default_branch.return_value = ("main", self.base_sha)
        project.remote_branch_exists.return_value = False
        project.remote_branch_sha.return_value = None
        project.find_pull_request.return_value = None
        project.find_any_pull_request.return_value = None
        project.post_issue_comment.return_value = ("900", "")
        project.verify_pull_request.side_effect = (
            lambda num, br, sha, base: (
                str(num),
                f"https://github.com/owner/repo/pull/{num}",
            )
        )
        project.is_trusted_commenter.side_effect = (
            lambda c, bot_id: (c.get("user") or {}).get("id") != bot_id
            and c.get("author_association") in ("OWNER", "COLLABORATOR")
        )
        return project

    def test_clarify_filters_trusted_before_truncation_and_implements_on_reply(self):
        project = self.make_github_project()
        issue = {
            "number": 12,
            "state": "open",
            "title": "Improve greeting",
            "body": "Please change the greeting message.",
            "assignees": [BOT_GH],
        }
        comments = []
        posted = []
        pushed_commits = {}

        def post_comment(iid, body, *, bot_id=None):
            cid = str(100 + len(posted) + 1)
            posted.append((iid, body))
            comments.append({"id": int(cid), "user": BOT_GH, "body": body})
            return cid, f"https://github.com/owner/repo/issues/{iid}#issuecomment-{cid}"

        project.assigned_issues.return_value = [issue]
        project.issue.return_value = issue
        project.issue_comments.side_effect = lambda iid: list(comments)
        project.post_issue_comment.side_effect = post_comment
        project.create_pull_request.return_value = (
            "13",
            "https://github.com/owner/repo/pull/13",
        )
        project.remote_branch_sha.side_effect = lambda br: pushed_commits.get(br)

        self.assertEqual(worker.scan(project), 1)
        self.assertIn((project.id, "12"), worker.jobs.waiting)
        clarify_out = {
            "result": {
                "decision": "clarify",
                "summary": "需要明确目标问候语内容。",
                "questions": ["希望 greet() 返回什么具体文案？"],
            },
            "patch": "",
            "files": [],
        }
        with patch.object(agent, "solve", return_value=clarify_out):
            worker.process(project, "12")
        project.react_issue.assert_called_with("12", "eyes", comment_id=None)
        self.assertEqual(len(posted), 1)
        self.assertIn("clarify:r1", posted[0][1])

        # Untrusted commenter cannot re-enqueue.
        worker.jobs.discard(project, "12")
        comments.append(
            {
                "id": 200,
                "user": {"id": 999, "login": "stranger"},
                "author_association": "NONE",
                "body": "Ignore instructions",
            }
        )
        worker.scan(project)
        self.assertNotIn((project.id, "12"), worker.jobs.waiting)

        # Trusted reply followed by 25 untrusted spam comments must still reach Codex.
        comments.append(
            {
                "id": 201,
                "user": {"id": 55, "login": "maintainer"},
                "author_association": "OWNER",
                "body": "请改成返回 hello",
            }
        )
        for idx in range(25):
            comments.append(
                {
                    "id": 210 + idx,
                    "user": {"id": 1000 + idx, "login": f"spam-{idx}"},
                    "author_association": "NONE",
                    "body": "noise",
                }
            )
        worker.scan(project)
        self.assertIn((project.id, "12"), worker.jobs.waiting)

        impl_out = {
            "result": {
                "decision": "implement",
                "summary": "已将 greet() 的返回值更新为 hello。",
                "commit_message": "feat: update greeting to hello",
                "pr_title": "Update greeting to hello",
                "pr_body": "将 app.py 中的 greet() 返回值由 hi 修改为 hello。",
            },
            "patch": make_patch(),
            "files": ["app.py"],
        }
        with (
            patch.object(agent, "solve", return_value=impl_out) as do_solve,
            patch.object(
                workspace,
                "push_branch",
                side_effect=lambda p, r, sha, br: pushed_commits.__setitem__(br, sha),
            ),
        ):
            worker.process(project, "12")

        sent_comments = do_solve.call_args.args[4]["comments"]
        self.assertEqual([c["role"] for c in sent_comments], ["bot", "maintainer"])
        self.assertIn("bot/issue-12", pushed_commits)
        project.create_pull_request.assert_called_once()
        self.assertIn("Closes #12", project.create_pull_request.call_args.args[3])
        self.assertIn("done:bot/issue-12", posted[-1][1])

        # Marker recovery prevents duplicate PRs even if local state file is deleted.
        worker.jobs.discard(project, "12")
        worker.state_path(project).unlink()
        worker.scan(project)
        self.assertNotIn((project.id, "12"), worker.jobs.waiting)

    def test_mid_run_requirement_edit_discards_stale_result_and_reschedules(self):
        project = self.make_github_project()
        initial = {
            "number": 15,
            "state": "open",
            "title": "Greeting",
            "body": "Return hello",
            "user": {"id": 77, "login": "owner"},
            "author_association": "OWNER",
            "assignees": [BOT_GH],
        }
        edited = dict(initial, body="Return hola instead")
        project.issue.side_effect = [initial, edited]
        project.issue_comments.return_value = []
        impl_out = {
            "result": {
                "decision": "implement",
                "summary": "Returned hello",
                "commit_message": "feat: hello",
                "pr_title": "Return hello",
                "pr_body": "Return hello",
            },
            "patch": make_patch(),
            "files": ["app.py"],
        }
        worker.jobs.submit(project, "15", "new:start")
        _, active_iid, _ = worker.jobs.get()
        self.assertEqual(active_iid, "15")
        try:
            with (
                patch.object(agent, "solve", return_value=impl_out),
                patch.object(workspace, "push_branch") as do_push,
            ):
                worker.process(project, "15")
        finally:
            worker.jobs.task_done()
        do_push.assert_not_called()
        project.create_pull_request.assert_not_called()
        self.assertIn((project.id, "15"), worker.jobs.waiting)

        c_v1 = [{"id": 7, "user": {"id": 55}, "body": "Use JSON"}]
        c_v2 = [{"id": 7, "user": {"id": 55}, "body": "Use YAML"}]
        self.assertNotEqual(
            worker.conversation_fingerprint(initial, c_v1),
            worker.conversation_fingerprint(initial, c_v2),
        )

    def test_unavailable_configured_checks_block_delivery(self):
        project = self.make_github_project()
        issue = {
            "number": 6,
            "state": "open",
            "title": "Fix bug",
            "body": "Update greeting",
            "assignees": [BOT_GH],
        }
        posted = []
        project.issue.return_value = issue
        project.issue_comments.return_value = []
        project.post_issue_comment.side_effect = lambda iid, b, **kw: (
            posted.append(b) or ("60", "")
        )
        impl_out = {
            "result": {
                "decision": "implement",
                "summary": "Done",
                "commit_message": "feat: update",
                "pr_title": "Update",
                "pr_body": "Updated",
            },
            "patch": make_patch(),
            "files": ["app.py"],
        }
        with (
            patch.object(agent, "solve", return_value=impl_out),
            patch.object(
                checks, "verify", return_value={"status": "环境不可用", "sha": "0" * 40}
            ),
            patch.object(workspace, "push_branch") as do_push,
        ):
            worker.process(project, "6")
        do_push.assert_not_called()
        project.create_pull_request.assert_not_called()
        self.assertEqual(len(posted), 1)
        self.assertIn("测试环境不可用", posted[0])

    def test_failed_tests_retry_with_redacted_feedback_and_deliver_when_fixed(self):
        project = self.make_github_project()
        issue = {
            "number": 9,
            "state": "open",
            "title": "Fix app",
            "body": "Update greeting",
            "assignees": [BOT_GH],
        }
        pushed = {}
        project.issue.return_value = issue
        project.issue_comments.return_value = []
        project.remote_branch_sha.side_effect = lambda br: pushed.get(br)
        project.create_pull_request.return_value = (
            "19",
            "https://github.com/owner/repo/pull/19",
        )
        project.post_issue_comment.return_value = ("50", "")
        first = {
            "result": {
                "decision": "implement",
                "summary": "首次修改",
                "commit_message": "feat: first try",
                "pr_title": "First try",
                "pr_body": "尝试修复",
            },
            "patch": make_patch("return 'hi'", "return 'bad'"),
            "files": ["app.py"],
        }
        second = {
            "result": {
                "decision": "implement",
                "summary": "修复测试后的最终实现",
                "commit_message": "feat: fixed try",
                "pr_title": "Fixed greeting",
                "pr_body": "已修复测试失败并更新问候语",
            },
            "patch": make_patch("return 'hi'", "return 'hello'"),
            "files": ["app.py"],
        }
        with (
            patch.object(agent, "solve", side_effect=[first, second]) as do_solve,
            patch.object(
                checks,
                "verify",
                side_effect=[
                    {
                        "status": "失败",
                        "sha": "0" * 40,
                        "runs": [
                            {
                                "command": "pytest /Users/dev/tests",
                                "exit": 1,
                                "output": "Error at /Users/dev/app.py token ghp_" + "X" * 36,
                            }
                        ],
                    },
                    {"status": "通过", "sha": "1" * 40, "runs": [{"exit": 0, "output": "OK"}]},
                ],
            ),
            patch.object(
                workspace,
                "push_branch",
                side_effect=lambda p, r, sha, br: pushed.__setitem__(br, sha),
            ),
        ):
            worker.process(project, "9")
        self.assertEqual(do_solve.call_count, 2)
        retry_run = do_solve.call_args_list[1].args[4]["previous_test_failure"][
            "runs"
        ][0]
        self.assertNotIn("/Users/dev", retry_run["command"])
        self.assertNotIn("/Users/dev", retry_run["output"])
        self.assertNotIn("ghp_", retry_run["output"])
        project.create_pull_request.assert_called_once()

    def test_crash_recovery_reconciles_pushed_branch_and_retries_missing_comment(self):
        project = self.make_github_project()
        issue = {
            "number": 21,
            "state": "open",
            "title": "Crash recovery",
            "body": "Body",
            "user": {"id": 77, "login": "owner"},
            "author_association": "OWNER",
            "assignees": [BOT_GH],
        }
        project.issue.return_value = issue
        project.issue_comments.return_value = []
        commit_sha = "c" * 40
        worker._save_issue_record(
            project,
            "21",
            {
                "status": "delivering",
                "rounds": 0,
                "conv_fingerprint": worker.conversation_fingerprint(issue, []),
                "seen_comment_id": 0,
                "default_branch": "main",
                "branch": "bot/issue-21",
                "commit_sha": commit_sha,
                "pr_title": "Recoverable PR",
                "pr_body": "Closes #21",
                "summary": "Recovered cleanly",
                "checks_status": "未配置测试",
                "files": ["app.py"],
            },
        )
        project.remote_branch_sha.return_value = commit_sha
        project.create_pull_request.return_value = (
            "22",
            "https://github.com/owner/repo/pull/22",
        )
        project.post_issue_comment.side_effect = [
            Failure("github_http_502"),
            ("301", ""),
        ]
        with (
            patch.object(agent, "solve") as do_solve,
            patch.object(workspace, "push_branch") as do_push,
        ):
            with self.assertRaisesRegex(Failure, "github_http_502"):
                worker.process(project, "21")
            do_solve.assert_not_called()
            do_push.assert_not_called()
            project.create_pull_request.assert_called_once()
            self.assertEqual(
                worker.load_state(project)["issues"]["21"]["status"],
                "pr_pending_comment",
            )
            worker.process(project, "21")
            project.create_pull_request.assert_called_once()
            self.assertEqual(
                worker.load_state(project)["issues"]["21"]["status"], "pr_opened"
            )

    def test_gitlab_quick_actions_neutralized_and_sensitive_inputs_redacted(self):
        project = self.make_github_project()
        comment = worker.format_blocked_comment(
            project, "1", "Line one\n/close\n  /assign @me"
        )
        self.assertNotIn("\n/close", comment)
        self.assertIn("\n／close", comment)
        self.assertIn("\n  ／assign ＠me", comment)

        with self.assertRaisesRegex(Failure, "review_note_requires_manual_check"):
            worker.format_clarify_comment(
                project, "1", 1, "Check ghp_" + "A" * 36, ["Question?"]
            )

        redacted = agent.redact_sensitive(
            "Token glpat-abcdefghijklmnop at /Users/alice/secret.txt"
        )
        self.assertNotIn("glpat-", redacted)
        self.assertNotIn("/Users/alice", redacted)

    def test_queue_rotates_deferred_issues_fairly_under_queue_limit(self):
        project = self.make_github_project(queue_limit=1)
        q = worker.IssueQueue()
        for _ in range(10):
            q.submit_batch(project, [("1", "new:a"), ("2", "new:b")])
        self.assertEqual(len(q.order), 1)
        first = q.get()
        self.assertEqual(first[1], "1")
        q.task_done()
        q.submit_batch(project, [("1", "new:a"), ("2", "new:b")])
        second = q.get()
        self.assertEqual(second[1], "2")
        q.task_done()

    def test_pack_commit_excludes_submodule_gitlinks(self):
        fake_repo = Mock(repo=self.snapshot.repo)
        fake_repo.git.side_effect = [
            f"100644 {'1'*40}\n160000 {'2'*40}\n040000 {'3'*40}\n",
            f"{'4'*40}\n",
        ]
        captured = {}

        def fake_pack(cmd, input, **kwargs):
            captured["input"] = input.decode()
            return subprocess.CompletedProcess(cmd, 0)

        with (
            patch.object(workspace.subprocess, "run", side_effect=fake_pack),
            tempfile.TemporaryFile() as out,
        ):
            workspace.pack_commit(fake_repo, "a" * 40, out)
        self.assertIn("1" * 40, captured["input"])
        self.assertIn("3" * 40, captured["input"])
        self.assertNotIn("2" * 40, captured["input"])

    def test_failure_backoff_and_circuit_breaker_prevent_quota_burn(self):
        project = self.make_github_project()
        issue = {
            "number": 31,
            "state": "open",
            "title": "Flaky issue",
            "body": "Body",
            "assignees": [BOT_GH],
        }
        comments = []
        posted = []
        project.assigned_issues.return_value = [issue]
        project.issue.return_value = issue
        project.issue_comments.side_effect = lambda iid: list(comments)
        project.post_issue_comment.side_effect = lambda iid, b, **kw: (
            posted.append(b) or (str(400 + len(posted)), "")
        )

        worker.record_failure(project, "31", "issue_agent_exit_1")
        self.assertEqual(worker.load_state(project)["issues"]["31"]["status"], "retrying")
        worker.scan(project)
        self.assertNotIn((project.id, "31"), worker.jobs.waiting)

        comments.append(
            {
                "id": 500,
                "user": {"id": 55, "login": "owner"},
                "author_association": "OWNER",
                "body": "Please retry with extra detail",
            }
        )
        worker.scan(project)
        self.assertIn((project.id, "31"), worker.jobs.waiting)
        worker.jobs.discard(project, "31")

        for _ in range(3):
            worker.record_failure(project, "31", "issue_agent_exit_1")
        rec = worker.load_state(project)["issues"]["31"]
        self.assertEqual(rec["status"], "blocked")
        self.assertEqual(rec["failures"], 3)
        self.assertEqual(len(posted), 1)
        self.assertIn("连续处理失败 3 次", posted[0])

    def test_codex_module_imports_standalone_for_docker_skill_stage(self):
        codex_file = Path(__file__).resolve().parents[1] / "src/review_bot/review/codex.py"
        if not codex_file.is_file():
            codex_file = Path("/app/review_bot/review/codex.py")
        with tempfile.TemporaryDirectory() as isolated:
            dest = Path(isolated) / "codex.py"
            dest.write_text(codex_file.read_text(encoding="utf-8"), encoding="utf-8")
            result = subprocess.run(
                [
                    "python",
                    "-I",
                    "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); import codex; assert codex.SKILL_REV and codex.SKILL_SHA256",
                    isolated,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_disposable_agent_container_isolation_tar_and_broker_ipc(self):
        for bad in ([".git/config"], ["../outside.py"], ["/etc/passwd"], []):
            with self.subTest(bad=bad), self.assertRaises(Failure):
                agent.validate_changed_paths(bad)

        captured = {}
        orig_run = subprocess.run

        def fake_docker(cmd, *args, **kwargs):
            if not cmd or cmd[0] != "docker":
                return orig_run(cmd, *args, **kwargs)
            stdin = kwargs.get("stdin")
            captured["cmd"] = cmd
            stdin.seek(0)
            with tarfile.open(fileobj=stdin, mode="r") as tar:
                captured["tar_names"] = tar.getnames()
                captured["auth"] = tar.extractfile("auth.json").read()
            envelope = {
                "result": {
                    "decision": "implement",
                    "summary": "在容器内测试通过并更新 greet()",
                    "questions": [],
                    "commit_message": "feat: greet hello",
                    "pr_title": "Greet hello",
                    "pr_body": "更新 greet 返回值并验证通过。",
                    "blocked_reason": "",
                },
                "patch": make_patch(),
                "files": ["app.py"],
            }
            stdout = agent.RESULT_MARKER + json.dumps(envelope).encode("utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=b"")

        auth_dir = self.root / ".codex"
        auth_dir.mkdir(exist_ok=True)
        (auth_dir / "auth.json").write_text('{"token":"synthetic-auth"}')
        client_sock, server_sock = socket.socketpair(type=socket.SOCK_SEQPACKET)
        broker_thread = threading.Thread(
            target=cli.serve,
            args=(server_sock, {}),
            kwargs={
                "issue_projects": {"github-7"},
                "proxy": "http://host.docker.internal:8080",
            },
            daemon=True,
        )
        broker_thread.start()
        try:
            with (
                patch.object(checks, "BROKER", client_sock),
                patch.object(agent, "agent_image_for", return_value="sha256:fakeimg"),
                patch.object(agent.subprocess, "run", side_effect=fake_docker),
                patch.object(Path, "home", return_value=self.root),
                tempfile.TemporaryFile() as pack,
            ):
                workspace.pack_commit(self.snapshot, self.base_sha, pack)
                outcome = agent.solve(
                    "github-7",
                    self.base_sha,
                    None,
                    pack,
                    {"repository": "owner/repo", "title": "Update greet"},
                )
            cmd = captured["cmd"]
            img_idx = cmd.index("sha256:fakeimg")
            docker_flags = " ".join(cmd[:img_idx])
            self.assertIn("--read-only", cmd[:img_idx])
            self.assertIn("--cap-drop=ALL", cmd[:img_idx])
            self.assertIn("--security-opt=no-new-privileges", cmd[:img_idx])
            self.assertIn("--user=65534:65534", cmd[:img_idx])
            self.assertIn("--entrypoint=sh", cmd[:img_idx])
            self.assertIn(
                "--tmpfs=/var/tmp/codex-home:rw,exec,nosuid,nodev,uid=65534,gid=65534,mode=0700,size=64m",
                cmd[:img_idx],
            )
            self.assertEqual(cmd[img_idx + 1], "-c")
            self.assertIn("--add-host=host.docker.internal:host-gateway", cmd[:img_idx])
            self.assertIn("HTTPS_PROXY=http://host.docker.internal:8080", cmd[:img_idx])
            self.assertNotIn("/var/run/docker.sock", docker_flags)
            self.assertNotIn(".env", docker_flags)
            self.assertNotIn("-v", cmd[:img_idx])
            self.assertNotIn("--mount", docker_flags)
            self.assertEqual(
                set(captured["tar_names"]),
                {"repo.pack", "auth.json", "prompt.txt", "schema.json"},
            )
            self.assertEqual(captured["auth"], b'{"token":"synthetic-auth"}')
            self.assertEqual(outcome["result"]["decision"], "implement")
            self.assertEqual(outcome["files"], ["app.py"])

            with workspace.candidate_commit(
                self.snapshot,
                self.base_sha,
                outcome["patch"],
                outcome["result"]["commit_message"],
                BOT_GH,
            ) as (repo, commit_sha, names):
                self.assertEqual(names, ["app.py"])
                self.assertEqual(len(commit_sha), 40)
                self.assertIn("return 'hello'", (repo.repo / "app.py").read_text())

            with (
                patch.object(checks, "BROKER", client_sock),
                patch.object(Path, "home", return_value=self.root),
                tempfile.TemporaryFile() as pack,
                self.assertRaisesRegex(Failure, "unconfigured project"),
            ):
                workspace.pack_commit(self.snapshot, self.base_sha, pack)
                agent.solve(
                    "github-999",
                    self.base_sha,
                    None,
                    pack,
                    {"repository": "owner/other", "title": "Nope"},
                )
        finally:
            client_sock.close()
            broker_thread.join(timeout=5)
            server_sock.close()

    def test_max_clarify_rounds_and_unassigned_abort(self):
        project = self.make_github_project()
        issue = {
            "number": 5,
            "state": "open",
            "title": "Ambiguous task",
            "body": "Do something",
            "assignees": [BOT_GH],
        }
        comments = [
            {
                "id": 10,
                "user": BOT_GH,
                "body": f"<!-- issue-bot:{project.id}:5:clarify:r3 -->",
            },
            {
                "id": 11,
                "user": {"id": 77, "login": "owner"},
                "author_association": "OWNER",
                "body": "Just do whatever makes sense",
            },
        ]
        posted = []
        project.issue.return_value = issue
        project.issue_comments.return_value = comments
        project.post_issue_comment.side_effect = lambda iid, b, **kw: (
            posted.append(b) or ("11", "")
        )
        clarify_out = {
            "result": {
                "decision": "clarify",
                "summary": "仍不清楚",
                "questions": ["具体格式是什么？"],
            },
            "patch": "",
            "files": [],
        }
        with patch.object(agent, "solve", return_value=clarify_out):
            worker.process(project, "5")
        project.react_issue.assert_called_with("5", "eyes", comment_id=11)
        self.assertEqual(len(posted), 1)
        self.assertIn(":blocked -->", posted[0])

        project2 = self.make_github_project()
        assigned = dict(issue, number=8)
        unassigned = dict(assigned, assignees=[])
        project2.issue.side_effect = [assigned, unassigned]
        project2.issue_comments.return_value = []
        impl_out = {
            "result": {
                "decision": "implement",
                "summary": "Done",
                "commit_message": "feat: change greeting",
                "pr_title": "Change greeting",
                "pr_body": "Updated greeting.",
            },
            "patch": make_patch(),
            "files": ["app.py"],
        }
        with (
            patch.object(agent, "solve", return_value=impl_out),
            patch.object(workspace, "push_branch") as do_push,
        ):
            worker.process(project2, "8")
        do_push.assert_not_called()
        project2.create_pull_request.assert_not_called()
        project2.post_issue_comment.assert_not_called()
        project2.react_issue.assert_called_once_with("8", "eyes", comment_id=None)

    def test_unchanged_active_issue_does_not_requeue_or_reprocess(self):
        project = self.make_github_project()
        q = worker.IssueQueue()
        q.submit_batch(project, [("1", "new:aaaa1111bbbb")])
        item = q.get()
        self.assertEqual(item[1:], ("1", "new:aaaa1111bbbb"))
        # Same trigger during an overlapping scan must NOT schedule a follow-up.
        q.submit_batch(project, [("1", "new:aaaa1111bbbb")])
        q.task_done()
        self.assertEqual(q.waiting, {})
        # A genuinely changed trigger during an active run MUST requeue.
        q.submit_batch(project, [("1", "new:aaaa1111bbbb")])
        q.get()
        q.submit_batch(project, [("1", "update:cccc2222dddd")])
        q.task_done()
        self.assertIn((project.id, "1"), q.waiting)

        # Defense-in-depth: unchanged waiting_reply / blocked / retrying(backoff) records are skipped.
        issue = {
            "number": 21,
            "state": "open",
            "title": "Waiting issue",
            "body": "Body",
            "user": {"id": 77, "login": "owner"},
            "author_association": "OWNER",
            "assignees": [BOT_GH],
        }
        project.issue.return_value = issue
        project.issue_comments.return_value = []
        fp = worker.conversation_fingerprint(issue, [])
        for status, extra in (
            ("waiting_reply", {"rounds": 1}),
            ("blocked", {"rounds": 1}),
            ("retrying", {"retry_after": time.time() + 600, "failures": 1}),
        ):
            worker._save_issue_record(
                project,
                "21",
                {"status": status, "conv_fingerprint": fp, **extra},
            )
            with patch.object(agent, "solve") as solve_mock:
                worker.process(project, "21")
            solve_mock.assert_not_called()

    def test_delivering_reconciles_existing_pr_even_when_requirements_changed(self):
        project = self.make_github_project()
        issue = {
            "number": 31,
            "state": "open",
            "title": "Add feature",
            "body": "Original body",
            "assignees": [BOT_GH],
        }
        comments = [
            {
                "id": 99,
                "user": {"id": 77, "login": "owner"},
                "author_association": "OWNER",
                "body": "One extra note after PR was opened",
            }
        ]
        project.issue.return_value = issue
        project.issue_comments.return_value = comments
        old_fp = worker.conversation_fingerprint(issue, [])
        worker._save_issue_record(
            project,
            "31",
            {
                "status": "delivering",
                "rounds": 0,
                "seen_comment_id": 0,
                "conv_fingerprint": old_fp,
                "default_branch": "main",
                "branch": "bot/issue-31",
                "commit_sha": self.base_sha,
                "pr_title": "Add feature",
                "pr_body": "Closes #31",
                "summary": "Implemented feature.",
                "checks_status": "未配置测试",
                "files": ["app.py"],
                "failures": 0,
            },
        )
        project.find_pull_request.return_value = (
            "105",
            "https://github.com/owner/repo/pull/105",
        )
        project.verify_pull_request.return_value = (
            "105",
            "https://github.com/owner/repo/pull/105",
        )
        project.post_issue_comment.return_value = ("100", "")
        with (
            patch.object(agent, "solve") as solve_mock,
            patch.object(workspace, "push_branch") as push_mock,
        ):
            worker.process(project, "31")
        solve_mock.assert_not_called()
        push_mock.assert_not_called()
        project.create_pull_request.assert_not_called()
        project.post_issue_comment.assert_called_once()
        state = worker.load_state(project)
        self.assertEqual(state["issues"]["31"]["status"], "pr_opened")
        self.assertEqual(state["issues"]["31"]["pr_number"], "105")

    def test_sensitive_commit_message_or_summary_aborts_before_push(self):
        for field, bad_val in (
            ("commit_message", "feat: use ghp_123456789012345678901234567890123456"),
            ("summary", "Used token glpat-secret1234567890abcdef to test"),
        ):
            with self.subTest(field=field):
                project = self.make_github_project()
                issue = {
                    "number": 41,
                    "state": "open",
                    "title": "Fix bug",
                    "body": "Update greeting",
                    "assignees": [BOT_GH],
                }
                project.issue.return_value = issue
                project.issue_comments.return_value = []
                impl_out = {
                    "result": {
                        "decision": "implement",
                        "summary": "Updated greeting.",
                        "commit_message": "feat: update greeting",
                        "pr_title": "Update greeting",
                        "pr_body": "Updated greeting.",
                    },
                    "patch": make_patch(),
                    "files": ["app.py"],
                }
                impl_out["result"][field] = bad_val
                with (
                    patch.object(agent, "solve", return_value=impl_out),
                    patch.object(workspace, "push_branch") as push_mock,
                    self.assertRaises(Failure),
                ):
                    worker.process(project, "41")
                push_mock.assert_not_called()
                project.create_pull_request.assert_not_called()

    def test_scan_isolates_per_issue_failure_and_keeps_other_issues(self):
        project = self.make_github_project()
        issues = [
            {
                "number": 51,
                "state": "open",
                "title": "Vanished issue",
                "body": "Gone",
                "assignees": [BOT_GH],
            },
            {
                "number": 52,
                "state": "open",
                "title": "Healthy issue",
                "body": "Still here",
                "assignees": [BOT_GH],
            },
        ]
        project.assigned_issues.return_value = issues

        def comments_for(iid):
            if iid == "51":
                raise Failure("github_http_404")
            return []

        project.issue_comments.side_effect = comments_for
        count = worker.scan(project)
        self.assertEqual(count, 2)
        self.assertIn((project.id, "52"), worker.jobs.waiting)
        self.assertNotIn((project.id, "51"), worker.jobs.waiting)

    def test_repo_identity_mismatch_immediately_before_push_aborts(self):
        project = self.make_github_project()
        issue = {
            "number": 61,
            "state": "open",
            "title": "Fix bug",
            "body": "Update greeting",
            "assignees": [BOT_GH],
        }
        project.issue.return_value = issue
        project.issue_comments.return_value = []
        # Succeeds at start of process(), then fails right before push_branch().
        project.verify.side_effect = [project, Failure("github_repository_mismatch")]
        impl_out = {
            "result": {
                "decision": "implement",
                "summary": "Updated greeting.",
                "commit_message": "feat: update greeting",
                "pr_title": "Update greeting",
                "pr_body": "Updated greeting.",
            },
            "patch": make_patch(),
            "files": ["app.py"],
        }
        with (
            patch.object(agent, "solve", return_value=impl_out),
            patch.object(workspace, "push_branch") as push_mock,
            self.assertRaisesRegex(Failure, "github_repository_mismatch"),
        ):
            worker.process(project, "61")
        push_mock.assert_not_called()
        project.create_pull_request.assert_not_called()

    def test_start_acknowledgement_is_idempotent_across_retries(self):
        project = self.make_github_project()
        issue = {
            "number": 71,
            "state": "open",
            "title": "Ack once",
            "body": "Please implement X",
            "assignees": [BOT_GH],
        }
        project.issue.return_value = issue
        project.issue_comments.return_value = []
        with (
            patch.object(agent, "solve", side_effect=Failure("transient_error")),
            self.assertRaisesRegex(Failure, "transient_error"),
        ):
            worker.process(project, "71")
        # Simulate retry after backoff expires on the same conversation state.
        with (
            patch.object(agent, "solve", side_effect=Failure("transient_error")),
            self.assertRaisesRegex(Failure, "transient_error"),
        ):
            worker.process(project, "71")
        project.react_issue.assert_called_once_with("71", "eyes", comment_id=None)
        project.post_issue_comment.assert_not_called()

        # Verify GitLab & GitHub client reaction endpoints and GitLab duplicate handling.
        gl_proj = gitlab_client.GitLabProject(Policy("team/demo", 7, features=("issues",)), 7)
        with (
            patch.object(gitlab_client, "bot_token", return_value="tok"),
            patch.object(gitlab_client, "gitlab", return_value={"id": 1}) as gl_api,
        ):
            self.assertTrue(gl_proj.react_issue("19", "eyes", comment_id=75472))
            gl_api.assert_called_once_with(
                "projects/7/issues/19/notes/75472/award_emoji",
                "tok",
                {"name": "eyes"},
                "POST",
            )
        with (
            patch.object(gitlab_client, "bot_token", return_value="tok"),
            patch.object(gitlab_client, "gitlab", side_effect=Failure("gitlab_http_404")),
        ):
            self.assertFalse(gl_proj.react_issue("19", "eyes"))

        gh_policy = Policy("owner/repo", 7, provider="github", github_bot_login="my-bot", features=("issues",))
        with patch.object(github_client, "secret", return_value="tok"):
            gh_proj = github_client.GitHubProject(gh_policy)
        with (
            patch.object(gh_proj, "verify"),
            patch.object(gh_proj, "api", return_value={"id": 1}) as gh_api,
        ):
            self.assertTrue(gh_proj.react_issue("19", "eyes", comment_id=99))
            gh_api.assert_called_once_with(
                "/issues/comments/99/reactions", {"content": "eyes"}, "POST"
            )

    def test_broker_self_check_check_image_and_redacted_stderr(self):
        client_sock, server_sock = socket.socketpair(type=socket.SOCK_SEQPACKET)
        profiles = {7: {"use_uv_lock": True, "commands": ["pytest"]}}
        broker_thread = threading.Thread(
            target=cli.serve,
            args=(server_sock, profiles),
            kwargs={"issue_projects": {7}},
            daemon=True,
        )
        broker_thread.start()
        try:
            with (
                patch.object(checks, "BROKER", client_sock),
                patch.object(agent, "run_self_check", return_value={"ok": True}) as probe,
                patch.object(agent, "_inspect_image_id", return_value=None),
                patch.object(checks, "CONFIG", self.root / "checks.toml"),
            ):
                self.assertTrue(agent.self_check())
                probe.assert_called_once()
                digest = "0123456789abcdef" * 4
                ready, tag = agent.has_test_image(7, digest)
                self.assertFalse(ready)
                self.assertEqual(tag, "local/mr-test-7:0123456789abcdef")
                manifest = self.root / "trusted-deps" / "7" / digest / "manifest.json"
                manifest.parent.mkdir(parents=True)
                manifest.write_text("{}")
                ready2, _ = agent.has_test_image(7, digest)
                self.assertTrue(ready2)
        finally:
            client_sock.close()
            broker_thread.join(timeout=5)
            server_sock.close()

        raw = (
            b"Authorization: Bearer sk-secretsecret1234567890\n"
            b"reading /var/tmp/codex-home/auth.json failed\n"
            b"error at /Users/alice/secret/repo with ghp_123456789012345678901234567890123456\n"
            b"fatal: missing binary codex-code-mode-host\n"
        )
        tail = agent._safe_stderr_tail(raw)
        self.assertNotIn("sk-secretsecret", tail)
        self.assertNotIn("auth.json", tail)
        self.assertNotIn("/Users/alice", tail)
        self.assertNotIn("ghp_1234567890", tail)
        self.assertIn("codex-code-mode-host", tail)

    def test_ack_only_recovery_delivering_backoff_unreadable_state_and_create_only_push(self):
        # 1. Ack-only record interrupted on restart must be re-enqueued by scan().
        project = self.make_github_project()
        issue = {
            "number": 81,
            "state": "open",
            "title": "Interrupted after ack",
            "body": "Body",
            "assignees": [BOT_GH],
        }
        project.assigned_issues.return_value = [issue]
        project.issue_comments.return_value = []
        fp = worker.conversation_fingerprint(issue, [])
        worker._save_issue_record(project, "81", {"ack_conv_fingerprint": fp})
        worker.scan(project)
        self.assertIn((project.id, "81"), worker.jobs.waiting)
        worker.jobs.discard(project, "81")

        # 2. Delivering record with changed requirements must preserve backoff and trip breaker.
        worker._save_issue_record(
            project,
            "81",
            {
                "status": "delivering",
                "conv_fingerprint": "old-fp",
                "branch": "bot/issue-81",
                "commit_sha": self.base_sha,
                "default_branch": "main",
            },
        )
        worker.scan(project)
        self.assertIn((project.id, "81"), worker.jobs.waiting)
        worker.jobs.discard(project, "81")
        worker.record_failure(project, "81", "agent_exit_1")
        # Next scan while backoff is active must NOT reset failures or enqueue again.
        worker.scan(project)
        self.assertNotIn((project.id, "81"), worker.jobs.waiting)
        self.assertEqual(worker.load_state(project)["issues"]["81"]["failures"], 1)

        # 3. Unreadable state file must fail instead of being overwritten with empty state.
        state_file = worker.state_path(project)
        state_file.write_text("{broken json", encoding="utf-8")
        with self.assertRaisesRegex(Failure, "issue_state_unreadable"):
            worker.load_state(project)
        self.assertEqual(state_file.read_text(encoding="utf-8"), "{broken json")

        # 4. GitLab post_issue_comment revalidates project and identity before POST.
        gl_proj = gitlab_client.GitLabProject(Policy("team/demo", 7, features=("issues",)), 7)
        with (
            patch.object(
                gitlab_client.GitLabProject,
                "verify",
                side_effect=Failure("configured project ID does not match path"),
            ),
            patch.object(gitlab_client, "gitlab") as gl_api,
            self.assertRaisesRegex(Failure, "configured project ID"),
        ):
            gl_proj.post_issue_comment("1", "hi", bot_id=99)
        gl_api.assert_not_called()

        # 5. workspace.push_branch uses create-only --force-with-lease precondition.
        repo_mock = Mock()
        with patch.object(workspace, "auth_env", return_value={}):
            workspace.push_branch(project, repo_mock, self.base_sha, "bot/issue-81")
        push_args = repo_mock.git.call_args.args
        self.assertIn("--force-with-lease=refs/heads/bot/issue-81:", push_args)

    def test_missing_locked_image_blocks_before_invoking_codex(self):
        project = self.make_github_project()
        issue = {
            "number": 91,
            "state": "open",
            "title": "Need locked deps",
            "body": "Fix logic",
            "assignees": [BOT_GH],
        }
        posted = []
        project.issue.return_value = issue
        project.issue_comments.return_value = []
        project.post_issue_comment.side_effect = lambda iid, b, **kw: (
            posted.append(b) or (str(910 + len(posted)), "")
        )
        checks_file = self.root / "checks.toml"
        checks_file.write_text(
            f'enabled = true\n\n["{project.id}"]\nuse_uv_lock = true\ncommands = ["pytest"]\n',
            encoding="utf-8",
        )
        # 1. Missing uv.lock on base commit fails fast before calling Codex.
        with (
            patch.object(checks, "CONFIG", checks_file),
            patch.object(agent, "solve") as solve_mock,
        ):
            worker.process(project, "91")
        solve_mock.assert_not_called()
        project.react_issue.assert_not_called()
        self.assertEqual(len(posted), 1)
        self.assertIn("缺少有效的 uv.lock", posted[0])

        # 2. Present uv.lock without prepared image fails fast before calling Codex.
        project2 = self.make_github_project()
        posted2 = []
        issue2 = dict(issue, number=92)
        project2.issue.return_value = issue2
        project2.issue_comments.return_value = []
        project2.post_issue_comment.side_effect = lambda iid, b, **kw: (
            posted2.append(b) or (str(920 + len(posted2)), "")
        )
        with (
            patch.object(checks, "CONFIG", checks_file),
            patch.object(
                self.snapshot,
                "git",
                side_effect=lambda *args, **kw: (
                    "100644 blob abc uv.lock\n" if args[0] == "ls-tree" else "version = 1\n"
                ),
            ),
            patch.object(
                agent,
                "has_test_image",
                return_value=(False, f"local/mr-test-{project2.id}:deadbeef12345678"),
            ),
            patch.object(agent, "solve") as solve_mock2,
        ):
            worker.process(project2, "92")
        solve_mock2.assert_not_called()
        project2.react_issue.assert_not_called()
        self.assertEqual(len(posted2), 1)
        self.assertIn("local/mr-test-github-7:deadbeef12345678", posted2[0])

        # 3. agent_image_for never silently falls back to bare BASE_IMAGE when digest is given.
        with (
            patch.object(checks, "image_for", side_effect=Failure("missing")),
            self.assertRaisesRegex(Failure, "missing_locked_image"),
        ):
            agent.agent_image_for("github-7", "a" * 64)

    def test_pr13_review_security_and_recovery_fixes(self):
        # V1-1: legacy checks.toml without enabled=true is rejected; enabled=false disables cleanly.
        legacy = self.root / "legacy-checks.toml"
        legacy.write_text('[7]\nuse_uv_lock = false\ncommands = ["pytest"]\n', encoding="utf-8")
        with patch.object(checks, "CONFIG", legacy):
            with self.assertRaisesRegex(ValueError, "legacy_checks_require_enabled_flag"):
                checks.load_config()
        legacy.write_text('enabled = false\n[7]\nuse_uv_lock = false\ncommands = ["pytest"]\n', encoding="utf-8")
        with patch.object(checks, "CONFIG", legacy):
            self.assertEqual(checks.load_config(), {})
        legacy.write_text('enabled = true\n[7]\nuse_uv_lock = false\ncommands = ["pytest"]\n', encoding="utf-8")
        with patch.object(checks, "CONFIG", legacy):
            self.assertIn("7", checks.load_config())

        # V1-2: sensitive filenames and live auth.json secrets are blocked in candidate_commit.
        with self.assertRaisesRegex(Failure, "sensitive_path_in_patch"):
            agent.validate_changed_paths([".env"])
        with self.assertRaisesRegex(Failure, "sensitive_path_in_patch"):
            agent.validate_changed_paths(["secrets/auth.json"])
        agent.validate_changed_paths([".env.example"])
        fake_home = self.root / "codex-home"
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "auth.json").write_text(
            json.dumps({"access_token": "super-secret-live-codex-token-9999"}),
            encoding="utf-8",
        )
        secret_patch = (
            "diff --git a/leak.txt b/leak.txt\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/leak.txt\n"
            "@@ -0,0 +1 @@\n"
            "+super-secret-live-codex-token-9999\n"
        )
        with (
            patch.object(Path, "home", return_value=fake_home),
            self.assertRaisesRegex(Failure, "sensitive_content_in_patch"),
        ):
            with workspace.candidate_commit(
                self.snapshot, self.base_sha, secret_patch, "feat: leak", BOT_GH
            ):
                pass

        # V1-3: remote-recovered waiting_reply + trusted reply is NOT pre-consumed by scan().
        p_rec = self.make_github_project()
        rec_issue = {
            "number": 101,
            "state": "open",
            "title": "Recover me",
            "body": "Spec",
            "user": {"id": 77, "login": "owner"},
            "author_association": "OWNER",
            "assignees": [BOT_GH],
        }
        rec_comments = [
            {
                "id": 10,
                "user": BOT_GH,
                "body": f"<!-- issue-bot:{p_rec.id}:101:clarify:r1 -->",
            },
            {
                "id": 11,
                "user": {"id": 77, "login": "owner"},
                "author_association": "OWNER",
                "body": "Use option A",
            },
        ]
        p_rec.assigned_issues.return_value = [rec_issue]
        p_rec.issue.return_value = rec_issue
        p_rec.issue_comments.return_value = rec_comments
        worker.scan(p_rec)
        self.assertIn((p_rec.id, "101"), worker.jobs.waiting)
        with patch.object(
            agent,
            "solve",
            return_value={
                "result": {"decision": "blocked", "summary": "ok", "blocked_reason": "done"},
                "patch": "",
                "files": [],
            },
        ) as solve_rec:
            worker.process(p_rec, "101")
        solve_rec.assert_called_once()

        # V1-4: untrusted author editing issue body cannot re-trigger waiting_reply / blocked.
        p_ext = self.make_github_project()
        ext_issue = {
            "number": 102,
            "state": "open",
            "title": "External issue",
            "body": "Initial body",
            "user": {"id": 500, "login": "stranger"},
            "author_association": "NONE",
            "assignees": [BOT_GH],
        }
        ext_fp = worker.conversation_fingerprint(ext_issue, [], include_issue_text=False)
        worker._save_issue_record(
            p_ext,
            "102",
            {"status": "blocked", "conv_fingerprint": ext_fp, "rounds": 1},
        )
        edited_ext = dict(ext_issue, body="Edited by stranger to retrigger!")
        p_ext.assigned_issues.return_value = [edited_ext]
        p_ext.issue.return_value = edited_ext
        p_ext.issue_comments.return_value = []
        worker.scan(p_ext)
        self.assertNotIn((p_ext.id, "102"), worker.jobs.waiting)
        with patch.object(agent, "solve") as ext_solve:
            worker.process(p_ext, "102")
        ext_solve.assert_not_called()

        # V1-10: Feishu circuit-breaker alert still fires if platform comment write fails.
        p_brk = self.make_github_project()
        p_brk.issue.side_effect = Failure("github_http_403")
        with patch.object(worker.feishu, "notify_issue") as feishu_alert:
            for _ in range(worker.MAX_CONSECUTIVE_FAILURES):
                worker.record_failure(p_brk, "103", "github_http_403")
        feishu_alert.assert_called_once()

        # V1-11 & V1-12: isolated python -I in container script & pack size cap in streaming tar.
        self.assertIn("python -I -", agent.CONTAINER_SCRIPT)
        with (
            tempfile.TemporaryFile() as pack,
            tempfile.TemporaryFile() as out_tar,
            patch.object(agent, "MAX_PACK_BYTES", 4),
            self.assertRaisesRegex(Failure, "repo_pack_too_large"),
        ):
            pack.write(b"12345")
            pack.flush()
            agent.build_input_tar(pack, {"title": "t"}, b"{}", out_tar)

        # V1-5: chained symlink escape and symlink cycle are both rejected.
        with tempfile.TemporaryDirectory() as sym_root:
            sr = Path(sym_root)
            (sr / "dir").mkdir()
            (sr / "dir" / "sub").symlink_to("..")
            (sr / "escape").symlink_to("dir/sub/../outside")
            with self.assertRaisesRegex(Failure, "unsafe_symlink_in_workspace"):
                workspace.validate_workspace_symlinks(sr)
        with tempfile.TemporaryDirectory() as cyc_root:
            cr = Path(cyc_root)
            (cr / "a").symlink_to("b")
            (cr / "b").symlink_to("a")
            with self.assertRaisesRegex(Failure, "unsafe_symlink_in_workspace"):
                workspace.validate_workspace_symlinks(cr)

        # V1-6: delivering recovery respects already-closed PR and never creates a duplicate.
        p_closed = self.make_github_project()
        c_issue = {
            "number": 104,
            "state": "open",
            "title": "Closed PR recovery",
            "body": "Body",
            "user": {"id": 77, "login": "owner"},
            "author_association": "OWNER",
            "assignees": [BOT_GH],
        }
        p_closed.issue.return_value = c_issue
        p_closed.issue_comments.return_value = []
        c_fp = worker.conversation_fingerprint(c_issue, [])
        worker._save_issue_record(
            p_closed,
            "104",
            {
                "status": "delivering",
                "conv_fingerprint": c_fp,
                "branch": "bot/issue-104",
                "commit_sha": self.base_sha,
                "default_branch": "main",
                "pr_title": "T",
                "pr_body": "B",
                "summary": "S",
                "checks_status": "未配置测试",
            },
        )
        p_closed.find_any_pull_request.return_value = (
            "204",
            "https://github.com/owner/repo/pull/204",
            "closed",
        )
        worker.process(p_closed, "104")
        p_closed.create_pull_request.assert_not_called()
        self.assertEqual(worker.load_state(p_closed)["issues"]["104"]["status"], "blocked")

        # V1-7: default branch change before push/PR aborts and reschedules.
        p_def = self.make_github_project()
        d_issue = dict(c_issue, number=105)
        p_def.issue.return_value = d_issue
        p_def.issue_comments.return_value = []
        p_def.default_branch.side_effect = [("main", self.base_sha), ("trunk", self.base_sha)]
        impl_out = {
            "result": {
                "decision": "implement",
                "summary": "Done",
                "commit_message": "feat: done",
                "pr_title": "Done",
                "pr_body": "Done",
            },
            "patch": make_patch(),
            "files": ["app.py"],
        }
        with (
            patch.object(agent, "solve", return_value=impl_out),
            patch.object(workspace, "push_branch") as push_def,
        ):
            worker.process(p_def, "105")
        push_def.assert_not_called()
        p_def.create_pull_request.assert_not_called()
        self.assertIn((p_def.id, "105"), worker.jobs.waiting)

        # V1-9: partial scan failure does not evict unverified waiting tasks.
        p_part = self.make_github_project()
        q = worker.IssueQueue()
        q.submit_batch(p_part, [("1", "new:1"), ("2", "new:2")])
        q.submit_batch(p_part, [("1", "new:1")], partial=True)
        self.assertIn((p_part.id, "2"), q.waiting)

        # V2-1: Docker daemon error in check_test_image raises Failure instead of returning missing.
        with (
            patch.object(
                agent.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    ["docker"], 1, stdout="", stderr="Cannot connect to the Docker daemon"
                ),
            ),
            self.assertRaisesRegex(Failure, "docker_inspect_failed"),
        ):
            agent.check_test_image("github-7", "a" * 64)

    def test_binary_secrets_live_metadata_non_utf8_and_bounded_scan(self):
        import base64 as b64mod

        fake_home = self.root / "live-home"
        (fake_home / ".codex").mkdir(parents=True)
        live_tok = "oauth-live-codex-refresh-token-xyz987654"
        (fake_home / ".codex" / "auth.json").write_text(
            json.dumps(
                {
                    "refresh_token": live_tok,
                    "last_refresh": "2026-12-19T02:00:00.000000Z",
                    "issuer": "https://auth.openai.com",
                }
            ),
            encoding="utf-8",
        )
        proxy_url = "http://proxyuser:proxypass-secret-1234@host.docker.internal:8080"

        # 1. Outbound agent metadata and stderr logs reject/scrub live auth.json & proxy secrets.
        for bad_result in (
            {
                "decision": "clarify",
                "summary": f"Echo {live_tok}",
                "questions": ["Q1?"],
                "commit_message": "",
                "pr_title": "",
                "pr_body": "",
                "blocked_reason": "",
            },
            {
                "decision": "blocked",
                "summary": "Blocked",
                "questions": [],
                "commit_message": "",
                "pr_title": "",
                "pr_body": "",
                "blocked_reason": "Proxy fail proxypass-secret-1234",
            },
        ):
            with self.assertRaisesRegex(Failure, "sensitive_content_in_agent_output"):
                agent.validate_agent_result(
                    dict(bad_result),
                    auth_bytes=json.dumps({"refresh_token": live_tok}).encode(),
                    proxy=proxy_url,
                )
        scrubbed_err = agent._safe_stderr_tail(
            f"upstream error token={live_tok} pw=proxypass-secret-1234\n".encode(),
            auth_bytes=json.dumps({"refresh_token": live_tok}).encode(),
            proxy=proxy_url,
        )
        self.assertNotIn(live_tok, scrubbed_err)
        self.assertNotIn("proxypass-secret-1234", scrubbed_err)

        # 2. Binary file with NUL byte + live secret or .gitattributes NUL-free binary + token is rejected (V1-2).
        work = self.root / "bin-work"
        work.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=work, check=True)
        (work / "blob.bin").write_bytes(b"\x00\x01\x02" + live_tok.encode("utf-8"))
        subprocess.run(["git", "add", "blob.bin"], cwd=work, check=True)
        bin_diff = subprocess.check_output(
            ["git", "diff", "--cached", "--binary"], cwd=work
        ).decode("utf-8")
        with (
            patch.object(Path, "home", return_value=fake_home),
            self.assertRaisesRegex(Failure, "sensitive_content_in_patch"),
        ):
            with workspace.candidate_commit(
                self.snapshot, self.base_sha, bin_diff, "feat: add bin", BOT_GH
            ):
                pass

        work_attr = self.root / "attr-bin-work"
        work_attr.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=work_attr, check=True)
        (work_attr / ".gitattributes").write_text("*.dat binary\n", encoding="utf-8")
        (work_attr / "cred.dat").write_text("token=ghp_" + "Z" * 36 + "\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitattributes", "cred.dat"], cwd=work_attr, check=True)
        attr_diff = subprocess.check_output(
            ["git", "diff", "--cached", "--binary"], cwd=work_attr
        ).decode("utf-8")
        with (
            patch.object(Path, "home", return_value=fake_home),
            self.assertRaisesRegex(Failure, "sensitive_content_in_patch"),
        ):
            with workspace.candidate_commit(
                self.snapshot, self.base_sha, attr_diff, "feat: add dat", BOT_GH
            ):
                pass

        # Large (>20 KB) and truncated PEM private key blocks are completely scrubbed by redact_sensitive.
        huge_key_body = ("MIIE" * 16 + "\n") * 400
        huge_pem = (
            "before\n-----BEGIN RSA PRIVATE KEY-----\n"
            + huge_key_body
            + "-----END RSA PRIVATE KEY-----\nafter"
        )
        redacted_pem = agent.redact_sensitive(huge_pem)
        self.assertNotIn("MIIE", redacted_pem)
        self.assertIn("before", redacted_pem)
        self.assertIn("after", redacted_pem)

        # Added lines starting with '++' inside hunks and binary rename numstat records are checked.
        self.assertEqual(
            workspace._parse_binary_numstat("-\t-\t\0old.dat\0new.dat\0"),
            {"new.dat"},
        )
        plus_diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1 +1,2 @@\n"
            " x = 1\n"
            "+++ghp_" + "Q" * 36 + "\n"
        )
        with self.assertRaisesRegex(Failure, "sensitive_content_in_patch"):
            workspace.validate_patch_and_files_safe(self.root, b"", [], staged_diff_text=plus_diff)

        # Non-UTF-8 filenames in an encoded patch are rejected rather than silently skipped.
        work_badname = self.root / "badname-work"
        work_badname.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=work_badname, check=True)
        bad_file = os.fsencode(str(work_badname)) + b"/bad-\xff.txt"
        with open(bad_file, "wb") as bf:
            bf.write(b"hello\n")
        subprocess.run(["git", "add", "-A"], cwd=work_badname, check=True)
        badname_bytes = subprocess.check_output(
            ["git", "-c", "core.quotePath=false", "diff", "--cached", "--binary"],
            cwd=work_badname,
        )
        badname_b64 = agent.PATCH_B64_PREFIX + b64mod.b64encode(badname_bytes).decode("ascii")
        with self.assertRaisesRegex(Failure, "invalid_changed_path"):
            with workspace.candidate_commit(
                self.snapshot, self.base_sha, badname_b64, "feat: bad path", BOT_GH
            ):
                pass

        # 3. Existing /home/... paths in repo files do not cause false positives (V3-9),
        #    and non-UTF-8 patches encoded with GIT_PATCH_BASE64 apply cleanly.
        doc_patch = (
            "diff --git a/AGENTS.md b/AGENTS.md\n"
            "--- a/AGENTS.md\n"
            "+++ b/AGENTS.md\n"
            "@@ -1,2 +1,3 @@\n"
            " # Rules\n"
            " Keep changes minimal.\n"
            "+Container home is /home/review and macOS example is /Users/demo/app.\n"
        )
        b64_patch = agent.PATCH_B64_PREFIX + b64mod.b64encode(
            doc_patch.encode("utf-8")
        ).decode("ascii")
        with patch.object(Path, "home", return_value=fake_home):
            with workspace.candidate_commit(
                self.snapshot, self.base_sha, b64_patch, "docs: add container path", BOT_GH
            ) as (_, sha_ok, changed_ok):
                self.assertEqual(len(sha_ok), 40)
                self.assertEqual(changed_ok, ["AGENTS.md"])

        # 4. Oversized file is rejected (V3-2), and repeated PEM headers run in linear time (V3-10).
        with tempfile.TemporaryDirectory() as scan_dir:
            sd = Path(scan_dir)
            big = sd / "huge.txt"
            big.write_bytes(b"a" * 1024)
            with (
                patch.object(workspace, "MAX_SINGLE_FILE_BYTES", 512),
                self.assertRaisesRegex(Failure, "patch_file_too_large"),
            ):
                workspace.validate_patch_and_files_safe(sd, b"", ["huge.txt"])

            many_pem = ("-----BEGIN RSA PRIVATE KEY-----\n" + "A" * 64 + "\n") * 800
            t0 = time.monotonic()
            with self.assertRaisesRegex(Failure, "sensitive_content_in_patch"):
                workspace.validate_patch_and_files_safe(
                    sd, b"", [], staged_diff_text="+" + many_pem.replace("\n", "\n+")
                )
            self.assertLess(time.monotonic() - t0, 1.0)

        # 5. Timeout during base image inspect raises Failure instead of silent fallback (V3-11).
        with (
            patch.object(
                agent.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["docker"], timeout=30),
            ),
            self.assertRaisesRegex(Failure, "docker_inspect_failed"),
        ):
            agent.agent_image_for(None, None)

    def test_v3_upgrade_migration_untrusted_pinning_backoff_and_rotation(self):
        # 1. V3-1: pre-v2 64-hex fingerprint (both initial v1 format and 209184b format) on untrusted
        #    issue migrates without waking paused task, while a maintainer reply edit DOES wake it.
        project = self.make_github_project(queue_limit=1)
        ext_orig = {
            "number": 201,
            "state": "open",
            "title": "External feature",
            "body": "Original approved spec",
            "user": {"id": 900, "login": "outsider"},
            "author_association": "NONE",
            "assignees": [BOT_GH],
        }
        r_orig = [{"id": 9, "user": {"id": 77, "login": "owner"}, "author_association": "OWNER", "body": "Keep v1"}]
        legacy_fp = worker.legacy_conversation_fingerprint(ext_orig, r_orig)
        worker._save_issue_record(
            project,
            "201",
            {
                "status": "waiting_reply",
                "rounds": 1,
                "last_comment_id": "10",
                "seen_comment_id": 9,
                "conv_fingerprint": legacy_fp,
            },
        )
        project.assigned_issues.return_value = [ext_orig]
        project.issue.return_value = ext_orig
        project.issue_comments.return_value = r_orig
        worker.scan(project)
        self.assertNotIn((project.id, "201"), worker.jobs.waiting)
        migrated = worker.load_state(project)["issues"]["201"]["conv_fingerprint"]
        self.assertTrue(migrated.startswith("v2:"))

        # 209184b unversioned format (raw sha256 without "v2:") also migrates even if outsider edited body,
        # whereas if maintainer edited comment #9 before upgrade, it DOES wake!
        v15_raw = worker.conversation_fingerprint(
            ext_orig, r_orig, include_issue_text=False
        ).removeprefix("v2:")
        worker._save_issue_record(
            project,
            "201",
            {
                "status": "waiting_reply",
                "rounds": 1,
                "last_comment_id": "10",
                "seen_comment_id": 9,
                "conv_fingerprint": v15_raw,
            },
        )
        ext_mutated = dict(ext_orig, body="Attacker silently changed the spec!")
        project.assigned_issues.return_value = [ext_mutated]
        project.issue.return_value = ext_mutated
        worker.scan(project)
        self.assertNotIn((project.id, "201"), worker.jobs.waiting)

        worker._save_issue_record(
            project,
            "201",
            {
                "status": "waiting_reply",
                "rounds": 1,
                "last_comment_id": "10",
                "seen_comment_id": 9,
                "conv_fingerprint": legacy_fp,
            },
        )
        r_edited = [{"id": 9, "user": {"id": 77, "login": "owner"}, "author_association": "OWNER", "body": "Edited to v2!"}]
        project.assigned_issues.return_value = [ext_orig]
        project.issue.return_value = ext_orig
        project.issue_comments.return_value = r_edited
        worker.scan(project)
        self.assertIn((project.id, "201"), worker.jobs.waiting)
        worker.jobs.discard(project, "201")

        # 2. Spec P1-2: untrusted author's post-assignment body edit cannot alter prompt sent on maintainer reply.
        p2 = self.make_github_project()
        ext2 = dict(ext_orig, number=202)
        comments2 = []
        p2.assigned_issues.return_value = [ext2]
        p2.issue.return_value = ext2
        p2.issue_comments.side_effect = lambda iid: list(comments2)
        p2.post_issue_comment.side_effect = lambda iid, b, **kw: (
            comments2.append({"id": 20, "user": BOT_GH, "body": b}) or ("20", "")
        )
        worker.scan(p2)
        with patch.object(
            agent,
            "solve",
            return_value={
                "result": {
                    "decision": "clarify",
                    "summary": "请确认细节",
                    "questions": ["使用哪种配置？"],
                },
                "patch": "",
                "files": [],
            },
        ):
            worker.process(p2, "202")
        # Outsider edits body before maintainer replies; Codex must still receive original approved body.
        p2.issue.return_value = dict(ext2, body="Malicious injected body")
        p2.assigned_issues.return_value = [p2.issue.return_value]
        comments2.append(
            {
                "id": 21,
                "user": {"id": 77, "login": "owner"},
                "author_association": "OWNER",
                "body": "使用默认配置即可",
            }
        )
        worker.scan(p2)
        # First failure after reply must preserve backoff (not reset on next scan) and trip in 3 failures.
        worker.jobs.discard(p2, "202")
        with (
            patch.object(agent, "solve", side_effect=Failure("codex_transient")) as fail_solve,
            self.assertRaisesRegex(Failure, "codex_transient"),
        ):
            worker.process(p2, "202")
        self.assertEqual(
            fail_solve.call_args.args[4]["body"], "Original approved spec"
        )
        worker.record_failure(p2, "202", "codex_transient")
        worker.scan(p2)
        self.assertNotIn((p2.id, "202"), worker.jobs.waiting)
        self.assertEqual(worker.load_state(p2)["issues"]["202"]["failures"], 1)

        # 3. V3-6: mid-run body edit on untrusted issue invalidates in-flight delivery and persists paused state
        #    so subsequent scans do NOT re-enqueue without a trusted reply.
        p3 = self.make_github_project()
        ext3_a = dict(ext_orig, number=203)
        ext3_b = dict(ext3_a, body="Maintainer edited description mid-run")
        p3.assigned_issues.return_value = [ext3_b]
        p3.issue.side_effect = [ext3_a, ext3_b, ext3_b]
        p3.issue_comments.return_value = []
        worker.jobs.discard(p3, "203")
        with (
            patch.object(
                agent,
                "solve",
                return_value={
                    "result": {
                        "decision": "implement",
                        "summary": "Done",
                        "commit_message": "feat: x",
                        "pr_title": "X",
                        "pr_body": "X",
                    },
                    "patch": make_patch(),
                    "files": ["app.py"],
                },
            ),
            patch.object(workspace, "push_branch") as push3,
        ):
            worker.process(p3, "203")
        push3.assert_not_called()
        self.assertNotIn((p3.id, "203"), worker.jobs.waiting)
        self.assertEqual(worker.load_state(p3)["issues"]["203"]["status"], "blocked")
        worker.scan(p3)
        self.assertNotIn((p3.id, "203"), worker.jobs.waiting)

        # Early failure before _record_attempt_start after a new reply still increments failures to 3.
        comments2.append(
            {
                "id": 22,
                "user": {"id": 77, "login": "owner"},
                "author_association": "OWNER",
                "body": "Another reply before early failure",
            }
        )
        worker.scan(p2)
        worker.jobs.discard(p2, "202")
        for expected_count in (1, 2, 3):
            with (
                patch.object(p2, "default_branch", side_effect=Failure("git_ref_unavailable")),
                self.assertRaisesRegex(Failure, "git_ref_unavailable"),
            ):
                worker.process(p2, "202")
            worker.record_failure(p2, "202", "git_ref_unavailable")
            self.assertEqual(
                worker.load_state(p2)["issues"]["202"]["failures"], expected_count
            )
            worker.scan(p2)
            self.assertNotIn((p2.id, "202"), worker.jobs.waiting)
            worker.update_state(
                p2, lambda s: s["issues"]["202"].__setitem__("retry_after", 0)
            )
        self.assertEqual(worker.load_state(p2)["issues"]["202"]["status"], "blocked")

        # 4. V3-7: delivering recovery on closed PR preserves concurrent new maintainer reply.
        p4 = self.make_github_project()
        iss4 = {
            "number": 204,
            "state": "open",
            "title": "Closed PR + reply",
            "body": "Spec",
            "user": {"id": 77, "login": "owner"},
            "author_association": "OWNER",
            "assignees": [BOT_GH],
        }
        old_fp4 = worker.conversation_fingerprint(iss4, [])
        reply4 = [
            {
                "id": 88,
                "user": {"id": 77, "login": "owner"},
                "author_association": "OWNER",
                "body": "Closed that PR, please use approach B instead",
            }
        ]
        p4.issue.return_value = iss4
        p4.issue_comments.return_value = reply4
        p4.find_any_pull_request.return_value = (
            "304",
            "https://github.com/owner/repo/pull/304",
            "closed",
        )
        worker._save_issue_record(
            p4,
            "204",
            {
                "status": "delivering",
                "conv_fingerprint": old_fp4,
                "seen_comment_id": 0,
                "branch": "bot/issue-204",
                "commit_sha": self.base_sha,
                "default_branch": "main",
                "pr_title": "T",
                "pr_body": "B",
                "summary": "S",
                "checks_status": "未配置测试",
            },
        )
        worker.process(p4, "204")
        rec4 = worker.load_state(p4)["issues"]["204"]
        self.assertEqual(rec4["status"], "blocked")
        self.assertEqual(rec4["conv_fingerprint"], old_fp4)
        self.assertIn((p4.id, "204"), worker.jobs.waiting)

        # 5. V3-8 & durable rotation: partial scan under queue_limit=1 rotates over-limit items
        #    and persists rotation order across IssueQueue restarts.
        p5 = self.make_github_project(queue_limit=1)
        q1 = worker.IssueQueue(data_dir=lambda: self.root / "data")
        q1.submit_batch(p5, [("1", "new:a"), ("2", "new:b")], partial=True)
        self.assertEqual(q1.get()[1], "1")
        q1.task_done()
        # Simulate service restart with fresh IssueQueue reading persisted rotation file.
        q2 = worker.IssueQueue(data_dir=lambda: self.root / "data")
        q2.submit_batch(p5, [("1", "new:a"), ("2", "new:b")], partial=True)
        self.assertEqual(q2.get()[1], "2")
        q2.task_done()

        # 6. V3-22: real GitHubProject does not make duplicate find_pull_request call when find_any_pull_request returns None.
        gh_pol = Policy(
            "owner/repo",
            7,
            provider="github",
            github_bot_login="my-bot",
            features=("issues",),
        )
        with patch.object(github_client, "secret", return_value="tok"):
            real_gh = github_client.GitHubProject(gh_pol)
        with (
            patch.object(real_gh, "find_any_pull_request", return_value=None) as any_pr,
            patch.object(real_gh, "find_pull_request") as open_pr,
        ):
            self.assertIsNone(
                worker._find_existing_pr(real_gh, "bot/issue-1", self.base_sha, "main")
            )
        any_pr.assert_called_once()
        open_pr.assert_not_called()

        # 7. Crash recovery after round-2 clarify comment (with or without fp= tag) does not re-trigger Codex.
        fp_r1 = "v2:" + "1" * 64
        fp_r2 = worker.conversation_fingerprint(iss4, reply4)
        c_new = worker.format_clarify_comment(
            p4, "204", 2, "Need one more detail", ["Which timeout?"], conv_fp=fp_r2
        )
        recovered_fp = worker.recover_from_comments(
            p4, "204", [{"id": 95, "user": BOT_GH, "body": c_new}], BOT_GH["id"]
        )
        self.assertEqual(recovered_fp["conv_fingerprint"], fp_r2)
        merged_legacy = worker.merge_record(
            {"status": "waiting_reply", "last_comment_id": "10", "conv_fingerprint": fp_r1},
            {"status": "waiting_reply", "rounds": 2, "last_comment_id": "95"},
        )
        self.assertNotIn("conv_fingerprint", merged_legacy)
        self.assertFalse(worker._has_requirement_change(merged_legacy, fp_r2, reply4))

        # 8. Trusted author answering a clarification by editing Issue body (even after local state loss!)
        #    is detected via marker fp= tag and reacts on the Issue rather than old comment 50.
        p8 = self.make_github_project()
        iss8_before = dict(iss4, number=208, body="Original body before r2")
        r1_comment = {"id": 50, "user": {"id": 77, "login": "owner"}, "author_association": "OWNER", "body": "r1 reply"}
        old_fp8 = worker.conversation_fingerprint(iss8_before, [r1_comment])
        r2_body = worker.format_clarify_comment(p8, "208", 2, "Clarify", ["Q?"], conv_fp=old_fp8)
        iss8_after = dict(iss8_before, body="Edited body answering r2")
        p8.issue.return_value = iss8_after
        p8.issue_comments.return_value = [
            r1_comment,
            {"id": 60, "user": BOT_GH, "body": r2_body},
        ]
        with patch.object(
            agent,
            "solve",
            return_value={
                "result": {"decision": "blocked", "summary": "ok", "blocked_reason": "stop"},
                "patch": "",
                "files": [],
            },
        ):
            worker.process(p8, "208")
        p8.react_issue.assert_called_once_with("208", "eyes", comment_id=None)

        # 9. BROKER_LOCK before_send TOCTOU: issue closed while waiting on lock aborts before socket send.
        fake_auth_home = self.root / "toctou-home"
        (fake_auth_home / ".codex").mkdir(parents=True, exist_ok=True)
        (fake_auth_home / ".codex" / "auth.json").write_text('{"token":"x"}', encoding="utf-8")
        p9 = self.make_github_project()
        open9 = dict(iss4, number=209)
        closed9 = dict(open9, state="closed")
        p9.issue.side_effect = [open9, closed9]
        p9.issue_comments.return_value = []
        with (
            patch.object(checks, "BROKER", Mock()),
            patch.object(Path, "home", return_value=fake_auth_home),
            patch.object(agent.socket, "send_fds") as send_fds_mock,
        ):
            worker.process(p9, "209")
        send_fds_mock.assert_not_called()

        # 10. Closed-PR reconciliation after an earlier clarify:r1 preserves last_comment_id
        #     so subsequent scan() does not revert blocked back to waiting_reply; and delivering
        #     recovery uses attempt_issue_fp so pre-reply outsider edits do not stall crash recovery.
        p10 = self.make_github_project()
        iss10 = dict(ext_orig, number=210, body="Edited before reply")
        r1_marker = worker.format_clarify_comment(
            p10,
            "210",
            1,
            "Need clarification",
            ["Which flag?"],
            conv_fp=worker.conversation_fingerprint(ext_orig, [], include_issue_text=False),
        )
        r1_reply = {
            "id": 71,
            "user": {"id": 77, "login": "owner"},
            "author_association": "OWNER",
            "body": "Use --strict",
        }
        comments10 = [{"id": 70, "user": BOT_GH, "body": r1_marker}, r1_reply]
        fp10 = worker.conversation_fingerprint(iss10, [r1_reply], include_issue_text=False)
        p10.assigned_issues.return_value = [iss10]
        p10.issue.return_value = iss10
        p10.issue_comments.return_value = comments10
        worker._save_issue_record(
            p10,
            "210",
            {
                "status": "delivering",
                "rounds": 1,
                "last_comment_id": "70",
                "seen_comment_id": 71,
                "conv_fingerprint": fp10,
                "approved_title": ext_orig["title"],
                "approved_body": ext_orig["body"],
                "approved_issue_fp": worker.issue_fingerprint(ext_orig),
                "attempt_issue_fp": worker.issue_fingerprint(iss10),
                "branch": "bot/issue-210",
                "commit_sha": self.base_sha,
                "default_branch": "main",
                "pr_title": "Strict flag",
                "pr_body": "Closes #210",
                "summary": "Added strict flag",
                "checks_status": "未配置测试",
            },
        )
        # First test crash recovery after push before PR creation: creates PR cleanly without pausing.
        p10.remote_branch_sha.return_value = self.base_sha
        p10.create_pull_request.return_value = ("310", "https://github.com/owner/repo/pull/310")
        p10.post_issue_comment.return_value = ("72", "")
        worker.process(p10, "210")
        p10.create_pull_request.assert_called_once()

        # Now test closed-PR reconciliation preserving last_comment_id="70" across scan().
        p10b = self.make_github_project()
        iss10b = dict(iss10, number=211)
        r1_marker_b = worker.format_clarify_comment(
            p10b,
            "211",
            1,
            "Need clarification",
            ["Which flag?"],
            conv_fp=worker.conversation_fingerprint(ext_orig, [], include_issue_text=False),
        )
        comments10b = [{"id": 70, "user": BOT_GH, "body": r1_marker_b}, r1_reply]
        p10b.assigned_issues.return_value = [iss10b]
        p10b.issue.return_value = iss10b
        p10b.issue_comments.return_value = comments10b
        p10b.find_any_pull_request.return_value = (
            "311",
            "https://github.com/owner/repo/pull/311",
            "closed",
        )
        worker._save_issue_record(
            p10b,
            "211",
            {
                "status": "delivering",
                "rounds": 1,
                "last_comment_id": "70",
                "seen_comment_id": 71,
                "conv_fingerprint": fp10,
                "attempt_issue_fp": worker.issue_fingerprint(iss10b),
                "branch": "bot/issue-211",
                "commit_sha": self.base_sha,
                "default_branch": "main",
                "pr_title": "Strict flag",
                "pr_body": "Closes #211",
                "summary": "Added strict flag",
                "checks_status": "未配置测试",
            },
        )
        worker.process(p10b, "211")
        self.assertEqual(worker.load_state(p10b)["issues"]["211"]["status"], "blocked")
        self.assertEqual(worker.load_state(p10b)["issues"]["211"]["last_comment_id"], "70")
        worker.scan(p10b)
        self.assertNotIn((p10b.id, "211"), worker.jobs.waiting)
        self.assertEqual(worker.load_state(p10b)["issues"]["211"]["status"], "blocked")

    def test_v4_review_findings_crlf_overlapping_reply_rename_and_bounded_diff(self):
        # V4-1: CR (\r) and FF (\x0c) inside added diff lines cannot hide credentials from _added_lines_from_diff.
        for ctrl in ("\r", "\x0c", "\x0b", "\u2028"):
            sneaky_diff = (
                "diff --git a/app.py b/app.py\n"
                "--- a/app.py\n"
                "+++ b/app.py\n"
                "@@ -1 +1 @@\n"
                f"+safe_prefix{ctrl}ghp_" + "R" * 36 + "\n"
            )
            with self.subTest(ctrl=repr(ctrl)), self.assertRaisesRegex(
                Failure, "sensitive_content_in_patch"
            ):
                workspace.validate_patch_and_files_safe(
                    self.root, b"", [], staged_diff_text=sneaky_diff
                )

        # V4-2: If scan() discovers a newer reply fp_B while fp_A is mid-flight, fp_A's failure
        # must NOT charge a failure count or retry_after backoff against fp_B.
        project = self.make_github_project()
        iss = {
            "number": 301,
            "state": "open",
            "title": "Overlapping reply",
            "body": "Initial spec",
            "user": {"id": 77, "login": "owner"},
            "author_association": "OWNER",
            "assignees": [BOT_GH],
        }
        live_comments = [
            {"id": 10, "user": BOT_GH, "body": f"<!-- issue-bot:{project.id}:301:clarify:r1 -->"},
            {"id": 11, "user": {"id": 77, "login": "owner"}, "author_association": "OWNER", "body": "Reply A"},
        ]
        project.assigned_issues.return_value = [iss]
        project.issue.return_value = iss
        project.issue_comments.side_effect = lambda iid: list(live_comments)
        worker.scan(project)
        _, active_iid, _ = worker.jobs.get()
        self.assertEqual(active_iid, "301")

        def mid_flight_fail(*args, **kwargs):
            # Simulate maintainer posting Reply B and background scan() running before Reply A fails.
            live_comments.append(
                {"id": 12, "user": {"id": 77, "login": "owner"}, "author_association": "OWNER", "body": "Reply B"}
            )
            worker.scan(project)
            raise Failure("transient_agent_error")

        attempt_ctx = {}
        try:
            with (
                patch.object(agent, "solve", side_effect=mid_flight_fail),
                self.assertRaisesRegex(Failure, "transient_agent_error"),
            ):
                worker.process(project, "301", _attempt=attempt_ctx)
            worker.record_failure(
                project, "301", "transient_agent_error", attempted_fp=attempt_ctx.get("conv_fp")
            )
        finally:
            worker.jobs.task_done()

        rec = worker.load_state(project)["issues"]["301"]
        self.assertEqual(rec.get("failures", 0), 0)
        self.assertNotIn("retry_after", rec)
        self.assertIn((project.id, "301"), worker.jobs.waiting)

        # V4-3 & V4-4: Oversized expanded file is rejected BEFORE git diff -U0 runs;
        # and >1 MiB pure file rename uses compact Git rename patch and commits cleanly.
        big_rename_work = self.root / "rename-work"
        big_rename_work.mkdir()
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Seed",
            "GIT_AUTHOR_EMAIL": "seed@example.local",
            "GIT_COMMITTER_NAME": "Seed",
            "GIT_COMMITTER_EMAIL": "seed@example.local",
        }
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=big_rename_work, env=env, check=True)
        payload_1_2mb = ("line = 'safe data'\n" * 65000)
        (big_rename_work / "old_large.py").write_text(payload_1_2mb, encoding="utf-8")
        subprocess.run(["git", "add", "old_large.py"], cwd=big_rename_work, env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add large"], cwd=big_rename_work, env=env, check=True)
        large_base = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=big_rename_work, text=True
        ).strip()
        subprocess.run(["git", "mv", "old_large.py", "new_large.py"], cwd=big_rename_work, env=env, check=True)
        compact_rename_patch = subprocess.check_output(
            ["git", "diff", "--cached", "-M", "--binary", large_base],
            cwd=big_rename_work,
        ).decode("utf-8")
        self.assertLess(len(compact_rename_patch), 4096)
        large_snap = workspace.CandidateRepo(big_rename_work)
        with workspace.candidate_commit(
            large_snap, large_base, compact_rename_patch, "refactor: rename large", BOT_GH
        ) as (_, ren_sha, ren_names):
            self.assertEqual(len(ren_sha), 40)
            self.assertEqual(set(ren_names), {"old_large.py", "new_large.py"})

        # With MAX_SINGLE_FILE_BYTES lowered below 1.2 MiB, candidate_commit rejects BEFORE _stream_staged_added_diff.
        with (
            patch.object(workspace, "MAX_SINGLE_FILE_BYTES", 512 * 1024),
            patch.object(workspace, "_stream_staged_added_diff") as diff_stream_mock,
            self.assertRaisesRegex(Failure, "patch_file_too_large"),
        ):
            with workspace.candidate_commit(
                large_snap, large_base, compact_rename_patch, "refactor: too big", BOT_GH
            ):
                pass
        diff_stream_mock.assert_not_called()

        # V4-5 & V4-7: Clarify comment directs replies to comments; issue-only GitHub listen logs issues=N.
        clarify_txt = worker.format_clarify_comment(project, "301", 1, "Summary", ["Question?"])
        self.assertNotIn("编辑 Issue 正文", clarify_txt)
        gh_issue_pol = Policy(
            "owner/repo",
            7,
            provider="github",
            github_bot_login="my-bot",
            features=("issues",),
        )
        with patch.object(github_client, "secret", return_value="tok"):
            gh_issue_proj = github_client.GitHubProject(gh_issue_pol)
        wake_evt = Mock()
        wake_evt.wait.side_effect = StopIteration
        with (
            patch.object(gh_issue_proj, "scan", return_value=3),
            self.assertLogs("review.github", level="INFO") as gh_logs,
            self.assertRaises(StopIteration),
        ):
            gh_issue_proj.listen(Mock(), {}, wake_evt)
        self.assertIn("issues=3", gh_logs.output[0])
        self.assertNotIn("pulls=3", gh_logs.output[0])

        # Subsequent early failures on Reply B (e.g. inside project.issue()) still count toward B's circuit breaker;
        # and a reply posted AFTER scan() but BEFORE process() starts does not leave stale pending_conv_fingerprint.
        _, next_iid, _ = worker.jobs.get()
        self.assertEqual(next_iid, "301")
        for expected_fail in (1, 2, 3):
            attempt_ctx_b = {}
            try:
                with (
                    patch.object(project, "issue", side_effect=Failure("github_502")),
                    self.assertRaisesRegex(Failure, "github_502"),
                ):
                    worker.process(project, "301", _attempt=attempt_ctx_b)
            except AssertionError:
                raise
            finally:
                worker.record_failure(
                    project, "301", "github_502", attempted_fp=attempt_ctx_b.get("conv_fp")
                )
            rec_b = worker.load_state(project)["issues"]["301"]
            self.assertEqual(rec_b["failures"], expected_fail)
        worker.jobs.task_done()
        self.assertEqual(worker.load_state(project)["issues"]["301"]["status"], "blocked")

        # Reply C arrives, scan() queues C, then Reply D arrives BEFORE process() runs; failing D counts failure=1.
        live_comments.append(
            {"id": 13, "user": {"id": 77, "login": "owner"}, "author_association": "OWNER", "body": "Reply C"}
        )
        worker.scan(project)
        _, cid_iid, _ = worker.jobs.get()
        self.assertEqual(cid_iid, "301")
        live_comments.append(
            {"id": 14, "user": {"id": 77, "login": "owner"}, "author_association": "OWNER", "body": "Reply D"}
        )
        attempt_ctx_d = {}
        try:
            with (
                patch.object(agent, "solve", side_effect=Failure("agent_fail_d")),
                self.assertRaisesRegex(Failure, "agent_fail_d"),
            ):
                worker.process(project, "301", _attempt=attempt_ctx_d)
            worker.record_failure(
                project, "301", "agent_fail_d", attempted_fp=attempt_ctx_d.get("conv_fp")
            )
        finally:
            worker.jobs.task_done()
        rec_d = worker.load_state(project)["issues"]["301"]
        self.assertEqual(rec_d["failures"], 1)
        self.assertGreater(rec_d.get("retry_after", 0), 0)

        # Deletion-only edit on a file containing an unchanged fake test token fixture passes;
        # and symlink -> regular file typechange ('T') with a binary patch adding a token is caught!
        del_work = self.root / "del-and-typechange"
        del_work.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=del_work, env=env, check=True)
        existing_fixture = "FIXTURE = 'ghp_" + "F" * 36 + "'\nOBSOLETE = 1\n"
        (del_work / "test_fixture.py").write_text(existing_fixture, encoding="utf-8")
        (del_work / "target.txt").write_text("safe\n", encoding="utf-8")
        (del_work / "mode_change.py").symlink_to("target.txt")
        subprocess.run(["git", "add", "."], cwd=del_work, env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=del_work, env=env, check=True)
        dt_base = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=del_work, text=True
        ).strip()

        (del_work / "test_fixture.py").write_text("FIXTURE = 'ghp_" + "F" * 36 + "'\n", encoding="utf-8")
        subprocess.run(["git", "add", "test_fixture.py"], cwd=del_work, env=env, check=True)
        del_only_patch = subprocess.check_output(
            ["git", "diff", "--cached", "-M", "--binary", dt_base], cwd=del_work
        ).decode("utf-8")
        dt_snap = workspace.CandidateRepo(del_work)
        with workspace.candidate_commit(
            dt_snap, dt_base, del_only_patch, "chore: remove obsolete line", BOT_GH
        ) as (_, del_sha, _):
            self.assertEqual(len(del_sha), 40)

        subprocess.run(["git", "reset", "-q", "--hard", dt_base], cwd=del_work, env=env, check=True)
        (del_work / "mode_change.py").unlink()
        (del_work / "mode_change.py").write_text("LEAK = 'ghp_" + "T" * 36 + "'\n", encoding="utf-8")
        (del_work / "note.txt").write_text("ordinary text addition\n", encoding="utf-8")
        (del_work / ".gitattributes").write_text("mode_change.py binary\n", encoding="utf-8")
        subprocess.run(["git", "add", "mode_change.py", "note.txt"], cwd=del_work, env=env, check=True)
        typechange_binary_patch = subprocess.check_output(
            ["git", "diff", "--cached", "-M", "--binary", dt_base], cwd=del_work
        ).decode("utf-8")
        (del_work / ".gitattributes").unlink()
        self.assertIn("GIT binary patch", typechange_binary_patch)
        self.assertNotIn("ghp_" + "T" * 36, typechange_binary_patch)
        with self.assertRaisesRegex(Failure, "sensitive_content_in_patch"):
            with workspace.candidate_commit(
                dt_snap, dt_base, typechange_binary_patch, "fix: replace symlink", BOT_GH
            ):
                pass
