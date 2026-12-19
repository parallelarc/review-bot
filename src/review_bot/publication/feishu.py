"""Send per-project Feishu / Lark interactive cards for review and issue lifecycle events."""

import hashlib
import http.client
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from review_bot.issues.agent import assert_no_live_credentials
from review_bot.projects import FEISHU_HOSTS, FEISHU_RECEIVE_ID_TYPES, Failure, secret
from review_bot.publication import delivery, notes
from review_bot.publication.notes import (
    checked,
    plain,
    resolve_locations,
    summarize_findings,
)

log = logging.getLogger("review.feishu")
MAX_CARD_ITEMS = 8
TOKEN_REFRESH_BUFFER = 300
TOKEN_EXPIRED_CODES = frozenset({99991661, 99991663, 99991668})
TOKENS = {}
TOKENS_LOCK = threading.Lock()


class FeishuCredentials(NamedTuple):
    host: str
    app_id: str
    app_secret: str
    receive_id: str
    receive_id_type: str


def env_keys(policy):
    suffix = policy.env_suffix
    return (
        f"FEISHU_APP_ID_{suffix}",
        f"FEISHU_APP_SECRET_{suffix}",
        f"FEISHU_RECEIVE_ID_{suffix}",
    )


def credentials(policy):
    if policy.feishu_host not in FEISHU_HOSTS:
        raise Failure("invalid_feishu_host")
    receive_type = policy.feishu_receive_id_type
    if receive_type not in FEISHU_RECEIVE_ID_TYPES:
        raise Failure("invalid_feishu_receive_id_type")
    app_id_key, app_secret_key, receive_id_key = env_keys(policy)
    app_id = secret(
        app_id_key,
        pattern=r"[A-Za-z0-9_.-]{6,128}",
        error="feishu_app_id_missing_or_invalid",
    )
    app_secret = secret(
        app_secret_key,
        pattern=r"[A-Za-z0-9_.-]{16,512}",
        error="feishu_app_secret_missing_or_invalid",
    )
    receive_pattern = (
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
        if receive_type == "email"
        else r"[A-Za-z0-9_.-]{1,128}"
    )
    receive_id = secret(
        receive_id_key,
        pattern=receive_pattern,
        error="feishu_receive_id_missing_or_invalid",
    )
    if receive_type == "email" and len(receive_id) > 254:
        raise Failure("feishu_receive_id_missing_or_invalid")
    return FeishuCredentials(
        policy.feishu_host, app_id, app_secret, receive_id, receive_type
    )


def request(host, endpoint, payload, *, token=None):
    if host not in FEISHU_HOSTS:
        raise Failure("invalid_feishu_host")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "local-review-bot",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    # Never follow redirects with app credentials or tenant tokens.
    conn = http.client.HTTPSConnection(host, timeout=30)
    try:
        conn.request(
            "POST",
            endpoint,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
        )
        response = conn.getresponse()
        raw = response.read(65536)
        status = response.status
    except http.client.HTTPException as exc:
        raise Failure("feishu_protocol_error") from exc
    finally:
        conn.close()
    data = None
    if raw:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = None
    return status, data


def _token_key(host, app_id, app_secret):
    return hashlib.sha256(f"{host}\0{app_id}\0{app_secret}".encode("utf-8")).digest()


def tenant_token(host, app_id, app_secret, *, refresh=False):
    cache_key = _token_key(host, app_id, app_secret)
    now = time.monotonic()
    if not refresh:
        with TOKENS_LOCK:
            cached = TOKENS.get(cache_key)
            if cached and now < cached[1] - TOKEN_REFRESH_BUFFER:
                return cached[0]
    status, data = request(
        host,
        "/open-apis/auth/v3/tenant_access_token/internal",
        {"app_id": app_id, "app_secret": app_secret},
    )
    if not 200 <= status < 300:
        code = data.get("code") if isinstance(data, dict) else None
        if isinstance(code, int) and code != 0:
            raise Failure(f"feishu_auth_api_{code}")
        raise Failure(f"feishu_auth_http_{status}")
    if not isinstance(data, dict):
        raise Failure("feishu_auth_invalid_response")
    code = data.get("code")
    if code != 0:
        raise Failure(
            f"feishu_auth_api_{code}"
            if isinstance(code, int)
            else "feishu_auth_invalid_response"
        )
    token = data.get("tenant_access_token")
    expire = data.get("expire")
    if (
        not isinstance(token, str)
        or not token.strip()
        or not isinstance(expire, (int, float))
        or expire <= 0
    ):
        raise Failure("feishu_auth_invalid_response")
    with TOKENS_LOCK:
        TOKENS[cache_key] = (token, time.monotonic() + float(expire))
    return token


