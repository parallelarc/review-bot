"""Thin, read-only structured model runner isolated from repository credentials."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from review_bot.projects import Failure


def run_structured(
    prompt,
    schema,
    *,
    effort="high",
    timeout=900,
    error_cls=Failure,
    empty_error="empty_output",
):
    """Run Codex CLI in a read-only, shell-disabled sandbox and return parsed JSON."""
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "output.json"
        schema_path = Path(tmp) / "schema.json"
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
        cmd = [
            "codex",
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--disable",
            "shell_tool",
            "--disable",
            "plugins",
            "--disable",
            "apps",
            "--disable",
            "multi_agent",
            "-c",
            'web_search="disabled"',
            "-c",
            f'model_reasoning_effort="{effort}"',
            "--output-schema",
            str(schema_path),
            "-o",
            str(output),
            "-",
        ]
        # Minimal environment: no GitLab, GitHub, or Feishu credentials.
        env = {
            key: os.environ[key]
            for key in ("HOME", "USER", "PATH")
            if key in os.environ
        }
        if proxy := os.environ.get("CODEX_HTTPS_PROXY"):
            env["HTTPS_PROXY"] = proxy
        subprocess.run(
            cmd,
            cwd=tmp,
            env=env,
            input=prompt,
            text=True,
            timeout=timeout,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        body = output.read_text(encoding="utf-8").strip()
        if not body:
            raise error_cls(empty_error)
        return json.loads(body)
