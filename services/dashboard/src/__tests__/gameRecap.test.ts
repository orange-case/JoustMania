/**
 * UC-035 A9: the newest game, read back from its trace.
 */
import { describe, expect, it } from "vitest";
import { RECAP_SEARCH_DEPTH, REAL_GAME_TAGS, medianLatency, newestRealGame, readRecap, recapFrom } from "../gameRecap.js";
import { isGameView, renderRecap } from "../gameRecapView.js";
import { JaegerUnavailableError } from "../jaeger.js";
import type { JaegerSpan, JaegerTrace, SearchSpec } from "../jaeger.js";

const T0 = 1_000_000_000; // µs
const s = (sec: number): number => T0 + sec * 1e6;

let n = 0;
function span(name: string, startSec: number, tags: Record<string, unknown>, logs: [string, number][] = [], durSec = 0): JaegerSpan {
  n++;
  return {
    traceID: "tr1",
    spanID: `s${n}`,
    operationName: name,
    startTime: s(startSec),
    duration: durSec * 1e6,
    tags: Object.entries(tags).map(([key, value]) => ({ key, value })),
    logs: logs.map(([event, sec]) => ({ timestamp: s(sec), fields: [{ key: "event", value: event }] })),
  };
}

const G = { "game.id": "g1", "game.kind": "real" };

function game(kind = "real"): JaegerTrace {
  return {
    traceID: "tr1",
    spans: [
      span("game.cycle", 0, { "game.id": "g1" }, [], 17),
      span("player: Ana", 0, { ...G, "game.mode": "FFA", "player.serial": "S1", "player.color": "(0, 51, 255)" }, [
        ["death_warning", 2],
        ["shield_energy_granted", 7.5],
        ["victory", 16],
      ]),
      span("player: Jev", 0, { ...G, "player.serial": "S2" }, [
        ["death_warning", 3],
        ["death_warning", 4],
        ["player_death", 5.9],
      ]),
      span("invoke_agent joustmania-agent", 3, { ...G, "decide.outcome": "noop", "decide.latency_ms": "300", "gen_ai.usage.input_tokens": "1900", "gen_ai.usage.output_tokens": "100" }),
      span("invoke_agent joustmania-agent", 6, { ...G, "decide.outcome": "act", "decide.latency_ms": "400", "gen_ai.usage.input_tokens": "1900", "gen_ai.usage.output_tokens": "110" }),
      span("invoke_agent joustmania-agent", 9, { ...G, "decide.outcome": "act", "decide.latency_ms": "500" }),
      span("agent.decision", 7.4, { ...G, "decision.action": "grant_shield", "decision.applied": true, "decision.blocked": false, "player.name": "Ana", "decision.reason": "jev: grant_shield p=0.89" }),
      span("agent.decision", 9.1, { ...G, "decision.action": "grant_shield", "decision.blocked": true, "player.name": "Ana" }),
      span("game.music.tempo_change", 14, { old_tempo: 1, new_tempo: 1.3 }),
      span("agent.game.summary", 17.1, { "game.id": "g1", "game.kind": kind, "summary.decide.backend": "jev", "summary.goal.profile": "balanced_contest", "summary.goal.attainment": 0.57 }),
      span("agent.llm.retro", 18, { ...G, "game.duration_seconds": 17.2, "llm.retro.session_assessment": "The brief was <b>served</b>.", "inference.used": "claude", "llm.retro.latency_ms": "7473" }),
    ],
  };
}

