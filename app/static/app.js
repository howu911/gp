"use strict";
/* 回撤追踪与买入盈亏 - 前端(原生 JS + ECharts,无构建步骤)。A 股习惯:红涨绿跌。 */

const $app = document.getElementById("app");
let chart = null;

// ---------- 工具 ----------
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const isNum = v => typeof v === "number" && isFinite(v);
const num = (v, d = 2) => isNum(v) ? v.toLocaleString("zh-CN", { minimumFractionDigits: d, maximumFractionDigits: d }) : "—";
const pct = (v, d = 2) => isNum(v) ? (v > 0 ? "+" : "") + v.toFixed(d) + "%" : "—";
const money = v => isNum(v) ? (v > 0 ? "+" : "") + num(v) : "—";
const cls = v => !isNum(v) || v === 0 ? "" : v > 0 ? "up" : "down";
const pnlHtml = (v, p) => isNum(v) ? `<span class="${cls(v)}">${money(v)}${isNum(p) ? ` <small>(${pct(p)})</small>` : ""}</span>` : "—";

function toast(msg, kind = "") {
  const t = document.getElementById("toast");
  t.textContent = msg; t.className = "toast " + kind;
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.add("hidden"), 3500);
}

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {} };
  if (opts.json !== undefined) { init.body = JSON.stringify(opts.json); init.headers["Content-Type"] = "application/json"; }
  if (opts.text !== undefined) { init.body = opts.text; init.headers["Content-Type"] = "text/csv"; }
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch (_) { /* 非 JSON */ }
  if (!r.ok) {
    const d = data && data.detail;
    throw new Error(typeof d === "string" ? d : d ? JSON.stringify(d) : `请求失败 ${r.status}`);
  }
  return data;
}

function tierLevel(tiers, tier) {
  if (!tier) return 0;
  const sorted = [...tiers].sort((a, b) => b.drawdown - a.drawdown);
  return Math.min(4, sorted.findIndex(t => t.drawdown === tier.drawdown) + 1);
}

// ---------- 刷新 ----------
async function loadStatus() {
  try {
    const s = await api("/api/status");
    const el = document.getElementById("refresh-status");
    const lr = s.last_refresh;
    if (!lr) { el.textContent = "尚未刷新行情"; return; }
    const fail = (lr.results || []).filter(r => !r.ok).length;
    el.innerHTML = `上次刷新 ${esc(lr.time)}` + (fail ? ` · <span class="up">${fail} 项失败</span>` : "");
    el.title = (lr.results || []).filter(r => !r.ok).map(r => `${r.code}: ${r.error}`).join("\n");
  } catch (_) { /* 忽略 */ }
}

document.getElementById("btn-refresh").addEventListener("click", async e => {
  const b = e.target; b.disabled = true; b.textContent = "刷新中…";
  try {
    const r = await api("/api/refresh", { method: "POST" });
    if (r.busy) toast("已有刷新任务在进行,请稍后");
    else {
      const bad = r.results.filter(x => !x.ok);
      toast(bad.length ? `完成,但 ${bad.length} 项失败:${bad.map(x => x.code).join("、")}` : "行情已更新", bad.length ? "err" : "ok");
    }
    await loadStatus(); route();
  } catch (err) { toast(err.message, "err"); }
  finally { b.disabled = false; b.textContent = "刷新行情"; }
});

// ---------- 仪表盘 ----------
const unlinkedNote = t => t.unlinked_etfs ? `<div class="muted small" style="margin-top:8px">指数口径盈亏与偏差只统计关联了指数的 ETF;另有 ${t.unlinked_etfs} 只没有关联指数的 ETF(如黄金),只计入 ETF 盈亏。</div>` : "";
// 年化收益 XIRR:按真实现金流(买入流出、卖出流入、持仓按最新价折现)算出的资金加权年化
function xirrNote(p) {
  if (!isNum(p.xirr)) return `<div class="small muted">需要至少一笔买入且持有满 1 天</div>`;
  return `<div class="small muted">${p.xirr_days < 30 ? `仅持有 ${p.xirr_days} 天,年化仅供参考` : `按 ${p.xirr_days} 天的现金流`}</div>`;
}
const xirrStat = p => `<div class="stat" title="XIRR:考虑每笔买入/卖出的日期和金额,折算成一年的收益率(ETF 口径,含手续费)"><div class="label">年化收益 XIRR</div><div class="val ${cls(p.xirr)}">${pct(p.xirr)}</div>${xirrNote(p)}</div>`;

async function drawCurve() {
  const box = document.getElementById("pcurve");
  if (!box) return;
  const d = await api("/api/portfolio/curve");
  if (!d.dates.length) { box.closest(".panel").style.display = "none"; return; }
  if (chart) { chart.dispose(); chart = null; }
  chart = echarts.init(box);
  const mobile = window.matchMedia("(max-width: 720px)").matches;
  chart.setOption({
    animation: false, legend: { top: 0, data: ["持仓市值", "累计净投入", "累计盈亏"] },
    grid: { left: mobile ? 52 : 70, right: mobile ? 52 : 70, top: 36, bottom: mobile ? 56 : 64 },
    tooltip: { trigger: "axis", valueFormatter: v => num(v) },
    xAxis: { type: "category", data: d.dates, boundaryGap: false },
    yAxis: [{ type: "value", scale: true, axisLabel: { formatter: v => num(v, 0) } },
            { type: "value", scale: true, splitLine: { show: false }, axisLabel: { formatter: v => num(v, 0) } }],
    dataZoom: [{ type: "inside" }, { type: "slider", height: 18, bottom: mobile ? 10 : 14 }],
    series: [
      { name: "持仓市值", type: "line", showSymbol: false, data: d.value, lineStyle: { width: 2 } },
      { name: "累计净投入", type: "line", step: "end", showSymbol: false, data: d.invested, lineStyle: { type: "dashed", width: 1.5 } },
      { name: "累计盈亏", type: "line", yAxisIndex: 1, showSymbol: false, data: d.pnl, lineStyle: { width: 1.5 }, color: "#c0392b",
        areaStyle: { opacity: 0.08, color: "#c0392b" } },
    ],
  });
}

async function viewDashboard() {
  $app.innerHTML = `<div class="empty">加载中…</div>`;
  const d = await api("/api/dashboard");
  const t = d.total;
  const hasPos = t.buy_count > 0;
  let html = "";
  if (hasPos) {
    html += `<div class="panel"><div class="stats">
      <div class="stat"><div class="label">持仓成本</div><div class="val">${num(t.cost)}</div></div>
      <div class="stat"><div class="label">持仓市值</div><div class="val">${num(t.market_value)}</div></div>
      <div class="stat"><div class="label">ETF 浮动盈亏</div><div class="val">${pnlHtml(t.float_pnl, t.float_pnl_pct)}</div></div>
      <div class="stat"><div class="label">指数口径浮动盈亏</div><div class="val">${pnlHtml(t.index_pnl, t.index_pnl_pct)}</div></div>
      <div class="stat"><div class="label">偏差(ETF-指数)</div><div class="val">${pnlHtml(t.deviation)}</div></div>
      <div class="stat"><div class="label">已实现(ETF)</div><div class="val">${pnlHtml(t.realized_etf)}</div></div>
      ${xirrStat(t)}
    </div>${unlinkedNote(t)}</div>`;
  }
  const tierText = d.tiers.map(x => `${x.drawdown}%→加${x.add_pct}%`).join(" / ") || "未设置";
  html += `<div class="muted small" style="margin-bottom:10px">按距历史高点回撤从深到浅排序 · 回撤档位:${esc(tierText)}</div><div class="grid">`;
  for (const c of d.cards) html += cardHtml(c, d.tiers);
  html += `</div>`;
  if (!d.cards.length) html = `<div class="empty">还没有监控的指数,请到「设置」添加。</div>`;
  if (d.unlinked_etfs.length || d.hidden_unlinked) {
    html += `<h2>未关联指数的 ETF</h2><div class="muted small" style="margin-bottom:10px">黄金、债券等没有对应指数的 ETF,只计算 ETF 盈亏。</div><div class="grid">` +
      d.unlinked_etfs.map(etfCardHtml).join("") + `</div>` +
      (d.hidden_unlinked ? `<div class="muted small" style="margin-top:8px">另有 ${d.hidden_unlinked} 只未关联指数的 ETF 已隐藏,可在「设置」页重新显示。</div>` : "");
  }
  $app.innerHTML = html;
  if (d.cards.length || d.unlinked_etfs.length) { fillQuotes(); startLive(fillQuotes); }   // 卡片先出来,当日涨跌异步补上,之后每 30 秒更新
}

// ---------- 当日涨跌 / 分时 ----------
let liveTimer = null, ichart = null;
const clearLive = () => { if (liveTimer) { clearInterval(liveTimer); liveTimer = null; } };
// 页面可见时每 30 秒调用一次(后端有缓存:盘中 15~30 秒,收盘后 10 分钟,所以不会频繁打上游)
function startLive(fn) { clearLive(); liveTimer = setInterval(() => { if (!document.hidden) fn(); }, 30000); }

const todayHtml = q => !q ? "—" : `今日 <b class="${cls(q.pct)}">${pct(q.pct)}</b> <span class="muted small">${esc((q.time || "").slice(5))}</span>`;

async function fillQuotes() {
  let r;
  try { r = await api("/api/quotes"); } catch (_) { return; }
  $app.querySelectorAll("[data-qidx]").forEach(el => {
    const q = r.ok ? r.indices[el.dataset.qidx] : null;
    if (!q) { el.innerHTML = `<span class="muted small">当日行情暂不可用</span>`; return; }
    let h = todayHtml(q) + (r.stale ? ` <span class="muted small" title="行情源暂时不可用,显示的是上一份数据">⚠延迟</span>` : "");
    // 实时价比已入库的日线更新(盘中,或美股日线滞后)时,补一行"实时参考回撤";仅展示,不触发通知
    if (isNum(q.live_dd) && q.date > (el.dataset.last || "")) {
      const t = q.live_tier ? ` · 已达 ${q.live_tier.drawdown}% 档` : (isNum(q.live_to_next) ? ` · 距下一档 ${q.live_to_next.toFixed(2)} 点` : "");
      h += `<div class="live-dd" title="用实时价相对历史最高收盘计算,仅供参考,不触发通知">实时参考回撤 <b class="${q.live_dd < 0 ? "down" : ""}">${pct(q.live_dd)}</b>${t}</div>`;
    }
    el.innerHTML = h;
  });
  $app.querySelectorAll("[data-qetf]").forEach(el => { el.innerHTML = r.ok ? todayHtml(r.etfs[el.dataset.qetf]) : ""; });
}

// 详情页的当日分时:标签页切换 指数 / 关联 ETF
async function loadIntraday(kind, id, quiet = false) {
  const info = document.getElementById("it-info"), box = document.getElementById("ichart");
  if (!info || !box) return;
  let d;
  try { d = await api(`/api/intraday?kind=${kind}&id=${encodeURIComponent(id)}`); }
  catch (e) { if (!quiet) { info.innerHTML = `<span class="up">${esc(e.message)}</span>`; if (ichart) { ichart.dispose(); ichart = null; } } return; }
  if (!document.getElementById("ichart")) return;   // 请求期间已切换页面
  const dg = kind === "etf" ? 3 : 2;
  info.innerHTML = `<b>${esc(d.name)}</b> · 交易日 ${esc(d.date)}${d.us ? "(美东日期,北京时间夜间交易)" : ""}
    · 最新 <b class="${cls(d.change)}">${num(d.last, dg)}</b> <span class="${cls(d.change)}">${isNum(d.change) ? (d.change > 0 ? "+" : "") + num(d.change, dg) : ""} (${pct(d.pct)})</span>
    · 昨收 ${num(d.prev_close, dg)} ${d.open ? `<span class="badge" style="background:#d93025">交易中</span>` : `<span class="muted small">(非交易时段,显示最近一个交易日)</span>`}
    ${d.stale ? `<span class="muted small" title="行情源暂时不可用,显示的是上一份数据">⚠数据延迟</span>` : ""}`;
  drawIntraday(d, dg);
}

