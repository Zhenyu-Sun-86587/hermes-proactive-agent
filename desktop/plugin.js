import { host, useValue, useGatewayActivationEpoch, gatewayActivationEpoch, ROUTES_AREA, SIDEBAR_NAV_AREA } from '@hermes/plugin-sdk';
import { createElement as h, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { jsx } from 'react/jsx-runtime';

const rootClass = 'pa-page h-full overflow-y-auto';
const pageStyles = h('style', null, `.pa-page {
  --pa-bg: var(--ui-bg-editor);
  --pa-ink: var(--ui-text-primary);
  --pa-muted: var(--ui-text-secondary);
  --pa-accent: var(--ui-accent);
  --pa-line: var(--ui-stroke-secondary);
  --pa-field: var(--ui-bg-input);
  --pa-surface: var(--ui-bg-card);
  --pa-soft: var(--ui-bg-secondary);
  --pa-green: var(--ui-green);
  --pa-gold: var(--ui-yellow);
  --pa-red: var(--ui-red);
  --pa-blue: var(--ui-blue);
  --pa-purple: var(--ui-purple);
  --pa-cyan: var(--ui-cyan);
  height: 100%;
  overflow-y: auto;
}
.pa-page {
  box-sizing: border-box;
  color: var(--pa-ink);
  background: var(--pa-bg);
  font: inherit;
  font-size: 14px;
  line-height: 1.5;
  overflow-wrap: anywhere;
  container-type: inline-size;
}
.pa-page *, .pa-page *::before, .pa-page *::after { box-sizing: border-box; }
.pa-page .pa-content { display: grid; gap: 18px; max-width: 1440px; margin: 0 auto; padding: clamp(12px, 2.5%, 34px); }
.pa-page h1, .pa-page h2, .pa-page h3, .pa-page p, .pa-page pre { margin: 0; }
.pa-page h1 { font-size: 26px; line-height: 1.2; font-weight: 700; }
.pa-page h2 { font-size: 17px; font-weight: 650; }
.pa-page h3 { font-size: 15px; font-weight: 650; margin-top: 12px; }
.pa-page small, .pa-page .pa-field > span { color: var(--pa-muted); font-size: 12px; }
.pa-page .pa-stack, .pa-page .pa-card, .pa-page .pa-overview, .pa-page .pa-row, .pa-page .pa-metric,
.pa-page .pa-budget, .pa-page .pa-next, .pa-page .pa-form, .pa-page .pa-field { display: grid; gap: 6px; min-width: 0; align-content: start; }
.pa-page .pa-overview, .pa-page .pa-card { border: 1px solid var(--pa-line); border-radius: 12px; background: var(--pa-surface); padding: 18px; gap: 12px; }
.pa-page .pa-overview { border-top: 3px solid var(--pa-accent); }
.pa-page .pa-heading, .pa-page .pa-actions, .pa-page .pa-segments, .pa-page .pa-legend, .pa-page .pa-detail,
.pa-page .pa-source, .pa-page .pa-nav { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.pa-page .pa-heading { justify-content: space-between; }
.pa-page .pa-actions.pa-form { display: flex; }
.pa-page .pa-actions:has(.pa-field) { align-items: flex-end; }
.pa-page .pa-badge { display: inline-block; max-width: 100%; padding: 2px 8px; border-radius: 99px; font-size: 12px;
  color: var(--pa-ink); background: var(--pa-soft); border: 1px solid var(--pa-line); }
.pa-page .pa-badge.good, .pa-page .pa-badge.warn { border-color: color-mix(in srgb, var(--pa-tone) 60%, var(--pa-line));
  background: color-mix(in srgb, var(--pa-tone) 12%, transparent); }
.pa-page .good { --pa-tone: var(--pa-green); }
.pa-page .warn { --pa-tone: var(--pa-gold); }
.pa-page button, .pa-page input:not([type=checkbox]), .pa-page textarea, .pa-page select {
  min-width: 0; max-width: 100%; border: 1px solid var(--pa-line); border-radius: 6px;
  padding: 5px 9px; background: var(--pa-field); color: var(--pa-ink); font: inherit; font-size: 13px;
}
.pa-page button, .pa-page summary, .pa-page .pa-toggle { cursor: pointer; }
.pa-page button:hover:enabled, .pa-page button[aria-pressed=true], .pa-page .pa-primary { background: var(--pa-soft); border-color: var(--pa-accent); }
.pa-page button[aria-pressed=true], .pa-page .pa-primary { font-weight: 650; }
.pa-page button:disabled { opacity: .55; cursor: default; }
.pa-page :focus-visible { outline: 2px solid var(--pa-accent); outline-offset: 2px; }
.pa-page textarea { width: 100%; resize: vertical; }
.pa-page input[type=checkbox] { accent-color: var(--pa-accent); vertical-align: middle; }
.pa-page .pa-summary { display: grid; grid-template-columns: 1fr 1.5fr 1fr; gap: 20px; border-top: 1px solid var(--pa-line); padding-top: 14px; }
.pa-page .pa-next strong, .pa-page .pa-budget strong { font-size: 19px; font-variant-numeric: tabular-nums; }
.pa-page .pa-schedule, .pa-page .pa-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.pa-page .pa-grid { grid-template-columns: repeat(auto-fit, minmax(min(180px, 100%), 1fr)); }
.pa-page .pa-metric { gap: 2px; }
.pa-page .pa-metric strong, .pa-page .pa-axis, .pa-page .pa-pool { font-variant-numeric: tabular-nums; }
.pa-page .pa-pressure { display: grid; align-items: start; grid-template-columns: minmax(0, 1.85fr) minmax(0, 1fr); gap: 16px; }
.pa-page .pa-chart { display: grid; gap: 8px; }
.pa-page .pa-plot { display: flex; height: clamp(140px, 18cqw, 224px); gap: 8px; }
.pa-page .pa-y-axis { display: flex; width: 28px; flex: none; flex-direction: column; justify-content: space-between; text-align: right; }
.pa-page .pa-plot > svg { width: 100%; min-width: 0; height: 100%; overflow: hidden; cursor: crosshair; }
.pa-page .pa-plot line, .pa-page .pa-plot path { vector-effect: non-scaling-stroke; }
.pa-page .pa-axis { display: flex; margin-left: 36px; justify-content: space-between; gap: 6px; }
.pa-page .pa-legend, .pa-page .pa-detail { font-size: 12px; }
.pa-page .pa-legend span { display: inline-flex; align-items: center; gap: 4px; }
.pa-page .pa-legend i { display: inline-block; width: 12px; height: 3px; border-radius: 3px; }
.pa-page .pa-detail, .pa-page .pa-note, .pa-page pre { padding: 10px; border-radius: 6px; background: var(--pa-soft); color: var(--pa-ink); }
.pa-page .pa-pool { display: grid; gap: 4px; }
.pa-page .pa-pool b { margin-left: auto; }
.pa-page .pa-bar { display: flex; height: 6px; overflow: hidden; background: var(--pa-soft); border-radius: 4px; }
.pa-page .pa-bar i { background: var(--pa-accent); }
.pa-page .pa-bar i + i { background: var(--pa-gold); }
.pa-page .pa-nav { gap: 4px; padding-bottom: 8px; }
.pa-page .pa-nav button { padding: 6px 12px; }
.pa-page .pa-controls { min-width: 0; padding: 0; margin: 0; border: 0; }
.pa-page .pa-form { gap: 10px; }
.pa-page .pa-row, .pa-page .pa-source, .pa-page .pa-disclosure { border-top: 1px solid var(--pa-line); padding-top: 10px; }
.pa-page .pa-source { justify-content: flex-start; }
.pa-page .pa-toggle { display: inline-flex; align-items: center; gap: 8px; }
.pa-page .pa-title-button { border: 0; padding: 0; background: transparent; font-weight: 650; text-align: left; }
.pa-page .pa-disclosure summary { font-weight: 600; }
.pa-page .pa-disclosure[open] summary { margin-bottom: 8px; }
.pa-page .pa-prose, .pa-page pre, .pa-page .pa-note { white-space: pre-wrap; overflow-wrap: anywhere; }
.pa-page .pa-note, .pa-page pre { max-height: 24rem; overflow: auto; font: 12px/1.6 ui-monospace, monospace; }
.pa-page .pa-note-finding, .pa-page .pa-note-failed, .pa-page .pa-note-excluded, .pa-page .pa-note-blocker, .pa-page .pa-note-next {
  border-inline-start: 3px solid var(--mark); padding-inline-start: 6px; background: color-mix(in srgb, var(--mark) 10%, transparent); }
.pa-page .pa-note-finding { --mark: var(--pa-green); }
.pa-page .pa-note-failed { --mark: var(--pa-red); }
.pa-page .pa-note-excluded { --mark: var(--pa-muted); }
.pa-page .pa-note-blocker { --mark: var(--pa-gold); }
.pa-page .pa-note-next { --mark: var(--pa-blue); }
.pa-page .pa-empty { color: var(--pa-muted); padding: 18px 0; }
.pa-page .pa-error, .pa-page .pa-notice { display: flex; gap: 10px; align-items: center; justify-content: space-between; padding: 8px 12px;
  border-inline-start: 3px solid var(--pa-red); background: var(--pa-soft); }
.pa-page .pa-content > [role=status], .pa-page .pa-content > [role=alert] { position: sticky; top: 4px; z-index: 1; background: var(--pa-bg); }
.pa-page .pa-notice { border-color: var(--pa-green); }
.pa-page .pa-table-scroll { overflow: auto; max-height: 24rem; }
.pa-page table { border-collapse: collapse; width: 100%; font-size: 13px; }
.pa-page th, .pa-page td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--pa-line); }
@container (max-width: 800px) {
  .pa-page .pa-pressure { grid-template-columns: 1fr; }
  .pa-page .pa-summary { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@container (max-width: 500px) {
  .pa-page .pa-summary { grid-template-columns: 1fr; gap: 14px; }
  .pa-page .pa-overview, .pa-page .pa-card { padding: 12px; }
  .pa-page .pa-content { gap: 12px; }
}`);

// This view is shipped in both entry files because each host loads one script.
const count = value => Number(value).toLocaleString('zh-CN', { maximumFractionDigits: 1 });
const stamp = value => value == null ? '—' : new Date(value * 1000).toLocaleString('zh-CN', { hour12: false });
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
  refractory_cooldown: '等待不应期结束', pressure: '压力触发', heartbeat: '周期心跳',
  timer: '预约触发', deadline: '事项截止', period_report: '周期汇报', running: '已有运行正在执行', paused: '调度已暂停', quiet_hours: '勿扰时段'
};

