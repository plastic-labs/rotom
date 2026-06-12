# Handoff — Context Trace Viewer: the "real fix" (Hermes-side per-turn capture)

**Date:** 2026-06-12
**Author:** hermes (for Vince)
**Status:** scoping doc — NOT yet implemented. Start a fresh session against this.

---

## TL;DR

The Context Trace Viewer (`/root/context-trace-viewer/`, live at
`http://100.108.173.72:32850/`, TV URL artifact `01KTWAQAFSMB0JH7PTJ57W6E3G`)
reconstructs each turn's context from `~/.hermes/state.db`. Two structural lies
remain that **cannot** be fixed in the viewer because the data isn't persisted:

1. **The per-turn Honcho recall block is invisible.** The big
   `<memory-context>` payload (Session Summary, User Representation, Peer Card,
   Deductive/Inductive observations) is assembled at request time, sent to the
   model, and thrown away. It is **never written to `state.db`**. It is ~2.5–3.5K
   tokens *per turn* and the viewer shows 0 of it.
2. **Per-message true token counts don't exist.** `messages.token_count` is
   `NULL` for every row. The viewer now shows `chars/4` estimates labeled `~est`,
   but that's a stand-in, not truth.

The keystone fix is **Hermes-side**: persist what was actually assembled and sent
per API call. Everything downstream (truthful Honcho lane, accurate token
attribution, turn-to-turn context diffs) depends on this one change.

---

## What's already shipped (no Hermes change needed) — DONE

These landed in this session and are live; don't redo them:

- Session ID chip + **Copy id** (controls bar) and **Copy link** deep-link chip
  (header). Deep links: `#session=<id>&turn=<n>`, restore on load + hashchange.
- **"⚠ Incomplete window" banner** inside the System Prompt layer stating the
  Honcho per-turn block isn't captured.
- **Aggregate cost/token bar** (`renderCostBar`): input / output / cache-read /
  cache-write / reasoning / api-calls / est-cost. Reads `sessions.*` columns
  (`cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens`,
  `api_call_count`, `estimated_cost_usd`, `actual_cost_usd`) — backend
  `build_trace()` meta + `load_session_meta()` SELECT were extended to return them.
- **Per-message + per-turn token estimates** (chars/4, labeled `~est`): on
  system prompt, user, assistant, tool-call args, tool results, plus a per-turn
  rollup `≈ N tok this turn (sys/user/steps)` in the turn header.

---

## The real fix — three sub-problems

### A. Populate `messages.token_count` (smallest, do first)

**Goal:** stop estimating; store the true per-message token count Hermes already
computes when it builds each API request.

- Hermes already knows per-message tokens (it reports session aggregates
  `input_tokens`/`output_tokens` — those come from somewhere). Find where the
  per-message/per-request usage is computed and persist it onto each
  `messages` row's existing (currently-NULL) `token_count` column.
- **Where to look:** the Hermes session/message persistence layer that writes
  rows into `state.db`'s `messages` table, and the provider-response handler that
  receives usage stats from OpenRouter (input/output/cache token breakdown per
  call). Map the API-response usage back onto the message(s) that call produced.
- **Viewer change after:** swap `estTok(...)` for the real `token_count` when
  present, drop the `~est` label for those rows. Helper already isolated
  (`estTok`, `estTokBadge`, `addEstBadge` in `public/index.html`).

### B. Persist the assembled per-turn prompt (the keystone)

**Goal:** capture the *exact string sent to the model* on each API call —
including the runtime-injected Honcho block, current memory, current loaded
skills — so the viewer reads truth instead of reconstructing from a static
session-level `system_prompt`.

**Proposed schema** (new table, keyed to the message that triggered the call):

```sql
CREATE TABLE prompt_snapshots (
  id              INTEGER PRIMARY KEY,
  session_id      TEXT NOT NULL,
  message_id      INTEGER,            -- the user/assistant msg this call was for
  api_call_index  INTEGER,            -- nth API call in the session
  created_at      TEXT,
  assembled_prompt TEXT,              -- the FULL system+context string actually sent
  honcho_block    TEXT,              -- the <memory-context> payload, isolated
  honcho_tokens   INTEGER,           -- true token count of the honcho block
  total_input_tokens INTEGER,        -- provider-reported input for this call
  cache_read_tokens  INTEGER,
  cache_write_tokens INTEGER,
  model           TEXT
);
```

