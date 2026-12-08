"""The Claude Code plugin surface must stay in lockstep with the package.

The skills under `skills/` document this package's own console scripts. When they
lived in `developer-kit` they drifted from the code they described — the installed
plugin cache lagged the source fork by whole features, and the SKILL.md files
carried a `find`-based resolution fallback specifically to cope with that. Shipping
them from this repo removes the distance; these tests keep it removed.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.check_packaging_metadata import checkout_console_scripts

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
PLUGIN_JSON = REPO_ROOT / ".claude-plugin" / "plugin.json"
MARKETPLACE_JSON = REPO_ROOT / ".claude-plugin" / "marketplace.json"
HOOKS_JSON = REPO_ROOT / "hooks" / "hooks.json"

COMMAND_RE = re.compile(r"\bworktrail-[a-z0-9-]+")

# Non-command `worktrail-*` tokens that legitimately appear in skill docs.
# COMMAND_RE stops at the first char outside [a-z0-9-], so a backtick-quoted
# `docs/specs/worktrail-go-policy.yaml` mention matches "worktrail-go-policy"
# (everything up to the literal '.') -- that's the per-repo policy filename,
# not a console script.
_NON_COMMAND_TOKENS = frozenset({"worktrail-go-policy", "worktrail-auto-merge"})

# The shell form that actually resolves a plugin path. Prose may legitimately
# name the variable to state that it is no longer used, so match the expansion,
# not the bare word.
PLUGIN_PATH_PATTERNS = (
    "${CLAUDE_PLUGIN_ROOT",
    "scripts/work_queue.py",
    "scripts/classify.py",
    'find "$HOME/.claude/plugins"',
)


def _console_scripts() -> set[str]:
    # Source validation must be checkout-relative. The active editable install
    # can legitimately point at the canonical checkout while this test runs in
    # a task worktree containing a newly declared command.
    return checkout_console_scripts(REPO_ROOT)


def _skill_docs() -> list[Path]:
    return sorted(SKILLS_DIR.rglob("*.md"))


def test_every_referenced_command_is_a_real_console_script():
    """A SKILL.md naming a command that no longer exists sends the agent down a
    dead path at runtime; nothing else in the suite would catch it."""
    # Skill names share the worktrail- prefix but are not console scripts.
    known = (
        _console_scripts()
        | {d.name for d in SKILLS_DIR.iterdir() if d.is_dir()}
        | _NON_COMMAND_TOKENS
    )
    unresolved: dict[str, list[str]] = {}
    for doc in _skill_docs():
        for name in COMMAND_RE.findall(doc.read_text()):
            if name not in known:
                unresolved.setdefault(name, []).append(str(doc.relative_to(REPO_ROOT)))
    assert not unresolved, (
        f"skill docs reference non-existent console scripts: {unresolved}"
    )


def test_no_plugin_path_resolution_leaked_in():
    """Console scripts are on PATH. Any reappearance of the old
    `$CLAUDE_PLUGIN_ROOT` / `find ~/.claude/plugins` resolution chain means a doc
    was copied back from the pre-extraction source."""
    offenders = []
    for doc in _skill_docs():
        text = doc.read_text()
        for pattern in PLUGIN_PATH_PATTERNS:
            if pattern in text:
                offenders.append(f"{doc.relative_to(REPO_ROOT)}: {pattern}")
    assert not offenders, f"stale plugin-path resolution found: {offenders}"


def test_plugin_manifest_lists_exactly_the_skills_on_disk():
    declared = {Path(p).name for p in json.loads(PLUGIN_JSON.read_text())["skills"]}
    on_disk = {d.name for d in SKILLS_DIR.iterdir() if d.is_dir()}
    assert declared == on_disk, (
        "Claude Code does not auto-discover skills from disk — plugin.json's "
        f"skills array is hand-maintained. declared={sorted(declared)} "
        f"on_disk={sorted(on_disk)}"
    )


def test_every_skill_has_a_frontmatter_name_and_description():
    for skill_dir in sorted(d for d in SKILLS_DIR.iterdir() if d.is_dir()):
        skill_md = skill_dir / "SKILL.md"
        assert skill_md.is_file(), f"{skill_dir.name} has no SKILL.md"
        text = skill_md.read_text()
        m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
        assert m, f"{skill_dir.name}/SKILL.md has no YAML frontmatter"
        fm = m.group(1)
        name = re.search(r"^name:\s*(\S+)", fm, re.MULTILINE)
        assert name, f"{skill_dir.name}/SKILL.md frontmatter has no name:"
        assert re.fullmatch(r"[a-z0-9-]+", name.group(1)), (
            f"{skill_dir.name}: skill name {name.group(1)!r} must be kebab-case — a dot "
            "silently drops the description and makes the skill untriggerable"
        )
        assert name.group(1) == skill_dir.name, (
            f"{skill_dir.name}: frontmatter name {name.group(1)!r} must match its directory"
        )
        assert re.search(r"^description:\s*\S", fm, re.MULTILINE), (
            f"{skill_dir.name}/SKILL.md frontmatter has no description:"
        )


@pytest.mark.parametrize("manifest", [PLUGIN_JSON, MARKETPLACE_JSON])
def test_manifests_are_valid_json(manifest: Path):
    json.loads(manifest.read_text())


def test_stop_hook_is_registered_and_points_inside_worktrail():
    hooks = json.loads(HOOKS_JSON.read_text())
    stop_hooks = hooks["hooks"]["Stop"]
    command = stop_hooks[0]["hooks"][0]["command"]
    assert "suggest_next_step.py" in command
    assert "developer-kit" not in command
    assert (REPO_ROOT / "hooks" / "suggest_next_step.py").is_file()


def test_referenced_reference_files_exist():
    """`references/foo.md` cross-links are load-bearing: the SKILL.md tells the
    agent to open them mid-procedure."""
    missing = []
    for doc in _skill_docs():
        skill_root = (
            doc.parent if doc.parent.name != "references" else doc.parent.parent
        )
        for ref in re.findall(r"`references/([a-z0-9-]+\.md)`", doc.read_text()):
            if not (skill_root / "references" / ref).is_file():
                missing.append(f"{doc.relative_to(REPO_ROOT)} -> references/{ref}")
    assert not missing, f"dangling reference links: {missing}"


def test_cross_skill_anchor_citations_resolve():
    """`../worktrail-go/references/subagent-prompts.md#anchor` links between skills
    must land on a heading that actually defines that anchor.

    This is the guard that did not exist while `sdd-workflow` lived in
    `developer-kit-specs`: it cited 24 anchors in a file owned by another repo, and
    a rename on either side was a silent runtime dead-end that no test could see.
    Now that both sides ship from here, a broken anchor fails the build.
    """
    defined: dict[Path, set[str]] = {}
    for doc in _skill_docs():
        defined[doc] = set(re.findall(r"\{#([a-z0-9-]+)\}", doc.read_text()))

    broken = []
    for doc in _skill_docs():
        for rel, anchor in re.findall(
            r"`((?:\.\./)[A-Za-z0-9_./-]+\.md)#([a-z0-9-]+)`", doc.read_text()
        ):
            target = (doc.parent / rel).resolve()
            if not target.is_file():
                broken.append(f"{doc.relative_to(REPO_ROOT)} -> {rel} (file missing)")
            elif anchor not in defined.get(target, set()):
                broken.append(
                    f"{doc.relative_to(REPO_ROOT)} -> {rel}#{anchor} (anchor undefined)"
                )
    assert not broken, f"broken cross-skill anchor citations: {broken}"


def test_worktrail_doc_links_from_skills_resolve():
    """Skills cite this repo's own docs (e.g. the GO design records under
    `docs/design/history/`) that deliberately live outside the skill bundle —
    they are history, not procedure, and shipping them as skill context would
    put ~480 lines of non-procedural text in front of the agent. The citations
    still have to point at something.

    Scoped to `docs/design/` on purpose: skill docs also cite paths in the
    *target* repo an agent operates on (`docs/specs/**` — the devkit spec
    convention), which by definition do not exist here.
    """
    missing = []
    for doc in _skill_docs():
        for path in re.findall(r"`(docs/design/[A-Za-z0-9_/-]+\.md)`", doc.read_text()):
            if not (REPO_ROOT / path).is_file():
                missing.append(f"{doc.relative_to(REPO_ROOT)} -> {path}")
    assert not missing, f"skill docs cite missing worktrail docs: {missing}"


def test_no_devkit_specs_dispatches_remain():
    """The authoring layer dispatches to OpenSpec's `/opsx:*` commands now.

    A skill naming `specs.change-spec` / `specs.spec-to-tasks` / `specs.spec-check` /
    `specs.sync` would send an agent into a plugin that is being uninstalled — a
    runtime dead-end nothing else in this suite can see, because the target lives
    (lived) in another repo entirely.
    """
    retired = (
        "specs.change-spec",
        "specs.spec-to-tasks",
        "specs.spec-check",
        "specs.sync",
    )
    offenders = []
    for doc in _skill_docs():
        text = doc.read_text()
        for name in retired:
            if name in text:
                offenders.append(f"{doc.relative_to(REPO_ROOT)}: {name}")
    assert not offenders, (
        f"dispatches to retired developer-kit-specs skills: {offenders}"
    )


def test_opsx_sync_surfaces_require_remote_staleness_preflight():
    """Both bundled sync entry points must use the fetched remote baseline and
    refuse to edit on a failed preflight or an already-converged delta."""
    surfaces = (
        REPO_ROOT / "commands" / "opsx" / "sync.md",
        SKILLS_DIR / "openspec-sync-specs" / "SKILL.md",
    )
    required = (
        "git fetch origin",
        "git fetch origin ||",
        'BASE_BRANCH="${BASE_BRANCH:-${BASE:-main}}"',
        "dispatch context's `BASE` value",
        "origin/<base>",
        "origin/${BASE_BRANCH}:openspec/specs/<capability>/spec.md",
        "refs/remotes/origin/${BASE_BRANCH}^{commit}",
        "worktree copy as the merge baseline",
        "If the fetch fails",
        "remote base ref cannot be resolved",
        "stop before editing",
        "trailing whitespace",
        "already synced",
        "no edits",
    )
    for surface in surfaces:
        text = " ".join(surface.read_text().split())
        missing = [phrase for phrase in required if phrase not in text]
        assert not missing, (
            f"{surface.relative_to(REPO_ROOT)} missing sync preflight: {missing}"
        )


def test_openspec_sync_skill_converges_new_specs_without_restyling_existing_specs():
    text = " ".join(
        (SKILLS_DIR / "openspec-sync-specs" / "SKILL.md").read_text().split()
    )
    required = (
        "Read the other `openspec/specs/*/spec.md` files to match the repository's existing shape",
        "If those specs carry no top-level `# <capability> Specification` title line, begin with `## Purpose` and omit the title line",
        "Include the title line when the existing specs use it, or when no canonical spec exists to establish a shape",
        "Never restyle an existing main spec: do not add, remove, reword, or reposition its title line",
        "edit only requirement/scenario content named by the delta",
        "a title-less main spec validates clean",
    )
    missing = [phrase for phrase in required if phrase not in text]
    assert not missing, f"OpenSpec sync skill lost heading guardrails: {missing}"
    assert "openspec validate` requires this line" not in text
    assert "a spec missing its title line" not in text


def test_go_dispatches_worktrail_executor_only():
    """The front door must resolve to the executor shipped by this plugin."""
    go_docs = [
        doc for doc in _skill_docs() if doc.is_relative_to(SKILLS_DIR / "worktrail-go")
    ]
    offenders = []
    for doc in go_docs:
        for needle in ("specs-sdd-workflow", "developer-kit-specs:"):
            if needle in doc.read_text():
                offenders.append(f"{doc.relative_to(REPO_ROOT)}: {needle}")
    assert not offenders, (
        f"worktrail-go retains retired cross-plugin dispatches: {offenders}"
    )


def test_intake_triage_gate_names_claim_guard_blocks():
    """The Phase 2 intake-brief triage gate must name all three single-brief
    guard outcomes (`skill_dispatch` exit 2, spec
    `intake-triage-evaluate-claim-guard`) next to `blocked_pending_decision`
    as stops that never proceed to the apply step, and the `brief` mode row
    must carry the `picked` short-circuit."""
    text = (SKILLS_DIR / "worktrail-go" / "SKILL.md").read_text()
    assert "blocked_pending_decision" in text
    for line in (
        "blocked_brief_owned: <id> owned by <claimed-by> (claimed-at <ts>)",
        "blocked_brief_missing: <id>",
        "blocked_empty_brief: <id> (<reason>)",
    ):
        assert line in text, f"worktrail-go/SKILL.md triage gate lost {line!r}"
    assert "`brief_status: picked`" in text
    assert "owned by <claimed-by>" in text
    # The short-circuit must live in the Phase 2 gate itself, not only in the
    # Phase 1 mode table.
    gate = text.split("### Phase 2 — Intake", 1)[1].split("### Phase 3", 1)[0]
    assert "`brief_status: picked`" in gate
    assert "owned by <claimed-by>" in gate


def test_handoff_dispatch_includes_explicit_executor_route():
    """The SDD executor's direct-invocation guard requires route:X even for handoffs."""
    go_skill = SKILLS_DIR / "worktrail-go" / "SKILL.md"
    text = go_skill.read_text()
    assert (
        'Skill("worktrail-sdd-workflow", args="handoff:<id> route:<X> by:<dispatch-id> run:<run-path>")'
        in text
    )
    assert 'Skill("worktrail-sdd-workflow", args="handoff:<id>")' not in text