function drawIntraday(d, dg) {
  if (ichart) { ichart.dispose(); ichart = null; }
  ichart = echarts.init(document.getElementById("ichart"));
  const mobile = window.matchMedia("(max-width: 720px)").matches;
  const times = d.points.map(p => p[0]), prices = d.points.map(p => p[1]), vols = d.points.map(p => p[2]);
  const prev = d.prev_close, hasPrev = isNum(prev);
  const color = hasPrev ? (d.last >= prev ? "#d93025" : "#1e8e3e") : "#2f6fed";   // 红涨绿跌
  let lo = Math.min(...prices), hi = Math.max(...prices);
  if (hasPrev) {   // 昨收居中,上下对称,和常见分时图一致;右轴显示相对昨收的涨跌幅
    const dev = Math.max(Math.abs(hi - prev), Math.abs(lo - prev)) || prev * 0.001;
    lo = prev - dev * 1.1; hi = prev + dev * 1.1;
  } else { const pad = (hi - lo) * 0.1 || hi * 0.001; lo -= pad; hi += pad; }
  const side = mobile ? 54 : 70;
  ichart.setOption({
    animation: false, textStyle: { fontSize: mobile ? 11 : 12 },
    axisPointer: { link: [{ xAxisIndex: "all" }] },
    tooltip: { trigger: "axis", confine: true, formatter: ps => {
      const i = ps[0].dataIndex, p = prices[i];
      return `${times[i]}<br>价格 ${num(p, dg)}` + (hasPrev ? `<br>涨跌 <span class="${cls(p - prev)}">${pct((p / prev - 1) * 100)}</span>` : "") + `<br>成交量 ${num(vols[i], 0)}`;
    } },
    grid: [{ left: side, right: side, top: 12, height: "62%" }, { left: side, right: side, top: "78%", height: "14%" }],
    xAxis: [{ type: "category", data: times, gridIndex: 0, boundaryGap: false, axisLabel: { show: false }, axisTick: { show: false } },
            { type: "category", data: times, gridIndex: 1, boundaryGap: true,
              axisLabel: { interval: (i, v) => v === "09:30" || (v.endsWith(":00") && (!mobile || +v.slice(0, 2) % 2 === 0)) } }],
    yAxis: [{ type: "value", gridIndex: 0, min: lo, max: hi, splitNumber: 4, axisLabel: { formatter: v => num(v, dg) }, splitLine: { lineStyle: { color: "#eef0f3" } } },
            { type: "value", gridIndex: 0, position: "right", min: lo, max: hi, splitNumber: 4, splitLine: { show: false },
              axisLabel: { formatter: v => hasPrev ? pct((v / prev - 1) * 100) : "", color: color } },
            { type: "value", gridIndex: 1, axisLabel: { show: false }, splitLine: { show: false } }],
    series: [
      { name: "价格", type: "line", xAxisIndex: 0, yAxisIndex: 0, data: prices, showSymbol: false, lineStyle: { width: 1.5, color },
        areaStyle: { color, opacity: 0.08 },
        markLine: hasPrev ? { symbol: "none", silent: true, lineStyle: { type: "dashed", color: "#9aa5b1" },
          data: [{ yAxis: prev }], label: { formatter: "昨收 " + num(prev, dg), position: "insideStartTop" } } : undefined },
      { name: "成交量", type: "bar", xAxisIndex: 1, yAxisIndex: 2, data: vols,
        itemStyle: { color: p => (prices[p.dataIndex] >= (prices[p.dataIndex - 1] ?? prices[p.dataIndex]) ? "#d93025" : "#1e8e3e") } },
    ],
  });
}

// 没有关联指数的 ETF 卡片:只有 ETF 口径,点进去看分时、持仓和交易
function etfCardHtml(e) {
  const p = e.position && e.position.buy_count ? e.position : null;
  const kv = p ? `<div class="kv">
      <span>持仓 / 成本</span><span>${num(p.qty, 0)} 份 / ${num(p.cost)}</span>
      <span>ETF 浮盈</span><span>${pnlHtml(p.float_pnl, p.float_pnl_pct)}</span>
      <span>较上次买入(${esc(p.last_buy_date || "")})</span><span>${pct(p.vs_last_buy_pct)}</span>
      <span>较平均成本</span><span>${pct(p.vs_avg_cost_pct)}</span></div>` : `<div class="muted small" style="margin-top:8px">暂无买入记录</div>`;
  return `<a class="card tier-0" href="#/etf/${esc(e.code)}">
    <div class="head"><span class="name">${esc(e.name)}</span><span class="muted small">${esc(e.code)}</span></div>
    <div class="dd">${num(e.latest_price, 3)}</div>
    <div class="today-row"><span class="today" data-qetf="${esc(e.code)}"></span></div>${kv}</a>`;
}

// 估值:PE/PB 与历史百分位(蛋卷口径)。百分位越低越便宜
function valTag(v) { return v && v.level ? `<span class="tag val-${esc(v.level)}">${esc(v.level_text)}</span>` : ""; }
function valBrief(v) {
  const one = (name, x, p, d) => isNum(x) ? `${name} ${x.toFixed(d)}${isNum(p) ? `<small class="muted"> · ${p.toFixed(0)}%</small>` : ""}` : "";
  return [one("PE", v.pe, v.pe_pct, 1), one("PB", v.pb, v.pb_pct, 2)].filter(Boolean).join("　");
}

function cardHtml(c, tiers) {
  const a = c.analysis, idx = c.index;
  if (!a) {
    return `<a class="card tier-0" href="#/index/${esc(idx.id)}"><div class="name">${esc(idx.name)}</div>
      <div class="muted" style="margin-top:12px">暂无行情数据,请点击右上角「刷新行情」。</div></a>`;
  }
  const lvl = tierLevel(tiers, a.tier);
  const nxt = a.next_tier;
  const ratio = nxt ? Math.min(100, Math.max(0, a.drawdown / nxt.drawdown * 100)) : 100;
  const badge = a.tier ? `<span class="badge">触发 ${a.tier.drawdown}% 档 · 建议加仓 ${a.tier.add_pct}%</span>`
                       : `<span class="badge" style="background:#9aa5b1">未触发加仓档</span>`;
  let pos = "";
  for (const e of c.etfs) {
    const p = e.position;
    if (!p || !p.buy_count) {
      pos += `<div class="muted small">${esc(e.name)} ${esc(e.code)} · 现价 ${num(e.latest_price, 3)} · 暂无买入 <span class="today" data-qetf="${esc(e.code)}"></span></div>`;
      continue;
    }
    pos += `<div style="margin-top:6px"><b>${esc(e.name)}</b> <span class="muted">${esc(e.code)} · 现价 ${num(e.latest_price, 3)}</span> <span class="today" data-qetf="${esc(e.code)}"></span>
      <div class="kv">
        <span>持仓 / 成本</span><span>${num(p.qty, 0)} 份 / ${num(p.cost)}</span>
        <span>ETF 浮盈</span><span>${pnlHtml(p.float_pnl, p.float_pnl_pct)}</span>
        <span>指数口径浮盈</span><span>${pnlHtml(p.index_pnl, p.index_pnl_pct)}</span>
        <span>较上次买入(${esc(p.last_buy_date || "")})</span><span>ETF ${pct(p.vs_last_buy_pct)} · 指数 ${pct(p.index_vs_last_buy_pct)}</span>
        <span>较平均成本</span><span>ETF ${pct(p.vs_avg_cost_pct)}</span>
      </div></div>`;
  }
  return `<a class="card tier-${lvl}" href="#/index/${esc(idx.id)}">
    <div class="head"><span class="name">${esc(idx.name)}</span><span class="muted small">${esc(a.last_date)}</span></div>
    <div class="dd ${a.drawdown < 0 ? "down" : ""}">${pct(a.drawdown)}</div>
    <div class="today-row" data-qidx="${esc(idx.id)}" data-last="${esc(a.last_date)}"></div>
    ${badge}
    <div class="bar" title="距下一档进度"><i style="width:${ratio}%"></i></div>
    <div class="muted small">${nxt ? `距 ${nxt.drawdown}% 档还差 ${a.to_next_tier.toFixed(2)} 个百分点` : "已触发最深一档"}</div>
    ${c.valuation ? `<div class="val-row" title="PE/PB 后面的百分数是历史百分位,越低越便宜(蛋卷基金口径,${esc(c.valuation.date)})">${valBrief(c.valuation)} ${valTag(c.valuation)}</div>` : ""}
    <div class="kv">
      <span>最新点位</span><span>${num(a.last_close)}</span>
      <span>历史高点</span><span>${num(a.ath_close)} (${esc(a.ath_date)})</span>
      <span>距近 1 年高点</span><span>${pct(a.drawdown_1y)}</span>
      <span>历史最大回撤</span><span>${pct(a.max_drawdown)}</span>
      <span>距高点已过</span><span>${a.days_since_ath} 天 / ${a.trading_days_since_ath} 个交易日</span>
      <span>数据起点</span><span>${esc(a.history_start)}</span>
    </div>
    <div class="sub">${pos}${c.hidden_etfs ? `<div class="muted small" style="margin-top:6px">另有 ${c.hidden_etfs} 只 ETF 已隐藏(点进去管理)</div>` : ""}</div></a>`;
}

// ---------- 没有关联指数的 ETF 详情 ----------
async function viewEtf(code) {
  $app.innerHTML = `<div class="empty">加载中…</div>`;
  const d = await api("/api/etfs/" + encodeURIComponent(code) + "/detail");
  const e = d.etf, p = e.position && e.position.buy_count ? e.position : null;
  let html = `<div class="crumb"><a href="#/">← 返回仪表盘</a></div>
    <h2 style="margin-top:0">${esc(e.name)} <span class="muted small">${esc(e.code)} · ${d.index ? `关联 <a href="#/index/${esc(d.index.id)}">${esc(d.index.name)}</a>` : "不关联指数,只计算 ETF 盈亏"}</span></h2>`;
  html += p ? `<div class="panel"><div class="stats">
      <div class="stat"><div class="label">现价</div><div class="val">${num(e.latest_price, 3)}</div></div>
      <div class="stat"><div class="label">持仓 / 成本</div><div class="val">${num(p.qty, 0)} 份 / ${num(p.cost)}</div></div>
      <div class="stat"><div class="label">平均成本价</div><div class="val">${num(p.avg_cost, 3)}</div></div>
      <div class="stat"><div class="label">市值</div><div class="val">${num(p.market_value)}</div></div>
      <div class="stat"><div class="label">ETF 浮动盈亏</div><div class="val">${pnlHtml(p.float_pnl, p.float_pnl_pct)}</div></div>
      <div class="stat"><div class="label">较上次买入</div><div class="val">${pct(p.vs_last_buy_pct)}</div></div>
      <div class="stat"><div class="label">较平均成本</div><div class="val">${pct(p.vs_avg_cost_pct)}</div></div>
      <div class="stat"><div class="label">已实现(ETF)</div><div class="val">${pnlHtml(p.realized_etf)}</div></div>
      ${xirrStat(p)}
    </div></div>` : `<div class="panel muted">还没有这只 ETF 的买入记录。</div>`;
  html += `<h2>当日分时</h2><div class="panel"><div id="it-info" class="muted small" style="margin-bottom:6px">加载中…</div><div id="ichart" class="chart ichart"></div></div>
    <h2>交易记录</h2>` + tradeTable(d.trades, { readonly: true }) +
    `<div class="toolbar"><button class="btn" id="btn-hide-etf">在仪表盘隐藏此 ETF</button><span class="muted small">只是隐藏展示,交易记录和盈亏不变,可在「设置」页重新显示。</span></div>`;
  $app.innerHTML = html;
  document.getElementById("btn-hide-etf").addEventListener("click", async () => {
    try { await api("/api/etfs/" + encodeURIComponent(code), { method: "PUT", json: { show: false } }); toast("已隐藏", "ok"); location.hash = "#/"; }
    catch (err) { toast(err.message, "err"); }
  });
  loadIntraday("etf", code);
  startLive(() => loadIntraday("etf", code, true));
}

