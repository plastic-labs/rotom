# DONE — Per-Turn Honcho Capture (the "real fix" from HANDOFF-per-turn-capture.md)

**Date:** 2026-06-12 (overnight, while Vince slept)
**Author:** hermes (for Vince)
**Status:** SHIPPED + VERIFIED against the live `~/.hermes/state.db`. Capture flag is ON.

---

## TL;DR — what now exists that didn't before

The per-turn Honcho `<memory-context>` recall block — assembled fresh each API
call and previously **thrown away** — is now persisted **exactly as sent to the
model**, in a new `prompt_snapshots` table, keyed to session / turn / api-call.
The screen formerly called "Context Trace" is renamed **Rotom** and renders a
new **"Honcho recall (this turn)"** lane between the static System Prompt and the
User Message, plus a `honcho recall` stat in the cost bar.

The design tension was real and is preserved: **prompt caching stays sacred**.
The recall is captured **out-of-band, write-only, after the response returns** —
it is NOT written back into the message transcript, so the cached prefix is
untouched and history stays clean. We get observability without the cost
regression.

---

## Decisions Vince made before bed (so future-me doesn't relitigate)

- **Approach A** — local patch to `/root/.hermes/hermes-agent` behind an
  off-by-default config flag, written cleanly enough to graduate to an upstream
  PR later. (Not a throwaway hack.)
- **Storage option 2** — store the **Honcho block only** (not the full ~35K-char
  assembled prompt, not a delta). It's the one unrecoverable piece; the full
  prompt is reconstructable in the viewer. Quote: *"I want the honcho context
  stored in the local state.db just as it's sent to the LLM API for inference…
  it's so odd to me that it's not."*
- **"Rotom" = rename the screen**, NOT a Pokémon color theme. (I initially
  over-read this and added an electric orange/plasma colorway; reverted.)

---

## A. Per-message token_count — PARTIAL (intentionally)

- `hermes_state.py` already accepted `token_count` on `append_message` but the
  flush never passed it. Fixed: `run_agent.py:_flush_messages_to_session_db`
  now passes `token_count=msg.get("token_count")`, and a new
  `SessionDB.update_message_token_count(message_id, token_count)` lets the loop
  backfill a row after provider usage is known.
- **DEFERRED:** wiring the real per-call output tokens onto every assistant
  message dict. The assistant message is built in ~6 different retry/recovery
  paths (`_build_assistant_message` call sites in `conversation_loop.py`), and
  `canonical_usage` is out of scope at those points. Threading it through all of
  them touches the universal hot path for every user/session — risk > reward to
  do unsupervised overnight. The plumbing is now in place (flush reads
  `token_count` off the msg dict); a future session can set it on the dict at
  the build site and it will persist with zero further changes.
- Viewer still shows `~est` (chars/4) for per-message counts. The **Honcho
  question** (what memory costs per turn) is answered truthfully by the snapshot
  columns, which is what Vince actually asked for.

## B. prompt_snapshots — THE KEYSTONE — DONE + VERIFIED

New table (declarative, auto-created via `_init_schema`'s `executescript` +
`_reconcile_columns`; also applied directly to the live DB tonight):

```sql
CREATE TABLE prompt_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  message_id INTEGER,          -- reserved; NULL today (see A deferral)
  turn_id TEXT,                -- f"{session}:{task}:{uuid8}" — stable per turn
  api_call_index INTEGER,      -- nth API call within the turn
  created_at REAL NOT NULL,
  honcho_block TEXT,           -- the VERBATIM <memory-context> payload as sent
  honcho_tokens INTEGER,       -- est (chars/4) weight of the block in isolation
  total_input_tokens INTEGER,  -- provider-reported input for this call
  cache_read_tokens INTEGER,
  cache_write_tokens INTEGER,
  model TEXT
);
-- + idx_prompt_snapshots_session (session_id,id), idx_prompt_snapshots_message
```

