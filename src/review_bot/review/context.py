"""Build read-only inputs from Git objects, never from the developer's checkout."""

import base64
import fcntl
import os
import posixpath
import re
import subprocess
from pathlib import PurePosixPath

from review_bot.paths import DATA
from review_bot.projects import Failure, bot_token


def git_auth_env(project):
    host = project.policy.host
    if project.policy.provider == "github":
        username, token = "x-access-token", project.token
    else:
        username, token = "oauth2", bot_token(project.id)
    extra = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.followRedirects",
        "GIT_CONFIG_VALUE_0": "false",
    }
    if token:
        auth = base64.b64encode(f"{username}:{token}".encode()).decode()
        extra.update(
            GIT_CONFIG_COUNT="2",
            GIT_CONFIG_KEY_1=f"http.https://{host}/.extraHeader",
            GIT_CONFIG_VALUE_1="Authorization: Basic " + auth,
        )
    return extra


def pack_commit(repo_wrapper, sha, out_file):
    """Pack a single commit and its superproject tree/blobs (excluding mode 160000 submodule gitlinks)."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Failure("invalid_commit_sha")
    tree_entries = repo_wrapper.git(
        "ls-tree", "-r", "-t", "--format=%(objectmode) %(objectname)", sha
    )
    objects = "".join(
        line.split(" ", 1)[1] + "\n"
        for line in tree_entries.splitlines()
        if " " in line and not line.startswith("160000 ")
    )
    root = repo_wrapper.git("rev-parse", sha + "^{tree}")
    out_file.seek(0)
    out_file.truncate(0)
    subprocess.run(
        ["/usr/bin/git", "pack-objects", "--stdout", "--quiet"],
        input=(sha + "\n" + root + objects).encode("utf-8"),
        cwd=repo_wrapper.repo,
        stdout=out_file,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=90,
    )
    out_file.flush()
    out_file.seek(0)


def imported_files(text, tree):
    # Work on the snapshot's file names only. Review inputs may be truncated.
    for module, names in re.findall(
        r"^(?:from|import) ([\w.]+)(?:[ \t]+import[ \t]+([^\n]+))?",
        text,
        re.MULTILINE,
    ):
        for root in ("", "src/"):
            stem = root + module.replace(".", "/")
            if stem + ".py" in tree:
                yield stem + ".py"
                break
            if stem + "/__init__.py" in tree:
                yield stem + "/__init__.py"
                for item in names.split(","):
                    name = item.strip().split(" ", 1)[0]
                    if name.isidentifier() and f"{stem}/{name}.py" in tree:
                        yield f"{stem}/{name}.py"
                break


class Snapshot:
    def __init__(self, project, *commits):
        self.cards_prefix = project.policy.cards_dir.removesuffix("/") + "/"
        self.repo = DATA / "git" / f"{project.id}.git"
        self.repo.mkdir(mode=0o700, parents=True, exist_ok=True)
        unique_commits = list(dict.fromkeys(commits))
        for sha in unique_commits:
            if not re.fullmatch("[a-f0-9]{40}", sha):
                raise Failure("invalid commit")
        with (self.repo / ".fetch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not (self.repo / "HEAD").exists():
                self.git("init", "--bare", "-q")
            missing = [
                f"{sha}:refs/snapshots/{sha}"
                for sha in unique_commits
                if not (self.repo / "refs/snapshots" / sha).exists()
            ]
            if missing:
                remote = f"https://{project.policy.host}/{project.policy.path}.git"
                self.git(
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--depth=1",
                    "--no-recurse-submodules",
                    remote,
                    *missing,
                    extra=git_auth_env(project),
                )

    def git(self, *args, extra=None):
        return subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.quotePath=false",
                *args,
            ],
            cwd=self.repo,
            env={
                **os.environ,
                **(extra or {}),
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ALLOW_PROTOCOL": "https",
            },
            check=True,
            timeout=180,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ).stdout.decode("utf-8", "replace")

    def changes(self, start, head):
        args = ("diff", "--no-ext-diff", "--no-textconv", "--find-renames")
        paths = self.git(*args, "--name-only", "-z", start, head, "--").split("\0")[:-1]
        patch = self.git(*args, "--unified=5", start, head, "--")
        return paths, patch

    def files(self, sha):
        return set(self.git("ls-tree", "-rz", "--name-only", sha).split("\0")[:-1])

    def read(self, sha, name):
        mode = self.git("ls-tree", sha, "--", ":(literal)" + name)
        if not mode.startswith(("100644 ", "100755 ", "120000 ")):
            return ""
        text = self.git("cat-file", "blob", f"{sha}:{name}")
        if mode.startswith("120000 "):
            target = posixpath.normpath(posixpath.join(posixpath.dirname(name), text))
            if target.startswith(("/", "../")) or not self.git(
                "ls-tree", sha, "--", ":(literal)" + target
            ).startswith(("100644 ", "100755 ")):
                return ""
            text = self.git("cat-file", "blob", f"{sha}:{target}")
        return "" if "\0" in text else text

    def context(self, base, head, changed):
        # Read applicable rules from the target-side base first, including AGENTS.md symlinks.
        original = self.files(base)
        tree = self.files(head)
        docs = {}
        omitted = []
        budget = 105000

        def add(sha, name, limit=20000):
            nonlocal budget
            key = ("base/" if sha == base else "head/") + name
            if key in docs:
                return
            if budget <= 0:
                if key not in omitted:
                    omitted.append(key)
                return
            text = self.read(sha, name)
            if not text:
                return
            room = min(limit, budget)
            if len(text) > room:
                omitted.append(key)
                text = text[:room]
            docs[key] = text
            budget -= len(text)

        rules = {
            str(parent / "AGENTS.md")
            for file in changed
            for parent in PurePosixPath(file).parents
        }
        for name in sorted(rules, key=lambda n: (n.count("/"), n)):
            if name in original:
                add(base, name)
            elif name in tree:
                add(head, name)
        links = []
        for card in sorted(
            n for n in tree if n.startswith(self.cards_prefix) and n.endswith(".md")
        ):
            body = self.read(head, card)
            targets = [
                posixpath.normpath(
                    posixpath.join(posixpath.dirname(card), ref.split("#")[0])
                )
                for ref in re.findall(r"\]\(([^)]+)\)", body)
                if "://" not in ref
            ]
            if (
                card in changed
                or set(targets).intersection(changed)
                or any(
                    PurePosixPath(file).stem == PurePosixPath(card).stem
                    for file in changed
                )
            ):
                add(head, card)
                links.extend(targets)
        for n in dict.fromkeys(links):
            if (
                n in tree
                and n.endswith((".yaml", ".yml", ".toml"))
                and n not in changed
            ):
                add(head, n, 5000)
        sources = [
            n
            for n in changed
            if n in tree
            and n.endswith(
                (".py", ".ts", ".js", ".go", ".rs", ".yaml", ".yml", ".toml", ".sh")
            )
        ]
        for name in sorted(sources, key=lambda n: not n.endswith(".py")):
            add(head, name)
        # Supply configuration and imported modules even when the diff doesn't touch them.
        for text in list(docs.values()):
            links.extend(imported_files(text, tree))
        for n in dict.fromkeys(links):
            if n in tree and n.endswith((".py", ".yaml", ".yml", ".md", ".toml")):
                add(head, n, 10000)
        return docs, omitted
