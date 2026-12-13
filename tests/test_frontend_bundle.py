"""Exercise the two published, build-free bundles through their public host entry points."""
import json
import os
import runpy
import shutil
import subprocess
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
DASHBOARD = PLUGIN / "dashboard"
DESKTOP = PLUGIN / "desktop" / "plugin.js"
WEB = DASHBOARD / "dist" / "index.js"
NODE = os.environ.get("NODE_BINARY") or shutil.which("node")
STATE = {
    "sync_inbox": {"pending_count": 2, "consumed_count": 3, "last_pushed_at": None},
    "setup": {
        "initialized": False, "worker_profile": "proactive", "default_provider": "deepseek",
        "default_model": "deepseek-flash", "worker_provider": None, "worker_model": None,
    },
    "runtime": {
        "now": 1800000000, "paused": False, "gateway_loop_active": True, "quiet_active": False,
        "running_run_id": "run-41", "generation": 3, "mode": "pressure",
    },
    "schedule": {
        "tick_seconds": 60, "estimated_next_run_at": 1800003661, "estimated_next_reason": "refractory_cooldown",
        "next_heartbeat_at": 1800000030, "refractory_until": 1800000999, "next_timer_at": None, "next_report_at": 1800010000,
    },
    "budget": {
        "spent": 12400, "cycle_tokens": 500000, "run_tokens": 120000, "reserve_tokens": 30000,
        "reserved_for_housekeeping": 30000, "pacing": 1,
    },
    "policy": {
        "timezone": "Asia/Shanghai", "quiet_start": 22, "quiet_end": 8, "max_messages": 3, "mode": "pressure",
        "refractory_seconds": 7200, "cycle_tokens": 500000, "run_tokens": 120000, "reserve_tokens": 30000,
    },
    "pressure": {
        "curiosity": {"label": "好奇探索", "kind": "motive", "tonic": 15, "phasic": 5, "total": 20, "backoff": 0.5},
        "reflection": {"label": "内省联结", "kind": "motive", "tonic": 0, "phasic": 0, "total": 0, "backoff": 1},
        "anticipation": {"label": "前瞻协助", "kind": "motive", "tonic": 0, "phasic": 0, "total": 0, "backoff": 1},
        "care": {"label": "自然交流", "kind": "motive", "tonic": 0, "phasic": 0, "total": 0, "backoff": 1},
        "1": {"label": "跟进发布", "kind": "responsibility", "tonic": 70, "phasic": 30, "total": 100, "backoff": 1},
    },
    "active_limit": 5, "active": [
        {"id": 1, "title": "跟进发布", "attention": "active", "is_user_responsibility": True, "deadline": None}
    ],
    "waiting": [], "responsibilities": [], "idea_limit": 25,
    "closed": [{"id": 9, "title": "已结项的发布调查", "goal": "done", "deadline": None}],
    "ideas": [{"id": 2, "text": "研究发布记录", "tags": ["版本"], "created_at": 1799000000, "last_recalled": None, "cooldown_until": None}],
    "sources": {"hermes-releases": {"url": "https://github.com/NousResearch/hermes-agent/releases.atom",
                                    "enabled": True, "high": True, "broad": False, "exclude_keywords": ["canary"],
                                    "last_poll": None, "pending": False}},
    "delivery": {
        "channel_source": "default", "delivery_target": "telegram:123", "dry_run": True,
        "can_send": True, "sent_last_24h": 1, "max_messages": 3,
        "next_quota_release_at": 1800003600, "next_spacing_at": None, "queue": {"pending": 2},
        "available_targets": ["telegram:123", "test:456"],
    },
    "timers": [{"id": 1, "at_time": 1800004000, "purpose": "复查项目", "item_id": 1}],
    "digests": {"interests": "兴趣样本", "knowledge": "知识样本"},
    "recent_runs": [{
        "id": "run-40", "started": 1799995000, "ended": 1799995100, "track": "foreground",
        "spent": 42, "reserved": 20, "token_limit": 100, "targets": ["1"],
        "interrupted": 1, "reason": "turn_limit",
    }],
    "recent_events": [{"id": 1, "at": 1799995100, "kind": "run.finished", "detail": {"spent": 42}}],
}

