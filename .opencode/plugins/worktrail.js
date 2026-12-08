import { existsSync, mkdirSync, writeFileSync, unlinkSync, readFileSync } from "fs"
import { join, dirname } from "path"
import { fileURLToPath } from "url"
import { homedir } from "os"
import { execFileSync } from "child_process"

const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = join(PLUGIN_DIR, "..", "..")
const STATE_DIR = join(homedir(), ".opencode", "state", "worktrail-suggest-next")

/**
 * Strip a skill file's YAML frontmatter and return its instruction body, so a
 * command's prompt can embed the real procedure instead of pointing at a path
 * the model would otherwise have to glob-search for and read itself.
 */
function skillBody(skillName) {
  const text = readFileSync(join(REPO_ROOT, "skills", skillName, "SKILL.md"), "utf-8")
  const parts = text.split("\n---\n")
  return (parts.length > 1 ? parts.slice(1).join("\n---\n") : text).trim()
}

const OPENSPEC_PROPOSE_INSTRUCTIONS = skillBody("openspec-propose")

const SESSION_END_INSTRUCTION = `SESSION WRAP-UP — proactive next-step suggestion (auto-triggered by the Worktrail session.idle hook).

This session's workspace shows file changes. Before you finish, offer YOUR creative "here's what I'd do next": give 1-3 forward-looking, ranked ideas tied to what actually changed this session, focused on valuable step-change improvements.

Decide whether the single strongest idea clears an EXCEPTIONAL-VALUE gate. Creating a handoff is optional, not the default. Capture only a genuine step-change, recurring high-cost bottleneck, material user-outcome improvement, or verified major reliability, security, or operational risk.

Do NOT capture routine polish, nearby cleanup/refactors, extra tests or docs, speculative flexibility, minor optimizations, or the next obvious task. If no idea clears the gate, say 'No handoff captured; no exceptional next step identified.' and finish.

Only if one idea clearly passes the gate, run \`worktrail-handoff --focus "<focus>" --json\` and report its filename. Keep the response tight.`

function hasSubstantiveWork(directory) {
  try {
    return execFileSync("git", ["status", "--porcelain"], {
      cwd: directory,
      encoding: "utf-8",
      timeout: 5000,
    }).trim().length > 0
  } catch {
    return false
  }
}

function sentinelPath(sessionId) {
  return join(STATE_DIR, `${sessionId}.done`)
}

async function handleSessionEvent(ctx, event) {
  const sessionId = event.data?.sessionID
  if (!sessionId) return
  const sentinel = sentinelPath(sessionId)

  if (event.type === "session.compaction.ended") {
    if (existsSync(sentinel)) unlinkSync(sentinel)
    return
  }

  const directory = event.location?.directory || ctx.location?.directory || process.cwd()
  if (existsSync(sentinel) || !hasSubstantiveWork(directory)) return
  mkdirSync(STATE_DIR, { recursive: true })
  writeFileSync(sentinel, "1", "utf-8")
  await ctx.session.synthetic({ sessionID: sessionId, text: SESSION_END_INSTRUCTION })
}

/**
 * Native OpenCode command surface for Worktrail.
 *
 * OpenCode V2 loads a default definition with `id` plus `setup(ctx)`; a V1
 * `server` export (a function returning hook keys) is rejected at load time
 * with "Plugin must export a default definition with an id and an effect or
 * setup function." The package owns the orchestration implementation; these
 * commands are thin prompt adapters that tell OpenCode to use the installed
 * Worktrail console scripts. No external checkout or plugin path is required.
 */
const plugin = {
  id: "worktrail",
  async setup(ctx) {
    const controller = new AbortController()
    const reportError = (error) => {
      if (!controller.signal.aborted) console.error("worktrail: session-end suggestion failed", error)
    }

    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({
          types: ["session.idle", "session.compaction.ended"],
          signal: controller.signal,
        })) {
          // One failed nudge (for example, a session removed mid-flight) must
          // not tear down the subscription for every later session.
          await handleSessionEvent(ctx, event).catch(reportError)
        }
      } catch (error) {
        reportError(error)
      }
    })()

    await ctx.command.transform((editor) => {
      editor.add({
        name: "worktrail.go",
        description: "Route engineering work through Worktrail",
        execute: async ({ sessionID, prompt, delivery }) => {
          await ctx.session.prompt({
            ...prompt,
            sessionID,
            text: [
              "Use Worktrail for this request.",
              "Run `worktrail-dashboard` when orientation is needed, then follow the installed",
              "Worktrail workflow. Use `drain` for unattended queue processing and preserve the exact request below.",
              "",
              `Request: ${prompt.text}`,
            ].join("\n"),
            delivery,
          })
        },
      })
      editor.add({
        name: "worktrail.handoff",
        description: "Create a Worktrail handoff brief",
        execute: async ({ sessionID, prompt, delivery }) => {
          await ctx.session.prompt({
            ...prompt,
            sessionID,
            text: [
              "Create a handoff with the Worktrail CLI, not by writing Markdown directly.",
              `Run \`worktrail-handoff --focus "${prompt.text}" --json\`, then report the created path.`,
            ].join("\n"),
            delivery,
          })
        },
      })
      editor.add({
        name: "worktrail.spec-create",
        description: "Create a DevKit or OpenSpec scaffold through Worktrail",
        execute: async ({ sessionID, prompt, delivery }) => {
          await ctx.session.prompt({
            ...prompt,
            sessionID,
            text: [
              "Use `worktrail-spec-create` to create the requested spec scaffold.",
              "Choose OpenSpec by default unless the user explicitly requests DevKit format.",
              "",
              `Request: ${prompt.text}`,
            ].join("\n"),
            delivery,
          })
        },
      })
      editor.add({
        name: "openspec-propose",
        description: "Propose a new OpenSpec change with all planning artifacts",
        execute: async ({ sessionID, prompt, delivery }) => {
          await ctx.session.prompt({
            ...prompt,
            sessionID,
            text: [OPENSPEC_PROPOSE_INSTRUCTIONS, `\nRequest: ${prompt.text}`].join("\n"),
            delivery,
          })
        },
      })
    })

    return () => controller.abort()
  },
}

export default plugin
