"""Config builder + local router process management for /switchyard.

Generates a native Switchyard TOML deployment (schema_version 1) from
key=value overrides on top of NVIDIA-friendly defaults (strong = Opus 4.8
over the anthropic wire format, weak = Nemotron Ultra, Nano classifier), and
starts/stops a local router with it. Everything lives under
~/.hermes/switchyard/ (user-owned — plugin updates never touch it). API keys
are referenced by environment-variable NAME (`api_key_env`) and are never
written to disk.
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import urllib.request as _rq
from pathlib import Path

SW_DIR = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "switchyard"
CONFIG_PATH = SW_DIR / "routes.toml"
LEGACY_YAML_PATH = SW_DIR / "routes.yaml"
STATE_PATH = SW_DIR / "router-state.json"
LOG_PATH = SW_DIR / "router.log"
HOST_SCRIPT = Path(__file__).resolve().parent / "sw_host.py"

# Native TOML (and the servers that read it) landed in Switchyard 0.2.0; the
# 0.1.x `switchyard serve --routing-profiles <yaml>` path is gone from meld.
MIN_SWITCHYARD = (0, 2, 0)
INSTALL_HINT = 'uv tool install --force --python 3.12 "nemo-switchyard[cli,server]>=0.2,<0.3"'
# The telemetry library setup may install into the hermes venv — the same venv
# Hermes runs from, so this must stay inside the minor Hermes ships against.
_RELAY_PIN = "nemo-relay>=0.7.1,<0.8"

DEFAULTS = {
    "strong": "aws/anthropic/bedrock-claude-opus-4-8",
    "strong_format": "anthropic_messages",
    "weak": "nvidia/nvidia/nemotron-3-ultra",
    "weak_format": "openai_chat",
    "classifier": "nvidia/nvidia/Nemotron-3-Nano-30B-A3B",
    "classifier_format": "openai_chat",
    "base_url": "https://inference-api.nvidia.com/v1",
    "key_env": "NVIDIA_API_KEY",
    "port": "4100",
    "route_id": "router",              # the model alias users type
    "base_threshold": "0.5",           # classifier confidence to pick strong
    "threshold_step": "0.0",
    "session_affinity": "true",        # native default is false — emit both
    "message_hash_fallback": "true",   # requires session_affinity
    "context_window": "200000",        # advertised on /v1/models only
    "tool_calling": "true",            # advertised on /v1/models only
    "max_retries": "2",                # the only upstream dial the TOML has
    # Per-tier endpoint overrides (empty = inherit the globals above). Set by
    # /switchyard build when tiers come from different connected providers.
    "strong_base_url": "",
    "strong_key_env": "",
    "weak_base_url": "",
    "weak_key_env": "",
    "classifier_base_url": "",
    "classifier_key_env": "",
}
KNOWN_KEYS = set(DEFAULTS)
# Pre-1.0 opt keys that still sit in settings.json and saved presets. They
# survive the KNOWN_KEYS filter only so _migrate_opts can translate
# min_confidence and drop the two that have no native home.
LEGACY_KEYS = {"profile", "timeout_secs", "min_confidence"}
TIERS = ("strong", "weak", "classifier")
FORMATS = ("openai_chat", "openai_responses", "anthropic_messages")
# context_window is an Option<u32> on the server, which refuses a wider value.
_U32_MAX = 4_294_967_295
# The two route fields meld is allowed to leave out of the file entirely —
# absent means "whatever the server defaults to", and "" is how opts spell it.
_OPTIONAL_ROUTE_FIELDS = ("context_window", "tool_calling")


class ConfigError(ValueError):
    """A config the native server would refuse to load — reported, not written."""


def parse_kv(raw_args):
    """'strong=x weak=y port=4200' -> (opts dict, unknown keys list).

    Pre-1.0 format names (`anthropic`, `openai`) are accepted and translated;
    anything else a tier format doesn't allow fails in validate_opts with the
    list of names the server takes.
    """
    opts, unknown = dict(DEFAULTS), []
    for tok in (raw_args or "").split():
        if "=" not in tok:
            unknown.append(tok)
            continue
        k, v = tok.split("=", 1)
        k, v = k.strip().lower(), v.strip()
        if k in KNOWN_KEYS and v:
            opts[k] = v
        else:
            unknown.append(tok)
    return _migrate_opts(opts), unknown


def _short(model):
    return str(model).rsplit("/", 1)[-1]


# ---------------------------------------------------------------------------
# native TOML emission — stdlib only, so every value is escaped by hand
# ---------------------------------------------------------------------------

_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _toml_str(value):
    """A TOML basic string. Model ids and URLs come from pickers and typed
    input, so nothing is ever interpolated into the file unescaped."""
    out = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\u%04X" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_key(name):
    name = str(name)
    return name if _BARE_KEY_RE.match(name) else _toml_str(name)


def _toml_int(v, lo=None, hi=None, what="value"):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        raise ConfigError(f"{what} must be a whole number (got {v!r})")
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        span = f"at least {lo}" if hi is None else f"between {lo} and {hi}"
        raise ConfigError(f"{what} must be {span} (got {n})")
    return n


def _toml_float(v, lo=None, hi=None, what="value"):
    try:
        f = float(str(v).strip())
    except (TypeError, ValueError):
        raise ConfigError(f"{what} must be a number (got {v!r})")
    # NaN compares False against every bound, and repr(nan) has no '.' or 'e',
    # so an unguarded NaN reaches _toml_num and emits the unparseable 'nan.0'.
    if f != f or f in (float("inf"), float("-inf")):
        raise ConfigError(f"{what} must be a finite number (got {v!r})")
    if (lo is not None and f < lo) or (hi is not None and f > hi):
        raise ConfigError(f"{what} must be between {lo} and {hi} (got {f})")
    return f


def _toml_num(f):
    """A float as TOML text — always with a '.', so it can't parse as an int
    (the server's f64 fields reject an integer literal)."""
    text = repr(float(f))
    return text if ("." in text or "e" in text) else text + ".0"


# The whole accepted vocabulary for the three boolean opts. Anything else is a
# typo the user must hear about (validate_opts) rather than a silent false.
_TRUE_WORDS = ("1", "true", "yes", "on")
_FALSE_WORDS = ("0", "false", "no", "off")


def _toml_bool(v, what="value"):
    """A boolean opt as a real bool. An unrecognized value is a ConfigError
    naming the key — coercing it to false would silently serve the opposite of
    what the user typed (`session_affinity=yes-please` is not off)."""
    text = str(v).strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    raise ConfigError(f"{what} must be one of {', '.join(_TRUE_WORDS + _FALSE_WORDS)} "
                      f"(got {v!r})")


def _toml_value(value):
    """One TOML value. Only ever called on values tomllib itself produced (or
    the Python scalars the merge puts back), so the type set is closed."""
    if isinstance(value, bool):          # before int — bools are ints in Python
        return "true" if value else "false"
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # TOML spells the non-finite floats bare; _toml_num would emit 'inf.0'.
        if value != value:
            return "nan"
        if value in (float("inf"), float("-inf")):
            return "inf" if value > 0 else "-inf"
        return _toml_num(value)
    if isinstance(value, dict):
        inner = ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }" if inner else "{}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()   # RFC 3339, which is what TOML dates are
    raise ConfigError(f"cannot write {type(value).__name__} to TOML (value {value!r})")


def _is_table(value):
    return isinstance(value, dict)


def _is_table_array(value):
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def _toml_tables(doc, path=()):
    """*doc* as TOML lines: this table's scalars first (TOML puts every key
    under the header above it), then sub-tables and arrays of tables, all in
    the order the document already had them."""
    lines = [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in doc.items()
             if not (_is_table(v) or _is_table_array(v))]
    for key, value in doc.items():
        header = path + (str(key),)
        dotted = ".".join(_toml_key(p) for p in header)
        if _is_table(value):
            body = _toml_tables(value, header)
            # A table holding nothing but sub-tables needs no header of its own
            # ([llm_clients] above [llm_clients.c1] is noise) — but an empty
            # one does, or it would vanish from the file.
            bare = bool(value) and all(_is_table(v) or _is_table_array(v)
                                       for v in value.values())
            lines += body if bare else ["", f"[{dotted}]"] + body
        elif _is_table_array(value):
            for item in value:
                lines += ["", f"[[{dotted}]]"] + _toml_tables(item, header)
    return lines