describe("UC-035/A9: the game recap from one trace", () => {
  it("UC-035/A9 step 2 picks the newest summary of a game that is not a shadow game", () => {
    const shadow = { ...game("shadow"), traceID: "tr2" };
    expect(newestRealGame({ data: [game(), shadow] })?.traceID).toBe("tr1");
    expect(newestRealGame({ data: [shadow] })).toBeNull();
  });

  it("UC-035/A9 step 3 lanes: per player warnings, shield, out and winner; the winner first", () => {
    const r = recapFrom(game());
    expect(r).not.toBeNull();
    if (!r) return;
    expect(r.players.map((p) => p.name)).toEqual(["Ana", "Jev"]);
    expect(r.players[0]).toMatchObject({ winner: true, warnings: 1, outAt: null, color: "0,51,255" });
    expect(r.players[1]).toMatchObject({ winner: false, warnings: 2, outAt: 5.9 });
    expect(r.durationS).toBe(17.2);
    expect(r.mode).toBe("FFA");
    expect(r.tempo).toEqual([{ at: 14, from: 1, to: 1.3 }]);
  });

  it("UC-035/A9 step 4 numbers: decides, decisions, latency, tokens, goal, retro", () => {
    const r = recapFrom(game());
    if (!r) throw new Error("no recap");
    expect(r.decides).toHaveLength(3);
    expect(r.decisions.map((d) => d.outcome)).toEqual(["applied", "blocked"]);
    expect(medianLatency(r)).toBe(400);
    expect([r.tokensIn, r.tokensOut]).toEqual([3800, 210]);
    expect(r.goalAttainment).toBe(0.57);
    expect(r.retro).toMatchObject({ model: "claude", latencyMs: 7473 });
  });

  it("UC-035/A9 renders the lanes, the numbers and the retro, escaped", () => {
    const markup = renderRecap(recapFrom(game()), true).value;
    expect(markup).toContain("The game, from its trace");
    expect(markup).toContain('class="gr-warn"');
    expect(markup).toContain("🏆");
    expect(markup).toContain("1.0→1.3×");
    expect(markup).toContain("57 %");
    expect(markup).toContain("400 ms");
    expect(markup).toContain("&lt;b&gt;served&lt;/b&gt;");
    expect(markup).not.toContain("<b>served</b>");
    expect(markup).toContain("/jaeger/trace/tr1");
  });

  it("UC-035/A9 step 5 says why instead of drawing nothing", () => {
    expect(renderRecap(null, true).value).toContain("No finished game yet");
    expect(renderRecap(null, false).value).toContain("Jaeger cannot be read");
    const noRetro = { ...game(), spans: game().spans.filter((x) => x.operationName !== "agent.llm.retro") };
    expect(renderRecap(recapFrom(noRetro), true).value).toContain("still thinking");
  });

  it("UC-035/A9 step 5 a Jaeger outage reads as one, not as no game", async () => {
    const down = async (): Promise<never> => {
      throw new JaegerUnavailableError("Jaeger unreachable");
    };
    const r = await readRecap(undefined, down);
    expect(r).toEqual({ recap: null, ok: false });
    expect(renderRecap(r.recap, r.ok).value).toContain("Jaeger cannot be read");
    const empty = await readRecap(undefined, async () => ({ data: [] }));
    expect(empty).toEqual({ recap: null, ok: true });
  });

  it("UC-035/A9 step 2 newer shadow-game summaries do not hide the real game", async () => {
    // Jaeger's search: filter on the tags, then the newest `limit` traces.
    const real = game();
    const shadows = [1, 2, 3, 4, 5].map((i) => {
      const t = game("shadow");
      return { traceID: `sh${i}`, spans: t.spans.map((x) => ({ ...x, traceID: `sh${i}`, startTime: x.startTime + i * 60e6 })) };
    });
    const all = [real, ...shadows];
    const summaryOf = (t: JaegerTrace): JaegerSpan => t.spans.find((x) => x.operationName === "agent.game.summary") as JaegerSpan;
    const search = async (spec: SearchSpec) => {
      const match = all.filter((t) =>
        Object.entries(spec.tags ?? {}).every(([k, v]) => (summaryOf(t).tags ?? []).some((tag) => tag.key === k && tag.value === v)),
      );
      match.sort((a, b) => summaryOf(b).startTime - summaryOf(a).startTime);
      return { data: match.slice(0, spec.limit) };
    };
    expect(shadows.length).toBeGreaterThan(RECAP_SEARCH_DEPTH);
    const r = await readRecap(undefined, search);
    expect(r.ok).toBe(true);
    expect(r.recap?.traceId).toBe("tr1");
  });

  it("UC-035/A9 step 2 a summary without game.kind is found by the unfiltered search", async () => {
    const noKind: JaegerTrace = {
      ...game(),
      spans: game().spans.map((x) =>
        x.operationName === "agent.game.summary" ? { ...x, tags: (x.tags ?? []).filter((tag) => tag.key !== "game.kind") } : x,
      ),
    };
    const specs: SearchSpec[] = [];
    const search = async (spec: SearchSpec) => {
      specs.push(spec);
      return { data: spec.tags ? [] : [noKind] };
    };
    const r = await readRecap(undefined, search);
    expect(specs.map((s) => s.tags)).toEqual([REAL_GAME_TAGS, undefined]);
    expect(r.ok).toBe(true);
    expect(r.recap?.traceId).toBe("tr1");
  });

  it("the view switch", () => {
    expect(isGameView("?view=game&theme=dark")).toBe(true);
    expect(isGameView("?view=stage")).toBe(false);
  });
});
