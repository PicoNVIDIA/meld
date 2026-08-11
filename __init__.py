"""NeMo Switchyard integration for Hermes Agent.

Registers the /router command hub (/switchyard alias) and /telemetry,
and bundles the nemo-switchyard skill. The TUI footer itself lives in
nvhermes_cli.py and is grafted onto HermesCLI at load, so the stock `hermes`
command renders it (dormant unless the session routes through Switchyard).
"""
from __future__ import annotations

import sys
from pathlib import Path

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

import sw_config
import sw_settings
import sw_telemetry
import switchyard_client as swc

_NOT_FOUND_HINT = (
    "no router detected.\n"
    "  · build a config:  /router init          (ultra=weak, opus=strong defaults)\n"
    "  · migrate an old config:  /router migrate  (routes.yaml → routes.toml)\n"
    "  · start a router:  /router start\n"
    "  · connect + relaunch:  /router connect, then hermes --provider router -m router\n"
    "  · or set SWITCHYARD_URL for inspection without routing\n"
    "  · checks: /router status"
)

_HELP = """\
/router                control panel (this overview)
/router build [k=v]    interactive builder — pick strong/weak tiers from your connected models
/router init [k=v]     non-interactive config with defaults
/router migrate        convert an old routes.yaml to the native routes.toml
/router start|stop     run/stop a local router with that config
/router connect [url]  register the router as a hermes provider (shows in /model picker)
/router disconnect     remove that provider entry again
/router routes         list the configured routes
/router use <route>    switch this session to a route (also: /model <route>)
/router footer [m]     toggle footer style (row → bar → min → off), or set one
/router usage          usage totals + routing overhead
/router telemetry      NeMo Relay telemetry: status, on, off  (also /telemetry)
/router reset          reset the router's stats
/router status         PASS/FAIL health checklist
/router bin <path>     remember where the router executable lives
/router logs [n]       tail the router log
/router preset …       save/list/apply named tier configs
/router uninstall      stop + disconnect + remove generated config
/telemetry             relay telemetry: status · sessions · view <n> · on · off
init keys: strong= weak= classifier= base_url= key_env= port= route_id= base_threshold= threshold_step= session_affinity= message_hash_fallback= context_window= max_retries= strong_format= weak_format="""


