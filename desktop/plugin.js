import { host, useValue, useGatewayActivationEpoch, gatewayActivationEpoch, ROUTES_AREA, SIDEBAR_NAV_AREA } from '@hermes/plugin-sdk';
import { createElement as h, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { jsx } from 'react/jsx-runtime';

const rootClass = 'pa-page h-full overflow-y-auto';
const pageStyles = h('style', null, `.pa-page {
  --pa-bg: var(--ui-bg-editor, var(--background-base, #faf9f7));
  --pa-surface: var(--ui-bg-card, var(--color-card, #fff));
  --pa-ink: var(--ui-text-primary, var(--color-card-foreground, #18181b));
  --pa-muted: var(--ui-text-secondary, color-mix(in srgb, var(--pa-ink) 68%, var(--pa-bg)));
  --pa-line: var(--portal-stroke-hairline, var(--ui-stroke-secondary, color-mix(in srgb, var(--pa-ink) 9%, transparent)));
  --pa-control-line: color-mix(in srgb, var(--pa-ink) 20%, transparent);
  --pa-soft: color-mix(in srgb, var(--pa-ink) 5%, transparent);
  --pa-action: var(--pa-ink);
  --pa-action-text: var(--pa-surface);
  --pa-green: #779783;
  --pa-gold: #b29870;
  --pa-blue: #7e94ab;
  --pa-purple: #94869e;
  --pa-red: #b0827d;
  --pa-cyan: #78a0a4;
  --pa-accent: #697f95;
  box-sizing: border-box;
  min-width: 0;
  min-height: 100%;
  background: var(--pa-bg);
  color: var(--pa-ink);
  font: inherit;
  font-size: 14px;
  line-height: 1.55;
  overflow-wrap: anywhere;
  container-type: inline-size;
}
/* Both hosts supply their own light/dark ink. Keep solid actions monochrome. */
@supports (color: oklch(from white l 0 0)) {
  .pa-page { --pa-action: oklch(from var(--pa-ink) clamp(.21, l, .94) 0 0); }
  .pa-page-web {
    --pa-bg: oklch(from var(--background-base, #faf9f7) clamp(.16, l, .982) .003 80);
    --pa-surface: oklch(from var(--pa-bg) calc(l + .04) 0 0);
    --pa-ink: oklch(from var(--color-card-foreground, var(--midground, #18181b)) l 0 0);
  }
}
.pa-page *, .pa-page *::before, .pa-page *::after { box-sizing: border-box; }
.pa-page .pa-content {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-content: start;
  gap: 28px;
  max-width: 1296px;
  margin-inline: auto;
  padding: 32px 40px;
}
.pa-page :is(h1,h2,h3,p,pre) { margin: 0; }
.pa-page :is(h2,h3,strong,b,summary) { font-weight: 500; }
.pa-page h1 { font-size: 32px; line-height: 1.18; font-weight: 300; letter-spacing: -.02em; }
.pa-page h2 { font-size: 17px; line-height: 1.4; }
.pa-page h3 { margin-top: 12px; font-size: 14px; }
.pa-page small, .pa-page .pa-field { color: var(--pa-muted); font-size: 12px; }
.pa-page .pa-header p { color: var(--pa-muted); margin-top: 8px; }
.pa-page :is(.pa-stack,.pa-overview,.pa-card,.pa-row,.pa-field,.pa-form,.pa-metric,.pa-stat,.pa-intro,.pa-route,.pa-setup-form) {
  display: grid; align-content: start; min-width: 0; gap: 6px;
}
.pa-page .pa-overview { gap: 28px; }
.pa-page :is(.pa-card,.pa-stat) { background: var(--pa-surface); border: 1px solid var(--pa-line); border-radius: 10px; padding: 20px; }
.pa-page .pa-card { gap: 14px; }
.pa-page :is(.pa-heading,.pa-actions,.pa-tools,.pa-segments,.pa-legend,.pa-detail,.pa-source,.pa-tabbar,.pa-nav) {
  display: flex; align-items: center; flex-wrap: wrap; gap: 8px;
}
.pa-page :is(.pa-heading,.pa-tabbar) { justify-content: space-between; }
.pa-page .pa-tabbar { border-bottom: 1px solid var(--pa-line); gap: 4px 16px; }
.pa-page .pa-nav { flex-wrap: nowrap; gap: 18px; max-width: 100%; overflow-x: auto; }
.pa-page button, .pa-page input:not([type=checkbox]), .pa-page select, .pa-page textarea {
  min-width: 0; max-width: 100%; border-radius: 5px; color: var(--pa-ink); font: inherit; font-size: 13px;
}
.pa-page :is(input:not([type=checkbox]),select,textarea) {
  width: 100%; min-height: 34px; padding: 6px 9px; background: var(--pa-surface); border: 1px solid var(--pa-control-line);
}
.pa-page textarea { resize: vertical; }
.pa-page button { border: 1px solid transparent; padding: 5px 9px; background: transparent; line-height: 1.45; }
.pa-page button, .pa-page summary, .pa-page :is(.pa-switch,.pa-toggle) { cursor: pointer; }
.pa-page button:enabled:hover, .pa-page button[aria-pressed=true] { background: var(--pa-soft); }
.pa-page .pa-tools { gap: 3px; padding-block: 4px; }
.pa-page .pa-primary { background: var(--pa-action); color: var(--pa-action-text); padding: 6px 13px; font-weight: 500; }
.pa-page .pa-primary:enabled:hover { background: color-mix(in srgb, var(--pa-action) 88%, var(--pa-bg)); }
.pa-page button:disabled { opacity: .45; cursor: default; }
.pa-page :focus-visible { outline: 2px solid var(--pa-action); outline-offset: 2px; }
.pa-page .pa-nav button {
  flex: none; display: inline-flex; align-items: baseline; gap: 5px; min-height: 44px; padding: 11px 0;
  border: 0; border-bottom: 2px solid transparent; border-radius: 0; color: var(--pa-muted); white-space: nowrap;
}
.pa-page .pa-nav button:enabled:hover { background: transparent; color: var(--pa-ink); }
.pa-page .pa-nav button[aria-current=page] { color: var(--pa-ink); border-bottom-color: var(--pa-action); font-weight: 500; }
.pa-page .pa-nav button:focus-visible { outline-offset: -2px; }
.pa-page .pa-count { font-size: 11px; color: var(--pa-muted); font-variant-numeric: tabular-nums; }
.pa-page .pa-badge { display: inline-flex; align-items: center; gap: 5px; padding: 2px 6px; border-radius: 4px; background: var(--pa-soft); color: var(--pa-muted); font-size: 11px; }
.pa-page .good { --pa-tone: var(--pa-green); }
.pa-page .warn { --pa-tone: var(--pa-gold); }
.pa-page .pa-badge:is(.good,.warn) { background: color-mix(in srgb, var(--pa-tone) 11%, transparent); }
.pa-page .pa-status, .pa-page .pa-badge:is(.good,.warn) { display: inline-flex; align-items: center; gap: 6px; }
.pa-page .pa-status::before, .pa-page .pa-badge:is(.good,.warn)::before {
  content: ''; width: 6px; height: 6px; border-radius: 50%; background: var(--pa-tone);
}
.pa-page .pa-summary { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
.pa-page .pa-stat { gap: 4px; }
.pa-page .pa-stat strong { font-size: 22px; line-height: 1.4; margin: 2px 0; letter-spacing: -.025em; }
.pa-page :is(.pa-stat,.pa-pool,.pa-axis,.pa-metric) { font-variant-numeric: tabular-nums; }
.pa-page .pa-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(168px, 100%), 1fr)); gap: 12px 16px; }
.pa-page .pa-pressure { display: grid; align-items: start; grid-template-columns: minmax(0, 1.8fr) minmax(0, 1fr); gap: 16px; }
.pa-page .pa-chart { display: grid; gap: 10px; }
.pa-page .pa-plot { display: flex; height: clamp(140px, 18cqw, 224px); gap: 8px; }
.pa-page .pa-y-axis { display: flex; width: 28px; flex: none; flex-direction: column; justify-content: space-between; text-align: right; }
.pa-page .pa-plot > svg { width: 100%; min-width: 0; height: 100%; overflow: hidden; cursor: crosshair; }
.pa-page .pa-plot :is(line,path) { vector-effect: non-scaling-stroke; }
.pa-page .pa-axis { display: flex; margin-left: 36px; justify-content: space-between; gap: 6px; }
.pa-page :is(.pa-legend,.pa-detail) { font-size: 12px; color: var(--pa-muted); }
.pa-page .pa-legend span { display: inline-flex; align-items: center; gap: 5px; }
.pa-page .pa-legend i { width: 12px; height: 2px; }
.pa-page .pa-pool { display: grid; gap: 5px; }
.pa-page .pa-pool b { margin-left: auto; }
.pa-page .pa-bar { display: flex; height: 4px; overflow: hidden; background: var(--pa-soft); border-radius: 3px; }
.pa-page .pa-bar i { background: var(--pa-green); }
.pa-page .pa-bar i + i { background: var(--pa-gold); }
.pa-page .pa-controls { min-width: 0; margin: 0; padding: 0; border: 0; }
.pa-page .pa-compose { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr) auto; align-items: end; gap: 10px; }
.pa-page .pa-actions.pa-form { display: flex; align-items: end; }
.pa-page .pa-actions.pa-form .pa-field { flex: 1 1 160px; }
.pa-page :is(.pa-row,.pa-source,.pa-disclosure) { padding-top: 12px; border-top: 1px solid var(--pa-line); }
.pa-page .pa-row { gap: 4px; }
.pa-page .pa-row .pa-actions button { padding: 3px 7px; }
.pa-page .pa-title-button { padding: 0; text-align: start; font-weight: 500; }
.pa-page .pa-disclosure > summary { width: fit-content; }
.pa-page .pa-disclosure[open] > summary { margin-bottom: 14px; }
.pa-page .pa-toggle { display: inline-flex; align-items: center; gap: 8px; }
.pa-page input[type=checkbox] { accent-color: var(--pa-action); }
.pa-page .pa-setup { grid-template-columns: minmax(0, .9fr) minmax(0, 1.25fr); gap: 36px; padding: 28px; }
.pa-page .pa-setup h2 { font-size: 22px; letter-spacing: -.02em; }
.pa-page .pa-intro { gap: 10px; }
.pa-page .pa-intro p { max-width: 32em; color: var(--pa-muted); }
.pa-page .pa-route { margin-top: 12px; padding-top: 14px; border-top: 1px solid var(--pa-line); }
.pa-page .pa-route strong { font: 14px/1.6 ui-monospace, monospace; }
.pa-page .pa-setup-form { gap: 12px; }
.pa-page .pa-switch { min-height: 28px; display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.pa-page .pa-switch input {
  appearance: none; display: inline-grid; flex: none; align-items: center; width: 30px; height: 18px;
  margin: 0; padding: 2px; border: 1px solid var(--pa-control-line); border-radius: 12px; background: var(--pa-soft); cursor: pointer;
}
.pa-page .pa-switch input::before { content: ''; width: 12px; height: 12px; border-radius: 50%; background: var(--pa-muted); }
.pa-page .pa-switch input:checked { background: var(--pa-action); border-color: transparent; }
.pa-page .pa-switch input:checked::before { transform: translateX(12px); background: var(--pa-action-text); }
.pa-page .pa-setup-footer { border-top: 1px solid var(--pa-line); padding-top: 16px; }
.pa-page :is(.pa-prose,pre,.pa-note) { white-space: pre-wrap; overflow-wrap: anywhere; }
.pa-page :is(.pa-note,pre) { max-height: 24rem; overflow: auto; font: 12px/1.7 ui-monospace, monospace; }
.pa-page .pa-note > div { padding-inline-start: 8px; border-inline-start: 2px solid var(--mark, transparent); }
.pa-page .pa-note-finding { --mark: var(--pa-green); }
.pa-page .pa-note-failed { --mark: var(--pa-red); }
.pa-page .pa-note-excluded { --mark: var(--pa-muted); }
.pa-page .pa-note-blocker { --mark: var(--pa-gold); }
.pa-page .pa-note-next { --mark: var(--pa-blue); }
.pa-page .pa-empty { color: var(--pa-muted); padding: 12px 0; }
.pa-page :is(.pa-error,.pa-notice) { display: flex; gap: 9px; align-items: center; font-size: 13px; }
.pa-page :is(.pa-error,.pa-notice)::before { content: ''; flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--pa-red); }
.pa-page .pa-notice::before { background: var(--pa-green); }
.pa-page .pa-table-scroll { overflow: auto; max-height: 24rem; }
.pa-page .pa-tracks { display: grid; gap: 12px; }
.pa-page .pa-track-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(220px, 100%), 1fr)); gap: 10px; }
.pa-page .pa-track-list > button {
  display: grid; align-content: start; gap: 4px; text-align: left; padding: 12px 14px;
  background: var(--pa-surface); border: 1px solid var(--pa-line); border-radius: 10px;
}
.pa-page .pa-track-list > button[aria-pressed=true] { border-color: var(--pa-action); background: var(--pa-soft); }
.pa-page table { border-collapse: collapse; width: 100%; font-size: 13px; }
.pa-page th, .pa-page td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--pa-line); }
@container (max-width: 820px) {
  .pa-page .pa-content { padding: 28px 24px; }
  .pa-page .pa-pressure { grid-template-columns: 1fr; }
  .pa-page .pa-summary { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .pa-page .pa-tabbar { flex-direction: column-reverse; align-items: stretch; }
  .pa-page .pa-tools { justify-content: end; }
}
@container (max-width: 620px) {
  .pa-page .pa-content { padding: 24px 16px; gap: 20px; }
  .pa-page .pa-setup { grid-template-columns: 1fr; gap: 24px; }
  .pa-page :is(.pa-card,.pa-stat) { padding: 16px; }
  .pa-page .pa-compose { grid-template-columns: 1fr; }
}
@container (max-width: 360px) {
  .pa-page .pa-summary { grid-template-columns: 1fr; }
}
@media (forced-colors: active) {
  .pa-page .pa-switch input { appearance: auto; width: 18px; }
  .pa-page .pa-switch input::before { display: none; }
}`);

// This view is shipped in both entry files because each host loads one script.
const count = value => Number(value).toLocaleString('zh-CN', { maximumFractionDigits: 1 });
const stamp = value => value == null ? '—' : new Date(value * 1000).toLocaleString('zh-CN', { hour12: false });
const shortTime = value => value == null ? '—' : new Date(value * 1000).toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' });
const tags = value => [...new Set(value.split(/[,，]/).map(s => s.trim()).filter(Boolean))];
const clamp = n => Math.max(0, Math.min(100, n));
const area = (cls, ...children) => h('div', { className: cls }, ...children);
const muted = text => h('small', null, text);
const badge = (text, tone = '') => h('span', { className: 'pa-badge ' + tone }, text);
const field = (label, control) => h('label', { className: 'pa-field' }, h('span', null, label), control);
const button = (label, action, props = {}) => h('button', { type: 'button', onClick: action, ...props }, label);
const submit = label => h('button', { type: 'submit', className: 'pa-primary' }, label);
const empty = text => h('p', { className: 'pa-empty' }, text);
const section = (title, right, ...children) => h('section', { className: 'pa-card' },
  area('pa-heading', h('h2', null, title), right), ...children);
const metric = (label, value) => area('pa-metric', muted(label), h('strong', null, value));
const reasonText = {
  refractory_cooldown: '等待不应期结束', pressure: '压力触发', heartbeat: '周期心跳', manual_debug: '手动调试触发',
  timer: '预约触发', deadline: '事项截止', period_report: '周期汇报', running: '已有运行正在执行', paused: '调度已暂停',
  track_paused: '本轨已暂停', quiet_hours: '勿扰时段', idle: '当前空闲'
};
const originBadge = origin => origin && badge('来源 · ' + (typeof origin === 'string' ? origin : JSON.stringify(origin)));

// Electron wraps REST failures in an IPC message. Web usually supplies the detail directly.
function errorText(error) {
  const message = (error?.message || String(error)).replace(/^Error invoking remote method '[^']+':\s*/, '')
    .replace(/^Error:\s*/, '').replace(/^\d{3}:\s*/, '').trim();
  if (!message.startsWith('{')) return message;
  try {
    const { detail } = JSON.parse(message);
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) return detail.map(issue => issue.msg).join('；');
  } catch {
    // A non-JSON response can still carry a useful message.
  }
  return message;
}