// ---------- 指数详情 ----------
// 管理显示的 ETF:买的 ETF 会变,不再关注的可以隐藏(不删除、不影响交易记录和盈亏统计),新买的可以就地添加
let etfManageOpen = false;
function etfManagePanel(d, shown) {
  const rows = d.etfs.map(e => {
    const p = e.position && e.position.buy_count ? e.position : null;
    return `<label class="chk"><input type="checkbox" data-etfshow="${esc(e.code)}" ${e.show ? "checked" : ""}>
      <span>${esc(e.name)} <span class="muted">${esc(e.code)}</span></span>
      <span class="muted small">${p ? `持仓 ${num(p.qty, 0)} 份` : "无持仓记录"}</span></label>`;
  }).join("") || `<div class="muted small">该指数还没有关联的 ETF,在下方添加。</div>`;
  return `<details class="panel etf-manage" id="etf-manage" ${etfManageOpen ? "open" : ""}>
    <summary>管理显示的 ETF(显示 ${shown.length} / 共 ${d.etfs.length} 只)</summary>
    <div class="muted small" style="margin:8px 0">勾选的 ETF 会显示在仪表盘卡片、分时标签和持仓表里。取消勾选只是隐藏,交易记录和总盈亏不受影响。</div>
    <div class="chk-list">${rows}</div>
    <form id="etf-add-form" class="row" style="margin-top:10px">
      <label class="f">添加 ETF 代码(6 位)<input type="text" name="code" maxlength="6" inputmode="numeric" pattern="\\d{6}" placeholder="如 159632" autocomplete="off" required></label>
      <label class="f">名称(留空自动查询)<input type="text" name="name"></label>
      <button class="btn primary" type="submit">添加并关联到「${esc(d.index.name)}」</button>
    </form>
    <div class="muted small" style="margin-top:6px">新增后会自动拉取该 ETF 的行情。已关联到其他指数的 ETF 需要先到「设置」页改关联。</div></details>`;
}

function bindEtfManage(d) {
  const box = document.getElementById("etf-manage");
  if (!box) return;
  box.addEventListener("toggle", () => { etfManageOpen = box.open; });
  box.querySelectorAll("[data-etfshow]").forEach(cb => cb.addEventListener("change", async () => {
    try {
      await api("/api/etfs/" + cb.dataset.etfshow, { method: "PUT", json: { show: cb.checked } });
      etfManageOpen = true;
      const y = window.scrollY;
      await viewIndex(d.index.id);   // 重新加载,分时标签/持仓表随之更新;并回到原来的滚动位置
      window.scrollTo(0, y);
    } catch (e) { cb.checked = !cb.checked; toast(e.message, "err"); }
  }));
  document.getElementById("etf-add-form").addEventListener("submit", async ev => {
    ev.preventDefault();
    const f = ev.target, btn = f.querySelector("button"), code = f.code.value.trim();
    btn.disabled = true;
    try {
      let name = f.name.value.trim();
      if (!name) { try { name = (await api("/api/etf-info?code=" + encodeURIComponent(code))).name || code; } catch (_) { name = code; } }
      const r = await api("/api/etfs", { method: "POST", json: { code, name, index_id: d.index.id, show: true } });
      toast(r.ok === false ? `已添加,但行情获取失败:${r.error}` : "已添加并显示", r.ok === false ? "err" : "ok");
      etfManageOpen = true;
      const y = window.scrollY;
      await viewIndex(d.index.id);
      window.scrollTo(0, y);
    } catch (e) { toast(e.message, "err"); btn.disabled = false; }
  });
}

function valuationPanel(v) {
  if (!v) return `<div class="panel muted small">暂无估值数据(该指数不在蛋卷基金的估值覆盖范围内,或还没拉取成功)。</div>`;
  const st = (label, val, sub) => `<div class="stat"><div class="label">${label}</div><div class="val">${val}</div>${sub ? `<div class="small muted">${sub}</div>` : ""}</div>`;
  const pctTxt = p => isNum(p) ? `历史百分位 ${p.toFixed(0)}%` : "";
  return `<div class="panel"><div class="toolbar" style="margin-bottom:6px"><b>估值</b> ${valTag(v)}<span class="muted small">${esc(v.date)} · 蛋卷基金</span></div><div class="stats">
    ${st("市盈率 PE", isNum(v.pe) ? v.pe.toFixed(2) : "—", pctTxt(v.pe_pct))}
    ${st("市净率 PB", isNum(v.pb) ? v.pb.toFixed(2) : "—", pctTxt(v.pb_pct))}
    ${st("股息率", isNum(v.yield) ? v.yield.toFixed(2) + "%" : "—")}
    ${st("ROE", isNum(v.roe) ? v.roe.toFixed(2) + "%" : "—")}
  </div><div class="muted small" style="margin-top:8px">百分位越低表示相对自身历史越便宜(约近 10 年的窗口,由蛋卷基金计算),只说明“贵不贵”,不预测涨跌;估值要和回撤一起看。每天早上自动更新,点「刷新行情」也会更新。</div></div>`;
}

async function viewIndex(id) {
  $app.innerHTML = `<div class="empty">加载中…</div>`;
  const d = await api("/api/indices/" + encodeURIComponent(id));
  const a = d.analysis;
  const shown = d.etfs.filter(e => e.show);   // 隐藏的 ETF 不出现在分时标签和持仓表里,但仍计入总盈亏
  let html = `<div class="crumb"><a href="#/">← 返回仪表盘</a></div>
    <h2 style="margin-top:0">${esc(d.index.name)} <span class="muted small">${esc(d.index.source)} · ${esc(d.index.symbol)}</span></h2>`;
  if (!a) { $app.innerHTML = html + `<div class="empty">暂无行情数据,请点击右上角「刷新行情」。</div>`; return; }
  const tierTxt = a.tier ? `触发 ${a.tier.drawdown}% 档,建议加仓 ${a.tier.add_pct}%` : "未触发加仓档";
  html += `<div class="panel"><div class="stats">
    <div class="stat"><div class="label">最新点位(${esc(a.last_date)})</div><div class="val">${num(a.last_close)}</div></div>
    <div class="stat"><div class="label">距历史高点</div><div class="val down">${pct(a.drawdown)}</div></div>
    <div class="stat"><div class="label">历史高点</div><div class="val">${num(a.ath_close)}</div><div class="small muted">${esc(a.ath_date)}</div></div>
    <div class="stat"><div class="label">距近 1 年高点</div><div class="val">${pct(a.drawdown_1y)}</div></div>
    <div class="stat"><div class="label">最大回撤</div><div class="val">${pct(a.max_drawdown)}</div><div class="small muted">${esc(a.max_dd_peak_date)} → ${esc(a.max_dd_trough_date)}</div></div>
    <div class="stat"><div class="label">加仓档位</div><div class="val" style="font-size:15px">${esc(tierTxt)}</div></div>
  </div></div>
  ${valuationPanel(d.valuation)}
  <h2>当日分时</h2>
  <div class="panel"><div class="toolbar" id="it-tabs">${[{ kind: "index", id: d.index.id, label: d.index.name + "(指数)" },
      ...shown.map(e => ({ kind: "etf", id: e.code, label: `${e.name} ${e.code}` }))]
      .map((t, i) => `<button class="btn sm${i ? "" : " on"}" data-itab="${i}" data-kind="${t.kind}" data-id="${esc(t.id)}">${esc(t.label)}</button>`).join("")}</div>
    <div id="it-info" class="muted small" style="margin-bottom:6px">加载中…</div><div id="ichart" class="chart ichart"></div></div>
  ${etfManagePanel(d, shown)}
  <h2>历史走势与回撤</h2>
  <div class="panel"><div class="toolbar">
    <button class="btn sm" data-range="1">近 1 年</button><button class="btn sm" data-range="3">近 3 年</button>
    <button class="btn sm" data-range="5">近 5 年</button><button class="btn sm" data-range="0">全部</button>
    <span class="muted small">图中红色圆点为你的买入点、绿色菱形为卖出点(按成交日指数点位);下方虚线为回撤档位。手机上可单指左右拖动、双指缩放。数据起点 ${esc(a.history_start)}</span></div>
    <div id="chart" class="chart"></div></div>`;
  html += `<h2>持仓与盈亏</h2>` + positionTable(shown) +
    (d.etfs.length > shown.length ? `<div class="muted small" style="margin:-8px 0 12px">另有 ${d.etfs.length - shown.length} 只已隐藏的 ETF 不在上表中(其持仓仍计入总盈亏),可在上方「管理显示的 ETF」中重新显示。</div>` : "");
  html += `<h2>关联 ETF 的交易记录</h2>` + tradeTable(d.trades, { readonly: true });
  $app.innerHTML = html;
  drawChart(d);
  bindEtfManage(d);
  // 分时:默认显示指数本身;切换标签后每 30 秒自动刷新当前标签
  const pickTab = b => {
    $app.querySelectorAll("[data-itab]").forEach(x => x.classList.toggle("on", x === b));
    loadIntraday(b.dataset.kind, b.dataset.id);
    startLive(() => loadIntraday(b.dataset.kind, b.dataset.id, true));
  };
  $app.querySelectorAll("[data-itab]").forEach(b => b.addEventListener("click", () => pickTab(b)));
  pickTab($app.querySelector("[data-itab]"));
  $app.querySelectorAll("[data-range]").forEach(b => b.addEventListener("click", () => zoomRange(d, +b.dataset.range)));
}

function zoomRange(d, years) {
  if (!chart) return;
  const n = d.dates.length;
  if (!years) { chart.dispatchAction({ type: "dataZoom", start: 0, end: 100 }); return; }
  const last = new Date(d.dates[n - 1]); last.setFullYear(last.getFullYear() - years);
  const cut = last.toISOString().slice(0, 10);
  let i = d.dates.findIndex(x => x >= cut); if (i < 0) i = 0;
  chart.dispatchAction({ type: "dataZoom", start: i / (n - 1) * 100, end: 100 });
}