def test_native_skill_dispatch_threads_run_record():
    """The native-skill dispatch contract must thread the parent's run record path.

    Without a `run:` token, sdd-workflow's own Phase 6 falls through to a fresh
    `worktrail-run-record start` and permanently orphans the parent's record at
    `route_selected` (docs/specs/research/dead-dispatch-backlog-investigation.md,
    observations 5/6). Pin both example forms in the Dispatch Contract, and the
    corresponding parse/reuse instructions on the executor side.
    """
    go_text = (SKILLS_DIR / "worktrail-go" / "SKILL.md").read_text()
    assert (
        'Skill("worktrail-sdd-workflow", args="<repo-path> route:<X> [spec-folder] run:<run-path>")'
        in go_text
    )
    assert "run:$RUN" in go_text

    sdd_text = (SKILLS_DIR / "worktrail-sdd-workflow" / "SKILL.md").read_text()
    assert "$GO_RUN_PATH" in sdd_text
    assert "reuse it instead of starting a second run record" in sdd_text


def test_full_real_launch_binds_detached_owner_to_run_record():
    """The full-real launch must bind its detach handle to `$RUN` before monitoring.

    Without the binding, `worktrail-run-record liveness` / `sweep-orphans` can
    only see the heartbeat and cannot ask `worktrail-detach status` whether the
    orchestrator process is still alive (openspec/changes/
    run-record-liveness-reconciliation, design D4). Pin the sequence
    structurally: launch -> extract name + state dir from the handle -> bind
    against the already-open `$RUN` -> only then the status check / Monitor
    instructions. A failed or missing handle must never be bound.
    """
    text = (
        SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    ).read_text()

    launch = text.index('DETACH_JSON=$(worktrail-detach launch --name "$DETACH_NAME"')
    bind = text.index('worktrail-run-record bind-detached-owner "$RUN"', launch)
    status = text.index('worktrail-detach status --name "$DETACH_NAME"', launch)
    monitor = text.index("arm one `Monitor`", launch)
    assert launch < bind < status < monitor

    block = text[launch:bind]
    # The bound identity comes from the handle itself, not from a guessed name.
    assert 'echo "$DETACH_JSON" | python3 -c' in block
    assert 'print(h["name"])' in block
    assert 'os.path.dirname(h.get("pid_file")' in block
    # A failed / missing handle short-circuits before the bind command.
    assert 'if h.get("error") or not h.get("name"):' in block
    assert 'if [ -z "$DETACH_OWNER" ]; then' in block
    assert "exit 1" in block[block.index('if [ -z "$DETACH_OWNER" ]') :]

    bind_cmd = text[bind : text.index("```", bind)]
    assert '--name "$DETACH_OWNER_NAME"' in bind_cmd
    assert '--state-dir "$DETACH_STATE_DIR"' in bind_cmd


