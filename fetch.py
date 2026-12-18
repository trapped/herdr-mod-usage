#!/usr/bin/env python3
"""Print remaining-quota data for Claude, Codex and Antigravity in the herdr-core fleet as JSON.

Usage: fetch.py

Each machine is searched for Claude, Codex and Antigravity logins. Every herdr-core peer (`hc machine ls`),
and the peers they know that this machine does not, is read through `hc exec -i` with this same file.
Tokens stay on the machine that owns the login; only quota data comes back.

Output: {"at": <unix>,
         "machines": [{"id", "name", "error"}],
         "accounts": [{"id", "label", "kind", "machine", "mid", "also", "bars", "error", "resets"}]}
A bar is {"name", "used", "resets", "window", "projected", "runs_out"}: `projected` is the percent left at
reset if the pace so far in this window continues, `runs_out` when it would hit zero first.
Rows with an absolute amount carry `value` in place of `used` and may carry `expires`.
Cached quota rows carry their original observation time in `at`.
How each source works: README.md.
"""
import base64
import collections
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

HOME = Path.home()
EXTRA_PATH = ":".join(["/opt/homebrew/bin", "/usr/local/bin", str(HOME / ".local/bin")])

# Runs where the Codex login lives. Read speed options only when a second expiring reset may matter.
CODEX = r"""
import json, os, select, subprocess, sys, time
env = dict(os.environ, CODEX_HOME=os.path.expanduser(sys.argv[1]))
env["PATH"] = sys.argv[2] + ":" + env.get("PATH", "")
p = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, env=env)
def send(o):
    p.stdin.write((json.dumps(o) + "\n").encode()); p.stdin.flush()

buffer = b""
def read(ids, seconds):
    global buffer
    out = {}
    end = time.monotonic() + seconds
    while ids - out.keys() and time.monotonic() < end:
        if not select.select([p.stdout], [], [], max(0, end - time.monotonic()))[0]:
            break
        chunk = os.read(p.stdout.fileno(), 65536)
        if not chunk:
            break
        *lines, buffer = (buffer + chunk).split(b"\n")
        for line in lines:
            m = json.loads(line)
            if m.get("id") in ids:
                out[m["id"]] = m
    return out

try:
    send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "herdr-usage", "version": "1"}}})
    send({"method": "initialized"})
    send({"id": 2, "method": "account/rateLimits/read"})
    out = read({2}, 20).get(2, {"error": {"message": "timeout"}})
    result = out.get("result") or {}
    credits = (result.get("rateLimitResetCredits") or {}).get("credits") or []
    now = time.time()
    expiring = sorted(c["expiresAt"] for c in credits if c.get("status") == "available"
                      and c.get("resetType") == "codexRateLimits" and (c.get("expiresAt") or 0) > now)
    if len(expiring) > 1 and expiring[0] < now + 48 * 3600 and expiring[1] < expiring[0] + 7 * 86400:
        try:
            send({"id": 3, "method": "config/read", "params": {"includeLayers": False}})
            send({"id": 4, "method": "model/list", "params": {"limit": 100}})
            options = read({3, 4}, 5)
            config = options.get(3, {}).get("result", {}).get("config") or {}
            listed = options.get(4, {}).get("result", {}).get("data") or []
            model = next((row for row in listed if not row.get("hidden") and
                          (row.get("model") == config["model"] if config.get("model") else row.get("isDefault"))), None)
            if model and config and config.get("model_provider") in (None, "openai"):
                out["speed"] = {"model": model.get("model"), "current": config.get("service_tier") or model.get("defaultServiceTier"),
                                "tiers": [tier.get("id") for tier in model.get("serviceTiers", [])]}
        except (OSError, ValueError, TypeError):
            pass  # Speed discovery is optional; keep the quota snapshot.
finally:
    p.kill()
    p.wait()
print(json.dumps(out))
"""

# Runs on a peer: the whole of this file, then read_machine().
RUNNER = ("import json,sys; ns={'__name__':'remote_usage'}; exec(sys.stdin.read(),ns); "
          "print(json.dumps(ns['read_machine']()))")

WEEK = 7 * 86400
SESSION = 5 * 3600
HOUR = 3600
CLAUDE_USAGE = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_FRESH = 5 * 60
RESET_BUFFER = 15 * 60
CODEX_SPEED_RATES = {
    "gpt-6.2-astra": (2, 6), "gpt-6.2-sol": (2, 6),
    "gpt-6-astra": (2.5, 8), "gpt-6.1-sol": (2.5, 8),
    "gpt-6.1-terra": (2.5, None), "gpt-6-sol": (2.5, None), "gpt-6-luna": (2.5, None),
}


def calendar_month(now, zone=timezone.utc):
    start = datetime.fromtimestamp(now, zone).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + (start.month == 12), month=start.month % 12 + 1)
    return end.timestamp(), end.timestamp() - start.timestamp()


def timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()
    except (ValueError, OverflowError):
        return None


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def window(minutes):
    if not minutes:
        return ""
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def pace(bar, now):
    """Current-window average, in percentage points per second."""
    win, resets, used = bar.get("window"), bar.get("resets"), bar.get("used")
    if not win or not resets or used is None:
        return None
    elapsed = now - (resets - win)
    if elapsed < 0.05 * win or elapsed > win:  # too early to extrapolate, or the window already rolled over
        return None
    return used / elapsed


def project(bar, now):
    """Add `projected` (percent left at reset at the pace so far) and `runs_out` (unix, if before reset)."""
    bar["projected"] = bar["runs_out"] = None
    rate = pace(bar, now)
    if rate is None:
        return bar
    win, resets = bar["window"], bar["resets"]
    start = resets - win
    bar["projected"] = round(100 - rate * win, 1)
    if rate > 0 and start + 100 / rate < resets:
        bar["runs_out"] = int(start + 100 / rate)
    return bar


def short(text):
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# --- discovery ------------------------------------------------------------------------------

def login_dirs(prefix, env):
    """`~/<prefix>` and `~/<prefix>-*` that are directories, plus the env var's directory."""
    found = [p for p in sorted(HOME.glob(prefix + "*")) if p.is_dir() and p.name[len(prefix):len(prefix) + 1] in ("", "-")]
    paths = [str(p) for p in found]
    extra = os.environ.get(env)
    if extra:
        extra = os.path.abspath(os.path.expanduser(extra))
        if extra not in paths:
            paths.append(extra)
    return paths


def claude_oauth(path):
    """The claudeAiOauth object for a Claude config dir, or None when it has no login."""
    if sys.platform == "darwin":
        services = [f"Claude Code-credentials-{short_hash8(path)}"]
        if path == str(HOME / ".claude"):
            services.append("Claude Code-credentials")  # the default login, when no config dir was set
        for service in services:
            r = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                try:
                    return json.loads(r.stdout).get("claudeAiOauth") or None
                except ValueError:
                    return None
        return None
    try:
        return json.loads((Path(path) / ".credentials.json").read_text()).get("claudeAiOauth") or None
    except (OSError, ValueError):
        return None


def short_hash8(path):
    return hashlib.sha256(path.encode()).hexdigest()[:8]


def claude_configs(path):
    files = [Path(path) / ".claude.json"]
    if path == str(HOME / ".claude"):
        files.append(HOME / ".claude.json")
    for f in files:
        try:
            config = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(config, dict):
            yield config


def claude_identity(path):
    for config in claude_configs(path):
        oa = config.get("oauthAccount")
        if not isinstance(oa, dict):
            continue
        if oa.get("accountUuid"):
            return oa["accountUuid"]
    return None


def claude_label(oauth):
    plan = {"max": "Max", "pro": "Pro", "enterprise": "Ent", "team": "Team"}.get(
        str(oauth.get("subscriptionType") or "").lower(), "")
    tier = str(oauth.get("rateLimitTier") or "")
    mult = next((part for part in tier.split("_") if part.endswith("x") and part[:-1].isdigit()), "")
    return " ".join(x for x in ("Claude", plan, mult) if x)


def jwt_claims(token):
    try:
        seg = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
    except (AttributeError, IndexError, ValueError):
        return {}


def codex_login(path):
    """(account id, plan) of a CODEX_HOME with a ChatGPT login; None for API-key or no login."""
    try:
        auth = json.loads((Path(path) / "auth.json").read_text())
    except (OSError, ValueError):
        return None
    tokens = auth.get("tokens") or {}
    if str(auth.get("auth_mode", "")).lower() == "apikey" or not tokens.get("access_token"):
        return None  # rate limits need a ChatGPT login
    claims = jwt_claims(tokens.get("id_token"))
    plan = (claims.get("https://api.openai.com/auth") or {}).get("chatgpt_plan_type") or ""
    return tokens.get("account_id") or claims.get("sub"), plan


def codex_label(plan):
    plan = plan.removeprefix("self_serve_").replace("_", " ").title()
    return f"Codex {plan}".strip()


def agy_login():
    binary = shutil.which("agy", path=os.environ.get("PATH", "") + ":" + EXTRA_PATH)
    if not binary:
        return None
    app_home = Path(os.getenv("HERDR_APP_HOME") or HOME / ".config/herdr-app")
    try:
        settings = json.loads((app_home / "usage-agy.json").read_text())
    except (OSError, ValueError, AttributeError):
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    project = settings.get("adc_project")
    if project:
        gcloud_home = Path(os.getenv("CLOUDSDK_CONFIG") or HOME / ".config/gcloud")
        credential = Path(os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or gcloud_home / "application_default_credentials.json")
        try:
            quota_project = json.loads(credential.read_text()).get("quota_project_id")
        except (OSError, ValueError, AttributeError):
            return None
        if quota_project and quota_project != project:
            return None  # agy gives the ADC file precedence over the environment
        return {"kind": "agy", "label": "Antigravity Vertex", "who": short(project),
                "_binary": binary, "_agy": settings}

    if settings.get("cli_login") is True:
        signed_in = True  # Explicit opt-in delegates authentication to the CLI.
    else:
        if sys.platform != "darwin" or not (HOME / ".gemini/antigravity-cli/settings.json").is_file():
            return None
        # Test for the existing keychain record without asking for its password.
        login = subprocess.run(["security", "find-generic-password", "-s", "gemini", "-a", "antigravity"],
                               capture_output=True, timeout=5)
        signed_in = login.returncode == 0
    if signed_in:
        return {"kind": "agy", "label": "Antigravity", "who": short(platform.node()),
                "_binary": binary, "_agy": {}}
    return None