function drawChart(d) {
  if (chart) { chart.dispose(); chart = null; }
  chart = echarts.init(document.getElementById("chart"));
  const withPt = d.trades.filter(t => isNum(t.index_buy_close) && t.index_buy_date);
  const buys = withPt.filter(t => t.side === "buy"), sells = withPt.filter(t => t.side === "sell");
  const mk = (ts, y) => ts.map(t => ({ value: [t.index_buy_date, t[y]], t }));
  const priceMarks = mk(buys, "index_buy_close"), sellMarks = mk(sells, "index_buy_close");
  const ddMarks = mk(buys.filter(t => isNum(t.dd_at_buy)), "dd_at_buy");
  const sellDdMarks = mk(sells.filter(t => isNum(t.dd_at_buy)), "dd_at_buy");
  const tipBuy = p => {
    const t = p.data.t, sell = t.side === "sell";
    return `${sell ? "卖出" : "买入"} ${esc(t.date)} ${esc(t.etf_code)}<br>ETF 价 ${num(t.price, 3)} × ${num(t.qty, 0)}<br>指数点位 ${num(t.index_buy_close)}<br>${sell ? "卖出时回撤" : "当时回撤"} ${pct(t.dd_at_buy)}`;
  };
  const SELL_STYLE = { color: "#1e8e3e", borderColor: "#fff", borderWidth: 1.5 };
  const tierLines = d.tiers.map(t => ({ yAxis: t.drawdown, name: t.drawdown + "%",
    label: { formatter: `${t.drawdown}% 加${t.add_pct}%`, position: "insideEndTop" } }));
  const n = d.dates.length;
  const mobile = window.matchMedia("(max-width: 720px)").matches;
  const startIdx = Math.max(0, n - 252 * (mobile ? 3 : 5));   // 手机默认显示近 3 年,点位更清楚
  chart.setOption({
    animation: false,
    axisPointer: { link: [{ xAxisIndex: "all" }] },
    tooltip: { trigger: "axis", confine: true,
      formatter: ps => {
        const it = ps.filter(p => p.seriesName === "指数" || p.seriesName === "回撤");
        // 价格图和回撤图各有一个同一笔交易的标记,axis 触发时两个都会命中,按交易 id 去重
        const seen = new Set();
        const marks = ps.filter(p => p.data && p.data.t && !seen.has(p.data.t.id) && seen.add(p.data.t.id)).map(tipBuy);
        if (!it.length) return marks.join("<hr>");
        return `${it[0].axisValue}<br>` + it.map(p => `${p.seriesName}: ${p.seriesName === "回撤" ? pct(p.value) : num(p.value)}`).join("<br>") +
          (marks.length ? "<hr>" + marks.join("<hr>") : "");
      } },
    grid: mobile ? [{ left: 48, right: 10, top: 12, height: "52%" }, { left: 48, right: 10, top: "68%", height: "22%" }]
                 : [{ left: 64, right: 24, top: 20, height: "48%" }, { left: 64, right: 24, top: "68%", height: "20%" }],
    textStyle: { fontSize: mobile ? 11 : 12 },
    xAxis: [{ type: "category", data: d.dates, gridIndex: 0, axisLabel: { show: false }, boundaryGap: false },
            { type: "category", data: d.dates, gridIndex: 1, boundaryGap: false }],
    yAxis: [{ type: "log", gridIndex: 0, scale: true, name: mobile ? "" : "点位(对数)", splitLine: { lineStyle: { color: "#eef0f3" } } },
            { type: "value", gridIndex: 1, max: 0, axisLabel: { formatter: "{value}%" }, splitLine: { lineStyle: { color: "#eef0f3" } } }],
    // 手机上不要底部滑块(占地方、难点中),靠单指横向拖动 + 双指缩放 + 上方时间范围按钮
    dataZoom: [{ type: "inside", xAxisIndex: [0, 1], startValue: startIdx, endValue: n - 1 }].concat(
      mobile ? [] : [{ type: "slider", xAxisIndex: [0, 1], bottom: 6, height: 18, startValue: startIdx, endValue: n - 1 }]),
    series: [
      { name: "指数", type: "line", xAxisIndex: 0, yAxisIndex: 0, data: d.closes, showSymbol: false, lineStyle: { width: 1.5, color: "#2f6fed" } },
      { name: "买入点", type: "scatter", xAxisIndex: 0, yAxisIndex: 0, data: priceMarks, symbolSize: 11, itemStyle: { color: "#d93025", borderColor: "#fff", borderWidth: 1.5 }, z: 5 },
      { name: "卖出点", type: "scatter", symbol: "diamond", xAxisIndex: 0, yAxisIndex: 0, data: sellMarks, symbolSize: 13, itemStyle: SELL_STYLE, z: 5 },
      { name: "回撤", type: "line", xAxisIndex: 1, yAxisIndex: 1, data: d.drawdowns, showSymbol: false,
        lineStyle: { width: 1, color: "#e8710a" }, areaStyle: { color: "rgba(232,113,10,.18)" },
        markLine: { symbol: "none", silent: true, lineStyle: { type: "dashed", color: "#c5221f" }, data: tierLines } },
      { name: "买入回撤", type: "scatter", xAxisIndex: 1, yAxisIndex: 1, data: ddMarks, symbolSize: 10, itemStyle: { color: "#d93025", borderColor: "#fff", borderWidth: 1.5 }, z: 5 },
      { name: "卖出回撤", type: "scatter", symbol: "diamond", xAxisIndex: 1, yAxisIndex: 1, data: sellDdMarks, symbolSize: 12, itemStyle: SELL_STYLE, z: 5 },
    ],
  });
  window.onresize = () => { if (chart) chart.resize(); if (ichart) ichart.resize(); };
}

function positionTable(etfs) {
  const rows = etfs.filter(e => e.position && e.position.buy_count);
  if (!rows.length) return `<div class="panel empty">还没有关联 ETF 的买入记录。</div>`;
  // 手机上每行变成卡片:class="head" 为卡片标题,class="more" 的字段点击卡片后才展开
  let h = `<div class="panel scroll cardwrap"><table class="cards"><thead><tr><th class="left">ETF</th><th>现价</th><th>持仓</th><th>成本</th><th>平均成本价</th><th>市值</th>
    <th>ETF 浮盈</th><th>指数口径浮盈</th><th>偏差</th><th>较上次买入(ETF/指数)</th><th>较平均成本</th><th>已实现 ETF/指数</th><th>年化 XIRR</th></tr></thead><tbody>`;
  for (const e of rows) {
    const p = e.position;
    // 列顺序与表头一致(桌面端不变);手机端靠 class 重新排布
    h += `<tr><td class="left c-etf">${esc(e.name)} <span class="muted">${esc(e.code)}</span></td>
      <td data-label="现价">${num(e.latest_price, 3)}</td>
      <td data-label="持仓(份)">${num(p.qty, 0)}</td>
      <td data-label="成本" class="more">${num(p.cost)}</td>
      <td data-label="平均成本价" class="more">${num(p.avg_cost, 3)}</td>
      <td data-label="市值" class="more">${num(p.market_value)}</td>
      <td data-label="ETF 浮盈" class="full">${pnlHtml(p.float_pnl, p.float_pnl_pct)}</td>
      <td data-label="指数口径浮盈" class="full">${pnlHtml(p.index_pnl, p.index_pnl_pct)}</td>
      <td data-label="偏差" class="full">${pnlHtml(p.deviation)}</td>
      <td data-label="较上次买入 ETF/指数" class="more full">${pct(p.vs_last_buy_pct)} / ${pct(p.index_vs_last_buy_pct)}</td>
      <td data-label="较平均成本" class="more">${pct(p.vs_avg_cost_pct)}</td>
      <td data-label="已实现 ETF/指数" class="more full">${pnlHtml(p.realized_etf)} / ${pnlHtml(p.realized_index)}</td>
      <td data-label="年化 XIRR" class="more">${isNum(p.xirr) ? `<span class="${cls(p.xirr)}">${pct(p.xirr)}</span>${p.xirr_days < 30 ? ` <small class="muted">(${p.xirr_days}天)</small>` : ""}` : "—"}</td></tr>`;
  }
  return h + `</tbody></table></div>`;
}

// ---------- 交易记录 ----------
// 指数点位来源标记:手填 / 按成交价折算(估算);参考收盘不标记
const srcTag = t => t.index_point_src === "manual" ? ' <small class="muted">手填</small>'
  : t.index_point_src === "est" ? ' <small class="muted" title="参考日指数收盘 × 成交价 ÷ 同日 ETF 收盘">折算</small>' : "";

function tradeTable(trades, { readonly = false } = {}) {
  if (!trades.length) return `<div class="panel empty">暂无交易记录。</div>`;
  const sorted = [...trades].sort((a, b) => (b.date + String(b.id).padStart(9, "0")).localeCompare(a.date + String(a.id).padStart(9, "0")));
  // 手机上每行变成卡片:标题=ETF+日期+方向,常用字段直接显示,其余(class="more")点击展开
  let h = `<div class="panel scroll cardwrap"><table class="cards"><thead><tr><th class="left">日期</th><th class="left">ETF</th><th>方向</th><th>价格</th><th>数量</th><th>手续费</th><th>剩余</th>
    <th>ETF 浮盈</th><th>指数点位(买入日→现在)</th><th>指数口径浮盈</th><th>偏差</th><th>买入时指数回撤</th><th>已实现 ETF/指数</th><th class="left">备注</th>${readonly ? "" : "<th>操作</th>"}</tr></thead><tbody>`;
  for (const t of sorted) {
    const buy = t.side === "buy";
    // 列顺序与表头一致(桌面端不变);手机端靠 class 重新排布。na=该行没有此项(卖出行),手机上隐藏
    const na = buy ? "" : " na";
    const hasRealized = t.realized_etf || t.realized_index;
    h += `<tr><td class="left c-date">${esc(t.date)}</td>
      <td class="left c-etf">${esc(t.etf_name || "")} <span class="muted">${esc(t.etf_code)}</span>${t.index_name ? `<div class="muted small">→ ${esc(t.index_name)}</div>` : ""}</td>
      <td class="c-side"><span class="tag ${t.side}">${buy ? "买入" : "卖出"}</span></td>
      <td data-label="成交价">${num(t.price, 3)}</td>
      <td data-label="数量(份)">${num(t.qty, 0)}</td>
      <td data-label="手续费" class="more">${num(t.fee)}</td>
      <td data-label="剩余(份)" class="more${na}">${buy ? num(t.rem_qty, 0) : "—"}</td>
      <td data-label="ETF 浮盈" class="full${na}">${buy ? pnlHtml(t.float_pnl, t.float_pnl_pct) : "—"}</td>
      <td data-label="指数点位" class="more full">${buy ? `${num(t.index_buy_close)}${srcTag(t)} → ${num(t.index_now_close)} <small class="${cls(t.index_ret_pct)}">(${pct(t.index_ret_pct)})</small>` : (isNum(t.index_buy_close) ? `卖出点位 ${num(t.index_buy_close)}${srcTag(t)}` : "—")}</td>
      <td data-label="指数口径浮盈" class="full${na}">${buy ? pnlHtml(t.index_pnl) : "—"}</td>
      <td data-label="偏差(ETF-指数)" class="full${na}">${buy ? pnlHtml(t.deviation) : "—"}</td>
      <td data-label="买入时指数回撤" class="more${isNum(t.dd_at_buy) ? "" : " na"}">${isNum(t.dd_at_buy) ? pct(t.dd_at_buy) : "—"}</td>
      <td data-label="已实现 ETF/指数" class="more full${hasRealized ? "" : " na"}">${hasRealized ? `${pnlHtml(t.realized_etf)} / ${pnlHtml(t.realized_index)}` : "—"}</td>
      <td data-label="备注" class="left more full${t.note ? "" : " na"}">${esc(t.note)}</td>
      ${readonly ? "" : `<td class="actions"><button class="btn sm" data-edit="${t.id}">编辑</button> <button class="btn sm danger" data-del="${t.id}">删除</button></td>`}</tr>`;
  }
  return h + `</tbody></table></div>`;
}

