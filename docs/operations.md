# 升级与排查

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [本地数据](#本地数据) · [更新服务](#更新服务) · [运行状态与故障排查](#运行状态与故障排查)

可直接让 Agent 检查或更新已有服务。以下命令供 Agent 和维护者在原部署目录执行。首次部署参见[安装指南](../INSTALL.md)。

## 本地数据

| 位置 | 用途 |
| --- | --- |
| `.env`、`projects.toml` | 本机凭证和项目设置，仅当前用户可读写 |
| `state/` | 扫描状态、待审任务和 Git 裸仓库，可用 `BOT_DATA` 指定 |
| `reports/` | 按项目、请求和提交归档的审查报告、待发意见和发送凭证 |
| `logs/` | 轮转的事件日志和 `alerts.log`，可用 `BOT_LOGS` 指定 |
| `checks.toml`、`trusted-deps/` | 本地测试策略和可信依赖输入 |

macOS 上默认数据目录可由 Compose 创建。Linux 上请先以配置文件所属的普通用户创建可写目录，确保容器用户能访问对应的挂载。不要让多个实例共用一套数据并同时发布。

## 更新服务

等当前审查和发布完成，备份配置和数据。在原来的部署目录和分支上执行以下命令，保留相同的 Compose 项目名和数据路径。

```sh
git pull --ff-only
./bot up
```

只修改配置或更新登录文件时直接执行 `./bot up`。它会构建镜像，在一次性容器中运行 `--check`，然后重建服务并等待健康。构建或预检失败时不会替换运行中的容器。重建开始后若启动失败，不会自动回滚，请查看日志，恢复可用的配置或代码后重新执行。使用 Webhook 时，在 `.env` 的 `COMPOSE_FILE` 中设置 `compose.yaml:compose.webhook.yaml`。

**从旧版本迁移**　旧版 `compose.checks.yaml` 已合并进 `compose.yaml`，升级后若 `.env` 中的 `COMPOSE_FILE` 包含 `:compose.checks.yaml` 请移除该项（未启用 Webhook 时可直接删除 `COMPOSE_FILE` 行）；先前未启用容器测试的旧安装升级后执行 `./bot check` 或 `./bot up` 时会自动初始化缺失的空 `checks.toml` 和 `trusted-deps/` 以满足容器只读挂载检查。若本机保留了旧版非空 `checks.toml`，为防止升级时自动恢复已停用的代码执行权限，需在 `checks.toml` 顶部显式添加 `enabled = true`（启用）或 `enabled = false`（停用）。官方审查技能已随镜像构建，旧的 `REVIEW_SKILL_FILE` 不再使用，可从 `.env` 删除。Codex 仍需只读挂载登录文件。若此前使用其他部署方式，先停掉旧实例。每个项目都需要数字 `project_id`。保留原来的 `BOT_DATA` 和 `BOT_LOGS`，避免重新初始化。旧版已发布的 `.published.md` 继续用于历史对照。已有草稿和重放目录不会被清理，也不会作为新任务入口。

若旧配置中有 `daily_limit`，请从 `projects.toml` 删除该项。保留该项时，启动和 `--check` 会发出警告并忽略它。服务不再读写旧计数文件 `*-usage.json`，无需清理这些文件。

## 运行状态与故障排查

```sh
./bot status
./bot doctor
./bot check
```

- `./bot status` 只有在容器健康时才返回成功。按[验收步骤](../INSTALL.md#验收)逐个核对仓库。排错时只提取相关状态和错误类型，避免把完整日志或配置送入聊天。
- `./bot doctor` 在构建前检查 Docker 和 Compose 功能。使用支持 `run --pull`、`up --pull`、`up --wait` 和 `up --wait-timeout` 的 Compose。遇到选项不支持时先升级 Compose。
- `./bot check` 构建镜像并检查目录权限、仓库身份和请求读取。开启 `"review"` 或 `"issues"` 时还会校验技能与本地 Codex 登录状态；开启 `"issues"` 时会额外拉起一次性断网自检容器核验 Codex 完整运行时（`codex`、`codex-code-mode-host`、`rg`）与目录权限；配置了 `use_uv_lock = true` 的仓库若默认分支 `uv.lock` 缺少对应依赖镜像会输出告警和准备命令。检查不会启动监听、调用模型、执行目标仓库测试或发布评论。模型可用性、测试结果和写入权限需看实际任务日志。
- 如果构建技能失败，检查 Docker 构建环境能否访问 `raw.githubusercontent.com`，不要跳过摘要校验。若登录文件缺失或不可读，确认 `CODEX_AUTH_FILE` 指向已登录的文件，默认路径是 `~/.codex/auth.json`。模型代理使用 `CODEX_HTTPS_PROXY`。
- 若仓库检查失败，核对项目路径、数字编号、令牌变量后缀和账号权限。确认 `.env` 与 `projects.toml` 归当前用户独占且无链接，必要时执行 `chmod 600 .env projects.toml`。容器健康检查反映各仓库订阅和最近同步状态。报告保留在本机，定期检查磁盘空间。
- `publication_busy` 表示等待同一请求的发布锁超过 180 秒。异常退出可能留下 `.publishing`。停止服务，确认无发布任务后，仅用 `rmdir` 移除该请求目录下的空锁，再重启并核对评论。
- 常驻容器上限为 1 CPU、1 GiB 内存。每个临时测试容器上限为 3 CPU、4 GiB 内存。建议在 Mac mini 上开启 Docker 运行环境的登录自启。运行环境启动后，服务按 `unless-stopped` 策略恢复。手动停掉或删除的容器需重新执行 `./bot up`。单纯显示 `unhealthy` 不会自动重启。

排队、授权与报告异常的日志见[来源与排队](configuration.md#来源与排队)。