def register(ctx):
    g, d, b, r = swc.GREEN, swc.DIM, swc.BOLD, swc.RST

    # Graft the footer onto HermesCLI itself so the stock `hermes` command
    # renders it (dormant unless the session routes through Switchyard).
    try:
        import nvhermes_cli
        nvhermes_cli.graft()
    except Exception:
        pass

    # Telemetry env: when the user has opted in, inject the relay export
    # config before the nemo_relay plugin's lazy runtime reads os.environ
    # (its first hook fires after plugin registration, so this is early
    # enough). No-op unless /telemetry on was chosen.
    try:
        sw_telemetry.apply_env_from_settings()
    except Exception:
        pass

    def _cli_ref():
        try:
            return ctx._manager._cli_ref
        except Exception:
            return None

    def _session_base_url():
        ref = _cli_ref()
        if ref is None:
            return None
        url = getattr(ref, "base_url", None)
        if url:
            return url
        return getattr(getattr(ref, "agent", None), "base_url", None)

    def _find_root():
        return swc.resolve_url(_session_base_url())

    def _load_settings():
        try:
            import json
            data = json.loads((_DIR / "settings.json").read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_setting(key, value):
        import json
        path = _DIR / "settings.json"
        data = _load_settings()
        data[key] = value
        path.write_text(json.dumps(data, indent=2))

    # ── subcommand handlers ────────────────────────────────────────────────
    def _panel():
        ref = _cli_ref()
        root = _find_root()
        routed = ref is not None and getattr(ref, "_sw_active", False)
        lines = [f"{g}{b}⏚ router{r}"]
        lines.append(f"  endpoint  {root or 'not detected'}"
                     + (f"  {g}● routed{r}" if routed else (f"  {d}(inspection only — session not routed){r}" if root else "")))
        state = sw_config.router_state()
        if state:
            flag = f"{g}running{r}" if state.get("running") else "stopped"
            lines.append(f"  managed   {flag}  {d}pid {state.get('pid')} · port {state.get('port')} · {state.get('config')}{r}")
            if state.get("legacy"):
                lines.append(f"  config    {d}running on the old routes.yaml — "
                             f"/router migrate, then restart{r}")
        lines.append(f"  footer    {sw_settings.load_mode()}  {d}(/router footer to cycle){r}")
        if ref is not None:
            lines.append(f"  route     {getattr(ref, 'model', None) or '-'}")
        if root:
            rts, default = swc.routes(root, types=sw_config.route_types())
            if rts:
                names = " · ".join(
                    ("%s%s%s" % (b, rt["id"], r)) + (f" {d}(default){r}" if rt["id"] == default else "")
                    for rt in rts)
                lines.append(f"  routes    {names}")
            st = swc.stats(root)
            if st:
                cost = swc.total_cost(st)
                lines.append(f"  session   {st.get('total_requests', 0)} req · "
                             f"{swc.fmt_tokens((st.get('total_tokens') or {}).get('total'))} tok"
                             + (f" · {swc.fmt_cost(cost)}" if cost is not None else ""))
        lines.append(f"{d}{_HELP}{r}")
        return "\n".join(lines)

    def _status_report():
        lines = [f"{g}{b}── router status ──{r}"]

        def check(ok, label, optional=False):
            mark = f"{g}PASS{r}" if ok else (f"{d}  — {r}" if optional else "FAIL")
            lines.append(f"  {mark}  {label}")

        ref = _cli_ref()
        check(True, "plugin loaded (/router registered)")
        session_url = _session_base_url()
        root = _find_root()
        routed = (ref is not None and getattr(ref, "_sw_active", False)) or (
            bool(session_url) and swc.detect(session_url) is not None
        )
        check(root is not None, f"router reachable ({root or 'none found'})")
        if root:
            check(swc.health_ok(root), f"health ok at {root}/health")
            check(swc.stats(root) is not None, "stats endpoint (/v1/stats)")
            check(swc.metrics_text(root) is not None, "prometheus metrics (/metrics)",
                  optional=True)
        check(routed, "router model selected — UX active (green model name, footer)", optional=True)
        check(ref is not None and hasattr(ref, "_sw_switch_route"),
              "footer grafted into this session", optional=True)
        ok_bin, ver = sw_config.switchyard_ok(sw_config.find_switchyard_bin())
        check(ok_bin or sw_config.find_server_bin() is not None,
              f"switchyard {ver or 'not found'} (need 0.2.0+ for native TOML)")
        # A config that exists but does not parse would otherwise show a green
        # config row and zero upstream rows — preflight() returns [] for it,
        # so the loop below never runs and nothing says why.
        cfg_exists = sw_config.CONFIG_PATH.exists()
        parse_error = ""
        if cfg_exists:
            try:
                parse_error = sw_config.read_config_opts(
                    sw_config.CONFIG_PATH).get("_parse_error", "")
            except Exception as exc:
                parse_error = f"could not read {sw_config.CONFIG_PATH}: {exc}"
        check(cfg_exists and not parse_error,
              parse_error or f"native config at {sw_config.CONFIG_PATH}")
        if sw_config.LEGACY_YAML_PATH.exists():
            check(False, "old routes.yaml present — run /router migrate")
        if cfg_exists and not parse_error:
            try:
                for res in sw_config.preflight():
                    label = f"upstream key ${res['key_env']} at {res['base_url']}"
                    if res["status"] == 200:
                        check(True, label)
                    elif res["status"] in (401, 403, "missing"):
                        check(False, f"{label} (HTTP {res['status']})" if res["status"] != "missing"
                              else f"{label} — no value set")
                    else:
                        check(False, f"{label} — unreachable", optional=True)
            except Exception:
                pass
        lines.append(f"  {d}footer mode: {sw_settings.load_mode()}{r}")
        return "\n".join(lines)

    def _usage():
        root = _find_root()
        if root is None:
            return _NOT_FOUND_HINT
        return swc.render_usage(root, swc.stats(root))

    def _reset():
        root = _find_root()
        if root is None:
            return _NOT_FOUND_HINT
        if swc.reset(root) is not None:
            return f"router stats reset at {root}"
        return f"reset failed — POST {root}/v1/stats/reset not available"

    def _routes():
        root = _find_root()
        if root is None:
            return _NOT_FOUND_HINT
        rts, default = swc.routes(root, types=sw_config.route_types())
        if not rts:
            return f"no configured routes advertised at {root}/v1/models"
        ref = _cli_ref()
        current = getattr(ref, "model", None) if ref else None
        lines = [f"{g}{b}── routes at {root} ──{r}"]
        for rt in rts:
            mark = f"{g}▶{r}" if rt["id"] == current else " "
            suffix = f" {d}(default){r}" if rt["id"] == default else ""
            ctxw = swc.fmt_tokens(rt.get("context_window")) if rt.get("context_window") else "?"
            lines.append(f"  {mark} {b}{rt['id']:<20}{r} {d}{rt['type']:<14} ctx {ctxw}{r}{suffix}")
        lines.append(f"{d}switch with /router use <route> (or /model <route>){r}")
        return "\n".join(lines)

    def _use(route):
        if not route:
            return "usage: /router use <route> — see /router routes"
        ref = _cli_ref()
        if ref is None or not hasattr(ref, "_sw_switch_route"):
            return "route switching needs a session routed through the router"
        return ref._sw_switch_route(route)

    def _footer(mode):
        current = sw_settings.load_mode()
        if not mode:
            order = list(sw_settings.MODES)
            mode = order[(order.index(current) + 1) % len(order)]
        if mode == "status":
            return f"footer mode: {current}  (styles: row · bar · min · off)"
        if mode not in sw_settings.MODES:
            return f"unknown mode {mode!r} — pick one of: row, bar, min, off (or 'status')"
        sw_settings.save_mode(mode)
        ref = _cli_ref()
        applied = False
        if ref is not None:
            ref._sw_footer_mode = mode
            try:
                ref._invalidate()
            except Exception:
                pass
            applied = True
        note = "" if applied else " (persisted — applies to the next session)"
        return f"footer → {mode}{note}"

    def _init(raw):
        opts, unknown = sw_config.parse_kv(raw)
        if unknown:
            return ("unrecognized: " + " ".join(unknown)
                    + "\nknown keys: " + " ".join(sorted(sw_config.KNOWN_KEYS)) + " (key=value)")
        try:
            path = sw_config.write_config(opts)
        except sw_config.ConfigError as exc:
            return f"not written — {exc}"
        _save_setting("router_port", int(opts["port"]))
        route = opts["route_id"]
        return (
            f"{g}{b}✓ wrote {path}{r}\n"
            f"  one model: {b}{route}{r} {d}— {opts['classifier'].rsplit('/', 1)[-1]} picks between"
            f" {opts['strong'].rsplit('/', 1)[-1]} (strong) and {opts['weak'].rsplit('/', 1)[-1]} (weak){r}\n"
            f"  key: read from ${opts['key_env']} at router start (only the variable NAME is written)\n"
            f"  next: {b}/router start{r} → {b}/router connect{r} → relaunch with"
            f" {b}hermes --provider router -m {route}{r}"
        )

    def _connect(raw):
        url = raw.strip()
        if not url:
            state = sw_config.router_state()
            if state and state.get("running"):
                url = f"http://127.0.0.1:{state['port']}/v1"
            else:
                root = _find_root()
                url = (root + "/v1") if root else ""
        if not url:
            return "no router url given and none detected — /router connect <url>"
        root = swc.detect(url)
        if root is None:
            return (f"{url} does not fingerprint as a router "
                    f"(is it up yet? it binds in under a second — /router logs)")
        rts, _default = swc.routes(root)
        ids = [rt["id"] for rt in rts]
        ok, msg = sw_config.connect_provider(root + "/v1", ids)
        if not ok:
            return msg
        return (
            f"{g}{b}✓ {msg}{r}\n"
            f"  provider {b}router{r} → {root}/v1  {d}routes: {', '.join(ids) or '-'}{r}\n"
            f"  · new sessions: {b}hermes --provider router -m {ids[0] if ids else '<route>'}{r}\n"
            f"  · the /model picker now lists these under {b}Router{r}\n"
            f"  · undo anytime: {b}/router disconnect{r}"
        )

    def _disconnect():
        ok, msg = sw_config.disconnect_provider()
        return (f"{g}✓ {msg}{r}" if ok else msg)

    def _start(raw):
        settings = _load_settings()
        bin_path = sw_config.find_switchyard_bin(settings)
        if not bin_path and not sw_config.find_server_bin(settings):
            return ("router executable not found — set it once with "
                    "/router bin <path> (or export SWITCHYARD_BIN)")
        cfg = Path(raw.strip()) if raw.strip() else sw_config.CONFIG_PATH
        if not cfg.exists():
            if cfg == sw_config.CONFIG_PATH and sw_config.LEGACY_YAML_PATH.exists():
                ok, msg = sw_config.migrate_legacy()
                if not ok:
                    return msg
            else:
                return f"no config at {cfg} — run /router init first"
        keys = sw_config.config_key_envs(cfg)
        key_env = keys[0] if keys else sw_config.DEFAULTS["key_env"]
        port = sw_config.DEFAULTS["port"]
        stored_port = settings.get("router_port")
        if stored_port:
            port = str(stored_port)
        ok, msg = sw_config.start_router(bin_path, cfg, port, key_env)
        return (f"{g}{msg}{r}" if ok else msg)

    def _bin(raw):
        p = raw.strip()
        if not p:
            found = sw_config.find_switchyard_bin(_load_settings())
            return f"router bin: {found or 'not set'} — set with /router bin <path>"
        if not Path(p).exists():
            return f"no file at {p}"
        _save_setting("switchyard_bin", p)
        return f"✓ router bin → {p}"

    # ── dispatch ───────────────────────────────────────────────────────────
    def _handle_switchyard(raw_args=""):
        raw = (raw_args or "").strip()
        cmd, _, rest = raw.partition(" ")
        cmd, rest = cmd.lower(), rest.strip()
        if cmd == "":
            ref = _cli_ref()
            if ref is not None and hasattr(ref, "_sw_open_menu"):
                try:
                    ref._sw_open_menu()
                    return "⏚ ↑/↓ move · Enter select · ←/→ cycle footer · Esc close   (/router panel for text)"
                except Exception:
                    pass
            return _panel()
        if cmd == "panel":
            return _panel()
        if cmd in ("help", "-h", "--help"):
            return _HELP
        if cmd == "status":
            return _status_report()
        if cmd == "usage":
            return _usage()
        if cmd == "telemetry":
            return _handle_telemetry(rest)
        if cmd == "reset":
            return _reset()
        if cmd == "routes":
            return _routes()
        if cmd == "use":
            return _use(rest)
        if cmd == "footer":
            return _footer(rest.lower())
        if cmd == "build":
            ref = _cli_ref()
            fn = getattr(ref, "_sw_start_builder", None) if ref is not None else None
            if fn is None:
                return "the interactive builder needs a TUI session with the plugin loaded"
            return fn(rest)
        if cmd == "init":
            return _init(rest)
        if cmd == "migrate":
            return sw_config.migrate_legacy()[1]
        if cmd == "connect":
            return _connect(rest)
        if cmd == "disconnect":
            return _disconnect()
        if cmd == "start":
            return _start(rest)
        if cmd == "stop":
            ok, msg = sw_config.stop_router()
            return (f"{g}{msg}{r}" if ok else msg)
        if cmd == "bin":
            return _bin(rest)
        if cmd == "logs":
            return sw_config.tail_log(rest or 20)
        if cmd == "preset":
            sub, _, arg2 = rest.partition(" ")
            if sub == "save":
                return sw_config.preset_save(arg2)[1]
            if sub in ("", "list"):
                return sw_config.preset_list()
            return sw_config.preset_load(sub)[1]
        if cmd == "uninstall":
            ok, out = sw_config.uninstall()
            return "\n".join(out)
        return f"unknown subcommand {cmd!r}\n{_HELP}"

    def _handle_telemetry(raw_args=""):
        arg = (raw_args or "").strip().lower()
        if arg in ("on", "off"):
            enabled = sw_telemetry.plugin_enabled()
            if (arg == "on") == enabled:
                return f"telemetry already {arg}"
            if arg == "on" and sw_telemetry.state() == "no-lib":
                return "relay library not installed in the hermes venv — install it first"
            ok, msg = sw_telemetry.toggle()
            return msg
        if arg.startswith("view"):
            return sw_telemetry.view_report(arg[4:].strip(), g, d, b, r)
        if arg == "sessions":
            return sw_telemetry.sessions_report(g, d, b, r)
        if arg in ("", "status"):
            return sw_telemetry.status_report(g, d, b, r)
        return "usage: /telemetry [status|sessions|view <n>|on|off]"

    ctx.register_command(
        "router",
        _handle_switchyard,
        description="Model-router control panel: routes, footer toggles, usage, config builder, start/stop",
        args_hint="[build|init|migrate|start|stop|connect|routes|use|footer|usage|status|reset|bin]",
    )
    ctx.register_command(
        "switchyard",
        _handle_switchyard,
        description="Alias of /router",
    )
    ctx.register_command(
        "telemetry",
        _handle_telemetry,
        description="NeMo Relay telemetry: status, sessions, on, off (opt-in)",
        args_hint="[status|sessions|on|off]",
    )

    # Tab/typing completion for our subcommands — same dropdown the built-in
    # commands get. SUBCOMMANDS is a live module-level dict the completer
    # reads per keystroke, but it is only pre-populated from the native
    # command registry, so plugin commands must extend it at load.
    try:
        from hermes_cli.commands import SUBCOMMANDS
        _router_subs = ["build", "init", "migrate", "start", "stop", "restart",
                        "connect", "disconnect", "routes", "use", "footer", "usage",
                        "reset", "status", "logs", "preset", "telemetry", "bin",
                        "panel", "uninstall"]
        SUBCOMMANDS["/router"] = _router_subs
        SUBCOMMANDS["/switchyard"] = _router_subs
        SUBCOMMANDS["/telemetry"] = ["status", "sessions", "view", "on", "off"]
    except Exception:
        pass

    try:
        ctx.register_skill(
            "nemo-switchyard",
            _DIR / "nemo-switchyard" / "SKILL.md",
            description="Set up and use the NeMo Switchyard integration for Hermes",
        )
    except Exception:
        pass
