#!/usr/bin/env python3
"""Print remaining-quota data for every Claude and Codex subscription in the herdr-core fleet as JSON.

Usage: fetch.py

Nothing to configure. Each machine is searched for logins (Claude: ~/.claude and ~/.claude-*,
$CLAUDE_CONFIG_DIR; Codex: ~/.codex, ~/.codex-*, $CODEX_HOME). Every herdr-core peer (`hc machine ls`),
and the peers they know that this machine does not, is read through `hc exec -i` with this same file.
Tokens stay on the machine that owns the login; only quota data comes back.

Output: {"at": <unix>,
         "machines": [{"id", "name", "error"}],
         "accounts": [{"id", "label", "kind", "machine", "mid", "also", "bars", "error"}]}
A bar is {"name", "used", "resets", "window", "projected", "runs_out"}: `projected` is the percent left at
reset if the pace so far in this window continues, `runs_out` when it would hit zero first.
How each source works: README.md.
"""
import base64
import collections
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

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
    bar["projected"] = round(max(0.0, 100 - rate * win), 1)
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

    def ts(iso):
        return datetime.fromisoformat(iso).timestamp() if iso else None

    bars = []
    # `limits` is the newer shape and the only place model-scoped weekly limits appear.
    for lim in data.get("limits") or []:
        model = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        name = {"session": "5h", "weekly_all": "7d"}.get(lim.get("kind")) or model
        if name and lim.get("percent") is not None:
            bars.append({"name": name, "used": lim["percent"], "resets": ts(lim.get("resets_at")),
                         "window": SESSION if lim.get("kind") == "session" else WEEK})
    if not bars:
        for key, name, win in (("five_hour", "5h", SESSION), ("seven_day", "7d", WEEK)):
            w = data.get(key)
            if w and w.get("utilization") is not None:
                bars.append({"name": name, "used": w["utilization"], "resets": ts(w.get("resets_at")), "window": win})
    extra = data.get("extra_usage")
    if not bars and extra and extra.get("utilization") is not None:
        bars.append({"name": "mo", "used": extra["utilization"], "resets": None, "window": None})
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


def read_account(acct):
    out = {k: v for k, v in acct.items() if not k.startswith("_")}
    out.update(bars=[], error=None)
    try:
        now = time.time()
        out["bars"] = [project(b, now) for b in {"claude": claude, "codex": codex}[acct["kind"]](acct)]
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