# A tier that deliberately sends no auth header. Distinct from "" (which means
# "inherit the global key env") so a keyless local endpoint survives a rewrite
# instead of silently acquiring the global key.
NO_KEY = "-"


def _tier_endpoint(opts, tier):
    """(format, base_url, key_env) for one tier — per-tier override, else global."""
    key_env = opts.get(f"{tier}_key_env") or opts.get("key_env", "")
    return (opts.get(f"{tier}_format") or "",
            opts.get(f"{tier}_base_url") or opts.get("base_url", ""),
            "" if key_env == NO_KEY else key_env)


def _clients(opts):
    """({client name: (format, base_url, key_env)}, {tier: client name}).

    Tiers sharing a wire format, endpoint and key env share one
    [llm_clients] entry. Walking tiers in a fixed order keeps the generated
    names stable, so write → read → write is a fixed point.
    """
    clients, by_tier = {}, {}
    for tier in TIERS:
        triple = _tier_endpoint(opts, tier)
        name = next((n for n, t in clients.items() if t == triple), None)
        if name is None:
            name = f"c{len(clients) + 1}"
            clients[name] = triple
        by_tier[tier] = name
    return clients, by_tier


def _targets(opts, by_tier):
    """({tier: target name}, [(target name, model id, client name)] to emit).

    A tier whose (model id, client) another tier already covers points at
    that target instead of getting its own block: the server keeps only one
    target per model id per client and warns about the one it drops. The
    classifier-follows-weak case (apply_classifier_followup) hits this every
    time.
    """
    seen, names, emit = {}, {}, []
    for tier in TIERS:
        key = (opts.get(tier, ""), by_tier[tier])
        if key in seen:
            names[tier] = seen[key]
            continue
        seen[key] = names[tier] = tier
        emit.append((tier, key[0], by_tier[tier]))
    return names, emit


def validate_opts(opts):
    """Raise ConfigError for anything the native server rejects at load.

    Mirrors crates/switchyard-server/src/config.rs so a bad number fails in
    the panel instead of at bind time. Mutates and returns opts: the one
    combination the server refuses outright (message_hash_fallback without
    session_affinity) is corrected rather than written out unstartable.
    """
    # Vet both flags before the correction below, so a typo in either is
    # reported instead of being overwritten (or read as off).
    for flag in ("session_affinity", "message_hash_fallback"):
        _toml_bool(opts.get(flag), flag)
    if _toml_bool(opts.get("message_hash_fallback"), "message_hash_fallback"):
        opts["session_affinity"] = "true"
    threshold = _toml_float(opts.get("base_threshold"), 0.0, 1.0, "base_threshold")
    step = _toml_float(opts.get("threshold_step"), 0.0, 1.0, "threshold_step")
    if threshold + 2 * step > 1.0:
        raise ConfigError("base_threshold + 2 × threshold_step must be at most 1")
    _toml_int(opts.get("max_retries"), 0, 10, "max_retries")
    if str(opts.get("context_window", "")).strip():
        _toml_int(opts["context_window"], 1, _U32_MAX, "context_window")
    if str(opts.get("tool_calling", "")).strip():
        _toml_bool(opts["tool_calling"], "tool_calling")
    if not str(opts.get("route_id", "")).strip():
        raise ConfigError("route_id must not be empty — it is the model name users pick")
    for tier in TIERS:
        if not str(opts.get(tier, "")).strip():
            raise ConfigError(f"the {tier} tier has no model id")
        fmt, base_url, key_env = _tier_endpoint(opts, tier)
        if fmt not in FORMATS:
            raise ConfigError(f"{tier}_format must be one of {', '.join(FORMATS)} (got {fmt!r})")
        if not str(base_url).startswith("http"):
            raise ConfigError(f"the {tier} tier needs an http(s) base_url (got {base_url!r})")
        if key_env and not _ENV_NAME_RE.match(key_env):
            raise ConfigError(f"{key_env!r} is not a valid environment-variable name")
    return opts


def _parse_config(path):
    """(parsed document, error text). A file that is not there is neither —
    both None — but one that exists and does not parse must never read as an
    empty config: tomllib is all-or-nothing, so a single stray character would
    otherwise leave every reader here (opts, route types, key envs, preflight)
    quietly reporting a healthy nothing.
    """
    path = Path(path)
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"could not read {path}: {exc}"
    try:
        return tomllib.loads(raw), None
    except tomllib.TOMLDecodeError as exc:
        return None, f"{path} is not valid TOML: {exc}"


def _route_key(data, opts):
    """The name of the route table meld manages: the one *opts* names, else
    the first llm_classifier route, else the first route of any kind (None
    when the document has no routes at all).

    read_config_opts and the merge below must agree on this, or a Save would
    read one route and rewrite another.
    """
    routes = data.get("routes") or {}
    key = opts.get("route_id") if opts.get("route_id") in routes else None
    key = key or next((k for k, v in routes.items()
                       if isinstance(v, dict) and v.get("type") == "llm_classifier"), None)
    return key or next(iter(routes), None)


def _free_name(stem, used):
    """*stem*, or the first of stem-2, stem-3 … that nothing else claims."""
    name, n = stem, 1
    while name in used:
        n += 1
        name = f"{stem}-{n}"
    return name


