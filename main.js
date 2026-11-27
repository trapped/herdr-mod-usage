import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import { exec, theme, props, appHome, layout, run } from "herdr";

// Remaining quota for each subscription, one bar per rate-limit window.
// fetch.py reads accounts on every machine in the herdr-core fleet.
// sync.py adds the block to layouts/main-mods.json, derived from Herdr's current main layout.

const REFRESH_MS = 5 * 60 * 1000;
const ROW = 18;
const PAD = 8;
const GAP = 5; // between accounts
// Each agent's brand colour (Herdr's program table only has monochrome tiles). An account's
// `color` in usage.json overrides it.
const BRAND = { claude: "#d97757", codex: "#10a37f", agy: "#4285f4" };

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

// "40m", "14h", "3d": how long until the window resets.
function compact(resets) {
  const mins = Math.round((resets - Date.now() / 1000) / 60);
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

export default class Usage extends View {
  init(_props, cx) {
    try { this.data = JSON.parse(localStorage.getItem("usage") ?? "null"); } catch { this.data = null; }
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
          if (a.error && prev?.bars?.length) { a.bars = prev.bars; a.at = prev.at ?? this.data.at; } else a.at = data.at;
        }
        // An unreachable machine keeps its accounts too, stale, unless another machine now reports them.
        for (const m of data.machines ?? []) {
          if (!m.error) continue;
          for (const prev of old) {
            if (prev.mid === m.id && prev.bars?.length && !data.accounts.some((a) => a.id === prev.id))
              data.accounts.push({ ...prev, error: m.error, at: prev.at ?? this.data.at });
          }
        }
        this.data = data;
        localStorage.setItem("usage", JSON.stringify(data));
      } catch (e) {
        console.log(`usage: ${e}`);
      }
      this.busy = false;
      cx.notify();
    });
  }

  render() {
    const t = theme();
    const collapsed = (find(layout(), "sidebar")?.size?.px ?? Infinity) < 160;
    const rows = [];
    for (const a of this.data?.accounts ?? []) {
      const where = [a.machine, ...(a.also ?? [])].filter(Boolean).join(", ");
      rows.push({ heading: a.label, where });
      if (!a.bars.length) rows.push({ error: a.error ?? (a.kind === "agy" ? "Quota unavailable" : "no data") });
      for (const b of a.bars) rows.push({ account: a.label, where, color: a.color ?? BRAND[a.kind], stale: Boolean(a.error), error: a.error, ...b });
    }

    // The block is as tall as its rows: ask the layout to follow when the count changes.
    const id = props()?.block;
    const gaps = rows.filter((r, i) => i > 0 && r.heading !== undefined).length;
    const want = Math.max(1, rows.length) * ROW + gaps * GAP + PAD * 2 + 1;
    if (id && rows.length && find(layout(), id)?.size?.px !== want) run("layout.resize", { id, px: want });

    const root = v_flex().size_full().bg(t.chrome).border_t(1).border_color(t.border).px(collapsed ? 6 : 16).py(PAD).text_size(11.5);
    if (!rows.length) return root.justify_center().text_color(t.dim).child(collapsed ? "" : (this.data ? "No accounts configured" : "Reading quota…"));

    return root.children(rows.map((r, i) => {
      const gap = (el) => el.when(i > 0 && r.heading !== undefined, (e) => e.mt(GAP));
      if (r.heading !== undefined) {
        if (collapsed) return gap(div().h(ROW).flex_none());
        return gap(h_flex().h(ROW).flex_none().gap(8).items_center()
          .child(div().flex_1().truncate().text_color(t.muted).child(r.heading))
          .child(div().flex_none().truncate().text_size(10).text_color(t.dim).child(r.where)));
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
