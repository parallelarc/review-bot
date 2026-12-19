"""GitLab project access and verification of the configured bot identity."""

import http.client
import base64
import hashlib
import json
from dataclasses import dataclass
from urllib.parse import quote

from review_bot.paths import DATA
from review_bot.projects import HOST, Failure, Policy, bot_token, is_draft


def gitlab(endpoint, token, payload=None, method=None):
    # Never follow redirects with project credentials.
    conn = http.client.HTTPSConnection(HOST, timeout=30)
    try:
        conn.request(
            method or ("GET" if payload is None else "POST"),
            "/api/v4/" + endpoint,
            body=None if payload is None else json.dumps(payload).encode(),
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise Failure(f"gitlab_http_{response.status}")
        return json.load(response)
    except http.client.HTTPException as exc:
        raise Failure("gitlab_protocol_error") from exc
    finally:
        conn.close()


def identity(project):
    token = bot_token(project.id)
    account = gitlab("user", token)
    if account.get("bot") is not True or not account["username"].startswith(
        f"project_{project.id}_bot_"
    ):
        raise Failure("bot_identity_required")
    return account, token


@dataclass(frozen=True)
class GitLabProject:
    policy: Policy
    id: int

    def verify(self):
        info = gitlab(
            "projects/" + quote(self.policy.path, safe=""), bot_token(self.id)
        )
        if info["id"] != self.id:
            raise Failure("configured project ID does not match path")
        if (
            info["path_with_namespace"] != self.policy.path
            or type(info["id"]) is not int
        ):
            raise Failure("unexpected project identity")
        return self

    @property
    def state_file(self):
        return DATA / f"{self.id}.json"

    def versions(self, iid, head=None):
        return self.pages(f"/{iid}/versions")

    def require_head(self, iid, head):
        self.policy.require_head(iid, head, self.get(f"/{iid}"))

    def check(self):
        self.get("?state=opened&per_page=1")
        identity(self)
        if self.policy.auto_issues:
            gitlab(f"projects/{self.id}/issues?state=opened&per_page=1", bot_token(self.id))

    def identity(self):
        account, _ = identity(self)
        return account

    def default_branch(self):
        info = gitlab(f"projects/{self.id}", bot_token(self.id))
        branch = info.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise Failure("gitlab_default_branch_missing")
        ref = gitlab(
            f"projects/{self.id}/repository/branches/{quote(branch, safe='')}",
            bot_token(self.id),
        )
        head = (ref.get("commit") or {}).get("id", "")
        if not isinstance(head, str) or len(head) != 40:
            raise Failure("gitlab_default_branch_sha_missing")
        return branch, head

    def default_lock_digest(self):
        branch, head = self.default_branch()
        try:
            blob = gitlab(
                f"projects/{self.id}/repository/files/uv.lock?ref={head}",
                bot_token(self.id),
            )
        except Failure as exc:
            if str(exc) == "gitlab_http_404":
                return branch, head, None
            raise
        raw = base64.b64decode(blob.get("content") or "")
        return branch, head, hashlib.sha256(raw).hexdigest()

    def remote_branch_sha(self, branch):
        try:
            ref = gitlab(
                f"projects/{self.id}/repository/branches/{quote(branch, safe='')}",
                bot_token(self.id),
            )
            head = (ref.get("commit") or {}).get("id", "")
            return head if isinstance(head, str) and len(head) == 40 else None
        except Failure as exc:
            if str(exc) == "gitlab_http_404":
                return None
            raise

    def remote_branch_exists(self, branch):
        return self.remote_branch_sha(branch) is not None

    def verify_pull_request(self, number, branch, expected_sha, target_branch):
        mr = self.get(f"/{int(number)}")
        if (
            mr.get("state") != "opened"
            or is_draft(mr)
            or mr.get("source_branch") != branch
            or (expected_sha is not None and mr.get("sha") != expected_sha)
            or mr.get("target_branch") != target_branch
            or mr.get("source_project_id") != self.id
            or mr.get("target_project_id") != self.id
        ):
            raise Failure("pull_request_verification_failed")
        return str(mr["iid"]), mr["web_url"]

    def find_pull_request(self, branch, *, expected_sha=None, target_branch=None):
        found = self.find_any_pull_request(
            branch, expected_sha=expected_sha, target_branch=target_branch, open_only=True
        )
        return (found[0], found[1]) if found is not None else None

    def find_any_pull_request(
        self, branch, *, expected_sha=None, target_branch=None, open_only=False
    ):
        state = "opened" if open_only else "all"
        token = bot_token(self.id)
        page = 1
        while True:
            rows = gitlab(
                f"projects/{self.id}/merge_requests?state={state}&source_branch={quote(branch, safe='')}&per_page=100&page={page}",
                token,
            )
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            for row in rows:
                row_state = row.get("state")
                if open_only and (row_state != "opened" or is_draft(row)):
                    continue
                if (
                    row.get("source_branch") == branch
                    and row.get("source_project_id") == self.id
                    and row.get("target_project_id") == self.id
                    and (expected_sha is None or row.get("sha") == expected_sha)
                    and (
                        target_branch is None
                        or row.get("target_branch") == target_branch
                    )
                ):
                    return str(row["iid"]), row["web_url"], row_state
            if len(rows) < 100:
                return None
            page += 1

    def assigned_issues(self, bot):
        bot_id = int(bot["id"])
        token = bot_token(self.id)
        result = []
        page = 1
        while True:
            rows = gitlab(
                f"projects/{self.id}/issues?state=opened&assignee_id={bot_id}&per_page=100&page={page}",
                token,
            )
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            for row in rows:
                if row.get("confidential"):
                    continue
                assignees = row.get("assignees") or []
                if any(a.get("id") == bot_id for a in assignees if isinstance(a, dict)):
                    result.append(row)
            if len(rows) < 100:
                return result
            page += 1

    def issue(self, iid):
        row = gitlab(f"projects/{self.id}/issues/{int(iid)}", bot_token(self.id))
        if row.get("iid") != int(iid):
            raise Failure("gitlab_issue_mismatch")
        return row

    def issue_comments(self, iid):
        token = bot_token(self.id)
        result = []
        page = 1
        while True:
            rows = gitlab(
                f"projects/{self.id}/issues/{int(iid)}/notes?sort=asc&order_by=created_at&per_page=100&page={page}",
                token,
            )
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            result.extend(
                r
                for r in rows
                if not r.get("system")
                and not r.get("internal")
                and not r.get("confidential")
            )
            if len(rows) < 100:
                return result
            page += 1

    def is_trusted_commenter(self, comment, bot_id):
        author = comment.get("author") or {}
        uid = author.get("id")
        if not isinstance(uid, int) or uid == bot_id or comment.get("system"):
            return False
        try:
            member = gitlab(
                f"projects/{self.id}/members/all/{uid}", bot_token(self.id)
            )
        except Failure as exc:
            if str(exc) == "gitlab_http_404":
                return False
            raise
        return (
            isinstance(member, dict)
            and isinstance(member.get("access_level"), int)
            and member["access_level"] >= 20
        )

    def post_issue_comment(self, iid, body, *, bot_id=None):
        self.verify()
        if bot_id is not None and self.identity()["id"] != bot_id:
            raise Failure("bot_identity_changed")
        token = bot_token(self.id)
        res = gitlab(
            f"projects/{self.id}/issues/{int(iid)}/notes",
            token,
            {"body": body},
            "POST",
        )
        cid = str(res["id"])
        saved = gitlab(f"projects/{self.id}/issues/{int(iid)}/notes/{cid}", token)
        if (
            saved.get("body", "").strip() != body.strip()
            or (
                bot_id is not None
                and (saved.get("author") or {}).get("id") != bot_id
            )
        ):
            raise Failure("issue_comment_mismatch")
        return cid, ""

    def react_issue(self, iid, emoji="eyes", *, comment_id=None):
        token = bot_token(self.id)
        path = (
            f"projects/{self.id}/issues/{int(iid)}/notes/{int(comment_id)}/award_emoji"
            if comment_id is not None
            else f"projects/{self.id}/issues/{int(iid)}/award_emoji"
        )
        try:
            gitlab(path, token, {"name": emoji}, "POST")
        except Failure as exc:
            # GitLab returns 400/404/409 when this bot already awarded the same emoji.
            if str(exc) in ("gitlab_http_400", "gitlab_http_404", "gitlab_http_409"):
                return False
            raise
        return True

    def create_pull_request(
        self, title, head_branch, base_branch, body, *, expected_sha=None
    ):
        self.verify()
        self.identity()
        res = gitlab(
            f"projects/{self.id}/merge_requests",
            bot_token(self.id),
            {
                "title": title,
                "source_branch": head_branch,
                "target_branch": base_branch,
                "description": body,
            },
            "POST",
        )
        number = str(res["iid"])
        return self.verify_pull_request(
            number, head_branch, expected_sha, base_branch
        )

    def get(self, endpoint):
        return gitlab(
            f"projects/{self.id}/merge_requests{endpoint}", bot_token(self.id)
        )

    def pages(self, endpoint):
        sep = "&" if "?" in endpoint else "?"
        page = 1
        while True:
            rows = self.get(f"{endpoint}{sep}per_page=100&page={page}")
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            yield from rows
            if len(rows) < 100:
                return
            page += 1