def _strings(obj):
    """Every string anywhere inside *obj* — a deliberately loose "is this name
    still referenced?" test: over-keeping an entity is harmless, dropping one
    another route points at is not."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _strings(value)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            yield from _strings(value)


def _merge_toml(base, opts):
    """*base* (a parsed routes.toml) with meld's own fields set from *opts*.

    Only the keys meld models are touched. Everything else — extra keys on a
    client, target or route (extra_headers, extra_body, prompt,
    recent_turn_window …), extra routes, whole extra tables — is carried
    through exactly as parsed, because a Save must never delete a native field
    this plugin happens to have no UI for.
    """
    doc = copy.deepcopy(base)
    clients, by_tier = _clients(opts)
    targets, emit = _targets(opts, by_tier)
    retries = _toml_int(opts["max_retries"], 0, 10, "max_retries")

    old_clients = doc.get("llm_clients") if isinstance(doc.get("llm_clients"), dict) else {}
    old_targets = doc.get("targets") if isinstance(doc.get("targets"), dict) else {}
    old_routes = doc.get("routes") if isinstance(doc.get("routes"), dict) else {}
    key = _route_key(doc, opts) or opts["route_id"]
    old_route = old_routes.get(key) if isinstance(old_routes.get(key), dict) else {}

    # What the served config currently ties to each tier. Reusing those names
    # is what keeps a hand-written [llm_clients.nv] — and its extra_headers —
    # attached to the tier the user just edited.
    old_target_of, old_client_of = {}, {}
    for tier in TIERS:
        name = old_route.get(f"{tier}_target")
        old_target_of[tier] = name if name in old_targets else None
        client = (old_targets.get(name) or {}).get("llm_client")
        old_client_of[tier] = client if client in old_clients else None
    # the one max_retries read_config_opts surfaces (the strong tier's client)
    old_retries = (old_clients.get(old_client_of["strong"]) or {}).get("max_retries")

    client_names, taken = {}, set()
    for gen, triple in clients.items():
        tier = next(t for t in TIERS if by_tier[t] == gen)
        name = old_client_of[tier]
        if not name or name in taken:
            name = next((n for n, c in old_clients.items() if n not in taken
                         and (c.get("format") or "", c.get("base_url") or "",
                              c.get("api_key_env") or "") == triple), None)
        if not name or name in taken:
            name = _free_name(gen, set(old_clients) | taken)
        taken.add(name)
        client_names[gen] = name

    target_names, taken = {}, set()
    for gen, _model, _client in emit:
        name = old_target_of[gen]
        if not name or name in taken:
            name = _free_name(gen, set(old_targets) | taken)
        taken.add(name)
        target_names[gen] = name

    new_clients = {}
    for gen, (fmt, base_url, key_env) in clients.items():
        entry = dict(old_clients.get(client_names[gen]) or {})
        entry["format"], entry["base_url"] = fmt, base_url
        if key_env:
            entry["api_key_env"] = key_env
        else:
            entry.pop("api_key_env", None)   # NO_KEY: send no auth header
        # meld models ONE max_retries and reads it back off the strong tier,
        # so it only rewrites the value it actually showed the user; a
        # hand-set per-client count stays where it is.
        if entry.get("max_retries", old_retries) == old_retries:
            entry["max_retries"] = retries
        new_clients[client_names[gen]] = entry

    new_targets = {}
    for gen, model, client_gen in emit:
        entry = dict(old_targets.get(target_names[gen]) or {})
        entry["id"], entry["llm_client"] = model, client_names[client_gen]
        new_targets[target_names[gen]] = entry

    route = dict(old_route)
    route["id"] = opts["route_id"]
    route["type"] = "llm_classifier"
    if not old_route:
        # Explicit on a route meld creates, because the server's default flips
        # on an escalation table. Never added to one that left it out: that
        # route's default is the user's to keep.
        route["mode"] = "capability"
    for tier in ("classifier", "strong", "weak"):
        route[f"{tier}_target"] = target_names[targets[tier]]
    route["base_threshold"] = _toml_float(opts["base_threshold"])
    route["threshold_step"] = _toml_float(opts["threshold_step"])
    route["session_affinity"] = _toml_bool(opts["session_affinity"], "session_affinity")
    route["message_hash_fallback"] = _toml_bool(opts["message_hash_fallback"],
                                                "message_hash_fallback")
    if str(opts.get("context_window", "")).strip():
        route["context_window"] = _toml_int(opts["context_window"], 1, _U32_MAX,
                                            "context_window")
    else:
        route.pop("context_window", None)
    if str(opts.get("tool_calling", "")).strip():
        route["tool_calling"] = _toml_bool(opts["tool_calling"], "tool_calling")
    else:
        route.pop("tool_calling", None)

    # An entity this route used to point at and no longer does is meld's to
    # drop — unless something else still names it (a second route sharing a
    # target, a target sharing a client). Leaving an orphan client behind
    # would be worse than untidy: the server demands every api_key_env it
    # finds, so a stale one blocks startup.
    still_named = set(_strings({k: v for k, v in old_routes.items() if k != key}))
    merged_targets = {n: t for n, t in old_targets.items()
                      if n in new_targets or n in still_named
                      or n not in set(old_target_of.values())}
    merged_targets.update(new_targets)
    still_named = set(_strings(merged_targets))
    merged_clients = {n: c for n, c in old_clients.items()
                      if n in new_clients or n in still_named
                      or n not in set(old_client_of.values())}
    merged_clients.update(new_clients)

    doc.setdefault("schema_version", 1)   # keep a newer file's own version
    doc["llm_clients"], doc["targets"] = merged_clients, merged_targets
    # A renamed route_id renames its table too, in place — it cannot collide,
    # since _route_key returns the table already named route_id when one is.
    doc["routes"] = {(opts["route_id"] if k == key else k): (route if k == key else v)
                     for k, v in old_routes.items()}
    doc["routes"].setdefault(opts["route_id"], route)
    return doc


def build_toml(opts, base=None):
    """The native deployment for *opts* (schema_version 1).

    *base* is the parsed document already on disk, if any: meld's fields are
    merged into it and the rest is re-emitted untouched. Without one this
    writes the from-scratch deployment — only the four top-level keys the
    server accepts, since it parses with deny_unknown_fields and a stray meld
    key (port, profile, timeouts) would be a hard startup failure. Port and
    host stay CLI-side; there is nowhere in this file to put them.

    Comments and layout are meld's, not the file's: a rewrite normalizes them.
    Every key and value survives; only the three header comments come back.
    """
    validate_opts(opts)
    doc = _merge_toml(base if base is not None else {}, opts)
    lines = [
        "# router config — generated by /router init|build. Edit with /router build.",
        f"# strong = {opts['strong']}   weak = {opts['weak']}   classifier = {opts['classifier']}",
        "# API keys are referenced by environment-variable NAME only; no key material is stored here.",
    ]
    return "\n".join(lines + _toml_tables(doc)) + "\n"


def write_config(opts, path=None):
    """Write the native config. Raises ConfigError instead of writing a file
    the router could not start on — or one that would lose the user's own
    fields.

    An existing config is merged into, never regenerated from scratch. One
    that does not parse is left strictly alone: meld cannot see what is in it,
    so overwriting it would throw away hand edits it never read.
    """
    path = Path(path) if path else CONFIG_PATH
    base, err = _parse_config(path)
    if err:
        raise ConfigError(f"{err} — nothing was written. Fix the syntax, or move the "
                          f"file aside and re-run to get a fresh config")
    text = build_toml(opts, base)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    _save_last_opts(opts)
    return path


def _settings_path():
    return Path(__file__).resolve().parent / "settings.json"


def _save_last_opts(opts):
    """Remember the last build (model ids, endpoints, env NAMES — no secrets)
    so the interactive panel can edit one tier without re-asking everything."""
    try:
        data = json.loads(_settings_path().read_text())
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    data["last_opts"] = {k: v for k, v in opts.items() if k in KNOWN_KEYS}
    try:
        _settings_path().write_text(json.dumps(data, indent=2))
    except Exception:
        pass


def load_last_opts():
    """Last written config opts, over defaults."""
    opts = dict(DEFAULTS)
    try:
        data = json.loads(_settings_path().read_text())
        saved = data.get("last_opts") or {}
        opts.update({k: v for k, v in saved.items() if k in KNOWN_KEYS or k in LEGACY_KEYS})
    except Exception:
        pass
    return _migrate_opts(opts)


_LEGACY_FORMAT_MAP = {"openai": "openai_chat", "anthropic": "anthropic_messages",
                      "openai_responses": "openai_responses"}


def _migrate_opts(opts):
    """Map pre-1.0 opt keys onto the native schema. Idempotent.

    Old last_opts, saved presets and converted YAML all arrive with
    min_confidence and the short format names. `profile` and `timeout_secs`
    have no native home at all — the TOML has no profiles and no timeouts —
    so they are dropped rather than translated.
    """
    if "min_confidence" in opts:
        opts["base_threshold"] = opts.pop("min_confidence") or DEFAULTS["base_threshold"]
    for dead in ("profile", "timeout_secs"):
        opts.pop(dead, None)
    for tier in TIERS:
        fmt = opts.get(f"{tier}_format")
        if fmt in _LEGACY_FORMAT_MAP:
            opts[f"{tier}_format"] = _LEGACY_FORMAT_MAP[fmt]
    for key, value in DEFAULTS.items():
        opts.setdefault(key, value)
    return opts


def read_config_opts(path=None):
    """Opts as the SERVED config defines them: parse routes.toml back into
    the opts dict, over load_last_opts() for what the file doesn't carry
    (the port — the native schema has no place for it). The panel,
    single-tier edits, and preset save must base on this rather than
    last_opts — a hand edit, preset apply, or restored backup otherwise
    shows (and a one-tier Save silently rewrites) tiers the router isn't
    actually serving.

    A config that exists but does not parse sets opts['_parse_error'] and
    leaves the rest at cached values: callers must check it before believing
    (or rewriting) anything here. It is not a KNOWN_KEY, so it never reaches
    settings.json or the file."""
    opts = load_last_opts()
    path = Path(path) if path else CONFIG_PATH
    data, err = _parse_config(path)
    if data is None:
        if err:
            opts["_parse_error"] = err
        return opts
    routes = data.get("routes") or {}
    key = _route_key(data, opts)
    route = (routes.get(key) or {}) if key else {}
    if key:
        opts["route_id"] = route.get("id") or key
    for field in ("base_threshold", "threshold_step", "session_affinity",
                  "message_hash_fallback", "context_window", "tool_calling"):
        if field in route:
            value = route[field]
            opts[field] = str(value).lower() if isinstance(value, bool) else str(value)
        elif key and field in _OPTIONAL_ROUTE_FIELDS:
            # Absent means "server default". "" carries that through a Save;
            # falling back to the meld default would inject a context_window
            # (or tool_calling) the served config never had.
            opts[field] = ""

    targets, clients = data.get("targets") or {}, data.get("llm_clients") or {}
    endpoints = {}
    for tier in TIERS:
        target = targets.get(route.get(f"{tier}_target")) or {}
        if not target:
            continue
        client = clients.get(target.get("llm_client")) or {}
        opts[tier] = target.get("id") or opts[tier]
        if client.get("format"):
            opts[f"{tier}_format"] = client["format"]
        # api_key_env absent (None) is not the same as inheriting the global —
        # keep them distinct all the way through the modal split below.
        endpoints[tier] = (client.get("base_url") or "", client.get("api_key_env"))
        if tier == "strong" and "max_retries" in client:
            opts["max_retries"] = str(client["max_retries"])
    # Global vs per-tier endpoint split, mirroring the writer's "per-tier or
    # global" fallback so write → read → write is a fixed point: the most
    # common (base_url, key_env) pair becomes the global one (ties go to
    # strong, then weak), and only tiers that differ keep an override.
    if endpoints:
        pairs = [endpoints[t] for t in TIERS if t in endpoints]
        modal = max(pairs, key=lambda p: (pairs.count(p), -pairs.index(p)))
        opts["base_url"], opts["key_env"] = modal[0], modal[1] or ""
        for tier in TIERS:
            base_url, key_env = endpoints.get(tier, modal)
            opts[f"{tier}_base_url"] = "" if base_url == modal[0] else base_url
            opts[f"{tier}_key_env"] = ("" if key_env == modal[1]
                                       else (key_env or NO_KEY))
    return _migrate_opts(opts)


def route_types(config_path=None):
    """{route id: route type} from the served TOML.

    The native server advertises no route type on /v1/models (the old
    switchyard.profile sub-object is gone), so the config we wrote is the
    only source for it.
    """
    path = Path(config_path) if config_path else CONFIG_PATH
    data, _err = _parse_config(path)
    if data is None:
        return {}
    out = {}
    for name, route in (data.get("routes") or {}).items():
        if isinstance(route, dict):
            out[route.get("id") or name] = route.get("type") or "?"
    return out


# ---------------------------------------------------------------------------
# pre-1.0 routes.yaml → native routes.toml
# ---------------------------------------------------------------------------

def _read_legacy_yaml_opts(path):
    """Parse a pre-1.0 routes.yaml into an opts dict.

    Regex, not a YAML parser: this only ever reads the YAML meld itself
    wrote, and it exists purely to feed migrate_legacy().
    """
    opts = load_last_opts()
    text = Path(path).read_text()
    m = re.search(r"defaults:\s*\n\s+api_key:\s*\$\{([A-Za-z_][A-Za-z0-9_]*)\}"
                  r"\s*\n\s+base_url:\s*(\S+)", text)
    if m:
        opts["key_env"], opts["base_url"] = m.group(1), m.group(2)
    for m in re.finditer(
            r"^\s+(classifier|strong|weak):\s*\n(?:\s+id:\s*\S+\s*\n)?"
            r"\s+model:\s*(\S+)\s*\n\s+api_key:\s*\$\{([A-Za-z_][A-Za-z0-9_]*)\}"
            r"\s*\n\s+base_url:\s*(\S+)(?:\s*\n\s+format:\s*(\S+))?",
            text, re.M):
        tier, model, key_env, base_url, fmt = m.groups()
        opts[tier] = model
        opts[f"{tier}_key_env"] = "" if key_env == opts["key_env"] else key_env
        opts[f"{tier}_base_url"] = "" if base_url == opts["base_url"] else base_url
        if fmt and tier != "classifier":
            opts[f"{tier}_format"] = fmt
    m = re.search(r"min_confidence:\s*(\S+)", text)
    if m:
        opts["min_confidence"] = m.group(1)   # renamed base_threshold natively
    return _migrate_opts(opts)


def migrate_legacy(config_path=None, legacy_path=None):
    """routes.yaml → routes.toml. Returns (migrated, message).

    A pre-1.0 config is never silently ignored, and never deleted: the YAML
    is renamed aside so a bad conversion stays recoverable.
    """
    path = Path(config_path) if config_path else CONFIG_PATH
    legacy = Path(legacy_path) if legacy_path else LEGACY_YAML_PATH
    if path.exists():
        return False, "already using routes.toml"
    if not legacy.exists():
        return False, "nothing to migrate"
    try:
        opts = _read_legacy_yaml_opts(legacy)
        write_config(opts, path)
    except ConfigError as exc:
        return False, f"could not migrate: {exc} — run /router build to rebuild the config"
    except Exception as exc:
        return False, f"could not read {legacy}: {exc}"
    kept = legacy.with_name(f"{legacy.name}.migrated-{int(time.time())}")
    try:
        legacy.rename(kept)
        aside = f"the old file is kept as {kept.name}"
    except Exception as exc:
        # Say so: the caller (and /router status) treats a leftover routes.yaml
        # as "still needs migrating", and it will keep saying that.
        aside = f"could not rename {legacy.name} aside ({exc}) — it is still there"
    return True, (f"migrated routes.yaml → routes.toml (strong={_short(opts['strong'])}, "
                  f"weak={_short(opts['weak'])}); {aside}")


# ---------------------------------------------------------------------------
# upstream key preflight
# ---------------------------------------------------------------------------


def preflight(config_path=None):
    """Probe every (model, base_url, key_env) target via a 1-token completion.

    Returns a list of dicts {model, base_url, key_env, format, status}: HTTP
    code (200 ok, 401/403 key rejected, 4xx model unavailable), "missing"
    when the env var has no value anywhere, "no-key" for a client that sends
    no auth at all, "unprobed" for a wire format we won't guess a body for,
    or "unreachable". Keys come from the environment or $HERMES_HOME/.env and
    are sent only to their endpoint.
    """
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent))
    import switchyard_client as swc

    path = Path(config_path) if config_path else CONFIG_PATH
    data, _err = _parse_config(path)
    if data is None:
        return []   # preflight_report re-reads the path to explain an empty list
    clients = data.get("llm_clients") or {}
    tiers = sorted({(t.get("id"), c.get("base_url"), c.get("api_key_env") or "", c.get("format"))
                    for t in (data.get("targets") or {}).values()
                    for c in [clients.get(t.get("llm_client")) or {}]
                    if t.get("id") and c.get("base_url") and c.get("format")})
    results = []
    for model, base_url, key_env, fmt in tiers:
        if not key_env:
            status = "no-key"
        elif fmt == "openai_responses":
            status = "unprobed"   # the Responses body shape is not ours to guess
        else:
            value = os.environ.get(key_env) or _key_from_hermes_env_file(key_env)
            if not value:
                status = "missing"
            else:
                code = swc.probe_upstream(base_url, value, model, fmt)
                status = code if code is not None else "unreachable"
        results.append({"model": model, "base_url": base_url, "key_env": key_env,
                        "format": fmt, "status": status})
    return results


def preflight_report(results, config_path=None):
    """PASS/FAIL lines for preflight() output; returns (all_ok, text).

    An empty list from a config file that EXISTS is a failure, not a pass:
    preflight() cannot tell "no targets" from "this file does not parse", and
    reporting green on a config the router would refuse to load is the worst
    of the two answers. Pass the same path preflight() was given.
    """
    if not results:
        path = Path(config_path) if config_path else CONFIG_PATH
        _data, err = _parse_config(path)
        if err:
            return False, (f"FAIL  {err}\n"
                           f"      preflight checked nothing — fix the config "
                           f"(or /router build to rewrite it)")
        if path.exists():
            return False, (f"FAIL  {path} defines no upstream targets — "
                           f"/router build writes a complete config")
        return True, "no upstream targets found in config"
    lines, ok = [], True
    for r in results:
        where = f"{r['model']} @ {r['base_url']}"
        if r["status"] == 200:
            lines.append(f"PASS  {where} (${r['key_env']})")
        elif r["status"] == "no-key":
            lines.append(f"INFO  {where} sends no auth header (no api_key_env)")
        elif r["status"] == "unprobed":
            lines.append(f"WARN  {where} not probed ({r.get('format')})")
        elif r["status"] in (401, 403):
            ok = False
            lines.append(f"FAIL  ${r['key_env']} rejected by {r['base_url']} for {r['model']} "
                         f"(HTTP {r['status']}) — this endpoint may need a different key type")
        elif r["status"] == "missing":
            ok = False
            lines.append(f"FAIL  ${r['key_env']} has no value (env or ~/.hermes/.env)")
        elif isinstance(r["status"], int):
            ok = False
            lines.append(f"FAIL  {where}: HTTP {r['status']} — key accepted but model unavailable")
        else:
            lines.append(f"WARN  {where} not reachable for preflight")
    return ok, "\n".join(lines)


# ---------------------------------------------------------------------------
# provider entry in config.yaml (/switchyard connect|disconnect)
# ---------------------------------------------------------------------------

HERMES_CONFIG = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "config.yaml"


def plugins_buckets(config_path=None):
    """(enabled, disabled) plugin-name sets from the config's plugins block.

    Substring checks can't tell `enabled:` from `disabled:` entries — and the
    deny-list wins — so every enablement check must go through this.
    """
    path = Path(config_path) if config_path else HERMES_CONFIG
    try:
        lines = path.read_text().splitlines()
    except Exception:
        return set(), set()
    section, bucket = None, None
    enabled, disabled = set(), set()
    for line in lines:
        s = line.strip()
        if line and not line[0].isspace():
            section = s[:-1] if s.endswith(":") else None
            bucket = None
            continue
        if section != "plugins" or not s:
            continue
        if s.startswith(("enabled:", "disabled:")):
            bucket = "enabled" if s.startswith("enabled:") else "disabled"
            inline = s.split(":", 1)[1].strip()
            if inline.startswith("["):
                names = {n.strip() for n in inline.strip("[]").split(",") if n.strip()}
                (enabled if bucket == "enabled" else disabled).update(names)
            continue
        if s.startswith("- ") and bucket:
            (enabled if bucket == "enabled" else disabled).add(s[2:].strip())
    return enabled, disabled


def apply_classifier_followup(opts):
    """When the weak tier leaves the default endpoint and the classifier is
    still the default, classify with the weak model itself so the config only
    needs providers the user actually has. Mutates and returns opts."""
    weak_base = opts.get("weak_base_url") or opts.get("base_url")
    if opts.get("classifier") == DEFAULTS["classifier"] and weak_base != DEFAULTS["base_url"]:
        opts.update({
            "classifier": opts.get("weak", DEFAULTS["weak"]),
            "classifier_base_url": weak_base,
            "classifier_key_env": opts.get("weak_key_env") or opts.get("key_env"),
            "classifier_format": opts.get("weak_format", DEFAULTS["weak_format"]),
        })
    return opts


_MARK_BEGIN = "  # >>> router provider — managed by /router connect >>>"
_MARK_END = "  # <<< router provider — remove with /router disconnect <<<"


def _provider_block(url, route_ids):
    models = "[" + ", ".join(route_ids) + "]" if route_ids else "[]"
    return "\n".join([
        _MARK_BEGIN,
        "  router:",
        "    name: Router",
        f"    base_url: {url}",
        "    key_env: ROUTER_API_KEY",
        f"    models: {models}",
        _MARK_END,
    ])


def connect_provider(url, route_ids, config_path=None):
    """Add a `router` entry under `providers:` in config.yaml.

    Marker-bounded and comment-preserving: only the managed block is ever
    touched. Re-running replaces the managed block (url/routes refresh).
    Returns (ok, message).
    """
    path = Path(config_path) if config_path else HERMES_CONFIG
    if not path.exists():
        return False, f"hermes config not found at {path}"
    text = path.read_text()
    block = _provider_block(url, route_ids)

    if _MARK_BEGIN in text and _MARK_END in text:
        head, _, rest = text.partition(_MARK_BEGIN)
        _, _, tail = rest.partition(_MARK_END)
        text = head + block + tail
        path.write_text(text)
        return True, "updated existing router provider entry"

    lines = text.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped in ("providers: {}", "providers: {}  # none"):
            lines[i] = "providers:\n" + block
            path.write_text("\n".join(lines) + ("\n" if text.endswith("\n") else ""))
            return True, "added router provider (replaced empty providers: {})"
        if stripped == "providers:":
            lines[i] = line + "\n" + block
            path.write_text("\n".join(lines) + ("\n" if text.endswith("\n") else ""))
            return True, "added router provider under existing providers: key"
    path.write_text(text.rstrip("\n") + "\n\nproviders:\n" + block + "\n")
    return True, "added providers: section with router entry"


def disconnect_provider(config_path=None):
    """Remove the managed provider block. Returns (ok, message)."""
    path = Path(config_path) if config_path else HERMES_CONFIG
    if not path.exists():
        return False, f"hermes config not found at {path}"
    text = path.read_text()
    if _MARK_BEGIN not in text or _MARK_END not in text:
        return False, "no managed router provider entry found"
    head, _, rest = text.partition(_MARK_BEGIN)
    _, _, tail = rest.partition(_MARK_END)
    lines = (head + tail.lstrip("\n")).splitlines()
    # collapse a now-childless `providers:` key back to `providers: {}`
    for i, line in enumerate(lines):
        if line.strip() == "providers:":
            nxt = next((x for x in lines[i + 1:] if x.strip()), "")
            if not nxt.startswith(" "):
                lines[i] = "providers: {}"
            break
    path.write_text("\n".join(lines) + "\n")
    return True, "router provider entry removed"


# ---------------------------------------------------------------------------
# router process management
# ---------------------------------------------------------------------------

def find_switchyard_bin(settings=None):
    """settings['switchyard_bin'] > $SWITCHYARD_BIN > PATH lookup.

    With settings=None, falls back to the plugin's own settings.json (so the
    shell CLI honors a bin saved via /switchyard bin).
    """
    if settings is None:
        try:
            settings = json.loads((Path(__file__).resolve().parent / "settings.json").read_text())
        except Exception:
            settings = {}
    home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    for cand in (
        (settings or {}).get("switchyard_bin"),
        os.environ.get("SWITCHYARD_BIN"),
        shutil.which("switchyard"),
        str(home / "hermes-agent" / "venv" / "bin" / "switchyard"),
    ):
        if cand and Path(cand).exists():
            return str(cand)
    return None


def switchyard_version(bin_path):
    """(major, minor, patch) from `<bin> --version`, or None."""
    try:
        out = subprocess.run([str(bin_path), "--version"], capture_output=True,
                             text=True, timeout=10)
    except Exception:
        return None
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", (out.stdout or "") + (out.stderr or ""))
    return tuple(int(p) for p in m.groups()) if m else None


def switchyard_ok(bin_path):
    """(ok, version string) — ok only from 0.2.0, the first native-TOML release.

    Asking the binary is the only sound check: a 0.1.0 install also resolves
    a switchyard_rust.server module (pure Python, no compiled server), so
    module presence proves nothing.
    """
    if not bin_path:
        return False, None
    ver = switchyard_version(bin_path)
    if not ver:
        return False, None
    return ver >= MIN_SWITCHYARD, ".".join(str(p) for p in ver)


def too_old_message(bin_path, ver):
    """What to tell the user when the found switchyard predates native TOML."""
    found = f"switchyard {ver} at {bin_path}" if ver else f"{bin_path}"
    return (f"{found} is too old — meld needs 0.2.0+ (native TOML). "
            f"Install it ({INSTALL_HINT}) then: /router bin <path-to-switchyard>")


def find_python_host(bin_path, settings=None):
    """A Python that can `import switchyard_rust.server`, derived from *bin_path*.

    settings['switchyard_python'] > the console script's shebang (resolve
    the symlink first — the PATH entry usually is one) > a python next to it.
    A candidate counts only if the import actually works, which is what
    rejects a 0.1.0 install whose switchyard_rust has no compiled server.
    """
    if settings is None:
        try:
            settings = json.loads(_settings_path().read_text())
        except Exception:
            settings = {}
    cands = [(settings or {}).get("switchyard_python")]
    real = Path(bin_path).resolve() if bin_path else None
    if real and real.exists():
        try:
            first = real.read_text(errors="replace").splitlines()[0]
        except Exception:
            first = ""
        if first.startswith("#!"):
            tok = first[2:].strip().split()
            if tok and Path(tok[0]).name.startswith("python"):
                cands.append(tok[0])
        cands += [str(real.parent / "python3"), str(real.parent / "python")]
    for cand in cands:
        if not cand or not Path(cand).exists():
            continue
        try:
            probe = subprocess.run([cand, "-c", "from switchyard_rust.server import Server"],
                                   capture_output=True, text=True, timeout=20)
        except Exception:
            continue
        if probe.returncode == 0:
            return str(cand)
    return None


def find_server_bin(settings=None):
    """The standalone switchyard-server binary, or None. Never installs it —
    it is optional (it adds --dry-run config validation), and building it
    needs cargo."""
    if settings is None:
        try:
            settings = json.loads(_settings_path().read_text())
        except Exception:
            settings = {}
    for cand in (
        (settings or {}).get("switchyard_server_bin"),
        os.environ.get("SWITCHYARD_SERVER_BIN"),
        shutil.which("switchyard-server"),
        str(Path.home() / ".cargo" / "bin" / "switchyard-server"),
    ):
        if cand and Path(cand).exists():
            return str(cand)
    return None


def _read_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return None


def _write_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2))


def _pid_alive(pid):
    """True when *pid* is a live process. Zombies count as dead — a router
    started from inside a long-lived Hermes session is never reaped by it,
    so kill(0) alone would report the corpse as running forever."""
    try:
        os.kill(int(pid), 0)
    except Exception:
        return False
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "stat="],
                             capture_output=True, text=True, timeout=5)
        return not out.stdout.strip().startswith("Z")
    except Exception:
        return True


def router_state():
    """{'pid', 'port', 'config', 'running', 'stale', 'legacy'} or None if never started.

    ``stale`` — the routes config on disk is newer than the running process,
    i.e. saved changes are not applied until a restart.
    ``legacy`` — the process is serving a pre-1.0 routes.yaml, so a restart
    has to migrate first.
    """
    state = _read_state()
    if not state:
        return None
    state["running"] = _pid_alive(state.get("pid", -1))
    stale = False
    if state["running"]:
        try:
            stale = Path(state.get("config", CONFIG_PATH)).stat().st_mtime > float(
                state.get("started_at", 0))
        except Exception:
            stale = False
    state["stale"] = stale
    state["legacy"] = str(state.get("config", "")).endswith((".yaml", ".yml"))
    return state


# Loopback probes must not go through a user's HTTP_PROXY — the router is on
# 127.0.0.1 and a proxy would answer for it (Switchyard's own launcher does
# the same, launchers/launcher_runtime.py).
_LOCAL_OPENER = _rq.build_opener(_rq.ProxyHandler({}))


def wait_healthy(port, timeout=10.0):
    """Block until the router on *port* serves /health, or timeout. Returns bool.

    The native server validates its config and binds before it serves, in
    well under a second on both host paths — anything still silent after ten
    seconds is broken, not slow.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/health", timeout=0.5):
                return True
        except Exception:
            time.sleep(0.05)
    return False


