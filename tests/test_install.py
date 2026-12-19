"""Exercise the installer's file and preflight boundaries in an empty checkout."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from review_bot import projects

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "synthetic-test-value"


class Installation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copy2(ROOT / "bot", self.root)
        self.env = self.root / ".env"
        self.config = self.root / "projects.toml"
        self.run_bot("init")

    def run_bot(self, *args, data="", success=True):
        result = subprocess.run(
            ["./bot", *args],
            cwd=self.root,
            check=False,
            env={"PATH": f"{self.root}:{os.defpath}"},
            input=data,
            capture_output=True,
            text=True,
            timeout=5,
        )
        output = result.stdout + result.stderr
        self.assertNotIn(TOKEN, output)
        self.assertEqual(result.returncode == 0, success, output)
        return output

    def test_private_init_preserves_credentials_and_projects(self):
        for path in (self.env, self.config, self.root / "checks.toml"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.read_bytes(), b"")
        self.assertTrue((self.root / "trusted-deps").is_dir())
        self.config.write_text("existing")
        self.run_bot("token", "github", "7", data=TOKEN)
        self.run_bot("init")
        with patch.object(projects, "ENV_FILE", self.env):
            self.assertEqual(projects.secret("GITHUB_TOKEN_7"), TOKEN)
        self.assertEqual(self.config.read_text(), "existing")

    def test_feishu_import_writes_isolated_project_keys_and_rejects_bad_input(self):
        self.run_bot("feishu", "app-id", "gitlab", "12", data="cli_test12345")
        self.run_bot("feishu", "app-secret", "gitlab", "12", data=TOKEN)
        self.run_bot("feishu", "receive-id", "gitlab", "12", data="oc_chat_12")
        self.run_bot("feishu", "app-id", "github", "12", data="cli_gh12345")
        self.run_bot("feishu", "app-secret", "github", "12", data=TOKEN)
        self.run_bot(
            "feishu", "receive-id", "github", "12", data="user+bot@example.com"
        )
        self.run_bot(
            "feishu", "app-id", "gitlab", "12", data="cli_other12345", success=False
        )
        for bad in ("oc_a\nKEY=1", "oc_a b", "oc_a\0b"):
            self.run_bot(
                "feishu", "receive-id", "gitlab", "99", data=bad, success=False
            )
        content = self.env.read_text()
        self.assertIn("FEISHU_APP_ID_12=cli_test12345", content)
        self.assertIn("FEISHU_RECEIVE_ID_12=oc_chat_12", content)
        self.assertIn("FEISHU_APP_ID_GITHUB_12=cli_gh12345", content)
        self.assertIn("FEISHU_RECEIVE_ID_GITHUB_12=user+bot@example.com", content)

    def test_import_rejects_injection_and_duplicate_keys(self):
        for value in (TOKEN + "\nKEY=bad", TOKEN + "\0suffix", "short"):
            self.run_bot("token", "gitlab", "7", data=value, success=False)
            self.assertEqual(self.env.read_bytes(), b"")
        for key in (
            "GITLAB_BOT_TOKEN_7=",
            "export GITLAB_BOT_TOKEN_7: ",
            "\ufeffGITLAB_BOT_TOKEN_7=",
        ):
            with self.subTest(key=key):
                before = key + "existing\n"
                self.env.write_text(before)
                self.run_bot("token", "gitlab", "7", data=TOKEN, success=False)
                self.assertEqual(self.env.read_text(), before)

    def test_import_rejects_exposed_or_linked_files(self):
        target = self.root / "other"
        self.env.rename(target)
        for link in (self.env.symlink_to, self.env.hardlink_to):
            link(target)
            self.run_bot("token", "github", "7", data=TOKEN, success=False)
            self.env.unlink()
        target.rename(self.env)
        self.env.chmod(0o644)
        self.run_bot("init", success=False)
        self.run_bot("token", "github", "7", data=TOKEN, success=False)
        self.assertEqual(self.env.read_bytes(), b"")

    def test_failed_preflight_never_replaces_a_running_service(self):
        docker = self.root / "docker"
        docker.write_text("""#!/bin/sh
echo "$*" >> calls
case "$*" in
    "compose run --help") echo '  --pull string' ;;
    "compose up --help") printf '  --pull string\\n  --wait\\n  --wait-timeout int\\n' ;;
    "compose run "*) exit 1 ;;
esac
""")
        docker.chmod(0o700)
        self.run_bot("up", success=False)
        calls = (self.root / "calls").read_text()
        self.assertIn("review-bot --check", calls)
        self.assertNotIn("compose up -d", calls)

    def test_upgrade_auto_initializes_missing_checks_and_trusted_deps(self):
        checks_file = self.root / "checks.toml"
        trusted_dir = self.root / "trusted-deps"
        if checks_file.exists():
            checks_file.unlink()
        if trusted_dir.exists():
            trusted_dir.rmdir()
        docker = self.root / "docker"
        docker.write_text("""#!/bin/sh
case "$*" in
    "compose run --help") echo '  --pull string' ;;
    "compose up --help") printf '  --pull string\\n  --wait\\n  --wait-timeout int\\n' ;;
esac
""")
        docker.chmod(0o700)
        self.run_bot("check", success=True)
        self.assertEqual(checks_file.stat().st_mode & 0o777, 0o600)
        self.assertTrue(trusted_dir.is_dir())
        self.assertEqual(trusted_dir.stat().st_mode & 0o777, 0o700)

    def test_prepare_validates_arguments_and_mounts_optional_private_site(self):
        sha = "a" * 40
        docker = self.root / "docker"
        docker.write_text("""#!/bin/sh
echo "$*" >> prepare_calls
case "$*" in
    "compose run --help") echo '  --pull string' ;;
    "compose up --help") printf '  --pull string\\n  --wait\\n  --wait-timeout int\\n' ;;
esac
""")
        docker.chmod(0o700)
        priv = self.root / "site-packages"
        priv.mkdir()
        self.run_bot("prepare", "669", sha, str(priv), success=True)
        calls = (self.root / "prepare_calls").read_text()
        self.assertIn(f"compose run --rm -v {priv.resolve()}:/private:ro prepare 669 {sha}", calls)
        self.run_bot("prepare", "github-7", sha, success=True)
        calls2 = (self.root / "prepare_calls").read_text()
        self.assertIn(f"compose run --rm prepare github-7 {sha}", calls2)
        self.run_bot("prepare", "0", sha, success=False)
        self.run_bot("prepare", "669", "shortsha", success=False)
        link = self.root / "priv-link"
        link.symlink_to(priv)
        (priv / "sub").mkdir()
        self.run_bot("prepare", "669", sha, str(link), success=False)
        self.run_bot("prepare", "669", sha, f"{link}/", success=False)
        self.run_bot("prepare", "669", sha, f"{link}///", success=False)
        self.run_bot("prepare", "669", sha, f"{link}/.", success=False)
        self.run_bot("prepare", "669", sha, f"{link}/sub", success=False)
        self.run_bot("prepare", "669", sha, f"{priv}/../priv-link", success=False)

    def test_examples_review_same_repository_without_publishing(self):
        for filename, provider in (
            ("projects.toml", "gitlab"),
            ("github.toml", "github"),
        ):
            with (
                self.subTest(provider=provider),
                patch.object(projects, "HOST", "gitlab.example.org"),
            ):
                (policy,) = projects.load(ROOT / "examples" / filename)
                self.assertEqual(policy.provider, provider)
                self.assertTrue(policy.allows(1))
                self.assertFalse(policy.publish)
                self.assertFalse(policy.fork_approvals)
                self.assertEqual(policy.queue_limit, 10)
