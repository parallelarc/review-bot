"""One local, context-aware Codex review per authorized project, MR and head."""

import logging
import re
import subprocess
import threading
import time
from datetime import datetime

from review_bot.paths import REPORTS
from review_bot.projects import Failure, is_draft
from review_bot.publication import delivery, feishu
from review_bot.publication.notes import preferred
from review_bot.review import admission, checks
from review_bot.review.codex import EFFORT, SKILL_REV, ReviewError, run_codex
from review_bot.review.context import Snapshot

log = logging.getLogger("review")
jobs = admission.ReviewQueue()


def history(project, iid, sha, path):
    versions = sorted(
        project.versions(iid, sha), key=lambda v: int(v["id"]), reverse=True
    )
    current = next((v for v in versions if v["head_commit_sha"] == sha), None)
    if not current or not current.get("base_commit_sha"):
        raise ReviewError("version_not_ready")
    earlier = []
    for v in versions:
        old = v["head_commit_sha"]
        if (
            int(v["id"]) >= int(current["id"])
            or old == sha
            or not re.fullmatch("[a-f0-9]{40}", old)
        ):
            continue
        report = preferred(path.parent / f"{old}.md")
        if report.is_file() and report.stat().st_size:
            earlier.append((v, report))
    issues = {}
    for version, current_report in reversed(earlier):
        # Rechecking the same SHA cannot prove that older findings were fixed.
        archived = current_report.with_suffix(".static.md")
        for prefix, report in (("S", archived), ("V", current_report)):
            if not report.is_file():
                continue
            body = report.read_text()
            # Existing Markdown reports predate the structured finding IDs.
            for index, part in enumerate(re.split(r"(?m)^### ", body)[1:], 1):
                heading, _, details = part.partition("\n")
                match = re.match(
                    r"(?:\d+\. )?\[(P[0-3])\] (?:\[([VS]\d+-\d+)\] )?(.+)", heading
                )
                if not match:
                    continue
                key = f"{prefix}{version['id']}-{index}"
                if prefix == "V" and match[2]:
                    key = match[2]
                issues[key] = {
                    "title": match[3],
                    "evidence": details.split("\n## ")[0].strip()[:800],
                }
    return current, earlier[0][0] if earlier else None, issues


def render(result, known, changed, version_id):
    titles = {
        re.sub(r"\W", "", item["title"]).lower(): key for key, item in known.items()
    }
    seen = set()
    sections = {"新增": [], "变化": []}
    for number, item in enumerate(result["issues"], 1):
        status = item["status"]
        title = " ".join(item["title"].split())
        ident = item["id"]
        normalized = re.sub(r"\W", "", title).lower()
        name = item["file"]
        if status == "unchanged" or name not in changed or not normalized:
            continue
        if status == "new":
            if ident in known or normalized in titles:
                continue
            ident = f"V{version_id}-{number}"
            titles[normalized] = ident
            label = "新增"
        else:
            if ident not in known:
                continue
            label = {"fixed": "已修复", "worse": "风险加重", "regressed": "复发"}[
                status
            ]
            title = known[ident]["title"]
        if ident in seen:
            continue
        seen.add(ident)
        section = "新增" if status == "new" else "变化"
        detail = " ".join(item["detail"].split())
        side = "（删除行）" if item.get("side") == "old" else ""
        sections[section].append(
            f"### [{item['priority']}] [{ident}] {title}\n\n"
            f"**{label}** · `{name}:{item['line']}`{side}\n\n{detail}"
        )
    new = "\n\n".join(sections["新增"]) or "未发现有充分证据的新增问题。"
    updates = "\n\n".join(sections["变化"]) or "没有确认的状态变化。"
    return f"## 新增问题\n\n{new}\n\n## 历史问题变化\n\n{updates}\n\n## 总体评估与验证边界\n\n{result['limits']}"


def read_report(path):
    cached = preferred(path)
    return cached.read_text() if cached.is_file() else ""