def is_healthy(port, timeout=0.5):
    try:
        with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/health", timeout=timeout):
            return True
    except Exception:
        return False


def restart_router():
    """Stop the managed router, start it on the current config, and WAIT for
    it to serve /health — callers must never report success while the new
    process is still binding, or requests sent into that window fail with
    connection errors.

    Returns (ok, message)."""
    state = router_state()
    if state and state.get("running"):
        ok, msg = stop_router()
        if not ok:
            return False, msg
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and (
                _pid_alive(state.get("pid", -1)) or is_healthy(state.get("port", 0))):
            time.sleep(0.1)
    bin_path = find_switchyard_bin()
    if not bin_path and not find_server_bin():
        return False, "router executable not found — /router bin <path>"
    opts = read_config_opts()
    port = (state or {}).get("port") or opts.get("port", DEFAULTS["port"])
    keys = config_key_envs(CONFIG_PATH)
    ok, msg = start_router(bin_path, CONFIG_PATH, port, keys[0] if keys else "")
    if not ok and "already owns" in msg:
        # the old host can still be letting go of the socket
        time.sleep(0.75)
        ok, msg = start_router(bin_path, CONFIG_PATH, port, keys[0] if keys else "")
    if not ok:
        return False, msg
    if wait_healthy(port):
        return True, f"restarted with the saved config — healthy on :{port}, safe to chat"
    return False, ("restarted but not healthy after 10s — check /router logs "
                   "(the new config may not start cleanly)\n" + tail_log(15))


