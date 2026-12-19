"""Watch assigned issues, manage multi-turn clarifications, and deliver verified PRs/MRs."""

import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from review_bot.issues import agent, workspace
from review_bot.issues.messages import (
    MAX_CLARIFY_ROUNDS,
    check_outbound_field,
    format_blocked_comment,
    format_clarify_comment,
    format_done_comment,
    format_pr_body,
    marker_pattern,
    recover_from_comments,
)
from review_bot.issues.queue import IssueQueue
from review_bot.paths import DATA, REPORTS
from review_bot.projects import Failure
from review_bot.publication import feishu
from review_bot.review import admission, checks

log = logging.getLogger("review.issues")
MAX_FIX_ROUNDS = 2
MAX_CONSECUTIVE_FAILURES = 3
RETRY_BACKOFF_SECONDS = (300, 900, 2700)
MAX_CONTEXT_COMMENTS = 20
MAX_COMMENT_CHARS = 4000
ACK_EMOJI = "eyes"
FINGERPRINT_PREFIX = "v2:"
STATE_LOCK = threading.Lock()
jobs = IssueQueue(data_dir=lambda: DATA)


@dataclass(frozen=True)
class IssueTurn:
    """Cohesive per-attempt issue context replacing long positional parameter lists."""

    project: object
    iid: str
    bot_id: object
    rounds: int
    conv_fp: str
    seen_cid: int
    issue_fp: str | None = None


@dataclass(frozen=True)
class DeliverySpec:
    """Verified candidate commit and PR/MR metadata ready for delivery or crash recovery."""

    turn: IssueTurn
    candidate: object
    commit_sha: str
    default_branch: str
    branch: str
    pr_title: str
    pr_body: str
    summary: str
    checks_status: str
    changed_files: list


class _LiveChangedAbort(Exception):
    """Internal control-flow signal when an issue changes while waiting on a lock."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status


@contextmanager
def issue_lock(folder):
    """Process-lifetime exclusive lock automatically released by the OS on crash/restart."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_file = folder / ".issue.lock"
    with lock_file.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def state_path(project):
    return DATA / f"{project.id}-issues.json"


def _read_state_unlocked(path):
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"issues": {}}
    except OSError as exc:
        raise Failure("issue_state_unreadable") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise Failure("issue_state_unreadable") from exc
    if not isinstance(data, dict) or not isinstance(data.get("issues"), dict):
        raise Failure("issue_state_unreadable")
    return data


