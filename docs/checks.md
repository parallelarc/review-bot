# 在临时容器中运行测试

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [配置测试](#配置测试) · [准备可信依赖](#准备可信依赖)

下文的命令均在仓库根目录执行。不需要执行目标仓库测试时可以保留空的 `checks.toml` 并跳过本页。

仅在信任目标仓库及参与者时为仓库配置测试命令。监听器不能直接访问 Docker 引擎，独立调度进程持有引擎权限，只接受预先配置的测试命令与提交包（以及受控的 Issue 一次性 Agent 容器任务）。**挂载引擎套接字会增加宿主机风险**，只读挂载也不能限制 Docker API 操作。测试容器禁用网络，使用非特权用户和只读根文件系统，不挂载宿主机目录或凭证，结束后自动回收。

## 配置测试

```sh
./bot init
docker build --target base -t local/mr-test-base:1 docker
```

参照[示例](../examples/checks.toml)，在本机 `checks.toml` 顶部设置 `enabled = true`（如需临时停用全部测试可改为 `enabled = false`），并配置项目键、命令和依赖策略。GitLab 使用 `[12345]`，GitHub 使用 `[github-67890]`。每条命令在新容器内执行。未在 `checks.toml` 配置测试的仓库审查时不执行目标代码。令 `use_uv_lock = false` 使用基础镜像。需要锁定依赖时设为 `true`，并按下一节准备。

```sh
./bot up
```

输出中的 `checks=True` 表示已为该仓库配置测试，不代表依赖已齐全或测试已通过。需要启用 GitHub Webhook 时，在 `.env` 中设置 `COMPOSE_FILE=compose.yaml:compose.webhook.yaml`。取消某个仓库的测试只需从 `checks.toml` 移除其项目表再执行 `./bot up`，已有测试镜像和依赖会保留。

## 准备可信依赖

以下流程适用于 Linux ARM64 和 CPython 3.12。先构建一次离线工具镜像，下载在一次性容器中完成，构建时核对 wheel 摘要。

```sh
tools="$(mktemp -d)"
docker run --rm --user "$(id -u):$(id -g)" -v "$tools:/tools" local/mr-test-base:1 \
  python -m pip download --no-cache-dir --only-binary :all: --no-deps \
  --dest /tools setuptools==80.9.0 wheel==0.45.1
docker build --network none -f docker/BuildTools.Dockerfile -t local/mr-test-build:1 "$tools"
```

选择监听器已缓存的可信提交，先核对它的 `uv.lock`。把 `PROJECT_ID` 设为检查配置的项目键，把 `COMMIT_SHA` 设为完整的 40 位提交哈希。一次性 `prepare` 容器只读挂载 Git 缓存并写入 `trusted-deps/`，不挂载引擎套接字、仓库令牌或 Codex 登录文件。

请用同一普通用户管理 `projects.toml`、Git 缓存和 `trusted-deps/`。准备进程启动后先切换到缓存所有者身份，再读取仓库及依赖。常驻容器以只读方式挂载可信依赖，目录可保持 `0700`，文件可保持 `0600`。

监听进程和调度进程使用不同的权限组。仓库令牌和 Codex 登录文件位于监听进程的私有目录，只有监听进程获得目录访问组。即使原生卷上两个进程需要相同的文件所有者 UID，调度进程也无法直接打开凭证文件。只有调度进程获得 Docker 套接字所属组。引擎权限本身仍具有前述风险。

```sh
./bot prepare "$PROJECT_ID" "$COMMIT_SHA"
# 含私有或 Git 依赖时附带私有 site-packages 目录：
./bot prepare "$PROJECT_ID" "$COMMIT_SHA" "$PRIVATE_SITE"
```

含私有或 Git 依赖时，将可信的已安装纯 Python 包目录作为 `./bot prepare` 的第三个位置参数传入，脚本会将其只读挂载到准备容器的 `/private`。目录需包含匹配版本的包和安装元数据，Git 依赖还需对应修订记录。工具按锁摘要校验公共 wheel，并将私有包文件复制到预备目录。不要分享这些缓存和镜像。

依赖材料保存在 `trusted-deps/<项目键>/<完整锁摘要>/`，常驻服务只读访问。测试时优先使用已有镜像。镜像缺失时会检查预备目录中的锁摘要和 `manifest.json`，使用服务自带的 [Deps.Dockerfile](../docker/Deps.Dockerfile) 离线构建并校验标签。已有目录不会被覆盖。清单缺失或损坏时，等检查结束后把原目录移出挂载范围，再从可信提交重新准备。

审查时缺少依赖或构建失败会告警并跳过测试继续审查（Issue 自动交付若配置了测试则在测试环境不可用时拒绝推送）。实际测试失败时会尽可能对照比较基线。已生成的报告按提交缓存，补齐依赖后从后续新提交开始生效。