def _hermes_python():
    """The hermes venv's python (pip target for the telemetry library)."""
    exe = Path(sys.executable) if hasattr(sys, "executable") and sys.executable else None
    if exe and "hermes" in str(exe):
        return str(exe)
    home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    cand = home / "hermes-agent" / "venv" / "bin" / "python3"
    if cand.exists():
        return str(cand)
    hermes_bin = shutil.which("hermes")
    if hermes_bin:
        try:
            for line in Path(hermes_bin).read_text().splitlines():
                if "exec \"" in line:
                    target = line.split('"')[1]
                    py = Path(target).parent / "python3"
                    if py.exists():
                        return str(py)
        except Exception:
            pass
    return None


def _key_from_hermes_env_file(key_env):
    """Read KEY=value from $HERMES_HOME/.env (hermes's own env file).

    Agent terminal sessions run with a scrubbed environment, so the exported
    var may be invisible here even when the user has it set. The .env file is
    the sanctioned durable location; we only read it, never write it.
    """
    env_file = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / ".env"
    try:
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip().removeprefix("export ").strip() == key_env:
                return v.strip().strip("\"'") or None
    except Exception:
        pass
    return None


def config_key_envs(config_path):
    """Every api_key_env name the native config references."""
    try:
        data = tomllib.loads(Path(config_path).read_text())
    except Exception:
        return []
    return sorted({c["api_key_env"] for c in (data.get("llm_clients") or {}).values()
                   if isinstance(c, dict) and c.get("api_key_env")})


