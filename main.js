import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import { exec, theme, props, appHome, layout, run, checking } from "herdr";

// Remaining quota for each subscription, one bar per rate-limit window.
// fetch.py reads accounts on every machine in the herdr-core fleet.
// sync.py adds the block to layouts/main-mods.json, derived from Herdr's current main layout.

const REFRESH_MS = 5 * 60 * 1000;
const EXPIRY_WARNING = 24 * 3600;
const EXPIRY_URGENT = 3 * 3600;
const ROW = 18;
const PAD = 8;
const ACCOUNT_GAP = 3;
const GROUP_GAP = 7;
// Each agent's brand colour (Herdr's program table only has monochrome tiles). An account's
// `color` in usage.json overrides it.
const BRAND = { claude: "#d97757", codex: "#10a37f", agy: "#4285f4" };
const USAGE_SETTINGS = { claude: "https://claude.ai/settings/usage", codex: "https://chatgpt.com/codex/settings/usage" };

function find(node, id) {
  if (node?.id === id) return node;
  for (const child of node?.children ?? []) {
    const found = find(child, id);
    if (found) return found;
  }
  return null;
}

function until(resets) {
  if (!resets) return "";
  const mins = Math.max(0, Math.round((resets - Date.now() / 1000) / 60));
  if (mins >= 2880) return `resets in ${Math.round(mins / 1440)}d`;
  if (mins >= 120) return `resets in ${Math.round(mins / 60)}h`;
  return `resets in ${mins}m`;
}

// "40m", "14h", "3d": time remaining until a quota deadline.
function compact(target, now = Date.now() / 1000) {
  const mins = Math.round((target - now) / 60);
  if (mins <= 0) return "↺";
  if (mins >= 2880) return `${Math.round(mins / 1440)}d`;
  if (mins >= 120) return `${Math.round(mins / 60)}h`;
  return `${mins}m`;
}

function projectedPercent(left, projected) {
  const wholeLeft = Math.round(left);
  const wholeProjected = Math.round(projected);
  const tenthProjected = Math.round(projected * 10) / 10;
  if ((wholeProjected === 0 && tenthProjected < 0) ||
      (wholeProjected === wholeLeft && tenthProjected < Math.min(left, wholeLeft))) {
    return `${tenthProjected}%`;
  }
  return `${wholeProjected}%`;
}