def test_adapter_dispatch_seeds_the_parent_run_record():
    """The adapter must send the resolved seed, not the raw handoff args.

    A raw ``handoff:<id> route:<X>`` child takes handoff-seed mode and starts a
    second run record.  Pin the front-door procedure to the same seeded-dispatch
    contract exercised end-to-end by ``test_internal_dispatch_lifecycle.py``.
    """
    text = (SKILLS_DIR / "worktrail-go" / "SKILL.md").read_text()
    start = text.index("**Adapter dispatch (`dispatch_mode: adapter`).**")
    end = text.index("**Provider-capacity gate:**", start)
    adapter = text[start:end]

    assert "worktrail-go-seed" in adapter
    assert '--run "$RUN"' in adapter
    assert '--brief "$BRIEF_PATH"' in adapter
    assert '--args "$SEED"' in adapter


def test_executor_guard_distinguishes_adapter_entry_from_direct_invocation():
    text = (SKILLS_DIR / "worktrail-sdd-workflow" / "SKILL.md").read_text()
    assert "[WORKTRAIL INTERNAL DISPATCH]" in text
    assert "Do not redirect to `/go`" in text
    assert "IF no `route:X` positional arg is present" in text
    assert (
        "sdd-workflow is an internal executor. Use /go for all engineering work."
        in text
    )


def test_go_dispatch_mode_table_pins_invocation_context_constants():
    """Phase 7 of worktrail-go/SKILL.md branches on the `dispatch_mode` values
    `invocation_context.resolve()` emits. A table row naming a mode the resolver
    never produces — or a missing row for one it does — sends the agent down a
    dead dispatch path at runtime, the same drift class as a SKILL.md naming a
    retired console script. The table must list exactly the resolver's
    `DISPATCH_MODES`, in the decision tree's order."""
    from worktrail.router import invocation_context

    text = (SKILLS_DIR / "worktrail-go" / "SKILL.md").read_text()
    header = "| `dispatch_mode` | action |"
    assert header in text, "worktrail-go/SKILL.md lost its dispatch_mode table"

    lines = text[text.index(header) :].splitlines()
    assert re.fullmatch(r"\|[-\s|]+\|", lines[1].strip()), (
        f"expected a markdown separator row after the table header, got: {lines[1]!r}"
    )
    modes = []
    for line in lines[2:]:
        stripped = line.strip()
        if not stripped.startswith("|"):
            break
        cell = re.match(r"\|\s*`([a-z-]+)`\s*\|", stripped)
        assert cell, f"unparseable dispatch_mode row: {stripped!r}"
        modes.append(cell.group(1))

    assert tuple(modes) == invocation_context.DISPATCH_MODES, (
        "worktrail-go/SKILL.md's dispatch_mode table has drifted from "
        f"invocation_context.DISPATCH_MODES: table={modes} "
        f"resolver={list(invocation_context.DISPATCH_MODES)}"
    )


def test_close_stale_row_documents_delta_precheck():
    """`worktrail-close-stale-openspec` runs `openspec validate --strict` plus a
    delta-vs-canonical pre-check before flipping any checkbox, refuses without
    mutating the worktree, and accepts `--allow-delta-drift` only for the
    archived-sibling drift class. The close-stale dispatch row is the only place
    an agent learns this; if the row drops the pre-check or the flag, the agent
    misreads a refusal as a crash or hand-rolls the archive instead."""
    text = (SKILLS_DIR / "worktrail-go" / "SKILL.md").read_text()
    rows = [line for line in text.splitlines() if line.startswith("| `close-stale` |")]
    assert len(rows) == 1, (
        f"expected exactly one close-stale dispatch row, found {len(rows)}"
    )
    row = rows[0]
    for needle in (
        "openspec validate",
        "--allow-delta-drift",
        "`precheck`",
        "unmodified",
    ):
        assert needle in row, f"close-stale row no longer documents {needle!r}"


def test_active_run_resume_stays_in_session_never_spawns_nested_worker():
    """An interactive parent resuming its own already-active run (no final_status +
    existing worktree, Route E) must hand execution back to the active parent and continue
    in-session — it must NOT spawn a nested worker that polls the same run/worktree/provider
    (Datalena run go-20260811-132806). Headless drain one-shots are never an active-run
    resume and keep spawning. This pins the prose guard both in the go front door's Phase 7
    dispatch and in the subagent-prompts in-session contract."""
    go_skill = (SKILLS_DIR / "worktrail-go" / "SKILL.md").read_text()
    subagent = (
        SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    ).read_text()

    # Both docs must state the active-run resume stays in-session / hands back to the parent,
    # and both must name the run go-20260811-132806 that first surfaced the self-poll loop.
    for doc_name, text in (
        ("worktrail-go/SKILL.md", go_skill),
        ("worktrail-go/references/subagent-prompts.md", subagent),
    ):
        assert "already active" in text, f"{doc_name} lacks the active-run-resume guard"
        assert "go-20260811-132806" in text, (
            f"{doc_name} no longer cites the run that first surfaced the self-poll loop"
        )
        assert "final_status" in text and "worktree" in text, (
            f"{doc_name} must define what makes a run 'already active' "
            "(no final_status + existing worktree)"
        )

    # The go front door must not send an active-run resume through the Native Skill adapter.
    assert "do not use the adapter for an active-run resume" in go_skill.lower()

    # Headless drain is explicitly preserved: it is never an active-run resume.
    for doc_name, text in (
        ("worktrail-go/SKILL.md", go_skill),
        ("worktrail-go/references/subagent-prompts.md", subagent),
    ):
        assert "drain" in text, (
            f"{doc_name} must keep stating headless drain still spawns"
        )