def _startup_failure(proc, port, log_offset, timeout=3.0):
    """Why the router died, or None while it is still coming up / serving.

    Watching the process beats waiting out the health timeout: a native
    server validates its config and binds before it serves, so a failure is
    on disk within a second of the spawn — most of which the Python host
    spends importing, which is why this waits for an outcome instead of
    sleeping a fixed settle time.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # Death is authoritative: a healthy port after our child exited means
        # something else owns it, not that the spawn worked.
        if proc.poll() is not None:
            break
        if is_healthy(port):
            return None
        time.sleep(0.1)
    try:
        with open(LOG_PATH, "rb") as fh:
            fh.seek(log_offset)
            tail = fh.read().decode("utf-8", "replace")
    except Exception:
        tail = ""
    if "Address already in use" in tail:
        return (f"something else already owns 127.0.0.1:{port} — free it "
                f"(lsof -nP -iTCP:{port} -sTCP:LISTEN) or change the port")
    for line in tail.splitlines():
        if "invalid server config" in line:
            return line.strip()[:300]
    if "Traceback (most recent call last)" in tail:
        return "router host failed to start — /router logs"
    if proc.poll() is not None:
        last = next((l.strip() for l in reversed(tail.splitlines()) if l.strip()), "")
        return f"router exited immediately — {last[:200] or 'see /router logs'}"
    return None


def start_router(bin_path, config_path, port, key_env):
    """Spawn the native Switchyard server on the TOML config, detached.

    Two equivalent hosts: the standalone `switchyard-server` binary when it
    is installed (it also validates the config with --dry-run first), else
    sw_host.py under the Python that ships with the switchyard install. Both
    serve the same TOML on 127.0.0.1:<port>, so everything downstream — the
    state file, SIGTERM, /v1/stats, /metrics — is identical.

    Returns (ok, message). Every key env var the config references must be set
    in this environment or present in $HERMES_HOME/.env (agent shells are
    env-scrubbed); values are passed to the router process only, never
    written anywhere. The server reads them at load and refuses to start on a
    missing one, so this pre-check is the friendly version of that failure.
    """
    state = router_state()
    if state and state.get("running"):
        return False, f"router already running (pid {state['pid']}, port {state['port']}) — /router stop first"
    if str(config_path).endswith((".yaml", ".yml")):
        return False, (f"{config_path} is a pre-1.0 config — the native server reads TOML. "
                       f"Convert it with /router migrate, then start again")
    child_env = dict(os.environ)
    needed = config_key_envs(config_path) or ([key_env] if key_env else [])
    missing = []
    for var in needed:
        if child_env.get(var):
            continue
        from_file = _key_from_hermes_env_file(var)
        if from_file:
            child_env[var] = from_file
        else:
            missing.append(var)
    if missing:
        pretty = ", ".join(missing)
        return False, (f"{pretty} not set here and not in $HERMES_HOME/.env — "
                       f"add `<VAR>=<value>` lines to ~/.hermes/.env (chmod 600) or export them, then retry")
    server_bin = find_server_bin()
    if server_bin:
        # --host/--port are never optional: the binary defaults to 0.0.0.0:4000.
        argv = [server_bin, "--config", str(config_path),
                "--host", "127.0.0.1", "--port", str(port),
                "--shutdown-timeout", "5s"]
        try:
            dry = subprocess.run([server_bin, "--config", str(config_path), "--dry-run"],
                                 capture_output=True, text=True, timeout=30, env=child_env)
        except Exception:
            dry = None
        if dry is not None and dry.returncode != 0:
            detail = (dry.stderr or dry.stdout).strip().splitlines()
            return False, "config rejected: " + (detail[-1][:300] if detail else "unknown error")
    else:
        ok, ver = switchyard_ok(bin_path)
        if not ok:
            return False, too_old_message(bin_path, ver)
        py = find_python_host(bin_path)
        if not py:
            return False, (f"the switchyard install at {bin_path} has no usable Python "
                           f"host — reinstall with: {INSTALL_HINT}")
        argv = [py, str(HOST_SCRIPT), str(config_path), str(port)]
    SW_DIR.mkdir(parents=True, exist_ok=True)
    log_offset = LOG_PATH.stat().st_size if LOG_PATH.exists() else 0
    log = open(LOG_PATH, "a")
    try:
        proc = subprocess.Popen(
            argv, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True, env=child_env,
        )
    except Exception as exc:
        log.close()
        return False, f"failed to start router: {exc}"
    log.close()  # child holds its own copy
    _write_state({"pid": proc.pid, "port": int(port), "config": str(config_path),
                  "started_at": time.time()})
    failure = _startup_failure(proc, port, log_offset)
    if failure:
        return False, failure
    return True, (f"router starting (pid {proc.pid}) on http://127.0.0.1:{port} — "
                  f"binds in under a second; log: {LOG_PATH}")


def stop_router():
    state = router_state()
    if not state:
        return False, "no managed router recorded (only routers started via /router start are managed)"
    if not state.get("running"):
        return False, f"managed router (pid {state.get('pid')}) is not running"
    try:
        os.kill(int(state["pid"]), signal.SIGTERM)
    except Exception as exc:
        return False, f"failed to stop pid {state.get('pid')}: {exc}"
    for _ in range(60):   # drain: 5s on the binary (--shutdown-timeout), 2s in-process
        if not _pid_alive(state["pid"]):
            break
        time.sleep(0.1)
    alive = _pid_alive(state["pid"])
    return (not alive), ("router stopped" if not alive else f"SIGTERM sent to pid {state['pid']} (still shutting down)")


# ---------------------------------------------------------------------------
# one-shot setup — config → key preflight → router → provider, idempotent
# ---------------------------------------------------------------------------

def setup(progress=None):
    """First-run (and re-run) setup in one call. Returns (ok, lines).

    progress, when given, is called with each line as it happens so UIs can
    stream the transcript. Existing config is kept; every step is safe to
    repeat.
    """
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent))
    import switchyard_client as swc

    lines = []

    def log(text):
        lines.append(text)
        if progress:
            try:
                progress(text)
            except Exception:
                pass

    # Step 0 — self-heal enablement. Agents sometimes install without
    # --enable, and the installer's interactive prompt can't be answered in
    # a non-TTY shell; an unenabled plugin never loads.
    def _meld_enabled():
        enabled, disabled = plugins_buckets()
        return "nemo-switchyard" in enabled and "nemo-switchyard" not in disabled
    if not _meld_enabled():
        hermes_bin = shutil.which("hermes")
        if hermes_bin:
            res = subprocess.run([hermes_bin, "plugins", "enable", "nemo-switchyard"],
                                 capture_output=True, text=True, timeout=60)
            if _meld_enabled():
                log("✓ plugin enabled (it was installed but not enabled)")
            else:
                log("✗ plugin is not enabled and auto-enable failed — run: hermes plugins enable nemo-switchyard")
                log("  " + (res.stderr or res.stdout).strip()[:200])
                return False, lines
        else:
            log("✗ plugin is not enabled — run: hermes plugins enable nemo-switchyard, then retry")
            return False, lines
    else:
        log("✓ plugin enabled")

    # The router package is NOT installable into the hermes venv (it needs
    # Python 3.12+, the venv is 3.11), so setup detects and instructs — it
    # never pip-installs it.
    bin_path = find_switchyard_bin()
    ok_bin, sw_ver = switchyard_ok(bin_path) if bin_path else (False, None)
    server_bin = find_server_bin()
    if not ok_bin and not server_bin:
        log("✗ Switchyard 0.2.0+ not found" + (f" (found {sw_ver} at {bin_path})" if sw_ver else ""))
        log("  install it in its own tool venv (it needs Python 3.12+, the hermes venv is 3.11):")
        log(f"    {INSTALL_HINT}")
        log("  then point me at it:  /router bin <path-to-switchyard>   (or export SWITCHYARD_BIN)")
        return False, lines
    if ok_bin:
        log(f"✓ switchyard {sw_ver} at {bin_path}")
    host_py = find_python_host(bin_path) if ok_bin else None
    if server_bin:
        log(f"✓ native server binary: {server_bin}")
    else:
        log("○ standalone switchyard-server not found — using the packaged Python host "
            "(equivalent; `cargo install --locked switchyard-server` adds --dry-run "
            "config validation)")
    if not (server_bin or host_py):
        log(f"✗ the switchyard install at {bin_path} has no usable Python host")
        log(f"  reinstall with: {INSTALL_HINT}")
        return False, lines

    # Telemetry library (NeMo Relay) — install so it's ready, but telemetry
    # itself stays OFF until the user opts in (/telemetry on). Non-fatal.
    try:
        import sys as _s
        _s.path.insert(0, str(Path(__file__).resolve().parent))
        import sw_telemetry
        lib_ok, ver = sw_telemetry.relay_lib()
        if lib_ok:
            log(f"✓ telemetry library present ({ver}) — off until /telemetry on")
        else:
            py = _hermes_python()
            if py:
                log("⏳ installing telemetry library (nemo-relay) into the hermes venv…")
                # Pinned to the minor Hermes itself supports: this installs
                # into the SHARED hermes venv, so a wider range lets a routine
                # setup drag Hermes's own relay past what it was tested on.
                res = subprocess.run(
                    [py, "-m", "pip", "install", "--quiet", _RELAY_PIN],
                    capture_output=True, text=True, timeout=300)
                lib_ok, ver = sw_telemetry.relay_lib()
                if lib_ok:
                    log(f"✓ telemetry library installed ({ver}) — off until /telemetry on")
                else:
                    log("○ telemetry library unavailable from the package index — telemetry stays off")
            else:
                log("○ hermes venv not found — skipping telemetry library install")
    except Exception:
        log("○ telemetry library step skipped")

    migrated, msg = migrate_legacy()
    log(("✓ " if migrated else "○ ") + msg)

    if CONFIG_PATH.exists():
        opts = read_config_opts()
        if opts.get("_parse_error"):
            log("✗ " + opts["_parse_error"])
            log("  fix the syntax, or move the file aside and re-run setup for a fresh config")
            return False, lines
        log("✓ config exists — keeping it")
    else:
        opts = dict(DEFAULTS)
        try:
            write_config(opts)
        except ConfigError as exc:
            log(f"✗ default config rejected: {exc}")
            return False, lines
        log("✓ wrote default config (strong=opus 4.8 · weak=nemotron ultra)")

    ok, report = preflight_report(preflight())
    for line in report.splitlines():
        log("  " + line)
    if not ok:
        log("✗ fix the failing keys above, then run setup again — or run /router build")
        log("  to compose tiers from endpoints you already have keys for")
        return False, lines

    state = router_state()
    port = str((state or {}).get("port") or opts.get("port", DEFAULTS["port"]))
    if state and state.get("running"):
        log(f"✓ router already running (pid {state['pid']}, port {port})")
    else:
        keys = config_key_envs(CONFIG_PATH)
        started, msg = start_router(bin_path, CONFIG_PATH, opts.get("port", DEFAULTS["port"]),
                                    keys[0] if keys else "")
        if not started:
            log("✗ " + msg)
            return False, lines
        port = str(opts.get("port", DEFAULTS["port"]))
        log("⏳ router starting…")
        if not wait_healthy(port):
            log(f"✗ router not healthy after 10s — see {LOG_PATH}")
            for line in tail_log(15).splitlines():
                log("  " + line)
            return False, lines
        log(f"✓ router healthy on http://127.0.0.1:{port}")

    root = swc.detect(f"http://127.0.0.1:{port}/v1", timeout=3.0)
    if root:
        rts, _default = swc.routes(root)
        okc, msg = connect_provider(root + "/v1", [r["id"] for r in rts])
        log(("✓ " if okc else "✗ ") + msg)
    else:
        log("✗ router up but fingerprint failed — check the port")
        return False, lines

    log("✓ all set — pick the model `router` (/model router)")
    return True, lines


def uninstall():
    """Reverse the integration: stop router, disconnect provider, remove the
    generated config/state. Returns (ok, lines). The plugin itself is left
    for `hermes plugins remove nemo-switchyard` (code shouldn't delete
    itself mid-session); telemetry exports are the user's data and stay."""
    lines = []
    ok_stop, msg = stop_router()
    lines.append(("✓ " if ok_stop else "· ") + msg)
    ok_dc, msg = disconnect_provider()
    lines.append(("✓ " if ok_dc else "· ") + msg)
    if SW_DIR.exists():
        shutil.rmtree(SW_DIR, ignore_errors=True)
        lines.append(f"✓ removed {SW_DIR} (config, state, log)")
    else:
        lines.append("· no generated config to remove")
    lines.append("finish with: hermes plugins remove nemo-switchyard")
    lines.append(f"telemetry exports (if any) kept — delete manually if desired")
    return True, lines


