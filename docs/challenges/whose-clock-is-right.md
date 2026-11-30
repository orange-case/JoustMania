# Async challenge: "Whose clock is right?"

> Guide for a presenter or an outside reader. It restates [UC-106](../use_cases/UC-106.md) BR-010; if they
> differ, the use case wins. Part of epic #2569 (async challenges driven by `stowaway`), issue #2580.

## 1. What the challenge shows

Real devices do not agree on the time. A controller whose clock runs ahead or behind stamps its spans with
the wrong time, and the trace a backend draws from them no longer matches what happened. The challenge
adds virtual controllers with wrong clocks to a match trace and asks each backend: what does it do with
spans whose timestamps do not fit their parent?

Every skewed span carries the skew it was given, so the true picture can always be rebuilt and each
backend's view can be compared with it. A result is `flagged`, `shown as sent`, `silently reordered` or
`dropped`, recorded side by side for all backends. There is no score and no order.

## 2. Setup

Preconditions (UC-106):

- The full stack runs with the gateway export on (`docker-compose.gateway.yml`), forwarding to the
  backends that take part, and the `stowaway` profile.
- `stowaway.enabled` is on, `stowaway.challenge` is `clock-skew`, `stowaway.intensity` sets the number of
  controllers (4 × intensity, 1 to 16; 4 at the default 1).
- The offset and the drift come from the command line, `stowaway run --challenge clock-skew
  --skew-offset-s <s> --skew-rate <r>` (defaults 2 s and 0.01 s per s). The compose service uses the
  defaults. An offset of an hour or more tests a backend's ingestion window as well.

Play one match (a real one, or `stowaway`'s pattern game with `stowaway.mode` = `both`).

## 3. What is sent

| What | Value |
|---|---|
| Parent | `stowaway.clock_skew` (`CONSUMER`, under the match's `game_started` event span), correct timestamps; `stowaway.skew.controllers`, `stowaway.skew.offset_s`, `stowaway.skew.rate`, at the end `stowaway.skew.swings_emitted` |
| Swings | `stowaway.clock_skew.swing`, one per controller each second, 150 ms long, event `swing.peak` 75 ms in |
| Truth on each swing | `stowaway.skew.serial`, `stowaway.skew.seq`, `stowaway.skew.applied_ns` |
| Skew of controller k of N at swing j | `s_k × (k / N) × (offset + rate × j s)`, `s_k` = +1 for odd k (ahead), −1 for even k (behind) |

With the defaults and 4 controllers: controller 1 is 0.5 s ahead, controller 2 1 s behind, controller 3
1.5 s ahead and controller 4 2 s behind, and each drifts further by its share of 10 ms per second.

## 4. The correct reconstruction

True time = timestamp − `stowaway.skew.applied_ns` (for the span's start, its end and its event alike).
Corrected:

- the swings with the same `stowaway.skew.seq` start at one instant across all controllers: one column a
  second;
- every swing lies inside the window of `stowaway.clock_skew`;
- each controller's swings follow `seq` order, 1 s apart, each 150 ms long with its peak in the middle.

## 5. Judging a backend

Open the match trace in the backend and find `stowaway.clock_skew`.

| Result | What the backend shows |
|---|---|
| `flagged` | the swings, with a visible mark that their timestamps do not fit: a clock-skew warning, a child drawn outside its parent and marked, or a correction labelled as one |
| `shown as sent` | the swings at their stamped times, outside their parent where the skew puts them, with no mark |
| `silently reordered` | the swings moved, clamped into their parent or re-ordered, with no mark that they were changed |
| `dropped` | fewer swing spans or `swing.peak` events than `stowaway.skew.swings_emitted`, or the trace split into parts |

`stowaway.skew.swings_emitted` counts what `stowaway` handed to its exporter; a span lost later in the
pipe (a full gateway queue, NFR-029) also reads as `dropped`, so check the collector's refused and dropped
counts before recording that result.

## 6. Not built

The optional half of #2580, a flag that gives mock controllers in the real game a skewed clock, is not
built: the skew comes from `stowaway`'s virtual controllers only.
