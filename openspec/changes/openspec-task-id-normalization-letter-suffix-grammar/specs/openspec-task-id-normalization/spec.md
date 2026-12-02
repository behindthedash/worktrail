## MODIFIED Requirements

### Requirement: Untrackable top-level checkboxes are detected structurally

The OpenSpec `tasks.md` parser SHALL record every top-level checkbox line that does not match
the trackable task syntax as an untrackable entry carrying its line number and text, in addition
to the existing warning, and SHALL expose those entries whether or not any trackable tasks
parsed. The trackable task syntax SHALL be a group component of digits with an optional single
letter suffix, a dot, and a numeric minor component (for example `1.1`, `2.10`, or `3A.1`). The
group heading syntax SHALL be `##` followed by the same group component, a dot, and a title (for
example `## 1. Setup` or `## 3A. Follow-up`). A letter suffix on the group/major component SHALL
be accepted; a letter suffix on the minor component SHALL NOT be trackable. An indented checkbox
is a sub-item of the task above it, not a task, and SHALL NOT be recorded as an untrackable
entry; the parser SHALL continue to tolerate it without a hard failure.

#### Scenario: A tasks.md whose checkboxes all lack ids

- **WHEN** a `tasks.md` contains `## 1. Setup` followed by `- [ ] Do the first thing` and
  `- [x] Do the second thing`, with no trackable ids
- **THEN** the parse yields no trackable tasks and records both lines as untrackable entries

#### Scenario: A mix of trackable and untrackable checkboxes

- **WHEN** a group contains one `- [ ] 1.1 ...` task and one `- [ ] ...` line without an id
- **THEN** the trackable task is parsed normally and only the id-less line is recorded as
  untrackable

#### Scenario: An indented checkbox is a sub-item

- **WHEN** a task line is followed by an indented `  - [ ] ...` checkbox
- **THEN** the parse succeeds and the indented line is not recorded as an untrackable task

#### Scenario: Letter-suffixed groups and ids are trackable

- **WHEN** a `tasks.md` contains `## 3A. Follow-up` followed by `- [ ] 3A.1 gamma` and
  `- [ ] 3A.2 delta`
- **THEN** both lines parse as tasks with ids `3A.1` and `3A.2` in group `3A`, and the parse
  records no untrackable entries for them

#### Scenario: Numeric and letter-suffixed groups coexist

- **WHEN** a `tasks.md` contains `## 3. Implementation` with `- [ ] 3.1 alpha` and
  `## 3A. Follow-up` with `- [ ] 3A.1 gamma`
- **THEN** both tasks parse, with groups `3` and `3A` respectively, and neither line is
  recorded as untrackable

#### Scenario: A letter in the minor component is not trackable

- **WHEN** a top-level checkbox reads `- [ ] 3.1A alpha`
- **THEN** it does not parse as a task and is recorded as an untrackable entry

### Requirement: Normalization assigns N.M ids under the enclosing group

The normalizer SHALL assign an id to each untrackable top-level checkbox that appears under a
group heading, taking the group component from that heading and the next unused integer after
the highest existing id in that group (starting at 1 when the group has no ids). The assigned id
SHALL be the group component followed by a dot and that integer — for example `1.5` under
`## 1.` and `3A.3` under `## 3A.` — and SHALL preserve any letter suffix exactly as the heading
spells it. Assignment SHALL follow file order within each group. Existing ids SHALL NOT be
renumbered or rewritten. A task id whose group component does not match the enclosing group
SHALL NOT contribute to that group's highest suffix. Normalization SHALL preserve indentation,
checkbox state (`[ ]` or `[x]`), task text, line endings, and every byte outside the inserted
id, and it SHALL be idempotent.

#### Scenario: A group with no existing ids

- **WHEN** a `## 1. Setup` group contains two untrackable checkboxes, one unchecked and one
  checked
- **THEN** they become `1.1` and `1.2` in file order, the checked box stays checked, and the
  task text is otherwise unchanged

