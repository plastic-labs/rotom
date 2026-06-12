# Rotom (Context Trace Viewer)

A TV (Television) artifact that lets you page through Hermes conversation
sessions **turn by turn** and inspect exactly what goes into the model's
context window — the full assembled system prompt, the user message, and every
tool call paired with its result, all in true execution order.

Live at `http://100.108.173.72:32850/`, registered as a TV **URL artifact** on
the **Interfaces** screen (artifact ID `01KTWAQAFSMB0JH7PTJ57W6E3G`).

---

## What it shows

For any session you pick from the sidebar:

- **System Prompt** — the actual ~38K-char assembled context the model
  received, auto-split into its real sub-sections (Persona, Memory, User
  Profile, Honcho context, Available Skills, Session Context). This is the
  ground truth for "what's in my context window," not a reconstruction.
- **User Message** — the turn's user input, with token count.
- **Ordered steps** — assistant text and tool calls **interleaved exactly as
  they executed**. Each tool call shows:
  - `→ call` — the actual command / query / path / code (pulled from the call's
    arguments), not just the bare tool name.
  - `← result` — the output that call produced, paired via `tool_call_id`.

Keyboard: `←` / `→` page between turns. Theme follows TV's active jersey, with a
local light/dark toggle.

---

## Architecture

```
TV Electron client ──loads──> http://100.108.173.72:32850/   (this app)
                                        │
                          server.py (stdlib HTTPServer, threaded)
                                        │
                    ┌───────────────────┼────────────────────┐
              reads state.db      proxies TV canonical     serves
              (sessions +         CSS + theme fonts        public/index.html
               messages)          from :32848
```

- **`server.py`** — stdlib `http.server` (no deps), threaded, binds `0.0.0.0:32850`.
- **`public/index.html`** — single-file vanilla-JS frontend.

### Data source — the key fix

The viewer reads the **live SQLite store at `~/.hermes/state.db`**
(`sessions` + `messages` tables), *not* the legacy `~/.hermes/sessions/*.jsonl`
files.

> **Why this mattered:** the original build read `*.jsonl`, but Hermes stopped
> writing those files on **May 28, 2026** — everything since lives in
> `state.db` (the same store `session_search` uses). So every recent session
> showed "no usable turns" because its `.jsonl` file simply didn't exist. The
> session IDs in the old `sessions.json` index also didn't map to files on
> disk. Switching to `state.db` fixed it and unlocked the stored
> `system_prompt` column — the real context layer.

### Endpoints

| Route             | Returns                                                        |
|-------------------|----------------------------------------------------------------|
| `GET /`           | the viewer HTML                                                |
| `GET /sessions`   | 150 most recent sessions (id, title, model, tokens, times)     |
| `GET /trace/<id>` | `{ meta, system_prompt, turn_count, turns[] }`                 |
| `GET /canonical.css` | proxies TV's active-theme stylesheet (`:32848`, 20s cache)  |
| `GET /themes/*`   | proxies TV theme font files (Departure Mono woff2)             |
| `GET /token`      | TV bearer token (unused by current UI; kept for share links)   |
| `GET /health`     | `{ "status": "ok", "port": 32850 }`                            |

### Turn parsing — the second fix

`parse_turns()` groups messages into turns (one user message + everything until
the next user message). `build_trace()` then walks each turn's messages **in
order** and emits a `steps[]` array.

> **Why this mattered:** the original parser collapsed each turn into a single
> "assistant" slot (keeping only the *final* text message) plus a flat bucket
> of tool results. That discarded the intermediate assistant messages — which
> are the ones that actually *hold* the tool calls and their arguments. Two
> visible symptoms:
> 1. **Tool calls appeared *after* the response** — they were rendered from the
>    orphaned result bucket, dumped below the sole final assistant text, even
>    though they ran *before* it.
> 2. **A tool call just said "terminal" with no command** — the command lives in
>    the assistant message's `tool_calls[].arguments`; with those messages
>    discarded, only the bare result (carrying the tool name, not the command)
>    survived.
>
> The rewrite keeps the full chronological message sequence per turn and pairs
> each tool result to its originating call via `tool_call_id`, so steps render
> in real execution order with the command inline.

### Theming

This is a **URL artifact** served off its own port, so it's *outside* TV's
bundle pipeline and can't `<link>` the canonical stylesheet relatively or
inherit TV's iframe theme injection. Solution:

- `server.py` proxies TV's active-theme stylesheet at `/canonical.css` (and the
  theme fonts at `/themes/*`).
- `index.html` `<link>`s `/canonical.css` and **forwards** local CSS vars to
  canonical tokens (`--color-bg`, `--color-primary`, etc.) — no baked hex for
  chrome. Departure Mono headings, Roboto Mono body.
- It matches whatever `tv set-theme` is set to by default.

**Light/dark toggle:** since the page is outside TV's global theme switch, the
toggle sets `html[data-mode="light"|"dark"]`, which supplies authentic
honcho-light / honcho-dark token values as overrides. Choice persists in
`localStorage` (`ctxtrace-mode`); with no stored choice it inherits TV's active
jersey.

---

## Operations

The server is a backgrounded process; it does **not** survive a reboot on its
own. A watchdog cron keeps it alive.

- **Watchdog:** `~/.hermes/scripts/ctx_trace_watchdog.sh`, run by a `no_agent`
  cron every 5 minutes (job name "Context Trace Viewer watchdog").
  - Healthy (`/health` → 200): exits silently.
  - Down: kills the stale process **by listening port** (`ss -tlnp` → pid —
    the process argv is just `python3 server.py`, so `pkill -f` on the path does
    NOT match it), relaunches detached on `0.0.0.0`, polls health, prints one
    line only if it had to restart.

### Manual restart

```bash
bash ~/.hermes/scripts/ctx_trace_watchdog.sh   # restarts if down, silent if up
```

Or force a fresh start (e.g. after a code change):

```bash
PORT=32850
PIDS=$(ss -tlnpH "sport = :$PORT" | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u)
[ -n "$PIDS" ] && kill -9 $PIDS
cd /root/context-trace-viewer && nohup python3 server.py >/tmp/ctx-trace.log 2>&1 & disown
```

### Verify

```bash
curl -s http://127.0.0.1:32850/health                 # {"status":"ok","port":32850}
curl -s -o /dev/null -w "%{http_code}\n" \
     http://100.108.173.72:32850/                      # 200 (over Tailscale)
curl -s -o /dev/null -w "%{http_code}\n" \
     http://127.0.0.1:32850/canonical.css              # 200, active theme
```

### Notes / gotchas

- URL artifacts render live **only in the TV Electron client** — browser TV
  clients show a placeholder. The cloud `browser_*` tools time out booting it
  (Browserbase quirk); verify with `curl`, not a screenshot.
- TV's `/artifact/<id>/` route **404s** for URL artifacts (TV doesn't proxy the
  remote page). The live page is at our own `:32850`, which is why the copy-link
  button copies `http://<host>:32850/` directly.
- The link is **tailnet-only** — resolves from any device on Tailscale, not off
  it.
- Logs: `/tmp/ctx-trace.log`.

---

## Files

```
/root/context-trace-viewer/
├── server.py            # stdlib backend (state.db reader + theme proxy)
├── public/index.html    # vanilla-JS frontend
└── README.md            # this file

~/.hermes/scripts/ctx_trace_watchdog.sh   # 5-min keep-alive cron
```
