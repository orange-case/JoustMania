/**
 * Stage view data (UC-035 A8, BR-017, #2721): what the talk shows full screen.
 *
 * Only OpenTelemetry data from the stack's own stores, read through envoy:
 * VictoriaMetrics for the acceleration, thresholds and alive state, Jaeger for
 * the agent's decisions. Every query is relative to the server's own now (range
 * selectors and subqueries, the v3 search bounds of jaeger.ts), never a browser
 * clock time: the stage Pi may run without NTP. All times below are epoch ms in
 * the Pi's clock.
 */
import { BASE_URL } from "./baseUrl.js";
import { searchTraces } from "./jaeger.js";
import type { JaegerTracesResponse } from "./jaeger.js";
import { DECIDE_OPERATION, parseDecideTraces } from "./agentDecide.js";

/** Seconds of history the stage view shows (`&window=` overrides, within the bounds below). */
export const STAGE_WINDOW_S = 30;
export const STAGE_WINDOW_MIN_S = 10;
export const STAGE_WINDOW_MAX_S = 180;

/** The window from `&window=<s>`, clamped; the default when absent or unreadable. */
export function windowFrom(search: string): number {
  const raw = Number(new URLSearchParams(search).get("window"));
  if (!Number.isFinite(raw) || raw <= 0) return STAGE_WINDOW_S;
  return Math.min(STAGE_WINDOW_MAX_S, Math.max(STAGE_WINDOW_MIN_S, Math.round(raw)));
}
/** Seconds a recording keeps. */
export const RECORD_WINDOW_S = 180;
/** Newest decide traces searched per poll (one per game, the live one first). */
export const STAGE_DECIDE_TRACES = 2;

export interface Pt {
  /** Epoch ms, Pi clock. */
  t: number;
  v: number;
}

export interface PlayerSeries {
  serial: string;
  name: string;
  points: Pt[];
}

export interface StageOut {
  serial: string;
  t: number;
  /** When the player is alive again in a newer game; absent while still out. */
  until?: number;
  /**
   * The player went out before the window (or the slice) starts: `t` is the
   * first sample there. Their line stays stopped, but no "out" marker or feed
   * item is drawn for it.
   */
  before?: true;
}

export interface StageDecision {
  t: number;
  action: string;
  /** "" for a session-wide action (tempo, pacing, a cue for everyone). */
  targetSerial: string;
  targetName: string;
  rationale: string;
  backend: string;
  confidence: number | null;
}

/** Something that happened to one player: a warning rumble, or their shield came on. */
export interface StageEvent {
  serial: string;
  t: number;
  kind: "warning" | "shield";
}

/** Everything one frame needs; also the recording format (`&record`, `&replay=`). */
export interface StageSnapshot {
  version: 1;
  players: PlayerSeries[];
  warning: Pt[];
  death: Pt[];
  outs: StageOut[];
  decisions: StageDecision[];
  /** Absent in older recordings. */
  events?: StageEvent[];
  /** Music tempo of the newest game; absent in older recordings. */
  tempo?: Pt[];
}

export function emptySnapshot(): StageSnapshot {
  return { version: 1, players: [], warning: [], death: [], outs: [], decisions: [], events: [], tempo: [] };
}

// --- queries ---------------------------------------------------------------

/** Names of the connected real controllers (mocks, incl. the shadow bots, left out). */
export const NAMES_QUERY =
  'topk by (serial) (1, controller_info unless on(serial) controller_backend_info{backend="mock"})';

export const accelQuery = (windowS: number): string => `controller_accel_magnitude[${windowS}s]`;
// Raw samples, one series per game: a max() across games lets a game that just
// ended (still inside the lookback) hide the new game's line. lineFrom keeps the
// newest game.
export const warningQuery = (windowS: number): string =>
  `game_effective_warning_threshold{game_kind=~"real|primary"}[${windowS}s]`;
export const deathQuery = (windowS: number): string =>
  `game_effective_death_threshold{game_kind=~"real|primary"}[${windowS}s]`;
// game_player_alive has no game_kind label (serial, game_id only); one series per
// (game, serial). Shadow bots are mock serials, which no player line matches.
export const aliveQuery = (windowS: number): string => `game_player_alive[${windowS}s]`;
// Per serial and mode, cumulative over the coordinator's life: an increase is a warning.
export const warningsQuery = (windowS: number): string => `game_player_warnings_total[${windowS}s]`;
export const shieldQuery = (windowS: number): string => `game_player_shield_active[${windowS}s]`;
export const tempoQuery = (windowS: number): string => `game_music_tempo{game_kind=~"real|primary"}[${windowS}s]`;

/** A Prometheus API answer: an instant vector or a matrix (range selector, subquery). */
export interface PromAnswer {
  status: string;
  data?: {
    resultType: string;
    result: { metric: Record<string, string>; value?: [number, string]; values?: [number, string][] }[];
  };
}

