#!/usr/bin/env bash
# doctor.sh — PASS/FAIL checks for the nemo-switchyard Hermes integration.
# Exits 0 when all required checks pass. Router checks run against
# $SWITCHYARD_URL (default http://127.0.0.1:4100) and are skipped, not failed,
# when no router is up. Read-only: it never starts, stops or validates
# anything.
set -u

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
URL="${SWITCHYARD_URL:-http://127.0.0.1:4100}"
URL="${URL%/}"; URL="${URL%/v1}"
fail=0

pass() { printf 'PASS  %s\n' "$1"; }
failf() { printf 'FAIL  %s\n' "$1"; fail=1; }
info() { printf 'INFO  %s\n' "$1"; }

if command -v hermes >/dev/null 2>&1; then pass "hermes on PATH"; else failf "hermes on PATH"; fi

plugin_dir=""
for cand in "$HERMES_HOME"/plugins/*/sw_config.py; do
  if [ -f "$cand" ]; then plugin_dir="$(dirname "$cand")"; break; fi
done
if [ -n "$plugin_dir" ]; then
  pass "plugin installed ($plugin_dir)"
else
  failf "plugin installed under $HERMES_HOME/plugins (hermes plugins install PicoNVIDIA/meld --enable)"
fi

if hermes plugins list 2>/dev/null | grep -a "nemo-switchyard" | grep -v "not enabled" | grep -q "enabled"; then
  pass "plugin enabled"
else
  failf "plugin enabled (hermes plugins enable nemo-switchyard — note: a plugins.disabled deny-list entry wins)"
fi

if curl -fsS -m 2 "$URL/health" 2>/dev/null | grep -q '"ok"'; then
  pass "router reachable at $URL"
  if curl -fsS -m 2 "$URL/v1/models" 2>/dev/null | grep -q '"owned_by": *"switchyard"'; then
    pass "fingerprint (owned_by: switchyard)"
  else
    failf "fingerprint (owned_by: switchyard in $URL/v1/models)"
  fi
  if curl -fsS -m 2 "$URL/v1/stats" >/dev/null 2>&1; then
    pass "stats endpoint (/v1/stats)"
  else
    failf "stats endpoint (/v1/stats)"
  fi
  if curl -fsS -m 2 "$URL/metrics" 2>/dev/null | grep -q '^switchyard_build_info'; then
    ver=$(curl -fsS -m 2 "$URL/metrics" | sed -n 's/.*switchyard_build_info{version="\([^"]*\)".*/\1/p' | head -1)
    pass "prometheus metrics (/metrics) — switchyard ${ver:-?}"
  else
    info "prometheus metrics unavailable — optional"
  fi
else
  info "no router at $URL — router checks skipped (set SWITCHYARD_URL or start one)"
fi

SWDIR="$HERMES_HOME/switchyard"
if [ -f "$SWDIR/routes.toml" ]; then
  # Existence is not health: an unparseable config passes -f and then the
  # router refuses to start, so the gate has to actually load it.
  cfgpy=""
  for cand in "$HERMES_HOME/hermes-agent/venv/bin/python3" "$(command -v python3 2>/dev/null)"; do
    [ -x "$cand" ] || continue
    if "$cand" -c 'import tomllib' 2>/dev/null; then cfgpy="$cand"; break; fi
  done
  if [ -z "$cfgpy" ]; then
    info "native config present, not parsed (no python with tomllib)"
  elif cfgerr="$("$cfgpy" -c 'import sys,tomllib; tomllib.load(open(sys.argv[1],"rb"))' "$SWDIR/routes.toml" 2>&1)"; then
    pass "native config ($SWDIR/routes.toml)"
  else
    failf "native config is not valid TOML — $(printf '%s' "$cfgerr" | tail -1)"
  fi
elif [ -f "$SWDIR/routes.yaml" ]; then
  failf "config is still the pre-1.0 routes.yaml — run: /router migrate"
else
  info "no router config yet — /router → Quick setup"
fi

# Resolve the binary meld itself would run, not just the PATH one: mirrors
# sw_config.find_switchyard_bin() — settings['switchyard_bin'] > $SWITCHYARD_BIN
# > PATH > the hermes venv, first candidate that exists wins. Looking only at
# PATH made doctor keep failing after the user followed doctor's own remedy
# (/router bin <path>, or SWITCHYARD_BIN) while an older switchyard sat on PATH.
# The settings.json consulted is the one next to the sw_config.py in play: the
# installed plugin's if there is one (that is the copy hermes imports),
# otherwise this script's own checkout.
self_dir="$(cd -- "$(dirname -- "$0")/.." 2>/dev/null && pwd)"
settings_file=""
for d in "$plugin_dir" "$self_dir"; do
  if [ -n "$d" ] && [ -f "$d/sw_config.py" ] && [ -f "$d/settings.json" ]; then
    settings_file="$d/settings.json"; break
  fi
done

settings_bin() {
  [ -n "$settings_file" ] || return 0
  local py="" cand
  for cand in "$HERMES_HOME/hermes-agent/venv/bin/python3" "$(command -v python3 2>/dev/null)"; do
    if [ -x "$cand" ]; then py="$cand"; break; fi
  done
  if [ -n "$py" ]; then
    "$py" -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get("switchyard_bin") or "")
except Exception: print("")' "$settings_file" 2>/dev/null
  else
    sed -n 's/.*"switchyard_bin"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$settings_file" | head -1
  fi
}

sy=""
for cand in "$(settings_bin)" "${SWITCHYARD_BIN:-}" "$(command -v switchyard 2>/dev/null)" \
            "$HERMES_HOME/hermes-agent/venv/bin/switchyard"; do
  if [ -n "$cand" ] && [ -e "$cand" ]; then sy="$cand"; break; fi
done

if [ -n "$sy" ]; then
  # No `v=$(...)` guard here: the pipeline exits 0 through head even when grep
  # matches nothing, so an empty $v has to be failed explicitly.
  v=$("$sy" --version 2>&1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)
  case "$v" in
    "") failf "switchyard at $sy reported no version — \`$sy --version\` must print 0.2.0+";;
    0.0.*|0.1.*) failf "switchyard $v at $sy is too old — need 0.2.0+ (native TOML)";;
    *) pass "switchyard $v ($sy)";;
  esac
else
  info "switchyard not found (settings.json, \$SWITCHYARD_BIN, PATH, hermes venv) — /router bin <path> or export SWITCHYARD_BIN"
fi

if command -v switchyard-server >/dev/null 2>&1; then
  info "standalone switchyard-server present — config validation via --dry-run available"
else
  info "standalone switchyard-server not installed (optional: cargo install --locked switchyard-server)"
fi

# telemetry (optional, opt-in)
HPY="$HERMES_HOME/hermes-agent/venv/bin/python3"
if [ -x "$HPY" ] && "$HPY" -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('nemo_relay') else 1)" 2>/dev/null; then
  pass "telemetry library present (optional)"
  if hermes plugins list 2>/dev/null | grep -a "nemo_relay" | grep -v "not enabled" | grep -q "enabled"; then
    info "telemetry plugin enabled (opt-in) — exports configured via /telemetry"
  else
    info "telemetry off (opt-in) — /telemetry on to enable"
  fi
else
  info "telemetry library not installed — optional; setup installs it"
fi

exit "$fail"
