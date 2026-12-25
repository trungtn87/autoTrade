/* Autotrade read-only · BTC/ETH Combo table and entry-date calendar. */
'use strict';
// Presentation only: preserve canonical combo IDs for joins, filters and PnL.
// Same table as autotrade_v3/live/combo_labels.py.
const COMBO_LABELS = Object.freeze({
  N2_ETH_H2_LB48: 'N2',
  N3_ETH_H2_BBKC12: 'N3',
  N3_BTC_H2_BBKC12: 'N3',
  N4_BTC_H1_RSI4: 'N4',
  BTC_N5_H6: 'N5',
  ETH_N5_H6: 'N5',
  ETH_N6_H2: 'N6-H2',
  ETH_N6_H6: 'N6-H6',
  BTC_N7_H6: 'N7',
  ETH_N7_H2: 'N7-H2',
  ETH_N7_H4: 'N7-H4',
  BTC_N8_H6: 'N8',
  O2_ETH_H4_44: 'O2',
  O8_BTC_H6_176: 'O8',
  PLUS49_BTC_HY08_PO3_ADX_REGIME: 'HY08',
  PLUS49_ETH_HY08_PO3_ADX_REGIME: 'HY08',
  PLUS49_ETH_A2_BB_KC_SQUEEZE: 'A2',
  PLUS49_ETH_A3_ADX_CHOP: 'A3',
  PLUS49_ETH_V3_BBW_PCT_35: 'V3',
  PLUS49_ETH_ICT07_POWER_OF_THREE: 'ICT07'
});
function comboDisplayName(value) {
  return Object.prototype.hasOwnProperty.call(COMBO_LABELS, value)
    ? COMBO_LABELS[value] : (value || '—');
}

const $ = id => document.getElementById(id);
const fmt = (value, decimals = 2) => Number(value).toLocaleString('vi-VN', {
  minimumFractionDigits: decimals, maximumFractionDigits: decimals
});
const number = value => value === null || value === undefined || value === '' ? NaN : Number(value);
const valid = value => Number.isFinite(number(value));
const roi = value => valid(value) ? (number(value) > 0 ? '+' : '') + fmt(value) + '%' : '—';
const money = value => valid(value) ? (number(value) > 0 ? '+' : '') + fmt(value, 3) : '—';
const displayRoi = (value, estimated = false) =>
  valid(value) ? (estimated ? '≈ ' : '') + roi(value) : '—';
const classFor = value => valid(value) && number(value) > 0 ? 'positive' :
  valid(value) && number(value) < 0 ? 'negative' : '';
const dateFormatter = new Intl.DateTimeFormat('vi-VN', {
  timeZone: 'Asia/Ho_Chi_Minh', year: 'numeric', month: '2-digit',
  day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
});
function dateParts(ms) {
  if (!valid(ms) || number(ms) <= 0) return null;
  const parts = Object.fromEntries(dateFormatter.formatToParts(new Date(Number(ms)))
    .filter(x => x.type !== 'literal').map(x => [x.type, x.value]));
  return { key: parts.year + '-' + parts.month + '-' + parts.day,
    date: parts.day + '/' + parts.month + '/' + parts.year,
    time: parts.hour + ':' + parts.minute };
}
const todayKey = () => dateParts(Date.now()).key;
let firstMonth = '2026-09';
const $text = (tag, name, value) => {
  const node = document.createElement(tag);
  if (name) node.className = name;
  node.textContent = String(value);
  return node;
};
function emptyRow(bodyId, columns, message) {
  const body = $(bodyId); body.replaceChildren();
  const tr = document.createElement('tr');
  const td = $text('td', 'empty', message);
  td.colSpan = columns;
  tr.append(td); body.append(tr);
}
function setText(id, value) { $(id).textContent = String(value); }
let symbol = 'BTC-USDT';
let history = [];
let comboRows = [];
let selectedDay = '';
let monthKey = '';
let requestId = 0;
// A trade belongs to its ENTRY day. An exit can happen hours/days later.
// Fall back to exit time only for legacy records without an entry timestamp.
const tradeDate = row => dateParts(row.entry_ms || row.exit_ms)?.key;
const dayRows = key => history.filter(row => tradeDate(row) === key);
const winOrLoss = row => {
  if (row.outcome === 'WIN') return 'THẮNG';
  if (row.outcome === 'LOSS') return 'THUA';
  if (row.outcome === 'BREAKEVEN') return 'HÒA';
  return 'CHƯA XÁC MINH';
};