function useRead(request, path, interval = 0) {
  const [snapshot, setSnapshot] = useState({ data: null, error: '', received: 0 });
  const sequence = useRef(0);
  const loading = useRef(false);
  const reload = useCallback(async () => {
    const id = ++sequence.current;
    loading.current = true;
    try {
      const data = await request(path);
      if (sequence.current === id) setSnapshot({ data, error: '', received: Date.now() });
    } catch (e) {
      if (sequence.current === id) setSnapshot(prev => ({ ...prev, error: e.message || String(e) }));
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
  return { ...snapshot, reload };
}

function ReadError({ error, retry, label }) {
  return area('pa-error', h('span', { role: 'alert' }, label + ' · ' + error), button('重试', retry));
}

function Countdown({ at, now, received }) {
  const [clock, setClock] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setClock(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  if (at == null) return muted('暂无运行预估');
  const left = Math.ceil(at - now - Math.max(0, clock - received) / 1000);
  if (left <= 0) return muted('已到预计时间，等待心跳评估');
  return muted('距今 ' + Math.floor(left / 3600) + ' 时 ' + Math.floor(left % 3600 / 60) + ' 分 ' + left % 60 + ' 秒');
}

function Overview({ data, received, mutate, busy, refresh }) {
  const { runtime, budget, schedule, setup } = data;
  const control = (label, action, disabled = false) => button(label,
    () => mutate('/control', 'POST', { action }, label + '指令已提交'), { disabled: busy || disabled });
  return h('header', { className: 'pa-overview' },
    area('pa-heading', area('pa-stack', h('h1', null, '主动调度'), muted('工作配置 · ' + setup.worker_profile)),
      area('pa-actions', control(runtime.paused ? '恢复' : '暂停', runtime.paused ? 'resume' : 'pause'),
        control('停止当前运行', 'stop', !runtime.running_run_id), control('立即评估', 'tick'), button('刷新', refresh))),
    area('pa-actions', badge(runtime.paused ? '已暂停' : '运行中', runtime.paused ? 'warn' : 'good'),
      badge(runtime.quiet_active ? '勿扰时段' : '可调度时段', runtime.quiet_active ? 'warn' : ''),
      badge(runtime.gateway_loop_active ? 'Gateway 心跳活跃' : 'Gateway 心跳未活跃', runtime.gateway_loop_active ? 'good' : 'warn'),
      runtime.running_run_id && badge('运行 ID · ' + runtime.running_run_id),
      !setup.initialized && badge('尚未初始化 · hermes proactive setup', 'warn')),
    area('pa-summary',
      area('pa-next', muted('预计下次运行'), h('strong', null, stamp(schedule.estimated_next_run_at)),
        h(Countdown, { at: schedule.estimated_next_run_at, now: runtime.now, received }),
        muted(reasonText[schedule.estimated_next_reason] || schedule.estimated_next_reason || '暂无预测原因')),
      area('pa-schedule', metric('下次心跳', stamp(schedule.next_heartbeat_at)), metric('不应期解除', stamp(schedule.refractory_until)),
        metric('最近预约', stamp(schedule.next_timer_at)), metric('下次周期汇报', stamp(schedule.next_report_at))),
      area('pa-budget', muted('周期 Token 预算'), h('strong', null, count(budget.spent) + ' / ' + count(budget.cycle_tokens)),
        area('pa-bar', h('i', { style: { width: clamp(100 * budget.spent / (budget.cycle_tokens || 1)) + '%' } })),
        muted('单轮上限 ' + count(budget.run_tokens) + ' · 内务保底 ' + count(budget.reserve_tokens)),
        muted('保底剩余 ' + count(budget.reserved_for_housekeeping) + ' · 配速 ×' + Number(budget.pacing.toFixed(3))))));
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
  return h('form', { onSubmit: save, className: 'pa-form' },
    field('灵感正文', h('textarea', { name: 'text', rows: 2, required: true, defaultValue: idea?.text || '' })),
    area('pa-actions', field('标签（逗号分隔）', h('input', { name: 'tags', defaultValue: (idea?.tags || []).join(', ') })),
      submit(idea ? '保存编辑' : '新增灵感'), close && button('放弃编辑', close)));
}

function Ideas({ data, mutate }) {
  const [editing, setEditing] = useState(null);
  return section('Ideas 灵感看板', badge(data.ideas.length + ' / ' + data.idea_limit),
    h(IdeaForm, { mutate }),
    ...data.ideas.map(idea => {
      const path = '/ideas/' + idea.id;
      const promote = responsibility => mutate(path + '/promote', 'POST',
        { is_user_responsibility: responsibility, keywords: [], rss_sources: [] }, '灵感已晋升为事项');
      const cooling = idea.cooldown_until != null && idea.cooldown_until > data.runtime.now;
      return h('article', { key: idea.id, className: 'pa-row' },
        editing === idea.id ? h(IdeaForm, { idea, mutate, close: () => setEditing(null) }) :
          area('pa-stack', h('strong', { className: 'pa-prose' }, idea.text),
            area('pa-actions', ...idea.tags.map(t => h('span', { key: t, className: 'pa-badge' }, t)),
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
  return h('details', { className: 'pa-disclosure' }, h('summary', null, '新建事项'),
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
  const [tab, setTab] = useState('active');
  const [open, setOpen] = useState(null);
  const tabs = [['active', '活跃槽 (' + data.active.length + '/' + data.active_limit + ')'],
    ['responsibilities', '用户责任 (' + data.responsibilities.length + ')'], ['waiting', '等待休眠 (' + data.waiting.length + ')']];
  return section('事项与研究笔记', null, h(ItemForm, { mutate }),
    area('pa-segments', ...tabs.map(([key, label]) => button(label, () => setTab(key), { key, 'aria-pressed': tab === key }))),
    ...data[tab].map(item => {
      const paused = item.attention === 'paused';
      const act = (label, action) => button(label,
        () => mutate('/items/' + item.id + '/action', 'POST', { action }, '事项已更新'));
      return h('article', { className: 'pa-row', key: item.id },
        area('pa-heading', button(item.title, () => setOpen(open === item.id ? null : item.id),
          { className: 'pa-title-button', 'aria-expanded': open === item.id, title: '查看研究笔记' }),
          item.is_user_responsibility && badge('用户责任', 'warn')),
        muted('#' + item.id + ' · ' + ({ active: '活跃', waiting: '等待', paused: '已暂停' }[item.attention] || item.attention) +
          ' · 截止 ' + stamp(item.deadline)),
        area('pa-actions', act(paused ? '恢复事项' : '暂停事项', paused ? 'resume_item' : 'pause_item'),
          act('标记完成', 'complete'), act('取消事项', 'cancel')),
        open === item.id && h(Note, { request, id: item.id }));
    }), !data[tab].length && empty('此分组暂无事项。'));
}

const syncFields = [['sync_default_memory', '读取 default 记忆'], ['sync_default_conversation', '同步 default 最近对话'],
  ['share_knowledge_to_default', '向 default 共享复核知识']];
const policyFields = [
  ['timezone', '调度时区'], ['quiet_start', '勿扰开始（小时）', 0, 23], ['quiet_end', '勿扰结束（小时）', 0, 23],
  ['max_messages', '24h 消息上限', 0], ['refractory_seconds', '不应期（秒）', 1],
  ['cycle_tokens', '周期 Token 预算', 0], ['run_tokens', '单轮 Token 上限', 1], ['reserve_tokens', '内务保底 Token', 0],
  ['tick_seconds', '心跳间隔（秒）', 1]
];

function Policy({ data, save }) {
  // Keep only edits locally so polling can update untouched fields.
  const [draft, setDraft] = useState({});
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
      ...policyFields.map(([key, label, min, max]) => h('label', { key, className: 'pa-field' }, label,
        h('input', { name: key, type: min == null ? 'text' : 'number', min, max, required: true,
          step: min == null ? undefined : 1, value: current[key], onChange: edit(key) })))),
    h('div', null, h('button', { type: 'submit', className: 'pa-primary', disabled: !Object.keys(draft).length }, '保存策略')));
}

function Settings({ data, mutate }) {
  const [target, setTarget] = useState(null);
  const { delivery } = data;
  const save = patch => mutate('/config', 'PUT', patch, '配置已保存');
  const toggle = (label, checked, change) => h('label', { className: 'pa-toggle' },
    h('input', { type: 'checkbox', checked, onChange: e => change(e.target.checked) }), label);
  async function applyTarget(event) {
    event.preventDefault();
    if (target !== null && await save({ delivery: { delivery_target: target.trim() } })) setTarget(null);
  }
  return section('推送渠道与配置', null,
    h('h3', null, '推送渠道'),
    area('pa-actions', badge(delivery.dry_run ? '观察模式 · dry-run' : '真实推送 · live', delivery.dry_run ? '' : 'good'),
      badge(delivery.can_send ? '允许发送' : '暂不可发送', delivery.can_send ? 'good' : 'warn'),
      muted('最近 24h 已发 ' + delivery.sent_last_24h + ' / ' + delivery.max_messages)),
    h('p', null, '当前目标（' + delivery.channel_source + '） · ' + (delivery.delivery_target || '尚未选择')),
    area('pa-actions', button(delivery.dry_run ? '切换为真实推送' : '切换为观察模式',
      () => save({ delivery: { dry_run: !delivery.dry_run } }))),
    h('form', { className: 'pa-actions pa-form', onSubmit: applyTarget },
      field('已发现的目标', h('select', { value: delivery.available_targets.includes(target ?? delivery.delivery_target) ?
        target ?? delivery.delivery_target : '', onChange: e => setTarget(e.target.value) },
        h('option', { value: '' }, '手动输入'), ...delivery.available_targets.map(t => h('option', { key: t, value: t }, t)))),
      field('投递目标', h('input', { value: target ?? delivery.delivery_target ?? '', onChange: e => setTarget(e.target.value) })),
      h('button', { type: 'submit', disabled: target === null }, '保存目标')),
    h('h3', null, 'default 记忆与对话'), ...syncFields.map(([key, label]) => h('div', { key },
      toggle(label, data.setup[key], checked => save({ sync: { [key]: checked } })))),
    h('h3', null, '内置 RSS 源'), ...Object.entries(data.sources).map(([key, source]) =>
      h('div', { key, className: 'pa-source' },
        toggle(key, source.enabled, checked => save({ sources: { [key]: checked } })),
        source.high && badge('高优先级', 'warn'), muted(source.pending ? '待处理' : '无待处理'),
        muted('上次轮询 ' + stamp(source.last_poll)))),
    h(Policy, { data, save }));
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
      r => [r.id, r.track, stamp(r.started), stamp(r.ended), count(r.spent), count(r.reserved), count(r.token_limit), r.targets.join(', ')],
      ['Run ID', '轨道', '开始', '结束', '已耗', '预留', '上限', '目标'])),
    disclosure('最近事件 (' + data.recent_events.length + ')', ledger(data.recent_events,
      e => [stamp(e.at), e.kind, JSON.stringify(e.detail)], ['时间', '事件', '详情'])),
    disclosure('完整状态 JSON', h('pre', null, JSON.stringify(data, null, 2))));
}

const workspaces = [['ideas', '灵感看板', Ideas], ['items', '事项与笔记', Items],
  ['config', '推送与配置', Settings], ['records', '状态与日志', Records]];

function ProactivePage({ request }) {
  const state = useRead(request, '/state', 30000);
  const [workspace, setWorkspace] = useState('ideas');
  const [revision, setRevision] = useState(0);
  const [writing, setWriting] = useState(false);
  const [notice, setNotice] = useState(null);
  const lock = useRef(false);
  const busy = writing || Boolean(state.error);
  function refresh() {
    setRevision(n => n + 1);
    return state.reload();
  }
  async function mutate(path, method, body, message) {
    if (lock.current || state.error) return false;
    lock.current = true;
    setWriting(true);
    setNotice(null);
    try {
      await request(path, { method, body });
      setNotice({ message });
      await refresh();
      return true;
    } catch (error) {
      setNotice({ error: true, message: error.message || String(error) });
      return false;
    } finally {
      lock.current = false;
      setWriting(false);
    }
  }
  const View = workspaces.find(([id]) => id === workspace)[2];
  return h('main', { className: rootClass, lang: 'zh-CN' }, pageStyles,
    area('pa-content',
      !state.data && h('h1', null, '主动调度'),
      state.error && h(ReadError, { label: '无法读取调度状态，请检查插件后端是否启用', error: state.error, retry: refresh }),
      !state.data && !state.error && empty('正在读取调度状态…'),
      state.data && h(Overview, { data: state.data, received: state.received, busy, refresh, mutate }),
      notice && h('div', { className: notice.error ? 'pa-error' : 'pa-notice', role: notice.error ? 'alert' : 'status' }, notice.message),
      state.data && h(Pressure, { data: state.data, request, revision }),
      state.data && area('pa-workspace',
        h('nav', { className: 'pa-nav', 'aria-label': '主动调度工作台' }, ...workspaces.map(([id, label]) =>
          button(label, () => setWorkspace(id), { key: id, 'aria-pressed': workspace === id }))),
        h('fieldset', { className: 'pa-controls', disabled: busy, 'aria-busy': writing },
          h(View, { data: state.data, mutate, request })))));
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
