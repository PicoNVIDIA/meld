# meld — NeMo Switchyard × Hermes Agent

> **Agents:** installing this for a user? Follow [AGENTS.md](AGENTS.md) —
> finish the setup in one command, don't stop at the install.

Live [NeMo Switchyard](https://github.com/NVIDIA-NeMo/Switchyard) routing
visibility inside [Hermes Agent](https://github.com/NousResearch/hermes-agent) —
in the stock `hermes` command, no wrapper needed: a live footer with
request/token/cost totals and the served model, the `/router` hub, a
switchyard section in the native `/usage`, and the model name in NVIDIA green.
The whole UX appears exactly while your `/model` is a switchyard route — pin
a catalog model or switch providers and the TUI is completely stock again.

## Quick start

### Requirements

Switchyard **0.2.0 or newer**, installed in its own Python 3.12+ environment:

```bash
uv tool install --force --python 3.12 "nemo-switchyard[cli,server]>=0.2,<0.3"
```

It cannot be installed into the Hermes venv, which is Python 3.11. meld finds
it on `PATH`, via `$SWITCHYARD_BIN`, or via `/router bin <path>`.

```bash
hermes skills install PicoNVIDIA/meld/nemo-switchyard --category mlops   # the self-setup skill
# then tell your agent: "set up the switchyard integration"
```

Or install directly — first run is one Enter:

```bash
hermes plugins install PicoNVIDIA/meld --enable
hermes                  # → "/router" → Enter on the Quick setup row
```

Quick setup does everything (writes the default config, probes your keys,
starts the router, registers the provider, readies the NeMo Relay telemetry
library — telemetry stays off until `/telemetry on`) with live progress in
the panel.
Prefer choosing your own tiers first? `/router build` walks you through
searchable pickers; `start`/`connect` remain as individual steps.

`/router build` walks you through Hermes's native model picker twice —
strong tier, then weak — listing only connected providers Switchyard can call
directly (API-key based; OAuth providers are skipped with a note). Each pick
is translated into a Switchyard target automatically: endpoint URL, key env
var, and wire format come from your Hermes provider config, so mixing (say)
an NVIDIA NIM strong tier with an OpenRouter weak tier just works.

then relaunch routed: `hermes --provider router -m router`, or just
pick `router` in `/model` once (Hermes persists it) — one model named
**router**, it picks the tier per request. Pin a specific
upstream anytime by choosing it from the catalog in `/model`;
`/router disconnect` undoes the provider entry.
(Per-session env alternative, no provider entry:
`OPENROUTER_BASE_URL=http://127.0.0.1:<port>/v1 OPENROUTER_API_KEY=dummy
hermes --provider openrouter -m router`.)

## The /router hub

`/router` opens an **interactive panel** — ↑/↓ to move, Enter to act,
←/→ to cycle the footer style, Esc to close: toggle the router on/off,
connect/disconnect the provider, re-pick the strong/weak tiers (searchable),
run the key preflight, route the session. In the model pickers, **just type
to search** (🔎 shows in the title, Backspace edits) — 100+ models filter to
a handful in a few keystrokes.

```
/router                interactive panel (text version: /router panel)
/router build [k=v]    interactive tier picker over your connected models
/router init [k=v]     non-interactive config (strong= weak= classifier= base_url= key_env= port= …)
/router migrate        convert a pre-1.0 routes.yaml to the native routes.toml
/router start|stop     manage a local router process
/router connect [url]  add the provider entry (marker-bounded; disconnect removes it)
/router routes|use     list routes / switch this session
/router footer [m]     cycle or set footer style
/router usage|status   usage report / PASS-FAIL health checks
/router logs|preset    tail the router log / named tier configs
/router uninstall      stop + disconnect + remove generated config
/telemetry             opt-in NeMo Relay telemetry: status · sessions · view · on/off
```

Any agent that can run shell commands can perform the setup — point it at
[`nemo-switchyard/SKILL.md`](nemo-switchyard/SKILL.md) (agentskills.io format).

## Footer styles

Switch live with `/router footer` — no argument cycles the styles (persisted; `row` is default):

```
row  ⏚ router │ 42 req │ 128.4K tok │ weak 30 · strong 12 │ → kimi-k2.6
     ⚕ router │ 17.9K/272K │ [█░░░░░░░░░] 7% │ 5h 23m │ ⏲ 6s │ ✓ 5h 23m

bar  ⚕ router→kimi-k2.6 │ 17.9K/272K │ [█░░░░░░░░░] 7% │ ⏚ 42req 128.4Ktok │ ⏲ 6s │ ✓ 5h 23m

min  ⚕ router │ 17.9K/272K │ [█░░░░░░░░░] 7% │ 5h 23m │ ⏲ 6s │ ✓ 5h 23m │ ⏚ 128.4K tok
```

Switchyard 0.2.0 reports no cost; the cost segment appears only when the
router provides one.

## What's in the box

| Path | Purpose |
|---|---|
| `plugin.yaml`, `__init__.py` | Hermes plugin: `/router` hub + aliases, bundled skill, footer graft |
| `switchyard_client.py` | stdlib client: fingerprinting, stats + prometheus metrics, shared renderer |
| `sw_config.py` | config builder + router lifecycle (also a shell CLI for agents) |
| `sw_host.py` | detached host for the native TOML deployment (`switchyard_rust.server.Server`) |
| `nvhermes_cli.py` | the TUI: footer, panel, pickers, grafted onto HermesCLI at load |
| `scripts/doctor.sh` | PASS/FAIL install & router checks (exit 0 = healthy) |
| `nemo-switchyard/SKILL.md` | self-setup skill: agents follow it to install and verify |

## Health & updates

```bash
scripts/doctor.sh          # or /router status inside a session
hermes plugins update      # pull the latest plugin
hermes skills update       # pull the latest skill
```

Notes: everything lives in plain `hermes` — the plugin grafts the UI onto
the CLI at load, and it stays dormant unless your `/model` is a router
route. Router stats are in-memory — they reset with the router — and
per-request routing decisions are no longer exposed over HTTP by Switchyard
0.2.0; the footer's served-model badge is derived from the Prometheus
decision counter. Streaming responses carry no token usage.

# Changelog

- 0.1.0 — initial release: footer (row/bar/min/off), /nvusage, /nvfooter, self-setup skill
- 0.2.0 — /router hub: control panel, config builder (init), router start/stop, provider connect (routes in /model picker), route switching
- 0.2.1 — agent-driven setup: sw_config.py shell CLI (init/start/stop/connect/disconnect/status), interview-style SKILL.md, key fallback to ~/.hermes/.env for env-scrubbed agent shells
- 0.3.0 — one model ("switchyard") instead of auto/strong/weak; footer grafted into plain hermes at plugin load (nvhermes wrapper now optional)
- 0.3.1 — UX gated on the selected /model being a switchyard route, re-checked live: pin a catalog model or switch providers and the TUI is stock again; /model switchyard brings it back
- 0.4.0 — /router build: interactive tier picker over your connected Hermes providers (native /model picker UI); per-tier endpoints/keys/formats in the generated config; multi-key router start
- 0.5.0 — interactive everything: /router opens an arrow-key panel (footer/router/provider toggles, tier pickers, preflight); type-to-search in model pickers; single-tier edits keep the rest of the config
- 0.6.0 — first-run in one Enter: Quick setup row in the panel (config → keys → router → provider with live progress), sw_config.py setup one-shot for agents, one-time install hint
- 0.7.0 — de-brand pass: generic "Router" UI (panel, footer, hint), /router as primary command (/switchyard, /nvusage, /nvfooter aliases), default route/provider renamed to `router`
- 0.8.0 — audit sweep: render-path and panel I/O caching, deny-list-aware enablement everywhere, classifier follow-up on panel save, Save now applies (preflight-gated restart), parallel+cached builder probes, width-correct panel borders; new: /router uninstall · logs · preset, /telemetry view (ATIF trajectory summary), telemetry event breakdown + /usage telemetry section, doctor telemetry checks
- 0.9.0 — simplification + fresh-system install: legacy nvhermes wrapper removed (files, subclass, launcher; the graft is the only path), /nvusage and /nvfooter retired, setup auto-installs the router package (nemo-switchyard[server]) into the hermes venv when missing (Linux wheels; macOS gets exact instructions)
- 1.0.0 — native Switchyard 0.2.0: config is now TOML (`~/.hermes/switchyard/routes.toml`, auto-migrated from routes.yaml), the router is hosted through the native server instead of the deprecated `switchyard serve` path, stats read /v1/stats, per-decision polling replaced by the Prometheus decision counter, cost is omitted rather than shown as $0.00, health wait 75s → 10s