def check(policy):
    """Verify per-project Feishu credentials without sending a message."""
    host, app_id, app_secret, _, _ = credentials(policy)
    try:
        tenant_token(host, app_id, app_secret, refresh=True)
    except OSError as exc:
        raise Failure("feishu_network_error") from exc


@dataclass(frozen=True)
class Summary:
    project: object
    iid: str
    sha: str
    github: bool
    root: str
    url: str
    report: notes.Report
    items: list
    locations: dict


def load_summary(project, iid, sha, path):
    """Load validated review findings without enforcing the 30 KB full-comment limit."""
    iid = str(int(iid))
    if path.name != sha + ".md":
        raise Failure("wrong_report_path")
    series = notes.reports(project, iid, sha, path)
    report = series[-1]
    policy = project.policy
    github = policy.provider == "github"
    latest = {f.key: f for r in series for f in r.changes}
    items = sorted(latest.values(), key=lambda f: (f.fixed, f.priority, f.key))
    locations = resolve_locations(project, items[:MAX_CARD_ITEMS], sha)
    return Summary(
        project,
        iid,
        sha,
        github,
        policy.web_root,
        policy.request_url(iid),
        report,
        items,
        locations,
    )


def verify_live_request(project, iid, sha):
    """Revalidate open state, head SHA, draft flag and trusted origin before sending."""
    policy = project.policy
    row = (
        project.pull(iid)
        if policy.provider == "github"
        else project.get(f"/{int(iid)}")
    )
    state_ok = isinstance(row, dict) and row.get("state") == policy.open_state
    head = policy.request_head(row)
    if not state_ok or head != sha:
        raise Failure("stale_or_closed_mr")
    policy.require_head(iid, sha, row)


def should_notify(policy, summary):
    if not policy.has_feature("feishu"):
        return False
    if policy.feishu_review_mode == "all":
        return True
    if policy.feishu_review_mode != "issues":
        return False
    return (
        any(not f.fixed for f in summary.items)
        or bool(summary.report.changes)
        or "检查失败" in summary.report.tests
    )


def _check_raw(value, host, app_secret=None):
    checked(value, host)
    assert_no_live_credentials(value, error="feishu_card_requires_manual_check")
    if app_secret and app_secret in value:
        raise Failure("feishu_card_requires_manual_check")


def card_text(value):
    # Feishu lark_md parses XML-like tags such as <at id=all> outside Markdown escapes.
    return plain(value.replace("<", "＜").replace(">", "＞"))


def _finalize_card(card, host, app_secret=None):
    serialized = json.dumps(card, ensure_ascii=False)
    _check_raw(serialized, host, app_secret)
    if re.search(r"(?i)<\s*at\b", serialized):
        raise Failure("feishu_card_requires_manual_check")
    return card


def _headline(summary):
    r = summary.report
    active, high, headline, delta, mode = summarize_findings(
        summary.items, r, summary.sha
    )
    if "检查失败" in r.tests:
        template = "red"
    elif "环境不可用" in r.tests:
        template = "red" if high else "orange"
    elif high:
        template = "red"
    elif active:
        template = "orange"
    else:
        template = "green"
    return headline, template, active, delta, mode


def build_card(summary, *, comment_url=None, app_secret=None):
    policy = summary.project.policy
    host = policy.host
    r = summary.report
    headline, template, active, delta, mode = _headline(summary)
    _check_raw(headline, host, app_secret)
    _check_raw(r.tests, host, app_secret)
    _check_raw(policy.title(summary.iid), host, app_secret)

    if comment_url:
        pub_state = "评论已发布"
    elif policy.publish == "queue":
        pub_state = "评论已入队待发"
    else:
        pub_state = "仅本地报告"
    overview = (
        f"**{mode}** · `{r.start[:8]} → {summary.sha[:8]}` · {r.count} 个文件 · {delta}\n"
        f"发布状态：{pub_state}"
    )

    elements = [{"tag": "div", "text": {"tag": "lark_md", "content": overview}}]

    if summary.items:
        lines = []
        if active:
            dist = " · ".join(
                f"{p} {sum(f.priority == p for f in active)}"
                for p in ("P0", "P1", "P2", "P3")
                if any(f.priority == p for f in active)
            )
            lines.append(f"**待处理分布**：{dist}")
        for f in summary.items[:MAX_CARD_ITEMS]:
            _check_raw(f.title, host, app_secret)
            _check_raw(f.file, host, app_secret)
            ref, line_no = summary.locations[f.key]
            title = card_text(f.title)
            if f.fixed:
                title = f"~~{title}~~"
            state = (
                "✓ 已修复"
                if f.fixed
                else (f.kind if f.sha == summary.sha else "待处理")
            )
            loc = f"{card_text(Path(f.file).name)}:{line_no}"
            if ref != summary.sha:
                loc += f" · {ref[:8]}"
            lines.append(f"- **[{f.priority}]** {title} · `{loc}` · {state}")
        remaining = len(summary.items) - MAX_CARD_ITEMS
        if remaining > 0:
            lines.append(f"… 其余 {remaining} 项请查看完整审查报告")
        elements.append({"tag": "hr"})
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}
        )

    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": f"{r.tests} · 提交 {summary.sha[:12]}",
                }
            ],
        }
    )

    root_prefix = f"https://{host}/"
    target_url = (
        comment_url
        if isinstance(comment_url, str) and comment_url.startswith(root_prefix)
        else summary.url
    )
    compare_url = policy.compare_url(r.start, summary.sha)
    kind = policy.mr_kind
    elements.append(
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": f"查看 {kind}"},
                    "type": "primary",
                    "url": target_url,
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "查看提交对比"},
                    "type": "default",
                    "url": compare_url,
                },
            ],
        }
    )

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {
                "tag": "plain_text",
                "content": f"{policy.title(summary.iid)} · {headline}",
            },
        },
        "elements": elements,
    }
    return _finalize_card(card, host, app_secret)