#### Scenario: A group with existing ids

- **WHEN** a `## 2. Core` group already contains `2.1` and `2.2` and an untrackable checkbox
  appears among them
- **THEN** the untrackable line receives `2.3` and the existing ids are not changed

#### Scenario: A letter-suffixed group with no existing ids

- **WHEN** a `## 3A. Follow-up` group contains two untrackable checkboxes and no existing ids
- **THEN** they become `3A.1` and `3A.2` in file order

#### Scenario: A letter-suffixed group with existing ids

- **WHEN** a `## 3A. Follow-up` group already contains `3A.1` and `3A.2` and an untrackable
  checkbox appears among them
- **THEN** the untrackable line receives `3A.3` and `3A.1` and `3A.2` are not changed

#### Scenario: A letter-suffixed file is already normalized

- **WHEN** every top-level checkbox under `## 3A.` already carries a `3A.N` id
- **THEN** normalization changes no bytes and assigns no ids

#### Scenario: Numeric and letter-suffixed groups keep separate suffix sequences

- **WHEN** `## 1.` contains `1.1` and an untrackable line, and `## 1A.` contains `1A.1` and an
  untrackable line
- **THEN** the lines receive `1.2` and `1A.2` respectively, and `1A.1` does not advance group
  `1`

#### Scenario: Continuation lines stay attached

- **WHEN** an untrackable task line is followed by an indented `files:` continuation line
- **THEN** normalization inserts the id on the task line and leaves the continuation line
  byte-for-byte intact, so a re-parse attaches it to the normalized task

#### Scenario: Normalization is idempotent

- **WHEN** the normalizer runs a second time on its own output
- **THEN** the text is unchanged and no ids are assigned

### Requirement: Checkboxes outside a group are reported, never guessed

A top-level untrackable checkbox that appears before any group heading SHALL be left unchanged
and reported as unnormalizable. The normalizer SHALL NOT invent a group number and SHALL NOT
insert a heading.

#### Scenario: A checkbox before the first heading

- **WHEN** a `tasks.md` begins with `- [ ] orphan task` before any `##` group heading
- **THEN** the line is left unchanged, is reported as unnormalizable with its line number, and
  no group heading is added

### Requirement: A CLI applies and checks normalization

`worktrail-normalize-openspec-task-ids` SHALL accept either an OpenSpec change directory or a
`tasks.md` path. By default it SHALL rewrite the file atomically only when an id is assigned,
report each assigned id, and exit 0 when no untrackable top-level checkbox remains. `--check`
SHALL make no writes and SHALL exit non-zero when normalization is needed, and exit 0 when the
file is already normalized. In either mode, unnormalizable lines SHALL be reported and SHALL
make the exit status non-zero; the default mode still writes the ids it can assign. When any
top-level grouped checkbox that would otherwise receive an id already begins with a task-id-like
token, the command SHALL refuse without writing any part of the file and SHALL exit non-zero
with a line-numbered error.

#### Scenario: Default mode repairs a fixable file

- **WHEN** the CLI runs without flags on a `tasks.md` whose checkboxes are all ungrouped-eligible
  untrackable lines under a group heading
- **THEN** the file is rewritten with the assigned ids, the assignments are reported, and the
  exit status is 0

#### Scenario: Check mode reports without writing

- **WHEN** `--check` runs on a file that needs ids
- **THEN** the file is not modified and the exit status is non-zero

#### Scenario: Check mode passes on a normalized file

- **WHEN** `--check` runs on a `tasks.md` whose top-level checkboxes all carry trackable ids,
  including letter-suffixed ids such as `3A.1`
- **THEN** the exit status is 0 and nothing is written

#### Scenario: An unnormalizable line fails the command

- **WHEN** the file contains an untrackable checkbox before any group heading alongside a
  fixable untrackable checkbox under one
- **THEN** default mode assigns the fixable id, leaves the ungrouped line unchanged, reports it,
  and exits non-zero

#### Scenario: An ambiguous id-like checkbox refuses the whole file