def inspect_report(project, iid, sha, *, current=True, recovery=False):
    """Keep an unreadable report intact for retry without stopping a scan."""
    path = report_path(project, iid, sha)
    try:
        if recovery:
            if (
                not project.policy.publishes(iid)
                or not path.with_suffix(".pending.md").is_file()
                or path.with_suffix(".sent.md").is_file()
            ):
                return "skip"
        elif not needs_work(project, iid, sha, current=current):
            return "skip"
        read_report(path)
        return "ready"
    except (OSError, UnicodeError) as exc:
        log.error(
            "REPORT_UNREADABLE project=%s mr=%s sha=%s reason=%s",
            project.id,
            iid,
            sha,
            type(exc).__name__,
        )
        return "unreadable"


def review(project, iid, sha, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if "## Docker 验证" in read_report(path):
        return
    if path.is_file():
        backup = path.with_suffix(".static.md")
        if not backup.exists():
            backup.write_bytes(path.read_bytes())
    label = project.policy.title(iid)
    version, previous, known = history(project, iid, sha, path)
    base = version["base_commit_sha"]
    start = base
    mode = "首次全量"
    if previous:
        if previous["base_commit_sha"] == base:
            start = previous["head_commit_sha"]
            mode = "增量"
        else:
            mode = "合并基准变更，重新全量核对"
    repo = Snapshot(project, base, start, sha)
    platform = project.policy.platform
    changed, patch = repo.changes(start, sha)
    docs, omitted = repo.context(base, sha, changed)
    project.require_head(iid, sha)
    log.info(
        "REVIEW_START %s sha=%s mode=%s from=%s files=%d context=%d history=%d",
        label,
        sha,
        mode,
        start,
        len(changed),
        len(docs),
        len(known),
    )
    # A fork grant covers one head. Never execute an earlier fork revision
    # when a failed check needs a comparison against a known baseline.
    comparison = base if project.policy.fork_approvals.get(iid) == sha else start
    proof = checks.evidence(
        repo,
        project.id,
        sha,
        comparison,
        before_send=lambda: project.require_head(iid, sha),
    )
    log.info("DOCKER_CHECKS %s sha=%s status=%s", label, sha, proof["status"])
    verification = proof.copy()
    if "comparison" in proof:
        verification["comparison"] = proof["comparison"].copy()
    for run in (verification, verification.get("comparison")):
        if run and run["status"] in ("环境不可用", "基线验证不可用"):
            reason = run.pop("reason", run["status"])
            log.error(
                "CHECKS_UNAVAILABLE %s sha=%s reason=%s", label, run["sha"], reason
            )
    if changed:
        # Docker checks may finish long after the job was dequeued.
        project.require_head(iid, sha)
        data = {
            "verification": verification,
            "mr": label,
            "mode": mode,
            "changed": changed,
            "patch": patch,
            "context": docs,
            "limited_context": omitted,
            "history": known,
        }
        result = run_codex(data)
        body = render(result, known, changed, version["id"])
        engine = f"OpenAI Codex review-agent · {SKILL_REV[:12]} · effort={EFFORT}"
    else:
        engine = "无净变化，未调用模型"
        body = "两个提交间无文件净变化，未调用模型。"
    kind = "PR" if platform == "GitHub" else "MR"
    header = (
        f"# {label} · {sha[:12]}\n\n"
        f"- 生成时间 {datetime.now().astimezone().isoformat(timespec='seconds')}\n"
        f"- {mode} · {platform} 版本 {version['id']} · {len(changed)} 个文件\n"
        f"- 比较 `{start}` → `{sha}`，{kind} 基准 `{base}`\n"
        f"- 审查方式 {engine}\n"
        f"- 关联历史问题 {len(known)} 项。Docker 验证{proof['status']}。\n"
        f"- 参考文件 {', '.join(docs) or '无'}\n"
    )
    if omitted:
        header += f"- 受上下文长度限制，截取或略过 {', '.join(omitted)}\n"
    if "Binary files " in patch:
        header += "- 二进制文件未做内容审查。\n"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(header + "\n" + body + "\n\n" + checks.section(proof) + "\n")
    tmp.replace(path)
    log.info("REVIEW_DONE %s sha=%s report=%s", label, sha, path)


def report_path(project, iid, sha):
    return REPORTS / str(project.id) / f"mr-{int(iid)}" / f"{sha}.md"


def needs_work(project, iid, sha, *, current=True):
    """Retain scan retries until the report and any note are durable."""
    path = report_path(project, iid, sha)
    policy = project.policy
    if (
        current
        and policy.notifies_feishu(iid)
        and path.with_suffix(".feishu.deferred").is_file()
        and not path.with_suffix(".feishu.json").is_file()
    ):
        return True
    if path.with_suffix(".sent.md").is_file():
        return False
    if not preferred(path).is_file():
        return True
    if policy.provider != "github" or not current:
        return False
    return (
        policy.publish == "queue" or policy.publishes(iid)
    ) and not path.with_suffix(".pending.md").is_file()


def recheck_missing(project, pending, observed, skipped, after):
    # Most of these requests have already closed. Limit detail requests per
    # scan and remember progress even if the provider asks us to back off.
    missing = sorted(pending.keys() - observed, key=lambda i: (int(i) <= after, int(i)))
    unchecked = {iid: pending[iid] for iid in missing}
    for iid in missing[: project.policy.queue_limit]:
        after = int(iid)
        try:
            if project.policy.provider == "github":
                row = project.pull(iid)
                head = row["head"]["sha"]
            else:
                row = project.get(f"/{int(iid)}")
                head = row["sha"]
            allowed = not is_draft(row) and project.policy.trusted(iid, head, row)
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, Failure) and str(exc) in (
                "github_http_404",
                "gitlab_http_404",
            ):
                unchecked.pop(iid)
                skipped.add(iid)
                continue
            log.warning(
                "RECHECK_DEFERRED project=%s mr=%s reason=%s",
                project.id,
                iid,
                str(exc) if isinstance(exc, Failure) else type(exc).__name__,
            )
            if getattr(exc, "retry_seconds", 0) or str(exc) == "gitlab_http_429":
                break
            continue
        unchecked.pop(iid)
        if allowed:
            pending[iid] = head
        else:
            skipped.add(iid)
    return unchecked, after