// 操作记录与恢复:每次新增/修改/删除都有完整记录(只增,不可删);误删的交易在这里一键恢复
function logPanel(log, bk) {
  const actName = { insert: "新增", update: "修改", delete: "删除" };
  const sideName = s => (s === "buy" ? "买入" : "卖出");
  const brief = e => {
    const d = e.action === "update" ? e.data.new : e.data;
    let s = `${esc(d.date)} ${sideName(d.side)} ${num(d.qty, 0)} 份 @ ${num(d.price, 3)}` + (d.fee ? ` 手续费 ${num(d.fee)}` : "") + (d.note ? ` · ${esc(d.note)}` : "");
    if (e.action === "update") {
      const o = e.data.old, ch = [];
      for (const [k, label] of [["date", "日期"], ["side", "方向"], ["price", "价格"], ["qty", "数量"], ["fee", "手续费"], ["note", "备注"], ["index_point", "指数点位"], ["etf_code", "ETF"]]) {
        if (o[k] !== d[k]) ch.push(`${label} ${esc(o[k] ?? "—")} → ${esc(d[k] ?? "—")}`);
      }
      if (ch.length) s += `<div class="muted small">改动:${ch.join(";")}</div>`;
    }
    return s;
  };
  const latest = bk.items[0];
  let h = `<h2>操作记录与恢复</h2><div class="panel scroll">
    <div class="muted small" style="margin-bottom:8px">每次新增、修改、删除交易都会完整记录在这里(只增,不能删改)。误删的交易可点「恢复」,会沿用原来的内容。
      数据库每天 03:00 和每次启动时自动备份,共保留最近 ${bk.keep} 份${latest ? `,最近一份 ${esc(latest.time)}` : ""}(目录 ${esc(bk.dir)})。</div>`;
  if (!log.length) return h + `<div class="empty" style="padding:16px">暂无操作记录。</div></div>`;
  h += `<table class="cards"><thead><tr><th class="left">时间</th><th class="left">操作</th><th class="left">ETF</th><th class="left">内容</th><th>操作</th></tr></thead><tbody>`;
  for (const e of log) {
    h += `<tr class="open"><td class="left c-date">${esc(e.ts)}</td><td class="left c-side"><span class="tag ${e.action === "delete" ? "sell" : "buy"}">${actName[e.action]}</span> <span class="muted small">#${e.trade_id}</span></td>
      <td class="left c-etf">${esc(e.etf_name)} <span class="muted">${esc(e.etf_code)}</span></td><td class="left full" style="white-space:normal">${brief(e)}</td>
      <td class="actions${e.restorable ? "" : " na"}">${e.restorable ? `<button class="btn sm primary" data-restore="${e.trade_id}">恢复</button>` : ""}</td></tr>`;
  }
  return h + `</tbody></table></div>`;
}

async function viewTrades() {
  $app.innerHTML = `<div class="empty">加载中…</div>`;
  const [st, td, tlog, bk] = await Promise.all([api("/api/settings"), api("/api/trades"), api("/api/trade-log?limit=30"), api("/api/backups")]);
  const etfs = st.etfs, indices = st.indices;
  const etfByCode = Object.fromEntries(etfs.map(e => [e.code, e]));
  const idxNameOf = Object.fromEntries(indices.map(i => [i.id, i.name]));
  const t = td.summary.total;
  const today = new Date().toISOString().slice(0, 10);
  let html = `<div class="panel"><div class="stats">
      <div class="stat"><div class="label">持仓成本</div><div class="val">${num(t.cost)}</div></div>
      <div class="stat"><div class="label">ETF 浮动盈亏</div><div class="val">${pnlHtml(t.float_pnl, t.float_pnl_pct)}</div></div>
      <div class="stat"><div class="label">指数口径浮动盈亏</div><div class="val">${pnlHtml(t.index_pnl, t.index_pnl_pct)}</div></div>
      <div class="stat"><div class="label">偏差(ETF-指数)</div><div class="val">${pnlHtml(t.deviation)}</div></div>
      <div class="stat"><div class="label">已实现 ETF / 指数</div><div class="val">${pnlHtml(t.realized_etf)} / ${pnlHtml(t.realized_index)}</div></div>
      ${xirrStat(t)}
    </div>${unlinkedNote(t)}</div>
    <div class="panel"><h2 style="margin-top:0">资产与盈亏曲线</h2>
      <div class="muted small" style="margin-bottom:6px">按每个交易日回放你的持仓:市值(实线)、累计净投入 = 买入花的钱 - 卖出收回的钱(虚线)、累计盈亏 = 市值 - 净投入(红色,右轴)。ETF 口径,含手续费。</div>
      <div id="pcurve" class="chart"></div></div>
    <div class="panel"><h2 id="form-title" style="margin-top:0">新增交易</h2>
    <form id="trade-form" class="row">
      <label class="f">场内 ETF 代码<input type="text" name="etf_code" list="etf-list" maxlength="6" inputmode="numeric" pattern="\\d{6}" placeholder="如 513100" autocomplete="off" required style="width:110px"></label>
      <datalist id="etf-list">${etfs.map(e => `<option value="${esc(e.code)}">${esc(e.name)} → ${esc(idxNameOf[e.index_id] || "不关联指数")}</option>`).join("")}</datalist>
      <label class="f">关联指数<select name="index_id" required style="width:150px"><option value="">请选择…</option><option value="none">不关联指数(黄金、债券等)</option>${indices.map(i => `<option value="${esc(i.id)}">${esc(i.name)}</option>`).join("")}</select></label>
      <label class="f">ETF 名称(新代码可选)<input type="text" name="etf_name" style="width:130px"></label>
      <label class="f">日期<input type="date" name="date" value="${today}" required></label>
      <label class="f">方向<select name="side"><option value="buy">买入</option><option value="sell">卖出</option></select></label>
      <label class="f">ETF 成交价(元/份)<input type="number" name="price" step="0.0001" min="0" required style="width:130px"></label>
      <label class="f" id="lbl-point">买入时指数点位<input type="number" name="index_point" step="0.01" min="0" placeholder="自动取参考值" style="width:140px"></label>
      <label class="f">数量(份)<input type="number" name="qty" step="1" min="0" placeholder="或填金额"></label>
      <label class="f">金额(数量留空时按 100 份取整)<input type="number" name="amount" step="0.01" min="0" style="width:170px"></label>
      <label class="f">手续费<input type="number" name="fee" step="0.01" min="0" value="0"></label>
      <label class="f">备注<input type="text" name="note" class="wide"></label>
      <button class="btn primary" type="submit">保存</button><button class="btn" type="button" id="btn-cancel-edit" style="display:none">取消编辑</button>
    </form>
    <div id="etf-hint" class="muted small" style="margin-top:8px">输入 ETF 代码:已登记的会自动带出关联指数;新代码请从下拉菜单选择它跟踪的指数(黄金、债券等没有对应指数的选「不关联指数」),保存时自动拉取行情。保存后同时计算 ETF 盈亏和指数盈亏。</div>
    <div id="point-hint" class="muted small" style="margin-top:4px"></div></div>
    <div class="toolbar"><a class="btn" href="/api/trades/export.csv">导出 CSV</a>
      <label class="btn">导入 CSV<input type="file" id="csv-file" accept=".csv,text/csv" style="display:none"></label>
      <span class="muted small">CSV 表头:date, etf_code, side, price(ETF 成交价), qty(或 amount), fee, note, index_id(新 ETF 必填,即关联指数 id;没有对应指数填 none), index_point(成交时指数点位,可空), etf_name(可选);导入是整体事务,有错误整批不入库</span></div>`;
  html += tradeTable(td.trades);
  html += logPanel(tlog, bk);
  if (!indices.length) html = `<div class="empty">还没有监控的指数,请先到「设置」添加指数。</div>`;
  $app.innerHTML = html;
  if (!indices.length) return;
  drawCurve().catch(() => { const b = document.getElementById("pcurve"); if (b) b.innerHTML = '<div class="empty">曲线加载失败</div>'; });

  const form = document.getElementById("trade-form");
  const hint = document.getElementById("etf-hint");
  const defaultHint = hint.textContent;
  const pointHint = document.getElementById("point-hint");
  let editing = null;
  let locked = false;  // 当前代码是否已登记(关联指数和名称只读)
  let pointDirty = false;  // 指数点位是否由你手填(否则保存时留空,由系统按参考收盘点位计算)
  let refSeq = 0;

  // 按「关联指数 + 日期」预填参考点位,你可以改成买入时的实际点位
  async function refreshIndexRef() {
    const iid = form.index_id.value, date = form.date.value, seq = ++refSeq;
    // 不关联指数(黄金、债券等):没有指数点位,隐藏该输入框,只计算 ETF 盈亏
    const noIdx = iid === "none";
    document.getElementById("lbl-point").style.display = noIdx ? "none" : "";
    if (noIdx) { pointDirty = false; form.index_point.value = ""; pointHint.textContent = "该 ETF 不关联指数,只计算 ETF 盈亏(没有指数口径盈亏和偏差)。"; return; }
    if (!iid || !date) { if (!pointDirty) form.index_point.value = ""; pointHint.textContent = ""; return; }
    const q = new URLSearchParams({ index_id: iid, date });
    const code = form.etf_code.value.trim();
    if (/^\d{6}$/.test(code)) q.set("etf_code", code);
    if (form.price.value) q.set("price", form.price.value);
    try {
      const r = await api("/api/index-ref?" + q);
      if (seq !== refSeq) return;  // 已有更新的请求
      if (!pointDirty) form.index_point.value = isNum(r.point) ? r.point.toFixed(2) : "";
      if (pointDirty) {
        pointHint.textContent = "指数点位已手填:保存时按你填的点位算;清空输入框可恢复自动。";
      } else if (r.src === "est") {
        pointHint.innerHTML = `指数点位(按成交价折算,估算):${esc(r.index_name)} ${esc(r.date)} 收盘 <b>${num(r.close)}</b> × 成交价 ${num(+form.price.value, 3)} ÷ ${esc(r.etf_close_date)} ETF 收盘 ${num(r.etf_close, 3)} ≈ <b>${num(r.point)}</b>。` +
          (r.prior_day ? "美股指数取买入日之前最近一个收盘,ETF 溢价波动会让折算有偏差;" : "") + "想更准确可改成你买入时的实际点位。";
      } else if (r.src === "close") {
        const why = !form.price.value ? "填入 ETF 成交价后会按比例折算" : !r.etf_known ? "该 ETF 还没有行情(保存后才会拉取),暂取参考收盘" : "该日期没有 ETF 行情可折算,暂取参考收盘";
        pointHint.textContent = `指数点位(参考收盘):${r.index_name} ${r.date} 收盘 ${num(r.close)}。${why};想更准确可手填。`;
      } else {
        pointHint.textContent = `没有 ${r.index_name} 在该日期之前的行情,请手填买入时的指数点位,或先刷新行情。`;
      }
    } catch (_) { /* 预填失败不影响手填 */ }
  }
  let priceTimer = null;
  form.price.addEventListener("input", () => { clearTimeout(priceTimer); priceTimer = setTimeout(refreshIndexRef, 200); });
  form.index_point.addEventListener("input", () => { pointDirty = form.index_point.value !== ""; refreshIndexRef(); });
  form.index_id.addEventListener("change", refreshIndexRef);
  form.date.addEventListener("change", refreshIndexRef);

  // 新代码:按代码查 ETF 名称并填入「ETF 名称」(你自己改过名称就不覆盖)
  let nameSeq = 0, nameDirty = false, lastLookup = "";
  form.etf_name.addEventListener("input", () => { nameDirty = form.etf_name.value !== ""; });
  async function lookupName(code) {
    const seq = ++nameSeq;
    if (!nameDirty) form.etf_name.value = "";  // 先清掉上一个代码自动填的名称,避免新代码查不到时残留旧名称
    hint.textContent = `新 ETF ${code}:正在查询名称…`;
    try {
      const r = await api("/api/etf-info?code=" + code);
      if (seq !== nameSeq || locked || form.etf_code.value.trim() !== code) return;  // 输入已变化
      if (r.name && !nameDirty) form.etf_name.value = r.name;
      const nm = form.etf_name.value.trim();
      hint.innerHTML = (r.name ? `新 ETF:<b>${esc(r.name)}</b>(${code})。` : `新 ETF ${code}:没查到名称,可在「ETF 名称」手动填写(不填则用代码)。`) +
        (nm && r.name && nm !== r.name ? `将使用你填的名称「${esc(nm)}」。` : "") +
        "请在「关联指数」里选择它跟踪的指数(黄金、债券等没有对应指数的选「不关联指数」),保存时会自动拉取该 ETF 的行情。";
    } catch (_) {
      if (seq === nameSeq) hint.textContent = `新 ETF ${code}:名称查询失败,可手动填写名称。请选择关联指数(没有对应指数选「不关联指数」),保存时会自动拉取行情。`;
    }
  }

  // 代码已登记 -> 自动带出并锁定关联指数;新代码 -> 允许自己选
  const syncEtf = () => {
    const code = form.etf_code.value.trim();
    const known = etfByCode[code];
    if (known) {
      nameSeq++; nameDirty = false;  // 作废进行中的名称查询
      form.index_id.value = known.index_id || "none"; form.etf_name.value = known.name;
      form.index_id.disabled = form.etf_name.disabled = true; locked = true;
      hint.innerHTML = known.index_id
        ? `已登记:<b>${esc(known.name)}</b> → 关联指数「${esc(idxNameOf[known.index_id] || known.index_id)}」。保存后同时计算 ETF 与该指数两套盈亏。`
        : `已登记:<b>${esc(known.name)}</b> → 不关联指数。只计算 ETF 盈亏。`;
      refreshIndexRef();
      return;
    }
    if (locked) { form.index_id.value = ""; form.etf_name.value = ""; nameDirty = false; lastLookup = ""; }
    form.index_id.disabled = form.etf_name.disabled = false; locked = false;
    if (/^\d{6}$/.test(code)) {
      if (code !== lastLookup) { lastLookup = code; lookupName(code); }  // input 和 change 都会触发,同一代码只查一次
    } else {
      nameSeq++; lastLookup = "";
      if (!nameDirty) form.etf_name.value = "";  // 代码改了,清掉上一个代码自动填的名称
      hint.textContent = defaultHint;
    }
    refreshIndexRef();
  };
  form.etf_code.addEventListener("input", syncEtf);
  form.etf_code.addEventListener("change", syncEtf);

  const reset = () => { editing = null; pointDirty = false; nameDirty = false; lastLookup = ""; form.reset(); form.date.value = today; syncEtf();
    document.getElementById("form-title").textContent = "新增交易";
    document.getElementById("btn-cancel-edit").style.display = "none"; };
  document.getElementById("btn-cancel-edit").addEventListener("click", reset);
  form.addEventListener("submit", async ev => {
    ev.preventDefault();
    // 被锁定(disabled)的控件不会进 FormData,所以逐项取值
    const f = {};
    for (const k of ["etf_code", "index_id", "etf_name", "date", "side", "price", "qty", "amount", "fee", "note"]) f[k] = form[k].value;
    f.index_point = pointDirty ? form.index_point.value : "";  // 没手填就留空,由系统按参考收盘点位算
    const btn = ev.submitter; const label = btn.textContent;
    btn.disabled = true; btn.textContent = etfByCode[f.etf_code.trim()] ? "保存中…" : "拉取行情并保存…";
    try {
      await api(editing ? "/api/trades/" + editing : "/api/trades", { method: editing ? "PUT" : "POST", json: f });
      toast("已保存", "ok"); viewTrades();
    } catch (e) { toast(e.message, "err"); btn.disabled = false; btn.textContent = label; }
  });
  $app.querySelectorAll("[data-edit]").forEach(b => b.addEventListener("click", () => {
    const tr = td.trades.find(x => x.id === +b.dataset.edit); if (!tr) return;
    editing = tr.id;
    for (const k of ["etf_code", "date", "side", "price", "qty", "fee", "note"]) form[k].value = tr[k];
    form.amount.value = "";
    pointDirty = !!tr.index_point;                       // 之前手填过的点位保持手填
    form.index_point.value = tr.index_point ? tr.index_point : "";
    syncEtf();
    document.getElementById("form-title").textContent = `编辑交易 #${tr.id}`;
    document.getElementById("btn-cancel-edit").style.display = "";
    window.scrollTo({ top: 0, behavior: "smooth" });
  }));
  $app.querySelectorAll("[data-del]").forEach(b => b.addEventListener("click", async () => {
    if (!confirm("确定删除这笔交易?")) return;
    try { await api("/api/trades/" + b.dataset.del, { method: "DELETE" }); toast("已删除", "ok"); viewTrades(); }
    catch (e) { toast(e.message, "err"); }
  }));
  $app.querySelectorAll("[data-restore]").forEach(b => b.addEventListener("click", async () => {
    try { await api("/api/trades/restore/" + b.dataset.restore, { method: "POST" }); toast("已恢复", "ok"); viewTrades(); }
    catch (e) { toast(e.message, "err"); }
  }));
  document.getElementById("csv-file").addEventListener("change", async ev => {
    const file = ev.target.files[0]; if (!file) return;
    try {
      const r = await api("/api/trades/import", { method: "POST", text: await file.text() });
      toast(`已导入 ${r.imported} 笔`, "ok"); viewTrades();
    } catch (e) { toast(e.message, "err"); }
  });
}