def test_opsx_apply_is_never_dispatched():
    """worktrail replaces OpenSpec's own sequential executor. Dispatching
    `/opsx:apply` would run the change twice — once sequentially by OpenSpec, once
    fanned out by the orchestrator."""
    offenders = []
    for doc in _skill_docs():
        for i, line in enumerate(doc.read_text().splitlines(), 1):
            if "/opsx:apply" not in line:
                continue
            # A mention is fine only when the same line says not to use it.
            if "not" not in line.lower():
                offenders.append(
                    f"{doc.relative_to(REPO_ROOT)}:{i}: {line.strip()[:60]}"
                )
    assert not offenders, f"skills dispatch /opsx:apply: {offenders}"


def test_opencode_bridge_exposes_worktrail_commands_without_devkit_paths():
    bridge = REPO_ROOT / ".opencode" / "plugins" / "worktrail.js"
    text = bridge.read_text()
    for command in ("worktrail.go", "worktrail.handoff", "worktrail.spec-create"):
        assert f'name: "{command}"' in text
    assert (
        "drain"
        in text.split('name: "worktrail.go"', 1)[1].split(
            'name: "worktrail.handoff"', 1
        )[0]
    )
    assert "developer-kit" not in text
    assert "developer_kit" not in text


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_opencode_bridge_exports_v2_plugin_definition():
    """OpenCode V2 rejects a V1 `server` export at load time with "Plugin must
    export a default definition with an id and an effect or setup function."
    The bridge must ship the V2 default shape or the whole plugin fails."""
    bridge = REPO_ROOT / ".opencode" / "plugins" / "worktrail.js"
    script = f"""
    import({json.dumps(bridge.as_uri())}).then((m) => {{
      const definition = m.default
      if (!definition || definition.id !== "worktrail" || typeof definition.setup !== "function") {{
        console.error(JSON.stringify({{
          id: definition?.id,
          setup: typeof definition?.setup,
          server: typeof definition?.server,
        }}))
        process.exit(1)
      }}
    }})
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_opencode_bridge_exposes_session_end_parity():
    bridge = REPO_ROOT / ".opencode" / "plugins" / "worktrail.js"
    text = bridge.read_text()
    assert '"session.idle"' in text
    assert '"session.compaction.ended"' in text
    assert "worktrail-handoff" in text


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_opencode_bridge_registers_openspec_propose_deterministically():
    """worktrail-skill-dispatch always sends `--skill openspec-propose`, which
    skill_dispatch.py's `_prompt` turns into `/openspec-propose <args>` for opencode.
    Without a matching `command.transform` registration for `openspec-propose`, that
    command name resolves only if the model happens to glob-search for and read
    skills/openspec-propose/SKILL.md itself — verified live 2026-08-09 (PR #264
    follow-up) to work only by luck, not by design. The bridge must register the
    command and embed the skill's real procedure so resolution never depends on
    model self-discovery."""
    bridge = REPO_ROOT / ".opencode" / "plugins" / "worktrail.js"
    text = bridge.read_text()
    assert '"openspec-propose"' in text
    assert "readFileSync" in text, (
        "must read the skill body rather than pointing at a path"
    )

    script = f"""
    import({json.dumps(bridge.as_uri())}).then(async (m) => {{
      const commands = {{}}
      const prompts = []
      const ctx = {{
        location: {{ directory: {json.dumps(str(REPO_ROOT))} }},
        command: {{
          transform: async (callback) => {{
            callback({{ add: (definition) => {{ commands[definition.name] = definition }} }})
          }},
        }},
        event: {{
          subscribe: () => ({{ async *[Symbol.asyncIterator]() {{}} }}),
        }},
        session: {{
          prompt: async (input) => {{ prompts.push(input) }},
          synthetic: async () => {{}},
        }},
      }}
      await m.default.setup(ctx)
      const cmd = commands["openspec-propose"]
      if (!cmd) {{ console.error("MISSING"); process.exit(1) }}
      await cmd.execute({{
        sessionID: "ses_test",
        prompt: {{ text: "propose it" }},
        delivery: "steer",
      }})
      process.stdout.write(prompts[0].text)
    }})
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    template = result.stdout
    # The prompt must carry the real propose procedure, not a bare pointer.
    assert "openspec new change" in template
    assert "openspec instructions" in template
    assert "propose it" in template


def test_spec_worktree_setup_does_not_number_openspec_change_ids():
    """`openspec new change` rejects any name not starting with a letter
    (verified against OpenSpec 1.6.0: "Error: Change name must start with a
    letter"). The devkit-only NNN-prefix convention must not reach the
    openspec SPEC_ID, or every openspec-format `new`/Route-C dispatch fails.
    Reproduced directly 2026-08-06 (brief 20260806-201014)."""
    doc = SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    text = doc.read_text()
    heading = "### Spec worktree setup {#spec-worktree-setup}"
    start = text.index(heading)
    block_start = text.index("```bash", start)
    block_end = text.index("```", block_start + len("```bash"))
    block = text[block_start:block_end]

    assert '"$FORMAT" = "devkit"' in block, (
        "spec-worktree-setup must branch the id convention on $FORMAT; "
        "an unconditional NNN-prefixed SPEC_ID breaks every openspec-format dispatch"
    )
    devkit_branch, _, non_devkit_branch = block.partition("else")
    assert 'SPEC_ID="$NNN-$slug"' in devkit_branch
    assert "NNN=" not in non_devkit_branch and "$NNN-$slug" not in non_devkit_branch, (
        "the non-devkit (openspec) branch must not carry the numeric NNN prefix "
        "into SPEC_ID -- `openspec new change` rejects a name that doesn't start "
        "with a letter"
    )


def test_orchestrator_invocation_branches_spec_ref_on_detected_format():
    """`worktrail-live full-real --spec` must resolve to the tree that actually
    owns $SPEC_ID's tasks. `taskformats.resolve.detect_format()` decides format
    purely from the path it is handed (docs/specs/** vs openspec/changes/**), so
    a hardcoded `docs/specs/$SPEC_ID` here always resolves as devkit regardless
    of the target repo's real format -- reproduced directly: running this exact
    invocation against an OpenSpec change raised FileNotFoundError ('no task
    files under .../docs/specs/<id>/tasks') because it silently tried to load
    the change as devkit. Brief 20260807-194634."""
    doc = SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    text = doc.read_text()
    heading = "## Orchestrator invocation {#orchestrator}"
    start = text.index(heading)
    block_start = text.index("```bash", start)
    block_end = text.index("```", block_start + len("```bash"))
    block = text[block_start:block_end]

    assert '$SPEC_ROOT/openspec/changes/$SPEC_ID"' in block
    if_start = block.index('if [ -d "$SPEC_ROOT/openspec/changes/$SPEC_ID" ]; then')
    fi_end = block.index("\nfi\n", if_start) + len("\nfi\n")
    format_switch = block[if_start:fi_end]
    after_switch = block[fi_end:]

    openspec_branch, _, devkit_branch = format_switch.partition("else")
    assert 'SPEC_REF="openspec/changes/$SPEC_ID"' in openspec_branch
    assert 'SPEC_REF="docs/specs/$SPEC_ID"' in devkit_branch
    assert "worktrail-live full-real" in after_switch
    assert '--spec "$SPEC_REF"' in after_switch, (
        "the full-real invocation must pass the format-resolved $SPEC_REF, not a "
        "literal docs/specs/$SPEC_ID -- otherwise every OpenSpec-format repo's "
        "Route C-continuing-inline-D and Route D dispatch loads the wrong adapter"
    )
    assert "--spec docs/specs/$SPEC_ID" not in block