/** One instant query against VictoriaMetrics; null when it cannot be read. */
export async function promQuery(query: string, signal?: AbortSignal): Promise<PromAnswer | null> {
  try {
    const params = new URLSearchParams({ query, nocache: "1" });
    const response = await fetch(`${BASE_URL}/victoria-metrics/api/v1/query?${params.toString()}`, {
      headers: { Accept: "application/json" },
      signal,
    });
    if (!response.ok) return null;
    const body = (await response.json()) as PromAnswer;
    return body.status === "success" ? body : null;
  } catch {
    return null;
  }
}

// --- folds (pure) ----------------------------------------------------------

/** serial → player name, from the names query. */
export function namesFrom(answer: PromAnswer | null): Map<string, string> {
  const names = new Map<string, string>();
  for (const r of answer?.data?.result ?? []) {
    const serial = r.metric.serial;
    if (serial) names.set(serial, r.metric.name || serial);
  }
  return names;
}

function pointsOf(values: [number, string][] | undefined): Pt[] {
  const out: Pt[] = [];
  for (const [ts, raw] of values ?? []) {
    const v = Number(raw);
    if (Number.isFinite(v)) out.push({ t: Math.round(ts * 1000), v });
  }
  return out;
}

/** One series per named controller; a serial without a name (a mock) is left out. */
export function playersFrom(answer: PromAnswer | null, names: Map<string, string>): PlayerSeries[] {
  const bySerial = new Map<string, PlayerSeries>();
  for (const r of answer?.data?.result ?? []) {
    const serial = r.metric.serial;
    const name = serial ? names.get(serial) : undefined;
    if (!serial || name === undefined) continue;
    const points = pointsOf(r.values);
    const prev = bySerial.get(serial);
    // A process restart starts a new series for the same serial: merge them.
    if (prev) prev.points = [...prev.points, ...points].sort((a, b) => a.t - b.t);
    else bySerial.set(serial, { serial, name, points });
  }
  return [...bySerial.values()].sort((a, b) => a.name.localeCompare(b.name) || a.serial.localeCompare(b.serial));
}

/** One line from per-game series: from its first sample on, a newer game replaces the older. */
export function lineFrom(answer: PromAnswer | null): Pt[] {
  const series = (answer?.data?.result ?? [])
    .map((r) => pointsOf(r.values))
    .filter((pts) => pts.length > 0)
    .sort((a, b) => a[0].t - b[0].t);
  let line: Pt[] = [];
  for (const pts of series) line = [...line.filter((p) => p.t < pts[0].t), ...pts];
  return line;
}

/**
 * The moments a player went out: their alive state turned from 1 to 0 in one
 * game's series, and when a newer game has them alive again. A series whose
 * first sample in the window is already 0 went out earlier: out from that
 * sample, flagged `before`.
 */
export function outsFrom(answer: PromAnswer | null): StageOut[] {
  const outs: StageOut[] = [];
  const alive = new Map<string, number[]>();
  for (const r of answer?.data?.result ?? []) {
    const serial = r.metric.serial;
    if (!serial) continue;
    const pts = pointsOf(r.values);
    const times = alive.get(serial) ?? [];
    for (const p of pts) if (p.v >= 1) times.push(p.t);
    alive.set(serial, times);
    if (pts.length > 0 && pts[0].v < 1) outs.push({ serial, t: pts[0].t, before: true });
    for (let i = 1; i < pts.length; i++) {
      if (pts[i - 1].v >= 1 && pts[i].v < 1) outs.push({ serial, t: pts[i].t });
    }
  }
  for (const o of outs) {
    const back = (alive.get(o.serial) ?? []).filter((t) => t > o.t);
    if (back.length > 0) o.until = Math.min(...back);
  }
  return outs.sort((a, b) => a.t - b.t);
}

/** Warnings (a counter step up) and shields coming on (0 to 1), oldest first. */
export function eventsFrom(warnings: PromAnswer | null, shields: PromAnswer | null): StageEvent[] {
  const out: StageEvent[] = [];
  const steps = (answer: PromAnswer | null, kind: StageEvent["kind"], up: (a: number, b: number) => boolean): void => {
    for (const r of answer?.data?.result ?? []) {
      const serial = r.metric.serial;
      if (!serial) continue;
      const pts = pointsOf(r.values);
      for (let i = 1; i < pts.length; i++) if (up(pts[i - 1].v, pts[i].v)) out.push({ serial, t: pts[i].t, kind });
    }
  };
  steps(warnings, "warning", (a, b) => b > a);
  steps(shields, "shield", (a, b) => a < 1 && b >= 1);
  return out.sort((a, b) => a.t - b.t);
}

/**
 * The applied decisions of real games, oldest first: every agent.decision span
 * that was written (not blocked, not left unapplied), with the decide's
 * rationale (else the decision's own reason), backend and confidence.
 */