def discover():
    """Every account that can report quota on this machine."""
    accounts = []
    for path in login_dirs(".claude", "CLAUDE_CONFIG_DIR"):
        oauth = claude_oauth(path)
        if not oauth or not oauth.get("accessToken"):
            continue
        ident = claude_identity(path) or f"{platform.node()}:{path}"
        accounts.append({"kind": "claude", "label": claude_label(oauth), "dir": path, "who": short(ident), "_oauth": oauth})
    for path in login_dirs(".codex", "CODEX_HOME"):
        login = codex_login(path)
        if login:
            ident = login[0] or f"{platform.node()}:{path}"
            accounts.append({"kind": "codex", "label": codex_label(login[1]), "home": path, "who": short(ident), "_plan": login[1]})
    try:
        agy = agy_login()
        if agy:
            accounts.append(agy)
    except (OSError, subprocess.TimeoutExpired):
        pass
    seen = collections.Counter(a["label"] for a in accounts)
    for a in accounts:
        if seen[a["label"]] > 1:  # two logins of one plan on one machine: tell them apart by directory
            a["label"] += "·" + (a.get("dir") or a["home"]).rsplit("/", 1)[-1].lstrip(".").split("-", 1)[-1]
    return accounts


# --- reading --------------------------------------------------------------------------------