def _first_bash_block_after(text: str, marker: str) -> str:
    block_start = text.index("```bash", text.index(marker)) + len("```bash\n")
    return text[block_start : text.index("```", block_start)]


def _run_doc_bash(
    script: str, tmp_path: Path, stubs: dict[str, str], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run a skill-doc bash block with `stubs` (command name -> script body) on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text("#!/bin/bash\n" + body)
        stub.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", script],
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", **env},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("change_dir", "expected_ref"),
    [
        ("openspec/changes/chg-1", "openspec/changes/chg-1"),
        ("docs/specs/chg-1", "docs/specs/chg-1"),
    ],
)
def test_precheck_gate_passes_format_resolved_spec_ref(
    tmp_path, change_dir, expected_ref
):
    """`worktrail-live precheck` loads the spec through the same format
    detection as `full-real`, so a hardcoded `docs/specs/$SPEC_ID` raises
    FileNotFoundError for an OpenSpec change (found in go-20260918-095024).
    `#precheck-gate` must hand it the ref `#orchestrator` resolves instead."""
    doc = SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    block = _first_bash_block_after(
        doc.read_text(), "### Precheck DAG validation {#precheck-gate}"
    )
    spec_root = tmp_path / "root"
    (spec_root / change_dir).mkdir(parents=True)
    argv_log = tmp_path / "argv.log"

    result = _run_doc_bash(
        block,
        tmp_path,
        {"worktrail-live": 'printf "%s\\n" "$@" > "$STUB_LOG"'},
        {"SPEC_ROOT": str(spec_root), "SPEC_ID": "chg-1", "STUB_LOG": str(argv_log)},
    )

    assert result.returncode == 0, result.stderr
    assert argv_log.read_text().splitlines() == [
        "precheck",
        "--repo",
        str(spec_root),
        expected_ref,
    ]


_COMPILE_HEADER = (
    "chg-1  source={source}  fingerprint=abcdef012345\n  cache: /tmp/c.json"
)
_COMPILE_TASKS = "  1.1  deps=-  files=1"
_REJECTED_NOTE = (
    "run plan rejected: task set drifted from the artifact "
    "(missing=['1.3'], unknown=-); using the format's own deps and file scope"
)


@pytest.mark.parametrize(
    ("source", "notes", "degrade_note"),
    [
        pytest.param(
            "seed",
            ["run plan applied (seed, abcdef012345): 3/3 tasks scoped, 0 loosened"],
            None,
            id="healthy-seed-plan",
        ),
        pytest.param(
            "compiled",
            [
                (
                    "auto-repaired 1 ordering edge(s) to close same-file collision(s): "
                    "a.py: 1.2 now depends on 1.1"
                ),
                "run plan applied (compiled, abcdef012345): 3/3 tasks scoped, 1 loosened",
            ],
            None,
            id="healthy-compiled-plan-with-repair",
        ),
        pytest.param(
            "baseline",
            [
                "compile failed (RuntimeError: boom); using the artifact's own deps",
                "run plan applied (baseline, abcdef012345): 0/3 tasks scoped, 0 loosened",
            ],
            "compile failed (RuntimeError: boom); using the artifact's own deps",
            id="degraded-compile-failure",
        ),
        pytest.param(
            "compiled",
            [_REJECTED_NOTE],
            _REJECTED_NOTE,
            id="degraded-plan-rejected",
        ),
    ],
)
def test_orchestrator_records_compile_degrade_only_for_real_degrades(
    tmp_path, source, notes, degrade_note
):
    """`worktrail-compile` prints every note as `  note: ...`, including the
    healthy `run plan applied (...)` summary it always emits. The launch block
    must record `compile degraded to baseline plan` only for a real degrade, not
    for any note (false positive on a healthy seed plan, go-20260918-095024)."""
    doc = SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    block = _first_bash_block_after(
        doc.read_text(), "## Orchestrator invocation {#orchestrator}"
    )
    if_start = block.index('if [ -d "$SPEC_ROOT/openspec/changes/$SPEC_ID" ]; then')
    format_switch = block[if_start : block.index("\nfi\n", if_start) + len("\nfi\n")]
    spec_root = tmp_path / "root"
    (spec_root / "openspec" / "changes" / "chg-1").mkdir(parents=True)
    compile_out = "\n".join(
        [_COMPILE_HEADER.format(source=source)]
        + [f"  note: {n}" for n in notes]
        + [_COMPILE_TASKS]
    )
    record_log = tmp_path / "record.log"

    result = _run_doc_bash(
        format_switch,
        tmp_path,
        {
            "worktrail-compile": 'printf "%s\\n" "$COMPILE_OUT"',
            "worktrail-run-record": 'printf "%s\\n" "$*" >> "$STUB_LOG"',
        },
        {
            "SPEC_ROOT": str(spec_root),
            "SPEC_ID": "chg-1",
            "RUN": "/tmp/run.yaml",
            "COMPILE_OUT": compile_out,
            "STUB_LOG": str(record_log),
        },
    )

    assert result.returncode == 0, result.stderr
    recorded = record_log.read_text().splitlines() if record_log.exists() else []
    if degrade_note is None:
        assert recorded == []
        assert "degraded" not in result.stderr
    else:
        assert recorded == [
            f"append /tmp/run.yaml decisions compile degraded to baseline plan: {degrade_note}"
        ]
        assert "degraded to the baseline plan" in result.stderr


def test_implement_pipeline_runs_from_neutral_cwd():
    """The `implement` pipeline must move the shell to a neutral cwd (outside
    every checkout) before anything else, and never `cd` back into $REPO or
    $SPEC_ROOT: the host worktree write guard otherwise denies the
    mktemp/tee/rm -f/detach calls in `#orchestrator`, and a linked worktree used
    as $SPEC_ROOT derives `<repo>-worktrees/` etc. from the wrong name."""
    doc = SKILLS_DIR / "worktrail-sdd-workflow" / "references" / "pipeline-details.md"
    text = doc.read_text()
    heading = "## `implement` pipeline {#implement-pipeline}"
    start = text.index(heading)
    end = text.index("\n---\n", start)
    section = text[start:end]

    precheck = section.index("#precheck-gate")
    before_precheck = section[:precheck]
    assert "NEUTRAL_CWD" in before_precheck
    assert 'cd "$NEUTRAL_CWD"' in before_precheck
    assert 'cd "$REPO"' not in section.replace('may `cd "$REPO"`', "")
    assert 'cd "$SPEC_ROOT"' not in section.replace('`cd "$SPEC_ROOT"`', "")
    orch = section.index("#orchestrator")
    assert "SPEC_ROOT=$REPO" in section[orch:]


