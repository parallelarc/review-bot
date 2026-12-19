# 源码导览

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [仓库配置](configuration.md) · [容器测试](checks.md) · [运行与维护](operations.md)

## 一次提交如何变成审查意见

```mermaid
flowchart TD
    GL[GitLab 订阅与补查] --> Policy{审查范围、草稿和来源}
    GH[GitHub 定时同步或 Webhook 唤醒] --> Policy
    Policy -->|符合条件| Queue[按仓库排队，合并重复提交]
    Queue --> Snapshot[核对提交，读取 Git 快照与历史报告]
    Snapshot -->|未配置测试| Review[Codex 审查]
    Snapshot -->|配置了测试| Checks[临时容器验证]
    Checks --> Review
    Review --> Report[本地报告]
    Report -->|仅入队或自动发布| Pending[保存待发意见]
    Pending -->|允许发布| Verify[核实账号、来源与当前提交]
    Verify --> Publish[更新行内讨论与汇总，读回并保存凭证]
```

## 从哪里开始读

用户的本机 Agent 按[安装指南](../INSTALL.md)识别仓库、配置和验收服务。根目录的 [bot](../bot) 提供环境诊断、私有配置初始化、标准输入令牌导入和 Compose 操作。检查使用一次性容器，成功后 `up` 才重建常驻容器。后续审查在容器内自动执行，安装 Agent 可以退出。

[Compose](../compose.yaml) 通过 [Bot.Dockerfile](../docker/Bot.Dockerfile) 构建运行镜像。构建阶段由 [install_skill.py](../docker/install_skill.py) 读取审查模块固定的版本和摘要，下载并校验官方技能。镜像把 [src/review_bot/](../src/review_bot/) 复制到 `/app/review_bot/`，以 `python -m review_bot` 启动。容器内挂载路径独立于 Python 源码目录。

| 要了解的行为 | 源码入口 |
| --- | --- |
| 配置校验、权限切换与测试调度进程 | [`__main__.py`](../src/review_bot/__main__.py) |
| 服务启动、监听重连、日志与健康检查 | [service.py](../src/review_bot/service.py) |
| 本机配置、凭证、审查范围和 Fork 授权 | [projects.py](../src/review_bot/projects.py) 与 [paths.py](../src/review_bot/paths.py) |
| GitHub 的 PR 同步、Webhook 和评论 | [github/](../src/review_bot/github/) |
| GitLab 的 MR 订阅、补查和讨论 | [gitlab/](../src/review_bot/gitlab/) |
| 排队、去重、轮转与重启恢复 | [admission.py](../src/review_bot/review/admission.py) 与 [worker.py](../src/review_bot/review/worker.py) |
| Git 快照、检查与只读模型执行器 | [context.py](../src/review_bot/review/context.py)、[checks.py](../src/review_bot/review/checks.py)、[codex.py](../src/review_bot/review/codex.py)、[runner.py](../src/review_bot/runner.py) |
| 历史问题、行内定位与待发恢复 | [notes.py](../src/review_bot/publication/notes.py)、[threads.py](../src/review_bot/publication/threads.py)、[delivery.py](../src/review_bot/publication/delivery.py) |
| 飞书 / Lark 审查与 Issue 互动卡片通知 | [feishu.py](../src/review_bot/publication/feishu.py) |
| Issue 监听、一次性容器 Agent 与 PR/MR 交付 | [issues/](../src/review_bot/issues/) |

两个平台各自处理身份、字段和远端写入。修改共用的审查规则时，检查两种平台的行为。修改发布逻辑时，使用模拟接口覆盖重复事件、写入中断、提交变化和讨论状态变化。

## 项目回归测试

在已启动 Docker 的机器上，从仓库根目录运行以下命令。无需安装服务、配置仓库或登录 Codex。

```sh
./tests/run
```

[测试入口](../tests/run)构建独立的 `tests` 镜像，首次构建需要联网获取基础镜像、Git 和 Python 依赖。随后在断网、只读的临时容器中运行 Python 标准库 `unittest`。用例使用临时文件、Git 快照和模拟的平台与模型响应，不挂载本机配置或 Docker 套接字。每次运行结束时只清理自己的容器和镜像标签，保留 Docker 构建缓存。

[GitHub Actions](../.github/workflows/tests.yml) 在 PR 和推送到 `main` 时运行同一命令。它覆盖安装脚本、事件与排队、增量审查、评论发布、Issue 自动处理与飞书通知逻辑。修改镜像配方或升级 Codex CLI 后，可在已登录 Codex 的本机运行 `./tests/smoke-agent` 对真实一次性隔离容器做端到端金丝雀验证。真实平台权限、Codex 登录和 macOS 文件访问控制仍需按[安装指南](../INSTALL.md)验收。要在审查或 Issue 交付时执行目标仓库的测试，见[容器测试](checks.md)。

## 部署文件

- 根目录保留统一 [Compose 文件](../compose.yaml)和可选的 [Webhook](../compose.webhook.yaml) 叠加文件。示例统一放在 [examples/](../examples/)。
- [docker/](../docker/) 存放镜像配方（包括 [Bot.Dockerfile](../docker/Bot.Dockerfile)、[Agent.Dockerfile](../docker/Agent.Dockerfile) 与 [Deps.Dockerfile](../docker/Deps.Dockerfile)）和构建工具。[.dockerignore](../.dockerignore) 控制发送给构建器的文件。新增运行时资源时，核对生产镜像中的文件。
- 凭证、Git 缓存和[运行数据](operations.md#本地数据)只保存在本机。验证新版本时使用独立的目录和镜像标签，避免同时启动两个实例处理同一批请求。
