## 1. Stamp the asked hop inside `ask()`

- [x] 1.1 In `src/worktrail/workqueue/decisions.py`: at the end of `ask()` — after the brief
      stamp/release block and before `work_queue._git_backup(...)` — when `run_record` is
      non-empty, lazily import `record_decision_event` from `..router.run_record` (lazy so
      importing `workqueue.decisions` does not pull in the router package at module load, the
      same pattern as `work_queue.py:346`) and call
      `record_decision_event(run_record, "asked", path.stem, note=...)`. Use the note
      `pending-decision envelope filed`, extended with `; brief released awaiting the answer`
      when `result["released"]` is true. Store the helper's return under a new
      `run_record_event` key in the result dict so `--json` callers can distinguish
      `recorded` from `already-recorded`; keep the frontmatter `run-record` provenance and the
      `run_record=None` path byte-identical. Document the automatic hop in `ask()`'s docstring
      and change the `--run-record` argument help to say it stamps the `[asked]` hop on the
      record's `pending_decisions` audit list.
      In `tests/workqueue/test_decisions.py`, add cases (using the existing `_ask` helper and a
      run record written with `worktrail.router.run_record` primitives or a minimal YAML file)
      asserting: an ask with `run_record=` plus a created decision appends exactly one
      `<ts> [asked] <id>` entry to `pending_decisions` and reports
      `run_record_event.status == "recorded"`; the note names the brief release when
      `--release` succeeded; re-running the same ask with the same explicit `decision_id` and
      the same run record leaves exactly one `[asked]` entry and reports
      `already-recorded`; an ask with no `run_record` writes no run-record file and carries no
      `run_record_event` key; and a CLI `ask --run-record <path> --json` round-trip stamps the
      hop while the decision's frontmatter still records the run-record path
      (Requirements: Filing a decision records its asked hop automatically).
      files: src/worktrail/workqueue/decisions.py, tests/workqueue/test_decisions.py

## 2. Remove the manual hop from the filing procedures

- [ ] 2.1 [docs] In `skills/worktrail-go/references/decision-queue.md`: add
      `--run-record "$RUN"` to the auto-mode `worktrail-decision ask` invocation (~line 90)
      and delete the following `worktrail-run-record decision "$RUN" --event asked
      --decision-id "$DECISION" --note ...` line, leaving `worktrail-run-record finish`
      intact. In the `{#decision-audit}` section (~line 140), replace the bare `--event asked`
      command with prose that says `ask --run-record` stamps the `asked` hop itself and that
      later hops are stamped by the actor named in the table; update the table's `asked` row
      to say `worktrail-decision ask --run-record`. In
      `skills/worktrail-go/references/spec-collision-check.md` (~lines 160-161 and the bash
      block at ~244) and
      `skills/worktrail-go/references/related-brief-collision-check.md` (~lines 165-166 and
      the bash block at ~114), add `--run-record "$RUN"` to the `worktrail-decision ask`
      invocation and delete the redundant manual `--event asked` stamp, rewording the bullet
      to say filing stamps the hop itself. Keep each `blocked_product_decision` block's
      `worktrail-decision ask` before its `worktrail-run-record finish`, and leave the
      attended `--present-decision` and unattended drain bullets unchanged.
      files: skills/worktrail-go/references/decision-queue.md, skills/worktrail-go/references/spec-collision-check.md, skills/worktrail-go/references/related-brief-collision-check.md

## 3. Follow the new contract in the plugin-surface test

- [ ] 3.1 In `tests/test_plugin_surface.py`, rewrite
      `test_auto_mode_filing_blocks_stamp_the_asked_audit_hop` (and its docstring) as the
      contract for delegated stamping: for each `blocked_product_decision` bash block in the
      three guard docs and `decision-queue.md`, assert the block contains
      `worktrail-decision ask`, that the ask invocation passes `--run-record "$RUN"` (the
      filing stamps the hop), that `worktrail-decision ask` precedes `run-record finish`, and
      that the block no longer carries a manual `--event asked` stamp. Rename the test to
      describe delegation rather than a manual hop; leave
      `test_decision_queue_doc_matches_the_envelope_and_event_contract`'s event-table
      assertion untouched (the table and `DECISION_EVENTS` both keep all five events).
      depends on 2.1 (it reads the reworded docs).
      files: tests/test_plugin_surface.py

## 4. Verification

- [ ] 4.1 [e2e] Run `PYTHONPATH=src python3.14 -m pytest -q` and
      `PYTHONPATH=src python3.14 -m worktrail.orchestrator.orchestrate check`, confirming both
      repository gates pass; run `openspec validate decision-ask-stamps-asked-hop --strict`
      and `worktrail-compile openspec/changes/decision-ask-stamps-asked-hop` as the change
      gate. Depends on 1.1, 2.1 and 3.1. Verification-only, no file changes expected.