def plan(project, pending, observed, skipped, *, checkpoint):
    """Build the next checkpoint, including a bounded batch for the worker."""
    pending = {i: h for i, h in pending.items() if project.policy.allows(i)}
    unchecked, after = recheck_missing(
        project, pending, observed, skipped, checkpoint.get("recheck_after", 0)
    )
    for iid in skipped:
        jobs.discard(project, iid)
    candidates, unreadable = [], {}
    for iid, sha in pending.items():
        if iid in skipped or iid in unchecked or not sha:
            continue
        status = inspect_report(project, iid, sha, current=iid in observed)
        if status in ("skip", "unreadable"):
            jobs.discard(project, iid)
            if status == "unreadable":
                unreadable[iid] = sha
            continue
        candidates.append([iid, sha])
    waiting, deferred = jobs.batch(
        project, candidates, unchecked, checkpoint.get("pending", ())
    )
    state = {"pending": waiting}
    if unchecked:
        skipped.update(unchecked)
        state["recheck_after"] = after
        deferred.update(unchecked)
    deferred.update(unreadable)
    if deferred:
        state["deferred"] = deferred
    return state


def enqueue(project, iid, sha, *, recovery=False):
    iid = str(iid)
    if (
        not re.fullmatch("[1-9][0-9]*", iid)
        or not project.policy.allows(iid)
        or not isinstance(sha, str)
        or not re.fullmatch("[a-f0-9]{40}", sha)
    ):
        return
    path = report_path(project, iid, sha)
    status = inspect_report(project, iid, sha, recovery=recovery)
    if status in ("unreadable", "skip"):
        if not recovery:
            jobs.discard(project, iid)
        return
    jobs.submit(project, iid, sha, path, recovery=recovery)