def claude_usage(acct, version=None):
    req = urllib.request.Request(
        CLAUDE_USAGE + ("?cedar_ember=1" if version else ""),
        headers={"Authorization": "Bearer " + acct["_oauth"]["accessToken"],
                 "anthropic-beta": "oauth-2025-04-20", "Accept": "application/json",
                 "User-Agent": f"claude-cli/{version} (external, cli)" if version else "herdr-usage"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.load(resp)
    if not isinstance(data, dict) or data.get("error"):
        raise RuntimeError("Claude usage unavailable")
    return data


def claude_version(acct):
    binary = shutil.which("claude", path=os.environ.get("PATH", "") + ":" + EXTRA_PATH)
    if not binary:
        return None
    try:
        result = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=3,
                                env={**os.environ, "CLAUDE_CONFIG_DIR": acct["dir"]})
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.match(r"\d+\.\d+\.\d+", result.stdout)
    return match.group() if result.returncode == 0 and match else None


def claude_resets(data, now):
    block = data.get("cedar_ember")
    if not isinstance(block, dict):
        return None
    if block.get("ineligible_reason") == "no_grant":
        return {"count": 0, "grants": [], "at": now}
    if block.get("eligible") is not True or not isinstance(block.get("grants"), list):
        return None
    grants = []
    for row in block["grants"]:
        if not isinstance(row, dict) or type(row.get("resets_left")) is not int:
            return None
        ends = row.get("ends_at")
        expires = ends if number(ends) else timestamp(ends)
        starts_at = row.get("starts_at")
        starts = starts_at if number(starts_at) else timestamp(starts_at)
        if ends is not None and expires is None:
            return None
        if row["resets_left"] <= 0 or (expires is not None and expires <= now) or (starts and starts > now):
            continue
        clears = row.get("clears")
        clears = [key for key in clears if isinstance(key, str)] if isinstance(clears, list) else []
        kind = row.get("type")
        fable = row.get("gives_back_weekly") is True and "seven_day_overage_included" in clears
        scope = ({"weekly": "Weekly reset", "full": "Full reset"}.get(kind, "Limit reset")
                 if not fable else "Fable reset")
        used = row.get("percent_used")
        used = used if isinstance(used, dict) else {}
        grants.append({"count": row["resets_left"], "expires": expires, "scope": scope, "clears": clears,
                       "used": {key: used[key] for key in clears if number(used.get(key))},
                       "usable": row.get("usable_now") is True and row.get("paused") is not True,
                       "requires_limit": row.get("use_requires_limit") is True})
    cooldown = block.get("cooldown_until")
    return {"count": sum(g["count"] for g in grants), "grants": grants, "at": now,
            "cooldown": cooldown if number(cooldown) else timestamp(cooldown)}


def retry_delay(error, now):
    header = error.headers.get("Retry-After") if error.headers else None
    try:
        delay = float(header)
    except (TypeError, ValueError):
        try:
            delay = parsedate_to_datetime(header).timestamp() - now
        except (TypeError, ValueError, OverflowError):
            delay = HOUR
    return max(5 * 60, delay) if math.isfinite(delay) else HOUR


def claude_native_snapshot(acct, now):
    for config in claude_configs(acct["dir"]):
        snapshot = config.get("cachedUsageUtilization")
        if not isinstance(snapshot, dict):
            continue
        owner = snapshot.get("accountUuid")
        if not isinstance(owner, str) or short(owner) != acct["who"]:
            continue
        fetched = snapshot.get("fetchedAtMs")
        data = snapshot.get("utilization")
        if not number(fetched) or not 0 <= now - fetched / 1000 < HOUR or not isinstance(data, dict):
            continue
        at = fetched / 1000
        try:
            bars = claude_bars(data, at)
            inventory = claude_resets(data, at)
        except (AttributeError, TypeError, ValueError):
            continue
        if bars:
            return {"at": at, "bars": bars}, inventory
    return {}, None


def claude_read_cached(acct, now, saved):
    native, inventory = claude_native_snapshot(acct, now)
    if inventory is not None and inventory["at"] > (saved.get("resets") or {}).get("at", 0):
        saved["resets"] = inventory
    snapshot = max(native, saved.get("snapshot") or {}, key=lambda s: s.get("at", 0))
    at = snapshot.get("at", 0)
    bars = [b for b in snapshot.get("bars", []) if not b["resets"] or b["resets"] > now]
    if bars and 0 <= now - at < CLAUDE_FRESH:
        return bars, saved.get("resets"), at, None

    error = None
    expires = acct["_oauth"].get("expiresAt")
    if number(expires) and expires <= now * 1000:
        error = "Run /usage in Claude Code"
    elif saved.get("retry_at", 0) > now:
        error = "Claude usage rate limited"
    else:
        version = None
        if saved.get("check_at", 0) <= now:
            version = claude_version(acct)
            saved["check_at"] = now + HOUR
        try:
            try:
                data = claude_usage(acct, version)
            except urllib.error.HTTPError as e:
                if not version or e.code not in (400, 403, 404, 422):
                    raise
                data = claude_usage(acct)
                version = None
            if version:
                inventory = claude_resets(data, now)
                if inventory is not None:
                    saved["resets"] = inventory
            bars = claude_bars(data, now)
            saved["snapshot"] = {"at": now, "bars": bars}
            return bars, saved.get("resets"), now, None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                saved["retry_at"] = now + retry_delay(e, now)
                error = "Claude usage rate limited"
            elif e.code == 401:
                saved.pop("resets", None)
                error = "Run /usage in Claude Code"
            else:
                error = f"http {e.code}"
        except (urllib.error.URLError, TimeoutError):
            error = "Claude usage request failed"
    if bars and 0 <= now - at < HOUR:
        return bars, saved.get("resets"), at, error
    return [], None, None, error


def claude_read(acct, now):
    # Fleet reads on the login's machine share normalized quota data and retry times.
    cache = HOME / ".cache" / "herdr-usage"
    try:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(cache / ("claude-" + short(acct["who"]) + ".json"), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return claude_read_cached(acct, now, {})
    with os.fdopen(fd, "r+") as store:
        fcntl.flock(store, fcntl.LOCK_EX)
        try:
            saved = json.load(store)
        except ValueError:
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        try:
            return claude_read_cached(acct, now, saved)
        finally:
            store.seek(0)
            json.dump(saved, store)
            store.truncate()


def claude_bars(data, now):
    bars = []
    # `limits` is the newer shape and the only place model-scoped weekly limits appear.
    for lim in data.get("limits") or []:
        model = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        name = {"session": "5h", "weekly_all": "7d"}.get(lim.get("kind")) or model
        if name and lim.get("percent") is not None:
            bars.append({"name": name, "used": lim["percent"], "resets": timestamp(lim.get("resets_at")),
                         "window": SESSION if lim.get("kind") == "session" else WEEK})
    if not bars:
        for key, name, win in (("five_hour", "5h", SESSION), ("seven_day", "7d", WEEK)):
            w = data.get(key)
            if w and w.get("utilization") is not None:
                bars.append({"name": name, "used": w["utilization"], "resets": timestamp(w.get("resets_at")), "window": win})
    extra = data.get("extra_usage")
    if not bars and extra and extra.get("utilization") is not None:
        resets, duration = calendar_month(now)
        bars.append({"name": "mo", "used": extra["utilization"],
                     "resets": timestamp(extra.get("resets_at")) or resets, "window": duration})
    return bars


def codex(acct):
    cmd = [sys.executable, "-c", CODEX, acct["home"], EXTRA_PATH]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError((r.stderr.strip().splitlines() or ["unreachable"])[-1][:60])
    msg = json.loads(r.stdout.strip().splitlines()[-1])
    if "error" in msg:
        raise RuntimeError(msg["error"].get("message", "error")[:60])
    result = msg["result"]
    limits = (result.get("rateLimitsByLimitId") or {}).get("codex") or result["rateLimits"]
    bars = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if w:
            mins = w.get("windowDurationMins")
            bars.append({"name": window(mins), "used": w["usedPercent"], "resets": w.get("resetsAt"),
                         "window": mins * 60 if mins else None})
    return bars, result.get("rateLimitResetCredits"), codex_speeds(limits.get("planType") or acct.get("_plan"), msg.get("speed"))


def codex_speeds(plan, speed):
    # Only self-serve plans with documented included-quota rates. The model catalog gates availability.
    if plan not in {"plus", "prolite", "pro", "promax"} or not speed or speed["model"] not in CODEX_SPEED_RATES:
        return ()
    model = speed["model"]
    fast, ultrafast = CODEX_SPEED_RATES[model]
    if plan != "promax" and (plan != "pro" or model != "gpt-6.2-sol"):
        ultrafast = None
    current = speed["current"]
    base = {None: 1, "default": 1, "standard": 1, "fast": fast, "priority": fast, "ultrafast": ultrafast}.get(current)
    if not base:
        return ()
    tiers = set(speed["tiers"])
    return tuple((name, rate / base) for name, rate, offered in
                 (("fast", fast, bool(tiers & {"fast", "priority"})), ("ultrafast", ultrafast, "ultrafast" in tiers))
                 if offered and rate and rate > base)


def codex_resets(summary, bars, now):
    if not isinstance(summary, dict) or type(summary.get("availableCount")) is not int:
        return None
    grants = []
    listed = 0
    for row in summary.get("credits") or []:
        if not isinstance(row, dict) or row.get("status") != "available":
            continue
        listed += 1
        expires = row.get("expiresAt")
        if number(expires) and expires <= now:
            continue
        covered = row.get("resetType") == "codexRateLimits"
        grants.append({"count": 1, "expires": expires if number(expires) else None,
                       "scope": "Codex reset" if covered else "Limit reset",
                       "used": {b["name"]: b["used"] for b in bars} if covered else {}, "known_scope": covered})
    count = len(grants) + max(0, summary["availableCount"] - listed)
    return {"count": count, "grants": grants, "at": now}


def simulate_codex(bars, rates, now, end, actions, boost=None):
    """Seconds of work served at the observed pace, with natural refreshes and optional redemptions."""
    used = [min(100, b["used"]) for b in bars]
    resets = [b["resets"] for b in bars]
    actions = iter(actions)
    action = next(actions, math.inf)
    served = 0
    applied = []
    while now < end:
        for i, bar in enumerate(bars):
            if resets[i] <= now:
                used[i], resets[i] = 0, now + bar["window"]
        if action <= now:
            if max(used) > 20:  # OpenAI requires less than 80% remaining in at least one covered window.
                applied.append((action, max(used)))
                for i, bar in enumerate(bars):
                    if used[i] > 0:
                        used[i], resets[i] = 0, now + bar["window"]
            action = next(actions, math.inf)
        until = min(end, action, *resets)
        active_rates = rates
        if boost:
            start, stop, factor = boost
            if now < start:
                until = min(until, start)
            elif now < stop:
                until = min(until, stop)
                active_rates = [rate * factor for rate in rates]
        interval = until - now
        # Working uses every active allowance at the same time. The first to run out stops work.
        work = min(interval, *(max(0, 100 - p) / rate if rate else math.inf for p, rate in zip(used, active_rates)))
        served += work
        used = [min(100, p + rate * work) for p, rate in zip(used, active_rates)]
        now = until
    return served, applied


def codex_advice(bars, grants, now, speeds=()):
    known = [g for g in grants if g["known_scope"]]
    if not known or not bars:
        return {"state": "check"}
    first = known[0]
    expires = first["expires"]
    usable = max(b["used"] for b in bars) > 20
    if usable and any(b["used"] >= 100 and (b.get("resets") or math.inf) > now + RESET_BUFFER for b in bars):
        return {"state": "use", "grant": first}
    expiry_target = max(now, expires - RESET_BUFFER) if expires is not None else math.inf
    running_out = sorted({max(now, b["runs_out"]) for b in bars if b.get("runs_out") and now < b["runs_out"] < expiry_target})
    deadline = min(expiry_target, *(running_out or [math.inf]))
    urgent = deadline <= now + 48 * HOUR
    rates = [pace(b, now) for b in bars]
    if not urgent:
        return {"state": "hold", "grant": first}
    if not all(rate is not None for rate in rates):
        return {"state": "due" if usable and expires is not None else "check", "grant": first}

    # Compare policies through a full window after the near-term decision.
    end = min(expiry_target, now + 48 * HOUR) + RESET_BUFFER + max(b["window"] for b in bars)
    baseline, _ = simulate_codex(bars, rates, now, end, ())
    best_at = expiry_target if expiry_target < end else deadline
    best_work, applied = simulate_codex(bars, rates, now, end, (best_at,))
    for at in running_out:
        if at >= end:
            break
        work, alternative = simulate_codex(bars, rates, now, end, (at,))
        if alternative and work > best_work + 1:
            best_work, applied, best_at = work, alternative, at

    advice = {"state": "hold", "grant": first, "forecast_end": end, "gain": round((best_work - baseline) / HOUR, 1)}
    if applied and best_work >= baseline - 1:
        advice.update(state="due", target=best_at, recovery=round(applied[0][1]), prefer=best_at > now and usable)
    elif applied:
        advice["reason"] = "Keeping the scheduled refresh serves more work at this pace."
    else:
        advice["reason"] = "At this pace no covered allowance qualifies by the deadline."

    second = known[1] if len(known) > 1 else None
    if applied and second and second["expires"] and max(rates) > 0:
        second_at = second["expires"] - RESET_BUFFER
        if not now < second_at < end:
            return advice
        useful_work = max(best_work, baseline)
        time_to_qualify = 20.1 / max(rates)
        # Estimate when a fresh allowance can again have >20% used, then verify both actions against all windows.
        paired_at = min(best_at, second_at - time_to_qualify)
        if now <= paired_at < second_at:
            work, pair = simulate_codex(bars, rates, now, end, (paired_at, second_at))
            if len(pair) == 2:
                if paired_at < best_at or work > useful_work + 1:
                    advice.update(paired=paired_at, pair_gain=round((work - useful_work) / HOUR, 1))
                if work > useful_work + 1:
                    advice.update(state="due", target=paired_at, recovery=round(pair[0][1]),
                                  gain=round((work - baseline) / HOUR, 1))
                    useful_work = work

        for mode, factor in speeds:
            first_at = min(best_at, second_at - time_to_qualify / factor)
            if first_at < now or first_at >= second_at:
                continue
            # Use the faster tier only for the portion needed to qualify for the second reset.
            duration = (time_to_qualify - (second_at - first_at)) / (factor - 1)
            if duration <= 0:
                continue
            start = max(first_at, second_at - duration)
            work, pair = simulate_codex(bars, rates, now, end, (first_at, second_at), (start, second_at, factor))
            if len(pair) == 2 and work > useful_work + 1:
                advice.update(state="due", target=first_at, recovery=round(pair[0][1]),
                              gain=round((work - baseline) / HOUR, 1), prefer=first_at > now and usable,
                              speed=mode, speed_from=start, speed_until=second_at)
                break  # Prefer the lowest tier that unlocks useful work.
    return advice


CLAUDE_WINDOWS = {"five_hour": "5h", "seven_day": "7d", "seven_day_overage_included": "Fable"}


def claude_advice(bars, grants, cooldown, now):
    by_name = {b["name"].casefold(): b for b in bars}
    urgent = None
    for grant in grants:
        expires = grant["expires"]
        covered = [by_name[name.casefold()] for key, name in CLAUDE_WINDOWS.items()
                   if key in grant["clears"] and name.casefold() in by_name]
        usable = grant["usable"] and (not cooldown or cooldown <= now)
        blocked = [b for b in bars if (b in covered or b["name"] in ("5h", "7d"))
                   and b["used"] >= 100 and (b.get("resets") or math.inf) > now + RESET_BUFFER]
        if usable and blocked and all(b in covered for b in blocked):
            return {"state": "use", "grant": grant}
        predicted = min((b["runs_out"] for b in covered if b.get("runs_out") and b["runs_out"] > now), default=math.inf)
        if usable and not blocked and predicted < min(expires or math.inf, now + 48 * HOUR):
            if not urgent or predicted < urgent.get("target", math.inf):
                urgent = {"state": "due", "grant": grant, "target": predicted}
        if urgent or expires is None or expires > now + 48 * HOUR:
            continue
        if covered and all(b.get("resets") and now < b["resets"] < expires - RESET_BUFFER for b in covered):
            continue  # Wait for the free refresh before deciding whether the expiring grant adds anything.
        if usable and (not grant["requires_limit"] or blocked) and any(p > 0 for p in grant["used"].values()):
            urgent = {"state": "due", "grant": grant, "target": max(now, expires - RESET_BUFFER), "prefer": True}
        else:
            urgent = {"state": "check", "grant": grant}
    if urgent:
        return urgent
    return {"state": "hold", "grant": grants[0]} if grants else {"state": "check"}


def reset_advice(inventory, bars, kind, now, speeds=()):
    if inventory is None:
        return None
    grants = sorted((g for g in inventory["grants"] if g["expires"] is None or g["expires"] > now),
                    key=lambda g: g["expires"] if g["expires"] is not None else math.inf)
    count = sum(g["count"] for g in grants) if kind == "claude" else inventory["count"]
    if not count:
        return {"count": 0}
    if kind == "claude" and now - inventory["at"] > HOUR + 5 * 60:
        advice = {"state": "stale"}
    elif kind == "claude":
        advice = claude_advice(bars, grants, inventory.get("cooldown"), now)
    else:
        advice = codex_advice(bars, grants, now, speeds)
    return {"count": count, "grants": grants, "at": inventory["at"], "advice": advice}


def agy_report(binary, name, env):
    command = [binary, "--print", f"/{name}", "--mode", "plan", "--output-format", "json", "--print-timeout", "10s"]
    run = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env,
                         cwd=HOME, timeout=14)
    try:
        msg = json.loads(run.stdout)
    except ValueError:
        raise RuntimeError(f"agy /{name} did not return JSON") from None
    if name == "credits" and msg.get("num_turns") == 0 and "no credits info found" in (msg.get("error") or ""):
        return {}
    report = msg.get("command") or {}
    if run.returncode or msg.get("status") != "SUCCESS" or msg.get("num_turns") != 0 or report.get("name") != name:
        raise RuntimeError(f"agy /{name} failed")
    return report.get("data") or {}


def display_text(value, fallback):
    return ("".join(char for char in value if char.isprintable()).strip()[:80]
            if isinstance(value, str) else "") or fallback


def agy_quota(report, now):
    bars = []
    for group in report.get("groups") or []:
        title = display_text(group.get("name"), "Model quota")
        for bucket in group.get("buckets") or []:
            left = bucket.get("remaining_fraction")
            amount = bucket.get("remaining_amount")
            if bucket.get("disabled") or not (number(left) and 0 <= left <= 1 or number(amount) and amount >= 0):
                continue
            period = bucket.get("window")
            short_period, duration = {"5h": ("5h", SESSION), "weekly": ("7d", WEEK)}.get(period, ("", None))
            key = bucket.get("id") or ""
            prefix = next((label for stem, label in (("gemini-argon-", "A"), ("gemini-", "G"), ("3p-", "3P"))
                           if key.startswith(stem)), title)
            resets = timestamp(bucket.get("reset_time"))
            if resets is None and number(bucket.get("reset_in_seconds")):
                resets = now + bucket["reset_in_seconds"]
            name = display_text(bucket.get("name"), short_period or "Quota")
            bar = {"name": f"{prefix} {short_period}".strip(), "title": f"{title} · {name}",
                   "resets": resets, "window": duration}
            if number(left) and 0 <= left <= 1:
                bar["used"] = (1 - left) * 100
            else:
                bar["value"] = f"{amount:g} left"
            bars.append(bar)
    return bars


def agy_credits(report):
    balance = report.get("remaining_credits")
    if not number(balance) or balance <= 0:
        return []
    return [{"name": "AI", "title": "AI credits", "value": f"{balance:g} credits",
             "expires": timestamp(report.get("expires_at") or report.get("expiration_time") or report.get("expiration_date")),
             "resets": timestamp(report.get("reset_time"))}]


def agy(acct):
    binary, settings = acct["_binary"], acct["_agy"]
    version = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", version.stdout)
    if version.returncode or not match or tuple(map(int, match.groups())) < (1, 1, 11):
        raise RuntimeError("Update agy for quota reporting")
    env = dict(os.environ)
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        env.pop(key, None)
    if settings.get("adc_project"):
        env.update(AGY_ADC_AUTH="true", GOOGLE_CLOUD_QUOTA_PROJECT=settings["adc_project"],
                   GOOGLE_CLOUD_LOCATION=settings.get("location", "global"))
    else:
        env.pop("AGY_ADC_AUTH", None)

    now = time.time()
    bars = agy_quota(agy_report(binary, "usage", env), now)
    # Vertex billing is separate from personal AI credits.
    if not settings.get("adc_project"):
        bars.extend(agy_credits(agy_report(binary, "credits", env)))
    cap = settings.get("monthly_cap") or {}
    if number(cap.get("amount")) and cap["amount"] >= 0:
        resets, _ = calendar_month(now, ZoneInfo("America/Los_Angeles"))
        amount = f"{cap['amount']:g}"
        currency = cap.get("currency") or ""
        symbol = {"EUR": "€", "GBP": "£", "USD": "$"}.get(currency)
        value = f"{symbol}{amount}" if symbol else f"{amount} {currency}".strip()
        bars.append({"name": "mo", "title": "Vertex project cap · balance unavailable",
                     "value": f"{value} cap", "resets": resets})
    return bars


def read_account(acct):
    out = {k: v for k, v in acct.items() if not k.startswith("_")}
    out.update(bars=[], error=None)
    try:
        now = time.time()
        kind = acct["kind"]
        inventory = None
        speeds = ()
        if kind == "claude":
            bars, inventory, at, out["error"] = claude_read(acct, now)
            if at is not None:
                out["at"] = at
        elif kind == "codex":
            bars, summary, speeds = codex(acct)
            inventory = codex_resets(summary, bars, now)
        else:
            bars = agy(acct)
        out["bars"] = [project(b, out.get("at", now)) for b in bars]
        if kind != "agy":
            out["resets"] = reset_advice(inventory, bars, kind, now, speeds)
    except Exception as e:  # one account failing must not hide the others
        out["error"] = str(e) or type(e).__name__
    return out


def read_accounts():
    accounts = discover()
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(read_account, accounts))