- **Why isolate `honcho_block` separately** (not just `assembled_prompt`):
  Vince's founder goal is "what gets queried/returned from Honcho per turn."
  Storing it as its own column makes the Honcho lane trivial and lets us trend
  Honcho token weight independent of the rest of the prompt.
- **Where to inject the write:** wherever Hermes assembles the final prompt
  string and calls the provider. Capture the string + the Honcho injection right
  before send; write the snapshot row after the response returns (so provider
  usage stats are available to fill the token columns).
- **Cost concern:** `assembled_prompt` is ~35K chars/turn; over a long session
  that's MBs. Mitigate: (a) store only when a debug/trace flag is on, or
  (b) store a content-hash + dedup the static prefix, persisting only the
  per-turn delta (the Honcho block + appended history). Recommend starting with
  full capture behind a config flag, optimize later.

### C. Viewer: the Honcho lane (after B lands)

Once `prompt_snapshots.honcho_block` exists:

- New collapsible layer **"Honcho recall (this turn)"** between System Prompt and
  User Message, rendering `honcho_block` with its true token count in the header.
- Pretty-print the sub-sections (Session Summary / User Representation / Peer Card
  / Deductive / Inductive) the same way `splitSystemPrompt()` splits the static
  prompt today.
- Surface the rare `honcho_*` **tool calls** (only 7 in the whole DB historically)
  in the same lane: query → returned excerpts → which turn. They're already in
  `messages` as tool calls/results; just tag + group them.
- Replace the "⚠ Incomplete window" banner with a real layer once the data flows.
- Add the **honcho token weight** to the cost bar / per-turn rollup as its own
  line, so "how much is Honcho costing me per turn" is answerable at a glance.

---

## Key facts / gotchas for the implementer

- **DB:** `~/.hermes/state.db` (SQLite). Tables: `sessions`, `messages`. Viewer
  opens it **read-only** (`mode=ro`) so it never blocks the writer. Keep it that
  way; the writer is Hermes itself.
- `messages` columns: `id, session_id, role, content, tool_call_id, tool_calls,
  tool_name, timestamp, token_count(NULL), finish_reason, reasoning,
  reasoning_details, codex_reasoning_items, reasoning_content,
  codex_message_items, platform_message_id, observed, active`.
  - `observed`/`active`: rewind tracking (saw `observed=0, active=1` for all rows
    in a normal session). A future "what was actually in-context vs rewound"
    view could use these.
- `sessions` already has the cost truth: `input_tokens, output_tokens,
  cache_read_tokens, cache_write_tokens, reasoning_tokens, estimated_cost_usd,
  actual_cost_usd, api_call_count`. (Live example this session climbed
  4.59M→7.88M cache-read, 45→66 api calls, $5.96→$8.21 — cache-read of the
  re-sent static context is the dominant cost.)
- **The static `sessions.system_prompt`** is captured ONCE at session start. It
  holds Persona, MEMORY, USER PROFILE, and the Honcho *tooling preamble*
  (`# Honcho Memory` — the "use honcho_profile/..." text), NOT the recalled
  payload. 261 sessions have a Honcho block of some kind in this column; don't
  confuse the preamble with the recall.
- **Server restart after backend edits:** the watchdog handles relaunch.
  `bash ~/.hermes/scripts/ctx_trace_watchdog.sh` (kills stale by listening PORT,
  relaunches detached, silent if healthy). Don't use nohup/disown directly under
  Hermes — it blocks shell-bg wrappers.
- **Verify URLs over Tailscale IP, not MagicDNS** (`100.108.173.72:32850`).
  `browser_*` tools time out booting the page (Browserbase quirk) — verify with
  `curl`, not screenshots.

## Files

```
/root/context-trace-viewer/server.py          # stdlib backend, state.db reader
/root/context-trace-viewer/public/index.html  # vanilla-JS frontend
/root/context-trace-viewer/README.md          # architecture + ops
~/.hermes/scripts/ctx_trace_watchdog.sh        # 5-min keep-alive cron
```

## Suggested order of work for the new session

1. **A** — populate `messages.token_count` (smallest, immediately useful, proves
   the persistence path).
2. **B** — `prompt_snapshots` table + capture hook (the keystone).
3. **C** — viewer Honcho lane + true-token swap + honcho token weight in cost bar.