export function decisionsFrom(body: JaegerTracesResponse): StageDecision[] {
  const out: StageDecision[] = [];
  for (const row of parseDecideTraces(body).rows) {
    if (row.gameKind === "shadow") continue;
    for (const d of row.decisions) {
      if (d.blocked || d.applied === false || !d.action || d.action === "noop") continue;
      out.push({
        t: d.tsMs,
        action: d.action,
        targetSerial: d.targetSerial,
        targetName: d.targetName,
        rationale: (row.rationale || d.reason || "").trim(),
        backend: row.backend,
        confidence: row.confidence,
      });
    }
  }
  return out.sort((a, b) => a.t - b.t);
}

/** The newest sample time of the snapshot (the right edge of the chart), or null. */
export function newestTime(s: StageSnapshot): number | null {
  let newest: number | null = null;
  for (const p of s.players) {
    const last = p.points[p.points.length - 1];
    if (last && (newest === null || last.t > newest)) newest = last.t;
  }
  return newest;
}

/**
 * The part of a snapshot inside [from, to]. An out before `from` whose player is
 * not yet alive again at `from` stays, flagged `before`, so the line stays stopped.
 */
export function sliceSnapshot(s: StageSnapshot, from: number, to: number): StageSnapshot {
  const inside = (t: number): boolean => t >= from && t <= to;
  return {
    version: 1,
    players: s.players.map((p) => ({ ...p, points: p.points.filter((q) => inside(q.t)) })),
    warning: s.warning.filter((q) => inside(q.t)),
    death: s.death.filter((q) => inside(q.t)),
    outs: s.outs.flatMap((o): StageOut[] => {
      if (inside(o.t)) return [o];
      if (o.t < from && (o.until === undefined || o.until > from)) return [{ ...o, before: true }];
      return [];
    }),
    decisions: s.decisions.filter((d) => inside(d.t)),
    events: (s.events ?? []).filter((e) => inside(e.t)),
    tempo: (s.tempo ?? []).filter((q) => inside(q.t)),
  };
}

/** Time span covered by a recording: [first, last] sample, or null when empty. */
export function snapshotRange(s: StageSnapshot): [number, number] | null {
  let lo = Infinity;
  let hi = -Infinity;
  for (const p of s.players) {
    for (const q of p.points) {
      if (q.t < lo) lo = q.t;
      if (q.t > hi) hi = q.t;
    }
  }
  return lo <= hi ? [lo, hi] : null;
}

/**
 * Replay clock: the virtual "now" of a recording `elapsedMs` after the replay
 * started, at real speed, looping. It starts one window into the recording so
 * the first frame is full.
 */
export function replayNow(range: [number, number], elapsedMs: number, windowMs: number): number {
  const [lo, hi] = range;
  const start = Math.min(lo + windowMs, hi);
  const span = hi - start;
  if (span <= 0) return hi;
  // Each loop holds the last frame for REPLAY_PAUSE_MS before starting again.
  const e = Math.max(0, elapsedMs) % (span + REPLAY_PAUSE_MS);
  return start + Math.min(e, span);
}

/** How long a replay holds its last frame before it loops. */
export const REPLAY_PAUSE_MS = 2000;

/** Is a value a usable recording? (A replay URL can point anywhere.) */
export function isSnapshot(x: unknown): x is StageSnapshot {
  const s = x as StageSnapshot;
  return (
    !!s &&
    s.version === 1 &&
    Array.isArray(s.players) &&
    Array.isArray(s.warning) &&
    Array.isArray(s.death) &&
    Array.isArray(s.outs) &&
    Array.isArray(s.decisions)
  );
}

// --- live reads ------------------------------------------------------------

export interface MetricsRead {
  players: PlayerSeries[];
  warning: Pt[];
  death: Pt[];
  outs: StageOut[];
  events: StageEvent[];
  tempo: Pt[];
  /** False when the acceleration could not be read. */
  ok: boolean;
}

/** Read the metric half of a snapshot over the last `windowS` seconds. */
export async function readMetrics(windowS: number, signal?: AbortSignal): Promise<MetricsRead> {
  const [names, accel, warn, death, alive, warnings, shields, tempo] = await Promise.all([
    promQuery(NAMES_QUERY, signal),
    promQuery(accelQuery(windowS), signal),
    promQuery(warningQuery(windowS), signal),
    promQuery(deathQuery(windowS), signal),
    promQuery(aliveQuery(windowS), signal),
    promQuery(warningsQuery(windowS), signal),
    promQuery(shieldQuery(windowS), signal),
    promQuery(tempoQuery(windowS), signal),
  ]);
  return {
    players: playersFrom(accel, namesFrom(names)),
    warning: lineFrom(warn),
    death: lineFrom(death),
    outs: outsFrom(alive),
    events: eventsFrom(warnings, shields),
    tempo: lineFrom(tempo),
    ok: accel !== null && names !== null,
  };
}

/** Read the agent's applied decisions; null when Jaeger cannot be read. */
export async function readDecisions(signal?: AbortSignal): Promise<StageDecision[] | null> {
  try {
    const body = await searchTraces({ operation: DECIDE_OPERATION, limit: STAGE_DECIDE_TRACES, startMs: null }, signal);
    return decisionsFrom(body);
  } catch {
    return null;
  }
}