def _write_state_unlocked(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".issues-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(state, sort_keys=True, ensure_ascii=False) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_state(project):
    path = state_path(project)
    with STATE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            return _read_state_unlocked(path)


def update_state(project, updater):
    """Atomically read, merge and persist issue state under both thread and file locks."""
    path = state_path(project)
    with STATE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = _read_state_unlocked(path)
            result = updater(state)
            _write_state_unlocked(path, state)
            return result


def issue_text(issue):
    title = str(issue.get("title") or "")
    body = str(issue.get("body") if "body" in issue else issue.get("description") or "")
    return title, body


def issue_fingerprint(issue):
    title, body = issue_text(issue)
    return hashlib.sha256(f"{title}\0{body}".encode("utf-8")).hexdigest()


def comment_author_id(project, comment):
    return project.policy.author_id(comment)


def comment_author_name(project, comment):
    return project.policy.author_name(comment)


def comment_body(comment):
    return str(comment.get("body") or "")


def _cid_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def is_trusted_issue_author(project, issue, bot_id, *, member_cache=None):
    """Verify whether the issue author is a trusted collaborator/member."""
    uid = comment_author_id(project, issue)
    if uid is None:
        return False
    if uid == bot_id:
        return True
    member_cache = {} if member_cache is None else member_cache
    if uid not in member_cache:
        member_cache[uid] = project.is_trusted_commenter(issue, bot_id)
    return bool(member_cache[uid])


def legacy_conversation_fingerprint(issue, replies):
    """Pre-v2 unversioned fingerprint (always included raw title and body)."""
    title, body = issue_text(issue)
    parts = [title, body]
    for c in sorted(replies, key=lambda row: _cid_int(row.get("id"))):
        parts.append(f"{c.get('id')}\x1f{comment_body(c)}")
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def conversation_fingerprint(issue, replies, *, include_issue_text=True):
    """Versioned fingerprint over trusted issue inputs: title/body (if trusted) + trusted replies."""
    if include_issue_text:
        title, body = issue_text(issue)
        parts = [title, body]
    else:
        parts = ["untrusted-issue-body"]
    for c in sorted(replies, key=lambda row: _cid_int(row.get("id"))):
        parts.append(f"{c.get('id')}\x1f{comment_body(c)}")
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()
    return FINGERPRINT_PREFIX + digest


def is_open_and_assigned(project, issue, bot_id):
    if issue.get("state") != project.policy.open_state:
        return False
    if issue.get("confidential"):
        return False
    assignees = issue.get("assignees") or []
    return any(isinstance(a, dict) and a.get("id") == bot_id for a in assignees)


def trusted_comments(project, comments, bot_id, *, member_cache=None):
    """Return only comments authored by authorized repository collaborators/members."""
    member_cache = {} if member_cache is None else member_cache
    trusted = []
    for c in comments:
        uid = comment_author_id(project, c)
        if uid is None or uid == bot_id:
            continue
        if uid not in member_cache:
            member_cache[uid] = project.is_trusted_commenter(c, bot_id)
        if member_cache[uid]:
            trusted.append(c)
    return trusted


def merge_record(saved, recovered):
    if not saved:
        return dict(recovered) if recovered else None
    if not recovered:
        return dict(saved)
    if recovered.get("status") == "pr_opened":
        return {**saved, **recovered}
    if saved.get("status") in ("delivering", "pr_pending_comment", "pr_opened"):
        return dict(saved)
    if _cid_int(recovered.get("last_comment_id")) > _cid_int(
        saved.get("last_comment_id")
    ):
        merged = {**saved, **recovered}
        # If an older remote marker carried no fingerprint, drop stale pre-crash fingerprints
        # so the already-answered reply is not re-executed in a loop.
        if "conv_fingerprint" not in recovered:
            merged.pop("conv_fingerprint", None)
            merged.pop("retry_conv_fingerprint", None)
            merged.pop("attempted_conv_fingerprint", None)
        return merged
    return dict(saved)


def _latest_trusted_cid(replies):
    return max((_cid_int(c.get("id")) for c in replies), default=0)


def _is_legacy_v1_fp(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _migrate_legacy_fingerprint_if_unchanged(
    rec, conv_fp, replies, *, legacy_fp=None
):
    """Migrate pre-v2 64-hex fingerprints in-place using exact prior-format digests."""
    if not rec:
        return False
    saved = rec.get("conv_fingerprint")
    if not _is_legacy_v1_fp(saved):
        return False
    valid_prior = {conv_fp.removeprefix(FINGERPRINT_PREFIX)}
    if legacy_fp is not None:
        valid_prior.add(legacy_fp)
    if "approved_title" in rec and "approved_body" in rec:
        valid_prior.add(
            legacy_conversation_fingerprint(
                {"title": rec["approved_title"], "body": rec["approved_body"]},
                replies,
            )
        )
    if saved in valid_prior:
        rec["conv_fingerprint"] = conv_fp
        return True
    return False


def _has_requirement_change(rec, conv_fp, replies, *, legacy_fp=None):
    if _migrate_legacy_fingerprint_if_unchanged(
        rec, conv_fp, replies, legacy_fp=legacy_fp
    ):
        return False
    saved_conv = rec.get("conv_fingerprint")
    if saved_conv:
        return saved_conv != conv_fp
    watermark = max(
        _cid_int(rec.get("last_comment_id")),
        _cid_int(rec.get("seen_comment_id")),
    )
    return any(_cid_int(c.get("id")) > watermark for c in replies)


def _pin_approved_issue_text(rec, issue, trusted_author):
    """Snapshot the initially assigned issue title/body for untrusted authors."""
    cur = dict(rec or {})
    if trusted_author:
        return cur
    if "approved_title" not in cur or "approved_body" not in cur:
        title, body = issue_text(issue)
        cur["approved_title"] = title
        cur["approved_body"] = body
        cur["approved_issue_fp"] = issue_fingerprint(issue)
    elif "approved_issue_fp" not in cur:
        cur["approved_issue_fp"] = hashlib.sha256(
            f"{cur['approved_title']}\0{cur['approved_body']}".encode("utf-8")
        ).hexdigest()
    return cur


def _effective_issue_text(issue, rec, trusted_author):
    if not trusted_author and rec and "approved_title" in rec and "approved_body" in rec:
        return str(rec["approved_title"]), str(rec["approved_body"])
    return issue_text(issue)


def _is_provider_wide_error(exc):
    reason = str(exc).lower()
    return any(
        token in reason
        for token in (
            "rate_limit",
            "429",
            "401",
            "403",
            "network",
            "timeout",
            "tls",
            "unreachable",
            "mismatch",
        )
    )


def scan(project):
    """Discover assigned issues and enqueue new assignments, replies, or pending deliveries."""
    if not project.policy.auto_issues:
        return 0
    project.verify()
    bot = project.identity()
    bot_id = bot["id"]
    assigned = project.assigned_issues(bot)
    seen = set()
    member_cache = {}
    snapshots = {}
    complete_scan = True
    for issue in assigned:
        iid = project.policy.issue_id(issue)
        if not is_open_and_assigned(project, issue, bot_id):
            continue
        seen.add(iid)
        try:
            comments = project.issue_comments(iid)
            recovered = recover_from_comments(project, iid, comments, bot_id)
            replies = trusted_comments(
                project, comments, bot_id, member_cache=member_cache
            )
            trusted_author = is_trusted_issue_author(
                project, issue, bot_id, member_cache=member_cache
            )
            conv_fp = conversation_fingerprint(
                issue, replies, include_issue_text=trusted_author
            )
            legacy_fp = legacy_conversation_fingerprint(issue, replies)
        except Failure as exc:
            complete_scan = False
            if _is_provider_wide_error(exc):
                log.warning(
                    "ISSUE_SCAN_ABORT project=%s #%s reason=%s",
                    project.id,
                    iid,
                    exc,
                )
                break
            log.warning(
                "ISSUE_SCAN_ITEM_ERROR project=%s #%s reason=%s",
                project.id,
                iid,
                exc,
            )
            continue
        except (OSError, ValueError, KeyError, TypeError) as exc:
            complete_scan = False
            log.warning(
                "ISSUE_SCAN_ITEM_ERROR project=%s #%s error=%s",
                project.id,
                iid,
                type(exc).__name__,
            )
            continue
        snapshots[iid] = (issue, conv_fp, legacy_fp, trusted_author, recovered, replies)

    def _merge(state):
        records = state["issues"]
        candidates = []
        now = time.time()
        for iid, (
            issue,
            conv_fp,
            legacy_fp,
            trusted_author,
            recovered,
            replies,
        ) in snapshots.items():
            rec = merge_record(records.get(iid), recovered)
            if rec:
                rec = _pin_approved_issue_text(rec, issue, trusted_author)
                records[iid] = rec
            if rec and rec.get("status") == "pr_opened":
                continue
            is_active = jobs.active == (project.id, iid)
            latest_cid = _latest_trusted_cid(replies)
            stale_active_snapshot = is_active and (latest_cid or 0) < int(
                (rec or {}).get("attempted_seen_comment_id") or 0
            )
            if rec is None or not rec.get("status"):
                pinned = _pin_approved_issue_text(rec, issue, trusted_author)
                seen_new = (
                    pinned.get("pending_conv_fingerprint")
                    or pinned.get("retry_conv_fingerprint")
                )
                if seen_new != conv_fp and not stale_active_snapshot:
                    pinned.pop("retry_after", None)
                    pinned.pop("paused", None)
                    pinned["failures"] = 0
                    pinned["pending_conv_fingerprint"] = conv_fp
                    if not is_active:
                        pinned.pop("attempted_conv_fingerprint", None)
                        pinned["retry_conv_fingerprint"] = conv_fp
                elif not is_active:
                    pinned.setdefault("retry_conv_fingerprint", conv_fp)
                records[iid] = pinned
                if pinned.get("retry_after", 0) > now or pinned.get("paused"):
                    continue
                candidates.append((iid, f"new:{conv_fp[-12:]}"))
                continue
            changed = _has_requirement_change(
                rec, conv_fp, replies, legacy_fp=legacy_fp
            )
            status = rec.get("status")
            seen_target = (
                rec.get("pending_conv_fingerprint")
                or rec.get("retry_conv_fingerprint")
            )
            if status in ("delivering", "pr_pending_comment"):
                fresh_change = (
                    changed and seen_target != conv_fp and not stale_active_snapshot
                )
                if not fresh_change and (
                    rec.get("paused") or rec.get("retry_after", 0) > now
                ):
                    continue
                if fresh_change:
                    rec.pop("retry_after", None)
                    rec.pop("paused", None)
                    rec["failures"] = 0
                    rec["pending_conv_fingerprint"] = conv_fp
                    if not is_active:
                        rec.pop("attempted_conv_fingerprint", None)
                        rec["retry_conv_fingerprint"] = conv_fp
                    if status == "pr_pending_comment":
                        rec["conv_fingerprint"] = conv_fp
                        rec["seen_comment_id"] = latest_cid
                candidates.append((iid, f"resume:{status}:{conv_fp[-12:]}"))
                continue
            if status == "retrying":
                baseline_fp = (
                    seen_target
                    or rec.get("attempted_conv_fingerprint")
                    or rec.get("ack_conv_fingerprint")
                    or rec.get("conv_fingerprint")
                )
                if baseline_fp and _is_legacy_v1_fp(baseline_fp):
                    if baseline_fp in (
                        conv_fp.removeprefix(FINGERPRINT_PREFIX),
                        legacy_fp,
                    ):
                        baseline_fp = conv_fp
                        if not is_active:
                            rec["retry_conv_fingerprint"] = conv_fp
                if baseline_fp is None:
                    if not is_active:
                        rec["retry_conv_fingerprint"] = conv_fp
                    retry_changed = False
                else:
                    retry_changed = (
                        baseline_fp != conv_fp and not stale_active_snapshot
                    )
                if not retry_changed and rec.get("retry_after", 0) > now:
                    continue
                if retry_changed:
                    rec.pop("retry_after", None)
                    rec["failures"] = 0
                    rec["pending_conv_fingerprint"] = conv_fp
                    if not is_active:
                        rec.pop("attempted_conv_fingerprint", None)
                        rec["retry_conv_fingerprint"] = conv_fp
                candidates.append((iid, f"retry:{conv_fp[-12:]}"))
                continue
            if changed:
                fresh_change = seen_target != conv_fp and not stale_active_snapshot
                if fresh_change:
                    rec.pop("retry_after", None)
                    rec.pop("paused", None)
                    rec["failures"] = 0
                    rec["pending_conv_fingerprint"] = conv_fp
                    if not is_active:
                        rec.pop("attempted_conv_fingerprint", None)
                        rec["retry_conv_fingerprint"] = conv_fp
                # Do NOT advance conv_fingerprint or seen_comment_id here; process() advances watermarks once handled.
                candidates.append((iid, f"update:{conv_fp[-12:]}"))
        return candidates, list(records.keys())

    candidates, known_ids = update_state(project, _merge)
    if complete_scan:
        for old_iid in known_ids:
            if old_iid not in seen:
                jobs.discard(project, old_iid)
    queued = jobs.submit_batch(project, candidates, partial=not complete_scan)
    if queued:
        log.info(
            "ISSUE_SCAN project=%s assigned=%d enqueued=%d",
            project.id,
            len(seen),
            queued,
        )
    return len(seen)


def _conversation_payload(
    project,
    iid,
    issue,
    rec,
    trusted_author,
    comments,
    trusted,
    bot_id,
    base_branch,
    base_sha,
    rounds,
):
    title, body = _effective_issue_text(issue, rec, trusted_author)
    trusted_ids = {str(c["id"]) for c in trusted}
    eligible = []
    for c in comments:
        cid = str(c["id"])
        uid = comment_author_id(project, c)
        if uid == bot_id:
            role = "bot"
        elif cid in trusted_ids:
            role = "maintainer"
        else:
            continue
        eligible.append(
            {
                "id": cid,
                "role": role,
                "author": comment_author_name(project, c),
                "body": agent.redact_sensitive(comment_body(c))[:MAX_COMMENT_CHARS],
            }
        )
    return {
        "repository": project.policy.path,
        "platform": project.policy.platform,
        "issue_number": int(iid),
        "default_branch": base_branch,
        "base_sha": base_sha,
        "clarification_round": rounds,
        "max_clarification_rounds": MAX_CLARIFY_ROUNDS,
        "title": agent.redact_sensitive(title)[:500],
        "body": agent.redact_sensitive(body)[:20000],
        "comments": eligible[-MAX_CONTEXT_COMMENTS:],
    }


def _redact_proof(proof):
    sanitized = {
        "status": proof.get("status", ""),
        "sha": proof.get("sha", ""),
        "runs": [],
    }
    for run in proof.get("runs") or []:
        sanitized["runs"].append(
            {
                "command": agent.redact_sensitive(str(run.get("command") or ""))[:200],
                "exit": run.get("exit", 1),
                "output": agent.redact_sensitive(str(run.get("output") or ""))[-4000:],
            }
        )
    return sanitized


def _save_issue_record(project, iid, record):
    key = str(int(iid))

    def _put(state):
        prev = state["issues"].get(key) or {}
        merged = dict(record)
        for pinned in ("approved_title", "approved_body", "approved_issue_fp"):
            if pinned in prev and pinned not in merged:
                merged[pinned] = prev[pinned]
        if "last_comment_id" in prev and _cid_int(prev["last_comment_id"]) > _cid_int(
            merged.get("last_comment_id")
        ):
            merged["last_comment_id"] = prev["last_comment_id"]
        state["issues"][key] = merged

    update_state(project, _put)


def _pause_on_issue_text_change(turn):
    """Persist a durable paused state when untrusted issue text changes mid-run."""
    key = str(int(turn.iid))

    def _pause(state):
        cur = dict(state["issues"].get(key) or {})
        if cur.get("status") == "pr_opened":
            return
        if cur.get("status") == "delivering":
            cur["paused"] = True
        elif cur.get("status") not in ("waiting_reply", "blocked", "pr_pending_comment"):
            cur["status"] = "blocked"
        cur["conv_fingerprint"] = turn.conv_fp
        cur["retry_conv_fingerprint"] = turn.conv_fp
        cur["seen_comment_id"] = turn.seen_cid
        cur["last_error"] = "issue_text_changed_awaiting_trusted_reply"
        state["issues"][key] = cur

    update_state(turn.project, _pause)


def _archive(project, iid, name, text):
    folder = REPORTS / str(project.id) / f"issue-{int(iid)}"
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=folder, prefix=".art-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(tmp_name, folder / name)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _verify_repo_and_bot(project, bot_id):
    project.verify()
    live_bot = project.identity()
    if str(live_bot["id"]) != str(bot_id):
        raise Failure("bot_identity_changed")


def _check_live_unchanged(project, iid, bot_id, expected_conv_fp, *, expected_issue_fp=None):
    """Verify issue is open, non-confidential, assigned, and neither trusted conv nor raw body changed mid-run."""
    live = project.issue(iid)
    if not is_open_and_assigned(project, live, bot_id):
        return "unassigned_or_closed"
    comments = project.issue_comments(iid)
    member_cache = {}
    replies = trusted_comments(project, comments, bot_id, member_cache=member_cache)
    trusted_author = is_trusted_issue_author(
        project, live, bot_id, member_cache=member_cache
    )
    if (
        conversation_fingerprint(live, replies, include_issue_text=trusted_author)
        != expected_conv_fp
    ):
        return "requirements_changed"
    if expected_issue_fp is not None and issue_fingerprint(live) != expected_issue_fp:
        return "issue_text_changed"
    return "ok"


def _handle_live_change(turn, status):
    if status == "requirements_changed":
        jobs.submit(turn.project, turn.iid, f"changed:{time.time_ns()}")
    elif status == "issue_text_changed":
        _pause_on_issue_text_change(turn)


def _abort_if_live_changed(turn):
    status = _check_live_unchanged(
        turn.project,
        turn.iid,
        turn.bot_id,
        turn.conv_fp,
        expected_issue_fp=turn.issue_fp,
    )
    if status != "ok":
        _handle_live_change(turn, status)
        raise _LiveChangedAbort(status)


def _post_comment(project, iid, body, bot_id):
    return project.post_issue_comment(iid, body, bot_id=bot_id)


def _record_attempt_start(project, iid, base_rec, issue, trusted_author, conv_fp):
    def _mark(state):
        merged = {**(base_rec or {}), **(state["issues"].get(iid) or {})}
        if base_rec and "last_comment_id" in base_rec:
            if _cid_int(base_rec["last_comment_id"]) > _cid_int(
                merged.get("last_comment_id")
            ):
                merged.update(base_rec)
        cur = _pin_approved_issue_text(merged, issue, trusted_author)
        cur["attempted_conv_fingerprint"] = conv_fp
        cur["retry_conv_fingerprint"] = conv_fp
        if cur.get("pending_conv_fingerprint") == conv_fp:
            cur.pop("pending_conv_fingerprint", None)
        state["issues"][iid] = cur
        return cur

    return update_state(project, _mark)


def _acknowledge_start(project, iid, rec, conv_fp, seen_cid):
    """Add an idempotent emoji reaction on the issue (or new trusted reply) when starting work."""
    if rec and rec.get("ack_conv_fingerprint") == conv_fp:
        return
    last_bot_cid = _cid_int((rec or {}).get("last_comment_id"))
    comment_id = seen_cid if seen_cid and seen_cid > last_bot_cid else None
    try:
        project.react_issue(iid, ACK_EMOJI, comment_id=comment_id)
    except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
        log.warning(
            "ISSUE_ACK_FAILED project=%s #%s reason=%s",
            project.id,
            iid,
            exc if isinstance(exc, Failure) else type(exc).__name__,
        )
        return

    def _mark_ack(state):
        cur = dict(state["issues"].get(iid) or {})
        cur["ack_conv_fingerprint"] = conv_fp
        state["issues"][iid] = cur

    update_state(project, _mark_ack)
    log.info(
        "ISSUE_ACK project=%s #%s emoji=%s target=%s",
        project.id,
        iid,
        ACK_EMOJI,
        f"comment:{comment_id}" if comment_id else "issue",
    )


def _handle_clarify(turn, result):
    status = _check_live_unchanged(
        turn.project,
        turn.iid,
        turn.bot_id,
        turn.conv_fp,
        expected_issue_fp=turn.issue_fp,
    )
    if status != "ok":
        _handle_live_change(turn, status)
        log.info(
            "ISSUE_SKIPPED project=%s #%s %s_before_reply",
            turn.project.id,
            turn.iid,
            status,
        )
        return
    if turn.rounds >= MAX_CLARIFY_ROUNDS:
        reason = (
            f"已完成 {MAX_CLARIFY_ROUNDS} 轮需求澄清，仍有未确认的细节："
            + "；".join(result["questions"])
        )
        _handle_blocked(turn, reason)
        return
    next_round = turn.rounds + 1
    body = format_clarify_comment(
        turn.project,
        turn.iid,
        next_round,
        result["summary"],
        result["questions"],
        conv_fp=turn.conv_fp,
    )
    cid, _ = _post_comment(turn.project, turn.iid, body, turn.bot_id)
    _save_issue_record(
        turn.project,
        turn.iid,
        {
            "status": "waiting_reply",
            "rounds": next_round,
            "last_comment_id": cid,
            "seen_comment_id": turn.seen_cid,
            "conv_fingerprint": turn.conv_fp,
            "failures": 0,
        },
    )
    _archive(turn.project, turn.iid, f"clarify-r{next_round}.md", body + "\n")
    feishu.notify_issue(
        turn.project,
        turn.iid,
        "clarify",
        dedupe_suffix=f"r{next_round}-{cid}",
        summary=result["summary"],
        questions=result["questions"],
        round_num=next_round,
        max_rounds=MAX_CLARIFY_ROUNDS,
    )
    log.info(
        "ISSUE_CLARIFY project=%s #%s round=%d comment=%s",
        turn.project.id,
        turn.iid,
        next_round,
        cid,
    )


def _handle_blocked(turn, reason, *, archive_prefix="blocked"):
    status = _check_live_unchanged(
        turn.project,
        turn.iid,
        turn.bot_id,
        turn.conv_fp,
        expected_issue_fp=turn.issue_fp,
    )
    if status != "ok":
        _handle_live_change(turn, status)
        return
    body = format_blocked_comment(
        turn.project, turn.iid, reason, conv_fp=turn.conv_fp
    )
    cid, _ = _post_comment(turn.project, turn.iid, body, turn.bot_id)
    _save_issue_record(
        turn.project,
        turn.iid,
        {
            "status": "blocked",
            "rounds": turn.rounds,
            "last_comment_id": cid,
            "seen_comment_id": turn.seen_cid,
            "conv_fingerprint": turn.conv_fp,
            "failures": 0,
        },
    )
    _archive(turn.project, turn.iid, f"{archive_prefix}-{cid}.md", body + "\n")
    feishu.notify_issue(
        turn.project,
        turn.iid,
        "blocked",
        dedupe_suffix=cid,
        summary=reason,
    )
    log.info(
        "ISSUE_BLOCKED project=%s #%s comment=%s", turn.project.id, turn.iid, cid
    )


def _finish_pending_comment(project, iid, bot_id, rec):
    """Verify the PR still matches the tested commit and post only the missing completion comment."""
    comments = project.issue_comments(iid)
    recovered = recover_from_comments(project, iid, comments, bot_id)
    if recovered and recovered.get("status") == "pr_opened":
        updated = {**rec, **recovered, "failures": 0}
        for stale_key in ("done_body", "paused", "retry_after", "retry_conv_fingerprint"):
            updated.pop(stale_key, None)
        _save_issue_record(project, iid, updated)
        return
    live = project.issue(iid)
    if not is_open_and_assigned(project, live, bot_id):
        log.info(
            "ISSUE_SKIPPED project=%s #%s unassigned_before_done_comment",
            project.id,
            iid,
        )
        return
    if rec.get("commit_sha") and rec.get("default_branch"):
        project.verify_pull_request(
            rec["pr_number"], rec["branch"], rec["commit_sha"], rec["default_branch"]
        )
    done_body = rec.get("done_body") or format_done_comment(
        project,
        iid,
        rec["pr_title"],
        rec["pr_url"],
        rec["branch"],
        rec["summary"],
        rec["checks_status"],
    )
    cid, _ = _post_comment(project, iid, done_body, bot_id)
    final = {
        "status": "pr_opened",
        "rounds": rec.get("rounds", 0),
        "last_comment_id": cid,
        "seen_comment_id": rec.get("seen_comment_id", 0),
        "conv_fingerprint": rec.get("conv_fingerprint", ""),
        "pr_number": rec["pr_number"],
        "pr_url": rec["pr_url"],
        "branch": rec["branch"],
        "commit_sha": rec.get("commit_sha", ""),
        "default_branch": rec.get("default_branch", ""),
        "files": rec.get("files", []),
        "failures": 0,
    }
    _save_issue_record(project, iid, final)
    _archive(
        project,
        iid,
        f"done-{rec['branch'].replace('/', '_')}.md",
        done_body + "\n",
    )
    feishu.notify_issue(
        project,
        iid,
        "done",
        dedupe_suffix=rec["branch"],
        summary=rec.get("summary") or "已完成实现并提交变更请求。",
        pr_url=rec["pr_url"],
        pr_title=rec.get("pr_title") or "",
        branch=rec["branch"],
        checks_status=rec.get("checks_status") or "",
    )
    log.info(
        "ISSUE_DONE project=%s #%s branch=%s pr=%s url=%s",
        project.id,
        iid,
        rec["branch"],
        rec["pr_number"],
        rec["pr_url"],
    )


def _find_existing_pr(project, branch, commit_sha, default_branch):
    """Return (number, url, state) for any matching open/closed/merged PR or MR."""
    has_class_finder = callable(getattr(type(project), "find_any_pull_request", None))
    finder = getattr(project, "find_any_pull_request", None)
    if callable(finder):
        res = finder(branch, expected_sha=commit_sha, target_branch=default_branch)
        if isinstance(res, tuple) and len(res) == 3:
            return res
        if has_class_finder:
            return None
    found = project.find_pull_request(
        branch, expected_sha=commit_sha, target_branch=default_branch
    )
    if found is not None:
        return found[0], found[1], "open"
    return None


def _reconcile_closed_pr(project, iid, rec, pr_num, pr_url, pr_state, conv_fp, seen_cid):
    """Respect an already-merged or maintainer-closed PR/MR instead of creating a duplicate."""
    if pr_state == "merged":
        _save_issue_record(
            project,
            iid,
            {
                "status": "pr_opened",
                "rounds": rec.get("rounds", 0),
                "seen_comment_id": seen_cid,
                "conv_fingerprint": conv_fp,
                "pr_number": str(pr_num),
                "pr_url": pr_url,
                "branch": rec["branch"],
                "commit_sha": rec.get("commit_sha", ""),
                "default_branch": rec.get("default_branch", ""),
                "files": rec.get("files", []),
                "failures": 0,
            },
        )
        log.info(
            "ISSUE_DELIVERED_ALREADY_MERGED project=%s #%s pr=%s",
            project.id,
            iid,
            pr_num,
        )
        return
    _save_issue_record(
        project,
        iid,
        {
            "status": "blocked",
            "rounds": rec.get("rounds", 0),
            "seen_comment_id": seen_cid,
            "conv_fingerprint": conv_fp,
            "pr_number": str(pr_num),
            "pr_url": pr_url,
            "branch": rec["branch"],
            "commit_sha": rec.get("commit_sha", ""),
            "default_branch": rec.get("default_branch", ""),
            "last_error": "pull_request_closed_by_maintainer",
            "failures": 0,
        },
    )
    log.info(
        "ISSUE_DELIVERED_PR_CLOSED project=%s #%s pr=%s state=%s",
        project.id,
        iid,
        pr_num,
        pr_state,
    )


def _reschedule_if_default_branch_changed(turn, expected_default_branch):
    live_default, _ = turn.project.default_branch()
    if live_default == expected_default_branch:
        return False
    log.info(
        "ISSUE_DEFAULT_BRANCH_CHANGED project=%s #%s old=%s new=%s",
        turn.project.id,
        turn.iid,
        expected_default_branch,
        live_default,
    )
    _save_issue_record(
        turn.project,
        turn.iid,
        {
            "status": "retrying",
            "rounds": turn.rounds,
            "seen_comment_id": turn.seen_cid,
            "conv_fingerprint": turn.conv_fp,
            "retry_conv_fingerprint": turn.conv_fp,
            "retry_after": 0,
            "failures": 0,
        },
    )
    jobs.submit(turn.project, turn.iid, f"base_changed:{live_default}:{time.time_ns()}")
    return True


def _deliver_commit(spec: DeliverySpec):
    """Push (if needed), verify remote head, default branch & requirements, create & verify PR/MR, then comment."""
    turn = spec.turn
    project = turn.project
    iid = turn.iid
    bot_id = turn.bot_id
    host_prefix = f"https://{project.policy.host}/"
    existing = _find_existing_pr(
        project, spec.branch, spec.commit_sha, spec.default_branch
    )
    if existing is not None:
        ex_num, ex_url, ex_state = existing
        if ex_state not in ("open", "opened"):
            _reconcile_closed_pr(
                project,
                iid,
                {
                    "rounds": turn.rounds,
                    "branch": spec.branch,
                    "commit_sha": spec.commit_sha,
                    "default_branch": spec.default_branch,
                    "files": spec.changed_files,
                },
                ex_num,
                ex_url,
                ex_state,
                turn.conv_fp,
                turn.seen_cid,
            )
            return
        pr_num, pr_url = project.verify_pull_request(
            ex_num, spec.branch, spec.commit_sha, spec.default_branch
        )
    else:
        if _reschedule_if_default_branch_changed(turn, spec.default_branch):
            return
        remote_sha = project.remote_branch_sha(spec.branch)
        if remote_sha is None:
            if spec.candidate is None:
                raise Failure("missing_delivery_candidate")
            status = _check_live_unchanged(
                project, iid, bot_id, turn.conv_fp, expected_issue_fp=turn.issue_fp
            )
            if status != "ok":
                _handle_live_change(turn, status)
                log.info("ISSUE_SKIPPED project=%s #%s %s", project.id, iid, status)
                return
            _verify_repo_and_bot(project, bot_id)
            workspace.push_branch(project, spec.candidate, spec.commit_sha, spec.branch)
            remote_sha = project.remote_branch_sha(spec.branch)
        if remote_sha != spec.commit_sha:
            raise Failure("remote_branch_changed")
        status = _check_live_unchanged(
            project, iid, bot_id, turn.conv_fp, expected_issue_fp=turn.issue_fp
        )
        if status != "ok":
            _handle_live_change(turn, status)
            log.info(
                "ISSUE_SKIPPED project=%s #%s %s_before_pr",
                project.id,
                iid,
                status,
            )
            return
        if _reschedule_if_default_branch_changed(turn, spec.default_branch):
            return
        _verify_repo_and_bot(project, bot_id)
        pr_num, pr_url = project.create_pull_request(
            spec.pr_title,
            spec.branch,
            spec.default_branch,
            spec.pr_body,
            expected_sha=spec.commit_sha,
        )
    if not isinstance(pr_url, str) or not pr_url.startswith(host_prefix):
        raise Failure("invalid_pull_request_url")
    done_body = format_done_comment(
        project,
        iid,
        spec.pr_title,
        pr_url,
        spec.branch,
        spec.summary,
        spec.checks_status,
    )
    pending = {
        "status": "pr_pending_comment",
        "rounds": turn.rounds,
        "seen_comment_id": turn.seen_cid,
        "conv_fingerprint": turn.conv_fp,
        "pr_number": str(pr_num),
        "pr_url": pr_url,
        "pr_title": spec.pr_title,
        "branch": spec.branch,
        "commit_sha": spec.commit_sha,
        "default_branch": spec.default_branch,
        "summary": spec.summary,
        "checks_status": spec.checks_status,
        "files": spec.changed_files,
        "done_body": done_body,
        "failures": 0,
    }
    _save_issue_record(project, iid, pending)
    _finish_pending_comment(project, iid, bot_id, pending)


def _agent_context(project, snapshot, base_sha):
    digest = None
    commands = []
    use_uv_lock = False
    try:
        profile = checks.local_checks(project.id) if checks.CONFIG.is_file() else None
    except (OSError, ValueError):
        profile = None
    if profile:
        commands = [
            agent.redact_sensitive(c)[:200] for c in profile.get("commands") or []
        ]
        use_uv_lock = bool(profile.get("use_uv_lock"))
        if use_uv_lock:
            if snapshot.git("ls-tree", base_sha, "--", "uv.lock").startswith(
                ("100644 ", "100755 ")
            ):
                lock_bytes = snapshot.git("show", f"{base_sha}:uv.lock").encode("utf-8")
                digest = hashlib.sha256(lock_bytes).hexdigest()
    return digest, commands, use_uv_lock


def _run_agent(
    project, snapshot, base_sha, payload, *, digest=None, commands=None, before_send=None
):
    if digest is None and commands is None:
        digest, commands, _ = _agent_context(project, snapshot, base_sha)
    agent_payload = dict(payload)
    if commands:
        agent_payload["check_commands"] = commands
    with tempfile.TemporaryFile() as pack:
        workspace.pack_commit(snapshot, base_sha, pack)
        try:
            return agent.solve(
                project.id,
                base_sha,
                digest,
                pack,
                agent_payload,
                before_send=before_send,
            )
        except TypeError as exc:
            # Keep compatibility with unit-test mocks using 5 positional arguments.
            if "before_send" not in str(exc):
                raise
            if before_send is not None:
                before_send()
            return agent.solve(project.id, base_sha, digest, pack, agent_payload)


def _spec_from_saved_delivery(turn, rec):
    return DeliverySpec(
        turn=turn,
        candidate=None,
        commit_sha=rec["commit_sha"],
        default_branch=rec["default_branch"],
        branch=rec["branch"],
        pr_title=rec["pr_title"],
        pr_body=rec["pr_body"],
        summary=rec["summary"],
        checks_status=rec["checks_status"],
        changed_files=rec.get("files", []),
    )


def process(project, iid, *, _attempt=None):
    """Run one end-to-end issue clarification, implementation, or crash-recovery pass."""
    iid = str(int(iid))
    folder = REPORTS / str(project.id) / f"issue-{iid}"
    with issue_lock(folder):
        def _begin_attempt(state):
            cur = state["issues"].get(iid)
            if not isinstance(cur, dict):
                return None
            pre_pending = cur.get("pending_conv_fingerprint")
            if pre_pending:
                updated = dict(cur)
                updated.pop("pending_conv_fingerprint", None)
                updated["attempted_conv_fingerprint"] = pre_pending
                updated["retry_conv_fingerprint"] = pre_pending
                state["issues"][iid] = updated
                return pre_pending
            return (
                cur.get("attempted_conv_fingerprint")
                or cur.get("retry_conv_fingerprint")
            )

        entry_fp = update_state(project, _begin_attempt)
        if isinstance(_attempt, dict) and entry_fp:
            _attempt["conv_fp"] = entry_fp

        project.verify()
        bot = project.identity()
        bot_id = bot["id"]
        issue = project.issue(iid)
        if not is_open_and_assigned(project, issue, bot_id):
            log.info(
                "ISSUE_SKIPPED project=%s #%s unassigned_or_closed", project.id, iid
            )
            return
        comments = project.issue_comments(iid)
        member_cache = {}
        replies = trusted_comments(project, comments, bot_id, member_cache=member_cache)
        trusted_author = is_trusted_issue_author(
            project, issue, bot_id, member_cache=member_cache
        )
        conv_fp = conversation_fingerprint(
            issue, replies, include_issue_text=trusted_author
        )
        seen_cid = _latest_trusted_cid(replies)
        if isinstance(_attempt, dict):
            _attempt["conv_fp"] = conv_fp

        def _claim_live_fp(state):
            cur = state["issues"].get(iid)
            if isinstance(cur, dict):
                updated = dict(cur)
                if updated.get("pending_conv_fingerprint") == conv_fp:
                    updated.pop("pending_conv_fingerprint", None)
                updated["attempted_conv_fingerprint"] = conv_fp
                updated["retry_conv_fingerprint"] = conv_fp
                updated["attempted_seen_comment_id"] = seen_cid or 0
                state["issues"][iid] = updated

        update_state(project, _claim_live_fp)
        legacy_fp = legacy_conversation_fingerprint(issue, replies)
        state = load_state(project)
        rec = merge_record(
            state["issues"].get(iid),
            recover_from_comments(project, iid, comments, bot_id),
        )
        if rec and rec.get("status") == "pr_opened":
            return
        if rec and rec.get("status") == "pr_pending_comment":
            _finish_pending_comment(project, iid, bot_id, rec)
            return

        now = time.time()
        prior_failures = int((rec or {}).get("failures", 0))
        if rec and rec.get("status") == "delivering":
            was_legacy = _is_legacy_v1_fp(rec.get("conv_fingerprint"))
            req_changed = _has_requirement_change(
                rec, conv_fp, replies, legacy_fp=legacy_fp
            )
            if was_legacy and not req_changed:
                _save_issue_record(project, iid, rec)
            existing = _find_existing_pr(
                project, rec["branch"], rec["commit_sha"], rec["default_branch"]
            )
            saved_issue_fp = (
                rec.get("attempt_issue_fp")
                or (
                    rec.get("approved_issue_fp")
                    if not trusted_author and rec.get("approved_issue_fp")
                    else None
                )
                or issue_fingerprint(issue)
            )
            saved_turn = IssueTurn(
                project=project,
                iid=iid,
                bot_id=bot_id,
                rounds=rec.get("rounds", 0),
                conv_fp=rec.get("conv_fingerprint", conv_fp),
                seen_cid=rec.get("seen_comment_id", seen_cid),
                issue_fp=saved_issue_fp,
            )
            if existing is not None:
                ex_num, ex_url, ex_state = existing
                if ex_state not in ("open", "opened"):
                    # Preserve the delivery record's watermark so a post-close maintainer reply is never swallowed.
                    _reconcile_closed_pr(
                        project,
                        iid,
                        rec,
                        ex_num,
                        ex_url,
                        ex_state,
                        rec.get("conv_fingerprint", ""),
                        rec.get("seen_comment_id", 0),
                    )
                    if req_changed and ex_state != "merged":
                        jobs.submit(project, iid, f"reopen:{conv_fp[-12:]}")
                    return
                _deliver_commit(_spec_from_saved_delivery(saved_turn, rec))
                return
            if not req_changed:
                if rec.get("paused") or rec.get("retry_after", 0) > now:
                    log.info(
                        "ISSUE_SKIPPED project=%s #%s delivering_backoff",
                        project.id,
                        iid,
                    )
                    return
                remote_sha = project.remote_branch_sha(rec["branch"])
                if remote_sha is not None:
                    _deliver_commit(_spec_from_saved_delivery(saved_turn, rec))
                    return
            else:
                fresh_change = rec.get("retry_conv_fingerprint") != conv_fp
                if not fresh_change and (
                    rec.get("paused") or rec.get("retry_after", 0) > now
                ):
                    log.info(
                        "ISSUE_SKIPPED project=%s #%s delivering_changed_backoff",
                        project.id,
                        iid,
                    )
                    return
                if fresh_change:
                    prior_failures = 0
        elif rec:
            rec_status = rec.get("status")
            was_legacy = _is_legacy_v1_fp(rec.get("conv_fingerprint"))
            if rec_status == "retrying":
                baseline_fp = (
                    rec.get("retry_conv_fingerprint")
                    or rec.get("attempted_conv_fingerprint")
                    or rec.get("ack_conv_fingerprint")
                    or rec.get("conv_fingerprint")
                )
                if baseline_fp and _is_legacy_v1_fp(baseline_fp):
                    if baseline_fp in (
                        conv_fp.removeprefix(FINGERPRINT_PREFIX),
                        legacy_fp,
                    ):
                        baseline_fp = conv_fp
                changed = False if baseline_fp is None else baseline_fp != conv_fp
            else:
                changed = _has_requirement_change(
                    rec, conv_fp, replies, legacy_fp=legacy_fp
                )
                if was_legacy and not changed:
                    _save_issue_record(project, iid, rec)
            if rec_status in ("waiting_reply", "blocked") and not changed:
                log.info(
                    "ISSUE_SKIPPED project=%s #%s unchanged_%s",
                    project.id,
                    iid,
                    rec_status,
                )
                return
            if (
                rec_status == "retrying"
                and not changed
                and rec.get("retry_after", 0) > now
            ):
                log.info(
                    "ISSUE_SKIPPED project=%s #%s backoff_active", project.id, iid
                )
                return
            if changed:
                prior_failures = 0

        rounds = int((rec or {}).get("rounds", 0))
        turn = IssueTurn(
            project=project,
            iid=iid,
            bot_id=bot_id,
            rounds=rounds,
            conv_fp=conv_fp,
            seen_cid=seen_cid,
            issue_fp=issue_fingerprint(issue),
        )
        default_branch, base_sha = project.default_branch()
        snapshot = workspace.fetch_snapshot(project, base_sha)
        digest, commands, use_uv_lock = _agent_context(project, snapshot, base_sha)
        if use_uv_lock:
            if not digest:
                reason = (
                    "项目已启用锁定依赖测试，但基线分支缺少有效的 uv.lock，"
                    "已跳过本次自动编码以避免无效消耗额度。请补齐锁定依赖后在本 Issue 回复继续。"
                )
                _handle_blocked(turn, reason, archive_prefix="lock-missing")
                log.warning(
                    "ISSUE_LOCK_MISSING project=%s #%s base=%s",
                    project.id,
                    iid,
                    base_sha,
                )
                return
            ready, tag = agent.has_test_image(project.id, digest)
            if not ready:
                reason = (
                    f"项目已启用锁定依赖测试，但本机尚未准备基线分支当前 uv.lock 对应的依赖镜像（{tag}），"
                    "已跳过本次自动编码以避免在缺依赖环境中无效消耗额度。"
                    "请在本机维护目录准备好该提交的可信依赖后，在本 Issue 回复继续。"
                )
                _handle_blocked(turn, reason, archive_prefix="lock-image-missing")
                log.warning(
                    "ISSUE_LOCK_IMAGE_MISSING project=%s #%s tag=%s cmd='./bot prepare %s %s'",
                    project.id,
                    iid,
                    tag,
                    project.id,
                    base_sha,
                )
                return

        rec = _record_attempt_start(project, iid, rec, issue, trusted_author, conv_fp)
        payload = _conversation_payload(
            project,
            iid,
            issue,
            rec,
            trusted_author,
            comments,
            replies,
            bot_id,
            default_branch,
            base_sha,
            rounds,
        )
        log.info(
            "ISSUE_START project=%s #%s branch=%s base=%s round=%d",
            project.id,
            iid,
            default_branch,
            base_sha[:12],
            rounds,
        )
        _acknowledge_start(project, iid, rec, conv_fp, seen_cid)

        try:
            outcome = _run_agent(
                project,
                snapshot,
                base_sha,
                payload,
                digest=digest,
                commands=commands,
                before_send=lambda: _abort_if_live_changed(turn),
            )
        except _LiveChangedAbort as abort:
            log.info(
                "ISSUE_SKIPPED project=%s #%s %s_before_agent_send",
                project.id,
                iid,
                abort.status,
            )
            return

        result = outcome["result"]
        decision = result["decision"]

        if decision == "clarify":
            _handle_clarify(turn, result)
            return

        if decision == "blocked":
            _handle_blocked(turn, result["blocked_reason"])
            return

        patch_text = outcome["patch"]
        for fix_round in range(MAX_FIX_ROUNDS + 1):
            live_status = _check_live_unchanged(
                project, iid, bot_id, conv_fp, expected_issue_fp=turn.issue_fp
            )
            if live_status != "ok":
                _handle_live_change(turn, live_status)
                log.info(
                    "ISSUE_SKIPPED project=%s #%s %s_before_verify",
                    project.id,
                    iid,
                    live_status,
                )
                return
            commit_msg = check_outbound_field(
                result["commit_message"], project.policy.host
            )
            with workspace.candidate_commit(
                snapshot, base_sha, patch_text, commit_msg, bot
            ) as (candidate, commit_sha, changed_files):
                try:
                    proof = checks.verify(
                        candidate,
                        project.id,
                        commit_sha,
                        before_send=lambda: _abort_if_live_changed(turn),
                    )
                except TypeError as exc:
                    if "before_send" not in str(exc):
                        raise
                    proof = checks.verify(candidate, project.id, commit_sha)
                except _LiveChangedAbort as abort:
                    log.info(
                        "ISSUE_SKIPPED project=%s #%s %s_before_checks_send",
                        project.id,
                        iid,
                        abort.status,
                    )
                    return

                proof_status = proof.get("status")
                if proof_status == "失败":
                    if fix_round < MAX_FIX_ROUNDS:
                        live_status = _check_live_unchanged(
                            project,
                            iid,
                            bot_id,
                            conv_fp,
                            expected_issue_fp=turn.issue_fp,
                        )
                        if live_status != "ok":
                            _handle_live_change(turn, live_status)
                            log.info(
                                "ISSUE_SKIPPED project=%s #%s %s_before_fix",
                                project.id,
                                iid,
                                live_status,
                            )
                            return
                        log.info(
                            "ISSUE_TEST_RETRY project=%s #%s fix_round=%d",
                            project.id,
                            iid,
                            fix_round + 1,
                        )
                        retry_payload = {
                            **payload,
                            "previous_patch": patch_text,
                            "previous_test_failure": _redact_proof(proof),
                        }
                        try:
                            outcome = _run_agent(
                                project,
                                snapshot,
                                base_sha,
                                retry_payload,
                                digest=digest,
                                commands=commands,
                                before_send=lambda: _abort_if_live_changed(turn),
                            )
                        except _LiveChangedAbort as abort:
                            log.info(
                                "ISSUE_SKIPPED project=%s #%s %s_before_fix_send",
                                project.id,
                                iid,
                                abort.status,
                            )
                            return
                        result = outcome["result"]
                        if result["decision"] == "clarify":
                            _handle_clarify(turn, result)
                            return
                        if result["decision"] != "implement":
                            _handle_blocked(
                                turn, result.get("blocked_reason") or result["summary"]
                            )
                            return
                        patch_text = outcome["patch"]
                        continue
                    reason = (
                        f"已完成代码修改并尝试修复 {MAX_FIX_ROUNDS} 轮，"
                        "但隔离测试仍未通过，已取消推送分支与创建变更请求。"
                    )
                    _handle_blocked(turn, reason, archive_prefix="test-failed")
                    log.warning("ISSUE_CHECKS_FAILED project=%s #%s", project.id, iid)
                    return

                if proof_status not in ("未配置测试", "通过"):
                    reason = (
                        "项目配置了隔离测试，但当前测试环境不可用，无法验证本次修改，"
                        "已取消推送分支与创建变更请求。"
                    )
                    _handle_blocked(turn, reason, archive_prefix="checks-unavailable")
                    log.warning(
                        "ISSUE_CHECKS_UNAVAILABLE project=%s #%s status=%s",
                        project.id,
                        iid,
                        proof_status,
                    )
                    return

                checks_status = (
                    "Docker 测试通过" if proof_status == "通过" else "未配置测试"
                )
                status = _check_live_unchanged(
                    project, iid, bot_id, conv_fp, expected_issue_fp=turn.issue_fp
                )
                if status != "ok":
                    _handle_live_change(turn, status)
                    log.info(
                        "ISSUE_SKIPPED project=%s #%s %s_before_push",
                        project.id,
                        iid,
                        status,
                    )
                    return
                pr_title = check_outbound_field(
                    result["pr_title"], project.policy.host
                )
                pr_body = format_pr_body(
                    project, iid, result["pr_body"], checks_status
                )
                summary = check_outbound_field(result["summary"], project.policy.host)
                branch = workspace.choose_branch(project, iid)
                # Validate done comment before pushing so invalid summary never orphans a remote PR.
                format_done_comment(
                    project,
                    iid,
                    pr_title,
                    f"https://{project.policy.host}/_validate",
                    branch,
                    summary,
                    checks_status,
                )
                _save_issue_record(
                    project,
                    iid,
                    {
                        "status": "delivering",
                        "rounds": rounds,
                        "seen_comment_id": seen_cid,
                        "conv_fingerprint": conv_fp,
                        "attempt_issue_fp": turn.issue_fp,
                        "default_branch": default_branch,
                        "branch": branch,
                        "commit_sha": commit_sha,
                        "pr_title": pr_title,
                        "pr_body": pr_body,
                        "summary": summary,
                        "checks_status": checks_status,
                        "files": changed_files,
                        "failures": prior_failures,
                    },
                )
                _deliver_commit(
                    DeliverySpec(
                        turn=turn,
                        candidate=candidate,
                        commit_sha=commit_sha,
                        default_branch=default_branch,
                        branch=branch,
                        pr_title=pr_title,
                        pr_body=pr_body,
                        summary=summary,
                        checks_status=checks_status,
                        changed_files=changed_files,
                    )
                )
                return


def record_failure(project, iid, reason, *, attempted_fp=None):
    """Apply exponential backoff and trip circuit breaker after consecutive failures."""
    iid = str(int(iid))
    safe_reason = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(reason))[:80] or "error"
    now = time.time()

    def _bump(state):
        rec = dict(state["issues"].get(iid) or {})
        exec_fp = attempted_fp or rec.get("attempted_conv_fingerprint")
        pending_fp = rec.get("pending_conv_fingerprint")
        # Never penalize a newly discovered reply with a failure from an older superseded attempt.
        if exec_fp and pending_fp and pending_fp != exec_fp:
            rec["last_error"] = safe_reason
            rec["failures"] = 0
            rec.pop("retry_after", None)
            rec.pop("paused", None)
            rec.pop("attempted_conv_fingerprint", None)
            rec["retry_conv_fingerprint"] = pending_fp
            state["issues"][iid] = rec
            return 0, rec, exec_fp
        failures = int(rec.get("failures", 0)) + 1
        rec["failures"] = failures
        rec["last_error"] = safe_reason
        baseline = (
            exec_fp
            or pending_fp
            or rec.get("retry_conv_fingerprint")
            or rec.get("ack_conv_fingerprint")
        )
        if baseline:
            rec["retry_conv_fingerprint"] = baseline
        if failures >= MAX_CONSECUTIVE_FAILURES:
            rec.pop("retry_after", None)
            if rec.get("status") not in ("delivering", "pr_pending_comment", "pr_opened"):
                rec["status"] = "blocked"
                if baseline:
                    rec["conv_fingerprint"] = baseline
            else:
                rec["paused"] = True
        else:
            delay = RETRY_BACKOFF_SECONDS[
                min(failures - 1, len(RETRY_BACKOFF_SECONDS) - 1)
            ]
            rec["retry_after"] = now + delay
            if rec.get("status") not in ("delivering", "pr_pending_comment", "pr_opened"):
                rec["status"] = "retrying"
        state["issues"][iid] = rec
        return failures, rec, exec_fp

    failures, rec, exec_fp = update_state(project, _bump)
    if failures < MAX_CONSECUTIVE_FAILURES:
        return
    notice = (
        f"连续处理失败 {MAX_CONSECUTIVE_FAILURES} 次（最近错误：{safe_reason}），"
        "已暂停自动重试以防止重复消耗额度。请在修复问题或补充信息后回复本 Issue 以恢复。"
    )
    comment_cid = None
    can_notify_feishu = True
    try:
        bot = project.identity()
        live = project.issue(iid)
        if not is_open_and_assigned(project, live, bot["id"]):
            can_notify_feishu = False
        else:
            comments = project.issue_comments(iid)
            member_cache = {}
            replies = trusted_comments(
                project, comments, bot["id"], member_cache=member_cache
            )
            trusted_author = is_trusted_issue_author(
                project, live, bot["id"], member_cache=member_cache
            )
            conv_fp = conversation_fingerprint(
                live, replies, include_issue_text=trusted_author
            )
            if exec_fp and conv_fp != exec_fp:
                can_notify_feishu = False

                def _reschedule_fresh(state):
                    cur = dict(state["issues"].get(iid) or rec)
                    cur["failures"] = 0
                    cur.pop("retry_after", None)
                    cur.pop("paused", None)
                    cur.pop("attempted_conv_fingerprint", None)
                    if cur.get("status") == "blocked":
                        cur["status"] = "retrying"
                    cur["pending_conv_fingerprint"] = conv_fp
                    cur["retry_conv_fingerprint"] = conv_fp
                    state["issues"][iid] = cur

                update_state(project, _reschedule_fresh)
                jobs.submit(project, iid, f"update:{conv_fp[-12:]}")
            else:
                seen_cid = _latest_trusted_cid(replies)
                body = format_blocked_comment(project, iid, notice, conv_fp=conv_fp)
                cid, _ = _post_comment(project, iid, body, bot["id"])
                comment_cid = cid

                def _mark(state):
                    cur = dict(state["issues"].get(iid) or rec)
                    cur["last_comment_id"] = cid
                    cur["seen_comment_id"] = seen_cid
                    cur["conv_fingerprint"] = conv_fp
                    cur.pop("pending_conv_fingerprint", None)
                    cur["retry_conv_fingerprint"] = conv_fp
                    state["issues"][iid] = cur

                update_state(project, _mark)
    except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
        log.warning(
            "ISSUE_BREAKER_COMMENT_FAILED project=%s #%s reason=%s",
            project.id,
            iid,
            exc if isinstance(exc, Failure) else type(exc).__name__,
        )

    if can_notify_feishu:
        fp_hint = (rec.get("conv_fingerprint") or "init")[-12:]
        dedupe = (
            f"fail-{comment_cid}"
            if comment_cid
            else f"breaker-{fp_hint}-{failures}-{safe_reason[:24]}"
        )
        try:
            feishu.notify_issue(
                project,
                iid,
                "blocked",
                dedupe_suffix=dedupe,
                summary=notice,
            )
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            log.warning(
                "ISSUE_BREAKER_FEISHU_FAILED project=%s #%s reason=%s",
                project.id,
                iid,
                exc if isinstance(exc, Failure) else type(exc).__name__,
            )


def run_worker():
    while True:
        project, iid, _ = jobs.get()
        attempt_ctx = {}
        try:
            with admission.EXECUTION_LOCK:
                process(project, iid, _attempt=attempt_ctx)
        except (
            Failure,
            OSError,
            subprocess.SubprocessError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
            log.error("ISSUE_FAILED project=%s #%s reason=%s", project.id, iid, reason)
            try:
                record_failure(
                    project,
                    iid,
                    reason,
                    attempted_fp=attempt_ctx.get("conv_fp"),
                )
            except (Failure, OSError, ValueError, KeyError, TypeError) as book_exc:
                log.error(
                    "ISSUE_BOOKKEEPING_FAILED project=%s #%s reason=%s",
                    project.id,
                    iid,
                    type(book_exc).__name__,
                )
        finally:
            jobs.task_done()


def start():
    REPORTS.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=run_worker, daemon=True, name="issues").start()
