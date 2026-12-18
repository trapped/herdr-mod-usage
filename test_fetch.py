import base64
from datetime import datetime, timezone
import json
import subprocess
import tempfile
import unittest
from urllib.error import HTTPError
from pathlib import Path
from unittest.mock import patch
import fetch


def jwt(claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"x.{body}.y"


class Home:
    """A throwaway $HOME with logins in it."""

    def __init__(self, test):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name)
        patcher = patch.object(fetch, "HOME", self.path)
        patcher.start()
        test.addCleanup(patcher.stop)
        env = patch.dict(fetch.os.environ, {key: "" for key in (
            "CLAUDE_CONFIG_DIR", "CODEX_HOME", "HERDR_APP_HOME", "CLOUDSDK_CONFIG", "GOOGLE_APPLICATION_CREDENTIALS")})
        env.start()
        test.addCleanup(env.stop)

    def claude(self, name, plan="max", tier="default_claude_max_20x", uuid="u1", token="t", in_home_json=False):
        d = self.path / name
        d.mkdir()
        (d / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": token, "subscriptionType": plan, "rateLimitTier": tier}}))
        if uuid:
            target = self.path / ".claude.json" if in_home_json else d / ".claude.json"
            target.write_text(json.dumps({"oauthAccount": {"accountUuid": uuid}}))
        return str(d)

    def codex(self, name, mode="chatgpt", plan="plus", account="a1"):
        d = self.path / name
        d.mkdir()
        auth = {"auth_mode": mode, "OPENAI_API_KEY": None}
        if mode == "chatgpt":
            auth["tokens"] = {"access_token": "t", "account_id": account,
                              "id_token": jwt({"https://api.openai.com/auth": {"chatgpt_plan_type": plan}})}
        (d / "auth.json").write_text(json.dumps(auth))
        return str(d)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.home = Home(self)
        patcher = patch.object(fetch.sys, "platform", "linux")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_finds_every_login_and_skips_the_rest(self):
        self.home.claude(".claude", plan="enterprise", tier="default_claude_zero", uuid="e")
        (self.home.path / ".claude-aws").mkdir()  # no OAuth login
        self.home.codex(".codex", mode="apikey")
        self.home.codex(".codex-sub", plan="self_serve_business_prolite")
        (self.home.path / ".claude.json").write_text("{}")  # a file, not a login dir
        labels = sorted(a["label"] for a in fetch.discover())
        self.assertEqual(labels, ["Claude Ent", "Codex Business Prolite"])

    def test_claude_label_carries_plan_and_multiplier(self):
        self.home.claude(".claude")
        self.assertEqual(fetch.discover()[0]["label"], "Claude Max 20x")

    def test_same_label_gets_a_directory_suffix(self):
        self.home.claude(".claude", plan="pro", tier="", uuid="a")
        self.home.claude(".claude-work", plan="pro", tier="", uuid="b")
        self.assertEqual(sorted(a["label"] for a in fetch.discover()), ["Claude Pro·claude", "Claude Pro·work"])

    def test_identity_is_stable_and_hides_the_account_id(self):
        self.home.claude(".claude", uuid="secret-uuid")
        who = fetch.discover()[0]["who"]
        self.assertNotIn("secret", who)
        self.assertEqual(who, fetch.short("secret-uuid"))

    def test_default_dir_falls_back_to_home_claude_json(self):
        self.home.claude(".claude", uuid="home-uuid", in_home_json=True)
        self.assertEqual(fetch.discover()[0]["who"], fetch.short("home-uuid"))

    def test_env_dir_is_included(self):
        d = self.home.claude("elsewhere", uuid="z")
        with patch.dict(fetch.os.environ, {"CLAUDE_CONFIG_DIR": d}):
            self.assertEqual([a["dir"] for a in fetch.discover()], [d])

    def test_macos_default_keychain_entry_is_only_for_the_default_dir(self):
        default, other = str(self.home.path / ".claude"), str(self.home.path / ".claude-aws")
        (self.home.path / ".claude").mkdir()
        (self.home.path / ".claude-aws").mkdir()
        secret = json.dumps({"claudeAiOauth": {"accessToken": "t"}})

        def security(cmd, **kw):
            hit = cmd[cmd.index("-s") + 1] == "Claude Code-credentials"
            return subprocess.CompletedProcess(cmd, 0 if hit else 44, secret if hit else "", "")

        with patch.object(fetch.sys, "platform", "darwin"), patch.object(fetch.subprocess, "run", side_effect=security):
            self.assertIsNotNone(fetch.claude_oauth(default))
            self.assertIsNone(fetch.claude_oauth(other))


class ProjectionTests(unittest.TestCase):
    DAY = 86400

    def test_mid_window(self):
        start, win = 0, 7 * self.DAY
        bar = {"used": 40, "window": win, "resets": start + win}
        fetch.project(bar, start + 3.5 * self.DAY)  # 40% in half the window: 80% by reset
        self.assertEqual(bar["projected"], 20.0)
        self.assertIsNone(bar["runs_out"])

    def test_runs_out_before_reset(self):
        win = 7 * self.DAY
        bar = {"used": 60, "window": win, "resets": win}
        fetch.project(bar, 3 * self.DAY)  # 60% in 3 days: empty on day 5
        self.assertEqual(bar["projected"], -40.0)
        self.assertEqual(bar["runs_out"], 5 * self.DAY)

    def test_too_early_unknown_or_rolled_over_has_no_projection(self):
        win = 7 * self.DAY
        for bar, now in (({"used": 5, "window": win, "resets": win}, 0.01 * win),
                         ({"used": 5, "window": None, "resets": win}, win / 2),
                         ({"used": 5, "window": win, "resets": None}, win / 2),
                         ({"used": 5, "window": win, "resets": win}, win + 100)):
            with self.subTest(bar=bar):
                fetch.project(bar, now)
                self.assertIsNone(bar["projected"])
                self.assertIsNone(bar["runs_out"])

    def test_nothing_used_keeps_everything(self):
        bar = {"used": 0, "window": 100, "resets": 100}
        fetch.project(bar, 50)
        self.assertEqual(bar["projected"], 100.0)


class ClaudeUsageTests(unittest.TestCase):
    NOW = 1800000000

    def setUp(self):
        self.home = Home(self)
        path = self.home.claude(".claude", uuid="current", in_home_json=True)
        self.account = {"kind": "claude", "dir": path, "who": fetch.short("current"),
                        "_oauth": {"accessToken": "token"}}
        self.native = self.home.path / ".claude.json"
        self.data = {"seven_day": {"utilization": 4, "resets_at": "2027-01-19T00:00:00Z"}}
        self.rate_limited = HTTPError(fetch.CLAUDE_USAGE, 429, "Too Many Requests", {"Retry-After": "1200"}, None)

    def snapshot(self, age, owner="current"):
        self.native.write_text(json.dumps({
            "oauthAccount": {"accountUuid": "current"},
            "cachedUsageUtilization": {"accountUuid": owner, "fetchedAtMs": (self.NOW - age) * 1000,
                                       "utilization": self.data},
        }))

    def test_native_snapshot_can_supply_usage_during_existing_backoff(self):
        with patch.object(fetch, "claude_version", return_value=None), \
                patch.object(fetch, "claude_usage", side_effect=self.rate_limited) as remote, \
                patch.object(fetch.time, "time", return_value=self.NOW):
            fetch.read_account(self.account)
            self.snapshot(3)
            row = fetch.read_account(self.account)
        remote.assert_called_once()
        self.assertIsNone(row["error"])
        self.assertEqual(row["at"], self.NOW - 3)
        self.assertEqual(row["bars"][0]["used"], 4)

    def test_stale_native_snapshot_keeps_bars_when_throttled(self):
        self.snapshot(350)
        with patch.object(fetch, "claude_version", return_value=None), \
                patch.object(fetch, "claude_usage", side_effect=self.rate_limited), \
                patch.object(fetch.time, "time", return_value=self.NOW):
            row = fetch.read_account(self.account)
        self.assertTrue(row["error"])
        self.assertEqual(row["at"], self.NOW - 350)
        self.assertEqual(row["bars"][0]["used"], 4)

    def test_snapshot_from_a_different_account_is_ignored(self):
        self.snapshot(3, owner="previous")
        with patch.object(fetch, "claude_version", return_value=None), \
                patch.object(fetch, "claude_usage", return_value={}) as remote, \
                patch.object(fetch.time, "time", return_value=self.NOW):
            row = fetch.read_account(self.account)
        remote.assert_called_once()
        self.assertEqual(row["bars"], [])

    def test_successful_fleet_reads_reuse_the_same_snapshot(self):
        with patch.object(fetch, "claude_version", return_value=None), \
                patch.object(fetch, "claude_usage", return_value=self.data) as remote, \
                patch.object(fetch.time, "time", side_effect=[self.NOW, self.NOW + 1]):
            first = fetch.read_account(self.account)
            second = fetch.read_account(self.account)
        remote.assert_called_once()
        self.assertEqual(first, second)

    def test_expired_access_token_does_not_make_a_usage_request(self):
        self.account["_oauth"]["expiresAt"] = (self.NOW - 1) * 1000
        with patch.object(fetch, "claude_usage") as remote, \
                patch.object(fetch.time, "time", return_value=self.NOW):
            row = fetch.read_account(self.account)
        remote.assert_not_called()
        self.assertEqual(row["error"], "Run /usage in Claude Code")

    def test_cached_window_is_dropped_after_it_resets(self):
        self.data["five_hour"] = {"utilization": 99, "resets_at": "2027-01-15T08:00:00Z"}
        self.snapshot(3)
        with patch.object(fetch, "claude_usage") as remote, \
                patch.object(fetch.time, "time", return_value=self.NOW):
            row = fetch.read_account(self.account)
        remote.assert_not_called()
        self.assertEqual([bar["name"] for bar in row["bars"]], ["7d"])

    def test_enterprise_monthly_spend_has_a_utc_reset(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc).timestamp()
        reset = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
        data = {"limits": [], "five_hour": None, "seven_day": None, "extra_usage": {"utilization": 42}}
        bars = fetch.claude_bars(data, now)
        self.assertEqual(bars, [{"name": "mo", "used": 42, "resets": reset, "window": 31 * 86400}])


class ResetTests(unittest.TestCase):
    HOUR = 3600
    NOW = 1800000000

    def bar(self, name, used, duration, until):
        return fetch.project({"name": name, "used": used, "window": duration, "resets": self.NOW + until}, self.NOW)

    def codex(self, *expiries):
        return {"availableCount": len(expiries), "credits": [
            {"status": "available", "resetType": "codexRateLimits", "expiresAt": self.NOW + expiry}
            for expiry in expiries]}

    def test_codex_keeps_count_only_inventory(self):
        bars = [self.bar("7d", 57, fetch.WEEK, 70 * self.HOUR)]
        inv = fetch.codex_resets({"availableCount": 2, "credits": None}, bars, self.NOW)
        self.assertEqual(fetch.reset_advice(inv, bars, "codex", self.NOW)["advice"]["state"], "check")
        self.assertEqual(inv["count"], 2)

    def test_codex_early_option_can_keep_second_credit_usable_without_more_work(self):
        bars = [self.bar("7d", 57, fetch.WEEK, 70 * self.HOUR)]
        inv = fetch.codex_resets(self.codex(26 * self.HOUR, 52 * self.HOUR), bars, self.NOW)
        advice = fetch.reset_advice(inv, bars, "codex", self.NOW)["advice"]
        self.assertEqual(advice["state"], "due")
        self.assertEqual(advice["target"], self.NOW + 26 * self.HOUR - fetch.RESET_BUFFER)
        self.assertLess(advice["paired"], advice["target"])
        self.assertEqual(advice["pair_gain"], 0)

    def test_codex_speed_options_use_the_configured_speed_and_plan(self):
        offered = {"model": "gpt-6.2-sol", "current": "priority", "tiers": ["priority", "ultrafast"]}
        self.assertEqual(fetch.codex_speeds("pro", offered), (("ultrafast", 3),))
        self.assertEqual(fetch.codex_speeds("prolite", offered), ())
        self.assertEqual(fetch.codex_speeds("self_serve_business_prolite", offered), ())

    def test_codex_recommends_the_lowest_speed_that_makes_the_second_reset_useful(self):
        bars = [self.bar("7d", 86, fetch.WEEK, 47 * self.HOUR)]
        speeds = (("fast", 2), ("ultrafast", 6))
        for hours, recommendation in ((40, None), (25, "fast"), (11, "ultrafast")):
            with self.subTest(second_expires_in=hours):
                inv = fetch.codex_resets(self.codex(2 * self.HOUR, hours * self.HOUR), bars, self.NOW)
                advice = fetch.reset_advice(inv, bars, "codex", self.NOW, speeds)["advice"]
                self.assertEqual(advice.get("speed"), recommendation)
                if recommendation:
                    self.assertGreater(advice["gain"], 0)
                    self.assertLessEqual(advice["target"], advice["speed_from"])
                    self.assertLess(advice["speed_from"], advice["speed_until"])

    def test_codex_recommends_projected_exhaustion_when_it_serves_more_work(self):
        bars = [self.bar("7d", 75, fetch.WEEK, 150 * self.HOUR)]
        inv = fetch.codex_resets(self.codex(24 * self.HOUR), bars, self.NOW)
        advice = fetch.reset_advice(inv, bars, "codex", self.NOW)["advice"]
        self.assertEqual(advice["state"], "due")
        self.assertEqual(advice["target"], self.NOW + 6 * self.HOUR)
        self.assertGreater(advice["gain"], 0)

    def test_codex_natural_refresh_before_expiry_can_make_grant_ineligible(self):
        bars = [self.bar("7d", 30, fetch.WEEK, self.HOUR)]
        inv = fetch.codex_resets(self.codex(4 * self.HOUR), bars, self.NOW)
        advice = fetch.reset_advice(inv, bars, "codex", self.NOW)["advice"]
        self.assertEqual(advice["state"], "hold")

    def test_codex_simulation_treats_concurrent_windows_as_a_shared_constraint(self):
        now = self.NOW
        bars = [self.bar("5h", 99, fetch.SESSION, 3 * self.HOUR), self.bar("7d", 50, fetch.WEEK, 70 * self.HOUR)]
        rates = [1 / 60, 1 / 60]
        self.assertEqual(fetch.simulate_codex(bars, rates, now, now + self.HOUR, ())[0], 60)
        self.assertEqual(fetch.simulate_codex(bars, rates, now, now + self.HOUR, (now,))[0], self.HOUR)

    def claude(self, clears, used, kind="weekly", fable=False):
        return {"cedar_ember": {"eligible": True, "grants": [
            {"resets_left": 1, "ends_at": self.NOW + 24 * self.HOUR, "clears": clears, "percent_used": used,
             "type": kind, "gives_back_weekly": fable, "usable_now": True}]}}

    def test_claude_fable_scope_does_not_clear_general_weekly_limit(self):
        inv = fetch.claude_resets(self.claude(["seven_day_overage_included"], {"seven_day_overage_included": 100},
                                             kind="full", fable=True), self.NOW)
        fable = self.bar("Fable", 100, fetch.WEEK, 48 * self.HOUR)
        weekly = self.bar("7d", 100, fetch.WEEK, 48 * self.HOUR)
        advice = fetch.reset_advice(inv, [fable, weekly], "claude", self.NOW)["advice"]
        self.assertNotEqual(advice["state"], "use")
        advice = fetch.reset_advice(inv, [fable], "claude", self.NOW)["advice"]
        self.assertEqual((advice["state"], advice["grant"]["scope"]), ("use", "Fable reset"))

    def test_claude_holds_through_regular_refresh_and_ages_cached_advice(self):
        inv = fetch.claude_resets(self.claude(["seven_day"], {"seven_day": 17}), self.NOW)
        bars = [self.bar("7d", 17, fetch.WEEK, 8 * self.HOUR)]
        self.assertEqual(fetch.reset_advice(inv, bars, "claude", self.NOW)["advice"]["state"], "hold")
        self.assertEqual(fetch.reset_advice(inv, bars, "claude", self.NOW + 2 * self.HOUR)["advice"]["state"], "stale")

    def test_claude_429_backoff_is_shared_across_reads(self):
        Home(self)
        error = HTTPError(fetch.CLAUDE_USAGE, 429, "Too Many Requests", {"Retry-After": "1200"}, None)
        acct = {"who": "test", "dir": str(fetch.HOME / ".claude"), "_oauth": {}}
        with patch.object(fetch, "claude_version", return_value="2.1.332"), \
                patch.object(fetch, "claude_usage", side_effect=[error, {}]) as read:
            self.assertEqual(fetch.claude_read(acct, self.NOW)[-1], "Claude usage rate limited")
            self.assertEqual(fetch.claude_read(acct, self.NOW + 1199)[-1], "Claude usage rate limited")
            self.assertIsNone(fetch.claude_read(acct, self.NOW + 1200)[-1])
        self.assertEqual([call.args[-1] for call in read.call_args_list], ["2.1.332", None])


class AgyUsageTests(unittest.TestCase):
    def test_explicit_cli_login_skips_keychain_detection(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(fetch.os.environ, {"HERDR_APP_HOME": root}), \
                patch.object(fetch.shutil, "which", return_value="/bin/agy"), patch.object(fetch.subprocess, "run") as run:
            (Path(root) / "usage-agy.json").write_text('{"cli_login": true}')
            self.assertEqual(fetch.agy_login()["_binary"], "/bin/agy")
            run.assert_not_called()

    def test_quota_groups_keep_their_windows_and_reset_times(self):
        reset = datetime(2026, 12, 1, 8, tzinfo=timezone.utc).timestamp()
        report = {"groups": [{"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.75,
             "reset_time": "2026-12-01T08:00:00Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.0, "reset_in_seconds": 3600},
            {"id": "disabled", "disabled": True, "remaining_fraction": 1.0},
        ]}]}
        weekly, session = fetch.agy_quota(report, reset - 7200)
        self.assertEqual((weekly["name"], weekly["used"], weekly["window"], weekly["resets"]),
                         ("G 7d", 25, fetch.WEEK, reset))
        self.assertEqual((session["name"], session["used"], session["window"], session["resets"]),
                         ("G 5h", 100, fetch.SESSION, reset - 3600))

    def test_credits_show_only_positive_balances_with_expiration(self):
        row, = fetch.agy_credits({"remaining_credits": 12, "expires_at": "2026-12-01T08:00:00Z"})
        self.assertEqual(row["value"], "12 credits")
        self.assertEqual(row["expires"], datetime(2026, 12, 1, 8, tzinfo=timezone.utc).timestamp())
        self.assertEqual(fetch.agy_credits({"remaining_credits": 0}), [])
        self.assertEqual(fetch.agy_credits({}), [])

    def test_report_accepts_builtin_json_and_rejects_model_output(self):
        msg = {"status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": {"groups": []}}}
        with patch.object(fetch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(msg))) as run:
            self.assertEqual(fetch.agy_report("/bin/agy", "usage", {}), {"groups": []})
            self.assertIn("/usage", run.call_args.args[0])
            self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        msg["num_turns"] = 1
        with patch.object(fetch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(msg))):
            with self.assertRaisesRegex(RuntimeError, "agy /usage failed"):
                fetch.agy_report("/bin/agy", "usage", {})

    def test_vertex_cap_with_empty_reports_has_a_reset_but_no_balance(self):
        now = datetime(2026, 12, 1, 7, tzinfo=timezone.utc).timestamp()
        account = {"_binary": "/bin/agy", "_agy": {"adc_project": "example-project",
                   "monthly_cap": {"amount": 100, "currency": "EUR"}}}
        with patch.object(fetch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "1.5.18")), \
                patch.object(fetch, "agy_report", return_value={"groups": []}) as read, \
                patch.object(fetch.time, "time", return_value=now):
            row, = fetch.agy(account)
        read.assert_called_once()
        self.assertEqual(read.call_args.args[1], "usage")
        self.assertEqual(read.call_args.args[2]["GOOGLE_CLOUD_QUOTA_PROJECT"], "example-project")
        self.assertEqual(row["value"], "€100 cap")
        self.assertEqual(row["resets"], now + 3600)
        self.assertNotIn("used", row)