**Capture hook:** `agent/conversation_loop.py`, inside the usage-handling block
(right after the existing `update_token_counts` call, ~line 1679). Fires only
when `_ext_prefetch_cache` is non-empty (a recall actually accompanied the call)
AND `trace.capture_honcho` is on. Reads the flag via `load_config_readonly()`
(cached on the config file's mtime/size — built for agent-loop hot spots). Wraps
the raw recall with `build_memory_context_block()` to reproduce the EXACT block
sent. Entirely inside its own `try/except` — a capture failure can never break
the turn. `turn_id`, `api_call_count`, and `canonical_usage` are all in scope
there.

**New store method:** `SessionDB.save_prompt_snapshot(...)` — same
`_execute_write` pattern as every other write. Does no config checking (the
caller gates).

## C. Rotom viewer (`/root/context-trace-viewer/`) — DONE

- **Backend (`server.py`):**
  - `load_prompt_snapshots(session_id)` — read-only (`mode=ro` preserved),
    guards a missing table, returns first-snapshot-per-turn_id in order.
  - `_take_snapshot(snapshots, i)` shapes each turn's `honcho` payload.
  - `build_trace` attaches `turn["honcho"]` (block, tokens, cache breakdown,
    api_call_index, model) and a session-level `meta.honcho` aggregate
    (`captured`, `turns`, `total_tokens`, `avg_tokens`).
- **Frontend (`public/index.html`):**
  - New **"Honcho recall (this turn)"** collapsible lane via `renderHonchoLayer`,
    rendered right after the System Prompt layer (mirrors where it's injected).
    `splitHonchoBlock` breaks it into Session Summary / User Representation /
    Deductive / Inductive / Peer Card / AI Self-Rep sub-sections.
  - The old **"⚠ Incomplete window"** gap-note is replaced with a "Static prefix"
    note that points to the new lane.
  - `renderCostBar` gains a `honcho recall` stat (only when captured): total est
    tokens + avg/turn.
  - Per-turn rollup header now includes `honcho N` in the breakdown and the turn
    total.
  - **Screen renamed** `Context Trace` → **`Rotom`** (`<title>` + `<h1>`). No
    color theme — uses the existing palette; the Honcho lane reuses the assistant
    role color, dot just distinguishes it.

---

## Flag — how to turn it on/off

```bash
hermes config set trace.capture_honcho true    # ON (currently ON)
hermes config set trace.capture_honcho false   # OFF (default)
```

Read fresh by each new Hermes process (CLI session / gateway restart). Off by
default in `DEFAULT_CONFIG` (`hermes_cli/config.py`, new `trace` section).

---

## Proof it works (real, not described)

- 342 existing tests pass (`tests/test_hermes_state.py`,
  `tests/agent/test_memory_provider.py`).
- E2E against a temp DB: table created (12 cols), `save_prompt_snapshot` +
  `update_message_token_count` round-trip.
- Live DB backed up first (`~/.hermes/state.db.bak.<ts>`); migration applied;
  394 sessions / 26,926 messages intact.
- A real one-shot turn (`hermes chat -q "...fiancée's name?"`, session
  `20260612_033913_ed0f15`) recalled "Emma" (Honcho fired) and **landed a
  snapshot row**: 13,646 chars / ~3,412 est tokens of the verbatim
  `<memory-context>`.
- Rotom serves 200 over the Tailscale IP (`http://100.108.173.72:32850`); the
  `/trace/<id>` endpoint returns the honcho block per-turn + the meta aggregate.

---

## Files touched

```
# Hermes core (behind trace.capture_honcho, default off)
~/.hermes/hermes-agent/hermes_cli/config.py        # new "trace" section
~/.hermes/hermes-agent/hermes_state.py             # prompt_snapshots schema + 2 methods
~/.hermes/hermes-agent/agent/conversation_loop.py  # capture hook + import
~/.hermes/hermes-agent/run_agent.py                # flush passes token_count

# Rotom viewer
/root/context-trace-viewer/server.py               # snapshot loader + trace wiring
/root/context-trace-viewer/public/index.html       # Honcho lane, cost stat, rename
```

## Gotchas for the next session

- Hermes core edits need a process restart to take effect (the running gateway/
  CLI loaded the old code at startup). The verification one-shot spawned a fresh
  process, which is why it captured. If you want the *gateway* to capture, it
  must be restarted after the flag was set.
- The flag was set with `hermes config set` AFTER this running session started,
  so THIS session's process may not capture until it restarts — that's fine, new
  processes do.
- `honcho_tokens` is an estimate (chars/4). No provider reports the isolated
  token weight of a sub-span of the prompt; only aggregate input. Labeled `est`
  in the UI. It's the right number for "what's Honcho costing per turn" to ~4-char
  granularity.
- Snapshot→turn mapping is positional (first snapshot per turn_id ↔ turn in
  order). Robust for normal sessions. If a session has resumes/compression that
  desync turn count vs snapshot count, the mapping could drift; `message_id`
  (currently NULL) is the reserved exact-join key for a future hardening.
- DB backups from tonight: `~/.hermes/state.db.bak.*` — safe to delete once
  you're happy.
```