def issue_url(policy, iid):
    return policy.issue_url(iid)


def build_issue_card(
    project,
    iid,
    event,
    *,
    summary,
    questions=(),
    pr_url="",
    pr_title="",
    branch="",
    checks_status="",
    round_num=0,
    max_rounds=3,
    app_secret=None,
):
    """Build a sanitized interactive card for an issue clarification, block, or delivery."""
    policy = project.policy
    host = policy.host
    iid_str = str(int(iid))
    url = issue_url(policy, iid)
    kind = "PR" if policy.provider == "github" else "MR"
    _check_raw(summary, host, app_secret)
    if pr_title:
        _check_raw(pr_title, host, app_secret)
    if checks_status:
        _check_raw(checks_status, host, app_secret)
    for q in questions:
        _check_raw(q, host, app_secret)

    root_prefix = f"https://{host}/"
    elements = []
    if event == "clarify":
        template = "orange"
        title = f"{policy.path} #{iid_str} · 等待需求澄清（第 {round_num}/{max_rounds} 轮）"
        lines = [card_text(summary)]
        for idx, q in enumerate(questions[:MAX_CARD_ITEMS], 1):
            lines.append(f"{idx}. {card_text(q)}")
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}
        )
        actions = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "前往回复 Issue"},
                "type": "primary",
                "url": url,
            }
        ]
    elif event == "done":
        template = "green"
        title = f"{policy.path} #{iid_str} · 已创建 {kind}，等待审查合并"
        meta = f"**{card_text(pr_title or f'Issue #{iid_str}')}**\n分支：`{card_text(branch)}` · {card_text(checks_status or '未配置测试')}"
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": meta}})
        elements.append({"tag": "hr"})
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": card_text(summary)}}
        )
        safe_pr_url = (
            pr_url if isinstance(pr_url, str) and pr_url.startswith(root_prefix) else url
        )
        actions = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": f"查看 {kind}"},
                "type": "primary",
                "url": safe_pr_url,
            },
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "查看 Issue"},
                "type": "default",
                "url": url,
            },
        ]
    elif event == "blocked":
        template = "red"
        title = f"{policy.path} #{iid_str} · Issue 自动处理受阻"
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": card_text(summary)}}
        )
        actions = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "查看 Issue"},
                "type": "primary",
                "url": url,
            }
        ]
    else:
        raise Failure("invalid_feishu_issue_event")

    elements.append({"tag": "action", "actions": actions})
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }
    return _finalize_card(card, host, app_secret)


def send_card(
    host,
    app_id,
    app_secret,
    receive_id,
    receive_id_type,
    card,
    *,
    dedupe_key,
):
    if receive_id_type not in FEISHU_RECEIVE_ID_TYPES:
        raise Failure("invalid_feishu_receive_id_type")
    content = json.dumps(card, ensure_ascii=False)
    if app_secret in content:
        raise Failure("feishu_card_requires_manual_check")
    payload = {
        "receive_id": receive_id,
        "msg_type": "interactive",
        "content": content,
        "uuid": hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:36],
    }
    endpoint = f"/open-apis/im/v1/messages?receive_id_type={receive_id_type}"
    did_refresh = False
    need_refresh = False
    attempt = 1
    while attempt <= 3:
        try:
            token = tenant_token(host, app_id, app_secret, refresh=need_refresh)
            need_refresh = False
            status, data = request(host, endpoint, payload, token=token)
        except OSError:
            if attempt == 3:
                raise Failure("feishu_network_error") from None
            time.sleep(attempt)
            attempt += 1
            continue
        code = data.get("code") if isinstance(data, dict) else None
        if (status == 401 or code in TOKEN_EXPIRED_CODES) and not did_refresh:
            did_refresh = True
            need_refresh = True
            continue
        if (status == 429 or 500 <= status < 600) and attempt < 3:
            time.sleep(attempt)
            attempt += 1
            continue
        if not 200 <= status < 300:
            if isinstance(code, int) and code != 0:
                raise Failure(f"feishu_api_{code}")
            raise Failure(f"feishu_http_{status}")
        if not isinstance(data, dict) or code != 0:
            raise Failure(
                f"feishu_api_{code}"
                if isinstance(code, int)
                else "feishu_invalid_response"
            )
        body = data.get("data")
        msg_id = body.get("message_id") if isinstance(body, dict) else None
        if not isinstance(msg_id, str) or not msg_id.strip():
            raise Failure("feishu_invalid_response")
        return msg_id.strip()
    raise Failure("feishu_send_failed")