def machine(name, accounts=(), peers=(), me=None):
    return {"self": {"id": me or f"id-{name}", "name": name}, "peers": list(peers), "accounts": list(accounts)}


def acct(who, kind="claude", bars=True):
    return {"kind": kind, "who": who, "label": kind, "bars": [{"name": "7d"}] if bars else [], "error": None}


class FleetTests(unittest.TestCase):
    """collect() with the topology and every machine's answer faked."""

    def run_fleet(self, top, local, remotes):
        def attempt(name, via=None):
            r = remotes[name]
            return (None, r) if isinstance(r, str) else (r, None)
        with patch.object(fetch, "topology", return_value=top), patch.object(fetch, "read_accounts", return_value=local), \
                patch.object(fetch, "attempt", side_effect=attempt) as att:
            return fetch.collect(), att

    def top(self, *peers):
        return {"self": {"id": "id-here", "name": "core-name"}, "peers": [{"id": f"id-{p}", "name": p} for p in peers]}

    def test_every_machine_shows_up_and_peers_name_this_one(self):
        data, _ = self.run_fleet(
            self.top("a", "b"), [acct("l")],
            {"a": machine("a", [acct("x")], peers=[{"id": "id-here", "name": "laptop"}]), "b": machine("b", [acct("y")])})
        self.assertEqual([m["name"] for m in data["machines"]], ["laptop", "a", "b"])
        self.assertEqual({(a["machine"], a["who"]) for a in data["accounts"]}, {("laptop", "l"), ("a", "x"), ("b", "y")})

    def test_unnamed_by_peers_falls_back_to_core_name(self):
        data, _ = self.run_fleet(self.top("a"), [], {"a": machine("a")})
        self.assertEqual(data["machines"][0]["name"], "core-name")

    def test_same_login_on_two_machines_is_one_account_with_also(self):
        data, _ = self.run_fleet(self.top("a"), [acct("same")], {"a": machine("a", [acct("same")])})
        self.assertEqual(len(data["accounts"]), 1)
        self.assertEqual(data["accounts"][0]["also"], ["a"])

    def test_offline_machine_is_an_error_not_a_failure(self):
        data, _ = self.run_fleet(self.top("a", "b"), [acct("l")], {"a": "offline", "b": machine("b", [acct("y")])})
        errors = {m["name"]: m["error"] for m in data["machines"]}
        self.assertEqual(errors["a"], "offline")
        self.assertIsNone(errors["b"])
        self.assertEqual(len(data["accounts"]), 2)

    def test_machine_without_python_has_no_accounts_and_no_error(self):
        data, _ = self.run_fleet(self.top("a"), [], {"a": None})
        self.assertEqual(data["machines"][1], {"id": "id-a", "name": "a", "error": None})

    def test_relays_through_a_peer_to_a_machine_only_it_knows(self):
        remotes = {"a": machine("a", peers=[{"id": "id-far", "name": "far"}]), "far": machine("far", [acct("f")])}
        data, att = self.run_fleet(self.top("a"), [], remotes)
        att.assert_any_call("far", "a")
        self.assertEqual([a["machine"] for a in data["accounts"]], ["far"])


