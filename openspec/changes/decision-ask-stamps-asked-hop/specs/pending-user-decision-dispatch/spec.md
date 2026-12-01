## ADDED Requirements

### Requirement: Filing a decision records its asked hop automatically
`worktrail-decision ask` SHALL, when given `--run-record <path>`, stamp exactly one `asked`
lifecycle entry for the decision id onto that run record's `pending_decisions` audit list within
the same invocation that writes the decision record, rather than requiring the caller to run a
separate `worktrail-run-record decision --event asked` command. The entry SHALL use the line
format `run_record.record_decision_event` already writes (`<ts> [asked] <decision-id>`), and its
note SHALL identify the filing and name the brief release when one occurred. The hop SHALL be
idempotent per (event, decision id): a replay that converges on an existing decision record
SHALL NOT add a duplicate entry. An ask without `--run-record` SHALL write only the decision
record and its brief stamp, and SHALL NOT create or modify a run record.

#### Scenario: Auto-mode filing stamps the asked hop
- **WHEN** an unattended guard files a decision with `worktrail-decision ask --run-record "$RUN" --brief <id> --release`
- **THEN** the run record's `pending_decisions` list contains one `<ts> [asked] <decision-id>`
  entry, and no separate `worktrail-run-record decision --event asked` call is required

#### Scenario: Replay does not duplicate the hop
- **WHEN** the same decision is filed again with the same decision id and the same run record
- **THEN** the run record still contains exactly one `[asked]` entry for that decision id

#### Scenario: Ask without a run record
- **WHEN** `worktrail-decision ask` is invoked without `--run-record`
- **THEN** no run record is created or modified

#### Scenario: The stamp is visible to poll-based resume
- **WHEN** an unattended run files a decision with `--run-record` and then finishes
  `blocked_product_decision`
- **THEN** `poll_run` reports the decision id as `pending_user_decision`
