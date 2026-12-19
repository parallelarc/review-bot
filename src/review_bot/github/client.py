"""GitHub.com repository access and durable tracking of observed PR heads."""

import base64
import fcntl
import hashlib
import http.client
import json
import logging
import math
import re
import ssl
import time
from urllib.parse import quote

from review_bot import paths
from review_bot.projects import Failure, is_draft, secret

log = logging.getLogger("review.github")
INTERVAL = 300
BACKOFF = {}


class RateLimited(Failure):
    def __init__(self, until):
        self.retry_seconds = max(1, math.ceil(until - time.time()))
        super().__init__(f"github_rate_limited_wait_{self.retry_seconds}s")


def sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise Failure("invalid_github_sha")
    return value


def request(token, path, payload=None, method=None, cache=None):
    quota = hashlib.sha256(token.encode()).digest()
    if BACKOFF.get(quota, 0) > time.time():
        raise RateLimited(BACKOFF[quota])
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "local-review-bot",
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if cache is not None and path in cache:
        headers["If-None-Match"] = cache[path][0]
    # A TLS EOF during setup cannot have submitted a comment. After request()
    # starts, leave ambiguous writes to the existing read-back and queue logic.
    for attempt in range(1, 4):
        conn = http.client.HTTPSConnection("api.github.com", timeout=30)
        try:
            conn.connect()
            break
        except OSError as exc:
            conn.close()
            if not isinstance(exc, ssl.SSLEOFError) or attempt == 3:
                raise
            log.warning("GITHUB_TLS_RETRY delay_seconds=%d", attempt)
            time.sleep(attempt)
    try:
        conn.request(
            method or ("GET" if payload is None else "POST"),
            path,
            body=None if payload is None else json.dumps(payload).encode(),
            headers=headers,
        )
        res = conn.getresponse()
        if res.status == 304 and cache is not None and path in cache:
            return cache[path][1]
        if res.status in (403, 429):
            retry = res.getheader("Retry-After") or ""
            reset = res.getheader("X-RateLimit-Reset") or ""
            if (
                res.status == 429
                or retry.isdecimal()
                or res.getheader("X-RateLimit-Remaining") == "0"
                # Secondary limits can return 403 without a Retry-After header.
                or b"rate limit" in res.read(8192).lower()
            ):
                until = time.time() + (int(retry) if retry.isdecimal() else 60)
                if reset.isdecimal() and res.getheader("X-RateLimit-Remaining") == "0":
                    until = max(until, int(reset) + 1)
                BACKOFF[quota] = until
                raise RateLimited(until)
        if not 200 <= res.status < 300:
            raise Failure(f"github_http_{res.status}")
        data = json.load(res)
        if cache is not None and res.getheader("ETag"):
            cache[path] = (res.getheader("ETag"), data)
        return data
    except http.client.HTTPException as exc:
        raise Failure("github_protocol_error") from exc
    finally:
        conn.close()


