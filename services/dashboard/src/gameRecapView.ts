/**
 * Game recap view (UC-035 A9): `/?view=game` shows the newest real game as its
 * trace tells it, for the slide after the demo. One lane per player (rumble
 * warnings, shield, out, winner), a lane for the agent's decides and decisions,
 * the music tempo changes, a few numbers from the trace and the retro's
 * assessment. It re-reads every few seconds, so the retro appears when it lands.
 */
import { jaegerTraceUrl } from "./agent.js";
import { medianLatency, readRecap } from "./gameRecap.js";
import type { GameRecap, LaneMarkKind, PlayerLane } from "./gameRecap.js";
import { html, setHtml } from "./html.js";
import type { SafeHtml } from "./html.js";
import { applyTheme } from "./theme.js";
import { actionIcon, actionLabel } from "./stageView.js";

export const RECAP_POLL_MS = 3000;

const W = 1600;
const NAME_W = 230;
const LANE_H = 64;
const AXIS_H = 34;

export function isGameView(search: string): boolean {
  return new URLSearchParams(search).get("view") === "game";
}

function clip(text: string, max: number): string {
  return text.length <= max ? text : `${text.slice(0, max - 1).trimEnd()}…`;
}

function seconds(s: number): string {
  return s < 10 ? `${s.toFixed(1)} s` : `${Math.round(s)} s`;
}

