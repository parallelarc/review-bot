"""Verify unified features=["...","feishu"] notifications for both reviews and issues offline."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from review_bot import __main__ as cli
from review_bot import paths, projects
from review_bot.projects import Failure, Policy
from review_bot.publication import feishu, notes
from review_bot.review import worker

BASE, HEAD = "a" * 40, "b" * 40
APP_ID = "cli_synthetic012345"
APP_SECRET = "synthetic_feishu_app_secret_012345"
CHAT_ID = "oc_synthetic_chat_012345"


def make_env(root, entries):
    env = root / ".env"
    env.write_text("\n".join(f"{k}={v}" for k, v in entries.items()) + "\n")
    env.chmod(0o600)
    return env


class FeishuConfig(unittest.TestCase):
    def load_toml(self, body):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = root / "projects.toml"
        cfg.write_text(body)
        with patch.object(projects, "HOST", "gitlab.example.org"):
            return projects.load(cfg)

    def test_valid_per_project_feishu_features_load(self):
        (gh, gl) = self.load_toml(
            """
[[projects]]
provider = "github"
path = "owner/repo"
project_id = 67890
features = ["review", "issues", "feishu"]
github_bot_login = "my-bot"
feishu_receive_id_type = "chat_id"
feishu_review_mode = "all"
feishu_host = "open.larksuite.com"

[[projects]]
path = "group/app"
project_id = 12345
features = ["issues", "feishu"]
feishu_receive_id_type = "open_id"
"""
        )
        self.assertEqual(gh.features, ("review", "issues", "feishu"))
        self.assertEqual(gh.feishu_review_mode, "all")
        self.assertEqual(gh.feishu_receive_id_type, "chat_id")
        self.assertEqual(gh.feishu_host, "open.larksuite.com")
        self.assertEqual(gh.env_suffix, "GITHUB_67890")
        self.assertTrue(gh.notifies_feishu(1))

        self.assertEqual(gl.features, ("issues", "feishu"))
        self.assertEqual(gl.feishu_review_mode, "issues")
        self.assertEqual(gl.feishu_receive_id_type, "open_id")
        self.assertEqual(gl.feishu_host, "open.feishu.cn")
        self.assertEqual(gl.env_suffix, "12345")

    def test_invalid_feishu_options_are_rejected(self):
        cases = (
            ("missing_type", 'features = ["review", "feishu"]'),
            (
                "feishu_alone",
                'features = ["feishu"]\nfeishu_receive_id_type = "chat_id"',
            ),
            (
                "bad_mode",
                'features = ["review", "feishu"]\nfeishu_receive_id_type = "chat_id"\nfeishu_review_mode = "always"',
            ),
            (
                "bad_type",
                'features = ["review", "feishu"]\nfeishu_receive_id_type = "phone"',
            ),
            (
                "untrusted_host",
                'features = ["review", "feishu"]\nfeishu_receive_id_type = "chat_id"\nfeishu_host = "evil.example.com"',
            ),
        )
        for name, extra in cases:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.load_toml(
                    f"""