function useRead(request, path, interval = 0) {
  const [snapshot, setSnapshot] = useState({ data: null, error: '', received: 0 });
  const sequence = useRef(0);
  const loading = useRef(false);
  const reload = useCallback(async () => {
    const id = ++sequence.current;
    loading.current = true;
    try {
      const data = await request(path);
      if (sequence.current === id) setSnapshot({ request, data, error: '', received: Date.now() });
    } catch (e) {
      if (sequence.current === id) setSnapshot(prev => ({ ...prev, error: errorText(e), failedRequest: request }));
    } finally {
      if (sequence.current === id) loading.current = false;
    }
  }, [request, path]);
  useEffect(() => {
    reload();
    const timer = interval && setInterval(() => { if (!loading.current) reload(); }, interval);
    return () => {
      clearInterval(timer);
      sequence.current++;
    };
  }, [reload, interval]);
  return { ...snapshot, error: snapshot.failedRequest === request ? snapshot.error : '', reload };
}

function ReadError({ error, retry, label }) {
  return h('div', { className: 'pa-error', 'aria-label': label }, h('span', { role: 'alert' }, error), button('重试', retry));
}

function Countdown({ at, now, received }) {
  const [clock, setClock] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setClock(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  if (at == null) return '暂无预估';
  const left = Math.ceil(at - now - Math.max(0, clock - received) / 1000);
  if (left <= 0) return '等待心跳评估';
  return [Math.floor(left / 3600), Math.floor(left % 3600 / 60), left % 60].map(n => String(n).padStart(2, '0')).join(':');
}

function Navigation({ data, workspace, setWorkspace, mutate, busy, refresh, track }) {
  const { runtime } = data;
  const action = (label, verb, props = {}) => button(label,
    () => mutate('/control', 'POST', { action: verb }, label + '指令已提交'), { disabled: busy, ...props });
  const itemCount = new Set([...data.active, ...data.waiting, ...data.responsibilities, ...(data.closed || [])].map(item => item.id)).size;
  const counts = { ideas: data.ideas.length, items: itemCount, findings: data.findings?.length, records: data.recent_events.length };
  return area('pa-tabbar',
    h('nav', { className: 'pa-nav', 'aria-label': '主动调度工作台' }, ...workspaces.map(([id, label]) =>
      (id !== 'findings' || data.findings) &&
      h('button', { type: 'button', key: id, 'aria-current': workspace === id ? 'page' : undefined,
        onClick: () => setWorkspace(id) }, label, counts[id] != null && h('span', { className: 'pa-count' }, counts[id])))),
    area('pa-tools', track && muted('全局'), action(runtime.paused ? '恢复' : '暂停', runtime.paused ? 'resume' : 'pause'),
      action('立即评估', 'tick', { className: track ? '' : 'pa-primary' }),
      !track && action('调试触发一次', 'wake_now', {
        disabled: busy || runtime.paused || !!runtime.running_run_id,
        title: '调试用：跳过不应期与压力阈值，立即强制触发一次前台主动研究'
      }),
      button('刷新', refresh, { disabled: busy }),
      action('停止当前运行', 'stop', { disabled: busy || !runtime.running_run_id })));
}

function Overview({ data, received, request, revision, track }) {
  const { runtime, budget, schedule, delivery } = data;
  const paused = runtime.paused || runtime.track_paused || track?.paused || track?.enabled === false;
  const status = paused ? '已暂停' : runtime.running_run_id ? '执行中' :
    runtime.gateway_loop_active ? '待评估' : '等待心跳';
  const pending = delivery.queue?.pending || 0;
  const uncertain = (delivery.queue?.uncertain || 0) + (delivery.queue?.sending || 0);
  const queueParts = [];
  if (pending > 0) queueParts.push('待发队列 ' + pending + ' 条');
  if (uncertain > 0) queueParts.push('待确认 ' + uncertain + ' 条');
  if (delivery.next_quota_release_at != null) queueParts.push('下次释放 ' + shortTime(delivery.next_quota_release_at));
  else if (pending > 0 && delivery.next_spacing_at != null) queueParts.push('间隔至 ' + shortTime(delivery.next_spacing_at));
  return area('pa-overview',
    area('pa-summary',
      area('pa-stat', muted('预计下次运行'), h('strong', null,
        h(Countdown, { at: schedule.estimated_next_run_at, now: runtime.now, received })),
        muted(stamp(schedule.estimated_next_run_at)), muted(reasonText[schedule.estimated_next_reason] || schedule.estimated_next_reason)),
      area('pa-stat', muted('预算配速'), h('strong', null, '×' + Number(budget.pacing.toFixed(3))),
        muted(count(budget.spent) + ' / ' + count(budget.cycle_tokens) + ' Token'),
        area('pa-bar', h('i', { style: { width: clamp(100 * budget.spent / (budget.cycle_tokens || 1)) + '%' } }))),
      area('pa-stat', muted('推送状态'), h('strong', null, track ? deliveryLabel(track.policy) : delivery.dry_run ? '观察模式' : '真实推送'),
        muted(track && track.id !== 'general' ? (delivery.can_send ? '允许发送' : '暂不可发送') : delivery.delivery_target || '尚未绑定目标'),
        muted('最近 24 小时 · ' + delivery.sent_last_24h + ' / ' + delivery.max_messages + ' 条'),
        queueParts.length > 0 && muted(queueParts.join(' · '))),
      area('pa-stat', muted('运行状态'), h('strong', { className: 'pa-status ' + (paused || !runtime.gateway_loop_active ? 'warn' : 'good') }, status),
        muted(runtime.gateway_loop_active ? 'Gateway 心跳活跃' : 'Gateway 心跳未活跃'),
        muted(paused ? runtime.paused ? '全局已暂停' : '本轨已暂停' : runtime.quiet_active ? '当前为勿扰时段' : '当前可调度'),
        runtime.running_run_id && muted(runtime.running_run_id))),
    h(Pressure, { data, request, revision }),
    section('调度时间表', null, area('pa-grid', metric('下次心跳', stamp(schedule.next_heartbeat_at)),
      metric('不应期解除', stamp(schedule.refractory_until)), metric('最近预约', stamp(schedule.next_timer_at)),
      metric('下次周期汇报', stamp(schedule.next_report_at))),
      muted('单轮上限 ' + count(budget.run_tokens) + ' Token · 内务保底 ' + count(budget.reserve_tokens) +
        ' Token · 保底剩余 ' + count(budget.reserved_for_housekeeping) + ' Token')));
}

const lineColors = ['--pa-accent', '--pa-green', '--pa-gold', '--pa-blue', '--pa-purple', '--pa-red', '--pa-cyan'];
const color = index => 'var(' + lineColors[index % lineColors.length] + ')';
const nearest = (rows, at) => {
  let lo = 0, hi = rows.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (rows[mid].at < at) lo = mid + 1;
    else hi = mid;
  }
  return lo > 0 && at - rows[lo - 1].at < rows[lo].at - at ? lo - 1 : lo;
};

