# Runbook: record and replay a stowaway reference dataset

> Runbook for [UC-107](use_cases/UC-107.md) (FR-290, #2582). The format is UC-107 BR-001, the rewrite on replay
> BR-002 and BR-003; the telemetry is [telemetry.md §3.5](specs/telemetry.md#35-stowaway).

A reference dataset is what the case's collector received during 2 to 3 matches: every OTLP request of the three
signals, one JSON line each, plus `manifest.json`. `stowaway replay` sends it to the same collector again, shifted
to now and marked `orangecase.synthetic=true`, so every backend behind the gateway gets the same canonical input
and the agent gets none of it.

## Record (on the case)

1. Pick a name: lower-case letters, digits, `.`, `_`, `-` (e.g. `gm-01`). A name that exists in the volume is
   refused.
2. Set the flags the recording should show (the reference matches: the agent acting with the Jev backend,
   interventions on, decision content captured) and note their values for the manifest.
3. Start the stack with the record overlay instead of the gateway overlay (the two both replace the collector's
   command):

   ```bash
   export STOWAWAY_RECORD_DATASET=gm-01
   export STOWAWAY_RECORD_BACKEND=jev
   export STOWAWAY_RECORD_MODEL=<model of the agent's decisions>
   export STOWAWAY_RECORD_FLAGS="<flag>=<value>,<flag>=<value>"
   export STOWAWAY_RECORD_NOTE="pattern game (quick_cascade) and one real-controller match"
   docker compose -f docker-compose.yml -f docker-compose.record.yml up -d
   ```

   `docker compose ... logs stowaway-record` shows `recording gm-01 on 0.0.0.0:4318`.
4. Play the matches: a pattern game (`stowaway.mode` = `players`, or UC-046) and one match with real controllers.
   Leave `stowaway.challenge` at `none` unless the synthetic load belongs in the dataset.
5. Stop the recorder. On SIGTERM it writes `manifest.json` and renames `gm-01.partial/` to `gm-01/`:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.record.yml stop stowaway-record
   ```

6. Bring the collector back without the overlay (with the gateway overlay if it was on), so nothing is sent to the
   stopped recorder:

   ```bash
   docker compose -f docker-compose.yml up -d otel-collector
   ```

7. Copy the dataset out of the volume and check it:

   ```bash
   docker cp joustmania-stowaway-record:/var/lib/stowaway/datasets/gm-01 ./gm-01
   ```

   - `manifest.json`: `matches` lists every match with its `game_id`, the game root's `trace_id` and `kind`
     (`real`, or `shadow` for a pattern game); fill in a missing `kind`, the `flags` and the `agent` by hand if
     the environment did not carry them. `schema_version` is the benchmark schema of the recording.
   - The captured prompts and answers contain no secret (C-016): `grep -iE 'token|secret|api[_-]?key|bearer' gm-01/*.jsonl`
     finds nothing that is a value. Controllers are not persons (C-009).
   - Size: the files are plain JSON; `gzip` them for a release asset.

## Replay (on the case)

The `stowaway` service's guardrails apply: its profile, caps and core, `stowaway.enabled` on (the kill switch stops
a replay within one second), and no real match (a replay refuses to start, and stops, while the primary game is
starting or running).

1. Put the dataset where the service reads it: in the volume (the record overlay mounts it and sets
   `STOWAWAY_DATASET_DIR`), or in `services/stowaway/datasets/` of the image.
2. Turn `stowaway.enabled` on.
3. Replay, at the recorded pace (a 5 min recording takes 5 min):

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.record.yml --profile stowaway run --rm --no-deps stowaway replay --dataset gm-01
   ```

   `--pace burst` sends it at once instead, ending now. The last log line names the run id and what was sent;
   exit codes: 0 done, 2 invalid dataset, 3 kill switch, 4 real match, 5 the collector refused a request.
4. Check: the vendors behind the gateway show the matches with `game.id` = `<game_id>-<run id>` and the resource
   attribute `stowaway.replay.run` = the run id; Jaeger shows them only with `ORANGECASE_SYNTHETIC_IN_CASE=true`;
   the agent's dashboard shows no new game.

Each run has new trace, span and match ids, so a dataset can be replayed again without colliding with an earlier
replay or the original matches.

## Off the case

`stowaway replay --dataset <name> --dataset-dir <dir> --endpoint http://localhost:4318 --no-flagd` sends to any
OTLP/HTTP receiver; `--no-flagd` skips the kill switch flag and the match check (only with `--endpoint`).
