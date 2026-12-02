"""Parsing for OpenSpec's `tasks.md` checklist format.

Verified against OpenSpec 1.6.0 (`@fission-ai/openspec`), whose built-in
`spec-driven` schema defines the `tasks` artifact as:

    ## 1. <Task Group Name>

    - [ ] 1.1 <Task description>
    - [ ] 1.2 <Task description>

and states, in the schema's own instruction text: *"The apply phase parses
checkbox format to track progress. Tasks not using `- [ ]` won't be tracked."*
`openspec archive` reads the same checkboxes -- confirmed by hand-ticking them
with `sed` (no OpenSpec involvement) and observing `Task status: ✓ Complete`.

Two consequences this module leans on:

1. **Groups are first-class.** `## N. Name` is part of the authored format, not
   a convention we impose, and the schema instructs authors to "Group related
   tasks" and "Order tasks by dependency". That makes the group heading a real
   signal about intended execution shape.
2. **Almost nothing else is.** There is no per-task frontmatter and no
   explicit dependency edge -- deliberately, per `docs/design/conductor-lanes.md`
   §2: those come from the compiled RunPlan, not from the authoring artifact.
   File scope is the one opt-in exception: an author may follow a task line
   with an indented `files:` continuation line naming the repo-relative paths
   that task creates or modifies, letting the compiler skip inference for
   tasks that declare their own scope.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# A group component: digits with an optional single letter suffix (`3`, `3A`).
# Shared so a `## 3A.` heading and its `3A.1` task ids stay in lockstep; the
# minor component stays strictly numeric, so `3.1A` is not a trackable id.
_GROUP_COMPONENT = r"\d+[A-Za-z]?"

# `## 1. Setup` / `## 3A. Extra Tasks` / `## 12. Core Implementation`
GROUP_RE = re.compile(rf"^##\s+({_GROUP_COMPONENT})\.\s*(.*?)\s*$")
# `- [ ] 1.1 Create module` / `- [x] 3A.10 Wire endpoint`
TASK_RE = re.compile(rf"^(\s*)-\s+\[( |x|X)\]\s+({_GROUP_COMPONENT}\.\d+)\s+(.*?)\s*$")

STATUS_PENDING = "pending"
STATUS_COMPLETED = "completed"

# Leading `[...]` tags on a task line, e.g.
#   - [ ] 3.1 [TASK-013] [e2e] Verify the end-to-end journey
# `tasks.md` has no per-task fields, and `kind` is not decoration: the
# orchestrator holds `e2e`/`cleanup` OUT of the parallel fan-out
# (`coordinator.TAIL_KINDS`). Without a way to express it, a converted change
# reports every task as `impl` and the verification task gets fanned out
# alongside the implementation it exists to verify. A leading bracket tag is
# the least invasive way to carry it: it reads naturally in a hand-authored
# checklist and OpenSpec's own tracker ignores everything after the `N.M` id.
TAG_RE = re.compile(r"^\s*\[([^\]]+)\]\s*")
KNOWN_KINDS = frozenset({"impl", "e2e", "cleanup", "docs", "feature", "chore"})
DEFAULT_KIND = "impl"

# An indented `files:` continuation line immediately following a task, e.g.
#   - [ ] 1.1 Add the widget
#     files: src/widget.py, tests/test_widget.py
# Must be indented (distinguishes it from a top-level line) and is only
# looked for inside the window between a task line and whatever ends it
# (the next task line, a group heading, or a blank line).
FILES_RE = re.compile(r"^[ \t]+files:\s*(.*?)\s*$", re.IGNORECASE)
# Splits a `files:` value into path tokens: comma and/or whitespace
# separated, with any backtick-wrapping stripped per token.
FILES_TOKEN_SPLIT_RE = re.compile(r"[,\s]+")

# An indented `review:` continuation line, matched in the same window as
# `FILES_RE` (between a task line and whatever ends it), e.g.
#   - [ ] 1.1 Add a config key
#     review: skip
# Must be indented -- a top-level `review:` line is not a declaration.
REVIEW_RE = re.compile(r"^[ \t]+review:\s*(.*?)\s*$", re.IGNORECASE)

# An indented `depends:` continuation line, matched in the same window as
# `FILES_RE`, naming the ids of tasks this one must run after, e.g.
#   - [ ] 2.1 Wire the widget into the dashboard
#     depends: 1.1, 1.2
# The only explicit dependency edge the authoring format carries: needed when
# a task imports a module another task *creates*, which no on-disk inference
# can see until that file exists.
DEPENDS_RE = re.compile(r"^[ \t]+depends:\s*(.*?)\s*$", re.IGNORECASE)


def split_tags(title: str) -> tuple[str, list[str]]:
    """Peel leading `[tag]` markers off a task title.

    Returns `(remaining_title, tags)`. Order is preserved; a title with no
    leading bracket is returned unchanged with an empty tag list.
    """
    tags = []
    rest = title
    while True:
        m = TAG_RE.match(rest)
        if not m:
            break
        tags.append(m.group(1).strip())
        rest = rest[m.end() :]
    return rest.strip(), tags


def split_files(value: str) -> list[str]:
    """Split a `files:` continuation line's value into path tokens.

    Tokens may be comma-separated, whitespace-separated, or both; a token
    wrapped in backticks (` `` `) has them stripped.
    """
    tokens = [t for t in FILES_TOKEN_SPLIT_RE.split(value.strip()) if t]
    return [t.strip("`") for t in tokens]


@dataclass
class ParsedTask:
    id: str  # "1.1" -- the authored identifier, used verbatim as the task id
    title: str
    status: str  # STATUS_PENDING | STATUS_COMPLETED
    group: str  # "1" -- the group number this task belongs to
    group_title: str  # "Setup"
    line_no: int  # 0-based index into the file's lines; the write-back anchor
    kind: str = DEFAULT_KIND  # from a leading [tag]; gates the fan-out holdout
    tags: list = field(default_factory=list)  # every leading tag, in order
    files: list[str] = field(
        default_factory=list
    )  # paths from an indented `files:` line, if any
    review: str = ""  # value of an indented `review:` line, if any (e.g. "skip")
    depends: list[str] = field(
        default_factory=list
    )  # task ids from an indented `depends:` line, if any


@dataclass
class ParsedTasks:
    tasks: list[ParsedTask] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    untrackable: list[UntrackableCheckbox] = field(default_factory=list)

    def by_id(self, task_id: str) -> ParsedTask | None:
        for t in self.tasks:
            if t.id == task_id:
                return t
        return None


@dataclass(frozen=True)
class UntrackableCheckbox:
    line_number: int
    text: str


def parse_tasks_md(text: str) -> ParsedTasks:
    """Parse an OpenSpec `tasks.md` into ordered `ParsedTask`s.

    Tolerant by design: a checkbox line that does not carry an `N.M` id, or one
    that appears before any `## N.` heading, is recorded as a warning rather
    than raising. OpenSpec itself silently ignores malformed lines ("Tasks not
    using `- [ ]` won't be tracked"), and a hard parse error here would make the
    orchestrator refuse to run a change that OpenSpec considers valid.
    """
    result = ParsedTasks()
    group = ""
    group_title = ""
    seen: set[str] = set()
    lines = text.splitlines()

    for i, line in enumerate(lines):
        gm = GROUP_RE.match(line)
        if gm:
            group, group_title = gm.group(1), gm.group(2)
            continue

        tm = TASK_RE.match(line)
        if tm:
            mark, tid, title = tm.group(2), tm.group(3), tm.group(4)
            if not group:
                result.warnings.append(
                    f"line {i + 1}: task {tid} appears before any '## N.' group heading"
                )
            if tid in seen:
                result.warnings.append(f"line {i + 1}: duplicate task id {tid}")
                continue
            seen.add(tid)
            clean_title, tags = split_tags(title)
            kinds = [g for g in (t.lower() for t in tags) if g in KNOWN_KINDS]
            if len(kinds) > 1:
                result.warnings.append(
                    f"line {i + 1}: task {tid} carries multiple kind tags {kinds}; using {kinds[0]!r}"
                )

            files: list[str] = []
            files_declared = False
            review = ""
            review_declared = False
            depends: list[str] = []
            depends_declared = False
            for j, follow in enumerate(lines[i + 1 :], start=i + 1):
                if not follow.strip():
                    break
                if GROUP_RE.match(follow) or TASK_RE.match(follow):
                    break
                fm = FILES_RE.match(follow)
                if fm:
                    if files_declared:
                        result.warnings.append(
                            f"line {j + 1}: task {tid} has more than one 'files:' line; "
                            "using the first declaration"
                        )
                        continue
                    files_declared = True
                    files = split_files(fm.group(1))
                    if not files:
                        result.warnings.append(
                            f"line {j + 1}: task {tid}'s 'files:' line names no paths"
                        )
                    continue
                rm = REVIEW_RE.match(follow)
                if rm:
                    if review_declared:
                        result.warnings.append(
                            f"line {j + 1}: task {tid} has more than one 'review:' line; "
                            "using the first declaration"
                        )
                        continue
                    review_declared = True
                    review = rm.group(1).strip()
                    if not review:
                        result.warnings.append(
                            f"line {j + 1}: task {tid}'s 'review:' line names no value"
                        )
                    continue
                dm = DEPENDS_RE.match(follow)
                if dm:
                    if depends_declared:
                        result.warnings.append(
                            f"line {j + 1}: task {tid} has more than one 'depends:' line; "
                            "using the first declaration"
                        )
                        continue
                    depends_declared = True
                    depends = [d for d in split_files(dm.group(1)) if d != tid]
                    if not depends:
                        result.warnings.append(
                            f"line {j + 1}: task {tid}'s 'depends:' line names no task ids"
                        )

            result.tasks.append(
                ParsedTask(
                    id=tid,
                    title=clean_title or title,
                    status=STATUS_COMPLETED if mark.lower() == "x" else STATUS_PENDING,
                    group=group,
                    group_title=group_title,
                    line_no=i,
                    kind=kinds[0] if kinds else DEFAULT_KIND,
                    tags=tags,
                    files=files,
                    review=review,
                    depends=depends,
                )
            )
            continue

        # Only top-level checkboxes are tasks. Indented checkboxes are tolerated
        # as sub-items and are not surfaced as independently tracked work.
        if re.match(r"^-\s+\[( |x|X)\]", line):
            result.untrackable.append(UntrackableCheckbox(i + 1, line))
            result.warnings.append(
                f"line {i + 1}: checkbox without an 'N.M' id is not trackable: {line.strip()!r}"
            )

    return result


def set_task_checked(tasks_md: Path, task_id: str, checked: bool = True) -> bool:
    """Tick (or untick) one task's checkbox in place. Returns True if changed.

    Surgical: rewrites only the one checkbox marker on that task's line and
    leaves every other byte of the file alone. `tasks.md` is a human-authored,
    reviewed artifact that lands in a PR diff -- a full re-render would turn a
    one-character state change into review noise, and would also risk dropping
    any content this parser does not model.
    """
    tasks_md = Path(tasks_md)
    if not tasks_md.exists():
        return False
    text = tasks_md.read_text()
    parsed = parse_tasks_md(text)
    task = parsed.by_id(task_id)
    if task is None:
        return False

    want = "x" if checked else " "
    if (task.status == STATUS_COMPLETED) == checked:
        return False

    lines = text.splitlines(keepends=True)
    line = lines[task.line_no]
    new_line = re.sub(r"\[( |x|X)\]", f"[{want}]", line, count=1)
    if new_line == line:
        return False
    lines[task.line_no] = new_line
    tasks_md.write_text("".join(lines))
    return True