# --- fleet ----------------------------------------------------------------------------------

def hc_bin():
    return shutil.which("hc", path=os.environ.get("PATH", "") + ":" + EXTRA_PATH)


def hc_json(*args):
    r = subprocess.run([hc_bin(), *args], capture_output=True, text=True, timeout=15)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[-100:])
    return json.loads(r.stdout)


def topology():
    """This machine's core and the machines it knows: {"self": {id, name}, "peers": [{id, name, state}]}."""
    try:
        if not hc_bin():
            raise RuntimeError("no hc")
        core = hc_json("server", "status").get("core") or {}
        peers = [{"id": m["id"], "name": m["name"], "state": m.get("state")}
                 for m in hc_json("machine", "ls", "--json").get("machines", [])]
        return {"self": {"id": core.get("id"), "name": core.get("name") or platform.node()}, "peers": peers}
    except Exception:
        return {"self": {"id": None, "name": platform.node()}, "peers": []}


def read_machine():
    """Runs on a machine: its topology and every account it holds. Never touches another machine's login."""
    return {**topology(), "accounts": read_accounts()}


def remote(name, via=None):
    """read_machine() on a peer, through `hc exec -i`; via = a peer to relay through. None: no python3 there."""
    exec_cmd = ["hc", "exec", "-i", "--on", name, "--", "python3", "-c", RUNNER]
    if via:
        exec_cmd = ["hc", "exec", "-i", "--on", via, "--"] + exec_cmd
    r = subprocess.run([hc_bin() or "hc", *exec_cmd[1:]], input=Path(__file__).read_text(),
                       capture_output=True, text=True, timeout=45 if not via else 55)
    if r.returncode == 127:
        return None
    if r.returncode or not r.stdout.strip():
        raise RuntimeError((r.stderr.strip().splitlines() or ["unreachable"])[-1][:100])
    return json.loads(r.stdout.strip().splitlines()[-1])