[[projects]]
provider = "github"
path = "owner/repo"
project_id = 7
{extra}
"""
                )

    def test_credentials_are_strictly_isolated_between_providers_and_projects(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = make_env(
            root,
            {
                "FEISHU_APP_ID_7": "cli_gitlab_app_007",
                "FEISHU_APP_SECRET_7": "gitlab-secret-value-000007",
                "FEISHU_RECEIVE_ID_7": "oc_gitlab_chat_7",
                "FEISHU_APP_ID_GITHUB_7": "cli_github_app_007",
                "FEISHU_APP_SECRET_GITHUB_7": "github-secret-value-000007",
                "FEISHU_RECEIVE_ID_GITHUB_7": "dev@example.com",
            },
        )
        gl = Policy(
            "group/app",
            7,
            features=("review", "feishu"),
            review_mrs="all",
            feishu_receive_id_type="chat_id",
        )
        gh = Policy(
            "owner/repo",
            7,
            provider="github",
            features=("review", "feishu"),
            review_mrs="all",
            feishu_receive_id_type="email",
        )
        other = Policy(
            "group/other",
            8,
            features=("review", "feishu"),
            review_mrs="all",
            feishu_receive_id_type="open_id",
        )
        with patch.object(projects, "ENV_FILE", env):
            self.assertEqual(
                feishu.credentials(gl),
                (
                    "open.feishu.cn",
                    "cli_gitlab_app_007",
                    "gitlab-secret-value-000007",
                    "oc_gitlab_chat_7",
                    "chat_id",
                ),
            )
            self.assertEqual(
                feishu.credentials(gh),
                (
                    "open.feishu.cn",
                    "cli_github_app_007",
                    "github-secret-value-000007",
                    "dev@example.com",
                    "email",
                ),
            )
            with self.assertRaisesRegex(Failure, "feishu_app_id_missing_or_invalid"):
                feishu.credentials(other)


class FeishuDelivery(unittest.TestCase):
    def setUp(self):
        feishu.TOKENS.clear()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = make_env(
            self.root,
            {
                "FEISHU_APP_ID_GITHUB_7": APP_ID,
                "FEISHU_APP_SECRET_GITHUB_7": APP_SECRET,
                "FEISHU_RECEIVE_ID_GITHUB_7": CHAT_ID,
            },
        )
        self.enterContext(patch.object(projects, "ENV_FILE", self.env))

    def make_project(self, *, review_mode="all", publish=False, provider="github"):
        policy = Policy(
            "team/demo",
            7,
            provider=provider,
            features=("review", "issues", "feishu"),
            review_mrs="all",
            publish=publish,
            github_bot_login="reviewer" if provider == "github" else None,
            feishu_review_mode=review_mode,
            feishu_receive_id_type="chat_id",
        )
        project = Mock(id=policy.key, policy=policy)
        project.pull.return_value = {
            "state": "open",
            "number": 1,
            "draft": False,
            "head": {"sha": HEAD, "repo": {"id": 7}},
            "base": {"sha": BASE, "repo": {"id": 7}},
        }
        path = self.root / str(policy.key) / "mr-1" / f"{HEAD}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        return project, path

    def make_finding(
        self, priority="P1", key="V1-1", title="Null dereference", kind="新增", line=12
    ):
        return notes.Finding(
            priority,
            key,
            title,
            kind,
            "src/parse.py",
            line,
            False,
            "Empty input crashes. 建议：先检查空输入。",
            HEAD,
            BASE,
        )

    def test_issues_mode_skips_clean_review_without_calling_api(self):
        project, path = self.make_project(review_mode="issues")
        report = notes.Report(HEAD, 1, BASE, "首次全量", 1, "Docker 检查未配置测试", [])
        with (
            patch.object(notes, "reports", return_value=[report]),
            patch.object(feishu, "request") as api,
        ):
            self.assertIsNone(feishu.notify(project, 1, HEAD, path))
            api.assert_not_called()
        receipt = json.loads(path.with_suffix(".feishu.json").read_text())
        self.assertEqual(receipt["status"], "skipped")

    def test_all_mode_sends_green_card_and_is_idempotent(self):
        project, path = self.make_project(review_mode="all")
        report = notes.Report(HEAD, 1, BASE, "首次全量", 2, "Docker 检查未配置测试", [])
        responses = [
            (200, {"code": 0, "tenant_access_token": "tok-1", "expire": 7200}),
            (200, {"code": 0, "data": {"message_id": "om_test_001"}}),
        ]
        with (
            patch.object(notes, "reports", return_value=[report]),
            patch.object(feishu, "request", side_effect=responses) as api,
        ):
            msg_id = feishu.notify(project, 1, HEAD, path)
            self.assertEqual(msg_id, "om_test_001")
            self.assertIsNone(feishu.notify(project, 1, HEAD, path))
        self.assertEqual(api.call_count, 2)
        payload = api.call_args_list[1].args[2]
        self.assertLessEqual(len(payload["uuid"]), 50)
        card = json.loads(payload["content"])
        self.assertEqual(card["header"]["template"], "green")

    def test_issue_lifecycle_cards_clarify_done_blocked_and_sanitization(self):
        project, _ = self.make_project()
        clarify = feishu.build_issue_card(
            project,
            12,
            "clarify",
            summary="请确认 <at id=all>目标</at> @team",
            questions=["是否兼容旧格式？"],
            round_num=1,
            max_rounds=3,
            app_secret=APP_SECRET,
        )
        raw_clarify = json.dumps(clarify, ensure_ascii=False)
        self.assertEqual(clarify["header"]["template"], "orange")
        self.assertNotIn("<at", raw_clarify.lower())
        self.assertIn("＠team", raw_clarify)
        self.assertIn("https://github.com/team/demo/issues/12", raw_clarify)

        done = feishu.build_issue_card(
            project,
            12,
            "done",
            summary="已完成修改",
            pr_url="https://github.com/team/demo/pull/15",
            pr_title="Fix #12",
            branch="bot/issue-12",
            checks_status="Docker 测试通过",
            app_secret=APP_SECRET,
        )
        self.assertEqual(done["header"]["template"], "green")
        self.assertEqual(
            done["elements"][-1]["actions"][0]["url"],
            "https://github.com/team/demo/pull/15",
        )

        blocked = feishu.build_issue_card(
            project,
            12,
            "blocked",
            summary="测试失败",
            app_secret=APP_SECRET,
        )
        self.assertEqual(blocked["header"]["template"], "red")

        with self.assertRaisesRegex(Failure, "feishu_card_requires_manual_check"):
            feishu.build_issue_card(
                project,
                12,
                "blocked",
                summary="Leaked " + APP_SECRET,
                app_secret=APP_SECRET,
            )

        # notify_issue isolates transport errors and never raises into the issue worker.
        with (
            patch.object(feishu, "request", side_effect=OSError("offline")),
            patch.object(feishu.time, "sleep"),
            self.assertLogs("review.feishu", level="ERROR") as logs,
        ):
            self.assertIsNone(
                feishu.notify_issue(
                    project,
                    12,
                    "clarify",
                    dedupe_suffix="r1",
                    summary="Need details",
                    questions=["Which format?"],
                    round_num=1,
                )
            )
        self.assertIn("FEISHU_ISSUE_FAILED", logs.output[0])

    def test_notify_revalidates_live_request_state_before_sending(self):
        report = notes.Report(HEAD, 1, BASE, "首次全量", 1, "Docker 检查未配置测试", [])
        cases = (
            ("draft", {"draft": True}),
            ("closed", {"state": "closed"}),
            ("superseded", {"head": {"sha": "c" * 40, "repo": {"id": 7}}}),
            ("untrusted_fork", {"head": {"sha": HEAD, "repo": {"id": 999}}}),
        )
        for name, change in cases:
            with self.subTest(name=name):
                project, path = self.make_project(review_mode="all", publish=False)
                project.pull.return_value = project.pull.return_value | change
                with (
                    patch.object(notes, "reports", return_value=[report]),
                    patch.object(feishu, "request") as api,
                ):
                    self.assertIsNone(feishu.notify(project, 1, HEAD, path))
                    api.assert_not_called()
                self.assertFalse(path.with_suffix(".feishu.json").exists())
                if name == "draft":
                    self.assertTrue(path.with_suffix(".feishu.deferred").is_file())
                    # Ready transition resumes the deferred notification even without publishing.
                    path.write_text("# report\n")
                    with patch.object(worker, "REPORTS", self.root):
                        self.assertTrue(worker.needs_work(project, 1, HEAD, current=True))
                else:
                    self.assertFalse(path.with_suffix(".feishu.deferred").exists())

    def test_large_finding_list_and_token_refresh_and_malformed_response(self):
        project, path = self.make_project(review_mode="issues")
        findings = [
            self.make_finding(
                priority="P2",
                key=f"V1-{i}",
                title=f"Check null input at line {i} before passing downstream",
                line=i,
            )
            for i in range(1, 161)
        ]
        report = notes.Report(
            HEAD, 1, BASE, "首次全量", 1, "Docker 检查未配置测试", findings
        )
        with patch.object(notes, "reports", return_value=[report]):
            summary = feishu.load_summary(project, 1, HEAD, path)
        card = feishu.build_card(summary)
        self.assertLess(len(json.dumps(card, ensure_ascii=False)), 5000)

        # Malformed delivery response raises without persisting a receipt.
        small = notes.Report(HEAD, 1, BASE, "首次全量", 1, "Docker 检查未配置测试", [findings[0]])
        for bad_body in ({"code": 0, "data": {}}, {"code": 0, "data": ["bad"]}):
            feishu.TOKENS.clear()
            responses = [
                (200, {"code": 0, "tenant_access_token": "tok-1", "expire": 7200}),
                (200, bad_body),
            ]
            with (
                patch.object(notes, "reports", return_value=[small]),
                patch.object(feishu, "request", side_effect=responses),
                self.assertRaisesRegex(Failure, "feishu_invalid_response"),
            ):
                feishu.notify(project, 1, HEAD, path)
            self.assertFalse(path.with_suffix(".feishu.json").exists())

        # Expired token refreshes once; transient 503 reuses same uuid.
        feishu.TOKENS.clear()
        responses = [
            (200, {"code": 0, "tenant_access_token": "tok-old", "expire": 7200}),
            (200, {"code": 99991663, "msg": "invalid token"}),
            (200, {"code": 0, "tenant_access_token": "tok-new", "expire": 7200}),
            (503, None),
            (200, {"code": 0, "data": {"message_id": "om_test_002"}}),
        ]
        with (
            patch.object(notes, "reports", return_value=[small]),
            patch.object(feishu, "request", side_effect=responses) as api,
            patch.object(feishu.time, "sleep"),
        ):
            self.assertEqual(feishu.notify(project, 1, HEAD, path), "om_test_002")
        send_calls = [c for c in api.call_args_list if "/im/v1/messages" in c.args[1]]
        self.assertEqual(len({c.args[2]["uuid"] for c in send_calls}), 1)

    def test_check_attributes_network_errors_to_feishu(self):
        project, _ = self.make_project(review_mode="all")
        data_dir = self.root / "state"
        log_dir = self.root / "logs"
        rep_dir = self.root / "reports"
        for d in (data_dir, log_dir, rep_dir):
            d.mkdir(exist_ok=True)
        policy = Policy(
            "team/demo",
            7,
            provider="github",
            features=("review", "feishu"),
            review_mrs="all",
            feishu_receive_id_type="chat_id",
        )
        err = io.StringIO()
        with (
            patch.object(paths, "DATA", data_dir),
            patch.object(paths, "LOG", log_dir / "events.log"),
            patch.object(paths, "REPORTS", rep_dir),
            patch.object(Policy, "resolve", return_value=project),
            patch.object(feishu, "request", side_effect=OSError("timeout")),
            redirect_stderr(err),
            self.assertRaises(SystemExit),
        ):
            cli.check_projects([policy], {})
        output = err.getvalue()
        self.assertIn("feishu_network_error", output)
        self.assertIn("FEISHU_APP_ID_GITHUB_7", output)
        self.assertNotIn("GITHUB_TOKEN_7", output)

    def test_review_worker_isolates_feishu_failure(self):
        project, path = self.make_project(review_mode="all", publish="all")
        path.with_suffix(".sent.md").write_text("sent\n")
        with (
            patch.object(worker, "review"),
            patch.object(
                worker.delivery,
                "publish",
                return_value="https://github.com/team/demo/pull/1#issuecomment-1",
            ),
            patch.object(
                worker.feishu, "notify", side_effect=Failure("feishu_api_230001")
            ),
            patch.object(
                worker.jobs,
                "get",
                side_effect=[(project, "1", HEAD, path), StopIteration],
            ),
            patch.object(worker.jobs, "task_done"),
            self.assertLogs("review", level="ERROR") as logs,
        ):
            with self.assertRaises(StopIteration):
                worker.worker()
        self.assertIn("FEISHU_FAILED", logs.output[0])
