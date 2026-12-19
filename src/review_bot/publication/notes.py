"""Build one cumulative MR summary and stable, per-finding discussion bodies."""

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from review_bot.projects import HOST, Failure
from review_bot.review.context import Snapshot

SHA = r"[0-9a-f]{40}"
ENTRY = re.compile(
    r"^### \[(P[0-3])\] \[([VS]\d+-\d+)\] ([^\n]+)\n\n"
    r"\*\*(新增|复发|风险加重|已修复)\*\* · `([^`\n]+):([1-9]\d*)`(（删除行）)?\n\n([^\n]+)",
    re.MULTILINE,
)


def plain(value):
    text = value.replace("@", "＠")
    return re.sub(r"([\\\x60*_{}\[\]()<>!#|~])", r"\\\1", text)


def prose(value):
    # Format simple identifiers without letting model text inject Markdown or commands.
    parts = re.split(
        r"([a-zA-Z]\w*(?:\.\w+)*(?:\(\)|=\d+)?|\d+)", value, flags=re.ASCII
    )
    text = "".join(
        f"`{part}`"
        if i % 2 and ("_" in part or part.endswith("()") or part == "None")
        else plain(part)
        for i, part in enumerate(parts)
    )
    return text.replace("/", "／", 1) if text.startswith("/") else text


def checked(body, host=HOST):
    if len(body) > 30000 or re.search(
        rf"(?i)glpat-|github_pat_|gh[pousr]_[A-Za-z0-9]{{12,}}|-----BEGIN [A-Z ]*PRIVATE KEY|/(?:Users|home)/|https?://(?!{re.escape(host)}/)",
        body,
    ):
        raise Failure("review_note_requires_manual_check")
    return body


@dataclass(frozen=True)
class Finding:
    priority: str
    key: str
    title: str
    kind: str
    file: str
    line: int
    deleted: bool
    detail: str
    sha: str
    start: str

    @property
    def fixed(self):
        return self.kind == "已修复"

    def message(self):
        text = prose(self.detail)
        if not self.fixed:
            text = re.sub(
                r"([。！？，])建议[：:]?",
                lambda m: ("。" if m[1] == "，" else m[1]) + "\n\n**建议**　",
                text,
                count=1,
            )
        return checked(f"**[{self.priority}] {plain(self.title)}**\n\n{text}")


@dataclass
class Report:
    sha: str
    version: int
    start: str
    mode: str
    count: int
    tests: str
    changes: list


def parse(project, iid, sha, body):
    if not project.policy.allows(iid) or not re.fullmatch(SHA, sha):
        raise Failure("review_not_authorized")
    prefix, sep, docker = body.partition("\n## Docker 验证\n")
    header, has, sections = prefix.partition("\n## 新增问题\n")
    empty = "\n- 审查方式 无净变化，未调用模型\n" in header
    platform = project.policy.platform
    kind = "PR" if platform == "GitHub" else "MR"
    version = re.search(
        rf"^- (首次全量|增量|合并基准变更，重新全量核对) · {platform} 版本 (\d+) · (\d+) 个文件$",
        header,
        re.MULTILINE,
    )
    compare = re.search(
        rf"^- 比较 `({SHA})` → `{sha}`，{kind} 基准 `{SHA}`$", header, re.MULTILINE
    )
    if not (
        sep
        and version
        and compare
        and header.startswith(f"# {project.policy.title(iid)} · {sha[:12]}\n")
    ):
        raise Failure("wrong_or_legacy_report")
    findings, split, _ = sections.partition("\n## 总体评估与验证边界\n")
    if empty:
        if int(version[3]) or has:
            raise Failure("invalid_empty_review")
    elif not (has and split and "\n- 审查方式 OpenAI Codex review-agent · " in header):
        raise Failure("wrong_or_legacy_report")
    status = re.match(
        rf"\s*\*\*当前提交 {sha[:12]} · (通过|失败|未配置测试|环境不可用)\*\*", docker
    )
    if not status:
        raise Failure("missing_review_evidence")
    tests = "Docker 检查" + status[1]
    if status[1] == "环境不可用":
        tests = "Docker 测试环境不可用，未执行测试"
    result = re.search(
        r"(?m)^    (\d+) passed(?:, (\d+) skipped)? in [0-9.]+s$",
        docker.split("**比较基线")[0],
    )
    if status[1] == "通过" and result:
        tests = f"Docker 测试通过 · {result[1]} 项通过" + (
            f" · {result[2]} 项跳过" if result[2] else ""
        )
    entries = []
    for m in ENTRY.finditer(findings):
        pr, key, title, kind, name, line, deleted, detail = m.groups()
        if (
            name.startswith("/")
            or ".." in name.split("/")
            or re.search(r"[|\x00-\x1f]", name)
        ):
            raise Failure("invalid_finding_path")
        if any(f.key == key for f in entries):
            raise Failure("duplicate_finding")
        item = Finding(
            pr,
            key,
            title,
            kind,
            name,
            int(line),
            bool(deleted),
            detail,
            sha,
            compare[1],
        )
        item.message()
        entries.append(item)
    if len(entries) != findings.count("### ") or (
        not empty
        and not entries
        and not (
            "未发现有充分证据的新增问题。" in findings
            and "没有确认的状态变化。" in findings
        )
    ):
        raise Failure("unparseable_findings")
    return Report(
        sha,
        int(version[2]),
        compare[1],
        version[1] if not empty else "无净变化，未调用模型",
        int(version[3]),
        tests,
        entries,
    )


