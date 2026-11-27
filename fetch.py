#!/usr/bin/env python3
"""Print remaining-quota data for Claude, Codex and Antigravity in the herdr-core fleet as JSON.

Usage: fetch.py

Each machine is searched for Claude, Codex and Antigravity logins. Every herdr-core peer (`hc machine ls`),
and the peers they know that this machine does not, is read through `hc exec -i` with this same file.
Tokens stay on the machine that owns the login; only quota data comes back.

Output: {"at": <unix>,
         "machines": [{"id", "name", "error"}],
         "accounts": [{"id", "label", "kind", "machine", "mid", "also", "bars", "error"}]}
A bar is {"name", "used", "resets", "window", "projected", "runs_out"}: `projected` is the percent left at
reset if the pace so far in this window continues, `runs_out` when it would hit zero first.
Rows with an absolute amount carry `value` in place of `used` and may carry `expires`.
How each source works: README.md.
"""
import base64
import collections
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
from zoneinfo import ZoneInfo

HOME = Path.home()
EXTRA_PATH = ":".join(["/opt/homebrew/bin", "/usr/local/bin", str(HOME / ".local/bin")])

# Runs where the Codex login lives; prints the account/rateLimits/read result.
CODEX = r"""
import json, os, select, subprocess, sys
env = dict(os.environ, CODEX_HOME=os.path.expanduser(sys.argv[1]))
env["PATH"] = sys.argv[2] + ":" + env.get("PATH", "")
p = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, text=True, env=env)
def send(o):
    p.stdin.write(json.dumps(o) + "\n"); p.stdin.flush()
send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "herdr-usage", "version": "1"}}})
send({"method": "initialized"})
send({"id": 2, "method": "account/rateLimits/read", "params": {"excludeResetCreditDetails": True}})
out = {"error": {"message": "timeout"}}
while select.select([p.stdout], [], [], 20)[0]:
    line = p.stdout.readline()
    if not line: break
    m = json.loads(line)
    if m.get("id") == 2: out = m; break
p.kill()
print(json.dumps(out))
"""

# Runs on a peer: the whole of this file, then read_machine().
RUNNER = ("import json,sys; ns={'__name__':'remote_usage'}; exec(sys.stdin.read(),ns); "
          "print(json.dumps(ns['read_machine']()))")

WEEK = 7 * 86400
SESSION = 5 * 3600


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


def project(bar, now):
    """Add `projected` (percent left at reset at the pace so far) and `runs_out` (unix, if before reset)."""
    bar["projected"] = bar["runs_out"] = None
    win, resets, used = bar.get("window"), bar.get("resets"), bar.get("used")
    if not win or not resets or used is None:
        return bar
    start = resets - win
    elapsed = now - start
    if elapsed < 0.05 * win or elapsed > win:  # too early to extrapolate, or the window already rolled over
        return bar
    rate = used / elapsed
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


def claude_identity(path):
    files = [Path(path) / ".claude.json"]
    if path == str(HOME / ".claude"):
        files.append(HOME / ".claude.json")
    for f in files:
        try:
            oa = json.loads(f.read_text()).get("oauthAccount") or {}
        except (OSError, ValueError):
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

    if sys.platform != "darwin" or not (HOME / ".gemini/antigravity-cli/settings.json").is_file():
        return None
    # Test for the existing keychain record without asking for its password.
    login = subprocess.run(["security", "find-generic-password", "-s", "gemini", "-a", "antigravity"],
                           capture_output=True, timeout=5)
    if login.returncode == 0:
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
            accounts.append({"kind": "codex", "label": codex_label(login[1]), "home": path, "who": short(ident)})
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

def claude(acct):
    token = acct["_oauth"]["accessToken"]
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20",
                 "User-Agent": "herdr-usage"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        raise RuntimeError("login expired" if e.code == 401 else f"http {e.code}")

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
        resets, duration = calendar_month(time.time())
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
    limits = msg["result"]["rateLimits"]
    bars = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if w:
            mins = w.get("windowDurationMins")
            bars.append({"name": window(mins), "used": w["usedPercent"], "resets": w.get("resetsAt"),
                         "window": mins * 60 if mins else None})
    return bars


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
    if not number(balance) or balance < 0:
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
        out["bars"] = [project(b, now) for b in {"claude": claude, "codex": codex, "agy": agy}[acct["kind"]](acct)]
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
                if not kept["bars"] and a["bars"]:  # prefer the machine that could read it
                    a["also"] = kept["also"] + [kept["machine"]]
                    accounts[key] = a
                else:
                    kept["also"].append(m["name"])
    return {"at": int(time.time()),
            "machines": [{k: m[k] for k in ("id", "name", "error")} for m in machines],
            "accounts": list(accounts.values())}


def main():
    print(json.dumps(collect()))


if __name__ == "__main__":
    main()
