"""Linux container entry point. Only a dedicated test broker has the Docker group."""

import argparse
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

from review_bot import paths, projects, service
from review_bot.issues import agent as issue_agent
from review_bot.projects import Failure
from review_bot.publication import feishu
from review_bot.review import checks, codex


def serve(channel, profiles, issue_projects=frozenset(), proxy=""):
    while True:
        data, fds, flags, _ = socket.recv_fds(channel, 4096, 4)
        if not data:
            return
        try:
            if flags:
                raise Failure("invalid test request")
            msg = json.loads(data)
            if isinstance(msg, dict) and msg.get("op") == "self_check":
                if fds:
                    raise Failure("invalid self_check request")
                if not issue_projects:
                    raise Failure("no issue projects configured")
                result = issue_agent.run_self_check()
            elif isinstance(msg, dict) and msg.get("op") == "check_image":
                if fds:
                    raise Failure("invalid check_image request")
                pid = msg.get("pid")
                digest = msg.get("digest")
                if (
                    type(pid) not in (int, str)
                    or pid not in profiles
                    or not isinstance(digest, str)
                    or not re.fullmatch("[0-9a-f]{64}", digest)
                ):
                    raise Failure("unconfigured project or invalid lock digest")
                result = issue_agent.check_test_image(pid, digest)
            elif isinstance(msg, dict) and msg.get("op") == "solve":
                if len(fds) != 4:
                    raise Failure("invalid agent request")
                pid = msg.get("pid")
                sha = msg.get("sha")
                digest = msg.get("digest")
                if (
                    type(pid) not in (int, str)
                    or pid not in issue_projects
                    or not isinstance(sha, str)
                    or not re.fullmatch("[0-9a-f]{40}", sha)
                ):
                    raise Failure("unconfigured project or invalid SHA")
                if digest is not None and (
                    not isinstance(digest, str)
                    or not re.fullmatch("[0-9a-f]{64}", digest)
                ):
                    raise Failure("invalid lock digest")
                for fd in fds:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise Failure("invalid agent fd")
                with (
                    os.fdopen(fds[0], "rb", closefd=False) as pack_file,
                    os.fdopen(fds[1], "rb", closefd=False) as payload_file,
                    os.fdopen(fds[2], "rb", closefd=False) as auth_file,
                    os.fdopen(fds[3], "r+b", closefd=False) as result_file,
                ):
                    result = issue_agent.run_agent(
                        pid,
                        sha,
                        digest,
                        pack_file,
                        payload_file,
                        auth_file,
                        result_file,
                        proxy=proxy,
                    )
            else:
                if len(fds) != 1:
                    raise Failure("invalid test request")
                pid, sha, digest = msg
                if (
                    type(pid) not in (int, str)
                    or pid not in profiles
                    or not re.fullmatch("[0-9a-f]{40}", sha)
                ):
                    raise Failure("unconfigured project or invalid SHA")
                profile = profiles[pid]
                if (
                    profile["use_uv_lock"] and not re.fullmatch("[0-9a-f]{64}", digest)
                ) or (not profile["use_uv_lock"] and digest is not None):
                    raise Failure("invalid lock digest")
                if not stat.S_ISREG(os.fstat(fds[0]).st_mode):
                    raise Failure("invalid pack")
                with os.fdopen(fds[0], "rb", closefd=False) as pack:
                    result = checks.run_checks(pid, sha, digest, profile, pack)
        except Failure as exc:
            result = {"failure": str(exc)}
        except (
            TypeError,
            ValueError,
            OSError,
            subprocess.SubprocessError,
            KeyError,
            IndexError,
        ) as exc:
            result = {"failure": "test broker: " + type(exc).__name__}
        finally:
            for fd in fds:
                os.close(fd)
        channel.sendall(json.dumps(result, ensure_ascii=False).encode())


def monitor(pid):
    os.waitpid(pid, 0)
    print("Test broker exited, stopping listener", file=sys.stderr, flush=True)
    os._exit(1)