def preset_save(name):
    """Save the served config (routes.yaml as it stands) as a named preset."""
    name = (name or "").strip()
    if not name:
        return False, "usage: preset save <name>"
    data = json.loads(_settings_path().read_text()) if _settings_path().exists() else {}
    if not isinstance(data, dict):
        data = {}
    presets = data.setdefault("presets", {})
    opts = read_config_opts()
    if opts.get("_parse_error"):
        return False, f"nothing saved — {opts['_parse_error']}"
    presets[name] = opts
    _settings_path().write_text(json.dumps(data, indent=2))
    return True, f"preset '{name}' saved (from the current config)"


def preset_load(name):
    """Write the named preset as the active config. Returns (ok, msg)."""
    name = (name or "").strip()
    presets = (json.loads(_settings_path().read_text()).get("presets")
               if _settings_path().exists() else {}) or {}
    if name not in presets:
        avail = ", ".join(sorted(presets)) or "none saved"
        return False, f"no preset '{name}' — available: {avail}"
    opts = dict(DEFAULTS)
    opts.update({k: v for k, v in presets[name].items()
                 if k in KNOWN_KEYS or k in LEGACY_KEYS})
    try:
        path = write_config(_migrate_opts(opts))
    except ConfigError as exc:
        return False, f"preset '{name}' is not a valid native config — {exc}"
    return True, f"preset '{name}' applied → {path} (restart the router to serve it)"


