# `signal.v1` for followers

English | [简体中文](SIGNAL_V1.zh-CN.md)

This is the follower's copy of the leader's event contract. The leader
(oci-quant) owns the authoritative version; this copy describes only what a
follower receives and may rely on.

## Delivery and authenticity

The relay serves Server-Sent Events at
`GET https://relay.quantmnq.com/v1/streams/sessioncycle.mnq/events` with your
personal token in `Authorization: Bearer <token>`.

- With `Last-Event-ID: <seq>`, every later signal is replayed, then live ones
  follow. Without it, only the latest target is sent.
- Frames are `event: signal` (with `id: <seq>`) or `event: heartbeat`. Comment
  lines are keepalives.
- Every frame's data is an Ed25519 envelope
  `{"key_id", "payload", "sig"}`. Verify `sig` over the UTF-8 bytes of
  `payload` with the leader's public key **before** parsing `payload`. The
  relay cannot alter or invent an event.

Leader key for `sessioncycle.mnq`:

- public key `zesvLFF3vT/hPtfal4i+m6K35v+cO9x4+jOXFLH6Xp4=`;
- key ID `30e3aa1ba8fe5ca0`, the first 16 hex digits of SHA-256 of the raw
  key.

Heartbeats are signed too:
`{"schema": "signal.v1.heartbeat", "stream", "latest_seq", "sent_at"}`, about
every 5 s. A heartbeat proves that the leader's publisher is alive. It does
not prove the leader is trading, so exit plans matter.

## What an event says

Each event is the leader's complete current **target**, not a delta. A
follower that missed events converges on the latest one. Sequence numbers are
contiguous, starting at 1.

Example values below are synthetic.

```json
{
  "schema": "signal.v1",
  "stream": "sessioncycle.mnq",
  "seq": 2,
  "emitted_at": "2026-10-01T17:00:09.150110+00:00",
  "cause": "protective_stop_installed",
  "instrument": {"root": "MNQ", "exchange": "CME", "currency": "USD",
                 "contract_month": "202612", "last_trade_date": "20261218"},
  "target": {
    "position": "long",
    "leg": "drift",
    "entry": {"session": "2026-10-01",
              "signal_time": "2026-10-01T17:00:00+00:00",
              "deadline": "2026-10-01T17:01:07.157008+00:00",
              "reference_price": null, "atr": 20.0,
              "stop_atr": 4.0,
              "trailing": {"enabled": true, "activation_atr": 3.0, "distance_atr": 5.0}},
    "protective_stop": {"price": 30452.75},
    "exit_plan": {"rule": "next_rth_open",
                  "cancel_stop_at": "2026-10-02T13:27:00+00:00",
                  "flatten_at": "2026-10-02T13:28:00+00:00",
                  "minutes_before_open": "2"},
    "sizing": {"weight": 0.5, "target_leverage": 6.0,
               "add_max_leverage": 5.88, "hold_max_leverage": 6.6}
  }
}
```

The times and numbers in this example are illustrative, not the leader's
parameters; act on the values in each signal.

- `position` is `flat`, `long` or `short`. A flat target has no leg, entry,
  stop or exit plan.
- **No quantity.** Choose NQ or MNQ of `contract_month` and your own size, or
  size from `sizing` below. Both trade in the same index points on the same
  0.25 tick, so every price applies to either.
- `entry.deadline`: a flat follower may not open this position after it.
  Joining late never opens a stale trade.
- `entry.reference_price`: the NQ close of the leader's completed decision
  bar. This executor sizes balance trades from it; since 0.5.1 it no longer
  caps the entry price, and entries are market orders. It is null for a
  position the leader adopted rather than entered, and was null on all live
  entries before 2026-10-02.
- `entry.atr` × `entry.stop_atr`: the stop distance the leader sizes from its
  own fill. It is useful before the leader's absolute stop arrives.
- `protective_stop.price`: the leader's absolute stop. It is null until the
  leader's entry fill is known, and again after the pre-open cancellation.
  Move your stop to it in either direction.
- `exit_plan`: the leader's own clock exit, as a fallback if you lose the
  feed.
  - `next_rth_open`: cancel the stop at `cancel_stop_at` and flatten at
    `flatten_at`, one minute later and shortly before the next 09:30 US Eastern
    regular open; `minutes_before_open` is the flatten time's minutes before
    that open, as a string. `before_next_rth_open` is an equivalent
    name the leader briefly published; followers from 0.3.0 accept both, and
    the leader sends `next_rth_open` so 0.2.0 followers keep working.
  - `session_close`: flatten at `flatten_at`.
  - Always act on `cancel_stop_at` and `flatten_at`; `minutes_before_open`
    is informational.
- `sizing`: present on every non-flat target under the leader's current
  sizing; absent on flat targets and older events.
  - `weight` must be a finite positive number and can exceed 1. Balance
    followers use the full weight when computing `round_half_up(base × weight)`.
    Fixed quantities ignore this field.
  - `target_leverage`, `add_max_leverage`, `hold_max_leverage`: the leader's
    balance band, currently 6x with a 5.88x add and a 6.6x reset limit.
  - One unit is one MNQ (USD 2 per index point); one NQ is ten units. The
    leader's base is `floor(6 × NetLiquidation / (2 × NQ price))` units, held
    inside the band, and each trade is `round(base × weight)` units (none when
    that rounds to 0) as
    `units // 10` NQ plus `units % 10` MNQ.
  - Followers that ignore unknown fields, including 0.2.0, are unaffected.

## Causes

| Cause | Meaning |
| --- | --- |
| `entry` | a new position; `protective_stop` is still null |
| `protective_stop_installed` | the leader's stop is known |
| `protective_stop_tightened` | trailing move |
| `gap_drift_continuation` | a held Gap long becomes Drift: same position, new leg, entry, stop and exit plan; flat followers get a fresh deadline |
| `continuation_stop_repriced` | the continuation's stop changed |
| `preopen_stop_cancelled` | stop cancelled at `cancel_stop_at`, before the regular open |
| `exit_started`, `exit` | the target is flat |
| `reconciled` | a correction, for example after the leader's stop filled |

The leader holds one position at a time and changes direction only through a
flat target. It rolls to a new contract month only while flat.