def test_modify_pipeline_runs_scope_check_before_uncommitted_output_guard():
    """The `modify` pipeline's pre-launch uncommitted-output guard only ever
    catches files present -- and uncommitted -- at the moment it runs. Before
    this fix, `worktrail-compile` (which writes `.compile-ok`) only ran inside
    `#orchestrator`, strictly *after* this guard already passed, so the marker
    was always missing from the committed change and `CI: Scope check`
    (`worktrail-check-compile-markers`) failed deterministically on every
    modify-pipeline group PR. Reproduced directly on worktrail PR #260 (run
    go-20260809-021940): the marker had to be hand-committed onto the group
    branch as a `ci_repair` intervention. The fix is ordering: a `worktrail-
    compile` scope-check step must run *before* the guard so the guard itself
    catches the freshly-written, uncommitted marker."""
    doc = SKILLS_DIR / "worktrail-sdd-workflow" / "references" / "pipeline-details.md"
    text = doc.read_text()
    heading = "## `modify` pipeline {#modify-pipeline}"
    section = text[text.index(heading) :]

    compile_call_pos = section.index('worktrail-compile "$CHANGE_DIR"')
    guard_heading_pos = section.index(
        "**Pre-launch uncommitted-output guard (mandatory)**"
    )
    guard_block_pos = section.index(
        'CHG_DIFF=$(git -C "$WT" status --porcelain -- openspec/'
    )

    assert compile_call_pos < guard_heading_pos < guard_block_pos, (
        "worktrail-compile must run before the pre-launch uncommitted-output "
        "guard in the modify pipeline -- otherwise .compile-ok is always "
        "written after the guard's commit checkpoint and every group PR fails "
        "CI: Scope check"
    )


def test_sibling_diff_overlap_scan_also_checks_untracked_files():
    """`#fix-branch-worktree-setup`'s sibling diff overlap scan must catch a
    sibling worktree that created a brand-new file overlapping $EXPECTED_FILES,
    not just one with an uncommitted diff to an existing tracked file.

    `git diff --name-only HEAD` only ever reports tracked-file changes -- a
    freshly created file is untracked and never appears in that diff, the same
    blind spot `#sync-before-teardown`'s step 4 already documents and works
    around with `git status --porcelain`. Two concurrent /go dispatches that
    each independently create the SAME NEW file for the same unspecced fix
    would previously produce no overlap signal at all and ship the collision
    silently (queue brief 20260829-221627-untracked-file-collision-blind-spot)."""
    doc = SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    text = doc.read_text()
    heading = "**Sibling diff overlap scan (advisory).**"
    section_start = text.index(heading)
    next_heading = text.index("This is **advisory, not a hard stop**", section_start)
    section = text[section_start:next_heading]

    assert "status --porcelain" in section and "untracked" in section, (
        "sibling diff overlap scan only diffs tracked files via "
        "`git diff --name-only HEAD` -- it never checks "
        "`git status --porcelain` for untracked ('??') files, so two sibling "
        "worktrees independently creating the same new file produce no "
        "overlap signal"
    )


def _h2_sections(text: str) -> dict[str, str]:
    """Split a markdown body into h2-delimited sections, keyed by heading line.

    YAML frontmatter is stripped first so an `allowed-tools:` mention of a tool
    doesn't count as a call site. Text before the first `## ` heading lands in a
    `"(preamble)"` pseudo-section.
    """
    if text.startswith("---"):
        end = text.index("\n---", 3)
        text = text[end + len("\n---") :]
    sections: dict[str, str] = {}
    current = "(preamble)"
    lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            sections[current] = "\n".join(lines)
            current, lines = line, []
        else:
            lines.append(line)
    sections[current] = "\n".join(lines)
    return sections


def test_route_execution_ask_sites_carry_auto_mode_fallbacks():
    """PR #290 gave go's three Phase 5.5 asks an $AUTO_MODE=true fallback
    (AskUserQuestion is not a registered tool in the headless one-shots
    `worktrail-go drain` spawns), but sdd-workflow's route execution still
    assumed an interactive parent one layer deeper — the "Interactive routes
    stay in-session" doctrine dispatched Route C/I in-session on the premise a
    human could answer mid-flow asks. Brief 20260810-114713. This pins:

    1. the doctrine no longer asserts an interactive parent is always present;
    2. a shared route-execution fallback contract exists and prescribes PR
       #290's pattern (blocked_product_decision, brief left claimed in picked/);
    3. structurally, every h2 section of the route-execution surface that
       mentions AskUserQuestion also documents an AUTO_MODE branch — so a
       future edit can't reintroduce an unconditional ask without tripping here;
    4. the prose ask sites (routes.md §A/§C, the implement-pipeline spec pick,
       Route C closeout) carry their documented defaults.
    """
    subagent = (
        SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    ).read_text()
    routes = (SKILLS_DIR / "worktrail-go" / "references" / "routes.md").read_text()
    automode = (SKILLS_DIR / "worktrail-go" / "references" / "auto-mode.md").read_text()
    pipeline_doc = (
        SKILLS_DIR / "worktrail-sdd-workflow" / "references" / "pipeline-details.md"
    )
    sdd_skill_doc = SKILLS_DIR / "worktrail-sdd-workflow" / "SKILL.md"

    # 1. Doctrine: the unconditional interactive-parent premise is gone.
    assert "Routes that need `AskUserQuestion` mid-flow (C, I)" not in subagent, (
        "the 'Interactive routes stay in-session' doctrine reverted to asserting "
        "an interactive parent is always present"
    )
    assert "In-session does not mean interactive" in subagent

    # 2. Shared contract, consistent with PR #290's Phase 5.5 pattern.
    assert "{#auto-mode-ask-fallbacks}" in subagent
    fallbacks = _h2_sections(subagent)[
        "## Auto-mode ask fallbacks (route execution) {#auto-mode-ask-fallbacks}"
    ]
    assert "blocked_product_decision" in fallbacks
    assert "picked/" in fallbacks, (
        "the contract must leave the brief claimed, like PR #290"
    )
    assert "work_queue.py done" in fallbacks, (
        "the contract must forbid closing the brief on an unattended block"
    )

    # 3. Structural invariant over the route-execution surface.
    surface = {
        "worktrail-go/references/subagent-prompts.md": subagent,
        "worktrail-sdd-workflow/references/pipeline-details.md": pipeline_doc.read_text(),
        "worktrail-sdd-workflow/SKILL.md": sdd_skill_doc.read_text(),
    }
    offenders = []
    for name, text in surface.items():
        for heading, body in _h2_sections(text).items():
            if "AskUserQuestion" in body and "AUTO_MODE" not in body:
                offenders.append(f"{name} :: {heading}")
    assert not offenders, (
        "route-execution sections mention AskUserQuestion with no AUTO_MODE "
        f"fallback documented in the same section: {offenders}"
    )

    # 4. Prose ask sites (no AskUserQuestion literal) carry their defaults.
    route_a = routes[routes.index("## Route A") : routes.index("## Route B")]
    assert "$AUTO_MODE=true" in route_a and "investigation_complete" in route_a
    route_c = routes[routes.index("## Route C") : routes.index("## Route D")]
    assert "$AUTO_MODE=true" in route_c and "planning-only default" in route_c
    implement = _h2_sections(
        surface["worktrail-sdd-workflow/references/pipeline-details.md"]
    )["## `implement` pipeline {#implement-pipeline}"]
    assert "$AUTO_MODE=true" in implement and "blocked_product_decision" in implement
    assert "planning-only default" in surface["worktrail-sdd-workflow/SKILL.md"]

    # auto-mode.md indexes the route-execution fallbacks alongside Phase 5.5's.
    assert "auto-mode-ask-fallbacks" in automode