def notify(project, iid, sha, path, *, comment_url=None):
    """Send at most one Feishu notification per reviewed, currently authorized commit."""
    iid = str(int(iid))
    receipt = path.with_suffix(".feishu.json")
    with delivery.publication_lock(path.parent):
        if receipt.is_file():
            return None
        summary = load_summary(project, iid, sha, path)
        if not should_notify(project.policy, summary):
            tmp = receipt.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "status": "skipped",
                        "mode": project.policy.feishu_review_mode,
                    }
                )
                + "\n"
            )
            tmp.replace(receipt)
            path.with_suffix(".feishu.deferred").unlink(missing_ok=True)
            log.info(
                "FEISHU_SKIPPED project=%s mr=%s sha=%s mode=%s",
                project.id,
                iid,
                sha,
                project.policy.feishu_review_mode,
            )
            return None
        try:
            verify_live_request(project, iid, sha)
        except Failure as exc:
            reason = str(exc)
            if reason == "draft_mr":
                path.with_suffix(".feishu.deferred").write_text("draft\n")
                log.info(
                    "FEISHU_DEFERRED project=%s mr=%s sha=%s draft",
                    project.id,
                    iid,
                    sha,
                )
                return None
            if reason in ("stale_or_closed_mr", "superseded_head", "untrusted_source"):
                path.with_suffix(".feishu.deferred").unlink(missing_ok=True)
                log.info(
                    "FEISHU_SKIPPED project=%s mr=%s sha=%s reason=%s",
                    project.id,
                    iid,
                    sha,
                    reason,
                )
                return None
            raise
        host, app_id, app_secret, receive_id, receive_type = credentials(
            project.policy
        )
        card = build_card(summary, comment_url=comment_url, app_secret=app_secret)
        message_id = send_card(
            host,
            app_id,
            app_secret,
            receive_id,
            receive_type,
            card,
            dedupe_key=f"{project.id}:{iid}:{sha}",
        )
        tmp = receipt.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "status": "sent",
                    "mode": project.policy.feishu_review_mode,
                    "message_id": message_id,
                }
            )
            + "\n"
        )
        tmp.replace(receipt)
        path.with_suffix(".feishu.deferred").unlink(missing_ok=True)
        log.info(
            "FEISHU_SENT project=%s mr=%s sha=%s message_id=%s",
            project.id,
            iid,
            sha,
            message_id,
        )
        return message_id


def notify_issue(
    project,
    iid,
    event,
    *,
    dedupe_suffix,
    summary,
    questions=(),
    pr_url="",
    pr_title="",
    branch="",
    checks_status="",
    round_num=0,
    max_rounds=3,
):
    """Best-effort Feishu card notification for issue clarify/done/blocked milestones."""
    if not project.policy.has_feature("feishu"):
        return None
    try:
        host, app_id, app_secret, receive_id, receive_type = credentials(
            project.policy
        )
        card = build_issue_card(
            project,
            iid,
            event,
            summary=summary,
            questions=questions,
            pr_url=pr_url,
            pr_title=pr_title,
            branch=branch,
            checks_status=checks_status,
            round_num=round_num,
            max_rounds=max_rounds,
            app_secret=app_secret,
        )
        msg_id = send_card(
            host,
            app_id,
            app_secret,
            receive_id,
            receive_type,
            card,
            dedupe_key=f"issue:{project.id}:{int(iid)}:{event}:{dedupe_suffix}",
        )
        log.info(
            "FEISHU_ISSUE_SENT project=%s #%s event=%s message_id=%s",
            project.id,
            int(iid),
            event,
            msg_id,
        )
        return msg_id
    except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        log.error(
            "FEISHU_ISSUE_FAILED project=%s #%s event=%s reason=%s",
            project.id,
            int(iid),
            event,
            reason,
        )
        return None
