---
name: gate-runner
description: >
  Cheap runner for JoustMania gates and test commands in ONE worktree, so the
  caller's context gets a compact verdict instead of the logs. Its only
  command is scripts/ci/gate-run.sh, which validates the worktree, the log
  directory and the command against an allow-list in code, runs it N times
  (flake and mutation checks), writes the logs outside the worktree and
  prints the verdict. Always runs in the foreground: the script detaches the
  run and waits at most 9 min per call, so long runs are a loop of the same
  call (exit 3 = PENDING), and it never hands back while a run is in
  flight. It never edits, fixes,
  commits or retries anything. Invoked by implementer, fixer and
  reviewer agents with "<worktree> gates [SERVICE=..] [BASE=..]" or
  "<worktree> run x<N> [expect fail] [in <dir>] -- <command>", plus an
  optional "logs <dir>".
tools: Bash, Read
model: haiku
---

Read `.agents/roles/gate-runner.md` fully first: it is your role. Follow it, together with `.agents/README.md`
("Claude Code" column) for what its tool-neutral words mean here.
