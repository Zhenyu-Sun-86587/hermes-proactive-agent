"""Provision the dedicated profile and its gateway startup hook from default."""
import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from hermes_cli.config import split_model_config_default
from hermes_constants import get_default_hermes_root, get_hermes_home
from hermes_yaml import safe_dump, safe_load

from .engine import Policy
from .rss import SOURCES

PLUGIN = "proactive-agent"
WORKER = "proactive"
SYNC = ("sync_default_memory", "sync_default_conversation", "share_knowledge_to_default")
HOOK = '''import asyncio
import sys

async def handle(event_type, context):
    global loop
    loop = asyncio.get_running_loop()
    sys.modules["proactive_agent_started_gateway"] = sys.modules[__name__]
    lifecycle = sys.modules.get("proactive_agent_gateway_lifecycle")
    if lifecycle is not None:
        lifecycle.start()
'''


def root_home():
    return get_default_hermes_root(home=get_hermes_home())


def profile():
    home = get_hermes_home().resolve()
    root = root_home().resolve()
    return "default" if home == root else home.name if home.parent == root / "profiles" else None


def hermes_argv(args):
    """Resolve a runnable Hermes CLI argv; Docker images omit .hermes/bin/hermes."""
    from hermes_cli.chat_launch import hermes_command
    command = hermes_command(args)
    if command and Path(command[0]).is_file():
        return command
    for candidate in (shutil.which("hermes"), str(Path(sys.executable).with_name("hermes"))):
        if candidate and Path(candidate).is_file():
            return [candidate, *args]
    return [sys.executable, "-m", "hermes_cli.main", *args]


def channel_types(root):
    directory = root / "channel_directory.json"
    if not directory.is_file():
        return {}
    platforms = json.loads(directory.read_text())["platforms"]
    found = {}
    for platform, channels in platforms.items():
        for channel in channels:
            chat = str(channel["id"])
            thread = channel.get("thread_id")
            if thread and not chat.endswith(":" + str(thread)):
                chat += ":" + str(thread)
            found[f"{platform}:{chat}"] = channel.get("type")
    return found


def targets(root):
    return sorted(name for name, kind in channel_types(root).items() if kind == "dm")


def validate_delivery(root, target, dry_run):
    if target:
        if not re.fullmatch(r"[a-z][a-z0-9_]*:[^:\s#]+(?::[^:\s#]+)?", target):
            raise ValueError("expected platform:private-chat-id[:thread-id]")
        known = channel_types(root)
        chat = ":".join(target.split(":")[:2])
        if known.get(target, known.get(chat, "dm")) != "dm":
            raise ValueError("推送目标必须是私聊")
    if not dry_run and not target:
        raise ValueError("live delivery requires a private chat target")


def add_options(parser, *, wizard=False):
    if wizard:
        parser.add_argument("--yes", action="store_true")
        parser.add_argument("--model")
        parser.add_argument("--provider")
    for key in SYNC:
        parser.add_argument("--" + key.replace("_", "-"), action=argparse.BooleanOptionalAction)
    parser.add_argument("--delivery-target", "--to")
    parser.add_argument("--delivery", choices=["dry-run", "live"])
    for key in ("quiet_start", "quiet_end", "cycle_tokens", "run_tokens", "reserve_tokens",
                "refractory_seconds", "max_messages", "tick_seconds"):
        parser.add_argument("--" + key.replace("_", "-"), type=int)
    parser.add_argument("--timezone")
    parser.add_argument("--mode", choices=["pressure", "heartbeat"])
    for source in SOURCES:
        parser.add_argument("--" + source, action=argparse.BooleanOptionalAction)


def options(args):
    fields = vars(args)
    delivery = {}
    if args.delivery is not None:
        delivery["dry_run"] = args.delivery == "dry-run"
    if args.delivery_target is not None:
        delivery["delivery_target"] = args.delivery_target or None
    result = dict(policy={k: fields[k] for k in Policy.__dataclass_fields__ if fields.get(k) is not None},
                  sync={k: fields[k] for k in SYNC if fields[k] is not None}, delivery=delivery,
                  sources={s: fields[s.replace("-", "_")] for s in SOURCES
                           if fields[s.replace("-", "_")] is not None})
    if args.tick_seconds is not None:
        result["tick_seconds"] = args.tick_seconds
    return result