function resetTime(epoch) {
  const date = new Date(epoch * 1000);
  const time = `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  const day = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][date.getDay()];
  return `${day} ${date.getDate()}/${date.getMonth() + 1}/${date.getFullYear()} ${time}`;
}

function resetBadge(account, now) {
  const info = account.resets;
  if (!info?.count) return null;
  const grants = info.grants.filter((g) => g.expires === null || g.expires > now);
  const count = info.count - info.grants.filter((g) => g.expires !== null && g.expires <= now)
    .reduce((sum, g) => sum + g.count, 0);
  if (!count) return null;
  const a = info.advice;
  const stale = account.error || now - (account.at ?? 0) > 2 * REFRESH_MS / 1000 || a.state === "stale";
  const state = stale ? "stale" : a.grant?.expires && a.grant.expires <= now ? "check" : a.state;
  const target = a.target ?? (a.grant?.expires && a.grant.expires - 15 * 60);
  const speed = state === "due" && target > now ? a.speed : null;
  const speedName = { fast: "Fast", ultrafast: "Ultrafast" }[speed];
  const zap = { fast: " ↯", ultrafast: " ↯↯" }[speed] ?? "";
  const status = { use: "Use now", due: target >= now + 30 ? `By ${compact(target, now)}` : "Check now",
    hold: "Hold", check: "Check", stale: "Stale" }[state];
  const nextExpiry = Math.min(...grants.map((g) => g.expires ?? Infinity));
  const expiresIn = nextExpiry - now;
  const missingDetails = count > grants.reduce((sum, g) => sum + g.count, 0);
  const expiry = nextExpiry === Infinity ? (missingDetails ? "Exp ?" : "No exp")
    : `Exp ${expiresIn < 30 ? "<1m" : compact(nextExpiry, now)}`;
  const expiryTone = stale || expiresIn > EXPIRY_WARNING ? null
    : expiresIn <= EXPIRY_URGENT ? "urgent" : "soon";
  const details = grants.map((g) => {
    const refill = Object.entries(g.used).map(([key, percent]) => {
      const name = { five_hour: "5h", seven_day: "7d", seven_day_overage_included: "Fable" }[key] ?? key;
      return `${name} +${Math.round(percent)}%`;
    }).join(", ");
    const expiry = g.expires ? `expires ${resetTime(g.expires)}` : "no expiry reported";
    return `${g.count} ${g.scope} · ${expiry}${refill ? ` · ${refill} at last read` : ""}`;
  });
  if (missingDetails) details.push("Some reset details are unavailable.");
  if (stale) details.push(`Refresh pending · last read ${resetTime(info.at)}`);
  else {
    if (state === "use") details.push("Redeem in the provider’s Usage settings to keep working.");
    if (state === "due" && target > now) details.push(`Suggested redemption by ${resetTime(target)}.`);
    if (state === "due" && a.recovery != null) details.push(`At the current pace, the reset restores up to ${a.recovery}% at the suggested time.`);
    if (state === "due" && a.forecast_end && a.gain === 0) details.push("The regular refresh also covers your current pace. Redeem if you expect extra work.");
    if (a.reason) details.push(a.reason);
    if (a.forecast_end && a.gain > 0) details.push(`About ${a.gain}h more work at this pace through ${resetTime(a.forecast_end)}.`);
    if (speedName) {
      details.push(`After the first reset, use ${speedName} from ${resetTime(a.speed_from)} to ${resetTime(a.speed_until)} as needed to qualify for the second reset.`);
    } else if (a.paired > now) {
      let effect = "keeps the second reset in play";
      if (a.pair_gain > 0) effect += ` and adds about ${a.pair_gain}h of work`;
      if (a.pair_gain < 0) effect += ` with about ${-a.pair_gain}h less work overall`;
      details.push(`Redeeming by ${resetTime(a.paired)} ${effect} at this pace.`);
    }
    if (state === "hold" && account.kind === "claude") {
      const weekly = account.bars.find((b) => b.name === "7d");
      if (weekly?.resets > now && weekly.resets < (grants[0]?.expires ?? Infinity))
        details.push(`Review after the regular refresh ${resetTime(weekly.resets)}.`);
    }
    if (a.prefer && state === "due" && target > now) details.push(`Use ${account.label} for flexible work before this deadline.`);
  }
  details.push("Click the badge to open Usage settings.");
  return { label: `↻${count} · ${status}${zap}`, speedName, expiry, expiryTone,
    tip: details.join("\n"), state, url: USAGE_SETTINGS[account.kind] };
}

function badge(r, t, i, collapsed) {
  const color = r.state === "use" ? t.blocked : r.state === "due" ? t.muted : t.dim;
  const expiryColor = r.expiryTone === "urgent" ? t.blocked : r.expiryTone === "soon" ? t.ansi3 : color;
  const label = h_flex().id(`ur-${i}`).gap(3).items_center().text_size(10).text_color(color).cursor_pointer()
    .accessibility_label([r.label, r.speedName, r.expiry, "Open Usage settings"].filter(Boolean).join(" · "))
    .on_click((_event, cx) => cx.open_url(r.url))
    .child(div().min_w(0).truncate().child(`${r.label} ·`))
    .child(div().flex_none().text_color(expiryColor).child(r.expiry));
  return collapsed ? label.flex_1().min_w(0).overflow_hidden() : label.flex_none();
}

export default class Usage extends View {
  init(_props, cx) {
    try { this.data = JSON.parse(localStorage.getItem("usage") ?? "null"); } catch { this.data = null; }
    if (checking()) return;
    // Herdr updates its `main` layout but never a copy: rebuild ours from it on every start.
    cx.spawn(async () => {
      try {
        const r = await exec("python3", [`${appHome()}/mods/usage/sync.py`]);
        if (r.code !== 0) console.log(r.stderr.trim());
      } catch (e) { console.log(`usage: ${e}`); }
    });
    cx.timer.every(REFRESH_MS, (cx) => this.refresh(cx));
    this.refresh(cx);
  }

  refresh(cx) {
    if (this.busy) return;
    this.busy = true;
    cx.spawn(async (cx) => {
      try {
        const r = await exec("python3", [`${appHome()}/mods/usage/fetch.py`], { timeout: 120000 });
        const data = JSON.parse(r.stdout);
        // A failed read keeps the last good bars, marked stale, rather than blanking the row.
        const old = this.data?.accounts ?? [];
        for (const a of data.accounts) {
          const prev = old.find((o) => o.id === a.id);
          if (a.error && prev && (!a.bars.length || (prev.at ?? this.data.at) > a.at)) {
            a.bars = prev.bars;
            a.resets = prev.resets;
            a.at = prev.at ?? this.data.at;
          } else a.at ??= data.at;
        }
        // An unreachable machine keeps its accounts too, stale, unless another machine now reports them.
        for (const m of data.machines ?? []) {
          if (!m.error) continue;
          for (const prev of old) {
            if (prev.mid === m.id && (prev.bars?.length || prev.resets?.count) &&
                !data.hidden_providers?.includes(prev.kind) && !data.accounts.some((a) => a.id === prev.id))
              data.accounts.push({ ...prev, error: m.error, at: prev.at ?? this.data.at });
          }
        }
        this.data = data;
        this.fetchFailed = false;
        localStorage.setItem("usage", JSON.stringify(data));
      } catch (e) {
        this.fetchFailed = true;
        console.log(`usage: ${e}`);
      }
      this.busy = false;
      cx.notify();
    });
  }

  render() {
    const t = theme();
    const width = find(layout(), "sidebar")?.size?.px;
    const collapsed = (width ?? Infinity) < 160;
    const padding = collapsed ? 6 : 16;
    const now = Date.now() / 1000;
    const rows = [];
    const groups = new Map((this.data?.machines ?? []).map((m) => [m.id, []]));
    for (const a of this.data?.accounts ?? []) {
      const group = a.mid ?? a.machine;
      if (!groups.has(group)) groups.set(group, []);
      groups.get(group).push(a);
    }
    for (const accounts of groups.values()) {
      for (const [i, a] of accounts.entries()) {
        const error = a.error ?? (this.fetchFailed ? "refresh failed" : null);
        const where = [a.machine, ...(a.also ?? [])].filter(Boolean).join(", ");
        const gap = !rows.length ? 0 : i === 0 ? GROUP_GAP : ACCOUNT_GAP;
        const reset = resetBadge({ ...a, error }, now);
        rows.push({ heading: a.label, group: i === 0 ? a.machine : "", where, gap, reset });
        if (!a.bars.length) rows.push({ error: error ?? (a.kind === "agy" ? "Quota unavailable" : "no data") });
        for (const b of a.bars) rows.push({ account: a.label, where, color: a.color ?? BRAND[a.kind], stale: Boolean(error), error, ...b });
      }
    }

    // The block is as tall as its rows: ask the layout to follow when the count changes.
    const id = props()?.block;
    const gaps = rows.reduce((total, r) => total + (r.gap ?? 0), 0);
    const want = Math.max(1, rows.length) * ROW + gaps + PAD * 2 + 1;
    if (id && rows.length && find(layout(), id)?.size?.px !== want) run("layout.resize", { id, px: want });

    const root = v_flex().size_full().bg(t.chrome).border_t(1).border_color(t.border).px(padding).py(PAD).text_size(11.5);
    if (!rows.length) return root.justify_center().text_color(t.dim).child(collapsed ? "" : (this.data ? "No accounts configured" : "Reading quota…"));

    return root.children(rows.flatMap((r, i) => {
      if (r.heading !== undefined) {
        const tip = r.reset ? [r.heading, r.where, r.reset.tip].filter(Boolean).join("\n") : `${r.heading} · ${r.where}`;
        const separate = r.gap === GROUP_GAP;
        const heading = h_flex().id(`uh-${i}`).h(ROW).mt(separate ? 0 : r.gap).flex_none().gap(6).items_center().tooltip(tip);
        const label = collapsed ? heading.when(Boolean(r.reset), (el) => el.child(badge(r.reset, t, i, true)))
          : heading
          .child(div().flex_1().truncate().text_color(t.muted).child(r.heading))
          .when(Boolean(r.reset), (el) => el.child(badge(r.reset, t, i, false)))
          .when(Boolean(r.group), (el) => el.child(div().flex_none().truncate().text_size(10).text_color(t.dim).child(r.group)));
        if (!separate) return label;
        // Center a dashed rule inside the existing machine gap.
        const count = Math.max(1, Math.round(((width ?? 260) - 2 * padding) / 9));
        const divider = h_flex().h(GROUP_GAP).flex_none().items_center().gap(4)
          .children(Array.from({ length: count }, () => div().flex_1().h(1).bg(t.border)));
        return [divider, label];
      }
      if (r.value !== undefined) {
        const deadline = r.expires || r.resets;
        const deadlineText = r.expires
          ? (r.expires * 1000 <= Date.now() ? "expired" : `expires in ${compact(r.expires)}`)
          : until(r.resets);
        const tip = `${r.account} · ${r.title}: ${r.value}`
          + (deadlineText ? `, ${deadlineText}` : "")
          + (r.expires && r.resets ? `, ${until(r.resets)}` : "")
          + (r.stale ? ` (stale: ${r.error})` : "");
        const row = h_flex().h(ROW).flex_none().gap(6).items_center().tooltip(tip);
        if (collapsed) return row.child(div().truncate().text_color(t.dim).child(r.name ?? ""));
        return row
          .child(div().w(30).flex_none().truncate().text_color(t.dim).child(r.name ?? ""))
          .child(div().flex_1().truncate().text_color(r.stale ? t.dim : t.muted).child(r.value))
          .child(div().w(24).flex_none().flex().justify_end().text_color(t.dim).child(deadline ? compact(deadline) : ""));
      }
      if (r.used === undefined) return div().h(ROW).flex_none().truncate().text_color(t.dim).child(collapsed ? "" : r.error);

      const left = Math.min(100, 100 - r.used);
      const passed = r.resets && r.resets * 1000 < Date.now(); // stale bar whose window has rolled over
      const proj = r.projected === null || r.projected === undefined || passed ? null : Math.min(left, r.projected);
      const forecast = proj === null ? "" : projectedPercent(left, proj);
      const color = r.stale ? t.dim : left < 10 ? t.blocked : (r.color ?? t.accent);
      const projColor = proj !== null && proj < 10 ? t.blocked : t.muted;
      const reset = r.resets ? compact(r.resets) : "";
      const tip = `${r.account} ${r.title ?? r.name}: ${Math.round(left)}% left${r.resets ? `, ${until(r.resets)}` : ""}`
        + (forecast ? `; at this pace ${forecast} left at reset` : "")
        + (forecast && r.runs_out > Date.now() / 1000 ? ` (runs out in ${compact(r.runs_out)})` : "")
        + (r.stale ? ` (stale: ${r.error})` : "") + (r.where ? ` · ${r.where}` : "");
      // Solid: what stays after the projected burn. Faded: what the pace says is spent before reset.
      const available = Math.max(0, left);
      const keep = Math.max(0, proj ?? left);
      const bar = h_flex().flex_1().h(4).rounded(2).overflow_hidden().bg(t.border)
        .when(keep > 0, (el) => el.child(div().h_full().flex_basis(0).flex_grow(keep).bg(color)))
        .when(available > keep, (el) => el.child(div().h_full().flex_basis(0).flex_grow(available - keep).bg(color).opacity(0.35)))
        .when(available < 100, (el) => el.child(div().h_full().flex_basis(0).flex_grow(100 - available)));
      const row = h_flex().id(`u-${i}`).h(ROW).flex_none().gap(6).items_center().tooltip(tip);
      if (collapsed) return row.child(bar);
      return row
        .child(div().w(30).flex_none().truncate().text_color(t.dim).child(r.name ?? ""))
        .child(bar)
        .child(div().w(30).flex_none().flex().justify_end().text_color(r.stale ? t.dim : t.muted).child(`${Math.round(left)}%`))
        .child(div().w(24).flex_none().flex().justify_end().text_color(t.dim).child(reset))
        .child(div().w(48).flex_none().flex().justify_end().text_color(r.stale ? t.dim : projColor).child(forecast ? `→${forecast}` : ""));
    }));
  }
}
