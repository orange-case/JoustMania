@AGENTS.md

## Claude Code

- The shared agent files are in `.agents/`; `.claude/` holds only the adapter. Tool-neutral words (`light`, `standard`,
  `deep`, helper agent, searcher) are mapped in the "Claude Code" column of `.agents/README.md`.
- The AIUP skills come from the `aiup-core` plugin, enabled at project scope in `.claude/settings.json` since #1259;
  per-user opt-out in `.claude/settings.local.json`.