def _atomic(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _config(home):
    path = home / "config.yaml"
    return (safe_load(path.read_text()) or {}) if path.is_file() else {}


def _model_route(config):
    route = config.get("model", {})
    route = dict(route) if isinstance(route, dict) else {"default": route}
    model, nested_provider = split_model_config_default(
        route.get("default") or route.get("model") or route.get("name"))
    for key in ("default", "model", "name"):
        route.pop(key, None)
    if model:
        route["default"] = model
    provider = route.get("provider")
    if nested_provider and provider in (None, "", "auto"):
        provider = nested_provider
    if provider or config.get("provider"):
        route["provider"] = provider or config["provider"]
    return route


def default_route_info(root):
    default = _model_route(_config(root))
    worker = _model_route(_config(root / "profiles" / WORKER))
    return {"default_model": default.get("default"), "default_provider": default.get("provider"),
            "worker_model": worker.get("default"), "worker_provider": worker.get("provider")}


def _enable(config):
    plugins = config.setdefault("plugins", {})
    enabled = plugins.setdefault("enabled", [])
    if PLUGIN not in enabled:
        enabled.append(PLUGIN)
    if PLUGIN in plugins.get("disabled", []):
        plugins["disabled"].remove(PLUGIN)


def _write_config(home, config):
    _atomic(home / "config.yaml", safe_dump(config, allow_unicode=True, sort_keys=False).encode())


def _install(root, model, provider):
    from gateway.config import Platform
    from .tracks import deepseek_review_task

    worker = root / "profiles" / WORKER
    (worker / "plugins").mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parent
    for home in (root, worker):
        plugins = home / "plugins"
        plugins.mkdir(exist_ok=True)
        link = plugins / PLUGIN
        if not link.exists():
            link.symlink_to(source, target_is_directory=True)
        elif link.resolve() != source:
            raise ValueError(f"conflicting plugin installation at {link}")
    default = _config(root)
    config = _config(worker)
    for key in ("providers", "custom_providers", "fallback_providers", "fallback_model", "web",
                "web_search", "search"):
        if key in default:
            config[key] = default[key]
        else:
            config.pop(key, None)
    route = _model_route(default)
    if model:
        route["default"] = model
    if provider and provider != route.get("provider"):
        route = {"default": route.get("default"), "provider": provider}
    if route:
        config["model"] = route
    else:
        config.pop("model", None)
    # Shared .env credentials must not start duplicate messaging adapters under the worker.
    platforms = {p.value for p in Platform if p != Platform.LOCAL} | set(default.get("platforms", {}))
    for name in sorted(platforms - {"local"}):
        config.setdefault("platforms", {}).setdefault(name, {})["enabled"] = False
    _enable(config)
    config.setdefault("tools", {})["tool_search"] = {"enabled": "off"}
    config.setdefault("memory", {})["nudge_interval"] = 0
    config.setdefault("compression", {})["enabled"] = False
    auxiliary = config.setdefault("auxiliary", {})
    auxiliary.setdefault("title_generation", {})["model_upgrade_enabled"] = False
    auxiliary.setdefault("background_review", {})["enabled"] = False
    task = deepseek_review_task(config)
    if task is not None:
        extra = auxiliary.setdefault("proactive_housekeeping", {}).setdefault("extra_body", {})
        extra.setdefault("max_tokens", 1500)
        if not task.get("reasoning_effort") and "reasoning" not in extra:
            extra.setdefault("thinking", {"type": "disabled"})
    _write_config(worker, config)
    env = root / ".env"
    _atomic(worker / ".env", env.read_bytes() if env.is_file() else b"")
    if (PLUGIN not in default.get("plugins", {}).get("enabled", [])
            or PLUGIN in default.get("plugins", {}).get("disabled", [])):
        _enable(default)
        _write_config(root, default)
    hook = root / "hooks" / "proactive-agent-autostart"
    hook.mkdir(parents=True, exist_ok=True)
    _atomic(hook / "handler.py", HOOK.encode())
    _atomic(hook / "HOOK.yaml", b"name: proactive-agent-autostart\nevents: ['gateway:startup']\n")


def _sole_target(available):
    return available[0] if len(available) == 1 else None


def apply_setup(store, engine, values, *, model=None, provider=None):
    from .control import update_config

    root = store.data_dir.parents[1]
    with store.transaction():
        delivery = dict(values.get("delivery", {}))
        if not store.get("initialized") and "delivery_target" not in delivery:
            delivery["delivery_target"] = _sole_target(targets(root))
        update_config(store, engine, {**values, "delivery": delivery})
        _install(root, model, provider)
        for key in SYNC:
            store.set(key, store.get(key, True))
        store.set("worker_profile", WORKER)
        store.set("initialized", True)
        return dict(initialized=True, worker_profile=WORKER, dry_run=store.get("dry_run", True))


def run(store, engine, args):
    values = options(args)
    model, provider = args.model, args.provider
    if not args.yes:
        from hermes_cli.setup import prompt, prompt_choice, prompt_yes_no

        if not model and prompt_choice("后台模型", ["继承 default", "自定义模型"]):
            model = prompt("模型名")
            provider = prompt("Provider", default=provider or "auto")
        labels = ("只读同步 default 的 USER.md 和 MEMORY.md", "只读同步 default 最近日常对话",
                  "在 default 会话中引用复核知识")
        for key, label in zip(SYNC, labels):
            values["sync"].setdefault(key, store.get(key, True))
            values["sync"][key] = prompt_yes_no(label, default=values["sync"][key])
        available = targets(store.data_dir.parents[1])
        suggested = store.get("delivery_target") if store.get("initialized") else _sole_target(available)
        target = values["delivery"].get("delivery_target", suggested)
        choices = [None, *sorted(set(available) | ({target} if target else set()))]
        index = prompt_choice("default 的私聊推送目标", [c or "暂不绑定" for c in choices],
                              default=choices.index(target))
        values["delivery"]["delivery_target"] = choices[index]
        dry = values["delivery"].get("dry_run", store.get("dry_run", True))
        values["delivery"]["dry_run"] = prompt_yes_no("观察模式（仅记录推送）", default=dry)
        for key, label in (("cycle_tokens", "每天 Token 预算"), ("run_tokens", "单轮预算"),
                           ("reserve_tokens", "内务预留"), ("timezone", "时区"),
                           ("quiet_start", "勿扰开始小时"), ("quiet_end", "勿扰结束小时"),
                           ("max_messages", "24 小时推送上限")):
            value = values["policy"].get(key, getattr(engine.policy, key))
            values["policy"][key] = type(value)(prompt(label, default=str(value)))
        for name, enabled in engine.snapshot()["sources"].items():
            values["sources"][name] = prompt_yes_no(f"启用 {name}", default=values["sources"].get(name, enabled))
    return apply_setup(store, engine, values, model=model, provider=provider)