// Use the same closed-trade ROI basis as the daily journal when the API
// reports no per-Combo total. Never infer ROI from PnL without a known margin.
function comboRoiFromHistory(rows, coin, comboName) {
  const priced = rows.filter(row =>
    row.symbol === coin && row.combo === comboName &&
    (row.status === 'closed' || row.status === 'estimated_closed') &&
    valid(row.recorded_roi_pct));
  if (!priced.length) return null;
  const weighted = priced.every(row =>
    valid(row.pnl) && valid(row.margin) && number(row.margin) > 0);
  const result = weighted
    ? 100 * priced.reduce((sum, row) => sum + number(row.pnl), 0) /
      priced.reduce((sum, row) => sum + number(row.margin), 0)
    : priced.reduce((sum, row) => sum + number(row.recorded_roi_pct), 0);
  if (!Number.isFinite(result)) return null;
  return {
    value: result,
    coverage: priced.length,
    estimated: priced.some(row => ['bingx_db_roi_estimate',
      'bingx_db_merged_allocation_estimate'].includes(row.source))
  };
}

function renderCombos(rows) {
  const items = (rows || []).filter(row => (row.total || row.closed) > 0 && row.symbol === symbol)
    .sort((a,b) => comboDisplayName(a.combo).localeCompare(comboDisplayName(b.combo), 'vi', {numeric:true}));
  setText('combo-count', items.length + ' Combo');
  if (!items.length) { emptyRow('combo-list', 7, 'Chưa có giao dịch trong database.'); return; }
  const body = $('combo-list'); body.replaceChildren();
  for (const row of items) {
    const recovered = valid(row.real_roi_total) ? null :
      comboRoiFromHistory(history, row.symbol, row.combo);
    const comboRoi = valid(row.real_roi_total) ? row.real_roi_total : recovered?.value;
    const comboEstimated = row.roi_estimated || recovered?.estimated;
    const tr = document.createElement('tr');
    const pair = $text('th', 'combo-cell', comboDisplayName(row.combo)); pair.title = row.combo || ''; pair.scope = 'row'; tr.append(pair);
    for (const [index, [value, className]] of [
      [((row.classified ?? ((row.win || 0) + (row.loss || 0))) === row.total)
        ? (row.classified ?? row.total)
        : (row.classified ?? ((row.win || 0) + (row.loss || 0))) + '/' + row.total, ''],
      [valid(row.tp_count) ? row.tp_count : '—', 'positive'],
      [valid(row.sl_count) ? row.sl_count : '—', 'negative'],
      [valid(row.win_rate) ? fmt(row.win_rate, 1) + '%' : '—', ''],
      [displayRoi(comboRoi, comboEstimated), classFor(comboRoi)],
      [valid(row.pnl_total) ? (row.estimated_count ? '≈ ' : '') + money(row.pnl_total) : '—', classFor(row.pnl_total)]
    ].entries()) {
      const cell = $text('td', className, value);
      if (index === 4) {
        if (recovered) {
          cell.title = 'ROI tổng hợp từ ' + recovered.coverage +
            ' lệnh đã đóng có ROI trong lịch sử.';
          cell.dataset.roiSource = 'history';
        } else if (!valid(comboRoi)) {
          cell.title = 'Chưa có lệnh đóng đủ dữ liệu ROI hoặc ký quỹ/đòn bẩy.';
        }
      }
      tr.append(cell);
    }
    body.append(tr);
  }
}
let monthlyEmptyMessage = 'Đang đọc dữ liệu…';
function renderPerformance() {
  renderCombos(comboRows);
  const series = window.PnlChart.render(history, symbol);
  setText('monthly-symbol', symbol.split('-')[0]);
  if (!series.months.length) {
    emptyRow('monthly-list', 6, monthlyEmptyMessage);
    return;
  }
  const body = $('monthly-list');
  body.replaceChildren();
  for (const month of series.months) {
    const [year, num] = month.key.split('-');
    const tr = document.createElement('tr');
    const th = $text('th', '', num + '/' + year);
    th.scope = 'row';
    tr.append(th);
    for (const count of [month.wins + month.losses + month.flat, month.wins, month.losses, month.flat]) {
      tr.append($text('td', '', count));
    }
    const pnl = $text('td', classFor(month.total), (month.estimated ? '≈ ' : '') + money(month.total));
    if (month.estimated) pnl.title = 'Bao gồm PnL phân bổ ước tính.';
    tr.append(pnl);
    body.append(tr);
  }
}