def preferred(path):
    # Older versions could pin an explicitly published report for this SHA.
    pinned = path.with_suffix(".published.md")
    return pinned if pinned.is_file() else path


def reports(project, iid, sha, path):
    current = parse(project, iid, sha, preferred(path).read_text())
    previous = {}
    for entry in path.parent.glob("*.md"):
        if not re.fullmatch(SHA + r"(?:\.published)?\.md", entry.name):
            continue
        old = entry.name[:40]
        if old == sha or old in previous:
            continue
        source = preferred(path.with_name(old + ".md"))
        raw = source.read_text()
        if "- 审查方式 OpenAI Codex review-agent · " not in raw:
            continue
        report = parse(project, iid, old, raw)
        if report.version < current.version:
            previous[old] = report
    return [*sorted(previous.values(), key=lambda r: r.version), current]


def translate(repo, name, line, source, target):
    if source == target:
        return line
    diff = repo.git(
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--unified=0",
        source,
        target,
        "--",
        ":(literal)" + name,
    )
    offset = 0
    for h in re.finditer(
        r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", diff, re.MULTILINE
    ):
        first = int(h[1])
        before, after = int(h[2] or 1), int(h[3] or 1)
        if line < first + int(before == 0):
            break
        if line < first + before:
            return None
        offset += after - before
    return line + offset


def resolve_locations(project, items, sha):
    locations = {}
    for f in items:
        pos = None if f.fixed and f.sha != sha else f.line
        if not f.deleted and f.sha != sha and not f.fixed:
            pos = translate(Snapshot(project, f.sha, sha), f.file, f.line, f.sha, sha)
        locations[f.key] = (
            (sha if pos else f.sha, pos or f.line)
            if not f.deleted
            else (f.start, f.line)
        )
    return locations


def summarize_findings(items, report, current_sha):
    active = [f for f in items if not f.fixed]
    high = [f for f in active if f.priority in ("P0", "P1")]
    if high:
        counts = "、".join(
            f"{sum(f.priority == p for f in high)} 项 {p}"
            for p in ("P0", "P1")
            if any(f.priority == p for f in high)
        )
        headline = f"仍有 {counts}，建议修复后再合并"
    elif active:
        headline = f"尚有 {len(active)} 项建议待处理"
    else:
        headline = "未发现待处理的审查问题"
    if "检查失败" in report.tests:
        headline = "Docker 检查失败 · " + headline
    elif "环境不可用" in report.tests:
        headline = (
            ("未执行测试" if not report.count else "仅静态审查，未执行测试")
            + " · "
            + headline
        )
    changes = [
        f"{kind} {sum(f.kind == kind for f in report.changes)} 项"
        for kind in ("新增", "已修复", "复发", "风险加重")
        if any(f.kind == kind for f in report.changes)
    ]
    carried = sum(f.sha != current_sha for f in active)
    if carried:
        changes.append(f"沿用 {carried} 项")
    delta = "，".join(changes) or "无新增问题"
    mode = (
        report.mode + "审查"
        if report.mode in ("首次全量", "增量")
        else report.mode
    )
    return active, high, headline, delta, mode