function Chart({ history, hours, now }) {
  const { series, labels } = history;
  const [hover, setHover] = useState(null);
  const geometry = useMemo(() => {
    if (!series.length) return null;
    const end = Math.max(now, series[series.length - 1].at);
    const start = end - hours * 3600;
    const x = at => 1000 * (at - start) / (end - start);
    const members = new Map();
    // Gaps mean the member left the pool. Start a new subpath on re-entry.
    series.forEach((point, index) => {
      for (const [key, member] of Object.entries(point.members)) {
        if (!members.has(key)) members.set(key, { key, parts: [], last: -2 });
        const line = members.get(key);
        const xy = x(point.at).toFixed(2) + ' ' + (104 - clamp(member.total)).toFixed(2);
        if (line.last !== index - 1) line.parts.push('M' + xy);
        line.parts.push('L' + xy);
        line.last = index;
      }
    });
    return { start, end, x, lines: [...members.values()].map(line => ({ key: line.key, d: line.parts.join(' ') })) };
  }, [series, hours, now]);
  if (!geometry) return empty('此时段尚无压力采样。');
  const { start, end, x, lines } = geometry;
  const selected = hover == null ? null : series[Math.min(hover, series.length - 1)];
  const pointer = event => {
    const rect = event.currentTarget.getBoundingClientRect();
    setHover(nearest(series, start + (end - start) * (event.clientX - rect.left) / rect.width));
  };
  const keyboard = event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    let index = (hover ?? series.length - 1) + (event.key === 'ArrowLeft' ? -1 : 1);
    if (event.key === 'Home') index = 0;
    if (event.key === 'End') index = series.length - 1;
    setHover(Math.max(0, Math.min(series.length - 1, index)));
  };
  return area('pa-chart',
    area('pa-plot', area('pa-y-axis', muted('100'), muted('50'), muted('0')),
      h('svg', { viewBox: '0 0 1000 108', preserveAspectRatio: 'none', tabIndex: 0, role: 'img',
        'aria-label': '成员压力曲线，左右方向键查看时间点', onPointerMove: pointer, onPointerDown: pointer,
        onPointerLeave: () => setHover(null), onKeyDown: keyboard, onBlur: () => setHover(null) },
        ...[100, 50, 0].map(n => h('line', { key: n, x1: 0, x2: 1000, y1: 104 - n, y2: 104 - n,
          stroke: n === 100 ? 'var(--pa-gold)' : 'var(--pa-line)', strokeDasharray: n === 50 ? '5 4' : undefined })),
        ...lines.map(({ key, d }, i) => h('path', { key: 'member-' + key, d, fill: 'none', stroke: color(i), strokeWidth: 2, strokeLinecap: 'round' })),
        ...series.filter(point => point.wake).map((point, i) => h('circle', { key: 'wake-' + i, cx: x(point.at), cy: 104 - clamp(point.max_pressure),
          r: 0.2, strokeWidth: 5, vectorEffect: 'non-scaling-stroke', fill: 'var(--pa-gold)', stroke: 'var(--pa-gold)' },
          h('title', null, '真实唤醒 · ' + stamp(point.at)))),
        selected && h('line', { x1: x(selected.at), x2: x(selected.at), y1: 0, y2: 108, stroke: 'var(--pa-muted)' }))),
    area('pa-axis', muted(stamp(start)), muted(stamp(end))),
    area('pa-legend', ...lines.map(({ key }, i) => h('span', { key }, h('i', { style: { background: color(i) } }), labels[key] || key)),
      muted('50 软阈值 · 100 必醒线 · 圆点为实际唤醒')),
    selected && area('pa-detail', h('strong', null, stamp(selected.at)), selected.wake && badge('真实唤醒', 'warn'),
      ...Object.entries(selected.members).map(([key, m]) => h('span', { key }, (labels[key] || key) + ' ' + count(m.total)))));
}

