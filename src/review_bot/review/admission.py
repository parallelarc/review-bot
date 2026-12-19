"""Bounded per-project queues for the single review worker."""

import json
import logging
import threading
from collections import OrderedDict

from review_bot import paths

log = logging.getLogger("review")
EXECUTION_LOCK = threading.Lock()


def rotation_path(project):
    return paths.DATA / f"{project.id}-rotation.json"


def load_rotation(project):
    try:
        order = json.loads(rotation_path(project).read_text())
        if isinstance(order, list) and all(isinstance(i, str) for i in order):
            return order
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        pass
    # Only the ordering is optional. The scanner revalidates every candidate.
    log.warning("ROTATION_UNAVAILABLE project=%s", project.id)
    return []


class ReviewQueue:
    def __init__(self):
        self.changed = threading.Condition()
        self.waiting = OrderedDict()
        self.running = None
        self.rotation = {}
        self.unsaved = set()

    def _remember(self, project, order):
        previous = self.rotation[project.id]
        if previous == order and project.id not in self.unsaved:
            return
        self.rotation[project.id] = order
        path = rotation_path(project)
        try:
            if len(order) > 1:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(order))
                tmp.replace(path)
            elif len(previous) > 1 or project.id in self.unsaved:
                path.unlink(missing_ok=True)
            self.unsaved.discard(project.id)
        except OSError:
            self.unsaved.add(project.id)
            log.error("ROTATION_SAVE_FAILED project=%s", project.id)

    def discard(self, project, iid):
        with self.changed:
            self.waiting.pop((project.id, iid), None)

    def batch(self, project, candidates, unchecked, previous):
        limit = project.policy.queue_limit
        # For a temporarily unavailable request, keep its last observed SHA
        # for rotation only. It is not eligible for this batch.
        heads = dict(candidates) | unchecked
        outstanding = list(heads)
        if len(outstanding) > limit:
            outstanding.sort(key=int)
        # Keep the running head recoverable on disk, behind every actual
        # waiter. A newer head of that same request still needs a queue slot.
        with self.changed:
            if project.id not in self.rotation:
                self.rotation[project.id] = load_rotation(project)
            # Preserve the position of temporarily unchecked requests. A new
            # arrival must not jump ahead of an older request waiting to retry.
            prior = self.rotation[project.id] + [iid for iid, _ in previous]
            order = OrderedDict.fromkeys(
                iid for iid in prior + outstanding if iid in heads
            )
            active = (
                self.running[1:3]
                if self.running and self.running[0].id == project.id
                else None
            )
            if active and heads.get(active[0]) == active[1]:
                # The branch may have moved back to the running commit.
                if active[0] not in unchecked:
                    self.waiting.pop((project.id, active[0]), None)
                order.move_to_end(active[0])
            queued = {iid for pid, iid in self.waiting if pid == project.id}
            self._remember(project, list(order))
        ranks = {iid: rank for rank, iid in enumerate(order)}
        candidates.sort(key=lambda pair: (pair[0] not in queued, ranks[pair[0]]))
        waiting, deferred = candidates[:limit], dict(candidates[limit:])
        if deferred:
            log.info(
                "REVIEW_DEFERRED project=%s count=%d reason=queue_limit",
                project.id,
                len(deferred),
            )
        return waiting, deferred

    def submit(self, project, iid, sha, path, *, recovery=False):
        key = project.id, iid
        with self.changed:
            if self.running and self.running[3] == path:
                if not recovery:
                    self.waiting.pop(key, None)
                return
            if key in self.waiting:
                # A pending note for an older revision must not displace the live head.
                if recovery or self.waiting[key][2] == sha:
                    return
                log.info(
                    "REVIEW_COALESCED project=%s mr=%s sha=%s", project.id, iid, sha
                )
            elif (
                sum(pid == project.id for pid, _ in self.waiting)
                >= project.policy.queue_limit
            ):
                log.info(
                    "REVIEW_DEFERRED project=%s mr=%s reason=queue_limit",
                    project.id,
                    iid,
                )
                return
            self.waiting[key] = project, iid, sha, path
            self.changed.notify()

    def get(self):
        with self.changed:
            self.changed.wait_for(lambda: self.waiting)
            _, job = self.waiting.popitem(last=False)
            self.running = job
            project, iid, _, _ = job
            order = self.rotation.get(project.id, [])
            if len(order) > 1 and iid in order:
                # A restart before the next scan must not retry the same head first.
                self._remember(project, [i for i in order if i != iid] + [iid])
            return job

    def task_done(self):
        with self.changed:
            self.running = None
