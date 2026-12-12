"""Shared Web Dashboard and Desktop REST router for the active Hermes home."""
import importlib.util
import json
import subprocess
import sys
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from typing_extensions import TypedDict

# Hermes loads this file as a standalone module. Give sibling modules package-relative
# imports rooted at this particular installation (a process can serve multiple homes).
directory = Path(__file__).resolve().parents[1]
package = "_proactive_dashboard_" + sha256(str(directory).encode()).hexdigest()[:16]
if package not in sys.modules:
    spec = importlib.util.spec_from_file_location(package, directory / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[package] = module
    spec.loader.exec_module(module)
control = importlib.import_module(package + ".control")
setup = importlib.import_module(package + ".setup")
gateway_loop = importlib.import_module(package + ".gateway_loop")
Engine = importlib.import_module(package + ".engine").Engine
ledger = importlib.import_module(package + ".store")


class ContractRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def endpoint(request):
            try:
                return await handle(request)
            except RequestValidationError as exc:
                raise HTTPException(422, str(exc)) from exc
            except ledger.MissingRecord as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        return endpoint


router = APIRouter(route_class=ContractRoute)


@contextmanager
def opened(track: str | None = None, *, require_default: bool = False):
    prof = setup.profile()
    if require_default and prof != "default":
        raise HTTPException(403, "轨道管理仅允许在 default Profile 中执行")
    if prof != "default" and not setup.is_worker_profile(prof):
        raise HTTPException(403, "此面板仅供 default 和 proactive 使用")
    with ledger.Store(setup.root_home() / "plugin-data" / setup.PLUGIN) as root_store:
        store = root_store.for_track(track) if track and track != "general" else root_store
        yield store, Engine(store, control.policy(store))


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Idea(Body):
    text: str
    tags: list[str] = []
    origin: dict[str, Any] | None = None


class EditIdea(Body):
    text: str | None = None
    tags: list[str] | None = None


class Promotion(Body):
    is_user_responsibility: bool = False
    keywords: list[str] = []
    rss_sources: list[str] = []


class Item(Promotion):
    title: str
    is_user_responsibility: bool = True
    deadline: float | None = None
    tags: list[str] = []
    origin: dict[str, Any] | None = None


class ItemAction(Body):
    action: Literal["pause_item", "resume_item", "complete", "cancel"]


class SchedulerAction(Body):
    action: Literal["pause", "resume", "stop", "tick", "wake_now"]


class SourceCreate(Body):
    name: str
    url: str
    high: bool = False
    broad: bool = True
    exclude_keywords: list[str] = []
    enabled: bool = True


class SourceUpdate(Body):
    url: str | None = None
    high: bool | None = None
    broad: bool | None = None
    exclude_keywords: list[str] | None = None
    enabled: bool | None = None


class SetupPolicy(TypedDict, total=False):
    timezone: str
    quiet_start: int
    quiet_end: int
    max_messages: int
    cycle_tokens: int
    run_tokens: int
    reserve_tokens: int


class PolicyUpdate(SetupPolicy, total=False):
    mode: Literal["pressure", "heartbeat"]
    refractory_seconds: int
    active_limit: int
    idea_limit: int
    delivery_mode: Literal["inherit", "disabled", "silent", "dry_run", "live"]
    respect_quiet_hours: bool
    period_report: bool
    max_turns: int
    run_seconds: int


class Delivery(TypedDict, total=False):
    delivery_target: str | None
    dry_run: bool


RouteName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class SetupRequest(Body):
    model_config = ConfigDict(strict=True)
    inherit_default_model: bool = True
    model: RouteName | None = None
    provider: RouteName | None = None
    policy: SetupPolicy = Field(default_factory=dict)
    delivery: Delivery = Field(default_factory=dict)
    sources: dict[str, bool] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_route(self):
        if self.inherit_default_model and (self.model or self.provider):
            raise ValueError("自定义模型或 Provider 时请关闭继承 default 模型")
        if not self.inherit_default_model and not self.model:
            raise ValueError("请填写自定义模型名")
        return self


class Config(Body):
    policy: PolicyUpdate | None = None
    delivery: Delivery | None = None
    sources: dict[str, bool] | None = None
    tick_seconds: int | None = None


class TrackCreate(Body):
    id: str
    display_name: str
    purpose: str = ""
    guidance: str = ""
    motives: list[str] = []
    policy: PolicyUpdate = Field(default_factory=dict)
    model: str | None = None
    provider: str | None = None
    system_prompt: str | None = None


class TrackUpdate(Body):
    display_name: str | None = None
    purpose: str | None = None
    guidance: str | None = None
    motives: list[str] | None = None
    policy: PolicyUpdate | None = None
    model: str | None = None
    provider: str | None = None
    system_prompt: str | None = None


class SyncDrop(Body):
    summary: str
    source: str = "api"
    source_kind: str | None = None
    event_id: str | None = None
    idempotency_key: str | None = None
    track_id: str | None = None
    origin: dict[str, Any] | None = None
    topics: list[str] = []
    ideas: list[str] = []
    memory_notes: list[str] = []
    last_user_active_at: float | str | None = None


class MemoryWrite(Body):
    content: str
    mode: Literal["replace", "append"] = "replace"


class ExportAck(Body):
    consumer: str
    track_id: str | None = None
    cursor: int | None = None


def manage(action, *, track: str | None = None, **args):
    with opened(track) as (store, engine):
        return control.manage(store, engine, action, **args)


@router.get("/state")
def state(track: str | None = None):
    with opened(track) as (store, engine):
        return control.state(store, engine)


@router.get("/tracks")
def list_tracks():
    with opened() as (store, _):
        return {"tracks": control.list_tracks(store)}


@router.post("/tracks")
def create_track(body: TrackCreate):
    with opened(require_default=True) as (store, _):
        return control.create_track(
            store,
            id=body.id,
            display_name=body.display_name,
            purpose=body.purpose,
            guidance=body.guidance,
            motives=body.motives,
            policy_config=dict(body.policy),
            model=body.model,
            provider=body.provider,
            system_prompt=body.system_prompt,
        )


@router.patch("/tracks/{track_id}")
def update_track(track_id: str, body: TrackUpdate):
    fields = body.model_dump(exclude_unset=True)
    with opened(require_default=True) as (store, _):
        return control.update_track(
            store,
            track_id,
            display_name=fields.get("display_name"),
            purpose=fields.get("purpose"),
            guidance=fields.get("guidance"),
            motives=fields.get("motives"),
            policy_config=fields.get("policy"),
            model=fields.get("model"),
            provider=fields.get("provider"),
            system_prompt=fields.get("system_prompt"),
            model_set="model" in fields,
            provider_set="provider" in fields,
        )


@router.post("/tracks/{track_id}/pause")
def pause_track(track_id: str):
    with opened(require_default=True) as (store, _):
        return control.pause_track(store, track_id)


@router.post("/tracks/{track_id}/resume")
def resume_track(track_id: str):
    with opened(require_default=True) as (store, _):
        return control.resume_track(store, track_id)


@router.post("/tracks/{track_id}/archive")
def archive_track(track_id: str):
    with opened(require_default=True) as (store, _):
        return control.archive_track(store, track_id)


@router.post("/tracks/{track_id}/unarchive")
def unarchive_track(track_id: str):
    with opened(require_default=True) as (store, _):
        return control.unarchive_track(store, track_id)


@router.post("/tracks/{track_id}/wake")
def wake_track(track_id: str):
    return scheduler(SchedulerAction(action="wake_now"), track=track_id)


@router.post("/setup")
def initialize(body: SetupRequest):
    values = body.model_dump(include={"policy", "delivery", "sources"})
    with opened() as (store, engine):
        result = setup.apply_setup(store, engine, values, model=body.model, provider=body.provider)
        started = gateway_loop.start_if_online(store)
    return {**result, "gateway_started": started, "needs_gateway_restart": not started}


@router.get("/pressure-history")
def pressure_history(hours: int = Query(48, gt=0, le=168), track: str | None = None):
    with opened(track) as (_, engine):
        return engine.pressure_history(hours)


@router.get("/items/{item_id}/note")
def note(item_id: int, track: str | None = None):
    return manage("note", track=track, item_id=item_id)


@router.post("/ideas")
def add_idea(body: Idea, track: str | None = None):
    return manage("add_idea", track=track, **body.model_dump())


@router.patch("/ideas/{idea_id}")
def edit_idea(idea_id: int, body: EditIdea, track: str | None = None):
    if any(value is None for value in body.model_dump(exclude_unset=True).values()):
        raise ValueError("text and tags must have values")
    return manage("update_idea", track=track, idea_id=idea_id, **body.model_dump())


@router.delete("/ideas/{idea_id}")
def delete_idea(idea_id: int, track: str | None = None):
    return manage("delete_idea", track=track, idea_id=idea_id)


@router.post("/ideas/{idea_id}/promote")
def promote(idea_id: int, body: Promotion, track: str | None = None):
    return manage("promote_idea", track=track, idea_id=idea_id, **body.model_dump())


@router.post("/items")
def add_item(body: Item, track: str | None = None):
    with opened(track) as (store, _):
        return {"id": store.create_item(**body.model_dump())}


@router.post("/items/{item_id}/action")
def item_action(item_id: int, body: ItemAction, track: str | None = None):
    return manage(body.action, track=track, item_id=item_id)


@router.post("/control")
def scheduler(body: SchedulerAction, track: str | None = None):
    if body.action not in ("tick", "wake_now"):
        result = manage(body.action)
    else:
        with opened(track) as (store, engine):
            if not store.get("initialized"):
                raise HTTPException(409, "请先在面板中点击「一键初始化主动调度」")
            if body.action == "wake_now":
                try:
                    control.check_wake_ready(store, engine)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
                if gateway_loop.request_wake(store, track_id=store.track_id):
                    result = {"queued": True} if store.track_id == "general" else {"queued": True, "track_id": store.track_id}
                else:
                    cli_args = ["-p", setup.WORKER, "proactive", "wake-now"]
                    if store.track_id != "general":
                        cli_args.extend(["--track", store.track_id])
                    cmd = setup.hermes_argv(cli_args)
                    proc = subprocess.run(cmd, capture_output=True, text=True)
                    if proc.returncode:
                        raise HTTPException(409, "调试触发失败，请查看最近运行与事件")
                    result = json.loads(proc.stdout)
            elif gateway_loop.request_tick(store):
                result = {"queued": True}
            else:
                cmd = setup.hermes_argv(["-p", setup.WORKER, "proactive", "tick"])
                proc = subprocess.run(cmd, capture_output=True, text=True)
                if proc.returncode:
                    raise HTTPException(409, "单步心跳失败，请查看最近运行与事件")
                result = json.loads(proc.stdout)
    return {"applied": body.action, "result": result}


@router.put("/config")
def configure(body: Config, track: str | None = None):
    values = body.model_dump(exclude_unset=True)
    if any(group is None for group in values.values()):
        raise ValueError("configuration fields must have values")
    with opened(track) as (store, engine):
        return control.update_config(store, engine, values)


@router.post("/sync-inbox")
def push_sync(body: SyncDrop, track: str | None = None):
    data = body.model_dump(exclude_none=True)
    if track and "track_id" not in data:
        data["track_id"] = track
    return manage("push_sync", track=track, **data)


@router.get("/memory")
def memory_read(
    name: str | None = None,
    since: str | None = None,
    query: str | None = None,
    limit: int = 30,
    track: str | None = None,
):
    return manage("memory_read", track=track, name=name, since=since, query=query, limit=limit)


@router.put("/memory/{name}")
def memory_write(name: str, body: MemoryWrite, track: str | None = None):
    return manage("memory_write", track=track, name=name, **body.model_dump())


@router.get("/export")
def export(
    since: str | None = None,
    ack: bool = False,
    track: str | None = None,
    consumer: str | None = None,
    cursor: int | None = None,
    limit: int = 200,
):
    return manage(
        "export_since",
        track=track,
        since=since,
        ack=ack,
        consumer=consumer,
        cursor=cursor,
        limit=limit,
    )


@router.post("/export/ack")
def export_ack(body: ExportAck, track: str | None = None):
    data = body.model_dump(exclude_none=True)
    if track and "track_id" not in data:
        data["track_id"] = track
    return manage("ack_export", track=track, **data)


@router.post("/inherit-memory")
def inherit():
    return manage("inherit_memory")


@router.post("/sources")
def add_source(body: SourceCreate, track: str | None = None):
    return manage("add_source", track=track, **body.model_dump())


@router.patch("/sources/{name}")
def update_source(name: str, body: SourceUpdate, track: str | None = None):
    values = body.model_dump(exclude_unset=True)
    if not values or any(value is None for value in values.values()):
        raise ValueError("source fields must have values")
    return manage("update_source", track=track, name=name, **values)


@router.delete("/sources/{name}")
def delete_source(name: str, track: str | None = None):
    return manage("delete_source", track=track, name=name)