function tokens(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

const MARK_ICON: Record<LaneMarkKind, string> = { warning: "", out: "✕", shield: "🛡️", winner: "🏆", agent: "" };

/** The recap as markup (pure). */
export function renderRecap(r: GameRecap | null, jaegerOk: boolean): SafeHtml {
  if (r === null) {
    return html`<div class="gr-empty">${jaegerOk ? "No finished game yet. Play one, then come back." : "Jaeger cannot be read."}</div>`;
  }
  const span = Math.max(r.durationS, 1);
  const plotW = W - NAME_W - 40;
  const x = (at: number): number => NAME_W + (Math.min(at, span) / span) * plotW;
  const lanes = r.players.length + 2; // players, agent, music
  const H = AXIS_H + lanes * LANE_H;
  const laneY = (i: number): number => AXIS_H + i * LANE_H + LANE_H / 2;

  const ticks: SafeHtml[] = [];
  const step = span > 60 ? 15 : span > 20 ? 5 : 2;
  for (let s = 0; s <= span; s += step) {
    ticks.push(html`<line class="gr-grid" x1="${x(s)}" x2="${x(s)}" y1="${AXIS_H - 6}" y2="${H}" /><text class="gr-tick" x="${x(s)}" y="${AXIS_H - 12}" text-anchor="middle">${s} s</text>`);
  }

  const playerLane = (p: PlayerLane, i: number): SafeHtml => {
    const y = laneY(i);
    const end = p.outAt ?? span;
    const color = p.color ? `rgb(${p.color})` : "var(--text-secondary)";
    const marks = p.marks.map((m) => {
      if (m.kind === "warning") return html`<circle class="gr-warn" cx="${x(m.at)}" cy="${y}" r="7" />`;
      if (m.kind === "agent") return html``;
      return html`<text class="gr-mark gr-mark-${m.kind}" x="${x(m.at)}" y="${y + 10}" text-anchor="middle">${MARK_ICON[m.kind]}</text>`;
    });
    return html`<text class="gr-name${p.outAt !== null && !p.winner ? " gr-name-out" : ""}" x="${NAME_W - 16}" y="${y + 8}" text-anchor="end">${clip(p.name, 16)}</text>
<line class="gr-life" x1="${x(0)}" x2="${x(end)}" y1="${y}" y2="${y}" stroke="${color}" />${marks}`;
  };

  const agentY = laneY(r.players.length);
  const agentLane = html`<text class="gr-name" x="${NAME_W - 16}" y="${agentY + 8}" text-anchor="end">🤖 agent</text>
<line class="gr-lane" x1="${x(0)}" x2="${x(span)}" y1="${agentY}" y2="${agentY}" />${r.decides.map(
    (d) => html`<line class="gr-decide" x1="${x(d.at)}" x2="${x(d.at)}" y1="${agentY - 12}" y2="${agentY + 12}" />`,
  )}${r.decisions.map(
    (d) =>
      html`<g class="gr-act gr-act-${d.outcome === "applied" ? "applied" : "held"}"><circle cx="${x(d.at)}" cy="${agentY}" r="16" /><text x="${x(d.at)}" y="${agentY + 9}" text-anchor="middle">${actionIcon(d.action)}</text></g>`,
  )}`;

  const musicY = laneY(r.players.length + 1);
  const musicLane = html`<text class="gr-name" x="${NAME_W - 16}" y="${musicY + 8}" text-anchor="end">🎵 music</text>
<line class="gr-lane" x1="${x(0)}" x2="${x(span)}" y1="${musicY}" y2="${musicY}" />${r.tempo.map(
    (t) => html`<text class="gr-tempo" x="${x(t.at)}" y="${musicY + 8}" text-anchor="middle">${t.from.toFixed(1)}→${t.to.toFixed(1)}×</text>`,
  )}`;

  const applied = r.decisions.filter((d) => d.outcome === "applied").length;
  const blocked = r.decisions.filter((d) => d.outcome === "blocked").length;
  const winner = r.players.find((p) => p.winner)?.name;
  const warnings = r.players.reduce((n, p) => n + p.warnings, 0);
  const lat = medianLatency(r);

  const tiles = html`<div class="gr-tile"><div class="gr-big">${r.decides.length}</div><div>times the agent was asked</div><div class="gr-sub">${applied} acted · ${blocked} blocked by the game · ${
    r.decides.length - r.decisions.length
  } chose to wait</div></div>
<div class="gr-tile"><div class="gr-big">${lat === null ? "–" : `${Math.round(lat)} ms`}</div><div>per decision (median)</div><div class="gr-sub">${r.backend || "?"} · ${tokens(r.tokensIn)} tokens in · ${tokens(r.tokensOut)} out</div></div>
<div class="gr-tile"><div class="gr-big">${warnings}</div><div>rumble warnings</div><div class="gr-sub">${r.players.length} players · ${seconds(r.durationS)}${winner ? html` · 🏆 ${winner}` : ""}</div></div>
<div class="gr-tile"><div class="gr-big">${r.goalAttainment === null ? "–" : `${Math.round(r.goalAttainment * 100)} %`}</div><div>goal reached</div><div class="gr-sub">${r.goalProfile.replace(/_/g, " ") || "goal"} · ${r.spanCount} spans, one trace</div></div>`;

  const last = r.decisions.filter((d) => d.outcome === "applied").slice(-2);
  const why = last.map(
    (d) => html`<div class="gr-why"><b>${actionIcon(d.action)} ${actionLabel(d.action)}${d.target ? html` → ${d.target}` : ""}</b> at ${seconds(d.at)}: <span class="gr-quote">${clip(d.reason, 140)}</span></div>`,
  );

  const retro = r.retro
    ? html`<div class="gr-retro"><div class="gr-retro-head">Retro · ${r.retro.model || "llm"}${
        r.retro.latencyMs === null ? "" : ` · ${(r.retro.latencyMs / 1000).toFixed(1)} s`
      }</div><div class="gr-quote">“${clip(r.retro.assessment, 320)}”</div></div>`
    : html`<div class="gr-retro gr-retro-wait">The retro is still thinking…</div>`;

  return html`<div class="gr-head"><span class="gr-title">The game, from its trace</span><span class="gr-meta">${r.mode || "game"} · ${seconds(r.durationS)} · ${r.players.length} players</span><a class="gr-open" href="${jaegerTraceUrl(r.traceId, "")}" target="_blank" rel="noopener">open in Jaeger ↗</a></div>
<svg class="gr-chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Game timeline">${ticks}${r.players.map(playerLane)}${agentLane}${musicLane}</svg>
<div class="gr-tiles">${tiles}</div>
<div class="gr-bottom"><div class="gr-whys">${why.length > 0 ? why : html`<div class="gr-why">The agent did not act in this game.</div>`}</div>${retro}</div>`;
}

/** Replace the page with the recap view and keep it updated. */
export async function startGameView(doc: Document = document, win: Window = window): Promise<void> {
  const t = new URLSearchParams(win.location.search).get("theme");
  if (t === "light" || t === "dark") applyTheme(doc, t, t === "dark");
  doc.title = "JoustMania · game recap";
  doc.body.className = "stage-body";
  setHtml(doc.body, html`<div id="recap" class="recap"></div>`);
  const root = doc.getElementById("recap") as HTMLElement;
  let busy = false;
  const poll = async (): Promise<void> => {
    if (busy) return;
    busy = true;
    try {
      const { recap, ok } = await readRecap();
      setHtml(root, renderRecap(recap, ok));
    } finally {
      busy = false;
    }
  };
  setHtml(root, html`<div class="gr-empty">Reading the newest game…</div>`);
  await poll();
  win.setInterval(() => void poll(), RECAP_POLL_MS);
}