def test_compile_gate_documents_failure_recovery():
    """`worktrail-compile` is a hard pre-launch gate, but its failure sites used
    to say only "inspect the error above before retrying full-real" (or, in
    sdd-workflow, name the scope-gap remedy alone). Neither is an action for a
    plan-shape or coverage rejection, and an unchanged re-run cannot resolve
    those -- so the documented recovery was "retry", which is guaranteed to fail
    again. This pins the `#compile-gate` section that replaced it: it lives
    under `#orchestrator-gates` beside the other gates, names a recovery per
    failure class, carries the unattended `$AUTO_MODE` branch, and is cited from
    every site that actually runs `worktrail-compile`.
    """
    subagent_doc = SKILLS_DIR / "worktrail-go" / "references" / "subagent-prompts.md"
    pipeline_doc = (
        SKILLS_DIR / "worktrail-sdd-workflow" / "references" / "pipeline-details.md"
    )
    subagent = subagent_doc.read_text()
    pipeline = pipeline_doc.read_text()

    # 1. The anchor exists, and inside the gates section -- not loose elsewhere.
    assert "{#compile-gate}" in subagent, (
        "subagent-prompts.md has no `{#compile-gate}` section for compile "
        "failure recovery"
    )
    sections = _h2_sections(subagent)
    gates_heading = "## Orchestrator pre-launch gates {#orchestrator-gates}"
    gates = sections[gates_heading]
    assert "{#compile-gate}" in gates, (
        "`{#compile-gate}` is defined outside the `#orchestrator-gates` h2 "
        "section -- it is a pre-launch gate and must sit with the others"
    )
    assert subagent.count("{#compile-gate}") == 1, (
        "`{#compile-gate}` is defined more than once in subagent-prompts.md -- "
        "the anchor must live in `#orchestrator-gates` and nowhere else"
    )

    # The gate's own body: from its heading to the next h3 (or end of section).
    start = gates.index("{#compile-gate}")
    rest = gates[start:]
    next_h3 = re.search(r"\n### ", rest)
    gate = rest[: next_h3.start()] if next_h3 else rest

    # 2. Every D1 failure class names a recovery in that body.
    classes = {
        "plan shape": [["plan shape", "plan-shape"]],
        "no file scope": [["file scope"]],
        "unordered file collision": [["unordered"], ["collision"]],
        "uncovered requirement": [["uncovered"], ["requirement"]],
        "bad spec path / not a git repo": [["git repo"]],
        "refused --force over active worktrees": [["--force"]],
        "exit-0 degraded plan": [["note:"]],
    }
    # Each entry is a conjunction of alias groups: every group must match, but
    # a group's spellings alternate ("plan shape" / "plan-shape").
    missing = [
        name
        for name, groups in classes.items()
        if not all(any(n in gate for n in group) for group in groups)
    ]
    assert not missing, (
        f"`#compile-gate` documents no recovery for failure classes: {missing}"
    )

    # 3. The unattended branch, matching the PR #290 pattern.
    assert "$AUTO_MODE" in gate and "blocked_product_decision" in gate, (
        "`#compile-gate` has no `$AUTO_MODE=true` branch blocking with "
        "`blocked_product_decision`"
    )
    assert "picked/" in gate, (
        "the `#compile-gate` auto-mode branch must leave the brief claimed in "
        "`picked/`, like the other route-execution fallbacks"
    )

    # 4. The shared fallback contract indexes this site.
    fallbacks = sections[
        "## Auto-mode ask fallbacks (route execution) {#auto-mode-ask-fallbacks}"
    ]
    assert "#compile-gate" in fallbacks, (
        "`#auto-mode-ask-fallbacks` has no `#compile-gate` bullet beside the "
        "`#precheck-gate` one"
    )

    # 5. The retry-shaped guidance is gone from the whole skill bundle.
    offenders = [
        str(p.relative_to(SKILLS_DIR))
        for p in SKILLS_DIR.rglob("*")
        if p.is_file()
        and "inspect the error above before retrying" in p.read_text(errors="ignore")
    ]
    assert not offenders, (
        "'inspect the error above before retrying' still appears in "
        f"{offenders} -- an unchanged re-run cannot resolve a plan-shape or "
        "coverage rejection"
    )

    # 6. Every site that actually runs the compile cites the gate.
    invocation = re.compile(r"^\s*worktrail-compile ", re.MULTILINE)
    uncited = []
    for name, text in (
        ("worktrail-go/references/subagent-prompts.md", subagent),
        ("worktrail-sdd-workflow/references/pipeline-details.md", pipeline),
    ):
        for heading, body in _h2_sections(text).items():
            if invocation.search(body) and "#compile-gate" not in body:
                uncited.append(f"{name} :: {heading}")
    assert not uncited, (
        "sections running `worktrail-compile` with no `#compile-gate` citation "
        f"for what to do when it fails: {uncited}"
    )


def test_phase55_auto_mode_blocks_actually_file_a_decision():
    """Handoff 20260813-104029: the Phase 5.5 guard docs' `$AUTO_MODE=true`
    code blocks went straight from `run-record
    start` to `run-record finish --status blocked_product_decision`, even
    though the prose immediately below the block says to file a decision via
    `decision-queue.md#file-a-decision` and release the brief *before* that
    `finish`. An agent that pattern-matches the shown snippet (as the run
    that produced brief `20260813-103458`'s stranding did -- its recorded
    `merge_result` is a near-verbatim copy of this block's placeholder text)
    skips the decision-queue step entirely and leaves the brief stuck in
    `picked/` instead of released `awaiting-decision`, defeating
    `human-decision-queue`'s own "punishes decision-less blocks" contract.
    Each auto-mode code block must call `worktrail-decision ask` (with
    `--release`) before `run-record finish`, not just say so in prose.
    """
    guard_dir = SKILLS_DIR / "worktrail-go" / "references"
    targets = [
        guard_dir / "spec-collision-check.md",
        guard_dir / "related-brief-collision-check.md",
    ]
    block_re = re.compile(r"```bash\n(.*?)```", re.DOTALL)

    for path in targets:
        text = path.read_text()
        auto_blocks = [
            b for b in block_re.findall(text) if "blocked_product_decision" in b
        ]
        assert auto_blocks, (
            f"{path.name}: no auto-mode blocked_product_decision code block found"
        )
        for block in auto_blocks:
            assert "worktrail-decision ask" in block, (
                f"{path.name}: auto-mode block finishes blocked_product_decision without "
                "calling `worktrail-decision ask` first -- the brief will be stranded in "
                "picked/ instead of released awaiting-decision"
            )
            assert "--release" in block, (
                f"{path.name}: `worktrail-decision ask` call is missing --release"
            )
            assert block.index("worktrail-decision ask") < block.index(
                "run-record finish"
            ), (
                f"{path.name}: `worktrail-decision ask` must run before `run-record finish`"
            )


