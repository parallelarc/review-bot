<h1 align="center">Review Bot</h1>

<p align="center">
  <a href="https://github.com/parallelarc/review-bot/actions/workflows/tests.yml"><img src="https://github.com/parallelarc/review-bot/actions/workflows/tests.yml/badge.svg?branch=main" alt="Tests on main"></a>
  <a href="INSTALL.md"><img src="https://img.shields.io/badge/Compose-1769aa?logo=docker&amp;logoColor=white" alt="Docker Compose"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-586575" alt="MIT License"></a>
</p>

<p align="center">
  <strong>Self-hosted Codex reviews for GitHub and GitLab</strong><br>
  One Docker container on your Mac mini watches your repositories. No CI changes required.
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
  &nbsp; | &nbsp;
  <a href="#quick-start">Install</a> · <a href="docs/review-example.md">Example</a>
</p>

## One finding, two commits

Codex reviews the full diff, then checks new commits against earlier findings. In this [translated example](docs/review-example.md), it verifies the author’s fix on the next push.

> **P2 · Division by zero** · [`stats.py:3`](docs/review-example.md#首次提交)
>
> `average([])` raises `ZeroDivisionError` instead of returning `None`.
>
> ```diff
> +    if not values:
> +        return None
>      return sum(values) / len(values)
> ```
>
> **Fixed in [`33333333`](docs/review-example.md#修复提交)** · The new guard returns `None` before division.

By default, you get a **local Markdown report**. With [publishing enabled](docs/configuration.md#自动审查与发布), the bot updates one summary per PR or MR. It records verified fixes in the original inline comments and resolves threads when permitted. Each repository can also combine optional `features` in `projects.toml`—including [autonomous issue handling](docs/configuration.md#自动处理-issue) (`"issues"`) and per-project [Feishu / Lark interactive cards](docs/configuration.md#飞书通知) (`"feishu"`).

## Quick start

Your Mac needs **Docker Compose** and a **Codex login**. Send your coding agent this prompt and your repo URLs.

```text
Install Review Bot on this Mac.
https://github.com/parallelarc/review-bot

Follow INSTALL.md. Only add repos I list.
Keep existing data and settings.
For new repos, skip drafts and do not
configure test commands. Save reports
locally without posting comments.
Never ask for secrets in chat.
Verify each repo and show report paths.
```

**What leaves your Mac?** Codex receives the diff, selected code and docs, a summary of past findings and any configured test results. Only connect repositories that allow this. [Data and permissions](SECURITY.md#english)

**Where’s my first report?** The first sync records a baseline. Open a non-draft PR or MR from the same repository, or push to one. Look under `reports/` in the install directory. Reports, comments and the [installation guide](INSTALL.md) are currently in Chinese.

## Common questions

<details>
<summary><strong>Which changes trigger a review?</strong></summary>

- For **GitHub.com**, the bot checks for changes every five minutes by default. You can also enable a [webhook](docs/configuration.md#可选的-github-webhook).
- For **GitLab**, the bot subscribes to events over an outbound WebSocket and syncs periodically.
- Drafts wait until ready. Same-repository branches are eligible by default. Forks need [approval for the exact commit](docs/configuration.md#来源与排队).

</details>

<details>
<summary><strong>How does Codex review a new push?</strong></summary>

The first review covers the full diff from the merge base. Later reviews cover changes since the last reviewed commit. A new merge base triggers a full review. Only the latest pending commit stays in the queue for each request.

Codex uses the [OpenAI review-agent skill](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md) with `high` reasoning effort. It considers `AGENTS.md`, related source files, project documentation and a summary of past findings. A passing test alone does not confirm a fix. When publishing is enabled, the bot records the fixing commit and explains why the change works.

</details>

<details>
<summary><strong>Do I need a token to get started?</strong></summary>

Public GitHub repositories allow anonymous reads. Private GitHub repositories and GitLab projects require [access tokens](docs/configuration.md). To publish comments, tell your agent which repository and account to use.

</details>

<details>
<summary><strong>Can I run tests without posting comments?</strong></summary>

Yes. [Container tests](docs/checks.md) (configured per repository in `checks.toml`) and comment publishing are independent options. Repositories without an entry in `checks.toml` skip executing code during review. Tests run code from the reviewed repository in network-disabled disposable containers managed by the privileged broker. Enable tests only for trusted repositories.

</details>

<details>
<summary><strong>How do I add repos or update the bot?</strong></summary>

Once installed, the container runs without your coding agent. Keep the Mac awake, online and running Docker. The default setup opens no inbound ports. Git caches and reports live on your Mac.

Give your agent the new URL and ask it to keep your other settings. For an update, ask it to wait for the current review to finish, update to the latest commit on `main` and verify every repository.

[Configuration examples](examples/) · [Updates and troubleshooting](docs/operations.md)

</details>

---

[Contributing](CONTRIBUTING.md#english) · [Architecture](docs/architecture.md) · [Regression tests](docs/architecture.md#项目回归测试) · [Report a vulnerability](SECURITY.md#english) · [MIT License](LICENSE)