HOST_SMOKE = r"""const { readFileSync } = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const { mode, file, state } = JSON.parse(readFileSync(0, 'utf8'));
const source = readFileSync(file, 'utf8');
const calls = [];
let offline = true;
let rejectSetup = true;
const history = {
  labels: { curiosity: '好奇探索', '1': '跟进发布' },
  series: [
    { at: state.runtime.now - 7200, wake: false, max_pressure: 30, members: { curiosity: { total: 30 } } },
    { at: state.runtime.now - 3600, wake: true, max_pressure: 100, members: { '1': { total: 100 } } },
    { at: state.runtime.now, wake: false, max_pressure: 40, members: { curiosity: { total: 40 } } }
  ]
};
async function rest(path, options = {}) {
  const method = options.method || 'GET';
  calls.push({ path, method, body: options.body });
  if (path === '/state') {
    if (offline) throw Error('backend unavailable');
    return state;
  }
  if (path === '/setup') {
    assert.equal(method, 'POST');
    if (rejectSetup) {
      rejectSetup = false;
      throw Error(mode === 'desktop' ? "Error invoking remote method 'hermes:api': Error: 409: " +
        JSON.stringify({ detail: '私聊目标不可用' }) : '私聊目标不可用');
    }
    const restart = !state.setup.initialized;
    Object.assign(state.setup, { initialized: true, worker_model: options.body.model || state.setup.default_model,
      worker_provider: options.body.provider || state.setup.default_provider });
    return { initialized: true, needs_gateway_restart: restart, gateway_started: !restart };
  }
  if (path.startsWith('/pressure-history?hours=')) return path.endsWith('=12') ? { labels: {}, series: [] } : history;
  if (path === '/items/9/note') return { id: 9, note: '- [finding] 结项后仍可读' };
  if (path === '/items/1/note') return { id: 1, note: '- [finding] 已复核\n- [blocker] 等待数据' };
  if (path === '/control' && options.body?.action === 'stop') state.runtime.running_run_id = null;
  assert.notEqual(method, 'GET', path);
  return { ok: true };
}

// A tiny host renderer that preserves hooks by component path/key and runs effect cleanup.
const instances = new Map();
let frame, cursor, effects, visited, tree, root, dirty;
const h = (type, props, ...children) => ({ type, props: { ...props, children } });
function slot(initialize) {
  const index = cursor++;
  if (!(index in frame)) frame[index] = initialize();
  return frame[index];
}
const same = (a, b) => a && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
function useState(initial) {
  const cell = slot(() => ({ value: typeof initial === 'function' ? initial() : initial }));
  return [cell.value, next => {
    cell.value = typeof next === 'function' ? next(cell.value) : next;
    dirty = true;
  }];
}
function useMemo(fn, deps) {
  const cell = slot(() => ({}));
  if (!same(cell.deps, deps)) Object.assign(cell, { value: fn(), deps });
  return cell.value;
}
function useEffect(fn, deps) {
  const cell = slot(() => ({}));
  if (!same(cell.deps, deps)) {
    cell.deps = deps;
    effects.push(() => { cell.dispose?.(); cell.dispose = fn(); });
  }
}
const hooks = { useState, useMemo, useEffect, useRef: x => slot(() => ({ current: x })), useCallback: (fn, deps) => useMemo(() => fn, deps) };
function render(node, path) {
  if (node == null || typeof node === 'boolean') return '';
  if (typeof node !== 'object') return String(node);
  const { type, props } = node;
  path += '/' + (type.name || type) + '/' + (props.key ?? '');
  if (typeof type === 'function') {
    visited.add(path);
    if (!instances.has(path)) instances.set(path, []);
    frame = instances.get(path);
    cursor = 0;
    return render(type(props), path);
  }
  const flat = props.children.flat();
  const seenKeys = new Set();
  for (const child of flat) {
    if (child && typeof child === 'object' && child.props?.key != null) {
      assert.ok(!seenKeys.has(child.props.key), 'duplicate sibling React key: ' + child.props.key);
      seenKeys.add(child.props.key);
    }
  }
  return { type, props, children: flat.map((child, i) => render(child, path + '/' + i)) };
}
async function update() {
  do {
    dirty = false;
    effects = [];
    visited = new Set();
    tree = render(root(), '');
    for (const [key, cells] of instances) if (!visited.has(key)) {
      for (const cell of cells) cell.dispose?.();
      instances.delete(key);
    }
    for (const effect of effects) effect();
    await new Promise(resolve => setImmediate(resolve));
  } while (dirty);
}
function* walk(node) {
  if (typeof node === 'string') return;
  yield node;
  for (const child of node.children) yield* walk(child);
}
const nodes = type => [...walk(tree)].filter(n => n.type === type);
const content = node => typeof node === 'string' ? node : node.children.map(content).join('');
const visibleCopy = () => nodes('main')[0].children.filter(n => n.type !== 'style').map(content).join('');
const includes = label => assert.ok(content(tree).includes(label), label);
const byButton = label => {
  const btn = nodes('button').find(n => content(n) === label ||
    (n.children[0] === label && n.children.some(child => child?.props?.className === 'pa-count')));
  assert.ok(btn, label);
  return btn;
};
async function click(label) { await byButton(label).props.onClick(); await update(); }
async function toggle(label, checked) {
  const row = nodes('label').find(n => content(n) === label);
  assert.ok(row, label);
  await [...walk(row)].find(n => n.type === 'input').props.onChange({ target: { checked } });
  await update();
}
async function fillForm(label, edits = {}) {
  const form = nodes('form').find(n => [...walk(n)].includes(byButton(label)));
  const values = {};
  for (const { type, props } of walk(form)) {
    if (!['input', 'textarea', 'select'].includes(type) || !props.name) continue;
    if (props.type === 'checkbox') {
      if (props.checked ?? props.defaultChecked) values[props.name] = 'on';
    } else values[props.name] = String(props.value ?? props.defaultValue ?? '');
  }
  Object.assign(values, edits);
  for (const key of Object.keys(edits)) if (edits[key] === null) delete values[key];
  await form.props.onSubmit({ preventDefault() {}, currentTarget: { values, reset() {} } });
  await update();
}
function sent(path, method, body) {
  assert.ok(calls.some(c => c.path === path && c.method === method && JSON.stringify(c.body) === JSON.stringify(body)),
    JSON.stringify({ path, method, body }));
}
async function main() {
  const globals = {
    setInterval: () => 1, clearInterval() {},
    FormData: class { constructor(form) { this.fields = new Map(Object.entries(form.values)); }
      get(k) { return this.fields.get(k) ?? ''; } has(k) { return this.fields.has(k); } },
    window: {}
  };
  const ctx = vm.createContext(globals);
  if (mode === 'dashboard') {
    globals.window.__HERMES_PLUGIN_SDK__ = {
      React: { createElement: h }, hooks, components: {},
      fetchJSON(url, opt) {
        const prefix = '/api/plugins/proactive-agent';
        assert.ok(url.startsWith(prefix + '/'));
        if (opt.body !== undefined) assert.equal(opt.headers['Content-Type'], 'application/json');
        return rest(url.slice(prefix.length), { ...opt, body: opt.body && JSON.parse(opt.body) });
      }
    };
    globals.window.__HERMES_PLUGINS__ = { register(id, component) {
      assert.equal(id, 'proactive-agent');
      root = () => h(component);
    } };
    vm.runInContext(source, ctx);
  } else {
    const imports = {
      '@hermes/plugin-sdk': { ROUTES_AREA: 'routes', SIDEBAR_NAV_AREA: 'sidebar.nav', host: { state: { profile: { get: () => 'default' }, connectionId: { get: () => 'local' } } },
        useValue: v => v.get(), useGatewayActivationEpoch: () => 1, gatewayActivationEpoch: () => 1 },
      react: { createElement: h, ...hooks },
      'react/jsx-runtime': { jsx: (type, props, key) => h(type, { ...props, key }) }
    };
    const mod = new vm.SourceTextModule(source, { context: ctx });
    await mod.link(name => {
      assert.ok(imports[name], name);
      return new vm.SyntheticModule(Object.keys(imports[name]), function() {
        for (const [key, value] of Object.entries(imports[name])) this.setExport(key, value);
      }, { context: ctx });
    });
    await mod.evaluate();
    const plugin = mod.namespace.default;
    assert.equal(plugin.id, 'proactive-agent');
    assert.equal(plugin.name, 'Proactive Agent');
    const contributions = {};
    plugin.register({ rest, register(c) { contributions[c.area] = c; } });
    assert.equal(contributions['sidebar.nav'].data.path, '/proactive');
    assert.ok(contributions['sidebar.nav'].data.codicon);
    assert.equal(contributions.routes.data.path, '/proactive');
    root = contributions.routes.render;
  }

  await update();
  includes('backend unavailable');
  offline = false;
  await click('重试');
  includes('deepseek / deepseek-flash');
  includes('唯一专属 proactive 智能体');
  assert.ok(!visibleCopy().includes('立即评估'));
  assert.ok(!visibleCopy().includes('500,000'));
  assert.equal(calls.filter(c => c.path.startsWith('/pressure-history')).length, 0);
  assert.equal(nodes('input').filter(n => n.props.name === 'model').length, 0);
  const start = '一键初始化主动调度';
  const expected = {
    inherit_default_model: true,
    delivery: { delivery_target: state.delivery.delivery_target, dry_run: true },
    policy: { timezone: 'America/New_York', quiet_start: 22, quiet_end: 8, max_messages: 3,
      cycle_tokens: 500000, run_tokens: 120000, reserve_tokens: 30000 }, sources: { 'hermes-releases': true }
  };
  await fillForm(start);
  sent('/setup', 'POST', expected);
  assert.equal(nodes('div').find(n => n.props.role === 'alert').children[0], '私聊目标不可用');
  assert.ok(!visibleCopy().includes('hermes:api'));
  assert.equal(nodes('nav').length, 0);
  await toggle('继承 default 模型', false);
  await toggle('观察模式（仅记录推送）', false);
  assert.equal(nodes('input').find(n => n.props.name === 'delivery_target').props.required, true);
  await fillForm(start, { model: ' custom-model ', provider: ' custom-provider ', delivery_target: 'test:456',
    'source-hermes-releases': null, timezone: 'Europe/Paris', max_messages: '5' });
  sent('/setup', 'POST', { ...expected, inherit_default_model: false,
    delivery: { delivery_target: 'test:456', dry_run: false },
    policy: { ...expected.policy, timezone: 'Europe/Paris', max_messages: 5 }, sources: { 'hermes-releases': false }, model: 'custom-model', provider: 'custom-provider' });
  includes('重启一次 Gateway');
  assert.ok(!visibleCopy().includes(start));
  assert.equal(nodes('nav').length, 1);
  assert.equal(nodes('button').filter(n => n.props['aria-current'] === 'page')[0].children[0], '概览与压力');
  includes('Gateway 心跳活跃');
  includes('12,400 / 500,000');
  includes('待发队列 2 条');
  includes('下次释放 ');
  includes('run-41');
  assert.ok(nodes('div').some(n => n.props.className === 'pa-pool' && content(n).includes('好奇探索') && content(n).includes('向外 · 看世界与 RSS')));
  assert.ok(nodes('div').some(n => n.props.className === 'pa-pool' && content(n).includes('内省联结') && content(n).includes('向内 · 跨笔记与灵感碰撞')));
  assert.ok(nodes('div').some(n => n.props.className === 'pa-pool' && content(n).includes('前瞻协助') && content(n).includes('对事 · 结合对话提前避坑备料')));
  assert.ok(nodes('div').some(n => n.props.className === 'pa-pool' && content(n).includes('自然交流') && content(n).includes('对人 · 分享有趣发现与自然交流')));

  if (mode === 'desktop') assert.match(nodes('main')[0].props.className, /h-full overflow-y-auto/);
  assert.equal(nodes('circle').length, 1);
  const paths = nodes('path');
  assert.equal(paths.length, 2);
  assert.ok(paths.some(p => p.props.d.split('M').length === 3)); // No line across an absent member.
  assert.ok(nodes('line').some(n => n.props.strokeDasharray));
  nodes('svg')[0].props.onKeyDown({ key: 'End', preventDefault() {} });
  await update();
  includes('好奇探索 40');
  for (const range of ['12h', '24h', '7d', '48h']) {
    await click(range);
    if (range === '12h') includes('此时段尚无压力采样');
    sent('/pressure-history?hours=' + (range === '7d' ? 168 : parseInt(range)), 'GET');
  }
  await click('立即评估');
  sent('/control', 'POST', { action: 'tick' });
  assert.equal(nodes('button').find(n => content(n) === '调试触发一次').props.disabled, true);
  await click('停止当前运行');
  sent('/control', 'POST', { action: 'stop' });
  assert.equal(nodes('button').find(n => content(n) === '调试触发一次').props.disabled, false);
  await click('调试触发一次');
  sent('/control', 'POST', { action: 'wake_now' });
  await click('灵感看板');
  includes('研究发布记录');
  assert.equal(nodes('textarea').length, 0);
  await fillForm('新增灵感', { text: ' 新想法 ', tags: '技术,技术，发布' });
  sent('/ideas', 'POST', { text: '新想法', tags: ['技术', '发布'] });
  await click('编辑');
  await fillForm('保存编辑', { text: '新正文', tags: 'A,B' });
  sent('/ideas/2', 'PATCH', { text: '新正文', tags: ['A', 'B'] });
  for (const responsibility of [false, true]) {
    await click(responsibility ? '晋升用户责任' : '晋升探索');
    sent('/ideas/2/promote', 'POST', { is_user_responsibility: responsibility, keywords: [], rss_sources: [] });
  }
  await click('删除');
  sent('/ideas/2', 'DELETE');
  await click('事项与笔记');
  await fillForm('创建事项', { title: '新任务', responsibility: 'on', keywords: '发布', tags: 'T', sources: 'hermes-releases' });
  sent('/items', 'POST', { title: '新任务', is_user_responsibility: true, deadline: null,
    keywords: ['发布'], tags: ['T'], rss_sources: ['hermes-releases'] });
  await click('跟进发布');
  assert.ok(nodes('div').some(n => n.props.className === 'pa-note-finding'));
  await click('暂停事项');
  sent('/items/1/action', 'POST', { action: 'pause_item' });
  await click('等待休眠 (0)');
  includes('此分组暂无事项');
  await click('已结束 (1)');
  await click('已结项的发布调查');
  includes('结项后仍可读');
  assert.ok(!visibleCopy().includes('取消事项'));
  await click('推送与配置');
  includes('custom-provider / custom-model');
  await click('重新同步 default 配置到 proactive');
  sent('/setup', 'POST', { inherit_default_model: true });
  assert.ok(!visibleCopy().includes('重启一次 Gateway'));
  includes('deepseek / deepseek-flash');
  await click('切换为真实推送');
  sent('/config', 'PUT', { delivery: { dry_run: false } });
  includes("待整合 2 条 · 已整合 3 条");
  includes("主 Agent Cron 双向同步提示词模板");
  await click("从 default 继承记忆快照");
  sent("/inherit-memory", "POST", {});
  await toggle('hermes-releases', false);
  sent('/config', 'PUT', { sources: { 'hermes-releases': false } });
  await fillForm('添加 RSS 源', { name: 'custom-feed', url: 'https://example.com/feed.xml',
    exclude_keywords: 'canary, nightly', broad: null, high: 'on' });
  sent('/sources', 'POST', { name: 'custom-feed', url: 'https://example.com/feed.xml',
    broad: false, high: true, exclude_keywords: ['canary', 'nightly'], enabled: true });
  await click('删除');
  sent('/sources/hermes-releases', 'DELETE');
  nodes('select').find(n => content(n).includes('test:456')).props.onChange({ target: { value: 'test:456' } });
  await update();
  await fillForm('保存目标', {});
  sent('/config', 'PUT', { delivery: { delivery_target: 'test:456' } });
  nodes('input').find(n => n.props.name === 'tick_seconds').props.onChange({ target: { value: '90' } });
  await update();
  await fillForm('保存策略', {});
  sent('/config', 'PUT', { tick_seconds: 90 });
  await click('状态与日志');
  for (const text of ['兴趣样本', '知识样本', '复查项目', 'run-40', 'run.finished', '回合上限']) includes(text);
}
main().catch(e => { console.error(e); process.exitCode = 1; });
"""


