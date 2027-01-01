# Agent files for JoustMania

Everything here is written for any coding agent. [AGENTS.md](../AGENTS.md) is the entry point.

| Path | Holds |
|---|---|
| [skills/](skills/README.md) | how to do one task (`implement-issue`, `review-pr`, `pytest-test`, ...), in the Agent Skills format |
| `roles/<name>.md` | who does it: input, limits, rules and report of one role. A role file is the full brief for a helper agent |
| [rules/](rules/development.md) | architecture orientation and development gotchas; read the one your change touches |
| [known-flakes.md](known-flakes.md), [review-lessons.md](review-lessons.md) | what earlier runs and reviews taught |

`.claude/` is only the Claude Code adapter: `skills` and `rules` are symlinks to the folders here, and each
`agents/<name>.md` holds Claude Code's settings (tools, model) and points at `roles/<name>.md`. Change the text here,
never there.

## What the tool-neutral words mean

| Word | Meaning | Claude Code | Other agents |
|---|---|---|---|
| `light` / `standard` / `deep` | model level for a task | `haiku` / `sonnet` / `opus` | your small / default / strongest model |
| helper agent | a separate agent with its own context that returns one report | the `Agent` tool with the agent of that name | a subagent given `roles/<name>.md` as its brief |
| planner | read-only helper that writes a plan | `Plan` | a read-only subagent |
| searcher | read-only helper for broad searches | `Explore` | a read-only subagent, or your own search |
| waited-for call | the caller waits until the run has ended | foreground call, never `run_in_background` | a call that returns the result, not a notification |
| `<scratchpad>` | a folder for notes and logs outside every worktree | the session scratchpad | any temporary folder; give helpers its absolute path |
| `/name UC-040` | use the skill `name` for that id | the slash command | read `skills/<name>/SKILL.md` and follow it |
| `$ARGUMENTS` | what was named after the skill (ids, a path, a mode); only the copied AIUP skills still use it | filled in by the slash command | put in the ids or the text you were given |

**No helper agents, or yours cannot start their own?** The orchestrator starts the helper instead, or you follow its
role file yourself. For gates that means calling `scripts/ci/gate-run.sh` as `roles/gate-runner.md` describes: the
script enforces the same limits whoever calls it. A review still needs a fresh context: never review your own change.
