<h1 align="center">Review Bot</h1>

<p align="center">
  <a href="https://github.com/parallelarc/review-bot/actions/workflows/tests.yml"><img src="https://github.com/parallelarc/review-bot/actions/workflows/tests.yml/badge.svg?branch=main" alt="主分支测试"></a>
  <a href="INSTALL.md"><img src="https://img.shields.io/badge/Compose-1769aa?logo=docker&amp;logoColor=white" alt="Docker Compose"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-586575" alt="MIT 许可证"></a>
</p>

<p align="center">
  <strong>让 Codex 自动审查 GitHub PR 和 GitLab MR</strong><br>
  在 Mac mini 上用一个 Docker 容器监听多个仓库，无需修改 CI。
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
  &nbsp; | &nbsp;
  <a href="#快速开始">快速开始</a> · <a href="docs/review-example.md">完整示例</a>
</p>

## 从发现问题到验证修复

Codex 首次审查完整差异，后续推送时检查增量。在这个[示例 PR](docs/review-example.md) 中，作者推送新提交后，Codex 对照原问题验证了修复。

> **P2 · 空列表会触发除零错误** · [`stats.py:3`](docs/review-example.md#首次提交)
>
> `average([])` 应当返回 `None`，实际却抛出 `ZeroDivisionError`。
>
> ```diff
> +    if not values:
> +        return None
>      return sum(values) / len(values)
> ```
>
> **已修复 · [`33333333`](docs/review-example.md#修复提交)**　遇到空列表时，函数会在执行除法前返回 `None`。

默认只生成**本地 Markdown 报告**。开启[自动发布](docs/configuration.md#自动审查与发布)后，每个 PR 或 MR 保留一条汇总评论，具体问题标在对应代码行。确认修复后，Bot 在原行内评论中写明提交和依据，权限允许时自动解决讨论。每个仓库还可以通过 `features` 列表按需组合能力，例如[自动处理 Issue](docs/configuration.md#自动处理-issue)（`"issues"`）与按项目隔离的[飞书 / Lark 互动卡片通知](docs/configuration.md#飞书通知)（`"feishu"`）。

## 快速开始

准备好 **Docker Compose** 并登录 **Codex**，把下面这段话和仓库链接一起发给本机的编程 Agent。

```text
请在这台 Mac 上安装 Review Bot。
https://github.com/parallelarc/review-bot

按 INSTALL.md 操作。只接入我给的仓库。
保留已有配置和数据。
新仓库跳过草稿，暂不配置测试命令。
报告保存在本地，不发布评论。
不要在聊天中索要密钥。
逐个验证仓库，告诉我报告保存在哪里。
```

**哪些数据会发给 Codex？** 代码差异、相关源码和文档、历史问题摘要，以及已配置的测试结果。请只接入允许这样处理的仓库。[数据与权限](SECURITY.md#使用时的权限与数据)

**在哪里看第一份报告？** 首次同步会把已有请求记为基线。接入后，在同仓库分支上新建非草稿 PR 或 MR，或向已有的非草稿请求推送新提交。审查完成后，到安装目录的 `reports/` 下查看。报告和评论目前使用中文。安装细节见 [Agent 安装指南](INSTALL.md)。

## 常见问题

<details>
<summary><strong>哪些变更会触发审查？</strong></summary>

- **GitHub.com** 默认每五分钟同步一次，也可以启用 [Webhook](docs/configuration.md#可选的-github-webhook)。
- **GitLab** 通过出站 WebSocket 订阅事件，并定期同步。
- 草稿转为就绪后才审查。默认只审查同仓库分支，Fork 需要[按提交授权](docs/configuration.md#来源与排队)。

</details>

<details>
<summary><strong>追加提交后，Codex 会重新审查哪些代码？</strong></summary>

首次审查从合并基准开始，检查完整差异。后续与上次审查的提交比较，只检查增量。合并基准改变时，重新全量审查。同一个请求只保留最新的待审提交。

Codex 使用 [review-agent 技能](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md)和 `high` 推理档位，参考 `AGENTS.md`、相关源码、项目文档和历史问题摘要。仅凭测试通过不能判定问题已修复。

</details>

<details>
<summary><strong>接入仓库需要令牌吗？</strong></summary>

公开 GitHub 仓库可以匿名读取。私有 GitHub 仓库和 GitLab 项目需要[访问令牌](docs/configuration.md)。如果希望发布评论，请告诉 Agent 要开启的仓库和使用的账号。

</details>

<details>
<summary><strong>能否只运行测试，不发布评论？</strong></summary>

可以。[容器测试](docs/checks.md)（在 `checks.toml` 按仓库配置）和评论发布可独立开启。未在 `checks.toml` 配置测试的仓库审查时不执行代码。测试会通过独立调度进程在断网临时容器中执行目标仓库的代码，请只对可信仓库配置测试。

</details>

<details>
<summary><strong>如何添加仓库或更新服务？</strong></summary>

安装后可以关闭编程 Agent，让 Mac 保持唤醒、联网并运行 Docker。默认无需开放入站端口。Git 缓存和报告保存在本机。

把新仓库链接发给 Agent，让它保留其他设置。升级时，让 Agent 等当前审查完成，再更新到 `main` 的最新提交并验证所有仓库。

[配置示例](examples/) · [升级与排查](docs/operations.md)

</details>

---

[贡献指南](CONTRIBUTING.md) · [源码导览](docs/architecture.md) · [回归测试](docs/architecture.md#项目回归测试) · [报告安全问题](SECURITY.md) · [MIT 许可证](LICENSE)