// ---------- 设置 ----------
async function viewSettings() {
  $app.innerHTML = `<div class="empty">加载中…</div>`;
  const s = await api("/api/settings");
  const idxName = Object.fromEntries(s.indices.map(i => [i.id, i.name]));
  $app.innerHTML = `
  <div class="panel"><h2 style="margin-top:0">回撤档位</h2>
    <div class="muted small" style="margin-bottom:8px">回撤为距历史高点的百分比(负数)。建议加仓比例是占你计划加仓资金的百分比,仅作提示。</div>
    <div id="tiers"></div>
    <div class="toolbar" style="margin-top:8px"><button class="btn sm" id="tier-add">+ 增加一档</button><button class="btn primary sm" id="tier-save">保存档位</button></div></div>

  <div class="panel"><h2 style="margin-top:0">监控指数</h2>
    <div class="scroll"><table><thead><tr><th class="left">名称</th><th class="left">id</th><th class="left">数据源</th><th class="left">代码</th><th class="left">关联 ETF</th><th>操作</th></tr></thead><tbody>
    ${s.indices.map(i => `<tr><td class="left">${esc(i.name)}</td><td class="left">${esc(i.id)}</td><td class="left">${esc(i.source)}</td><td class="left">${esc(i.symbol)}</td>
      <td class="left">${s.etfs.filter(e => e.index_id === i.id).map(e => `${esc(e.name)} ${esc(e.code)} <a href="#" data-deletf="${esc(e.code)}" title="删除">×</a>`).join("、") || "—"}</td>
      <td><button class="btn sm danger" data-delidx="${esc(i.id)}">删除</button></td></tr>`).join("")}
    </tbody></table></div>
    <form id="idx-form" class="row" style="margin-top:12px">
      <label class="f">名称<input type="text" name="name" required placeholder="如 沪深300"></label>
      <label class="f">id(英文)<input type="text" name="id" required placeholder="如 csi300"></label>
      <label class="f">数据源<select name="source">${s.sources.map(x => `<option>${esc(x)}</option>`).join("")}</select></label>
      <label class="f">代码<input type="text" name="symbol" required placeholder="sh000300 / .NDX"></label>
      <button class="btn primary" type="submit">添加指数</button></form>
    <form id="etf-form" class="row" style="margin-top:10px">
      <label class="f">ETF 名称<input type="text" name="name" required></label>
      <label class="f">ETF 代码(6 位)<input type="text" name="code" required maxlength="6" pattern="\\d{6}"></label>
      <label class="f">关联指数<select name="index_id"><option value="none">不关联指数(黄金、债券等)</option>${s.indices.map(i => `<option value="${esc(i.id)}">${esc(i.name)}</option>`).join("")}</select></label>
      <button class="btn primary" type="submit">添加 ETF</button></form>
    <div class="muted small" style="margin-top:6px">数据源:zh_sina 为 A 股指数(新浪),代码如 sh000300、sz399006;us_sina 为美股指数(新浪),代码如 .NDX、.INX。</div></div>

  <div class="panel"><h2 style="margin-top:0">ETF 与关联指数</h2>
    <div class="muted small" style="margin-bottom:8px">在「买入记录」页输入新 ETF 代码时会自动登记在这里。修改关联指数后,该 ETF 的全部历史交易会按新指数重新计算指数口径盈亏;选「不关联指数」则只算 ETF 盈亏。「显示」控制是否出现在仪表盘和详情页。</div>
    <div class="scroll"><table><thead><tr><th class="left">ETF 名称</th><th class="left">代码</th><th class="left">关联指数</th><th>显示</th><th>操作</th></tr></thead><tbody>
    ${s.etfs.map(e => `<tr><td class="left"><input type="text" value="${esc(e.name)}" data-etfname="${esc(e.code)}" style="width:150px"></td><td class="left">${esc(e.code)}</td>
      <td class="left"><select data-etfidx="${esc(e.code)}"><option value="none" ${e.index_id ? "" : "selected"}>不关联指数</option>${s.indices.map(i => `<option value="${esc(i.id)}" ${i.id === e.index_id ? "selected" : ""}>${esc(i.name)}</option>`).join("")}</select></td>
      <td><input type="checkbox" data-etfshowset="${esc(e.code)}" ${e.show ? "checked" : ""}></td>
      <td><button class="btn sm" data-etfsave="${esc(e.code)}">保存</button> <button class="btn sm danger" data-etfdel="${esc(e.code)}">删除</button></td></tr>`).join("") || `<tr><td colspan="5" class="muted">暂无 ETF</td></tr>`}
    </tbody></table></div></div>

  <div class="panel"><h2 style="margin-top:0">通知</h2>
    <div class="muted">通知渠道、免打扰、分时异动、早报/日报等设置已搬到 <a href="#/notify">「通知」页</a>。</div></div>`;

  const tiersEl = document.getElementById("tiers");
  const tierRow = (t = { drawdown: -10, add_pct: 10 }) => {
    const d = document.createElement("div"); d.className = "toolbar";
    d.innerHTML = `<label class="f" style="flex-direction:row;align-items:center;gap:6px">回撤 <input type="number" step="0.5" max="-0.1" value="${t.drawdown}" data-k="drawdown">%</label>
      <label class="f" style="flex-direction:row;align-items:center;gap:6px">建议加仓 <input type="number" step="1" min="0" value="${t.add_pct}" data-k="add_pct">%</label>
      <button class="btn sm danger" type="button">删除</button>`;
    d.querySelector("button").addEventListener("click", () => d.remove());
    tiersEl.appendChild(d);
  };
  s.tiers.forEach(tierRow);
  document.getElementById("tier-add").addEventListener("click", () => tierRow({ drawdown: -5, add_pct: 5 }));
  document.getElementById("tier-save").addEventListener("click", async () => {
    const tiers = [...tiersEl.children].map(r => ({ drawdown: +r.querySelector('[data-k="drawdown"]').value, add_pct: +r.querySelector('[data-k="add_pct"]').value }));
    try { await api("/api/settings", { method: "PUT", json: { tiers } }); toast("档位已保存", "ok"); viewSettings(); }
    catch (e) { toast(e.message, "err"); }
  });

  $app.querySelectorAll("[data-delidx]").forEach(b => b.addEventListener("click", async () => {
    if (!confirm(`删除指数「${idxName[b.dataset.delidx]}」及其关联 ETF 和行情缓存?`)) return;
    try { await api("/api/indices/" + b.dataset.delidx, { method: "DELETE" }); toast("已删除", "ok"); viewSettings(); }
    catch (e) { toast(e.message, "err"); }
  }));
  $app.querySelectorAll("[data-deletf]").forEach(a => a.addEventListener("click", async ev => {
    ev.preventDefault();
    if (!confirm(`删除 ETF ${a.dataset.deletf}?`)) return;
    try { await api("/api/etfs/" + a.dataset.deletf, { method: "DELETE" }); toast("已删除", "ok"); viewSettings(); }
    catch (e) { toast(e.message, "err"); }
  }));
  $app.querySelectorAll("[data-etfsave]").forEach(b => b.addEventListener("click", async () => {
    const code = b.dataset.etfsave;
    const name = $app.querySelector(`[data-etfname="${code}"]`).value;
    const index_id = $app.querySelector(`[data-etfidx="${code}"]`).value;
    const show = $app.querySelector(`[data-etfshowset="${code}"]`).checked;
    try { await api("/api/etfs/" + code, { method: "PUT", json: { name, index_id, show } }); toast("已保存", "ok"); viewSettings(); }
    catch (e) { toast(e.message, "err"); }
  }));
  $app.querySelectorAll("[data-etfdel]").forEach(b => b.addEventListener("click", async () => {
    if (!confirm(`删除 ETF ${b.dataset.etfdel}?`)) return;
    try { await api("/api/etfs/" + b.dataset.etfdel, { method: "DELETE" }); toast("已删除", "ok"); viewSettings(); }
    catch (e) { toast(e.message, "err"); }
  }));
  document.getElementById("idx-form").addEventListener("submit", async ev => {
    ev.preventDefault();
    const btn = ev.submitter; btn.disabled = true; btn.textContent = "拉取行情中…";
    try {
      const r = await api("/api/indices", { method: "POST", json: Object.fromEntries(new FormData(ev.target)) });
      const f = (r.results || []).find(x => !x.ok);
      toast(f ? `已添加,但行情拉取失败:${f.error}` : "已添加并拉取行情", f ? "err" : "ok"); viewSettings();
    } catch (e) { toast(e.message, "err"); btn.disabled = false; btn.textContent = "添加指数"; }
  });
  document.getElementById("etf-form").addEventListener("submit", async ev => {
    ev.preventDefault();
    const btn = ev.submitter; btn.disabled = true; btn.textContent = "拉取行情中…";
    try {
      const r = await api("/api/etfs", { method: "POST", json: Object.fromEntries(new FormData(ev.target)) });
      toast(r.ok ? "已添加并拉取行情" : `已添加,但行情拉取失败:${r.error}`, r.ok ? "ok" : "err"); viewSettings();
    } catch (e) { toast(e.message, "err"); btn.disabled = false; btn.textContent = "添加 ETF"; }
  });
}