function History({ request, hours, revision, now }) {
  const result = useRead(request, '/pressure-history?hours=' + hours, 60000);
  const previous = useRef(revision);
  useEffect(() => {
    if (previous.current !== revision) result.reload();
    previous.current = revision;
  }, [revision, result.reload]);
  return area('', result.error && h(ReadError, { label: '压力历史读取失败', error: result.error, retry: result.reload }),
    result.data ? h(Chart, { history: result.data, hours, now }) : !result.error && empty('正在读取压力采样…'));
}

const motiveHints = {
  curiosity: '向外 · 看世界与 RSS',
  reflection: '向内 · 跨笔记与灵感碰撞',
  anticipation: '对事 · 结合对话提前避坑备料',
  care: '对人 · 分享有趣发现与自然交流',
};

function Pressure({ data, request, revision }) {
  const [hours, setHours] = useState(48);
  const ranges = area('pa-segments', ...[12, 24, 48, 168].map(n =>
    button(n === 168 ? '7d' : n + 'h', () => setHours(n), { key: n, 'aria-pressed': n === hours })));
  const members = Object.entries(data.pressure);
  return area('pa-pressure',
    section('压力曲线', ranges, h(History, { key: hours, request, hours, revision, now: data.runtime.now })),
    section('实时蓄水池', muted('Tonic + Phasic'), ...members.map(([key, m]) =>
      h('div', { className: 'pa-pool', key },
        area('pa-heading', h('strong', null, m.label), m.kind === 'responsibility' && badge('用户责任', 'warn'), h('b', null, count(m.total))),
        motiveHints[key] && muted(motiveHints[key]),
        area('pa-bar', h('i', { style: { width: clamp(m.tonic) + '%' } }),
          h('i', { style: { width: Math.min(100 - clamp(m.tonic), clamp(m.phasic)) + '%' } })),
        muted('Tonic ' + count(m.tonic) + ' · Phasic ' + count(m.phasic) + ' · 退避 ×' + Number(m.backoff.toFixed(3))))),
      !members.length && empty('暂无活跃成员。')));
}

function IdeaForm({ idea, mutate, close }) {
  async function save(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    const body = { text: values.get('text').trim(), tags: tags(values.get('tags')) };
    if (!body.text) { form.elements.text.focus(); return; }
    if (await mutate(idea ? '/ideas/' + idea.id : '/ideas', idea ? 'PATCH' : 'POST', body, '灵感已保存')) {
      if (close) close();
      else form.reset();
    }
  }
  return h('form', { onSubmit: save, className: 'pa-compose' },
    field('灵感正文', idea ? h('textarea', { name: 'text', rows: 2, required: true, defaultValue: idea.text }) :
      h('input', { name: 'text', required: true, placeholder: '记下一条灵感…' })),
    field('标签', h('input', { name: 'tags', placeholder: '可选，逗号分隔', defaultValue: (idea?.tags || []).join(', ') })),
    area('pa-actions', submit(idea ? '保存编辑' : '新增灵感'), close && button('放弃编辑', close)));
}

function Ideas({ data, mutate }) {
  const [editing, setEditing] = useState(null);
  return section('灵感看板', badge(data.ideas.length + ' / ' + data.idea_limit),
    h(IdeaForm, { mutate }),
    ...data.ideas.map(idea => {
      const path = '/ideas/' + idea.id;
      const promote = responsibility => mutate(path + '/promote', 'POST',
        { is_user_responsibility: responsibility, keywords: [], rss_sources: [] }, '灵感已晋升为事项');
      const cooling = idea.cooldown_until != null && idea.cooldown_until > data.runtime.now;
      return h('article', { key: idea.id, className: 'pa-row' },
        editing === idea.id ? h(IdeaForm, { idea, mutate, close: () => setEditing(null) }) :
          area('pa-stack', h('strong', { className: 'pa-prose' }, idea.text),
            area('pa-actions', originBadge(idea.origin), ...idea.tags.map(t => h('span', { key: t, className: 'pa-badge' }, t)),
              muted(cooling ? '24h 冷却至 ' + stamp(idea.cooldown_until) : '可召回')),
            muted('创建 ' + stamp(idea.created_at) + ' · 上次召回 ' + stamp(idea.last_recalled)),
            area('pa-actions', button('编辑', () => setEditing(idea.id)), button('晋升探索', () => promote(false)),
              button('晋升用户责任', () => promote(true)), button('删除', () => mutate(path, 'DELETE', undefined, '灵感已删除')))));
    }), !data.ideas.length && empty('尚无灵感，可在上方记录第一条。'));
}

