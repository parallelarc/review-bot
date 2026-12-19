"""Project configuration, credentials and review policy."""

import logging
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from review_bot.paths import APP

HOST = os.environ.get("GITLAB_HOST", "").lower()

CONFIG = APP / "projects.toml"


class Failure(Exception):
    """Only non-sensitive messages may be logged."""


def is_draft(row):
    value = row.get("draft", row.get("work_in_progress"))
    if type(value) is not bool:
        raise Failure("missing_draft_status")
    return value


ENV_FILE = Path.home() / ".env"
FEATURES = ("review", "issues", "feishu")
FEISHU_HOSTS = ("open.feishu.cn", "open.larksuite.com")
FEISHU_RECEIVE_ID_TYPES = ("chat_id", "open_id", "user_id", "union_id", "email")
FEISHU_REVIEW_MODES = ("issues", "all")


def bot_token(project_id):
    return secret(f"GITLAB_BOT_TOKEN_{project_id}")


def secret(
    key,
    *,
    optional=False,
    pattern=r"[A-Za-z0-9_.-]{16,512}",
    error="bot_token_missing_or_invalid",
):
    try:
        fd = os.open(ENV_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if optional and isinstance(exc, FileNotFoundError):
            return ""
        raise Failure("bot_env_unavailable") from exc
    with os.fdopen(fd, "r", encoding="utf-8") as source:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise Failure("bot_env_needs_private_permissions")
        values = [
            line.strip().partition("=")[2]
            for line in source
            if line.strip().startswith(key + "=")
        ]
    if optional and not values:
        return ""
    if len(values) != 1 or not re.fullmatch(pattern, values[0]):
        raise Failure(error)
    return values[0]


@dataclass(frozen=True)
class Policy:
    path: str
    project_id: int
    listen: bool = True
    features: tuple[str, ...] = ()
    auto_review: bool = False
    auto_issues: bool = False
    review_mrs: tuple[int, ...] | str = ()
    publish: bool | tuple[int, ...] | str = False
    cards_dir: str = "docs/cards"
    provider: str = "gitlab"
    github_bot_login: str | None = None
    webhook: bool = False
    fork_approvals: dict[str, str] = field(default_factory=dict)
    queue_limit: int = 10
    feishu_receive_id_type: str | None = None
    feishu_review_mode: str = "issues"
    feishu_host: str = "open.feishu.cn"

    def __post_init__(self):
        # Keep features and boolean capability flags strictly in sync.
        names = list(self.features)
        if self.auto_review and "review" not in names:
            names.append("review")
        if self.auto_issues and "issues" not in names:
            names.append("issues")
        normalized = tuple(names)
        object.__setattr__(self, "features", normalized)
        object.__setattr__(self, "auto_review", "review" in normalized)
        object.__setattr__(self, "auto_issues", "issues" in normalized)

    def has_feature(self, name):
        return name in self.features

    @property
    def key(self):
        return (
            f"github-{self.project_id}"
            if self.provider == "github"
            else self.project_id
        )

    @property
    def env_suffix(self):
        return (
            f"GITHUB_{self.project_id}"
            if self.provider == "github"
            else str(self.project_id)
        )

    @property
    def label(self):
        return f"{self.provider}:{self.path}"

    @property
    def platform(self):
        return "GitHub" if self.provider == "github" else "GitLab"

    @property
    def host(self):
        return "github.com" if self.provider == "github" else HOST

    @property
    def open_state(self):
        return "open" if self.provider == "github" else "opened"

    @property
    def mr_kind(self):
        return "PR" if self.provider == "github" else "MR"

    @property
    def web_root(self):
        suffix = "" if self.provider == "github" else "/-"
        return f"https://{self.host}/{self.path}{suffix}"

    def request_url(self, iid):
        resource = "pull" if self.provider == "github" else "merge_requests"
        return f"{self.web_root}/{resource}/{int(iid)}"

    def issue_url(self, iid):
        return f"{self.web_root}/issues/{int(iid)}"

    def compare_url(self, start, sha):
        if self.provider == "github":
            return f"{self.web_root}/compare/{start}..{sha}"
        return f"{self.web_root}/compare/{start}...{sha}?straight=true"

    def request_head(self, row):
        if not isinstance(row, dict):
            return None
        if self.provider == "github":
            return (row.get("head") or {}).get("sha")
        return row.get("sha")

    def issue_id(self, issue):
        key = "number" if self.provider == "github" else "iid"
        return str(int(issue[key]))

    def author_id(self, item):
        key = "user" if self.provider == "github" else "author"
        author = item.get(key) if isinstance(item, dict) else None
        return author.get("id") if isinstance(author, dict) else None

    def author_name(self, item):
        if not isinstance(item, dict):
            return "member"
        if self.provider == "github":
            return str((item.get("user") or {}).get("login") or "member")
        return str((item.get("author") or {}).get("username") or "member")

    def title(self, iid):
        prefix = "#" if self.provider == "github" else "!"
        return f"{self.path} {prefix}{iid}"

    def allows(self, iid):
        return (
            self.listen
            and self.auto_review
            and (self.review_mrs == "all" or int(iid) in self.review_mrs)
        )

    def publishes(self, iid):
        return (
            self.allows(iid)
            and self.publish != "queue"
            and bool(self.publish)
            and (self.publish == "all" or int(iid) in self.publish)
        )

    def notifies_feishu(self, iid):
        return self.allows(iid) and self.has_feature("feishu")

    def trusted(self, iid, head, row):
        # Only platform-assigned repository IDs establish origin. Neither a
        # familiar author nor an approval for a different revision is enough.
        try:
            if self.provider == "github":
                number = row["number"]
                actual = row["head"]["sha"]
                source = row["head"]["repo"]["id"]
                target = row["base"]["repo"]["id"]
            else:
                number, actual = row["iid"], row["sha"]
                source, target = row["source_project_id"], row["target_project_id"]
        except (TypeError, KeyError):
            return False
        return (
            type(number) is int
            and number > 0
            and str(number) == str(iid)
            and type(target) is int
            and target == self.project_id
            and type(source) is int
            and source > 0
            and isinstance(head, str)
            and re.fullmatch("[a-f0-9]{40}", head) is not None
            and actual == head
            and (source == target or self.fork_approvals.get(str(iid)) == head)
        )

    def require_head(self, iid, head, row):
        if is_draft(row):
            raise Failure("draft_mr")
        current = row["head"]["sha"] if self.provider == "github" else row["sha"]
        if current != head:
            raise Failure("superseded_head")
        if not self.allows(iid) or not self.trusted(iid, head, row):
            raise Failure("untrusted_source")

    def resolve(self):
        if self.provider == "github":
            from review_bot.github.client import GitHubProject

            return GitHubProject(self).verify()

        from review_bot.gitlab.client import GitLabProject

        return GitLabProject(self, self.project_id).verify()


def load(path=CONFIG):
    if HOST and not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", HOST):
        raise ValueError(
            "GITLAB_HOST must be a hostname without a scheme, port or path"
        )
    with path.open("rb") as f:
        data = tomllib.load(f)
    if set(data) != {"projects"} or not isinstance(data["projects"], list):
        raise ValueError("Expected [[projects]] entries")
    seen = set()
    ids = set()
    enabled = []
    for row in data["projects"]:
        if not isinstance(row, dict):
            raise TypeError("Expected a project table")
        if "daily_limit" in row:
            row.pop("daily_limit")
            logging.getLogger("review").warning(
                "daily_limit is ignored. Daily review quotas were removed. "
                "Remove daily_limit from projects.toml."
            )
        if "auto_issues" in row:
            raise ValueError(
                'Use features = ["issues"] instead of auto_issues in projects.toml'
            )
        uses_features = "features" in row
        if uses_features:
            if "auto_review" in row:
                raise ValueError(
                    "Use either features or legacy auto_review in a project table, not both"
                )
            raw_features = row["features"]
            if (
                not isinstance(raw_features, list)
                or not all(isinstance(item, str) for item in raw_features)
                or len(set(raw_features)) != len(raw_features)
                or any(item not in FEATURES for item in raw_features)
            ):
                raise ValueError(
                    "features must be a list of unique names from: "
                    + ", ".join(FEATURES)
                )
            row["features"] = tuple(raw_features)
            if "review" in row["features"] and "review_mrs" not in row:
                row["review_mrs"] = "all"
        elif "auto_review" in row and type(row["auto_review"]) is not bool:
            raise ValueError("switches must be booleans")
        for option in ("review_mrs", "publish"):
            mrs = row.get(option, [] if option == "review_mrs" else False)
            if mrs == "all" or (
                option == "publish" and (mrs is False or mrs == "queue")
            ):
                continue
            if (
                not isinstance(mrs, list)
                or not all(type(x) is int and x > 0 for x in mrs)
                or len(set(mrs)) != len(mrs)
            ):
                raise ValueError(f'{option} requires unique positive integers or "all"')
            row[option] = tuple(mrs)
        try:
            policy = Policy(**row)
        except TypeError as exc:
            raise ValueError(
                "Missing path or project_id, or unknown project setting"
            ) from exc
        name = policy.path
        if (
            not isinstance(name, str)
            or not re.fullmatch(
                r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*/)+[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name
            )
            or name.endswith(".git")
        ):
            raise ValueError("Expected namespace/project path")
        if (
            policy.provider not in ("gitlab", "github")
            or type(policy.webhook) is not bool
        ):
            raise ValueError("Expected provider gitlab or github and a boolean webhook")
        if policy.label.casefold() in seen:
            raise ValueError(f"Duplicate project {name}")
        seen.add(policy.label.casefold())
        if type(policy.project_id) is not int or policy.project_id < 1:
            raise ValueError(f"{name}: project_id must be a positive integer")
        if type(policy.queue_limit) is not int or policy.queue_limit <= 0:
            raise ValueError(f"{name}: queue_limit must be a positive integer")
        if not isinstance(policy.fork_approvals, dict) or not all(
            re.fullmatch("[1-9][0-9]*", iid)
            and isinstance(head, str)
            and re.fullmatch("[a-f0-9]{40}", head)
            for iid, head in policy.fork_approvals.items()
        ):
            raise ValueError(
                f"{name}: fork_approvals must map request numbers to full lowercase commit SHAs"
            )
        if policy.provider == "github":
            if name.count("/") != 1:
                raise ValueError("GitHub needs owner/repository and numeric project_id")
            login = policy.github_bot_login
            if login is not None and (
                not isinstance(login, str)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login)
            ):
                raise ValueError("invalid github_bot_login")
            if policy.publish and policy.publish != "queue" and not login:
                raise ValueError(
                    "Set github_bot_login before enabling GitHub publishing"
                )
            if policy.auto_issues and not login:
                raise ValueError(
                    'Set github_bot_login before enabling the "issues" feature on GitHub'
                )
        elif policy.webhook or policy.github_bot_login is not None:
            raise ValueError("webhook and github_bot_login are GitHub-only settings")
        elif policy.listen and not HOST:
            raise ValueError("Set GITLAB_HOST to your GitLab hostname")
        if policy.key in ids:
            raise ValueError(f"Duplicate project ID {policy.key}")
        ids.add(policy.key)
        directory = policy.cards_dir
        if (
            not isinstance(directory, str)
            or not directory.strip()
            or "\\" in directory
            or "\x00" in directory
            or any(
                part in ("", ".", "..")
                for part in directory.removesuffix("/").split("/")
            )
        ):
            raise ValueError(
                f"{name}: cards_dir must be a repository-relative directory"
            )
        if any(
            type(x) is not bool
            for x in (policy.listen, policy.auto_review, policy.auto_issues)
        ):
            raise ValueError(f"{name}: switches must be booleans")
        if (
            policy.feishu_receive_id_type is not None
            and policy.feishu_receive_id_type not in FEISHU_RECEIVE_ID_TYPES
        ):
            raise ValueError(
                f"{name}: feishu_receive_id_type must be one of "
                + ", ".join(FEISHU_RECEIVE_ID_TYPES)
            )
        if policy.feishu_review_mode not in FEISHU_REVIEW_MODES:
            raise ValueError(
                f"{name}: feishu_review_mode must be one of "
                + ", ".join(FEISHU_REVIEW_MODES)
            )
        if policy.feishu_host not in FEISHU_HOSTS:
            raise ValueError(
                f"{name}: feishu_host must be one of " + ", ".join(FEISHU_HOSTS)
            )
        if policy.has_feature("feishu"):
            if policy.feishu_receive_id_type is None:
                raise ValueError(
                    f'{name}: set feishu_receive_id_type before enabling the "feishu" feature'
                )
            if not (policy.auto_review or policy.auto_issues):
                raise ValueError(
                    f'{name}: the "feishu" feature requires "review" or "issues" in features'
                )
        if policy.publish and (
            not policy.auto_review
            or (
                policy.publish != "queue"
                and policy.review_mrs != "all"
                and (
                    policy.publish == "all"
                    or not set(policy.publish).issubset(policy.review_mrs)
                )
            )
        ):
            raise ValueError(f"{name}: publication must be within the review scope")
        if policy.auto_review and not policy.review_mrs:
            raise ValueError(f"{name}: specify review_mrs before enabling review")
        if policy.listen:
            enabled.append(policy)
    if not enabled:
        raise ValueError("Enable at least one project")
    return enabled
