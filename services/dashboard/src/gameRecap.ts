/**
 * Game recap data (UC-035 A9): the newest real game, read back from its one
 * trace. The agent's `agent.game.summary` span sits in the game's trace with the
 * coordinator's `player: <name>` spans (their warning, death, shield and victory
 * events), the music tempo changes, every `invoke_agent` decide with its tokens
 * and latency, every `agent.decision`, and the `agent.llm.retro` assessment.
 * Times are offsets from the game's start (`game.cycle`), in seconds.
 */
import { DECIDE_OPERATION } from "./agentDecide.js";
import { searchTraces, spanTags, tagBoolOrNull, tagNumber, tagString } from "./jaeger.js";
import type { JaegerSpan, JaegerTrace, JaegerTracesResponse } from "./jaeger.js";

export const SUMMARY_OPERATION = "agent.game.summary";
const RETRO_OPERATION = "agent.llm.retro";
/** Newest summary traces searched (filtered to real games, so one is enough). */
export const RECAP_SEARCH_DEPTH = 4;

export type LaneMarkKind = "warning" | "out" | "shield" | "winner" | "agent";

export interface LaneMark {
  /** Seconds since the game started. */
  at: number;
  kind: LaneMarkKind;
}

export interface PlayerLane {
  serial: string;
  name: string;
  /** "r,g,b" of the controller's colour, or "". */
  color: string;
  marks: LaneMark[];
  warnings: number;
  outAt: number | null;
  winner: boolean;
}

export interface RecapDecision {
  at: number;
  action: string;
  target: string;
  outcome: "applied" | "blocked" | "not applied";
  reason: string;
}

export interface GameRecap {
  traceId: string;
  gameId: string;
  mode: string;
  durationS: number;
  players: PlayerLane[];
  /** Decide calls: when, outcome ("noop", "act", …), latency ms. */
  decides: { at: number; outcome: string; latencyMs: number | null }[];
  decisions: RecapDecision[];
  tempo: { at: number; from: number; to: number }[];
  backend: string;
  tokensIn: number;
  tokensOut: number;
  goalProfile: string;
  goalAttainment: number | null;
  retro: { assessment: string; model: string; latencyMs: number | null } | null;
  spanCount: number;
}

const kindOf = (s: JaegerSpan): string => tagString(spanTags(s), "game.kind");

/** The trace of the newest real game summary in a search answer, or null. */
export function newestRealGame(body: JaegerTracesResponse): JaegerTrace | null {
  let best: { trace: JaegerTrace; t: number } | null = null;
  for (const trace of body.data ?? []) {
    for (const s of trace.spans) {
      if (s.operationName !== SUMMARY_OPERATION || kindOf(s) === "shadow") continue;
      if (best === null || s.startTime > best.t) best = { trace, t: s.startTime };
    }
  }
  return best?.trace ?? null;
}

function median(xs: number[]): number | null {
  if (xs.length === 0) return null;
  const s = [...xs].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
}

export function medianLatency(r: GameRecap): number | null {
  return median(r.decides.map((d) => d.latencyMs).filter((v): v is number => v !== null));
}