function ItemForm({ mutate }) {
  async function save(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    const title = values.get('title').trim();
    if (!title) { form.elements.title.focus(); return; }
    const deadline = values.get('deadline');
    const body = { title, is_user_responsibility: values.has('responsibility'),
      deadline: deadline ? new Date(deadline).getTime() / 1000 : null,
      keywords: tags(values.get('keywords')), tags: tags(values.get('tags')), rss_sources: tags(values.get('sources')) };
    if (await mutate('/items', 'POST', body, '事项已创建')) form.reset();
  }
  return h('details', { className: 'pa-disclosure' }, h('summary', null, '＋ 新建事项'),
    h('form', { onSubmit: save, className: 'pa-form' },
      field('事项标题', h('input', { name: 'title', required: true })),
      area('pa-grid', field('截止时间（本地时间，可选）', h('input', { name: 'deadline', type: 'datetime-local' })),
        ...[['keywords', '关键词'], ['tags', '标签'], ['sources', '绑定 RSS 源 ID']].map(([name, label]) =>
          h('label', { key: name, className: 'pa-field' }, label + '（逗号分隔）', h('input', { name })))),
      area('pa-actions', h('label', null, h('input', { name: 'responsibility', type: 'checkbox' }), ' 用户责任'), submit('创建事项'))));
}

function Note({ id, request }) {
  const { data, error, reload } = useRead(request, '/items/' + id + '/note');
  if (error) return h(ReadError, { error, retry: reload, label: '笔记读取失败' });
  if (!data) return muted('正在读取笔记…');
  if (!data.note) return empty('此事项暂无研究记录。');
  return h('div', { className: 'pa-note' }, ...data.note.split('\n').map((line, i) => {
    const match = line.match(/^\s*-\s*\[(finding|failed|excluded|blocker|next)\]/);
    return h('div', { key: i, className: match ? 'pa-note-' + match[1] : '' }, line || '\u00a0');
  }));
}

function Items({ data, request, mutate }) {
  const closed = data.closed || [];
  const [tab, setTab] = useState(data.active.length || !closed.length ? 'active' : 'closed');
  const [open, setOpen] = useState(null);
  const tabs = [['active', '活跃槽 (' + data.active.length + '/' + data.active_limit + ')'],
    ['responsibilities', '用户责任 (' + data.responsibilities.length + ')'], ['waiting', '等待休眠 (' + data.waiting.length + ')'],
    ['closed', '已结束 (' + closed.length + ')']];
  const items = tab === 'closed' ? closed : data[tab];
  return section('事项与研究笔记', null, h(ItemForm, { mutate }),
    area('pa-segments', ...tabs.map(([key, label]) => button(label, () => setTab(key), { key, 'aria-pressed': tab === key }))),
    ...items.map(item => {
      const paused = item.attention === 'paused';
      const act = (label, action) => button(label,
        () => mutate('/items/' + item.id + '/action', 'POST', { action }, '事项已更新'));
      return h('article', { className: 'pa-row', key: item.id },
        area('pa-heading', button(item.title, () => setOpen(open === item.id ? null : item.id),
          { className: 'pa-title-button', 'aria-expanded': open === item.id, title: '查看研究笔记' }),
          area('pa-actions', originBadge(item.origin), item.is_user_responsibility && badge('用户责任', 'warn'))),
        muted('#' + item.id + ' · ' + ({ done: '已完成', abandoned: '已放弃', impossible: '无法完成', cancelled: '已取消' }[item.goal] ||
        { active: '活跃', waiting: '等待', paused: '已暂停' }[item.attention]) +
          ' · 截止 ' + stamp(item.deadline)),
        tab !== 'closed' && area('pa-actions', act(paused ? '恢复事项' : '暂停事项', paused ? 'resume_item' : 'pause_item'),
          act('标记完成', 'complete'), act('取消事项', 'cancel')),
        open === item.id && h(Note, { request, id: item.id }));
    }), !items.length && empty('此分组暂无事项。'));
}

function Findings({ data }) {
  const findings = data.findings || [];
  const kinds = { finding: '发现', failed: '失败', excluded: '已排除', blocker: '阻塞', next: '下一步', draft: '草稿' };
  return section('研究发现', badge(findings.length), ...findings.map(row =>
    h('article', { className: 'pa-row', key: row.id },
      area('pa-actions', badge(kinds[row.kind] || row.kind), originBadge(row.origin),
        row.item_id != null && muted('事项 #' + row.item_id), muted(stamp(row.created_at))),
      h('p', { className: 'pa-prose' }, row.text))), !findings.length && empty('本轨暂无研究发现。'));
}

const cronTemplate = '使用 proactive_manage 将本轮新增且允许共享的用户动态整理为 push_sync，包含 summary、topics、ideas、memory_notes 和真实的 last_user_active_at（带时区）。没有新增动态时跳过投递。用 export_since(since=上次成功保存的 cursor, ack=false) 读取全部变更，首次使用 since=0。复核事项笔记、摘要、记忆和 facts，去重后将有依据的结论写入主 Agent 记忆；成功后保存返回的 cursor 供下次使用。失败时保留旧游标重试。';
const policyFields = [
  ['timezone', '调度时区'], ['quiet_start', '勿扰开始（小时）', 0, 23], ['quiet_end', '勿扰结束（小时）', 0, 23],
  ['max_messages', '24h 消息上限', 0], ['refractory_seconds', '不应期（秒）', 1],
  ['cycle_tokens', '周期 Token 预算', 1], ['run_tokens', '单轮 Token 上限', 1], ['reserve_tokens', '内务保底 Token', 0],
  ['tick_seconds', '心跳间隔（秒）', 1]
];

const setupPolicyFields = policyFields.filter(([key]) => key !== 'tick_seconds' && key !== 'refractory_seconds');
const localPolicyFields = policyFields.filter(([key]) => !['timezone', 'quiet_start', 'quiet_end', 'tick_seconds'].includes(key));
const trackNumbers = [...localPolicyFields, ['active_limit', '活跃槽位', 1], ['idea_limit', '灵感上限', 1],
  ['max_turns', '每轮回合上限', 1], ['run_seconds', '每轮时限（秒）', 1]];
const modes = { pressure: '压力驱动', heartbeat: '周期心跳' };
const deliveryModes = { inherit: '跟随全局', disabled: '不投递', silent: '静默（不投递）', dry_run: '仅记录', live: '真实推送' };
const deliveryLabel = policy => deliveryModes[policy.delivery_mode] || policy.delivery_mode || '跟随全局';
const trackPath = track => '/tracks/' + encodeURIComponent(track.id);

