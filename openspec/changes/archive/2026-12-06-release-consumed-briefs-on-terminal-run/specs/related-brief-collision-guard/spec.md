## MODIFIED Requirements

### Requirement: Active-Claim Determination

For each resolved related brief found in `picked/`, the system SHALL treat it as actively
claimed when its frontmatter `status` field is `picked` AND its claimant is not positively dead.
Claimant liveness SHALL be determined by the work queue's existing `claim_liveness` rule:
`dead` only on positive evidence — the claim carries a `claimed-by-pid` for this host and no
such process exists. A claim from another host, a claim without the pid/host stamp, or an
unreadable value SHALL be `unknown` and SHALL be treated as active, never as dead. A `picked`
brief whose claimant is positively dead SHALL NOT be reported as an active match; the check
SHALL name that brief in its warning text so the stranded claim stays visible to the operator.
The system SHALL report the related brief's id, `claimed-by`, `claimed-at`, `repo`, claimant
liveness, and a truncated focus summary for each active match. A related brief resolved in
`queue/` (not yet claimed by anyone) SHALL NOT be reported as an active match.

#### Scenario: A picked, unclaimed-since-done related brief is active
- **WHEN** a related brief resolves in `picked/` with `status: picked` and its claimant is not
  positively dead
- **THEN** it is reported as an active match with its `claimed-by` and `claimed-at` values

#### Scenario: A picked brief with a live claimant is active
- **WHEN** a related brief resolves in `picked/` with `status: picked` and its claim names this
  host and a pid that still exists
- **THEN** it is reported as an active match with its `claimed-by`, `claimed-at`, and
  `owner_liveness: live`

#### Scenario: A picked brief with a dead claimant is not a collision
- **WHEN** a related brief resolves in `picked/` with `status: picked` and its claim names this
  host and a pid that no longer exists
- **THEN** it is not reported as an active match, and the check's warning names it as a claim
  whose owner is gone

#### Scenario: A claim from another host is active
- **WHEN** a related brief resolves in `picked/` with `status: picked` and a pid stamped for a
  different host
- **THEN** its liveness is `unknown` and it is reported as an active match, because a foreign
  pid says nothing about a process here

#### Scenario: A pre-stamp claim is active
- **WHEN** a related brief resolves in `picked/` with `status: picked` but carries neither
  `claimed-by-pid` nor `claimed-by-host`
- **THEN** its liveness is `unknown` and it is reported as an active match

#### Scenario: A done related brief is not active
- **WHEN** a related brief resolves in `picked/` with `status: done`
- **THEN** it is not reported as an active match

#### Scenario: A still-queued related brief is not active
- **WHEN** a related brief resolves only in `queue/`
- **THEN** it is not reported as an active match, because nobody has claimed it yet
