"""Supervise repository listeners, the review worker and service health."""

import fcntl
import json
import logging
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from websockets.exceptions import WebSocketException

from review_bot.github import webhook
from review_bot.gitlab import listener as gitlab_listener
from review_bot.issues import worker as issue_worker
from review_bot.paths import DATA, LOG
from review_bot.projects import Failure
from review_bot.review import worker

log = logging.getLogger("review")
READY = {}


def listen(policy, wake):
    delay = 3
    while True:
        start = time.monotonic()
        try:
            project = policy.resolve()
            log.info(
                "CONNECT path=%s project=%s features=%s review=%s",
                policy.label,
                project.id,
                ",".join(policy.features) or "none",
                policy.review_mrs if policy.auto_review else "off",
            )
            if policy.provider == "github":
                project.listen(worker, READY, wake)
                return
            gitlab_listener.listen(project, READY)
        except (
            OSError,
            WebSocketException,
            Failure,
            json.JSONDecodeError,
        ) as exc:
            READY.pop(policy.label, None)
            if time.monotonic() - start > 120:
                delay = 3
            reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
            wait = max(delay, getattr(exc, "retry_seconds", 0))
            log.warning(
                "RECONNECT path=%s reason=%s retry_seconds=%d",
                policy.label,
                reason,
                wait,
            )
            time.sleep(wait)
            delay = min(120, delay * 2)


def main(policies):
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "listener.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another listener owns the state directory") from None
        run(policies)


def run(policies):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG, maxBytes=2_000_000, backupCount=4)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    log.addHandler(handler)
    alerts = RotatingFileHandler(
        LOG.with_name("alerts.log"), maxBytes=512_000, backupCount=2
    )
    alerts.setLevel(logging.ERROR)
    alerts.setFormatter(handler.formatter)
    log.addHandler(alerts)
    console = logging.StreamHandler()
    console.setFormatter(handler.formatter)
    log.addHandler(console)
    log.setLevel(logging.INFO)
    log.info(
        "START projects=%d queue_only=%d publishing_projects=%d issue_projects=%d",
        len(policies),
        sum(p.publish == "queue" for p in policies),
        sum(bool(p.publish) and p.publish != "queue" for p in policies),
        sum(p.auto_issues for p in policies),
    )
    wakes = {p.label: threading.Event() for p in policies}
    webhook.start(policies, wakes)
    worker.start()
    if any(p.auto_issues for p in policies):
        issue_worker.start()
    threads = [
        threading.Thread(
            target=listen,
            args=(policy, wakes[policy.label]),
            name=policy.label,
            daemon=True,
        )
        for policy in policies
    ]
    for thread in threads:
        thread.start()
    # A crashed listener must not leave a silently half-running service.
    while all(t.is_alive() for t in threads):
        if all(
            time.monotonic() - READY.get(p.label, float("-inf"))
            < (375 if p.provider == "github" else 75)
            for p in policies
        ):
            Path("/tmp/subscriptions-ready").touch()
        time.sleep(5)
    raise SystemExit("listener thread stopped")