def start_broker(group, profiles, issue_projects=frozenset(), proxy=""):
    client, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
    pid = os.fork()
    if not pid:
        client.close()
        # Native volumes retain the staging UID. On UID-mapping mounts use a
        # dedicated non-root user. Neither case gets the listener's home group.
        owner = (checks.CONFIG.parent / "trusted-deps").stat().st_uid
        os.setgid(group)
        os.setuid(owner or 65532)
        if os.access(projects.ENV_FILE.parent, os.X_OK):
            raise Failure("test broker must not have access to listener credentials")
        os.environ.clear()
        os.environ.update(HOME="/nonexistent", PATH="/usr/local/bin:/usr/bin:/bin")
        serve(server, profiles, issue_projects=issue_projects, proxy=proxy)
        raise SystemExit(0)
    server.close()
    checks.BROKER = client
    return pid


def check_codex():
    try:
        codex.review_prompt({})
    except codex.ReviewError as exc:
        raise SystemExit(
            f"内置 review-agent 校验失败 ({exc})，请重新构建镜像。"
        ) from None
    try:
        # The CLI can report a successful login even for an empty JSON object.
        with (Path.home() / ".codex/auth.json").open("rb") as file:
            auth = json.load(file)
        if not isinstance(auth, dict) or not auth:
            raise ValueError
        subprocess.run(
            ["codex", "login", "status"],
            check=True,
            timeout=30,
            capture_output=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit(
            "Codex 登录检查失败，请重新登录并核对 CODEX_AUTH_FILE。"
        ) from None


def check_projects(policies, profiles):
    for path in (paths.DATA, paths.LOG.parent, paths.REPORTS):
        if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
            raise SystemExit(f"目录不可读写，请核对挂载目录的属主和权限 {path}")

    failed = False
    for policy in policies:
        stage = "project"
        try:
            project = policy.resolve()
            project.check()
            if policy.has_feature("feishu"):
                stage = "feishu"
                feishu.check(policy)
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            # Provider responses and transport errors can contain sensitive data.
            reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
            if reason == "bot_env_needs_private_permissions":
                hint = "确认 .env 与 projects.toml 属主一致，执行 chmod 600 .env"
            elif stage == "feishu" or reason.startswith(("feishu_", "invalid_feishu_")):
                app_id_key, app_secret_key, receive_id_key = feishu.env_keys(policy)
                hint = (
                    f"核对 feishu_host、feishu_receive_id_type、"
                    f"{app_id_key}、{app_secret_key} 和 {receive_id_key}"
                )
            elif policy.provider == "github":
                hint = f"核对项目路径、编号、GITHUB_TOKEN_{policy.project_id} 和 github_bot_login"
                if policy.webhook:
                    hint += f"，以及 GITHUB_WEBHOOK_SECRET_{policy.project_id}"
            else:
                hint = f"核对 GITLAB_HOST、项目路径、编号和项目令牌 GITLAB_BOT_TOKEN_{policy.project_id}"
            print(f"{policy.label} 检查失败 ({reason})，请{hint}。", file=sys.stderr)
            failed = True
            continue
        print(
            f"{policy.path} id={project.id} features={','.join(policy.features) or 'none'} "
            f"review={policy.review_mrs if policy.auto_review else 'off'} "
            f"publish={policy.publish or 'off'} checks={policy.key in profiles} "
            f"queue_limit={policy.queue_limit} fork_approvals={len(policy.fork_approvals)}"
        )
        profile = profiles.get(policy.key)
        if profile and profile.get("use_uv_lock"):
            try:
                branch, head, digest = project.default_lock_digest()
                if digest:
                    ready, tag = issue_agent.has_test_image(project.id, digest)
                    if not ready:
                        cache_repo = paths.DATA / "git" / f"{project.id}.git"
                        cached = (
                            cache_repo.is_dir()
                            and subprocess.run(
                                [
                                    "/usr/bin/git",
                                    "cat-file",
                                    "-e",
                                    f"{head}^{{commit}}",
                                ],
                                cwd=cache_repo,
                                capture_output=True,
                                timeout=10,
                                check=False,
                            ).returncode
                            == 0
                        )
                        if cached:
                            hint = f"请运行: ./bot prepare {project.id} {head} [私有依赖目录]"
                        else:
                            hint = (
                                "本地 Git 缓存尚未包含该提交，请先运行服务同步缓存后再执行: "
                                f"./bot prepare {project.id} {head} [私有依赖目录]"
                            )
                        print(
                            f"⚠️  {policy.path} 默认分支 {branch} ({head[:12]}) 的 uv.lock 依赖镜像未就绪 "
                            f"({tag})，{hint}",
                            file=sys.stderr,
                        )
            except (Failure, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                pass
    if failed:
        raise SystemExit(1)


def start():
    parser = argparse.ArgumentParser(prog="review-bot", allow_abbrev=False)
    parser.add_argument(
        "--check", action="store_true", help="check connections and exit"
    )
    args = parser.parse_args()
    if not Path("/.dockerenv").exists():
        parser.error("Run Review Bot with Docker Compose")
    os.umask(0o077)
    home = projects.ENV_FILE.parent.stat()
    if home.st_uid or not home.st_gid or stat.S_IMODE(home.st_mode) != 0o710:
        raise Failure("require a private listener home in the image")
    config = projects.CONFIG.stat()
    # OrbStack reports host-owned bind mounts as the current effective user.
    uid, gid = config.st_uid or 10001, config.st_gid or 10001
    os.setgroups([])
    os.setegid(gid)
    os.seteuid(uid)
    try:
        policies = projects.load()
    except (tomllib.TOMLDecodeError, UnicodeError):
        raise SystemExit("请检查 projects.toml 的 TOML 语法和 UTF-8 编码。") from None
    except OSError:
        raise SystemExit("无法读取 projects.toml，请检查文件类型和权限。") from None
    except (ValueError, TypeError) as exc:
        raise SystemExit(f"请检查 projects.toml 和 .env 中的配置 ({exc})") from None
    engine_path = Path("/var/run/docker.sock")
    try:
        engine = engine_path.stat()
    except OSError as exc:
        raise Failure("require mounted Docker socket /var/run/docker.sock") from exc
    if (
        not stat.S_ISSOCK(engine.st_mode)
        or uid == engine.st_uid
        or engine.st_gid in (gid, home.st_gid)
        or engine.st_mode & 0o002
    ):
        raise Failure(
            "require a non-root config owner without Docker socket access"
        )
    profiles = {}
    if checks.CONFIG.is_file():
        try:
            all_checks = checks.load_config()
            profiles = {
                p.key: all_checks[str(p.key)]
                for p in policies
                if (p.auto_review or p.auto_issues) and str(p.key) in all_checks
            }
        except ValueError as exc:
            if str(exc) == "legacy_checks_require_enabled_flag":
                raise SystemExit(
                    "检测到旧版 checks.toml 未显式确认代码执行权限。"
                    "如需启用容器测试，请在 checks.toml 顶部添加 enabled = true；"
                    "如需保持停用，请添加 enabled = false 或清空 checks.toml。"
                ) from None
            raise SystemExit(
                "请检查 checks.toml 的权限、TOML 语法和测试配置。"
            ) from None
        except OSError:
            raise SystemExit(
                "请检查 checks.toml 的权限、TOML 语法和测试配置。"
            ) from None

    checks.set_profiles(profiles)
    issue_projects = {p.key for p in policies if p.auto_issues}
    os.seteuid(0)
    broker = (
        start_broker(
            engine.st_gid,
            profiles,
            issue_projects=issue_projects,
            proxy=os.environ.get("CODEX_HTTPS_PROXY", ""),
        )
        if (profiles or issue_projects)
        else None
    )
    # Grant traversal only after the broker has forked, even if the broker
    # shares the host UID needed to read private dependencies.
    os.setgroups([home.st_gid])
    os.setgid(gid)
    os.setuid(uid)
    if os.access(engine_path, os.W_OK):
        raise Failure("listener must not have Docker socket access")
    if broker is not None and not args.check:
        threading.Thread(target=monitor, args=(broker,), daemon=True).start()

    if any(p.auto_review or p.auto_issues for p in policies):
        check_codex()
        if args.check:
            print("Codex 登录状态检查通过")
    if args.check:
        try:
            if issue_projects:
                try:
                    issue_agent.self_check()
                except (Failure, OSError, ValueError) as exc:
                    raise SystemExit(
                        f"一次性 Issue Agent 容器自检失败 ({exc})，请重新构建镜像并核对 Docker 运行环境。"
                    ) from None
                print("一次性 Issue Agent 容器自检通过")
            check_projects(policies, profiles)
        finally:
            if checks.BROKER is not None:
                checks.BROKER.close()
                checks.BROKER = None
            if broker is not None:
                os.waitpid(broker, 0)
        return
    service.main(policies)


if __name__ == "__main__":
    try:
        start()
    except Failure as exc:
        raise SystemExit(str(exc)) from None