/** Fold one game's trace into the recap (pure). */
export function recapFrom(trace: JaegerTrace): GameRecap | null {
  const summary = trace.spans.find((s) => s.operationName === SUMMARY_OPERATION && kindOf(s) !== "shadow");
  if (!summary) return null;
  const st = spanTags(summary);
  const gameId = tagString(st, "game.id");
  const ofGame = (s: JaegerSpan): boolean => {
    const id = tagString(spanTags(s), "game.id");
    return id === "" || id === gameId;
  };
  const cycle = trace.spans.find((s) => s.operationName === "game.cycle");
  const t0 = cycle?.startTime ?? Math.min(...trace.spans.map((s) => s.startTime));
  const at = (us: number): number => Math.max(0, (us - t0) / 1e6);

  const players: PlayerLane[] = [];
  let mode = "";
  for (const s of trace.spans) {
    if (!s.operationName.startsWith("player: ") || !ofGame(s)) continue;
    const t = spanTags(s);
    mode = mode || tagString(t, "game.mode");
    const marks: LaneMark[] = [];
    let warnings = 0;
    let outAt: number | null = null;
    let winner = false;
    for (const log of s.logs ?? []) {
      const ev = String((log.fields ?? []).find((f) => f.key === "event")?.value ?? "");
      const when = at(log.timestamp);
      if (ev === "death_warning") {
        warnings++;
        marks.push({ at: when, kind: "warning" });
      } else if (ev === "player_death") {
        outAt = outAt ?? when;
        marks.push({ at: when, kind: "out" });
      } else if (ev === "shield_energy_granted") marks.push({ at: when, kind: "shield" });
      else if (ev === "intervention") marks.push({ at: when, kind: "agent" });
      else if (ev === "victory") {
        winner = true;
        marks.push({ at: when, kind: "winner" });
      }
    }
    const color = tagString(t, "player.color").replace(/[()\s]/g, "");
    players.push({ serial: tagString(t, "player.serial"), name: s.operationName.slice(8), color, marks, warnings, outAt, winner });
  }
  // Winner first, then by how long they lasted.
  players.sort((a, b) => Number(b.winner) - Number(a.winner) || (b.outAt ?? Infinity) - (a.outAt ?? Infinity) || a.name.localeCompare(b.name));

  const decides = trace.spans
    .filter((s) => s.operationName === DECIDE_OPERATION && ofGame(s))
    .map((s) => {
      const t = spanTags(s);
      return { at: at(s.startTime), outcome: tagString(t, "decide.outcome") || "?", latencyMs: tagNumber(t, "decide.latency_ms") ?? s.duration / 1000 };
    })
    .sort((a, b) => a.at - b.at);
  let tokensIn = 0;
  let tokensOut = 0;
  for (const s of trace.spans) {
    if (s.operationName !== DECIDE_OPERATION || !ofGame(s)) continue;
    const t = spanTags(s);
    tokensIn += tagNumber(t, "gen_ai.usage.input_tokens") ?? 0;
    tokensOut += tagNumber(t, "gen_ai.usage.output_tokens") ?? 0;
  }

  const decisions: RecapDecision[] = trace.spans
    .filter((s) => s.operationName === "agent.decision" && ofGame(s))
    .map((s) => {
      const t = spanTags(s);
      const blocked = tagBoolOrNull(t, "decision.blocked") === true;
      const applied = tagBoolOrNull(t, "decision.applied");
      return {
        at: at(s.startTime),
        action: tagString(t, "decision.action"),
        target: tagString(t, "player.name"),
        outcome: blocked ? "blocked" : applied === false ? "not applied" : "applied",
        reason: tagString(t, "decision.reason"),
      } satisfies RecapDecision;
    })
    .filter((d) => d.action !== "" && d.action !== "noop")
    .sort((a, b) => a.at - b.at);

  const tempo = trace.spans
    .filter((s) => s.operationName === "game.music.tempo_change")
    .map((s) => {
      const t = spanTags(s);
      return { at: at(s.startTime), from: tagNumber(t, "old_tempo") ?? 1, to: tagNumber(t, "new_tempo") ?? 1 };
    })
    .sort((a, b) => a.at - b.at);

  const retroSpan = trace.spans.find((s) => s.operationName === RETRO_OPERATION && ofGame(s));
  const rt = retroSpan ? spanTags(retroSpan) : null;
  const duration =
    (rt ? tagNumber(rt, "game.duration_seconds") : null) ?? (cycle ? cycle.duration / 1e6 : Math.max(0, ...players.flatMap((p) => p.marks.map((m) => m.at))));

  return {
    traceId: trace.traceID,
    gameId,
    mode,
    durationS: duration,
    players,
    decides,
    decisions,
    tempo,
    backend: tagString(st, "summary.decide.backend"),
    tokensIn,
    tokensOut,
    goalProfile: tagString(st, "summary.goal.profile"),
    goalAttainment: tagNumber(st, "summary.goal.attainment"),
    retro:
      rt === null
        ? null
        : {
            assessment: tagString(rt, "llm.retro.session_assessment"),
            model: tagString(rt, "inference.used"),
            latencyMs: tagNumber(rt, "llm.retro.latency_ms"),
          },
    spanCount: trace.spans.length,
  };
}

/** A recap read: `ok` false when Jaeger cannot be read (UC-035 A9 step 5). */
export interface RecapRead {
  recap: GameRecap | null;
  ok: boolean;
}

/** The summary span's tag of a real game (the agent writes "real" or "shadow"). */
export const REAL_GAME_TAGS: Record<string, string> = { "game.kind": "real" };

/**
 * Read the newest real game's recap. The search filters on `game.kind=real`, so
 * newer shadow-game summaries cannot push the real game out of the search depth;
 * when that finds none, an unfiltered search covers a summary without a kind.
 */
export async function readRecap(signal?: AbortSignal, search: typeof searchTraces = searchTraces): Promise<RecapRead> {
  try {
    const spec = { operation: SUMMARY_OPERATION, limit: RECAP_SEARCH_DEPTH, startMs: null };
    let trace = newestRealGame(await search({ ...spec, tags: REAL_GAME_TAGS }, signal));
    if (trace === null) trace = newestRealGame(await search(spec, signal));
    return { recap: trace ? recapFrom(trace) : null, ok: true };
  } catch {
    return { recap: null, ok: false };
  }
}
