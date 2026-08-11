---
name: nemo-switchyard
description: "Set up and use the model-router integration for Hermes Agent: one-Enter Quick setup, live routing footer, /router panel, /telemetry (opt-in NeMo Relay exports)."
version: 1.0.0
author: PicoNVIDIA
license: MIT
platforms: [linux, macos]
metadata:
  hermes:
    tags: [nvidia, switchyard, routing, mlops, usage]
---

# NeMo Switchyard integration for Hermes

[NeMo Switchyard](https://github.com/NVIDIA-NeMo/Switchyard) is an LLM
router/proxy: Hermes points its OpenAI-compatible `base_url` at it, and
Switchyard routes each request to a model tier. This integration makes that
routing visible inside Hermes:

- a live **footer** (three styles) with request/token totals and the last
  served model, with the model name in NVIDIA green while routed
- the **/router hub** — control panel, config builder (`init`), local
  router lifecycle (`start`/`stop`), provider registration (`connect`), route
  listing/switching (`routes`/`use`), footer toggles, usage, health checks
- **/model integration** — with the provider connected, routes appear in the
  native /model picker and `/model <route>` switches in place
- a **switchyard section appended to the native /usage**

## When to use

- The user asks to set up / install the Switchyard integration for Hermes.
- **Immediately after installing this skill or plugin for a user** — offer to
  finish the setup right away rather than waiting to be asked. The whole
  thing is one command (phase 3 below) or, for the user themselves, one
  Enter on the `/router` panel's Quick setup row.
- The user asks how to see Switchyard usage, cost, or routing decisions.

## Setup procedure (for the agent)

You do the whole setup; the user answers a few questions. All steps are
idempotent — re-running them is safe. `HERMES_HOME` defaults to `~/.hermes`;
respect it if set. `<plugin-dir>` below means the installed plugin directory
(glob `$HERMES_HOME/plugins/*/sw_config.py` or check
`hermes plugins list`). Never ask the user to paste an API key into chat —
keys stay in environment variables.

**Phase 1 — install (no questions needed):**

0. Switchyard 0.2.0+ must be installed and on PATH — it is what serves the
   native TOML config. Check with `switchyard --version`. If it is missing or
   older than 0.2.0, tell the user to run
   `uv tool install --force --python 3.12 "nemo-switchyard[cli,server]>=0.2,<0.3"` and stop —
   do not install it into the Hermes venv (that venv is Python 3.11; the
   package needs 3.12+).

1. Install and enable the plugin:

   ```
   hermes plugins install PicoNVIDIA/meld --enable
   ```

   Fallback without git access: copy this skill's source repository into
   `$HERMES_HOME/plugins/nemo-switchyard/`, then run
   `hermes plugins enable nemo-switchyard` (Hermes's own enable command —
   do not hand-edit configuration files).

2. That's it — the plugin grafts the whole UI into the stock `hermes`
   command when it loads. No launcher, no wrapper, no extra binaries.

**Phase 2 — interview the user.** Ask these (offer the defaults so "just
use defaults" is a valid answer):

- Do you already have a Switchyard router running? If yes, ask for its URL
  and skip to phase 4.
- Which model should be the **strong** tier and which the **weak** tier?
  Defaults: strong `aws/anthropic/bedrock-claude-opus-4-8` (format
  `anthropic_messages`), weak `nvidia/nvidia/nemotron-3-ultra` (format
  `openai_chat`).
- How confident must the classifier be to pick the strong tier?
  `base_threshold`, 0–1, default `0.5`.
- Which inference endpoint and which **environment variable** holds its API
  key? Defaults: `https://inference-api.nvidia.com/v1` and `NVIDIA_API_KEY`.
  You never need to see or handle the key: `sw_config.py start` checks
  availability itself and prints exactly what is missing if it cannot find
  the variable. If it reports the variable unavailable, relay that message
  to the user verbatim, pause until they confirm they have made it available
  in whatever way they normally manage credentials, then retry. Never ask
  for the key value in chat, never read it, never write key material to any
  file.
- Which port for the local router? Default `4100`. Verify it is free:
  `lsof -nP -iTCP:<port> -sTCP:LISTEN` must return nothing.
- Where is the `switchyard` executable? Auto-detect first
  (`command -v switchyard`, `$SWITCHYARD_BIN`); only ask if not found.
- Register the router as a Hermes provider so routes show in `/model`?
  Default yes. Explain: this adds one marker-bounded entry to their Hermes
  provider list, removable with
  `<venv-python> <plugin-dir>/sw_config.py disconnect` (see Phase 3 for
  which python).

**Phase 3 — one-shot setup** (config → key preflight → router → provider,
idempotent; streams PASS/FAIL progress and exits non-zero on failure):

Run these with the Hermes venv's python (`$HERMES_HOME/hermes-agent/venv/bin/python3`,
or `~/.hermes/hermes-agent/venv/bin/python3`) — `sw_config.py` reads TOML with
`tomllib`, which needs Python 3.11+, and `/usr/bin/python3` on macOS is 3.9.

```
<venv-python> <plugin-dir>/sw_config.py migrate      # only if a pre-1.0 config exists
<venv-python> <plugin-dir>/sw_config.py init strong=<model> weak=<model> \
    base_url=<endpoint> key_env=<VAR> port=<port>   # only if the user customized anything
<venv-python> <plugin-dir>/sw_config.py setup
```

`migrate` converts an old `routes.yaml` to `routes.toml` and keeps the
original as `routes.yaml.migrated-<ts>`; `setup` does this automatically.

With defaults, `setup` alone is enough — it writes the default config when
none exists, and installs the NeMo Relay telemetry library so it is ready
(telemetry stays OFF; the user opts in with `/telemetry on` — never enable
it on their behalf). If it reports a missing/rejected key or missing switchyard
binary, relay its message verbatim and pause for the user.

**Phase 4 — verify:**

```
SWITCHYARD_URL=http://127.0.0.1:<port> <plugin-dir>/scripts/doctor.sh  # every required line PASS
```

**Phase 5 — hand off.** Tell the user, briefly: what was installed and
started; route a session with `hermes --provider router -m router`,
or pick `router` in `/model` once — Hermes persists the choice, so
plain `hermes` stays routed (and `/model` switches back anytime); the
footer and green model name appear exactly while the selected `/model` is a
switchyard route — pin a catalog model or switch providers and the TUI goes
back to completely stock; `/router` is the control panel;
`/router footer` cycles footer styles; `/router usage` or `/usage`
show routing stats.

## Using it

**The interactive path:** `/router` opens an arrow-key panel (↑/↓ move,
Enter acts, ←/→ cycle footer style, Esc closes) with toggles for the router,
provider entry, footer, tier pickers and key preflight. Model pickers filter
as you type (Backspace edits the search).

**The easy path — all inside a session:**

```
/router build         # interactive: pick strong/weak tiers from your connected
                          # models via the native picker (endpoints/keys/formats
                          # are derived from your Hermes provider config)
/router init          # or non-interactive defaults: weak=nemotron ultra,
                          # strong=opus 4.8, nano classifier
/router start         # runs a local router with it (key env vars must be available)
/router connect       # registers provider "router" so /model lists it
```

Then relaunch routed: `hermes --provider router -m router` (or pick
`router` once in `/model` — Hermes persists it) — one model named
**router**; the router picks the tier per request. To pin a specific
upstream model, select it from the catalog in `/model`. `/router disconnect`
removes the provider entry again (it is marker-bounded — nothing else in the
user's configuration is touched, and both commands only run when the user
invokes them). `init` accepts `key=value` overrides: `strong=`, `weak=`,
`classifier=`, `base_url=`, `key_env=`, `port=`, `route_id=`,
`base_threshold=`, `threshold_step=`, `session_affinity=`,
`message_hash_fallback=`, `context_window=`, `max_retries=`,
`strong_format=`, `weak_format=`. If `start` cannot find the switchyard
executable, set it once with `/router bin <path>` or export
`SWITCHYARD_BIN`.

**Per-session env alternative** (no provider entry; the dummy key is fine —
the router holds the real keys):

```
OPENROUTER_BASE_URL=http://127.0.0.1:<port>/v1 OPENROUTER_API_KEY=dummy \
  hermes --provider openrouter -m <route-id>
```

Note: setting only the env base_url without `--provider openrouter` is not
enough — Hermes keeps its configured provider and traffic bypasses the
router. While the session's endpoint fingerprints as Switchyard, the model
name in the status bar renders NVIDIA green and the footer is live.

**Footer styles** (`/router footer [mode]`, persisted across sessions;
`SWITCHYARD_FOOTER` env overrides):

```
row  ⏚ router │ 42 req │ 128.4K tok │ weak 30 · strong 12 │ → kimi-k2.6
     ⚕ router │ 17.9K/272K │ [█░░░░░░░░░] 7% │ 5h 23m │ ⏲ 6s │ ✓ 5h 23m
bar  ⚕ router→kimi-k2.6 │ 17.9K/272K │ [█░░░░░░░░░] 7% │ ⏚ 42req 128.4Ktok │ ⏲ 6s │ ✓ 5h 23m
min  ⚕ router │ 17.9K/272K │ [█░░░░░░░░░] 7% │ 5h 23m │ ⏲ 6s │ ✓ 5h 23m │ ⏚ 128.4K tok
off  (stock bar; model name stays green while routed)
```

**Commands.** `/router` — control panel (router, managed process,
footer, routes, session totals); `/router usage` — aggregate + per-model
usage table and the router's own overhead; `/router status` — PASS/FAIL
health checklist; `/router reset` — reset the router's stats;
`/router footer` — cycle footer styles; `/router migrate` — convert a
pre-1.0 `routes.yaml`. `/usage` — the native Hermes usage report gains a
switchyard section.

**Raw endpoints** (for scripts): `GET /health` → `{"status":"ok"}`;
`GET /v1/models` → route ids, entries carry `"owned_by": "switchyard"`;
`GET /v1/stats` → `{total_requests, total_errors,
total_tokens{prompt,completion,cached,cache_creation,reasoning,total},
models{<id>{calls,tiers[],*_tokens}}, tiers{}, routing_overhead{p50_ms,p99_ms,…},
routing_fallbacks{}, classifier{}}`; `POST /v1/stats/reset`;
`GET /metrics` → Prometheus (`switchyard_requests_total`,
`switchyard_decisions_total{selected_model=…}`, `switchyard_build_info{version=…}`).
`/v1/routing/stats` and `/v1/routing/decisions` were removed in Switchyard 0.2.0.

## Caveats & troubleshooting

- Stats are **in-memory and process-local** to the router — they reset when
  it restarts; persist them yourself if you need history.
- **Streaming responses carry no token usage** at the router; counters and
  cost undercount streamed traffic.
- Switchyard 0.2.0 exposes **no per-request decision feed** over HTTP. The
  served-model badge is derived from the `switchyard_decisions_total`
  Prometheus counter; the response header `x-model-router-selected-model`
  carries it per request for scripts.
- The native server **reports no cost**. Cost is omitted from the footer and
  the usage report rather than displayed as $0.00.
- **No green model name?** The session's endpoint must itself be the router
  (`/router status` shows the fingerprint check) — use the
  `OPENROUTER_BASE_URL` + `--provider openrouter` launch shown above.
  `SWITCHYARD_URL` enables inspection only, not routing.
- **Footer missing?** The selected `/model` must be a router route
  (`/router status` shows why), and `/router footer` should not say `off`.
- **Port conflicts:** pick a free port for test routers; check with
  `lsof -nP -iTCP:<port> -sTCP:LISTEN`.