def preset_list():
    presets = (json.loads(_settings_path().read_text()).get("presets")
               if _settings_path().exists() else {}) or {}
    if not presets:
        return "no presets saved — /router preset save <name> stores the current config"
    out = []
    for name, opts in sorted(presets.items()):
        out.append(f"  {name}: strong={_short(opts.get('strong', '?'))}"
                   f" · weak={_short(opts.get('weak', '?'))}")
    return "presets:\n" + "\n".join(out)


def tail_log(n=20):
    try:
        lines = LOG_PATH.read_text(errors="replace").splitlines()
    except Exception:
        return f"no router log at {LOG_PATH}"
    return "\n".join(lines[-max(1, int(n)):])


# ---------------------------------------------------------------------------
# CLI — lets agents (and humans) drive setup from the shell:
#   python3 sw_config.py init [key=value ...]
#   python3 sw_config.py start [bin=PATH] [config=PATH] [port=N]
#   python3 sw_config.py stop | status | migrate | connect [URL] | disconnect
# Mirrors the /switchyard slash commands 1:1.
# ---------------------------------------------------------------------------

def _cli(argv):
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent))
    cmd = argv[0] if argv else "help"
    rest = argv[1:]

    if cmd == "init":
        opts, unknown = parse_kv(" ".join(rest))
        if unknown:
            return 1, "unrecognized: " + " ".join(unknown) + "\nknown keys: " + " ".join(sorted(KNOWN_KEYS))
        try:
            path = write_config(opts)
        except ConfigError as exc:
            return 1, str(exc)
        return 0, (f"wrote {path}\nroute: {opts['route_id']} — classifier {opts['classifier']} "
                   f"picks between strong ({opts['strong']}) and weak ({opts['weak']})\n"
                   f"api key: read from ${opts['key_env']} at router start "
                   f"(only the variable NAME is written)")

    if cmd == "migrate":
        ok, msg = migrate_legacy()
        return (0 if ok else 1), msg

    if cmd == "start":
        kv = dict(tok.split("=", 1) for tok in rest if "=" in tok)
        bin_path = kv.get("bin") or find_switchyard_bin()
        if not bin_path and not find_server_bin():
            return 1, "switchyard executable not found — pass bin=PATH or export SWITCHYARD_BIN"
        cfg = Path(kv.get("config") or CONFIG_PATH)
        if str(cfg).endswith((".yaml", ".yml")):
            return 1, (f"{cfg} is a pre-1.0 config — Switchyard 0.2.0 serves native TOML. "
                       f"Run: python3 sw_config.py migrate")
        if not cfg.exists():
            if cfg == CONFIG_PATH and LEGACY_YAML_PATH.exists():
                ok, msg = migrate_legacy()
                if not ok:
                    return 1, msg
            else:
                return 1, f"no config at {cfg} — run: python3 sw_config.py init"
        keys = config_key_envs(cfg)
        key_env = keys[0] if keys else DEFAULTS["key_env"]
        ok, msg = start_router(bin_path, cfg, kv.get("port") or DEFAULTS["port"], key_env)
        return (0 if ok else 1), msg

    if cmd == "stop":
        ok, msg = stop_router()
        return (0 if ok else 1), msg

    if cmd == "preflight":
        cfg = rest[0] if rest else None
        ok, report = preflight_report(preflight(cfg), cfg)
        return (0 if ok else 1), report

    if cmd == "setup":
        ok, lines = setup(progress=print)
        return (0 if ok else 1), ""

    if cmd == "status":
        state = router_state()
        bin_path = find_switchyard_bin()
        _ok, ver = switchyard_ok(bin_path)
        payload = {"managed_router": state, "config": str(CONFIG_PATH),
                   "config_exists": CONFIG_PATH.exists(),
                   "legacy_yaml": LEGACY_YAML_PATH.exists(),
                   "switchyard_bin": bin_path,
                   "switchyard_version": ver,
                   "server_bin": find_server_bin(),
                   "python_host": find_python_host(bin_path) if bin_path else None}
        return 0, json.dumps(payload, indent=2)

    if cmd == "connect":
        import switchyard_client as swc
        url = rest[0] if rest else None
        if not url:
            state = router_state()
            if state and state.get("running"):
                url = f"http://127.0.0.1:{state['port']}/v1"
        if not url:
            return 1, "no url given and no managed router running — connect URL"
        root = swc.detect(url, timeout=2.0)
        if root is None:
            return 1, f"{url} does not fingerprint as a switchyard router (is it up? /router logs)"
        rts, _default = swc.routes(root)
        ok, msg = connect_provider(root + "/v1", [rt["id"] for rt in rts])
        return (0 if ok else 1), msg + f"\nprovider router → {root}/v1 (routes: " + ", ".join(rt["id"] for rt in rts) + ")"

    if cmd == "disconnect":
        ok, msg = disconnect_provider()
        return (0 if ok else 1), msg

    if cmd == "restart":
        ok, msg = restart_router()
        return (0 if ok else 1), msg

    if cmd == "uninstall":
        ok, out = uninstall()
        return (0 if ok else 1), "\n".join(out)

    if cmd == "logs":
        return 0, tail_log(rest[0] if rest else 20)

    if cmd == "preset":
        sub = rest[0] if rest else "list"
        if sub == "save":
            ok, msg = preset_save(rest[1] if len(rest) > 1 else "")
            return (0 if ok else 1), msg
        if sub == "list":
            return 0, preset_list()
        ok, msg = preset_load(sub)
        return (0 if ok else 1), msg

    if cmd == "telemetry":
        import sw_telemetry
        sub = rest[0] if rest else "status"
        if sub in ("on", "off"):
            ok, msg = sw_telemetry.toggle()
            return (0 if ok else 1), msg
        if sub == "sessions":
            return 0, sw_telemetry.sessions_report()
        if sub == "view":
            return 0, sw_telemetry.view_report(rest[1] if len(rest) > 1 else "")
        return 0, sw_telemetry.status_report()

    return 1, ("usage: sw_config.py setup | init [k=v ...] | build-see-/router | migrate | "
               "start [bin= config= port=] | stop | restart | status | preflight | "
               "connect [URL] | disconnect | logs [n] | preset [list|save <name>|<name>] | "
               "telemetry [status|on|off|sessions|view <n>] | uninstall")


if __name__ == "__main__":
    import sys as _sys
    _code, _msg = _cli(_sys.argv[1:])
    print(_msg)
    _sys.exit(_code)