function monthParts(month) { const p = month.split('-').map(Number); return {year:p[0],month:p[1]}; }
function monthShift(value, delta) {
  const {year, month} = monthParts(value);
  return new Date(Date.UTC(year, month - 1 + delta, 1)).toISOString().slice(0, 7);
}
function renderCalendar() {
  const {year,month} = monthParts(monthKey);
  setText('calendar-month', 'Tháng ' + month + ', ' + year);
  const currentMonth = todayKey().slice(0,7);
  $('prev-month').disabled = monthKey <= firstMonth;
  $('next-month').disabled = monthKey >= currentMonth;
  const firstWeekday = (new Date(Date.UTC(year, month-1, 1)).getUTCDay() + 6) % 7;
  const days = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const root = $('calendar-grid'); root.replaceChildren();
  const counts = new Map();
  for (const row of history) {
    const key = tradeDate(row);
    if (key) counts.set(key, (counts.get(key) || 0) + 1);
  }
  for (let i=0; i<firstWeekday; i++) {
    const blank = $text('span','calendar-blank','');blank.setAttribute('aria-hidden','true');root.append(blank);
  }
  for (let day=1; day<=days; day++) {
    const key = monthKey + '-' + String(day).padStart(2,'0');
    const count = counts.get(key) || 0;
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'calendar-day';
    button.textContent = String(day);
    button.setAttribute('aria-label', day + '/' + month + '/' + year +
      (count ? ': ' + count + ' giao dịch' : ': không có giao dịch'));
    button.setAttribute('aria-pressed', String(key === selectedDay));
    if (count) {
      button.classList.add('has-trades');
      const dot = $text('span','trade-dot','');
      dot.setAttribute('aria-hidden','true'); button.append(dot);
    }
    if (key === selectedDay) button.classList.add('selected');
    if (key === todayKey()) button.classList.add('today');
    if (key > todayKey() || key < firstMonth + '-01') button.disabled = true;
    button.addEventListener('click', () => {
      selectedDay = key;
      renderCalendar();
      renderDay();
    });
    root.append(button);
  }
}
function renderDay() {
  const rows = dayRows(selectedDay).sort((a,b) => number(b.entry_ms || b.exit_ms) - number(a.entry_ms || a.exit_ms));
  const parts = selectedDay.split('-');
  setText('selected-date', 'Ngày ' + parts[2] + '/' + parts[1] + '/' + parts[0]);
  setText('history-count', rows.length + ' lệnh');
  setText('day-wins', rows.filter(r=>winOrLoss(r)==='THẮNG').length);
  setText('day-losses', rows.filter(r=>winOrLoss(r)==='THUA').length);
  const priced = rows.filter(row => (row.status === 'closed' || row.status === 'estimated_closed') && valid(row.recorded_roi_pct));
  const weighted = priced.length > 0 && priced.every(row =>
    valid(row.pnl) && valid(row.margin) && number(row.margin) > 0);
  const total = weighted ? 100 * priced.reduce((sum,row)=>sum+number(row.pnl),0) /
    priced.reduce((sum,row)=>sum+number(row.margin),0) :
    priced.length ? priced.reduce((sum,row)=>sum+number(row.recorded_roi_pct),0) : null;
  const estimated = priced.some(row => ['bingx_db_roi_estimate', 'bingx_db_merged_allocation_estimate'].includes(row.source));
  setText('day-roi', displayRoi(total, estimated));
  $('day-roi').className = classFor(total);
  if (!rows.length) { emptyRow('history-list', 6, 'Không có giao dịch trong ngày này.'); return; }
  const body = $('history-list'); body.replaceChildren();
  for (const row of rows) {
    const tr = document.createElement('tr');
    const side = row.side === 'BUY' ? 'Long' : row.side === 'SELL' ? 'Short' : '—';
    const mismatch = valid(row.entry_qty) && valid(row.matched_exit_qty)
      ? number(row.matched_exit_qty) - number(row.entry_qty) : NaN;
    const qtyText = value => number(value).toLocaleString('vi-VN', {maximumFractionDigits: 8});
    const status = row.status === 'estimated_closed' ? '≈ ' + winOrLoss(row) + ' · BÙ TRỪ' :
      row.status === 'closed_pending' ? 'ĐÃ ĐÓNG · CHỜ PnL' :
      row.status === 'open' ? 'ĐANG MỞ' :
      row.reason === 'merged_excess_exit' ? 'VỊ THẾ GỘP · DƯ ' + qtyText(mismatch) :
      row.reason === 'merged_short_exit' ? 'VỊ THẾ GỘP · THIẾU ' + qtyText(-mismatch) :
      row.reason === 'merged_identity_unverified' ? 'VỊ THẾ GỘP · CHƯA XÁC MINH' :
      row.reason === 'merged_no_exit' ? 'VỊ THẾ GỘP · THIẾU EXIT' :
      row.status === 'partial' || row.reason === 'partial_exit' ? 'MỘT PHẦN' :
      row.reason === 'excess_exit_quantity' ? 'CẦN ĐỐI CHIẾU KHỐI LƯỢNG' :
      row.reason === 'no_archived_exit' ? 'CHƯA GHI NHẬN ĐÓNG' : winOrLoss(row);
    // Preserve every result state for inspection and assistive technology,
    // even though the compact journal no longer displays a Result column.
    tr.title = 'Trạng thái: ' + status;
    tr.setAttribute('aria-label', comboDisplayName(row.combo) + ' · ' + tr.title);
    const columns = [
      [dateParts(row.entry_ms || row.exit_ms)?.time || '—', ''],
      [row.symbol === 'BTC-USDT' ? 'BTC' : 'ETH', 'coin-' + row.symbol.split('-')[0].toLowerCase()],
      [comboDisplayName(row.combo), ''],
      [side, side === 'Long' ? 'positive' : side === 'Short' ? 'negative' : ''],
      [displayRoi(row.recorded_roi_pct, ['bingx_db_roi_estimate', 'bingx_db_merged_allocation_estimate'].includes(row.source)), classFor(row.recorded_roi_pct)],
      [valid(row.pnl) ? (row.status === 'estimated_closed' ? '≈ ' : '') + money(row.pnl) : '—', classFor(row.pnl)]
    ];
    for (const [value,cl] of columns) tr.append($text('td', cl, value));
    if (row.shared_position && valid(row.entry_qty) && valid(row.matched_exit_qty)) {
      const detail = (row.status === 'estimated_closed' ? 'PnL/ROI phân bổ ước tính, không phải kết quả từng Combo từ BingX. ' : '') + 'Entry: ' + qtyText(row.entry_qty) +
        ' · Exit liên kết: ' + qtyText(row.matched_exit_qty) +
        ' · Chênh lệch: ' + (mismatch > 0 ? '+' : '') + qtyText(mismatch) +
        (row.status === 'estimated_closed' ? ' · Bù trừ theo khối lượng cân bằng.' : ' · Chưa đủ bằng chứng phân bổ PnL cho Combo.');
      tr.cells[4].title = 'Trạng thái: ' + status + '. ' + detail;
      tr.cells[4].setAttribute('aria-label', tr.cells[4].textContent + '. ' + tr.cells[4].title);
    }
    if (valid(row.exit_ms) && valid(row.entry_ms)) {
      const exit = dateParts(row.exit_ms);
      if (exit) tr.cells[0].title = 'Mở: ' + dateParts(row.entry_ms).date + ' ' + dateParts(row.entry_ms).time +
        ' · Đóng: ' + exit.date + ' ' + exit.time;
    }
    body.append(tr);
  }
}
function chooseLatestDate() {
  const current = todayKey();
  if (selectedDay && selectedDay >= firstMonth + '-01' && selectedDay <= current) return selectedDay;
  const dates = history.map(tradeDate).filter(x=>x && x<=current).sort();
  return dates.length ? dates[dates.length - 1] : current;
}
function setTabs() {
  for (const key of ['BTC','ETH']) {
    const btn = $('tab-' + key.toLowerCase());
    const active = symbol === key + '-USDT';
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', String(active));
  }
  setText('active-symbol', symbol.split('-')[0]);
}
async function loadSymbol() {
  const token = ++requestId;
  setTabs();
  setText('sync','Đang đọc dữ liệu BTC và ETH…');
  $('status-dot').classList.add('status-muted');
  try {
    const response = await fetch('/api/dashboard?days=all', {
      cache:'no-store', credentials:'same-origin'
    });
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const data = await response.json();
    if (token !== requestId) return;
    history = (data.theory?.history || []).filter(row =>
      (row.symbol === 'BTC-USDT' || row.symbol === 'ETH-USDT') &&
      valid(row.entry_ms || row.exit_ms));
    comboRows = data.theory?.combos || [];
    monthlyEmptyMessage = 'Chưa có lệnh đóng đủ dữ liệu PnL.';
    renderPerformance();
    const months = history.map(tradeDate).filter(Boolean).sort();
    if (months.length) firstMonth = months[0].slice(0, 7);
    selectedDay = chooseLatestDate();
    monthKey = selectedDay.slice(0, 7);
    renderCalendar();
    renderDay();
    const sync = data.last_sync?.time ? dateParts(Date.parse(data.last_sync.time)) : null;
    const synced = data.last_sync?.status === 'success' && sync &&
      Date.now() - Date.parse(data.last_sync.time) < 2.5 * 3600000;
    $('status-dot').classList.toggle('status-muted', !synced);
    setText('sync', 'Dữ liệu từ 01/10/2026');
    setText('updated', 'Xem lúc ' + (dateParts(Date.now())?.time || '—'));
  } catch (error) {
    if (token !== requestId) return;
    history = [];
    comboRows = [];
    monthlyEmptyMessage = 'Không đọc được dữ liệu.';
    renderPerformance();
    emptyRow('combo-list', 7, 'Không đọc được dữ liệu.');
    emptyRow('history-list', 6, 'Không đọc được dữ liệu.');
    setText('combo-count', '—'); setText('history-count','—');
    setText('sync', 'Lỗi kết nối dashboard · ' + error.message);
  }
}
for (const name of ['BTC','ETH']) {
  $('tab-' + name.toLowerCase()).addEventListener('click', () => {
    if (symbol === name + '-USDT') return;
    symbol = name + '-USDT';
    setTabs();
    renderPerformance();
  });
}
$('prev-month').addEventListener('click', () => {
  if (monthKey > firstMonth) { monthKey = monthShift(monthKey,-1); renderCalendar(); }
});
$('next-month').addEventListener('click', () => {
  if (monthKey < todayKey().slice(0,7)) { monthKey = monthShift(monthKey,1); renderCalendar(); }
});
loadSymbol();
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