def attempt(name, via=None):
    try:
        return remote(name, via), None
    except Exception as e:  # an offline machine must not hide the rest
        return None, str(e) or type(e).__name__


def hidden_providers():
    app_home = Path(os.getenv("HERDR_APP_HOME") or HOME / ".config/herdr-app")
    try:
        hidden = json.loads((app_home / "usage-sidebar.json").read_text()).get("hide_providers")
    except (OSError, ValueError, AttributeError):
        return set()
    return {name for name in hidden if isinstance(name, str)} if isinstance(hidden, list) else set()


def collect():
    top = topology()
    me = top["self"]
    peers = [p for p in top["peers"] if p["id"] != me["id"]]
    with ThreadPoolExecutor(max_workers=8) as pool:
        local = pool.submit(read_accounts)
        reads = {p["id"]: pool.submit(attempt, p["name"]) for p in peers}
        results = {pid: f.result() for pid, f in reads.items()}
        local_accounts = local.result()

        # One hop of relay: machines a peer knows and this one does not.
        known = {me["id"], *(p["id"] for p in peers)}
        relayed = []
        for p in sorted(peers, key=lambda p: p["name"]):
            data = results[p["id"]][0]
            for q in (data or {}).get("peers", []):
                if q["id"] not in known and q["id"] != (data or {}).get("self", {}).get("id"):
                    known.add(q["id"])
                    relayed.append((p["name"], q))
        for via, q in relayed:
            results[q["id"]] = pool.submit(attempt, q["name"], via).result()
        peers += [q for _, q in relayed]

    # What do peers call this machine? The majority wins; otherwise its own core name.
    names = collections.Counter(q["name"] for data, _ in results.values() for q in (data or {}).get("peers", [])
                                if me["id"] and q["id"] == me["id"])
    me_name = names.most_common(1)[0][0] if names else me["name"]

    machines = [{"id": me["id"] or "local", "name": me_name, "error": None, "accounts": local_accounts}]
    for p in sorted(peers, key=lambda p: p["name"]):
        data, error = results[p["id"]]
        machines.append({"id": p["id"], "name": p["name"], "error": error, "accounts": (data or {}).get("accounts", [])})

    accounts = {}
    for m in machines:
        for a in m["accounts"]:
            key = (a["kind"], a["who"])
            a = {**a, "id": f"{a['kind']}:{a['who']}", "machine": m["name"], "mid": m["id"], "also": []}
            kept = accounts.get(key)
            if kept is None:
                accounts[key] = a
            else:
                if a["bars"] and (not kept["bars"] or (kept["error"] and not a["error"])):
                    a["also"] = kept["also"] + [kept["machine"]]
                    accounts[key] = a
                else:
                    kept["also"].append(m["name"])
    hidden = hidden_providers()
    return {"at": int(time.time()), "hidden_providers": sorted(hidden),
            "machines": [{k: m[k] for k in ("id", "name", "error")} for m in machines],
            "accounts": [a for a in accounts.values() if a["kind"] not in hidden]}


def main():
    print(json.dumps(collect()))


if __name__ == "__main__":
    main()