def resume_notes(project, skipped):
    if not project.policy.publish or project.policy.publish == "queue":
        return
    for path in (REPORTS / str(project.id)).glob("mr-*/*.pending.md"):
        iid = path.parent.name.removeprefix("mr-")
        if iid.isdecimal() and iid not in skipped and project.policy.publishes(iid):
            enqueue(project, iid, path.name.removesuffix(".pending.md"), recovery=True)


def worker():
    while True:
        project, iid, sha, path = jobs.get()
        try:
            for attempt in range(1, 4):
                retry_delay = 0
                with admission.EXECUTION_LOCK:
                    step = "REVIEW"
                    try:
                        # The author can switch back to draft while a job is waiting or retrying.
                        project.require_head(iid, sha)
                        review(project, iid, sha, path)
                        comment_url = None
                        can_notify = True
                        if project.policy.publish == "queue" or project.policy.publishes(iid):
                            step = "NOTE"
                            comment_url = delivery.publish(project, iid, sha, path)
                            if (
                                project.policy.publishes(iid)
                                and not path.with_suffix(".sent.md").is_file()
                            ):
                                can_notify = False
                        if can_notify and project.policy.notifies_feishu(iid):
                            step = "FEISHU"
                            feishu.notify(project, iid, sha, path, comment_url=comment_url)
                        break
                    except (
                        Failure,
                        OSError,
                        subprocess.SubprocessError,
                        ReviewError,
                        ValueError,
                        KeyError,
                        TypeError,
                    ) as exc:
                        reason = (
                            str(exc)
                            if isinstance(exc, (ReviewError, Failure))
                            else type(exc).__name__
                        )
                        if reason == "draft_mr":
                            log.info("DRAFT_SKIPPED %s sha=%s", project.policy.title(iid), sha)
                            break
                        if reason in ("untrusted_source", "superseded_head"):
                            if reason == "superseded_head":
                                pending = path.with_suffix(".pending.md")
                                try:
                                    if pending.is_file():
                                        pending.replace(path.with_suffix(".stale.md"))
                                except OSError:
                                    log.error(
                                        "NOTE_STALE_FAILED %s sha=%s",
                                        project.policy.title(iid),
                                        sha,
                                    )
                            log.info(
                                "REVIEW_DEFERRED %s sha=%s reason=%s",
                                project.policy.title(iid),
                                sha,
                                reason,
                            )
                            break
                        if step == "NOTE":
                            log.error(
                                "NOTE_%s project=%s mr=%s sha=%s reason=%s",
                                "PENDING"
                                if path.with_suffix(".pending.md").exists()
                                else "FAILED",
                                project.id,
                                iid,
                                sha,
                                reason,
                            )
                            break
                        if step == "FEISHU":
                            log.error(
                                "FEISHU_FAILED project=%s mr=%s sha=%s reason=%s",
                                project.id,
                                iid,
                                sha,
                                reason,
                            )
                            break
                        if getattr(exc, "retry_seconds", 0):
                            log.warning(
                                "REVIEW_DEFERRED %s sha=%s reason=%s",
                                project.policy.title(iid),
                                sha,
                                reason,
                            )
                            break
                        log.log(
                            logging.WARNING if attempt < 3 else logging.ERROR,
                            "REVIEW_%s %s sha=%s attempt=%d reason=%s",
                            "RETRY" if attempt < 3 else "FAILED",
                            project.policy.title(iid),
                            sha,
                            attempt,
                            reason,
                        )
                        if attempt < 3:
                            retry_delay = 10 * attempt
                if retry_delay:
                    time.sleep(retry_delay)
        finally:
            jobs.task_done()


def start():
    REPORTS.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=worker, daemon=True, name="review").start()
