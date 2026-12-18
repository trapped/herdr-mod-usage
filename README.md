# herdr-mod-usage

A small panel for the [Herdr](https://herdr.dev) desktop app that shows how much quota is left on
your Claude, Codex and Antigravity accounts: one bar per rate-limit window (5-hour, 7-day, per-model),
in each agent's colour, with when it resets and how much you will likely have left by then. It sits in the sidebar, above the footer.

Some quota sources are undocumented and may change. The panel runs on macOS; other machines in the
fleet can be macOS or Linux. Needs herdr-core (`hc`) for the multi-machine view.

## Install

```sh
git clone https://github.com/trapped/herdr-mod-usage ~/.config/herdr-app/mods/usage
python3 ~/.config/herdr-app/mods/usage/sync.py
herdr-app do layout.switch '{"name":"main-mods"}'
```

The folder must be called `usage`.

## Discovery

The panel discovers subscriptions on each machine, and every machine shows
the same list.

- **On each machine** it looks for Claude logins in `~/.claude`, `~/.claude-*` and `$CLAUDE_CONFIG_DIR`,
  and for Codex ChatGPT logins in `~/.codex`, `~/.codex-*` and `$CODEX_HOME`. Directories with no
  OAuth login (and Codex API-key logins, which cannot report limits) are skipped. It also finds a
  signed-in Antigravity CLI on macOS, or an explicitly configured Google Cloud project using ADC.
- **Across machines** it asks `hc machine ls` for the herdr-core peers and reads each one through
  `hc exec -i`. A peer's peers that this machine does not know are reached through it (one hop), so a
  machine need not be paired with all the others.
- **The same login on two machines** is shown once, on the first machine, with the others listed
  after it in grey. Logins are matched by a hash of the account id; the id itself never leaves the machine.
- **Labels** come from the plan: `Claude Max 20x`, `Claude Ent`, `Codex Plus`. Two logins of one plan on
  one machine get their directory appended.

Accounts are grouped by machine. The machine name appears once beside the first account in the
group. Each rate-limit window shows its bar, percent left, time to refresh (`3d`), and projected
percent left at refresh (`→23%`). To hide a provider in a particular Herdr window, set
`hide_providers` in `~/.config/herdr-app/usage-sidebar.json` to a list of `claude`, `codex`, or `agy`.

The projection extrapolates the average pace of the current window: `used / elapsed * window`. It
shows nothing in the first 5% of a window. A red forecast such as `→-40%` means the current
pace would exceed the quota by 40% at reset. The tooltip also shows when the quota is expected
to run out. On the bar the solid part is what stays after that burn and the faded part is what
the pace spends before reset.

The panel refreshes every 5 minutes. A bar turns red below 10% left and grey when its last read
failed (it keeps the last good value); an unreachable machine keeps its last accounts in grey.
Hover a row for the details.

### Banked resets

Available resets appear in the account heading. `By` counts down to the suggested redemption time
and `Exp` counts down to the earliest known expiration. The expiry turns yellow within 24 hours
and red within 3 hours. Accounts with no current recommendation can show `Hold` alongside an
expiration. Hover for the exact times, the covered allowances and how
much they could refill. Click the badge to open the provider's Usage settings and confirm the
active account there.
Herdr's forecast assumes the observed rate of usage continues. It gives expiring credits a
15-minute buffer and treats overlapping limits as constraints on the same work.

For Codex, the forecast compares keeping the scheduled refresh, redeeming near expiry or projected
exhaustion, and redeeming earlier to leave time to use a second expiring credit. It accounts for
the new refresh times and the requirement that at least one covered allowance be below 80%
remaining. `↯` suggests Fast and `↯↯` suggests Ultrafast after the first redemption. The mod
checks the configured model and its advertised speeds, then applies the documented included-usage
rates to the observed pace. It suggests the lowest faster tier that lets you complete more work
by preserving the second reset. Hover for when to use it. See the [Codex included-usage rates](https://learn.chatgpt.com/docs/pricing?codex-pricing-speed=fast).

For Claude, the forecast respects the grant scope and checks whether a regular refresh comes first.
A model-specific grant can only reclaim usage covered by that grant. Claude Fast uses usage credits
directly. See [Claude Fast mode](https://code.claude.com/docs/en/fast-mode).

## The layout

Herdr replaces its shipped `main` layout on every start and never updates copies of it. So
`sync.py` derives a layout instead: `layouts/main-mods.json` is Herdr's current `main` plus the
edit in every mod's `layout.json`. The mod runs `sync.py` on every start, so the layout follows
Herdr updates. If an edit no longer fits, it is skipped and the rest is still written.

## How quota is read

### Claude

Each config dir has its own login. Claude Code stores its OAuth token in the macOS keychain
under the service name `Claude Code-credentials-<first 8 hex of sha256(config dir path)>`, with
`Claude Code-credentials` as the fallback. The secret is JSON; the token is
`claudeAiOauth.accessToken`. On other platforms it comes from the config directory's
`.credentials.json`.

| Account type | Fields used |
|---|---|
| Subscription | `limits[]`: `percent` (used) and `resets_at`; `kind` is `session` (5-hour), `weekly_all` (7-day) or `weekly_scoped`, whose `scope.model.display_name` names the model. Older shape: `five_hour` and `seven_day` with `utilization` |
| Enterprise | those are empty; `extra_usage.utilization` is the percent of the monthly limit, which resets at 00:00 UTC on the first of the next month |

Herdr can reuse Claude Code's account-matched `/usage` snapshot from `.claude.json`. It also shares
its own successful reads across the fleet for five minutes. If a refresh fails, snapshots up to
one hour old can supply stale bars for windows that are still open. Open `/usage` in Claude Code
to refresh the snapshot and let Claude Code renew an expired access token.

`fetch.py` reads the token and calls `/api/oauth/usage` in one process. It honors the provider's
`Retry-After` header and requests banked reset details with `cedar_ember=1` and the installed
Claude Code version at most once an hour per account on the owning machine. Grant eligibility and
scope come from `usable_now`, `clears`, and `percent_used`.

### Codex

`codex app-server` speaks JSON-RPC over stdio. Send `initialize`, then `initialized`, then
`account/rateLimits/read`, and read `rateLimits.primary` and `rateLimits.secondary` (either may
be null): `usedPercent`, `windowDurationMins`, `resetsAt` (unix seconds).
The same response contains `rateLimitResetCredits` with the available count and per-reset expiry
when the app-server and backend provide details.

- It needs a ChatGPT login. With an API key it fails with "chatgpt authentication required to
  read rate limits".
- One login per `CODEX_HOME`.

### Antigravity

With agy 1.1.11 or later, the panel reads the built-in JSON reports from
`agy --print /usage --output-format json` and `agy --print /credits --output-format json`.
These reports take no model turn. Model bars show remaining quota and reset times. The short labels
`G`, `3P`, and `A` stand for Gemini, Claude/GPT, and Argon. Hover for the full model group name.
The AI credits row appears only for positive balances and includes the expiration when available.

If the panel misses a working personal login, set `{"cli_login": true}` in
`~/.config/herdr-app/usage-agy.json` to skip macOS Keychain detection.

For a Google Cloud project, create `~/.config/herdr-app/usage-agy.json`, next to the
`mods` directory. Set `adc_project` to the project ID and optionally set `location` (defaults to
`global`). Sign in with Application Default Credentials and set their quota project to match.
If the project has a monthly Google Cloud spend cap, set `monthly_cap` to an object with
`amount` and `currency`. This shows the configured cap and when its calendar month rolls over
in Pacific time. It shows billing balance as unavailable because agy's reports do not include it.

### Fleet transport

A peer is read by sending it `fetch.py` on stdin (`hc exec -i --on <machine> -- python3 -c ...`):
it needs Python 3.9+ and the providers' normal logins, but not an installed copy of the mod. Tokens
stay on the machine that owns the login; only quota data comes back. A peer without Python is skipped,
an unreachable one is shown as stale. On Linux a Claude login is read from `<dir>/.credentials.json`.
Requires a herdr-core version with `hc exec -i` support.

## Files

| File | What it does |
|---|---|
| `main.js` | the panel |
| `fetch.py` | finds every account on the fleet, reads them and prints JSON |
| `layout.json` | where the panel goes in the window |
| `sync.py` | builds `layouts/main-mods.json` |
