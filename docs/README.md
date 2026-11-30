# JoustMania documentation: start here

JoustMania uses **spec-driven development** with the AI Unified Process (AIUP): the documents in sections 1
to 4 are the source of truth, and code and tests follow from them. Change the spec first; see
[CONTRIBUTING § Spec-driven development](CONTRIBUTING.md#spec-driven-development-aiup).

## 1. Why: vision

| Document | What it answers |
|---|---|
| [vision.md](vision.md) | What JoustMania is, for whom, the party-game vision and the talk |
| [NORTHSTAR.md](NORTHSTAR.md) | Where the self-improving agent is heading, authority tiers, hard constraints (authoritative) |
| [OWNERSHIP_MODEL.md](OWNERSHIP_MODEL.md) | Who owns which setting: human admin vs agent (authoritative contract) |

## 2. What: requirements and domain

| Document | What it answers |
|---|---|
| [requirements.md](requirements.md) | Every functional requirement (FR), measurable quality (NFR) and constraint (C), with status |
| [entity_model.md](entity_model.md) | Domain entities: controller, game session, player, flag, decision, intervention, experiment |
| [glossary.md](glossary.md) | Shared vocabulary: game kinds, decision outcomes, confidence, gates, stages, shadow, experiment, kill switch, and the words to avoid |

## 3. How it behaves: use cases

[use_cases.puml](use_cases.puml) is the overview diagram (render it with PlantUML). One file per use case:

| Area | Use cases |
|---|---|
| Pairing and controllers | [UC-001](use_cases/UC-001.md) pair over USB, [UC-002](use_cases/UC-002.md) connect and join, [UC-003](use_cases/UC-003.md) mock controllers, [UC-004](use_cases/UC-004.md) identify a controller |
| Lobby and menu | [UC-010](use_cases/UC-010.md) ready up and start, [UC-011](use_cases/UC-011.md) select mode, [UC-014](use_cases/UC-014.md) force start, [UC-015](use_cases/UC-015.md) operator pad; Obsolete since #2819: [UC-012](use_cases/UC-012.md) admin settings, [UC-013](use_cases/UC-013.md) agent kill switch on the controller |
| Playing | [UC-020](use_cases/UC-020.md) FFA, [UC-021](use_cases/UC-021.md) teams, [UC-022](use_cases/UC-022.md) hidden roles, [UC-023](use_cases/UC-023.md) zombies, [UC-024](use_cases/UC-024.md) swapper, [UC-025](use_cases/UC-025.md) 1v1, [UC-026](use_cases/UC-026.md) non-stop, [UC-027](use_cases/UC-027.md) force end, [UC-030](use_cases/UC-030.md) death detection, [UC-031](use_cases/UC-031.md) audio |
| Observability | [UC-035](use_cases/UC-035.md) observe the system |
| Agent | [UC-040](use_cases/UC-040.md) decide an intervention, [UC-041](use_cases/UC-041.md) observe a game, [UC-042](use_cases/UC-042.md) retro and proposals, [UC-043](use_cases/UC-043.md) shadow experiments and promotion, [UC-044](use_cases/UC-044.md) switch backend live, [UC-045](use_cases/UC-045.md) kill switch, [UC-046](use_cases/UC-046.md) repeatable pattern-driven shadow games (#1258), [UC-047](use_cases/UC-047.md) calibrate the shadow players offline from real games (#2813) |
| Infrastructure | [UC-050](use_cases/UC-050.md) progressive rollout, [UC-051](use_cases/UC-051.md) automatic rollback, [UC-052](use_cases/UC-052.md) manual canary (all three retired by #2784, Obsolete) |
| Operations | [UC-060](use_cases/UC-060.md) operate the stage Pi (#2027), [UC-061](use_cases/UC-061.md) reach the stage Pi over its own hotspot (#2099); the host-OS detail is the ops spec [specs/stage-host.md](specs/stage-host.md) (#2785) |
| Talk | [UC-070](use_cases/UC-070.md) present the demo: goal, stage baseline, pre-flight, fallback; the beats are the [talk runbook](talk/two-standards-runbook.md) §3 (#2785) |

## 4. Exact contracts: technical specs

| Document | What it answers |
|---|---|
| [specs/services.md](specs/services.md) | Services, ports, every gRPC RPC, HTTP endpoints, dependencies |
| [specs/flags.md](specs/flags.md) | Every flag: type, variants, default, readers, writers, reload behaviour |
| [specs/telemetry.md](specs/telemetry.md) | Span names, attributes, metrics, game events, log lines others depend on |
| [specs/decide-contract.md](specs/decide-contract.md) | The decision backend contract: questions, validation, confidence, outcomes, fallbacks, the rules engine (§15) |
| [specs/text-backend.md](specs/text-backend.md) | The text backend of the post-game retro and the experiment proposer: key, budget, eligibility, stub |
| [specs/stage-host.md](specs/stage-host.md) | Ops spec of the stage Pi's host side: autostart and offline start, upgrade and rollback, status and ACT LED, first-time install, hotspot fallback, with an acceptance checklist (moved from UC-060 / UC-061, #2785) |
| [specs/generated/](specs/generated/) | Tables generated from the code by `make specs` (Python metric catalog, gRPC RPC tables, flag sets, `ci/` flag diffs; totals are not committed, `make specs-counts` prints them, #2152); never hand-edited, hand-written notes live in [specs/notes/](specs/notes/) |
| [specs-inventory.md](specs-inventory.md) | Frozen snapshot (2026-11-25, #2798): every older doc's status and the historic `D-*` discrepancy ledger; new drift is a `spec-drift` issue |

## 5. How to: guides and runbooks

| Document | Use it to |
|---|---|
| [CONTRIBUTING.md](CONTRIBUTING.md) | Set up, follow the spec-first workflow, pass CI |
| [DEVELOPMENT.md](DEVELOPMENT.md) | Build, run, test and debug; compose and image workflow |
| [hardware-setup-guide.md](hardware-setup-guide.md) (includes the 25-controller setup) | Set up a Pi 5 with many controllers |
| [UC-010](use_cases/UC-010.md), [UC-015](use_cases/UC-015.md) | Lobby button map (UC-010 BR-005) and operator pad keys (UC-015 BR-011, BR-016) |
| [CONTROLLER_CONNECTIVITY.md](CONTROLLER_CONNECTIVITY.md) | Troubleshoot Bluetooth |
| [AUDIO.md](AUDIO.md) | Audio hardware and ALSA setup |
| [observability-quickstart.md](observability-quickstart.md) | Performance tooling |
| [architecture/flag-service.md](architecture/flag-service.md) | Flag service: one gRPC sync source for flagd partitioned by flagSetId, `PUT /{flagSetId}/{flagName}` writes, mutable-flag registry, persisted admin settings, migration plan (epic #1407) |
| [architecture/stack.md](architecture/stack.md) | AIUP stack file: layers mapped to our repo skills (`/implement`, `/pytest-test`, `/go-test`, `/integration-test`, `/coverage-check`), markers, commands, mapping of the aiup-core 3.x commands (#2079) |
| [agent-act-runbook.md](agent-act-runbook.md) | Take the agent from inert to acting |
| [agent-shadow-realism-runbook.md](agent-shadow-realism-runbook.md) | Compare shadow games with real games (read-only) and run the shadow-to-real correlation study behind the validity bar (#1017) |
| [agent-dry-run-runbook.md](agent-dry-run-runbook.md) | Run the experiment loop as a dry run |
| [stowaway-dataset-runbook.md](stowaway-dataset-runbook.md) | Record a reference dataset on the case and replay it with `stowaway replay` (UC-107, #2582) |
| [agent-trace-viz.md](agent-trace-viz.md) | Show agent traces on stage |
| [talk/two-standards-runbook.md](talk/two-standards-runbook.md) | Run the "Two Standards Walk Into an Agent" talk (with `scripts/talk-preflight.sh`) |
| [talk/stage-test-checklist.md](talk/stage-test-checklist.md) | Hardware test checklist for the stage Pi on the real power bank (#1465) |
| [challenges/where-did-it-go.md](challenges/where-did-it-go.md) | Run the booth challenge "Where did it go?": set the moment shape, read the ground truth, record each backend's result (UC-100) |
| [challenges/who-saved-them.md](challenges/who-saved-them.md) | Run the booth challenge "Who saved them?": join an agent decision to its effect on a player by the intervention id, read the intervention ground truth, record each backend's result (UC-101) |
| [challenges/what-did-the-game-master-cost.md](challenges/what-did-the-game-master-cost.md) | Run the booth challenge "What did the game master cost?": the six spend questions, the token reference per game from the case's Jaeger (`scripts/genai_cost_reference.py`), the price table frozen on 2026-11-27, the result format (UC-105) |
| [challenges/what-is-happening.md](challenges/what-is-happening.md) | Run the booth challenge "What is happening?": seed the backends with a `stowaway` pattern game and a real match, run prompt set `v1` in each backend's assistant, check the five panels against the case's own stores (UC-104) |
| [challenges/how-deep-can-you-go.md](challenges/how-deep-can-you-go.md) | Run the booth challenge "How deep can you go?": switch on the per-sample spans, set the round's span target, judge each backend against the delivered span count after the game end (UC-103) |
| [challenges/can-you-see-the-swing.md](challenges/can-you-see-the-swing.md) | Run the booth challenge "Can you see the swing?": pick a death, read the player's 100 ms motion series in the case's VictoriaMetrics, record whether each backend keeps that density (UC-102) |
| [challenges/whose-clock-is-right.md](challenges/whose-clock-is-right.md) | Run the async challenge "Whose clock is right?": controllers with skewed clocks in a match trace, the correct reconstruction and how to judge each backend (UC-106 BR-010) |

Service READMEs (`services/*/README.md`) hold code-level detail; where they disagree with the specs, the
specs win and the difference is tracked as a `spec-drift` issue (#2798).

## 6. Why it is like this: research and design history

Kept for the reasoning; they do not describe the current system.

| Document | Topic |
|---|---|
| [research/722-intervention-surface.md](research/722-intervention-surface.md) | Intervention vocabulary |
| [research/774-shadow-games.md](research/774-shadow-games.md) | Shadow games |
| [research/844-post-game-retro.md](research/844-post-game-retro.md) | Post-game retro |
| [research/m7-4-testing-strategy.md](research/m7-4-testing-strategy.md) | Testing propose / validate / promote |

### Archive

Retired notes with no inbound references, moved out of `research/`; kept for history only.

| Document | Topic |
|---|---|
| [archive/739-prompt-capture.md](archive/739-prompt-capture.md) | In-game prompt capture spike (retired by #1234) |
| [archive/spike-survival-calibration-1125.md](archive/spike-survival-calibration-1125.md) | Fitness calibration (offline evidence) |