class Plan:
    def __init__(self, project, iid, sha, path):
        self.project, self.iid, self.sha = project, str(int(iid)), sha
        if path.name != sha + ".md":
            raise Failure("wrong_report_path")
        self.series = reports(project, self.iid, sha, path)
        self.report = self.series[-1]
        self.github = project.policy.provider == "github"
        self.root = project.policy.web_root
        self.url = project.policy.request_url(self.iid)
        prefix = "pr-review" if self.github else "codex-mr-review"
        self.tag = f"{prefix}:{project.id}:{self.iid}"
        self.marker = f"<!-- {self.tag}:summary -->"
        latest = {f.key: f for r in self.series for f in r.changes}
        self.items = sorted(latest.values(), key=lambda f: (f.fixed, f.priority, f.key))
        self.locations = resolve_locations(project, self.items, sha)
        self.summary()

    def thread_marker(self, f):
        return f"<!-- {self.tag}:issue:{f.key} -->"

    def link(self, f):
        ref, line = self.locations[f.key]
        return f"{self.root}/blob/{ref}/{quote(f.file)}#L{line}"

    def summary(self, threads=None, fallback=(), unresolved=(), *, legacy=False):
        threads = threads or {}
        r = self.report
        _, _, headline, delta, mode = summarize_findings(self.items, r, self.sha)
        compare = self.project.policy.compare_url(r.start, self.sha)
        lines = [
            f"### {headline}"
            if self.github and not legacy
            else f"### Codex 自动审查 · {headline}",
            "",
            f"[{mode} · `{r.start[:8]} → {self.sha[:8]}`]({compare}) · {r.count} 个文件 · {delta}",
        ]
        if self.items:
            lines += [
                "",
                "| 优先级 | 问题与讨论 | 位置 | 状态 |",
                "| --- | --- | --- | --- |",
            ]
        for f in self.items:
            ref, n = self.locations[f.key]
            title = plain(f.title)
            if f.fixed:
                title = f"~~{title}~~"
            if f.key in threads:
                anchor = "discussion_r" if self.github else "note_"
                title = f"[{title}]({self.url}#{anchor}{threads[f.key]})"
            state = (
                ("已修复，待关闭" if f.key in unresolved else "✓ 已修复")
                if f.fixed
                else (f.kind if f.sha == self.sha else "待处理")
            )
            if not f.fixed and f.key in unresolved:
                state += "，待重新打开"
            loc = Path(f.file).name + ":" + str(n)
            if ref != self.sha:
                loc += f" · {ref[:8]}"
            lines.append(
                f"| {f.priority} | {title} | [`{loc}`]({self.link(f)}) | {state} |"
            )
        for f in fallback:
            lines += [
                "",
                f"**未能定位到当前差异** · [查看原位置]({self.link(f)})",
                "",
                f.message(),
            ]
        marker = (
            self.marker.replace("<!-- pr-review:", "<!-- codex-mr-review:")
            if legacy
            else self.marker
        )
        lines += ["", r.tests, "", marker]
        return checked("\n".join(lines), self.project.policy.host)

    def preview(self, *, legacy=False):
        sections = [self.summary(legacy=legacy)]
        for f in self.items:
            if not f.fixed:
                sections.append(f"[行内讨论]({self.link(f)})\n\n" + f.message())
        return "\n\n---\n\n".join(sections)