class RemoteTests(unittest.TestCase):
    def test_remote_runs_through_hc_exec_with_the_source_on_stdin(self):
        out = json.dumps(machine("a"))
        with patch.object(fetch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, out, "")) as run, \
                patch.object(fetch, "hc_bin", return_value="/bin/hc"):
            fetch.remote("a")
        args, kwargs = run.call_args
        self.assertEqual(args[0][:6], ["/bin/hc", "exec", "-i", "--on", "a", "--"])
        self.assertIn("def read_machine", kwargs["input"])

    def test_relay_nests_hc_exec(self):
        with patch.object(fetch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as run, \
                patch.object(fetch, "hc_bin", return_value="/bin/hc"):
            fetch.remote("far", via="a")
        self.assertEqual(run.call_args[0][0][:12],
                         ["/bin/hc", "exec", "-i", "--on", "a", "--", "hc", "exec", "-i", "--on", "far", "--"])

    def test_missing_python_is_not_an_error(self):
        with patch.object(fetch.subprocess, "run", return_value=subprocess.CompletedProcess([], 127, "", "not found")):
            self.assertIsNone(fetch.remote("a"))

    def test_other_failures_raise_with_the_last_stderr_line(self):
        with patch.object(fetch.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "x\nhost down")):
            with self.assertRaisesRegex(RuntimeError, "host down"):
                fetch.remote("a")

    def test_reader_runs_in_a_fresh_python_without_the_mod_installed(self):
        # The actual stdin transport and exec namespace, minus hc.
        home = Home(self)
        r = subprocess.run([fetch.sys.executable, "-c", fetch.RUNNER], input=Path(fetch.__file__).read_text(),
                           capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "HOME": str(home.path)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["accounts"], [])


if __name__ == "__main__":
    unittest.main()