def save(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


class GitHubProject:
    def __init__(self, policy):
        self.policy = policy
        self.id = policy.key
        self.token = secret(
            f"GITHUB_TOKEN_{policy.project_id}", optional=not policy.github_bot_login
        )
        self.root = "/repos/" + policy.path
        self.cache = {}
        self.state_file = paths.DATA / f"{self.id}.json"

    def api(self, endpoint, payload=None, method=None, cache=None):
        return request(self.token, self.root + endpoint, payload, method, cache)

    def pages(self, endpoint, cache=None):
        sep = "&" if "?" in endpoint else "?"
        page = 1
        while True:
            rows = self.api(f"{endpoint}{sep}per_page=100&page={page}", cache=cache)
            if not isinstance(rows, list):
                raise Failure("invalid_github_page")
            yield from rows
            if len(rows) < 100:
                return
            page += 1

    def graphql(self, query, variables):
        result = request(
            self.token, "/graphql", {"query": query, "variables": variables}
        )
        errors = result.get("errors")
        if errors and all(e.get("type") == "FORBIDDEN" for e in errors):
            raise Failure("github_graphql_forbidden")
        if errors or not result.get("data"):
            raise Failure("github_graphql_error")
        return result["data"]

    def identity(self):
        expected = self.policy.github_bot_login
        if not expected or not self.token:
            raise Failure("github_bot_login_required")
        user = request(self.token, "/user")
        if user["login"].casefold() != expected.casefold():
            raise Failure("github_bot_login_mismatch")
        return user

    def verify(self, *, bot_id=None):
        info = self.api("")
        if (
            info["id"] != self.policy.project_id
            or info["full_name"].casefold() != self.policy.path.casefold()
        ):
            raise Failure("github_repository_mismatch")
        if self.policy.github_bot_login or bot_id is not None:
            user = self.identity()
            if bot_id is not None and user["id"] != bot_id:
                raise Failure("bot_identity_changed")
        return self

    def check(self):
        self.api("/pulls?state=open&per_page=1")
        if self.policy.auto_issues:
            self.identity()
            self.api("/issues?state=open&per_page=1")
        if self.policy.webhook:
            secret(f"GITHUB_WEBHOOK_SECRET_{self.policy.project_id}")

    def default_branch(self):
        info = self.api("")
        if (
            info.get("id") != self.policy.project_id
            or str(info.get("full_name", "")).casefold()
            != self.policy.path.casefold()
        ):
            raise Failure("github_repository_mismatch")
        branch = info.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise Failure("github_default_branch_missing")
        ref = self.api(f"/git/ref/heads/{quote(branch, safe='/')}")
        return branch, sha((ref.get("object") or {}).get("sha"))

    def default_lock_digest(self):
        branch, head = self.default_branch()
        try:
            blob = self.api(f"/contents/uv.lock?ref={head}")
        except Failure as exc:
            if str(exc) == "github_http_404":
                return branch, head, None
            raise
        if not isinstance(blob, dict) or blob.get("encoding") != "base64":
            return branch, head, None
        raw = base64.b64decode(blob.get("content") or "")
        return branch, head, hashlib.sha256(raw).hexdigest()

    def remote_branch_sha(self, branch):
        try:
            ref = self.api(f"/git/ref/heads/{quote(branch, safe='/')}")
            return sha((ref.get("object") or {}).get("sha"))
        except Failure as exc:
            if str(exc) == "github_http_404":
                return None
            raise

    def remote_branch_exists(self, branch):
        return self.remote_branch_sha(branch) is not None

    def verify_pull_request(self, number, branch, expected_sha, target_branch):
        pr = self.pull(number)
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        if (
            pr.get("state") != "open"
            or is_draft(pr)
            or head.get("ref") != branch
            or (expected_sha is not None and head.get("sha") != expected_sha)
            or (head.get("repo") or {}).get("id") != self.policy.project_id
            or base.get("ref") != target_branch
            or (base.get("repo") or {}).get("id") != self.policy.project_id
        ):
            raise Failure("pull_request_verification_failed")
        return str(pr["number"]), pr["html_url"]

    def find_pull_request(self, branch, *, expected_sha=None, target_branch=None):
        found = self.find_any_pull_request(
            branch, expected_sha=expected_sha, target_branch=target_branch, open_only=True
        )
        return (found[0], found[1]) if found is not None else None

    def find_any_pull_request(
        self, branch, *, expected_sha=None, target_branch=None, open_only=False
    ):
        owner = self.policy.path.split("/", 1)[0]
        state = "open" if open_only else "all"
        for row in self.pages(
            f"/pulls?state={state}&head={quote(f'{owner}:{branch}', safe='')}"
        ):
            head = row.get("head") or {}
            base = row.get("base") or {}
            row_state = "merged" if row.get("merged_at") else row.get("state")
            if open_only and (row_state != "open" or is_draft(row)):
                continue
            if (
                head.get("ref") == branch
                and (head.get("repo") or {}).get("id") == self.policy.project_id
                and (base.get("repo") or {}).get("id") == self.policy.project_id
                and (expected_sha is None or head.get("sha") == expected_sha)
                and (target_branch is None or base.get("ref") == target_branch)
            ):
                return str(row["number"]), row["html_url"], row_state
        return None

    def assigned_issues(self, bot):
        login = bot["login"]
        bot_id = bot["id"]
        result = []
        for row in self.pages(
            f"/issues?state=open&assignee={quote(login, safe='')}"
        ):
            if "pull_request" in row:
                continue
            assignees = row.get("assignees") or []
            if any(a.get("id") == bot_id for a in assignees if isinstance(a, dict)):
                result.append(row)
        return result

    def issue(self, iid):
        row = self.api(f"/issues/{int(iid)}")
        if "pull_request" in row or row.get("number") != int(iid):
            raise Failure("github_issue_mismatch")
        return row

    def issue_comments(self, iid):
        return list(self.pages(f"/issues/{int(iid)}/comments"))

    def is_trusted_commenter(self, comment, bot_id):
        user = comment.get("user") or {}
        if user.get("id") == bot_id:
            return False
        assoc = comment.get("author_association")
        if assoc == "OWNER":
            return True
        if assoc in ("COLLABORATOR", "MEMBER") and isinstance(user.get("login"), str) and user["login"]:
            # Organization membership or outside-collaborator Read access alone does not authorize agent control.
            try:
                perm = self.api(
                    f"/collaborators/{quote(user['login'], safe='')}/permission"
                )
            except Failure as exc:
                if str(exc) in ("github_http_403", "github_http_404"):
                    return False
                raise
            return isinstance(perm, dict) and (
                perm.get("permission") in ("admin", "maintain", "write", "triage")
                or perm.get("role_name") in ("admin", "maintain", "write", "triage")
            )
        return False

    def post_issue_comment(self, iid, body, *, bot_id=None):
        self.verify(bot_id=bot_id)
        res = self.api(f"/issues/{int(iid)}/comments", {"body": body}, "POST")
        cid = str(res["id"])
        saved = self.api(f"/issues/comments/{cid}")
        if (
            saved.get("body", "").strip() != body.strip()
            or (bot_id is not None and (saved.get("user") or {}).get("id") != bot_id)
        ):
            raise Failure("issue_comment_mismatch")
        return cid, saved.get("html_url", "")

    def react_issue(self, iid, emoji="eyes", *, comment_id=None):
        self.verify()
        path = (
            f"/issues/comments/{int(comment_id)}/reactions"
            if comment_id is not None
            else f"/issues/{int(iid)}/reactions"
        )
        self.api(path, {"content": emoji}, "POST")
        return True

    def create_pull_request(
        self, title, head_branch, base_branch, body, *, expected_sha=None
    ):
        self.verify()
        res = self.api(
            "/pulls",
            {
                "title": title,
                "head": head_branch,
                "base": base_branch,
                "body": body,
                "draft": False,
            },
            "POST",
        )
        number = str(res["number"])
        return self.verify_pull_request(
            number, head_branch, expected_sha, base_branch
        )

    def pull(self, iid):
        pr = self.api(f"/pulls/{int(iid)}")
        if (
            pr["number"] != int(iid)
            or pr["base"]["repo"]["id"] != self.policy.project_id
        ):
            raise Failure("github_pull_mismatch")
        return pr

    def require_head(self, iid, head):
        self.policy.require_head(iid, head, self.pull(iid))

    def record(self, pr, resolve=None):
        # GitHub has no GitLab-style MR versions. Persist the merge base for each observed head.
        number = int(pr["number"])
        head = sha(pr["head"]["sha"])
        base = sha(pr["base"]["sha"])
        path = paths.DATA / f"{self.id}-pr-{number}-versions.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = json.loads(path.read_text()) if path.exists() else []
            if not any(row["head_commit_sha"] == head for row in rows):
                rows.append(
                    {
                        "id": len(rows) + 1,
                        "head_commit_sha": head,
                        "target_sha": base,
                    }
                )
                save(path, rows)
            # Resolve comparisons in the worker. One unavailable diff must not block the scanner.
            for row in rows:
                if row["head_commit_sha"] == resolve and "base_commit_sha" not in row:
                    target = sha(row["target_sha"])
                    comparison = self.api(f"/compare/{target}...{resolve}?per_page=1")
                    row["base_commit_sha"] = sha(comparison["merge_base_commit"]["sha"])
                    save(path, rows)
            return rows

    def versions(self, iid, head=None):
        pr = self.pull(iid)
        current = head or pr["head"]["sha"]
        self.policy.require_head(iid, current, pr)
        return self.record(pr, current)

    def scan(self, review):
        opened = {}
        # Preserve PR event collection for listen-only (features=[]) as well as review-enabled repos;
        # skip open-PR polling only for issue-only repositories.
        if self.policy.auto_review or not self.policy.auto_issues:
            snapshot = (
                json.loads(self.state_file.read_text())
                if self.state_file.exists()
                else None
            )
            last = snapshot["open"] if snapshot else {}
            # Older snapshots may have several revisions of the same PR.
            pending = {iid: row["head"] for iid, row in last.items() if row.get("deferred")}
            pending.update((snapshot or {}).get("pending", []))
            pending.update((snapshot or {}).get("deferred", {}))
            skipped = set()
            for row in self.pages("/pulls?state=open", self.cache):
                iid = str(int(row["number"]))
                head = sha(row["head"]["sha"])
                prior = last.get(iid)
                draft = is_draft(row)
                opened[iid] = {"head": head, "updated": row["updated_at"], "draft": draft}
                if draft:
                    skipped.add(iid)
                    if not prior or not prior.get("draft") or prior["head"] != head:
                        log.info("DRAFT_SKIPPED project=%s #%s sha=%s", self.id, iid, head)
                    continue
                if not self.policy.trusted(iid, head, row):
                    opened[iid]["blocked"] = True
                    skipped.add(iid)
                    if not prior or not prior.get("blocked") or prior["head"] != head:
                        log.info("SOURCE_SKIPPED project=%s #%s sha=%s", self.id, iid, head)
                    continue
                approved = self.policy.fork_approvals.get(iid) == head
                if snapshot is None and not approved:
                    continue
                ready = prior and (prior.get("draft") or prior.get("blocked"))
                if prior and not ready and head == prior["head"]:
                    if approved or iid in pending:
                        pending[iid] = head
                    if row["updated_at"] != prior["updated"]:
                        log.info("PR_UPDATED project=%s #%s unchanged_head", self.id, iid)
                    continue
                log.info(
                    "%s project=%s #%s sha=%s",
                    "PR_NEW" if not prior else "PR_READY" if ready else "HEAD_CHANGED",
                    self.id,
                    iid,
                    head,
                )
                if self.policy.allows(iid):
                    pending[iid] = head
            for iid in last.keys() - opened.keys():
                log.info("PR_NO_LONGER_OPEN project=%s #%s", self.id, iid)
            state = review.plan(
                self,
                pending,
                opened.keys(),
                skipped,
                checkpoint=snapshot or {},
            )
            state["open"] = opened
            if state != snapshot:
                save(self.state_file, state)
            for iid, head in state["pending"]:
                review.enqueue(self, iid, head)
            review.resume_notes(self, skipped)
        if self.policy.auto_issues:
            from review_bot.issues import worker as issue_worker

            if not self.policy.auto_review:
                return issue_worker.scan(self)
            try:
                issue_worker.scan(self)
            except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
                reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
                log.warning("ISSUE_SCAN_FAILED project=%s reason=%s", self.id, reason)
        return len(opened)

    def listen(self, review, ready, wake):
        initial = True
        noun = (
            "issues"
            if (self.policy.auto_issues and not self.policy.auto_review)
            else "pulls"
        )
        while True:
            wake.clear()
            count = self.scan(review)
            ready[self.policy.label] = time.monotonic()
            log.info(
                "%s project=%s %s=%d",
                "READY" if initial else "RECONCILED",
                self.id,
                noun,
                count,
            )
            initial = False
            if wake.wait(INTERVAL):
                self.cache.clear()
