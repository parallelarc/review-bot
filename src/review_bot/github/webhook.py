"""Optional signed GitHub notifications. Only wake an authenticated API scan."""

import hashlib
import hmac
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from review_bot.projects import secret

log = logging.getLogger("review.github")


def dispatch(routes, body, signature, event):
    data = json.loads(body)
    repo = data["repository"]
    policy, key, wake = routes[repo["id"]]
    digest = "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()
    if (
        not hmac.compare_digest(signature, digest)
        or repo["full_name"].casefold() != policy.path.casefold()
    ):
        return False
    if event == "pull_request":
        wake.set()
    elif event == "issues" and policy.auto_issues:
        wake.set()
    elif event in (
        "pull_request_review_comment",
        "pull_request_review",
        "issue_comment",
    ):
        pr = data.get("pull_request") or data.get("issue", {})
        if event == "issue_comment" and "pull_request" not in pr:
            if policy.auto_issues:
                wake.set()
        elif event != "issue_comment" or "pull_request" in pr:
            obj = data.get("comment") or data.get("review", {})
            log.info(
                "PR_COMMENT project=%s #%d event=%s id=%d action=%r",
                policy.key,
                int(pr["number"]),
                event,
                int(obj["id"]),
                data.get("action"),
            )
    return True


def start(policies, wakes):
    routes = {
        p.project_id: (
            p,
            secret(f"GITHUB_WEBHOOK_SECRET_{p.project_id}").encode(),
            wakes[p.label],
        )
        for p in policies
        if p.webhook
    }
    if not routes:
        return

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def do_POST(self):
            ok = False
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if self.path == "/github" and 0 < size <= 2 * 1024 * 1024:
                    body = self.rfile.read(size)
                    ok = len(body) == size and dispatch(
                        routes,
                        body,
                        self.headers.get("X-Hub-Signature-256", ""),
                        self.headers.get("X-GitHub-Event", ""),
                    )
            except (
                KeyError,
                ValueError,
                TypeError,
                AttributeError,
                RecursionError,
                OSError,
            ):
                pass
            self.send_response(202 if ok else 403)
            self.end_headers()

    server = HTTPServer(("0.0.0.0", 8765), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
