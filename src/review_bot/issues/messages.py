"""Format sanitized issue/PR comments and recover durable bot markers."""

import re

from review_bot.issues.agent import assert_no_live_credentials
from review_bot.publication.notes import checked, plain

MAX_CLARIFY_ROUNDS = 3


def safe_outbound_text(value, host):
    """Verify outbound text contains neither repo/live credentials nor active commands/mentions."""
    checked(value, host)
    assert_no_live_credentials(value, error="review_note_requires_manual_check")
    escaped = plain(value)
    return re.sub(r"(?m)^([ \t]*)/", r"\1／", escaped)


def check_outbound_field(value, host):
    checked(value, host)
    assert_no_live_credentials(value, error="review_note_requires_manual_check")
    return value


def marker_pattern(project, iid):
    return re.compile(
        rf"<!-- issue-bot:{re.escape(str(project.id))}:{int(iid)}:"
        rf"(?:fp=([A-Za-z0-9:_-]+):)?(clarify:r(\d+)|done:([^ \n]+)|blocked) -->"
    )


def recover_from_comments(project, iid, comments, bot_id):
    """Recover the latest durable bot state (and fingerprint if tagged) from issue comments."""
    pat = marker_pattern(project, iid)
    recovered = None
    for c in comments:
        if project.policy.author_id(c) != bot_id:
            continue
        body = str(c.get("body") or "")
        match = pat.search(body)
        if not match:
            continue
        cid = str(c["id"])
        fp_tag = match.group(1) or ""
        kind = match.group(2)
        if kind.startswith("done:"):
            entry = {
                "status": "pr_opened",
                "branch": match.group(4),
                "last_comment_id": cid,
                "rounds": (recovered or {}).get("rounds", 0),
            }
        elif kind.startswith("clarify:r"):
            entry = {
                "status": "waiting_reply",
                "rounds": int(match.group(3)),
                "last_comment_id": cid,
            }
        elif kind == "blocked":
            entry = {
                "status": "blocked",
                "rounds": (recovered or {}).get("rounds", 0),
                "last_comment_id": cid,
            }
        else:
            continue
        if fp_tag:
            entry["conv_fingerprint"] = fp_tag
        recovered = entry
    return recovered


def _fp_segment(conv_fp):
    if conv_fp and re.fullmatch(r"[A-Za-z0-9:_-]{1,96}", conv_fp):
        return f"fp={conv_fp}:"
    return ""


def format_clarify_comment(
    project, iid, round_num, summary, questions, *, conv_fp="", max_rounds=MAX_CLARIFY_ROUNDS
):
    host = project.policy.host
    lines = [
        f"### 需要确认以下需求细节（第 {round_num}/{max_rounds} 轮）",
        "",
        safe_outbound_text(summary, host),
        "",
    ]
    for idx, q in enumerate(questions, 1):
        lines.append(f"{idx}. {safe_outbound_text(q, host)}")
    lines += [
        "",
        "请由项目成员直接在本 Issue 评论中回复补充说明，确认后我将继续实现。",
        "",
        f"<!-- issue-bot:{project.id}:{int(iid)}:{_fp_segment(conv_fp)}clarify:r{round_num} -->",
    ]
    return check_outbound_field("\n".join(lines), host)


def format_blocked_comment(project, iid, reason, *, conv_fp=""):
    host = project.policy.host
    lines = [
        "### 暂无法自动完成该 Issue",
        "",
        safe_outbound_text(reason, host),
        "",
        "如补充信息或调整需求后希望继续，请由项目成员直接在本 Issue 回复。",
        "",
        f"<!-- issue-bot:{project.id}:{int(iid)}:{_fp_segment(conv_fp)}blocked -->",
    ]
    return check_outbound_field("\n".join(lines), host)


def format_done_comment(
    project, iid, pr_title, pr_url, branch, summary, checks_status
):
    host = project.policy.host
    kind = project.policy.mr_kind
    lines = [
        f"### 已提交实现并创建 {kind}",
        "",
        f"- {kind}：[{safe_outbound_text(pr_title, host)}]({pr_url})",
        f"- 分支：`{branch}`",
        f"- 测试验证：{safe_outbound_text(checks_status, host)}",
        "",
        safe_outbound_text(summary, host),
        "",
        f"<!-- issue-bot:{project.id}:{int(iid)}:done:{branch} -->",
    ]
    return check_outbound_field("\n".join(lines), host)


def format_pr_body(project, iid, pr_body, checks_status):
    host = project.policy.host
    lines = [
        f"Closes #{int(iid)}",
        "",
        safe_outbound_text(pr_body, host),
        "",
        f"---\n测试验证：{safe_outbound_text(checks_status, host)}",
    ]
    return check_outbound_field("\n".join(lines), host)
