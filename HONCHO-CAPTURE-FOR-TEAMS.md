# Capturing the Honcho recall snapshot in Hermes

**Audience:** teams running their own Hermes agents who want to inspect — or
build the capture for — what Honcho actually injects into each turn.

**Scope of this doc:** it is both an explainer (what the feature is, why it's
safe) and a build guide (how to implement it on your own fork from scratch). If
you're on a Hermes build that already ships `trace.capture_honcho`, skip to
[Enabling it](#enabling-it-if-your-build-already-ships-it). If you're adding it
yourself, follow [Building it yourself](#building-it-yourself).

---

## The problem

Every turn, Hermes assembles a `<memory-context>` block from Honcho — Session
Summary, User Representation, Peer Card, Deductive + Inductive observations —
appends it to the **current turn's user message**, sends it to the model, and
**throws it away**. It is never persisted. (It goes in the user message, not the
system prompt, precisely so the cached system prefix stays byte-stable — see the
caching invariant below.) The consequence:

- A trace/observability tool can only show the **static** `sessions.system_prompt`
  (captured once at session start: Persona, MEMORY, USER PROFILE, and the Honcho
  *tooling preamble* — the "use honcho_profile/…" text). That is NOT the recalled
  payload that actually shaped the turn.
- The recall block is roughly **2.5–3.5K tokens per turn** of real,
  behavior-shaping context that is otherwise completely invisible after the fact.

The feature persists that recall block (and the full assembled prompt) per API
call — write-only, out-of-band, behind a flag — so it can never affect the
running turn or break prompt caching.

---

## The cost story (why you'd want this)

In observed sessions, **cache-read tokens are the dominant cost driver** — one
session climbed from 4.59M to 7.88M cache-read across a few turns ($5.96 →
$8.21). That's the static prefix being re-read every turn. The Honcho recall
block rides on top of that each turn. Being able to see its exact size and
content per turn is the first step to *attributing* context cost to a source and
trimming it deliberately, rather than guessing. That is the whole point of
capturing it.

---

## What gets captured

A new `prompt_snapshots` row per qualifying API call, holding two distinct
things:

- **`honcho_block`** — the isolated `<memory-context>` recall payload, verbatim.
  Lets you trend Honcho's token weight independent of the static prefix.
- **`assembled_prompt`** — the FULL message array sent to the model that call
  (system + history + recall-injected user message), JSON-serialized. The
  literal "what exact words did the LLM see this turn" record.

Plus provider-truth accounting for that call: `total_input_tokens`,
`cache_read_tokens`, `cache_write_tokens`, `model`, and the `turn_id` /
`api_call_index` that locate it in the session.

### What it does NOT capture (know this before you trust a number)

- **Per-message true token counts are not persisted.** `messages.token_count`
  is `NULL` for every row. Any per-message token figure you see in a viewer is a
  `chars/4` **estimate**, not provider truth. This is a deliberate scope cut, not
  a missing screw: the provider reports usage per *API call*, not per *message*,
  and a single call's input covers the entire replayed history — so filling the
  column truthfully means *attributing* one call's usage back across the many
  messages it contained, which the API gives you no help doing (you'd
  re-tokenize each message yourself). The team wired the cheap half — a
  session-level aggregate (`update_token_counts`, called live) that drives the
  cost story below — and stubbed the expensive half: a
  `state.update_message_token_count(message_id, token_count)` setter exists, but
  nothing in the loop calls it, because there's no free answer to "what number
  goes on each row." If you want real per-message counts, that attribution model
  is the work — the setter is ready for it.
- **`honcho_tokens` is a rough estimate** (`chars/4`-class), not a
  tokenizer-exact count. By contrast `total_input_tokens` / `cache_read_tokens`
  / `cache_write_tokens` ARE provider truth for that call.
- **Snapshots accrue going forward only — there is no backfill.** Sessions that
  ran before the flag was on (or before the code loaded) have zero rows. The
  table populates as new post-restart sessions run.

---

## The four invariants (do not violate these)

These are the properties that make the capture safe to land in Hermes core.
They are not optional polish — they are the project's cardinal rules, and any
implementation that breaks one is wrong even if it "works":

1. **Config flag, off by default.** The toggle (`trace.capture_honcho`) lives in
   `config.yaml`, read via `load_config_readonly()`. It is a behavioral flag,
   **not a secret**, so it does NOT belong in `.env`. (Hermes' rule: `.env` is
   for credentials only; all behavioral settings live in `config.yaml`.)
2. **Crash-isolated.** The entire capture sits inside its own `try/except`. A
   capture failure — serialization hiccup, DB lock, anything — can never break
   the turn. The user's conversation must not even notice it exists.
3. **Write-only / out-of-band.** It does not mutate the assembled prompt or add
   a message. This is the single most important Hermes invariant: **per-conversation
   prompt caching is sacred.** Anything that mutates past context, swaps
   toolsets, or rebuilds the prompt mid-conversation invalidates the cached
   prefix and multiplies the user's cost every subsequent turn. Capture reads
   the already-built block and writes it to a side table — it never touches what
   gets sent.
4. **Only writes when a recall actually accompanied the call.** No empty rows —
   the guard is on the captured block being non-empty, so calls without a recall
   produce nothing.

---

## Building it yourself

If your fork doesn't have it, here are the four changes, in dependency order.
All paths are relative to your Hermes install root (on this droplet,
`~/.hermes/hermes-agent/`).

### Step 1 — Add the `prompt_snapshots` table (`hermes_state.py`)

Add this to the schema DDL (the `CREATE TABLE IF NOT EXISTS` block run on
startup). It self-creates on next start — no manual migration:

```sql
CREATE TABLE IF NOT EXISTS prompt_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  message_id INTEGER,
  turn_id TEXT,
  api_call_index INTEGER,        -- nth API call in the session
  created_at REAL NOT NULL,
  honcho_block TEXT,             -- isolated <memory-context> payload (verbatim)
  honcho_tokens INTEGER,         -- rough token weight of that block
  assembled_prompt TEXT,         -- FULL message array sent this call, JSON
  total_input_tokens INTEGER,
  cache_read_tokens INTEGER,
  cache_write_tokens INTEGER,
  model TEXT
);
CREATE INDEX IF NOT EXISTS idx_prompt_snapshots_session ON prompt_snapshots(session_id, id);
CREATE INDEX IF NOT EXISTS idx_prompt_snapshots_message ON prompt_snapshots(message_id);
```

> **Storage note:** `assembled_prompt` is ~35K chars/turn, so a long session
> adds MBs. That's acceptable when capture is flag-gated and the DB is local /
> tailnet-only. If storage becomes a concern, switch to delta capture (hash the
> static prefix once, store only the per-turn tail) or add a retention cap.

### Step 2 — Add `save_prompt_snapshot()` (`hermes_state.py`)

A plain `INSERT`. It does **no** config checking — the caller owns the flag
gate. Returns the new row ID:

```python
def save_prompt_snapshot(
    self,
    session_id: str,
    honcho_block: Optional[str] = None,
    message_id: Optional[int] = None,
    turn_id: Optional[str] = None,
    api_call_index: Optional[int] = None,
    honcho_tokens: Optional[int] = None,
    assembled_prompt: Optional[str] = None,
    total_input_tokens: Optional[int] = None,
    cache_read_tokens: Optional[int] = None,
    cache_write_tokens: Optional[int] = None,
    model: Optional[str] = None,
) -> int:
    def _do(conn):
        cursor = conn.execute(
            """INSERT INTO prompt_snapshots (
                   session_id, message_id, turn_id, api_call_index,
                   created_at, honcho_block, honcho_tokens, assembled_prompt,
                   total_input_tokens, cache_read_tokens,
                   cache_write_tokens, model)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, message_id, turn_id, api_call_index, time.time(),
             honcho_block, honcho_tokens, assembled_prompt,
             total_input_tokens, cache_read_tokens, cache_write_tokens, model),
        )
        return cursor.lastrowid
    return self._execute_write(_do)
```

### Step 3 — Capture the block at *injection* time (`agent/conversation_loop.py`)

This is the subtle one. Do **not** rebuild the block later — capture the exact
string at the moment it's appended to the user message, so what you persist
matches what was sent byte-for-byte (and you don't pay to assemble it twice).

Find where the loop builds the per-turn injections into the user message —
the call to `build_memory_context_block(...)`. Stash its result in a
loop-scoped variable:

```python
api_messages = []
_captured_honcho_block = None  # reused by the opt-in trace capture below
...
    _fenced = build_memory_context_block(_ext_prefetch_cache)
    if _fenced:
        _injections.append(_fenced)
        _captured_honcho_block = _fenced  # exact block as sent
```

### Step 4 — Persist after the response returns (`agent/conversation_loop.py`)

Place this hook **after** the API call returns, where the provider's
token/cache usage (`canonical_usage`) is already available. Note the nested
guards: outer `try/except` (invariant #2), the captured-block check (invariant
#4), then the config gate (invariant #1):

```python
try:
    if _captured_honcho_block:
        _cfg = load_config_readonly()
        _trace_cfg = _cfg.get("trace", {}) if isinstance(_cfg, dict) else {}
        if _trace_cfg.get("capture_honcho"):
            _assembled = None
            try:
                _assembled = json.dumps(api_messages, ensure_ascii=False, default=str)
            except Exception:
                _assembled = None  # never let serialization break the turn
            agent._session_db.save_prompt_snapshot(
                session_id=agent.session_id,
                honcho_block=_captured_honcho_block,
                turn_id=turn_id,
                api_call_index=api_call_count,
                honcho_tokens=estimate_tokens_rough(_captured_honcho_block),
                assembled_prompt=_assembled,
                total_input_tokens=canonical_usage.input_tokens,
                cache_read_tokens=canonical_usage.cache_read_tokens,
                cache_write_tokens=canonical_usage.cache_write_tokens,
                model=agent.model,
            )
except Exception as e:
    logger.debug("Honcho prompt-snapshot capture failed (session=%s): %s",
                 agent.session_id, e)
```

`estimate_tokens_rough` lives in `agent/model_metadata.py`. The capture is
write-only relative to the request — it reads `_captured_honcho_block` and
`api_messages` but mutates neither, so caching (invariant #3) is preserved.

### Step 5 — Register the config default (`hermes_cli/config.py`)

Add `trace` to the config schema, off by default:

```python
"trace": {
    "capture_honcho": False,
},
```

This makes it a documented `config.yaml` surface (invariant #1) rather than an
undocumented env var.

---

## Enabling it (if your build already ships it)

1. **Confirm the migration is present.** The table self-creates
   (`CREATE TABLE IF NOT EXISTS`) on next start — nothing manual.
2. **Set the flag** in `config.yaml`:
   ```yaml
   trace:
     capture_honcho: true
   ```
3. **Restart the gateway / process.** Config and core-code changes only take
   effect on a fresh process; flipping the flag mid-session does **not**
   retroactively add the hook. (`/restart` works; sessions started after it
   capture.)
4. **Read it back** from your `state.db` — **read-only** so you never block
   Hermes' writer (Hermes is the only writer):
   ```bash
   sqlite3 'file:/path/to/state.db?mode=ro' "
     SELECT session_id, turn_id, honcho_tokens, total_input_tokens,
            cache_read_tokens, length(honcho_block) AS block_chars
     FROM prompt_snapshots
     ORDER BY id DESC LIMIT 20;"
   ```

---

## Files touched

```
hermes_state.py             # prompt_snapshots schema + save_prompt_snapshot()
agent/conversation_loop.py  # block capture at injection + the gated persist hook
agent/model_metadata.py     # estimate_tokens_rough()
hermes_cli/config.py        # trace.* config surface
state.db                    # where the prompt_snapshots table lives
```

The companion viewer ("Rotom" / Context Trace Viewer) that renders these
snapshots is a separate Tailnet-only TV artifact — see this repo's `README.md`.
It groups each turn by chat-template role (system / user / assistant+tool) and
nests the Honcho recall lane inside the `user` group, mirroring where the block
actually rides in the assembled prompt.