- **WHEN** a grouped checkbox reads `- [ ] 3.1A gamma` alongside a fixable id-less checkbox
- **THEN** the command exits non-zero, the file is byte-for-byte unchanged, and the error names
  the offending line

### Requirement: Changes with untrackable ids are not reported ready or complete

The dashboard SHALL report an OpenSpec change whose `tasks.md` contains at least one
untrackable top-level checkbox with stage `needs-tasks`, a next action naming task-id
normalization, and the untrackable count, regardless of how many trackable tasks parsed and
regardless of their status. It SHALL NOT report such a change as `create tasks`,
`ready-to-implement`, `verify-pending`, `sync-pending`, or `complete`. The row SHALL expose the
untrackable count so downstream finders can distinguish it from a genuinely task-less change.
Changes without untrackable top-level checkboxes SHALL keep their existing stage behavior. A
letter-suffixed id accepted by the parser SHALL count as trackable and SHALL NOT contribute to
the untrackable count.

#### Scenario: An id-less tasks.md is not "create tasks"

- **WHEN** an OpenSpec change's `tasks.md` has checkboxes but none carries a trackable id
- **THEN** the dashboard row's stage is `needs-tasks`, its next action names task-id
  normalization, and its untrackable count is the number of offending checkboxes

#### Scenario: A mixed change is not ready to implement

- **WHEN** an OpenSpec change has one pending trackable task and one untrackable top-level
  checkbox
- **THEN** the row's stage is `needs-tasks` and not `ready-to-implement`

#### Scenario: A completed change with an untrackable checkbox is not complete

- **WHEN** every trackable task in an OpenSpec change is completed but a top-level checkbox
  without an id remains
- **THEN** the row's stage is `needs-tasks` and not `complete` or `verify-pending`

#### Scenario: A change without untrackable checkboxes is unchanged

- **WHEN** an OpenSpec change's `tasks.md` is empty or every top-level checkbox carries a
  trackable id
- **THEN** the row keeps the stage and next action it had before this change

#### Scenario: A letter-suffixed change has no untrackable checkboxes

- **WHEN** an OpenSpec change's `tasks.md` uses `## 3A. Follow-up` with tasks `3A.1` and `3A.2`
- **THEN** the row's `untrackable_task_checkboxes` count is 0 and its stage is not forced to
  `needs-tasks` by id detection

## ADDED Requirements

### Requirement: Ambiguous id-like task text is refused, not rewritten

When a top-level checkbox under a group heading does not match the trackable task syntax but its
remaining text already begins with a task-id-like token — digits, an optional single letter, a
dot, and more digits, such as `3.1A` or `3.1.2` — normalization SHALL refuse to rewrite the
file. The refusal SHALL identify the offending line, SHALL leave every byte of the file
unchanged, and SHALL produce a non-zero exit status. The normalizer SHALL NOT prepend an id to
such a line. This refusal applies only to checkboxes the normalizer would otherwise rewrite; an
ungrouped checkbox remains subject to the existing unnormalizable rule.

#### Scenario: A minor-letter id refuses normalization

- **WHEN** `## 1. Work` contains `- [ ] 3.1A gamma` and `- [ ] missing`
- **THEN** the normalizer reports the line, writes nothing, and exits non-zero

#### Scenario: A nested id refuses normalization

- **WHEN** `## 1. Work` contains `- [ ] 3.1.2 gamma`
- **THEN** the normalizer reports the line, writes nothing, and exits non-zero

#### Scenario: A valid letter-suffixed id is not ambiguous

- **WHEN** `## 3A. Work` contains `- [ ] 3A.1 gamma`
- **THEN** the line is a trackable task, and the normalizer neither refrains nor rewrites the
  file because of it

#### Scenario: An ungrouped id-like checkbox keeps the unnormalizable rule

- **WHEN** a `tasks.md` begins with `- [ ] 3.1A gamma` before any group heading
- **THEN** the line is left unchanged and reported as unnormalizable, and no id is prepended