// 手机上表格是卡片列表:点击卡片展开/收起详情(点按钮、链接、输入框时不触发)
document.addEventListener("click", ev => {
  if (ev.target.closest("button, a, input, select, label")) return;
  const tr = ev.target.closest("table.cards tr");
  if (tr && tr.parentElement.tagName === "TBODY") tr.classList.toggle("open");
});

// ---------- 通知页 ----------
const NOTIFY_KINDS = { tier: "加仓档位", move: "分时异动", morning: "早报", close: "日报", system: "系统告警", takeprofit: "止盈提醒", valuation: "估值提醒", test: "测试" };
const NOTIFY_STATUS = { ok: ["成功", "ok"], failed: ["失败", "fail"], skipped: ["未发送", "skip"] };
const CHANNEL_TYPES = [["wecom", "企业微信机器人"], ["feishu", "飞书机器人"], ["generic", "通用 JSON POST"]];

const tpRowHtml = (st = { pct: "", sell_pct: "" }) => `<div class="tp-row">收益率达到 +<input type="number" data-tp="pct" min="1" step="1" value="${esc(st.pct)}" class="ni"> % 时,累计卖出 <input type="number" data-tp="sell" min="1" max="100" step="1" value="${esc(st.sell_pct)}" class="ni"> % <button class="btn sm danger" type="button" data-tpdel>删除</button></div>`;

function channelRowHtml(c = {}) {
  const id = c.id || "";
  return `<div class="ch-row" data-id="${esc(id)}" data-set="${c.webhook_set ? "1" : ""}">
    <label class="f">名称<input type="text" data-f="name" value="${esc(c.name || "")}" placeholder="如:我的企业微信"></label>
    <label class="f">类型<select data-f="type">${CHANNEL_TYPES.map(([v, l]) => `<option value="${v}" ${(c.type || "wecom") === v ? "selected" : ""}>${l}</option>`).join("")}</select></label>
    <label class="f ch-url">Webhook 地址<input type="text" data-f="webhook" value="" placeholder="${c.webhook_set ? "已设置 " + esc(c.webhook_masked) + ",留空表示不修改" : "https://…"}" autocomplete="off"></label>
    <label class="f ch-on"><span>启用</span><input type="checkbox" data-f="enabled" ${c.enabled !== false ? "checked" : ""}></label>
    <div class="ch-btns"><button class="btn sm" type="button" data-chtest>发送测试</button> <button class="btn sm danger" type="button" data-chdel>删除</button></div>
  </div>`;
}