function TrackForm({ track, mutate, close }) {
  const policy = { mode: 'pressure', refractory_seconds: 7200, cycle_tokens: 500000, run_tokens: 360000,
    reserve_tokens: 30000, active_limit: 5, idea_limit: 25, delivery_mode: 'disabled', max_messages: 3,
    respect_quiet_hours: true, period_report: false, max_turns: 50, run_seconds: 900, ...track?.policy };
  async function submitTrack(event) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const text = key => values.get(key).trim();
    const body = {
      display_name: text('display_name'), purpose: text('purpose'), guidance: text('guidance'), motives: tags(text('motives')),
      policy: { mode: text('mode'), delivery_mode: text('delivery_mode'),
        respect_quiet_hours: values.has('respect_quiet_hours'), period_report: values.has('period_report'),
        ...Object.fromEntries(trackNumbers.map(([key]) => [key, Number(values.get(key))])) }
    };
    if (!track) body.id = text('id');
    for (const key of ['model', 'provider']) if (text(key) || track?.[key]) body[key] = text(key) || null;
    if (await mutate(track ? trackPath(track) : '/tracks', track ? 'PATCH' : 'POST', body,
      track ? '轨道已更新' : '轨道已创建', body.id)) close();
  }
  const choice = (name, label, options) => field(label, h('select', { name, defaultValue: policy[name] },
    ...Object.entries(options).map(([value, title]) => h('option', { key: value, value }, title)),
    !options[policy[name]] && h('option', { value: policy[name] }, policy[name])));
  return h('form', { className: 'pa-card pa-form', onSubmit: submitTrack },
    h('h2', null, track ? '编辑轨道 · ' + track.id : '新建业务轨道'),
    area('pa-grid',
      !track && field('轨道 ID（创建后不可更改）', h('input', { name: 'id', placeholder: 'research', required: true })),
      field('轨道名称', h('input', { name: 'display_name', required: true, defaultValue: track?.display_name })),
      field('模型（可选）', h('input', { name: 'model', defaultValue: track?.model || '' })),
      field('提供商（可选）', h('input', { name: 'provider', defaultValue: track?.provider || '' }))),
    area('pa-grid', field('目标', h('textarea', { name: 'purpose', rows: 2, defaultValue: track?.purpose })),
      field('执行指引', h('textarea', { name: 'guidance', rows: 2, defaultValue: track?.guidance }))),
    area('pa-grid', field('动机（逗号分隔）', h('input', { name: 'motives', defaultValue: (track?.motives || ['curiosity']).join(', ') })),
      choice('mode', '调度模式', modes), choice('delivery_mode', '投递模式', deliveryModes)),
    area('pa-grid', ...trackNumbers.map(([name, label, min]) => h('label', { className: 'pa-field', key: name }, label,
      h('input', { name, type: 'number', min, required: true, defaultValue: policy[name] })))),
    area('pa-actions', ...[['respect_quiet_hours', '遵守勿扰时段'], ['period_report', '周期汇报']].map(([name, title]) =>
      h('label', { key: name, className: 'pa-toggle' }, h('input', { name, type: 'checkbox', defaultChecked: policy[name] }), title))),
    area('pa-actions', submit(track ? '保存轨道' : '创建轨道'), button('取消', close)));
}

function TrackManager({ tracks, track, trackId, runtime, select, mutate, busy, writing }) {
  const [editor, setEditor] = useState(null);
  useEffect(() => { setEditor(null); }, [trackId]);
  const paused = track?.paused || runtime?.track_paused;
  const archived = tracks.filter(t => t.deleted_at != null);
  const act = (t, action, message, next) => mutate(trackPath(t) + '/' + action, 'POST', {}, message, next);
  return area('pa-tracks',
    area('pa-heading', h('h2', null, '调度轨道'),
      button('新建轨道', () => setEditor('create'), { disabled: busy || !track })),
    area('pa-track-list', ...tracks.filter(t => t.deleted_at == null).map(t => {
      const status = t.paused ? '已暂停' : t.enabled ? '已启用' : '未启用';
      const isMaint = t.kind === 'maintenance';
      return h('button', { key: t.id, type: 'button', 'aria-pressed': trackId === t.id, disabled: writing || isMaint,
        title: isMaint ? '内置维护服务，按各业务轨道自动触发' : undefined,
        'aria-label': isMaint ? t.display_name + '（内置维护服务）' : '切换至' + t.display_name,
        onClick: () => !isMaint && select(t.id) },
        h('span', { className: 'pa-heading' }, h('strong', null, t.display_name), badge(status, t.paused || !t.enabled ? 'warn' : 'good')),
        muted([isMaint ? '维护' : '业务', modes[t.policy.mode] || t.policy.mode, deliveryLabel(t.policy)].join(' · ')),
        muted('预算 ' + count(t.budget.spent) + ' / ' + count(t.policy.cycle_tokens) + ' Token'));
    })),
    track && h('fieldset', { className: 'pa-controls pa-stack', disabled: busy },
      area('pa-heading', area('pa-actions', h('strong', null, track.display_name), muted(track.id),
        track.builtin && badge('内置'), muted('智能体 · ' + track.worker_profile)),
        area('pa-actions', button('编辑轨道', () => setEditor('edit')),
          button(paused ? '恢复本轨' : '暂停本轨', () => paused ? act(track, 'resume', '本轨已恢复') : act(track, 'pause', '本轨已暂停')),
          !track.builtin && button('归档轨道', () => act(track, 'archive', '轨道已归档', 'general')),
          button('立即唤醒', () => mutate('/control', 'POST', { action: 'wake_now' }, '已提交本轨唤醒请求'), {
            className: 'pa-primary', disabled: busy || !!paused || !track.enabled || runtime.paused || !!runtime.running_run_id
          }))),
      track.purpose && muted(track.purpose),
      editor && h(TrackForm, { key: editor, track: editor === 'edit' ? track : null, mutate, close: () => setEditor(null) })),
    archived.length > 0 && h('details', null, h('summary', null, '已归档 (' + archived.length + ')'),
      ...archived.map(t => h('div', { className: 'pa-actions', key: t.id }, t.display_name, muted(t.id),
        muted(stamp(t.deleted_at)), button('恢复归档', () => act(t, 'unarchive', '轨道已恢复', t.id), { disabled: busy || !track })))));
}

function SetupWizard({ data, mutate, writing }) {
  const { setup, delivery, policy, sources } = data;
  const [localTimezone] = useState(() => Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC');
  const [inherit, setInherit] = useState(true);
  const [dryRun, setDryRun] = useState(true);
  const defaultTarget = delivery.delivery_target || (delivery.available_targets.length === 1 ? delivery.available_targets[0] : '');
  async function apply(event) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const body = {
      inherit_default_model: inherit,
      delivery: { delivery_target: values.get('delivery_target').trim() || null, dry_run: dryRun },
      policy: Object.fromEntries(setupPolicyFields.map(([key]) =>
        [key, key === 'timezone' ? values.get(key).trim() : Number(values.get(key))])),
      sources: Object.fromEntries(Object.keys(sources).map(key => [key, values.has('source-' + key)]))
    };
    if (!inherit) {
      body.model = values.get('model').trim();
      body.provider = values.get('provider').trim() || null;
    }
    await mutate('/setup', 'POST', body, '主动调度已初始化');
  }
  return h('section', { className: 'pa-setup pa-card', 'aria-label': '初始化主动调度' },
    area('pa-intro', h('h2', null, '启用主动调度'),
      h('p', null, '将自动创建唯一专属 proactive 智能体。初始化默认继承 default 模型，并一次性复制 USER.md、MEMORY.md 与 fact_store（memory_store.db）快照。default 会话不挂载同步 Hook。'),
      area('pa-route', muted('default 的 Provider / 模型'),
        h('strong', null, [setup.default_provider || '默认 Provider', setup.default_model || '默认模型'].join(' / ')))),
    h('form', { onSubmit: apply, className: 'pa-setup-form' },
      h('label', { className: 'pa-switch' }, '继承 default 模型',
        h('input', { type: 'checkbox', checked: inherit, onChange: e => setInherit(e.target.checked) })),
      !inherit && area('pa-grid', field('Provider', h('input', { name: 'provider', placeholder: '自动选择', defaultValue: setup.default_provider || '' })),
        field('模型', h('input', { name: 'model', required: true, defaultValue: setup.default_model || '' }))),
      field('default 私聊推送目标', h('input', { name: 'delivery_target', list: 'pa-setup-targets', defaultValue: defaultTarget,
        placeholder: dryRun ? '选择或输入，观察模式下可留空' : '选择或输入私聊目标', required: !dryRun })),
      h('datalist', { id: 'pa-setup-targets' }, ...delivery.available_targets.map(t => h('option', { key: t, value: t }))),
      h('label', { className: 'pa-switch' }, '观察模式（仅记录推送）',
        h('input', { type: 'checkbox', checked: dryRun, onChange: e => setDryRun(e.target.checked) })),
      h('details', { className: 'pa-disclosure' }, h('summary', null, '高级设置 · 预算、勿扰与 RSS'),
        area('pa-grid', ...setupPolicyFields.map(([key, label, min, max]) =>
          h('label', { key, className: 'pa-field' }, label, h('input', { name: key, defaultValue: key === 'timezone' ? localTimezone : policy[key],
            type: min == null ? 'text' : 'number', min, max, required: true })))),
        h('h3', null, 'RSS 订阅源'), ...Object.entries(sources).map(([key, source]) =>
          h('label', { key, className: 'pa-switch' }, key, h('input', { name: 'source-' + key, type: 'checkbox', defaultChecked: source.enabled })))),
      h('div', { className: 'pa-setup-footer' }, submit(writing ? '正在初始化…' : '一键初始化主动调度'))));
}