# --- pending-user-decision cross-surface contract ----------------------------
#
# The decision lifecycle — guard emits an envelope, the run record carries the
# audit trail, an attended host presents/resumes it through the adapter
# boundary, and unattended drain stops fail-closed on it — spans code and docs
# on four surfaces. These tests pin them together so a rename on any side
# fails the build instead of drifting into an unauditable lifecycle.

_GUARD_DOC_PAIRS = (
    ("check_spec_collision", "spec-collision-check.md"),
    ("check_related_brief_claims", "related-brief-collision-check.md"),
)


def _go_reference(name: str) -> Path:
    return SKILLS_DIR / "worktrail-go" / "references" / name


def test_guard_docs_carry_their_guard_s_envelope_provenance():
    """Each Phase 5.5 guard reference must document the provider-neutral
    pending-decision envelope its module actually emits: the real
    `GUARD_SOURCE` provenance string, the versioned schema name, and the
    `pending_decision` result key. A doc describing a source string the guard
    never writes would make every filed record unauditable — provenance would
    mismatch at resume validation time."""
    for module_name, doc_name in _GUARD_DOC_PAIRS:
        module = importlib.import_module(f"worktrail.router.{module_name}")
        text = _go_reference(doc_name).read_text()
        assert module.GUARD_SOURCE in text, (
            f"{doc_name} never names its guard's provenance source "
            f"{module.GUARD_SOURCE!r}"
        )
        assert "worktrail.pending-decision" in text, (
            f"{doc_name} does not name the worktrail.pending-decision envelope"
        )
        assert "pending_decision" in text, (
            f"{doc_name} does not name the pending_decision result key"
        )


def test_auto_mode_filing_blocks_delegate_asked_hop_to_ask():
    """Auto-mode filing passes the run record to ask before finishing.

    Ask stamps the asked hop itself, so these blocks must not stamp it manually.
    """
    block_re = re.compile(r"```bash\n(.*?)```", re.DOTALL)
    targets = [doc for _m, doc in _GUARD_DOC_PAIRS] + ["decision-queue.md"]
    for doc_name in targets:
        text = _go_reference(doc_name).read_text()
        blocks = [b for b in block_re.findall(text) if "blocked_product_decision" in b]
        assert blocks, f"{doc_name}: no auto-mode blocked_product_decision block found"
        for block in blocks:
            ask = re.search(r"worktrail-decision ask(?:[^\n]*\\\n)*[^\n]*", block)
            assert ask, f"{doc_name}: missing `worktrail-decision ask`"
            assert '--run-record "$RUN"' in ask.group(), (
                f"{doc_name}: ask must pass the run record to stamp the [asked] hop"
            )
            assert "worktrail-run-record finish" in block, (
                f"{doc_name}: missing worktrail-run-record finish"
            )
            assert ask.start() < block.index("worktrail-run-record finish"), (
                f"{doc_name}: ask must precede `worktrail-run-record finish`"
            )
            assert "--event asked" not in block, (
                f"{doc_name}: ask stamps the [asked] hop; remove the manual stamp"
            )


def test_decision_queue_doc_matches_the_envelope_and_event_contract():
    """decision-queue.md is the canonical lifecycle doc. It must name the exact
    schema/version constants `workqueue/decisions.py` emits, and its audit-
    trail event table must list exactly `run_record.DECISION_EVENTS`, in order
    — a doc teaching an event the run record refuses (or omitting one it
    accepts) breaks auditability across dispatch modes."""
    from worktrail.router.run_record import DECISION_EVENTS
    from worktrail.workqueue.decisions import (
        DECISION_ENVELOPE_SCHEMA,
        DECISION_ENVELOPE_VERSION,
    )

    text = _go_reference("decision-queue.md").read_text()
    assert f"`{DECISION_ENVELOPE_SCHEMA}`" in text, (
        "decision-queue.md does not name the versioned envelope schema constant"
    )
    assert f"`{DECISION_ENVELOPE_VERSION}`" in text, (
        "decision-queue.md does not name the envelope version"
    )

    audit = text[text.index("{#decision-audit}") :]
    listed = re.findall(r"\| `([a-z]+)` \|", audit)
    assert tuple(listed) == tuple(DECISION_EVENTS), (
        "decision-queue.md's audit-event table drifted from "
        f"run_record.DECISION_EVENTS: doc={listed} code={list(DECISION_EVENTS)}"
    )


def test_attended_presentation_and_exact_id_resume_pinned_across_surfaces():
    """The presentation/exact-id-resume pair is one contract with three
    procedure surfaces: SKILL.md (front door), subagent-prompts.md (adapter
    boundary mechanics), and decision-queue.md (lifecycle). All three must
    carry both flags, and the threaded resume token must be spelled exactly as
    the adapter builds it (`append_decision_token`)."""
    from worktrail.router.skill_dispatch import append_decision_token

    assert append_decision_token("seed args", "d1") == "seed args decision:d1"

    surfaces = (
        SKILLS_DIR / "worktrail-go" / "SKILL.md",
        _go_reference("subagent-prompts.md"),
        _go_reference("decision-queue.md"),
    )
    for path in surfaces:
        text = path.read_text()
        assert "--present-decision" in text, (
            f"{path.name} lacks the attended --present-decision flag"
        )
        assert "--resume-decision" in text, (
            f"{path.name} lacks the exact-id --resume-decision flag"
        )
        assert "decision:<decision-id>" in text, (
            f"{path.name} does not spell the verbatim decision:<decision-id> token"
        )


def test_unattended_handoff_names_the_drain_stop_kind_and_recovery_pair():
    """The unattended side of the contract: subagent-prompts.md's bounded poll
    and decision-queue.md must describe unresolved decisions as drain's
    first-class `pending_user_decision` stop (the literal drain's summary
    contract recognizes), never a generic failure — and must carry drain's own
    recovery pair: answer the record, then resume through the exact id."""
    from worktrail.drain.summary_contract import PENDING_USER_DECISION

    for path in (
        _go_reference("subagent-prompts.md"),
        _go_reference("decision-queue.md"),
    ):
        text = path.read_text()
        assert PENDING_USER_DECISION in text, (
            f"{path.name} never names the {PENDING_USER_DECISION} stop kind"
        )
        assert "worktrail-decision answer" in text, (
            f"{path.name} lacks the answer half of the recovery pair"
        )
        assert "worktrail-skill-dispatch --resume-decision" in text, (
            f"{path.name} lacks the exact-id-resume half of the recovery pair"
        )


def test_openspec_propose_tasks_artifact_documents_decomposition_rules():
    """The tasks-artifact step's task-sizing, test-co-scoping, and `review: skip`
    sub-bullets are what keep implementation tasks coarse, module-scoped, and
    co-scoped with the tests they change — and let mechanical tasks opt out of
    review at authoring time. If this prose regresses, generated tasks.md files
    silently drift back to over-fine or test-split decomposition."""
    text = (REPO_ROOT / "skills" / "openspec-propose" / "SKILL.md").read_text()

    assert "20-60 minutes" in text
    assert "rather than a dependent" in text and "chain of tasks" in text

    assert "MUST" in text and "existing test file asserting behavior" in text
    assert "Never split a task's implementation and its tests" in text

    assert "review: skip" in text
    assert "executable behavior never" in text
