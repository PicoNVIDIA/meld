"""Minimal stdlib client for a NeMo Switchyard router.

Shared by the /router commands and the TUI footer. Speaks the native 0.2.0
surface: /health, /v1/models, /v1/stats (+ /v1/stats/reset) and the
Prometheus /metrics text. Every network call is bounded by a short timeout
and returns None on any failure, so callers render "not detected" — never a
zero — instead of surfacing errors.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

DEFAULT_CANDIDATES = ("http://127.0.0.1:4100",)

GREEN = "\x1b[38;2;118;185;0m"
DIM = "\x1b[2m"
BOLD = "\x1b[1m"
RST = "\x1b[0m"

# The router is on loopback; a user's HTTP_PROXY must never answer for it.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get_json(url, timeout=0.5, method="GET"):
    try:
        req = urllib.request.Request(url, method=method)
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None


def _get_text(url, timeout=0.5):
    try:
        with _LOCAL_OPENER.open(urllib.request.Request(url), timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception:
        return None


def normalize_root(url):
    """'http://host:4100/v1/' -> 'http://host:4100' (None when empty)."""
    if not url or not isinstance(url, str):
        return None
    url = url.strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[: -len("/v1")].rstrip("/")
    return url or None


def detect(base_url, timeout=0.5):
    """Return the Switchyard root URL iff *base_url* points at one, else None.

    Fingerprint order: /v1/models entries with owned_by == "switchyard" (or the
    Switchyard-specific default_model/model_pool keys), then /health + a
    reachable /v1/stats as fallback.
    """
    root = normalize_root(base_url)
    if not root:
        return None
    models = _get_json(root + "/v1/models", timeout=timeout)
    if isinstance(models, dict):
        data = models.get("data") or []
        for entry in data:
            if isinstance(entry, dict) and entry.get("owned_by") == "switchyard":
                return root
        if "model_pool" in models or "default_model" in models:
            return root
    health = _get_json(root + "/health", timeout=timeout)
    if isinstance(health, dict) and health.get("status") == "ok":
        if _get_json(root + "/v1/stats", timeout=timeout) is not None:
            return root
    return None


def resolve_url(session_base_url=None):
    """Find a Switchyard root for inspection commands.

    Precedence: the session's own base_url, $SWITCHYARD_URL, then common
    localhost ports. Only the session base_url implies the session is actually
    routed through Switchyard — the rest are for /nvusage inspection.
    """
    candidates = [session_base_url, os.environ.get("SWITCHYARD_URL")]
    candidates.extend(DEFAULT_CANDIDATES)
    for cand in candidates:
        root = detect(cand)
        if root:
            return root
    return None


def routes(root, timeout=1.0, types=None):
    """Configured routes at *root*.

    Returns (routes, default_id): routes is a list of
    {id, type, context_window}. The native server advertises no route type,
    so *types* — {route id: type} from the config meld itself wrote (see
    sw_config.route_types) — is the only source for that column.
    """
    models = _get_json(root + "/v1/models", timeout=timeout)
    if not isinstance(models, dict):
        return [], None
    out = []
    for entry in models.get("data") or []:
        if not isinstance(entry, dict) or entry.get("owned_by") != "switchyard":
            continue
        out.append({
            "id": entry.get("id"),
            "type": (types or {}).get(entry.get("id")) or "?",
            "context_window": (entry.get("capabilities") or {}).get("context_window"),
        })
    return out, models.get("default_model")


def stats(root, timeout=0.5):
    return _get_json(root + "/v1/stats", timeout=timeout)


def metrics_text(root, timeout=1.0):
    """Raw Prometheus exposition text, or None."""
    return _get_text(root + "/metrics", timeout=timeout)


def health_ok(root, timeout=0.5):
    h = _get_json(root + "/health", timeout=timeout)
    return isinstance(h, dict) and h.get("status") == "ok"


def reset(root, timeout=2.0):
    return _get_json(root + "/v1/stats/reset", timeout=timeout, method="POST")


def list_models(base_url, api_key, timeout=6.0):
    """Model ids from an OpenAI-compatible endpoint (auth'd GET /models)."""
    url = (base_url or "").rstrip("/") + "/models"
    try:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return [m.get("id") for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
    except Exception:
        return []


def probe_upstream(base_url, api_key, model, fmt="openai_chat", timeout=15.0):
    """Auth preflight: a 1-token chat completion against the endpoint.

    A models-list GET is useless here — some endpoints serve their catalog
    publicly (integrate.api.nvidia.com) — so we exercise the same call chat
    traffic uses. Returns the HTTP status (200 = key+model work, 401/403 =
    key rejected, 400/404/422 = auth ok but model unavailable), or None when
    unreachable. The key is sent to the endpoint only.

    The URL joins and the auth headers match the router's own client exactly
    (libsy-llm-client/src/backend.rs), including leaving `/v1` on an
    anthropic base — that endpoint accepts a bare host, `…/v1` and
    `…/v1/messages` alike, and stripping it would probe a URL the router
    never calls.
    """
    body = json.dumps({
        "model": model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    if (fmt or "openai_chat") in ("anthropic", "anthropic_messages"):
        url = (base_url or "").rstrip("/") + "/messages"
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01",
                   "Content-Type": "application/json"}
    else:
        url = (base_url or "").rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}",
                   "Content-Type": "application/json"}
    try:
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None


# ---------------------------------------------------------------------------
# formatting helpers
# ---------------------------------------------------------------------------

def fmt_tokens(n):
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        return "0"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def fmt_cost(v):
    """"$1.23", or "" when there is no cost to show — see total_cost."""
    if v is None:
        return ""
    try:
        return f"${float(v):.2f}"
    except (TypeError, ValueError):
        return ""


def short_model(name):
    """'aws/anthropic/bedrock-claude-opus-4-8' -> 'bedrock-claude-opus-4-8'."""
    if not name:
        return ""
    return str(name).rsplit("/", 1)[-1]


def total_cost(st):
    """Total USD, or None when the server reports no cost data.

    Switchyard 0.2.0 prices nothing, so this is None in practice and every
    caller drops the cost segment rather than printing a $0.00 that a future
    cost-reporting router would quietly turn real.
    """
    est = (st or {}).get("cost_estimate") or {}
    if "total_cost" in est:
        return float(est.get("total_cost") or 0)
    models = (st or {}).get("models") or {}
    vals = [m.get("estimated_cost_usd") for m in models.values()
            if m.get("estimated_cost_usd") is not None]
    return sum(float(v) for v in vals) if vals else None


def model_cost(st, name):
    """One model's USD, or None when the server reports no cost data."""
    est_models = ((st or {}).get("cost_estimate") or {}).get("models") or {}
    if name in est_models:
        return float(est_models[name].get("total_cost") or 0)
    val = ((st or {}).get("models") or {}).get(name, {}).get("estimated_cost_usd")
    return None if val is None else float(val)


def tier_counts(st):
    """{'weak': 30, 'strong': 12} — calls per tier, from the per-model map.

    The server's top-level `tiers` block counts only classified requests, so
    it under-reports whenever session affinity or the message-hash fallback
    short-circuits the classifier (three identical prompts: models.calls 3,
    tiers.weak.calls 1). Per-model `tiers` + `calls` is the honest total.
    """
    counts = {}
    for name, m in ((st or {}).get("models") or {}).items():
        tiers = m.get("tiers") or []
        label = tiers[0] if len(tiers) == 1 else short_model(name)
        counts[label] = counts.get(label, 0) + int(m.get("calls") or 0)
    if counts:
        return counts
    return {t: int(v.get("calls") or 0) for t, v in ((st or {}).get("tiers") or {}).items()}


_DECISION_RE = re.compile(r'^switchyard_decisions_total\{([^}]*)\}\s+([0-9.eE+-]+)\s*$', re.M)


def decision_counts(root, timeout=1.0):
    """{selected model: count} from the Prometheus decision counter, or {}.

    Switchyard 0.2.0 exposes no per-request decision feed over HTTP; the
    counter's growth between two polls is the honest substitute.
    """
    out = {}
    for labels, value in _DECISION_RE.findall(metrics_text(root, timeout=timeout) or ""):
        m = re.search(r'selected_model="([^"]*)"', labels)
        if m:
            out[m.group(1)] = out.get(m.group(1), 0.0) + float(value)
    return out


def newest_served_model(prev, curr):
    """The model whose decision counter grew most between two snapshots, or ''."""
    if not curr:
        return ""
    if not prev:
        return max(curr, key=curr.get)
    deltas = {k: curr[k] - prev.get(k, 0.0) for k in curr}
    best = max(deltas, key=deltas.get)
    return best if deltas[best] > 0 else ""


def render_usage(root, st, heading="router usage", color=True):
    """Human-readable usage report. Shared by /router usage (ANSI) and the
    native /usage section (plain — that print path sanitizes escape bytes)."""
    g, d, b, r = (GREEN, DIM, BOLD, RST) if color else ("", "", "", "")
    lines = [f"{g}{b}── {heading} ──{r}  {d}{root}{r}"]
    if not st:
        lines.append(f"  {d}stats endpoint unreachable (GET {root}/v1/stats) — "
                     f"is the router running?{r}")
        return "\n".join(lines)

    tok = st.get("total_tokens") or {}
    cache_read = tok.get("cached", tok.get("cache_read"))
    cost = total_cost(st)
    lines.append(
        f"  requests {b}{st.get('total_requests', 0)}{r}"
        f"  ·  tokens {b}{fmt_tokens(tok.get('total'))}{r}"
        f" {d}(prompt {fmt_tokens(tok.get('prompt'))}, completion {fmt_tokens(tok.get('completion'))},"
        f" reasoning {fmt_tokens(tok.get('reasoning'))},"
        f" cache r/w {fmt_tokens(cache_read)}/{fmt_tokens(tok.get('cache_creation'))}){r}"
        + (f"  ·  est cost {g}{b}{fmt_cost(cost)}{r}" if cost is not None else "")
    )

    models = st.get("models") or {}
    if models:
        priced = any(model_cost(st, name) is not None for name in models)
        head = f"  {d}{'model':<44} {'tiers':<8} {'calls':>6} {'tokens':>9}"
        lines.append(head + (f" {'cost':>8}{r}" if priced else f"{r}"))
        for name, m in sorted(models.items(), key=lambda kv: -int(kv[1].get("calls") or 0)):
            row = (f"  {short_model(name):<44} {', '.join(m.get('tiers') or []) or '-':<8}"
                   f" {int(m.get('calls') or 0):>6} {fmt_tokens(m.get('total_tokens')):>9}")
            lines.append(row + (f" {fmt_cost(model_cost(st, name)):>8}" if priced else ""))

    # Routing's own overhead. The classifier's spend is a separate object in
    # /v1/stats — it is NOT part of total_tokens or the model table above.
    cls = st.get("classifier") or {}
    if cls.get("total_requests"):
        lines.append(f"  {d}routing overhead: {cls['total_requests']} classifier calls · "
                     f"{fmt_tokens((cls.get('total_tokens') or {}).get('total'))} tok "
                     f"(not counted in the totals above){r}")
    ro = st.get("routing_overhead") or {}
    if ro.get("count"):
        lines.append(f"  {d}routing latency: p50 {ro.get('p50_ms', 0):.1f}ms · "
                     f"p99 {ro.get('p99_ms', 0):.1f}ms{r}")
    fb = st.get("routing_fallbacks") or {}
    if any(fb.values()):
        lines.append(f"  {d}fallbacks: " + " · ".join(f"{k} {v}" for k, v in fb.items() if v) + f"{r}")
    return "\n".join(lines)