function Policy({ data, save }) {
  // Keep only edits locally so polling can update untouched fields.
  const [draft, setDraft] = useState({});
  const fields = data.track_id && data.track_id !== 'general' ? localPolicyFields : policyFields;
  const current = { ...data.policy, tick_seconds: data.schedule.tick_seconds, ...draft };
  const edit = key => event => setDraft({ ...draft, [key]: event.target.value });
  async function apply(event) {
    event.preventDefault();
    const patch = {}, policy = {};
    for (const [key, value] of Object.entries(draft)) {
      if (key === 'tick_seconds') patch.tick_seconds = Number(value);
      else policy[key] = key === 'mode' || key === 'timezone' ? value.trim() : Number(value);
    }
    if (Object.keys(policy).length) patch.policy = policy;
    if (await save(patch)) setDraft({});
  }
  return h('form', { onSubmit: apply, className: 'pa-form' }, h('h3', null, '调度策略与预算'),
    area('pa-grid',
      field('调度模式', h('select', { value: current.mode, onChange: edit('mode') },
        h('option', { value: 'pressure' }, '压力驱动'), h('option', { value: 'heartbeat' }, '周期心跳'))),
      ...fields.map(([key, label, min, max]) => h('label', { key, className: 'pa-field' }, label,
        h('input', { name: key, type: min == null ? 'text' : 'number', min, max, required: true,
          step: min == null ? undefined : 1, value: current[key], onChange: edit(key) })))),
    h('div', null, h('button', { type: 'submit', className: 'pa-primary', disabled: !Object.keys(draft).length }, '保存策略')));
}

function SourceForm({ mutate }) {
  async function add(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    const name = values.get('name').trim();
    const url = values.get('url').trim();
    if (!name || !url) return;
    const body = {
      name, url,
      broad: values.has('broad'),
      high: values.has('high'),
      exclude_keywords: tags(values.get('exclude_keywords')),
      enabled: true,
    };
    if (await mutate('/sources', 'POST', body, 'RSS 源已添加')) form.reset();
  }
  return h('details', { className: 'pa-disclosure' }, h('summary', null, '＋ 新增 RSS 源'),
    h('form', { onSubmit: add, className: 'pa-form' },
      area('pa-grid',
        field('源名称（小写字母/数字/-/_）', h('input', { name: 'name', required: true, placeholder: '例如 rust-blog' })),
        field('RSS / Atom 地址', h('input', { name: 'url', required: true, placeholder: 'https://...' })),
        field('排除关键词（逗号分隔，可选）', h('input', { name: 'exclude_keywords', placeholder: 'canary, nightly' }))),
      area('pa-actions',
        h('label', null, h('input', { name: 'broad', type: 'checkbox', defaultChecked: true }), ' 综合资讯源（按关键词匹配）'),
        h('label', null, h('input', { name: 'high', type: 'checkbox' }), ' 高优直通唤醒')),
      area('pa-actions', submit('添加 RSS 源'))));
}

function GlobalSettings({ data, save, mutate }) {
  const [target, setTarget] = useState(null);
  const { delivery } = data;
  async function applyTarget(event) {
    event.preventDefault();
    if (target !== null && await save({ delivery: { delivery_target: target.trim() } })) setTarget(null);
  }
  return area('pa-stack', h('h3', null, '全局推送渠道'),
    area('pa-actions', badge(delivery.dry_run ? '观察模式 · dry-run' : '真实推送 · live', delivery.dry_run ? '' : 'good'),
      muted('待发送 ' + (delivery.queue?.pending || 0) + ' · 回执待确认 ' +
        ((delivery.queue?.uncertain || 0) + (delivery.queue?.sending || 0))),
      badge(delivery.can_send ? '允许发送' : '暂不可发送', delivery.can_send ? 'good' : 'warn'),
      muted('最近 24h 已发 ' + delivery.sent_last_24h + ' / ' + delivery.max_messages),
      delivery.next_quota_release_at != null && muted('下次释放 ' + shortTime(delivery.next_quota_release_at))),
    h('p', null, '当前目标（' + delivery.channel_source + '） · ' + (delivery.delivery_target || '尚未选择')),
    area('pa-actions', button(delivery.dry_run ? '切换为真实推送' : '切换为观察模式',
      () => save({ delivery: { dry_run: !delivery.dry_run } }))),
    h('form', { className: 'pa-actions pa-form', onSubmit: applyTarget },
      field('已发现的目标', h('select', { value: delivery.available_targets.includes(target ?? delivery.delivery_target) ?
        target ?? delivery.delivery_target : '', onChange: e => setTarget(e.target.value) },
        h('option', { value: '' }, '手动输入'), ...delivery.available_targets.map(t => h('option', { key: t, value: t }, t)))),
      field('投递目标', h('input', { value: target ?? delivery.delivery_target ?? '', onChange: e => setTarget(e.target.value) })),
      h('button', { type: 'submit', disabled: target === null }, '保存目标')),
    h('h3', null, '专属智能体'),
    muted('proactive 当前使用 · ' + ([data.setup.worker_provider, data.setup.worker_model].filter(Boolean).join(' / ') || '默认模型')),
    area('pa-actions', button('重新同步 default 配置到 proactive',
      () => mutate('/setup', 'POST', { inherit_default_model: true }, '已同步 default 配置'))),
    area('pa-card', h('h3', null, '记忆继承与外部同步'),
      muted('上次继承 ' + stamp(data.last_memory_inherit_at)),
      button('从 default 继承记忆快照', () => mutate('/inherit-memory', 'POST', {}, '已继承记忆快照')),
      muted('待整合 ' + data.sync_inbox.pending_count + ' 条 · 已整合 ' + data.sync_inbox.consumed_count +
        ' 条 · 最近投递 ' + stamp(data.sync_inbox.last_pushed_at)),
      h('details', null, h('summary', null, '主 Agent Cron 双向同步提示词模板'), h('p', null, cronTemplate))));
}

