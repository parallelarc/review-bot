"""Bounded per-project issue queue with durable rotation and partial-scan fairness."""

import json
import logging
import threading
from collections import deque

from review_bot import paths

log = logging.getLogger("review.issues")


class IssueQueue:
    """Bounded per-project queue with deduplicated order, active requeue, and durable fair rotation."""

    def __init__(self, data_dir=None):
        self._data_dir = data_dir or (lambda: paths.DATA)
        self.cond = threading.Condition()
        self.order = deque()
        self.waiting = {}
        self.active = None
        self.active_trigger = None
        self.requeue = {}
        self.rotation = {}
        self.projects = {}
        self.unsaved = set()

    def _rotation_path(self, pid):
        return self._data_dir() / f"{pid}-issue-rotation.json"

    def _load_rotation(self, pid):
        try:
            raw = json.loads(self._rotation_path(pid).read_text(encoding="utf-8"))
            if isinstance(raw, list) and all(isinstance(i, str) for i in raw):
                return raw
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            log.warning("ISSUE_ROTATION_UNAVAILABLE project=%s", pid)
        return []

    def _save_rotation(self, pid, order):
        prev = self.rotation.get(pid)
        if prev == order and pid not in self.unsaved:
            return
        self.rotation[pid] = order
        path = self._rotation_path(pid)
        try:
            if len(order) > 1:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(order), encoding="utf-8")
                tmp.replace(path)
            elif (prev and len(prev) > 1) or pid in self.unsaved:
                path.unlink(missing_ok=True)
            self.unsaved.discard(pid)
        except OSError:
            self.unsaved.add(pid)
            log.error("ISSUE_ROTATION_SAVE_FAILED project=%s", pid)

    def _prune_order(self):
        seen = set()
        cleaned = deque()
        for key in self.order:
            if key in self.waiting and key not in seen:
                seen.add(key)
                cleaned.append(key)
        self.order = cleaned

    def submit_batch(self, project, items, *, partial=False):
        """Enqueue up to queue_limit items per project without rotating on idle scans.

        When partial=True (e.g. a scan hit a rate limit or item error), update/add
        discovered candidates without evicting unverified waiting tasks, and record all
        confirmed eligible candidates (including over-limit ones) in the rotation ring.
        """
        pid = project.id
        limit = project.policy.queue_limit
        with self.cond:
            self.projects[pid] = project
            if pid not in self.rotation:
                self.rotation[pid] = self._load_rotation(pid)
            prev = self.rotation[pid]
            rank = {iid: idx for idx, iid in enumerate(prev)}
            ordered = sorted(
                items,
                key=lambda pair: (
                    pair[0] not in rank,
                    rank.get(pair[0], 0),
                    int(pair[0]),
                ),
            )
            eligible = []
            for iid, trigger in ordered:
                key = (pid, iid)
                if self.active == key:
                    if trigger != self.active_trigger:
                        self.requeue[key] = (project, iid, trigger)
                    continue
                eligible.append((iid, trigger))
            if partial:
                existing_count = sum(1 for k in self.waiting if k[0] == pid)
                enqueued = 0
                for iid, trigger in eligible:
                    key = (pid, iid)
                    if key in self.waiting:
                        self.waiting[key] = (project, iid, trigger)
                        continue
                    if existing_count >= limit:
                        continue
                    self.waiting[key] = (project, iid, trigger)
                    self.order.append(key)
                    existing_count += 1
                    enqueued += 1
                all_seen_ids = [iid for iid, _ in ordered]
                if all_seen_ids:
                    self._save_rotation(
                        pid,
                        [
                            *prev,
                            *[iid for iid in all_seen_ids if iid not in prev],
                        ],
                    )
                if enqueued:
                    self.cond.notify()
                return enqueued

            selected = eligible[:limit]
            selected_ids = {iid for iid, _ in selected}
            evicted = False
            for key in [
                k for k in self.waiting if k[0] == pid and k[1] not in selected_ids
            ]:
                self.waiting.pop(key, None)
                evicted = True
            if evicted:
                self._prune_order()
            enqueued = 0
            for iid, trigger in selected:
                key = (pid, iid)
                if key in self.waiting:
                    self.waiting[key] = (project, iid, trigger)
                    continue
                self.waiting[key] = (project, iid, trigger)
                self.order.append(key)
                enqueued += 1
            all_ids = [iid for iid, _ in ordered]
            self._save_rotation(
                pid,
                [
                    *[iid for iid in prev if iid in all_ids],
                    *[iid for iid in all_ids if iid not in prev],
                ],
            )
            if enqueued:
                self.cond.notify()
            return len(selected)

    def submit(self, project, iid, trigger_key):
        iid = str(int(iid))
        key = (project.id, iid)
        with self.cond:
            self.projects[project.id] = project
            if self.active == key:
                if trigger_key != self.active_trigger:
                    self.requeue[key] = (project, iid, trigger_key)
                return
            if key in self.waiting:
                self.waiting[key] = (project, iid, trigger_key)
                return
            queued = sum(1 for pid, _ in self.waiting if pid == project.id)
            if queued >= project.policy.queue_limit:
                return
            self.waiting[key] = (project, iid, trigger_key)
            self.order.append(key)
            self.cond.notify()

    def discard(self, project, iid):
        iid = str(int(iid))
        key = (project.id, iid)
        with self.cond:
            self.waiting.pop(key, None)
            self.requeue.pop(key, None)
            self._prune_order()

    def get(self):
        with self.cond:
            while True:
                while self.order:
                    key = self.order.popleft()
                    item = self.waiting.pop(key, None)
                    if item is not None:
                        self.active = key
                        self.active_trigger = item[2]
                        pid, iid = key
                        if pid not in self.rotation:
                            self.rotation[pid] = self._load_rotation(pid)
                        rot = [x for x in self.rotation.get(pid, []) if x != iid]
                        rot.append(iid)
                        self._save_rotation(pid, rot)
                        return item
                self.cond.wait()

    def task_done(self):
        with self.cond:
            finished = self.active
            self.active = None
            self.active_trigger = None
            follow = self.requeue.pop(finished, None) if finished is not None else None
            if follow is not None:
                project, iid, trigger = follow
                key = (project.id, iid)
                if key not in self.waiting:
                    queued = sum(1 for pid, _ in self.waiting if pid == project.id)
                    if queued < project.policy.queue_limit:
                        self.waiting[key] = follow
                        self.order.append(key)
                        self.cond.notify()