async function viewNotify() {
  $app.innerHTML = `<div class="empty">加载中…</div>`;
  const [cfg, logs] = await Promise.all([api("/api/notify/config"), api("/api/notify/log?limit=30")]);
  const r = cfg.rules, q = cfg.quiet;
  const chk = (id, v) => `<input type="checkbox" id="${id}" ${v ? "checked" : ""}>`;
  const sec = (rule, key, label) => `<label class="inl"><input type="checkbox" data-sec="${rule}.${key}" ${r[rule].sections[key] ? "checked" : ""}>${label}</label>`;
  const report = (kind, title, desc, secs) => `
    <div class="panel rule" data-rule="${kind}"><div class="rule-h"><label class="inl strong">${chk("r-" + kind + "-on", r[kind].on)}${title}</label></div>
      <div class="muted small">${desc}</div>
      <div class="toolbar" style="margin-top:8px">
        <label class="inl">发送时间 <input type="time" id="r-${kind}-time" value="${esc(r[kind].time)}"></label>
        <label class="inl">${chk("r-" + kind + "-wd", r[kind].weekdays_only)}仅交易日(周一至周五)</label></div>
      <div class="toolbar">内容:${secs}</div>
      <div class="toolbar"><button class="btn sm" type="button" data-preview="${kind}">预览</button>
        <button class="btn sm" type="button" data-sendnow="${kind}">立即发送一份</button>
        <span class="muted small">预览/立即发送使用「已保存」的设置</span></div>
      <pre class="preview hidden" id="pv-${kind}"></pre></div>`;

  const logRowsHtml = list => list.map(l => {
    const [st, sc] = NOTIFY_STATUS[l.status] || [l.status, "skip"];
    return `<tr><td class="left c-date">${esc(l.ts.slice(5, 16))}</td><td class="left">${esc(NOTIFY_KINDS[l.kind] || l.kind)}</td>
      <td class="left">${esc(l.channel_name || "—")}</td><td><span class="tag ${sc}">${st}</span>${l.error ? `<div class="small muted">${esc(l.error)}</div>` : ""}</td>
      <td class="left"><details><summary>${esc(l.title)}</summary><pre class="logtext">${esc(l.text)}</pre></details></td>
      <td>${l.channel_id && l.status !== "skipped" ? `<button class="btn sm" data-resend="${l.id}">重发</button>` : ""}</td></tr>`;
  }).join("");

  $app.innerHTML = `
  <div class="panel"><div class="toolbar" style="justify-content:space-between;margin:0">
    <h2 style="margin:0">通知设置</h2><button class="btn primary" type="button" id="n-save">保存全部设置</button></div>
    <div class="muted small" style="margin-top:6px">修改后点「保存全部设置」才会生效。没有启用的渠道时,什么消息都不会发。</div></div>

  <div class="panel"><h2 style="margin-top:0">通知渠道</h2>
    <div id="channels">${cfg.channels.map(channelRowHtml).join("")}</div>
    <div class="toolbar"><button class="btn" type="button" id="ch-add">+ 添加渠道</button>
      <span class="muted small">可添加多个(如企业微信 + 飞书),每条消息会发给所有已启用的渠道。新增/修改后请先保存,再点「发送测试」。</span></div></div>

  <div class="panel"><h2 style="margin-top:0">总开关与免打扰</h2>
    <div class="toolbar"><label class="inl strong">${chk("n-enabled", cfg.enabled)}开启通知</label></div>
    <div class="toolbar"><label class="inl">${chk("q-on", q.on)}免打扰时段</label>
      <input type="time" id="q-start" value="${esc(q.start)}"> 至 <input type="time" id="q-end" value="${esc(q.end)}">
      <label class="inl">${chk("q-us", q.us_override)}美股指数夜间异动不受免打扰限制</label></div>
    <div class="muted small">免打扰期间的消息不会发送(会在下方记录里标为「未发送」)。加仓档位提醒、早报/日报属于重要消息,不受免打扰影响。</div></div>

  <div class="panel rule" data-rule="move"><div class="rule-h"><label class="inl strong">${chk("r-move-on", r.move.on)}分时涨跌幅异动</label></div>
    <div class="muted small">盘中(含美股夜间)指数或 ETF 当日涨跌幅超过阈值时提醒;之后每多涨/跌一个「阶梯」再提醒一次,同一档位当天不重复。</div>
    <div class="toolbar" style="margin-top:8px">
      <label class="inl">指数 ± <input type="number" id="r-move-ip" step="0.1" min="0.1" value="${r.move.index_pct}" class="ni"> %</label>
      <label class="inl">ETF ± <input type="number" id="r-move-ep" step="0.1" min="0.1" value="${r.move.etf_pct}" class="ni"> %</label>
      <label class="inl">阶梯 <input type="number" id="r-move-st" step="0.1" min="0.1" value="${r.move.step}" class="ni"> %</label>
      <label class="inl">方向 <select id="r-move-dir">${[["both", "涨跌都提醒"], ["down", "只提醒下跌"], ["up", "只提醒上涨"]].map(([v, l]) => `<option value="${v}" ${r.move.direction === v ? "selected" : ""}>${l}</option>`).join("")}</select></label></div>
    <div class="muted small">监控范围:仪表盘上所有指数,以及设置里「显示」的 ETF。</div></div>

  <div class="panel rule"><div class="rule-h"><label class="inl strong">${chk("r-tier-on", r.tier.on)}加仓档位提醒</label></div>
    <div class="muted small">收盘数据刷新后,某指数回撤新跌破更深一档时提醒一次;回撤收窄到未触发任何档位后重置。</div></div>

  ${report("morning", "早报", "每个交易日早上发一份:隔夜美股、各指数回撤总览、距下一档不远的重点关注、持仓概况。",
    [sec("morning", "overnight", "隔夜美股"), sec("morning", "drawdown", "回撤总览"), sec("morning", "watch", "重点关注"), sec("morning", "holdings", "持仓")].join(""))}
  ${report("close", "收盘日报", "收盘后发一份:今日涨跌、当日持仓盈亏估算、回撤与档位、持仓。非交易日自动跳过。",
    [sec("close", "moves", "今日涨跌"), sec("close", "day_pnl", "当日盈亏"), sec("close", "drawdown", "回撤与档位"), sec("close", "holdings", "持仓")].join(""))}

  <div class="panel rule"><div class="rule-h"><label class="inl strong">${chk("r-tp-on", r.takeprofit.on)}止盈提醒(按收益率阶梯)</label></div>
    <div class="muted small">每只 ETF 的持仓收益率(ETF 口径,相对当前持仓成本)到达阶梯时提醒一次,并算出按计划还该卖多少份。「卖出」是占<b>累计买入份数</b>的比例,各档累加,没卖完的是底仓;你已经卖够了就不再提醒。收益率回落到该档以下 5 个点后,再次到达会重新提醒。每次刷新行情后检查。</div>
    <div id="tp-steps" style="margin-top:8px">${r.takeprofit.steps.map(tpRowHtml).join("")}</div>
    <div class="toolbar"><button class="btn sm" type="button" id="tp-add">+ 添加一档</button><span class="muted small" id="tp-rest"></span></div></div>

  <div class="panel rule"><div class="rule-h"><label class="inl strong">${chk("r-vx-on", r.valuation.on)}估值偏高提醒</label></div>
    <div class="muted small">指数 PE 历史百分位(蛋卷基金口径)超过提醒线时提醒一次:第一条线提示“停止新增、可开始减仓”,更高的线提示“再减一批”。回落 5 个百分点以上后,再次超过会重新提醒。</div>
    <div class="toolbar" style="margin-top:8px"><label class="inl">提醒线(百分位,逗号分隔) <input type="text" id="vx-levels" value="${esc(r.valuation.levels.join(", "))}" style="width:130px"></label>
      <label class="inl">${chk("vx-held", r.valuation.held_only)}只提醒我持有 ETF 的指数</label></div></div>

  <div class="panel rule"><div class="rule-h"><label class="inl strong">${chk("r-sys-on", r.system.on)}系统告警</label></div>
    <div class="muted small">行情刷新失败,或某个指数数据超过 N 天没有更新时提醒(每种问题每天最多一条)。</div>
    <div class="toolbar" style="margin-top:8px"><label class="inl">停更超过 <input type="number" id="r-sys-days" min="1" max="60" step="1" value="${r.system.stale_days}" class="ni"> 天</label></div></div>

  <div class="panel rule"><div class="rule-h"><label class="inl strong">${chk("r-bk-on", r.backup.on)}备份失败提醒</label></div>
    <div class="muted small">数据库每天凌晨 3 点和服务启动时自动备份;备份失败(如磁盘满、权限问题)时提醒,每天最多一条。</div></div>

  <div class="panel cardwrap"><h2 style="margin-top:0">最近发送记录</h2>
    <div class="scroll"><table class="cards"><thead><tr><th class="left">时间</th><th class="left">类型</th><th class="left">渠道</th><th>状态</th><th class="left">内容</th><th></th></tr></thead>
    <tbody>${logRowsHtml(logs) || `<tr><td colspan="6" class="muted">还没有发送记录</td></tr>`}</tbody></table></div></div>`;

  const $ = id => document.getElementById(id);
  const chBox = $("channels");
  $("ch-add").addEventListener("click", () => chBox.insertAdjacentHTML("beforeend", channelRowHtml({ enabled: true })));
  chBox.addEventListener("click", async ev => {
    const row = ev.target.closest(".ch-row"); if (!row) return;
    if (ev.target.closest("[data-chdel]")) { row.remove(); toast("已移除,点「保存全部设置」后生效"); return; }
    if (ev.target.closest("[data-chtest]")) {
      const wh = row.querySelector('[data-f="webhook"]').value.trim();
      if (!row.dataset.id || wh) { toast("请先点「保存全部设置」,再测试这个渠道", "err"); return; }
      const btn = ev.target.closest("button"); btn.disabled = true;
      try { await api("/api/notify/test", { method: "POST", json: { channel_id: row.dataset.id } }); toast("测试消息已发送", "ok"); loadLog(); }
      catch (e) { toast(e.message, "err"); loadLog(); } finally { btn.disabled = false; }
    }
  });

  const tpBox = $("tp-steps");
  const tpRest = () => {
    const sum = [...tpBox.querySelectorAll('[data-tp="sell"]')].reduce((a, el) => a + (+el.value || 0), 0);
    $("tp-rest").textContent = `合计卖出 ${sum}%,剩余底仓 ${Math.max(0, 100 - sum)}%${sum > 100 ? "(超过 100%,无法保存)" : ""}`;
  };
  tpRest();
  tpBox.addEventListener("input", tpRest);
  tpBox.addEventListener("click", ev => { const b = ev.target.closest("[data-tpdel]"); if (b) { b.closest(".tp-row").remove(); tpRest(); } });
  $("tp-add").addEventListener("click", () => { tpBox.insertAdjacentHTML("beforeend", tpRowHtml()); tpRest(); });

  const collect = () => {
    const secs = {}; document.querySelectorAll("[data-sec]").forEach(el => { const [k, f] = el.dataset.sec.split("."); (secs[k] = secs[k] || {})[f] = el.checked; });
    return {
      enabled: $("n-enabled").checked,
      quiet: { on: $("q-on").checked, start: $("q-start").value, end: $("q-end").value, us_override: $("q-us").checked },
      channels: [...chBox.querySelectorAll(".ch-row")].map(row => ({
        id: row.dataset.id || "", name: row.querySelector('[data-f="name"]').value.trim(), type: row.querySelector('[data-f="type"]').value,
        webhook: row.querySelector('[data-f="webhook"]').value.trim(), enabled: row.querySelector('[data-f="enabled"]').checked })),
      rules: {
        tier: { on: $("r-tier-on").checked },
        move: { on: $("r-move-on").checked, index_pct: +$("r-move-ip").value, etf_pct: +$("r-move-ep").value, step: +$("r-move-st").value, direction: $("r-move-dir").value },
        morning: { on: $("r-morning-on").checked, time: $("r-morning-time").value, weekdays_only: $("r-morning-wd").checked, sections: secs.morning },
        close: { on: $("r-close-on").checked, time: $("r-close-time").value, weekdays_only: $("r-close-wd").checked, sections: secs.close },
        system: { on: $("r-sys-on").checked, stale_days: +$("r-sys-days").value },
        backup: { on: $("r-bk-on").checked },
        takeprofit: { on: $("r-tp-on").checked, steps: [...tpBox.querySelectorAll(".tp-row")].map(row => ({ pct: row.querySelector('[data-tp="pct"]').value, sell_pct: row.querySelector('[data-tp="sell"]').value })) },
        valuation: { on: $("r-vx-on").checked, levels: $("vx-levels").value.split(/[,\uFF0C\s]+/).filter(Boolean), held_only: $("vx-held").checked },
      },
    };
  };
  $("n-save").addEventListener("click", async ev => {
    const btn = ev.currentTarget; btn.disabled = true;
    try { await api("/api/notify/config", { method: "PUT", json: collect() }); toast("已保存", "ok"); await viewNotify(); }
    catch (e) { toast(e.message, "err"); btn.disabled = false; }
  });

  document.querySelectorAll("[data-preview]").forEach(b => b.addEventListener("click", async () => {
    const kind = b.dataset.preview, box = $("pv-" + kind); b.disabled = true;
    try { const d = await api("/api/notify/preview", { method: "POST", json: { kind } }); box.textContent = d.text || "(当前没有可展示的内容)"; box.classList.remove("hidden"); }
    catch (e) { toast(e.message, "err"); } finally { b.disabled = false; }
  }));
  document.querySelectorAll("[data-sendnow]").forEach(b => b.addEventListener("click", async () => {
    b.disabled = true;
    try { const d = await api("/api/notify/send-report", { method: "POST", json: { kind: b.dataset.sendnow } }); toast(d.sent ? "已发送" : (d.message || "没有成功发送的渠道"), d.sent ? "ok" : "err"); loadLog(); }
    catch (e) { toast(e.message, "err"); loadLog(); } finally { b.disabled = false; }
  }));
  const logBody = $app.querySelector("table.cards tbody");
  const loadLog = async () => {   // 只刷新发送记录,不动上面未保存的编辑
    try { logBody.innerHTML = logRowsHtml(await api("/api/notify/log?limit=30")) || `<tr><td colspan="6" class="muted">还没有发送记录</td></tr>`; } catch (_) { /* 忽略 */ }
  };
  logBody.addEventListener("click", async ev => {
    const b = ev.target.closest("[data-resend]"); if (!b) return;
    b.disabled = true;
    try { await api(`/api/notify/log/${b.dataset.resend}/resend`, { method: "POST" }); toast("已重发", "ok"); } catch (e) { toast(e.message, "err"); }
    loadLog();
  });
}

// ---------- 路由 ----------
async function route() {
  const h = location.hash || "#/";
  clearLive();   // 离开页面就停止自动刷新
  if (chart) { chart.dispose(); chart = null; }
  if (ichart) { ichart.dispose(); ichart = null; }
  let name = "dashboard";
  try {
    if (h.startsWith("#/index/")) await viewIndex(decodeURIComponent(h.slice(8)));
    else if (h.startsWith("#/etf/")) await viewEtf(decodeURIComponent(h.slice(6)));
    else if (h === "#/trades") { name = "trades"; await viewTrades(); }
    else if (h === "#/notify") { name = "notify"; await viewNotify(); }
    else if (h === "#/settings") { name = "settings"; await viewSettings(); }
    else await viewDashboard();
  } catch (e) {
    $app.innerHTML = `<div class="empty up">加载失败:${esc(e.message)}</div>`;
  }
  document.querySelectorAll(".topbar nav a").forEach(a => a.classList.toggle("active", a.dataset.route === name));
}
window.addEventListener("hashchange", route);
loadStatus();
route();