function Settings({ data, mutate, track }) {
  const save = patch => mutate('/config', 'PUT', patch, '配置已保存');
  const toggle = (label, checked, change) => h('label', { className: 'pa-toggle' },
    h('input', { type: 'checkbox', checked, onChange: e => change(e.target.checked) }), label);
  return section('推送与配置', track && badge(deliveryLabel(track.policy)),
    (!track || track.id === 'general') && h(GlobalSettings, { data, mutate, save }),
    h('h3', null, 'RSS 订阅源'), h(SourceForm, { mutate }), ...Object.entries(data.sources).map(([key, source]) =>
      h('div', { key, className: 'pa-source' },
        toggle(key, source.enabled, checked => save({ sources: { [key]: checked } })),
        source.high && badge('高优先级', 'warn'),
        source.broad && badge('综合源'),
        source.url && muted(source.url),
        (source.exclude_keywords || []).length > 0 && muted('排除: ' + source.exclude_keywords.join(', ')),
        muted(source.pending ? '待处理' : '无待处理'),
        muted('上次轮询 ' + stamp(source.last_poll)),
        button('删除', () => mutate('/sources/' + encodeURIComponent(key), 'DELETE', undefined, 'RSS 源已删除')))),
    h(Policy, { data, save }));
}

function runStatus(run) {
  if (!run.ended) return '运行中';
  const labels = { completed: '已完成', budget: 'Token 预算', token_overrun: 'Token 超出预留',
    turn_limit: '回合上限', timeout: '运行超时', control: '用户控制',
    scheduler_stopping: '调度器停止', scheduler_restart: '调度器重启', child_exit: '子进程退出',
    worker_error: '执行错误', unsupported: '模型通道不支持', missing_finish: '未提交收尾' };
  return labels[run.reason] || (run.interrupted ? '中断原因未知' : run.interrupted === 0 ? '已完成' : '—');
}

function Records({ data }) {
  const disclosure = (title, body) => h('details', { className: 'pa-disclosure' }, h('summary', null, title), body);
  function ledger(rows, cells, headings) {
    if (!rows.length) return empty('暂无记录。');
    return area('pa-table-scroll', h('table', null,
      h('thead', null, h('tr', null, ...headings.map(title => h('th', { key: title, scope: 'col' }, title)))),
      h('tbody', null, ...rows.map(row => h('tr', { key: row.id }, ...cells(row).map((value, i) => h('td', { key: i }, value)))))));
  }
  return section('内部状态与运行日志', null,
    disclosure('兴趣画像 · interests.md', h('pre', null, data.digests.interests || '暂无兴趣画像。')),
    disclosure('复核知识 · knowledge.md', h('pre', null, data.digests.knowledge || '暂无复核知识。')),
    disclosure('自主预约 (' + data.timers.length + ')', ledger(data.timers,
      r => [r.id, stamp(r.at_time), r.purpose, r.item_id ?? '—'], ['ID', '预约时间', '目的', '事项'])),
    disclosure('最近运行账单 (' + data.recent_runs.length + ')', ledger(data.recent_runs,
      r => [r.id, r.track, stamp(r.started), stamp(r.ended), count(r.spent), count(r.reserved), count(r.token_limit), runStatus(r), r.targets.join(', ')],
      ['Run ID', '轨道', '开始', '结束', '已耗', '预留', '上限', '结果', '目标'])),
    disclosure('最近事件 (' + data.recent_events.length + ')', ledger(data.recent_events,
      e => [stamp(e.at), e.kind, JSON.stringify(e.detail)], ['时间', '事件', '详情'])),
    disclosure('完整状态 JSON', h('pre', null, JSON.stringify(data, null, 2))));
}

const workspaces = [['overview', '概览与压力', Overview], ['ideas', '灵感看板', Ideas], ['items', '事项与笔记', Items],
  ['findings', '研究发现', Findings], ['config', '推送与配置', Settings], ['records', '状态与日志', Records]];

function ProactivePage({ request: rest }) {
  const [trackId, setTrackId] = useState('general');
  const request = useCallback(async (path, options) => {
    const global = path === '/tracks' || path.startsWith('/tracks/') ||
      (path === '/control' && options?.body?.action !== 'wake_now');
    const query = trackId === 'general' || global ? '' : (path.includes('?') ? '&' : '?') + 'track=' + encodeURIComponent(trackId);
    const result = await rest(path + query, options);
    if (path === '/state' && (result.track_id || 'general') !== trackId) throw Error('返回的轨道与所选轨道不符，请重试');
    return result;
  }, [rest, trackId]);
  const state = useRead(request, '/state', 30000);
  const [workspace, setWorkspace] = useState('overview');
  const [revision, setRevision] = useState(0);
  const [writing, setWriting] = useState(false);
  const [notice, setNotice] = useState(null);
  const lock = useRef(false);
  const busy = writing || Boolean(state.error);
  function refresh() {
    setRevision(n => n + 1);
    return state.reload();
  }
  function select(id) {
    if (lock.current || id === trackId) return;
    setNotice(null);
    setTrackId(id);
  }
  async function mutate(path, method, body, message, nextTrack) {
    if (lock.current || busy || !data) return false;
    lock.current = true;
    setWriting(true);
    setNotice(null);
    try {
      const result = await request(path, { method, body });
      setNotice({ message: result?.needs_gateway_restart ? message + '。重启一次 Gateway 即可生效。' : message });
      if (nextTrack && nextTrack !== trackId) setTrackId(nextTrack);
      else await refresh();
      return true;
    } catch (error) {
      setNotice({ error: true, message: errorText(error) });
      return false;
    } finally {
      lock.current = false;
      setWriting(false);
    }
  }
  // Keep the selector usable while loading. Never bind the previous snapshot or its drafts to a new request scope.
  const data = state.request === request ? state.data : null;
  const tracks = state.data?.tracks;
  const track = data?.tracks?.find(t => t.id === trackId);
  const ready = data && (trackId !== 'general' || data.setup.initialized);
  const View = workspaces.find(([id]) => id === workspace)[2];
  return h('main', { className: rootClass, lang: 'zh-CN' }, pageStyles,
    area('pa-content',
      h('header', { className: 'pa-header' }, h('h1', null, '主动调度'),
        !tracks?.length && h('p', null, '管理后台研究、灵感与待办事项，掌握下一次调度的时机。')),
      tracks?.length > 0 && state.data.setup.initialized && h(TrackManager, {
        key: 'track-manager', tracks, track, trackId, runtime: data?.runtime, select, mutate, busy, writing }),
      state.error && h(ReadError, { label: '读取调度状态', error: state.error, retry: refresh }),
      notice && h('div', { className: notice.error ? 'pa-error' : 'pa-notice', role: notice.error ? 'alert' : 'status' }, notice.message),
      !data && !state.error && empty('正在读取调度状态…'),
      ready && h(Navigation, { data, track, workspace, setWorkspace, mutate, busy, refresh }),
      data && h('fieldset', { key: 'panel-' + trackId, className: 'pa-controls', disabled: busy, 'aria-busy': writing },
        ready ? h(View, { data, track, received: state.received, mutate, request, revision }) : h(SetupWizard, { data, mutate, writing }))));
}

function DesktopPage({ ctx }) {
  const connection = useValue(host.state.connectionId);
  const profile = useValue(host.state.profile);
  const epoch = useGatewayActivationEpoch();
  const request = useCallback(async (path, options) => {
    const checkScope = () => {
      if (epoch !== gatewayActivationEpoch() || profile !== host.state.profile.get() || connection !== host.state.connectionId.get()) {
        throw new Error('当前连接已切换，正在读取新连接的数据');
      }
    };
    checkScope();
    const result = await ctx.rest(path, options);
    checkScope();
    return result;
  }, [ctx, connection, profile, epoch]);
  return jsx(ProactivePage, { request }, JSON.stringify([connection, profile, epoch]));
}

export default {
  id: 'proactive-agent',
  name: 'Proactive Agent',
  register(ctx) {
    ctx.register({
      id: 'page', area: ROUTES_AREA, data: { path: '/proactive' },
      render: () => jsx(DesktopPage, { ctx })
    });
    ctx.register({
      id: 'nav', area: SIDEBAR_NAV_AREA,
      data: { path: '/proactive', label: '主动调度', codicon: 'pulse' }
    });
  }
};