class FrontendBundleTests(unittest.TestCase):
    def test_dashboard_manifest(self):
        manifest = json.loads((DASHBOARD / "manifest.json").read_text())
        expected = {
            "name": "proactive-agent", "label": "主动调度", "icon": "Activity",
            "tab": {"path": "/proactive", "position": "after:skills"},
            "entry": "dist/index.js", "css": "dist/style.css", "api": "plugin_api.py",
        }
        self.assertEqual({key: manifest[key] for key in expected}, expected)
        for key in ("entry", "css", "api"):
            self.assertTrue((DASHBOARD / manifest[key]).is_file(), manifest[key])

    def test_hermes_desktop_admission(self):
        validator = PLUGIN.parent / "hermes-agent/hermes_cli/plugin_validate_desktop.py"
        if validator.is_file():
            rules = runpy.run_path(str(validator))
        else:
            try:
                from hermes_cli import plugin_validate_desktop
            except ImportError:
                self.skipTest("Hermes Desktop admission validator unavailable")
            rules = vars(plugin_validate_desktop)
        self.assertEqual(rules["desktop_surface_hits"](PLUGIN), [])
        self.assertEqual(rules["desktop_surface_hits"](PLUGIN, rules["desktop_review_findings"]), [])

    @unittest.skipUnless(NODE, "Node.js required for syntax checks")
    def test_javascript_syntax(self):
        subprocess.run([NODE, "--check", str(WEB)], check=True)
        subprocess.run([NODE, "--input-type=module", "--check"], input=DESKTOP.read_bytes(), check=True)

    @unittest.skipUnless(NODE, "Node.js required for host render tests")
    def test_render_and_interactions(self):
        for mode, bundle in (("dashboard", WEB), ("desktop", DESKTOP)):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [NODE, "--no-warnings", "--experimental-vm-modules", "-e", HOST_SMOKE],
                    input=json.dumps({"mode": mode, "file": str(bundle), "state": STATE}),
                    text=True, capture_output=True, timeout=20, env={**os.environ, "TZ": "America/New_York"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
