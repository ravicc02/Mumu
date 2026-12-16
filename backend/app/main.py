from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
import httpx

from .config import migrate_database_filename, settings
from .data_layout import upgrade_layout
from .model_usage import PricingRule
from .data_backups import (
    BackupPolicy, DataBackupRequest, automatic_backup,
    create_backup as _create_backup, verify_backup as _verify_backup,
    restore_backup as _restore_backup,
)
from .preferences import PreferencesUpdate, AccountSchedule, load_preferences, collection_interval_seconds
from .onboarding import OnboardingUpdate, complete_onboarding, load_onboarding
from .services.assignments.automation import save_preferences, record_discovery, pending_assignments, mark_pending, automation_status
from .services.assignments.automation_groups import (
    ALL_DAY_WINDOW,
    create_group as create_assignment_auto_group_record,
    course_catalog as assignment_auto_group_course_catalog,
    delete_group as delete_assignment_auto_group_record,
    get_group as get_assignment_auto_group_record,
    list_groups as list_assignment_auto_groups,
    mark_item as mark_assignment_auto_group_item,
    mark_scan_finished as finish_assignment_auto_group_scan,
    mark_scan_started as start_assignment_auto_group_scan,
    migrate_legacy_schedules,
    pending_items as pending_assignment_auto_group_items,
    public_group as public_assignment_auto_group,
    record_discovery as record_assignment_auto_group_discovery,
    recover_auto_retry_items,
    scan_due as assignment_auto_group_due,
    update_group as update_assignment_auto_group_record,
)
from .services.assignments.retry_policy import retryable_before_submission
from .db import ActiveJobConflict, Database
from .version import __version__
from .events import event_hub
from .product import PRODUCT_NAME
from .services.platforms import platform_registry
from .services.platforms.catalog import platform_spec, platform_url, require_business
from .services.accounts import auth as platform_auth
from .services.accounts import concurrency
from .services.runtime.profile_cache import prune_accounts
from .services.tasks.runner import (
    capture_job_snapshot,
    close_preserved_sessions,
    continue_job_intervention,
    finish_job_intervention,
    focus_job_browser,
    job_browser_state,
    job_live_browser,
    pause_job,
    prepare_job_retry,
    resume_job,
    review_job_submission,
    start_job,
    stop_job,
    shutdown_running_jobs,
)
from .services.tasks.state import annotate_queues
from .services.notifications.delivery import (
    enqueue_completion_notification,
    notification_preferences,
    notification_examples,
)
from .services.notifications.collection import initialize_baseline, ledger_key, notify_new_assignments
from .services.notifications import weixin as weixin_connector
from .services.notifications import weixin_channel as weixin_channel_service
from .services.assignments import chaoxing
from .services.assignments.readiness import direct_answerable, execution_block
from .services.runtime.preview import preview_manager
from .services.agents.config import (
    load_agent_model_config,
    _store_config,
    resolve_provider_secret,
    save_agent_model_config,
    save_multi_provider_config,
)
from .services.agents.gateway import ModelGateway
from .services.agents.assistant import MumuAssistant
from .services.agents.responder import GatewayAssistantResponder
from .services.agents.authorization import AuthorizationService
from .services.agents.eventing import IncidentCenter, OutboxService
from .services.agents.memory import MemoryService
from .services.agents.orchestrator import TaskOrchestrator
from .services.agents.secrets import SecretStoreError
from .services.agents.workspace import TaskWorkspace
from .services.learning.service import LearningService
from .services.learning.routes import learning_router
from .services.attendance.service import AttendanceService
from .services.attendance.routes import attendance_router
from .services.attendance.relay import (
    OFFICIAL_RELAY_BASE_URL,
    RELAY_MODE_CUSTOM,
    RELAY_MODE_OFFICIAL,
    RemoteShareGateway,
)
from .services.runtime.stream import BrowserTickets, serve_browser
from .diagnostics.logging import configure_logging
from .diagnostics.routes import diagnostic_router, install_request_diagnostics


settings.ensure_directories()
migrate_database_filename(settings.data_root)
configure_logging(settings)
logger = logging.getLogger("mumu")
database = Database(settings)
learning_service = LearningService(lambda: database, settings, event_hub, settings_provider=lambda: effective_settings())
orchestrator = TaskOrchestrator(
    lambda: database,
    lambda: effective_settings(),
    assignment_starter=lambda job_id, runtime_settings: start_job(
        database,
        event_hub,
        runtime_settings,
        job_id,
    ),
    learning_starter=lambda run_id: learning_service._launch_run(run_id),
    candidate_guard=lambda kind, row: orchestration_guard(kind, row),
)
learning_service.orchestrator = orchestrator
mumu_assistant = MumuAssistant(
    lambda: database,
    lambda: effective_settings(),
    learning_service=learning_service,
    orchestrator=orchestrator,
    general_responder=GatewayAssistantResponder(
        lambda: database,
        lambda: effective_settings(),
    ),
)
weixin_channel = weixin_channel_service.WeixinChannel(
    lambda: database,
    mumu_assistant,
)
attendance_service = AttendanceService(lambda: database)
attendance_gateway = RemoteShareGateway(attendance_service, '', '')
job_browser_tickets = BrowserTickets()


def job_payload(job: dict[str, Any]) -> dict[str, Any]:
    all_jobs = annotate_queues([job_browser_state(item) for item in database.list_jobs()])
    return next((item for item in all_jobs if item["id"] == job["id"]), job_browser_state(job))


_scheduled_collection_tasks: dict[str, asyncio.Task] = {}
_assignment_group_scan_tasks: dict[str, asyncio.Task] = {}
# 单次采集的整体上限。超过后中止，避免浏览器通道卡住时占用账号与采集锁。
COLLECTION_TIMEOUT_SECONDS = 600
GROUP_COLLECTION_MAX_AGE_SECONDS = 300


def assignment_collection_lock(account_id: str) -> asyncio.Lock:
    return concurrency.collection_lock(concurrency.KIND_ASSIGNMENT_COLLECTION, account_id)


def learning_collection_lock(account_id: str) -> asyncio.Lock:
    return concurrency.collection_lock(concurrency.KIND_LEARNING_COLLECTION, account_id)


def collection_due(account: dict[str, Any]) -> bool:
    if not account.get("auto_collect_enabled"):
        return False
    last_collection = account.get("last_collection_at")
    if not last_collection:
        return True
    try:
        last = datetime.fromisoformat(last_collection)
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - last >= timedelta(seconds=collection_interval_seconds(account))


def current_academic_year() -> int:
    today = datetime.now()
    return today.year if today.month >= 8 else today.year - 1


async def collect_scheduled_account(account_id: str) -> None:
    try:
        await perform_collection(account_id, current_academic_year(), scheduled=True)
        logger.info("Scheduled collection completed for account %s", account_id)
    except Exception:
        logger.exception("Scheduled collection failed for account %s", account_id)


async def schedule_due_collections() -> None:
    limit = load_preferences(database).system.collection_concurrency
    for account in database.list_accounts():
        if len(_scheduled_collection_tasks) >= limit:
            break
        if (not platform_spec(account["platform"])["assignments"]
                or account["id"] in _scheduled_collection_tasks or account["status"] != "ready"
                or not collection_due(account)
                or concurrency.collection_busy(concurrency.KIND_ASSIGNMENT_COLLECTION, account["id"])
                or platform_login_in_progress(account["id"])
                or attendance_service.active(account["id"])):
            continue
        task = asyncio.create_task(collect_scheduled_account(account["id"]))
        _scheduled_collection_tasks[account["id"]] = task
        task.add_done_callback(lambda finished, identifier=account["id"]: _scheduled_collection_tasks.pop(identifier, None))


async def run_collection_scheduler() -> None:
    try:
        await asyncio.sleep(15)
        while True:
            try:
                await dispatch_automatic_assignments()
                await dispatch_assignment_group_items()
                await schedule_due_collections()
                await schedule_due_assignment_groups()
            except Exception:
                logger.exception("Automatic scheduler tick failed")
            await asyncio.sleep(1)
    finally:
        pending = [
            *_scheduled_collection_tasks.values(),
            *_assignment_group_scan_tasks.values(),
        ]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        _scheduled_collection_tasks.clear()
        _assignment_group_scan_tasks.clear()


async def run_job_health_monitor() -> None:
    await asyncio.sleep(15)
    while True:
        incidents = current_incident_center()
        recipients = [
            user["external_user_id"]
            for user in AuthorizationService(database).list_users("weixin")
            if user["enabled"]
        ]
        for job in database.stale_running_jobs(120):
            event = database.add_event(
                job["id"],
                "stalled",
                "任务超过 2 分钟未收到心跳，可能已卡住",
                {
                    "last_heartbeat_at": job.get("last_heartbeat_at"),
                    "account_name": job.get("account_name"),
                },
            )
            await event_hub.publish(job["id"], event)
            incidents.open(
                dedupe_key=f"job-stalled:{job['id']}",
                severity="warning",
                title="任务长时间没有进展",
                details=(
                    f"任务 {job['id'][:8]} 超过 2 分钟未更新心跳。"
                ),
                source_ref=f"job:{job['id']}",
                next_action="打开任务详情检查浏览器和最新日志。",
                recipients=recipients,
            )
        open_incidents = incidents.list(status="open", limit=500)
        for incident in open_incidents:
            if not str(incident["dedupe_key"]).startswith("job-stalled:"):
                continue
            job_id = str(incident["dedupe_key"]).removeprefix("job-stalled:")
            try:
                job = database.get_job(job_id)
                recovered = job["status"] != "running"
            except KeyError:
                recovered = True
            if recovered:
                incidents.resolve(
                    incident["dedupe_key"],
                    details="任务已离开运行状态，事故自动关闭。",
                    recipients=recipients,
                )

        with database.connect() as connection:
            provider_rows = connection.execute(
                "SELECT * FROM model_provider_health ORDER BY provider_id"
            ).fetchall()
        unhealthy = {
            row["provider_id"]
            for row in provider_rows
            if row["state"] != "closed"
        }
        for row in provider_rows:
            if row["state"] == "closed":
                continue
            incidents.open(
                dedupe_key=f"provider-circuit:{row['provider_id']}",
                severity=(
                    "critical"
                    if int(row["consecutive_failures"] or 0) >= 5
                    else "warning"
                ),
                title="模型上游不可用",
                details=(
                    f"模型服务 {row['provider_id']} 已进入"
                    f" {row['state']} 状态，连续失败 "
                    f"{row['consecutive_failures']} 次。"
                ),
                source_ref=f"provider:{row['provider_id']}",
                next_action="等待冷却、检查上游状态或启用兼容模型。",
                recipients=recipients,
            )
        for incident in open_incidents:
            prefix = "provider-circuit:"
            if not str(incident["dedupe_key"]).startswith(prefix):
                continue
            provider_id = str(incident["dedupe_key"]).removeprefix(prefix)
            if provider_id not in unhealthy:
                incidents.resolve(
                    incident["dedupe_key"],
                    details="模型上游已恢复。",
                    recipients=recipients,
                )
        await asyncio.sleep(15)


async def run_memory_maintenance() -> None:
    await asyncio.sleep(60)
    while True:
        try:
            preferences = load_preferences(database).system
            current_memory_service().prune(
                conversation_retention_days=preferences.conversation_retention_days,
                memory_retention_days=preferences.memory_retention_days,
            )
        except Exception:
            logger.exception("Agent memory maintenance failed")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(_: FastAPI):
    pause_background = os.environ.get('MUMU_PAUSE_BACKGROUND') == '1'
    database.initialize()
    restore_request = settings.data_root / "pending-restore.json"
    if restore_request.exists():
        payload = json.loads(restore_request.read_text(encoding="utf-8"))
        _restore_backup(settings.data_root, database, payload["backup_id"])
        restore_request.unlink()
        logger.info("数据恢复已在后台服务启动前完成")
    upgrade_layout(settings.data_root)
    asyncio.create_task(asyncio.to_thread(prune_accounts, settings.accounts_root))
    migrate_legacy_schedules(database)
    load_agent_model_config(database, settings)
    database.mark_interrupted_jobs()
    learning_service.initialize()
    orchestrator.recover()
    attendance_service.initialize()
    relay_settings = database.get_setting('attendance_relay', {}) or {}
    configured_base = (
        str(relay_settings.get('base_url') or settings.attendance_share_base_url or '')
        .strip()
        .rstrip('/')
    )
    configured_secret = str(
        relay_settings.get('admin_secret')
        or settings.attendance_share_admin_secret
        or ''
    ).strip()
    relay_mode = str(relay_settings.get('mode') or '').strip().lower()
    if relay_mode not in {RELAY_MODE_OFFICIAL, RELAY_MODE_CUSTOM}:
        relay_mode = (
            RELAY_MODE_CUSTOM
            if configured_base and configured_base != OFFICIAL_RELAY_BASE_URL
            else RELAY_MODE_OFFICIAL
        )
    if os.environ.get('MUMU_HOSTED_MODE') == 'signed-in':
        attendance_gateway.set_official_session(
            os.environ.get('MUMU_HOSTED_USER', ''), os.environ.get('MUMU_HOSTED_TOKEN', ''),
        )
    else:
        attendance_gateway.set_official_session('', '')
    if relay_mode == RELAY_MODE_OFFICIAL:
        configured_secret = ''
        if 'admin_secret' in relay_settings or relay_settings.get('base_url'):
            database.set_setting('attendance_relay', {'mode': RELAY_MODE_OFFICIAL})
    elif OFFICIAL_RELAY_BASE_URL and configured_base == OFFICIAL_RELAY_BASE_URL:
        # 旧版允许将官方地址填入自定义配置。切换协议后清除这项旧配置。
        relay_mode, configured_secret = RELAY_MODE_OFFICIAL, ''
        database.set_setting('attendance_relay', {'mode': RELAY_MODE_OFFICIAL})
    await attendance_gateway.configure(
        OFFICIAL_RELAY_BASE_URL if relay_mode == RELAY_MODE_OFFICIAL else configured_base,
        configured_secret,
        mode=relay_mode,
    )
    if not pause_background:
        await attendance_service.start_background()
        if attendance_service.store.has_live_shares() or attendance_service.store.has_live_qr_groups():
            try: await attendance_gateway.ensure_started()
            except ValueError: logger.warning('Attendance share gateway could not resume',exc_info=True)
    database.diagnostics.prune()
    memory_preferences = load_preferences(database).system
    current_memory_service().prune(
        conversation_retention_days=memory_preferences.conversation_retention_days,
        memory_retention_days=memory_preferences.memory_retention_days,
    )
    try:
        _ensure_data_idle()
        automatic_backup(settings.data_root, database)
    except Exception:
        logger.exception("启动自动备份失败")
    health_monitor_task = asyncio.create_task(run_job_health_monitor())
    memory_maintenance_task = asyncio.create_task(run_memory_maintenance())
    tasks = [health_monitor_task, memory_maintenance_task]
    if not pause_background:
        from .services.accounts.identity import sync_legacy_chaoxing_identities
        tasks.extend(asyncio.create_task(worker) for worker in (
            run_collection_scheduler(), orchestrator.run_forever(),
            weixin_channel.run(), sync_legacy_chaoxing_identities(database),
        ))
        orchestrator.wake()
    else:
        logger.info('本次启动已暂停后台业务执行')
    logger.info("%s started", PRODUCT_NAME)
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await orchestrator.shutdown()
        await shutdown_running_jobs(database, event_hub)
        await learning_service.shutdown()
        await attendance_gateway.close()
        await attendance_service.shutdown()
        await platform_auth.shutdown()
        await close_preserved_sessions()
        await preview_manager.close()
        logger.info("%s stopped", PRODUCT_NAME)


app = FastAPI(title=PRODUCT_NAME, version=__version__, lifespan=lifespan)
app.include_router(diagnostic_router(lambda: database))
app.include_router(attendance_router(attendance_service, attendance_gateway, lambda activity: preview_manager.open_interactive(
    database, activity['account_id'], task_id='attendance-'+activity['id'],
    target_url='https://mobilelearn.chaoxing.com/widget/sign/pcStuSignController/preSign?activeId='+activity['upstream_id']+'&courseId='+activity['course_id']+'&classId='+activity['class_id'])))
from .services.educoder.routes import router as educoder_router
app.include_router(educoder_router(lambda: database, lambda identifier: ensure_collection_available(identifier, kind=concurrency.KIND_ASSIGNMENT_COLLECTION), assignment_collection_lock))
install_request_diagnostics(app, lambda: database, lambda: effective_settings())
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:5174",
        "http://127.0.0.1:5175",
        "http://localhost:5174",
        "http://127.0.0.1:8877",
        # 安装后的应用从 file:// 加载，Origin 为 null。
        "null",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class CreateAccountRequest(BaseModel):
    name: str = Field(default="", max_length=100)
    platform: str = "chaoxing"
    entry_url: str = Field(default="", max_length=2048)


class UpdateAccountRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class CreateJobRequest(BaseModel):
    assignment_id: str
    auto_submit: bool = False
    auto_evaluate: bool | None = None
    interactive: bool = True


class AssignmentAutoGroupWindow(BaseModel):
    days: list[int] = Field(
        default_factory=lambda: list(ALL_DAY_WINDOW["days"]),
        min_length=1,
        max_length=7,
    )
    start: str = Field(default=ALL_DAY_WINDOW["start"], pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(default=ALL_DAY_WINDOW["end"], pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")

    @field_validator("days")
    @classmethod
    def normalize_days(cls, value):
        days = sorted(set(int(day) for day in value))
        if not days or any(day < 1 or day > 7 for day in days):
            raise ValueError("星期必须在 1 至 7 之间")
        return days


class AssignmentAutoGroupRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    account_ids: list[str] = Field(min_length=1, max_length=100)
    course_filters: list[str] = Field(default_factory=list, max_length=20)
    windows: list[AssignmentAutoGroupWindow] = Field(default_factory=lambda: [AssignmentAutoGroupWindow()], min_length=1, max_length=20)
    auto_submit: bool = False
    enabled: bool = True


class AssignmentAutoGroupUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    account_ids: list[str] | None = Field(default=None, min_length=1, max_length=100)
    course_filters: list[str] | None = Field(default=None, max_length=20)
    windows: list[AssignmentAutoGroupWindow] | None = Field(default=None, min_length=1, max_length=20)
    auto_submit: bool | None = None
    enabled: bool | None = None


class AssignmentAutoGroupCourseRequest(BaseModel):
    account_ids: list[str] = Field(min_length=1, max_length=100)


class RetryJobRequest(BaseModel):
    auto_submit: bool | None = None
    auto_evaluate: bool | None = None


class ContinueJobRequest(BaseModel):
    auto_evaluate: bool | None = None


class TestWebhookRequest(BaseModel):
    message: str = "本地 AI 作业助手通知测试"


class ModelConfigRequest(BaseModel):
    provider_name: str = "ssh"
    # 多供应商保存只提交 providers 数组；单供应商兼容路径仍要求地址非空。
    base_url: str = ""
    api_key: str = ""
    models: list[str] = Field(default_factory=list)
    providers: list[dict[str, Any]] | None = None
    provider_id: str = ""
    api_format: str = "openai"
    use_responses_api: bool = False
    reasoning_effort: str | None = None
    roles: dict[str, list[str]] | None = None
    capabilities: dict[str, list[str]] | None = None
    max_concurrency: int = Field(default=2, ge=1, le=32)
    requests_per_minute: int = Field(default=30, ge=1, le=10000)
    tokens_per_minute: int = Field(default=0, ge=0)
    queue_limit: int = Field(default=50, ge=1, le=10000)
    cooldown_seconds: float = Field(default=30, ge=5, le=3600)


class WeixinStatusRequest(BaseModel):
    code: str
    verify_code: str = ""


class ChannelUserRequest(BaseModel):
    role: str = Field(pattern="^(viewer|operator|admin)$")
    account_scope: list[str] = Field(min_length=1)
    readonly_account_ids: list[str] = Field(default_factory=list)
    enabled: bool = True
    display_name: str | None = Field(default=None, max_length=160)


class NotificationPreferencesRequest(BaseModel):
    new_assignments_enabled: bool | None = None
    completion_enabled: bool | None = None


class CollectionScheduleRequest(BaseModel):
    enabled: bool | None = None
    interval_minutes: int | None = Field(default=None, ge=1, le=10080)
    interval_value: float | None = None
    interval_unit: str | None = None
    auto_execute: bool | None = None


class SubmissionVerificationRequest(BaseModel):
    status: str
    note: str = Field(default="", max_length=1000)


def get_model_config() -> dict[str, Any]:
    data_settings = getattr(database, "settings", settings)
    agent_config = load_agent_model_config(database, data_settings)
    if agent_config:
        providers = sorted(
            (item for item in agent_config.providers if item.enabled),
            key=lambda item: (item.priority, item.id),
        )
        if not providers:
            raise RuntimeError("没有启用的模型服务")
        provider = providers[0]
        models = [
            item.model
            for item in agent_config.models
            if item.provider_id == provider.id
        ]
        try:
            api_key = resolve_provider_secret(database, data_settings, provider)
        except SecretStoreError:
            api_key = ""
        return {
            "provider_name": provider.name,
            "base_url": provider.base_url,
            "api_key": api_key,
            "models": models,
            "reasoning_effort": agent_config.reasoning_effort,
            "roles": {
                role.value: [
                    agent_config.model(model_id).model
                    for model_id in route.models
                ]
                for role, route in agent_config.routes.items()
            },
            "capabilities": {
                item.model: sorted(
                    capability.value for capability in item.capabilities
                )
                for item in agent_config.models
                if item.provider_id == provider.id
            },
            "max_concurrency": provider.max_concurrency,
            "requests_per_minute": provider.requests_per_minute,
            "tokens_per_minute": provider.tokens_per_minute,
            "queue_limit": provider.queue_limit,
            "cooldown_seconds": provider.cooldown_seconds,
        }
    # 没有用户保存的模型配置时：仅当开发者显式通过 OPENAI_BASE_URL 等环境变量
    # 提供了地址时，才沿用该显式配置；否则返回真实空态，绝不凭内置默认值合成
    # 供应商、地址或模型。官方版强制 OPENAI_* 为空，因此不会吸入开发机配置。
    if settings.openai_base_url:
        return {
            "provider_name": "ssh" if "sshzyu" in settings.openai_base_url else "custom",
            "base_url": settings.openai_base_url,
            "api_key": settings.openai_api_key,
            "models": [settings.openai_model] if settings.openai_model else [],
            "reasoning_effort": settings.reasoning_effort,
            "roles": {},
            "capabilities": {},
            "max_concurrency": 2,
            "requests_per_minute": 30,
            "tokens_per_minute": 0,
            "queue_limit": 50,
            "cooldown_seconds": 30,
        }
    return {
        "provider_name": "",
        "base_url": "",
        "api_key": "",
        "models": [],
        "reasoning_effort": settings.reasoning_effort,
        "roles": {},
        "capabilities": {},
        "max_concurrency": 2,
        "requests_per_minute": 30,
        "tokens_per_minute": 0,
        "queue_limit": 50,
        "cooldown_seconds": 30,
    }


def model_providers_view() -> list[dict[str, Any]]:
    """返回供应商列表视图：顺序即全局回退顺序，第一个为默认供应商。"""
    data_settings = getattr(database, "settings", settings)
    agent_config = load_agent_model_config(database, data_settings)
    if not agent_config:
        if not settings.openai_base_url:
            return []
        return [
            {
                "id": "default",
                "name": "ssh" if "sshzyu" in settings.openai_base_url else "custom",
                "base_url": settings.openai_base_url,
                "api_format": "openai",
                "use_responses_api": False,
                "models": [settings.openai_model] if settings.openai_model else [],
                "api_key_configured": bool(settings.openai_api_key),
                "default": True,
                "enabled": True,
            }
        ]
    providers = sorted(
        agent_config.providers,
        key=lambda item: (item.priority, item.id),
    )
    result: list[dict[str, Any]] = []
    for index, provider in enumerate(providers):
        try:
            api_key = resolve_provider_secret(database, data_settings, provider)
        except SecretStoreError:
            api_key = ""
        result.append(
            {
                "id": provider.id,
                "name": provider.name,
                "base_url": provider.base_url,
                "api_format": provider.api_format,
                "use_responses_api": provider.use_responses_api,
                "models": [
                    item.model
                    for item in agent_config.models
                    if item.provider_id == provider.id
                ],
                "api_key_configured": bool(api_key),
                "default": index == 0,
                "enabled": provider.enabled,
            }
        )
    return result


def model_request_api_key(payload) -> str:
    """解析请求使用的密钥：显式提交优先，其次该供应商已保存的密钥。"""
    api_key = str(getattr(payload, "api_key", "") or "").strip()
    if api_key:
        return api_key
    data_settings = getattr(database, "settings", settings)
    provider_id = str(getattr(payload, "provider_id", "") or "").strip()
    if provider_id:
        agent_config = load_agent_model_config(database, data_settings)
        if agent_config:
            try:
                return resolve_provider_secret(
                    database,
                    data_settings,
                    agent_config.provider(provider_id),
                )
            except (KeyError, SecretStoreError):
                pass
    return get_model_config()["api_key"]


def current_memory_service() -> MemoryService:
    return MemoryService(
        database,
        getattr(database, "settings", settings),
    )


def current_incident_center() -> IncidentCenter:
    runtime_settings = effective_settings()
    outbox = OutboxService(database, runtime_settings)
    return IncidentCenter(database, outbox, runtime_settings)


def effective_settings() -> Any:
    config = get_model_config()
    weixin = database.get_setting("weixin_binding", {}) or {}
    return dataclasses.replace(
        settings,
        openai_base_url=config["base_url"],
        openai_api_key=config["api_key"],
        openai_model=(config.get("models") or [settings.openai_model])[0],
        openai_fallback_model=(
            (config.get("models") or [settings.openai_model])[1]
            if len(config.get("models") or []) > 1
            else settings.openai_fallback_model
        ),
        reasoning_effort=config.get("reasoning_effort", "high"),
        agent_max_steps=load_preferences(database).assignments.max_steps,
        weixin_bot_token=weixin.get("token", ""),
        weixin_user_id=weixin.get("user_id", ""),
        weixin_context_token=weixin.get("context_token", ""),
        weixin_base_url=weixin.get("base", settings.weixin_base_url),
    )


async def send_completion_notification(
    runtime_settings: Any,
    payload: dict[str, Any],
    *,
    preferences: dict[str, bool] | None = None,
) -> dict[str, bool]:
    return enqueue_completion_notification(
        database,
        runtime_settings,
        payload,
        preferences=preferences,
    )


def platform_login_in_progress(account_id):
    return chaoxing.login_in_progress(account_id) or platform_auth.login_in_progress(account_id)


def ensure_profile_available(account_id: str) -> None:
    if platform_login_in_progress(account_id):
        raise HTTPException(409, "该账号正在授权，请先完成登录")
    if concurrency.any_collection_busy(account_id):
        raise HTTPException(409, "该账号正在采集，请等待采集结束")


def ensure_collection_available(account_id: str, *, kind: str | None = None) -> None:
    """Guard a collection launch.

    ``kind`` selects which collection lock is checked/prevented from double
    running.  Without ``kind`` (account-level operations such as delete/login/
    refresh-session/data maintenance) any in-flight collection of the same
    account blocks, because those paths rebuild the shared authorization.
    """
    if attendance_service.active(account_id):
        raise HTTPException(409, '该账号正在采集或执行签到，请先在签到页面停止操作')
    if platform_login_in_progress(account_id):
        raise HTTPException(status_code=409, detail="该账号正在授权，请先完成或关闭登录浏览器")
    busy = concurrency.collection_busy(kind, account_id) if kind else concurrency.any_collection_busy(account_id)
    if busy:
        raise HTTPException(status_code=409, detail="该账号正在采集，请等待采集结束")


def ensure_account_idle(account_id: str) -> None:
    ensure_collection_available(account_id)
    learning = learning_service.active(account_id)
    if learning:
        raise HTTPException(status_code=409, detail=f"该账号正在处理网课「{learning['course_name']}」，请先在网课页面停止任务")
    if database.has_active_job(account_id):
        raise HTTPException(
            status_code=409,
            detail="该账号有排队或运行中的 Agent 任务，请等待任务结束或先停止任务",
        )


_DATA_SIZE_SKIP_NAMES = {"Cache", "Code Cache", "GPUCache", "ShaderCache", "cache", "__pycache__"}


def _directory_size(path: Path, *, include_cache: bool = False) -> int:
    if not path.exists() or path.is_symlink() or path.is_junction():
        return 0
    total = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if not include_cache and entry.name in _DATA_SIZE_SKIP_NAMES:
                    continue
                try:
                    if entry.is_symlink() or Path(entry.path).is_junction():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        total += _directory_size(Path(entry.path), include_cache=include_cache)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _table_exists(connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _data_stats(data_root: Path, db: Database) -> dict[str, Any]:
    data_root = Path(data_root).resolve()
    accounts_root = data_root / "accounts"
    account_sizes = {"browser": 0, "tasks": 0, "artifacts": 0, "attendance": 0}
    account_dirs = accounts_root.iterdir() if accounts_root.is_dir() else ()
    for account_dir in account_dirs:
        if not account_dir.is_dir() or account_dir.is_symlink():
            continue
        for name in account_sizes:
            account_sizes[name] += _directory_size(account_dir / name)

    with db.connect() as connection:
        counts = {
            "accounts": connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
            "assignments": connection.execute("SELECT COUNT(*) FROM assignments WHERE active=1").fetchone()[0],
            "tasks": connection.execute("SELECT COUNT(*) FROM jobs WHERE deleted_at IS NULL").fetchone()[0],
            "learning_runs": 0,
            "artifacts": connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0],
        }
        if _table_exists(connection, "learning_runs"):
            counts["learning_runs"] = connection.execute(
                "SELECT COUNT(*) FROM learning_runs WHERE deleted_at IS NULL"
            ).fetchone()[0]
        if _table_exists(connection, "learning_artifacts"):
            counts["artifacts"] += connection.execute(
                "SELECT COUNT(*) FROM learning_artifacts"
            ).fetchone()[0]

    try:
        database_size = db.path.stat().st_size
    except OSError:
        database_size = 0
    return {
        "sizes": {
            "database": database_size,
            "accounts": sum(account_sizes.values()),
            "logs": _directory_size(data_root / "logs"),
            "backups": _directory_size(data_root / "backups"),
            "accounts_breakdown": account_sizes,
        },
        "counts": counts,
    }


def _safe_remove_tree(path: Path, root: Path) -> int:
    resolved_root = root.resolve()
    if path.is_symlink() or path.is_junction() or not path.exists():
        raise ValueError("清理目标不能是链接或不存在的路径")
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root) or resolved == resolved_root:
        raise ValueError("清理路径不在数据目录内")
    released = _directory_size(path, include_cache=True)
    shutil.rmtree(path)
    return released


def _filesystem_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _active_data_state(db: Database) -> tuple[set[str], set[str]]:
    active_identifiers: set[str] = set()
    active_accounts: set[str] = set()
    for job in db.list_jobs(include_deleted=False):
        if job.get("status") in {"queued", "running", "paused", "stopping"} or job.get("browser_retained"):
            active_identifiers.add(str(job["id"]))
            active_accounts.add(str(job["account_id"]))
    with db.connect() as connection:
        if _table_exists(connection, "learning_runs"):
            rows = connection.execute(
                "SELECT id, account_id, status FROM learning_runs WHERE deleted_at IS NULL"
            ).fetchall()
            for row in rows:
                if row["status"] not in {"completed", "failed", "interrupted", "stopped", "cancelled"}:
                    active_identifiers.add(str(row["id"]))
                    active_accounts.add(str(row["account_id"]))
    return active_identifiers, active_accounts


def _ensure_data_idle() -> None:
    active_ids, _ = _active_data_state(database)
    if active_ids:
        raise HTTPException(409, "存在活动任务或保留浏览器：" + "、".join(sorted(active_ids)))
    for account in database.list_accounts():
        account_id = str(account["id"])
        if database.has_active_job(account_id):
            raise HTTPException(409, "存在运行中、暂停中或保留浏览器的任务，请先停止并关闭任务浏览器")
        if learning_service.active(account_id):
            raise HTTPException(409, "存在运行中的网课任务，请先停止网课任务")
        if attendance_service.active(account_id):
            raise HTTPException(409, "存在运行中的签到或采集，请先停止相关操作")
        if concurrency.any_collection_busy(str(account["id"])):
            raise HTTPException(409, "存在运行中的采集，请等待采集结束")
        if platform_login_in_progress(account_id):
            raise HTTPException(409, "存在进行中的账号授权，请先完成或关闭授权窗口")


def _optimize_data(data_root: Path, db: Database, scope: str, retention_days: int) -> dict[str, Any]:
    root = Path(data_root).resolve()
    cutoff = datetime.now(timezone.utc).timestamp() - max(1, retention_days) * 86400
    active_identifiers, active_accounts = _active_data_state(db)
    removed: list[dict[str, Any]] = []
    skipped: dict[str, int] = {}
    released = 0

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    def remove(path: Path, kind: str) -> None:
        nonlocal released
        try:
            current = path
            while current != root:
                if current.is_symlink() or current.is_junction() or not current.resolve().is_relative_to(root):
                    raise ValueError("清理目标不能经过链接或越界")
                current = current.parent
            size = _safe_remove_tree(path, root) if path.is_dir() else path.stat().st_size
            if path.is_file():
                path.unlink()
            released += size
            removed.append({"path": str(path), "kind": kind, "bytes": size})
        except (OSError, ValueError):
            skip("删除失败或路径无效")

    if scope == "logs":
        logs_root = root / "logs"
        candidates = [logs_root / "oldmain.log"]
        archive = logs_root / "archive"
        if archive.is_dir() and not archive.is_symlink():
            candidates.extend(item for item in archive.iterdir() if item.is_file() and not item.is_symlink())
        for path in candidates:
            if not path.exists():
                continue
            if _filesystem_mtime(path) >= cutoff:
                skip("未达到保留期限")
            else:
                remove(path, "日志归档")
    elif scope == "workspaces":
        accounts_root = root / "accounts"
        if accounts_root.is_dir():
            for account_dir in accounts_root.iterdir():
                tasks_root = account_dir / "tasks"
                if not account_dir.is_dir() or account_dir.is_symlink() or not tasks_root.is_dir():
                    continue
                for kind_root in tasks_root.iterdir():
                    if kind_root.is_symlink() or not kind_root.is_dir():
                        continue
                    for attempt_dir in kind_root.iterdir():
                        if attempt_dir.is_symlink() or not attempt_dir.is_dir():
                            continue
                        if attempt_dir.name in active_identifiers or account_dir.name in active_accounts:
                            skip("任务仍在运行或保留浏览器")
                        elif _filesystem_mtime(attempt_dir) >= cutoff:
                            skip("未达到保留期限")
                        else:
                            remove(attempt_dir, "任务工作区")
    elif scope == "artifacts":
        accounts_root = root / "accounts"
        if accounts_root.is_dir():
            for account_dir in accounts_root.iterdir():
                artifacts_root = account_dir / "artifacts"
                if not account_dir.is_dir() or account_dir.is_symlink() or not artifacts_root.is_dir():
                    continue
                for artifact_dir in artifacts_root.iterdir():
                    if artifact_dir.is_symlink() or not artifact_dir.is_dir():
                        continue
                    if artifact_dir.name in active_identifiers or account_dir.name in active_accounts:
                        skip("所属任务仍在运行或保留浏览器")
                    elif _filesystem_mtime(artifact_dir) >= cutoff:
                        skip("未达到保留期限")
                    else:
                        remove(artifact_dir, "任务产物")
    elif scope == "browser-cache":
        accounts_root = root / "accounts"
        if accounts_root.is_dir():
            for account_dir in accounts_root.iterdir():
                browser_root = account_dir / "browser"
                if account_dir.name in active_accounts:
                    skip("账号仍有运行中的任务")
                    continue
                if account_dir.is_symlink() or not browser_root.is_dir() or browser_root.is_symlink():
                    continue
                for current, directories, _ in os.walk(browser_root, topdown=True):
                    current_path = Path(current)
                    directories[:] = [name for name in directories if not (current_path / name).is_symlink()]
                    for name in list(directories):
                        if name not in _DATA_SIZE_SKIP_NAMES:
                            continue
                        cache_dir = current_path / name
                        remove(cache_dir, "浏览器缓存")
                        directories.remove(name)
    else:
        raise ValueError("不支持的清理范围")

    return {
        "scope": scope,
        "retention_days": retention_days,
        "released_bytes": released,
        "removed": removed,
        "skipped": skipped,
    }


@app.get("/api/data/stats")
async def get_data_stats() -> dict[str, Any]:
    return await asyncio.to_thread(_data_stats, settings.data_root, database)


@app.post("/api/data/backup")
async def create_data_backup(payload: DataBackupRequest) -> dict[str, Any]:
    _ensure_data_idle()
    try:
        return _create_backup(settings.data_root, database, payload)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@app.get("/api/data/backups")
async def list_data_backups() -> list[dict[str, Any]]:
    backups_root = (settings.data_root / "backups").resolve()
    backups_root.mkdir(parents=True, exist_ok=True)
    result = []
    for path in sorted(backups_root.glob("*.zip"), key=_filesystem_mtime, reverse=True):
        if path.is_symlink():
            continue
        checked = await asyncio.to_thread(_verify_backup, path, backups_root)
        manifest = checked.get("manifest") or {}
        result.append({
            "id": path.name,
            "bytes": path.stat().st_size,
            "created_at": manifest.get("created_at"),
            "contents": manifest.get("contents", {}),
            "valid": checked["valid"],
            **({"error": checked["error"]} if not checked["valid"] else {}),
        })
    return result


class DataRestoreRequest(BaseModel):
    backup_id: str = Field(min_length=1, max_length=160)


@app.post("/api/data/restore")
async def request_data_restore(payload: DataRestoreRequest) -> dict[str, Any]:
    _ensure_data_idle()
    if Path(payload.backup_id).name != payload.backup_id:
        raise HTTPException(400, "备份标识无效")
    checked = _verify_backup(settings.data_root / "backups" / payload.backup_id, settings.data_root / "backups")
    if not checked["valid"]:
        raise HTTPException(400, checked["error"])
    marker = settings.data_root / "pending-restore.json"
    if marker.exists():
        raise HTTPException(409, "已有待恢复请求，请先重启应用")
    with marker.open("x", encoding="utf-8") as output:
        json.dump({"backup_id": payload.backup_id}, output)
    return {"restart_required": True, "backup_id": payload.backup_id}


@app.get("/api/data/backup-policy")
async def get_backup_policy() -> dict[str, Any]:
    return BackupPolicy.model_validate(database.get_setting("data_backup_policy", {}) or {}).model_dump()


@app.put("/api/data/backup-policy")
async def update_backup_policy(payload: BackupPolicy) -> dict[str, Any]:
    database.set_setting("data_backup_policy", payload.model_dump())
    return payload.model_dump()


class DataOptimizeRequest(BaseModel):
    scope: str = Field(pattern="^(workspaces|artifacts|logs|browser-cache)$")
    retention_days: int = Field(default=30, ge=1, le=3650)


@app.post("/api/data/optimize")
async def optimize_data(payload: DataOptimizeRequest) -> dict[str, Any]:
    _ensure_data_idle()
    try:
        return _optimize_data(
            settings.data_root, database, payload.scope,
            load_preferences(database).system.log_retention_days,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@app.get("/api/health")
async def health() -> dict[str, Any]:
    model_config = get_model_config()
    return {
        "ok": True,
        "version": __version__,
        "data_root": str(settings.data_root),
        "model": (model_config["models"] or [settings.openai_model])[0],
        "ai_configured": bool(model_config["api_key"]),
    }


@app.get("/api/accounts")
async def list_accounts() -> list[dict[str, Any]]:
    return [{**account, "capabilities": platform_spec(account["platform"]), "learning_run": learning_service.active(account["id"]), "automation": automation_status(database, account["id"])} for account in database.list_accounts()]


@app.post("/api/system/open-log-directory")
async def open_log_directory(request: Request) -> dict[str, bool]:
    allowed_origins = {"http://127.0.0.1:5174", "http://127.0.0.1:5175",
        "http://localhost:5174", "http://127.0.0.1:8877"}
    if not request.client or request.client.host not in {"127.0.0.1", "::1"} or request.headers.get("origin") not in allowed_origins:
        raise HTTPException(403, "只能通过本机应用打开日志目录。")
    opener = getattr(os, "startfile", None)
    if opener is None:
        raise HTTPException(501, "当前系统不支持打开日志目录。")
    try:
        settings.logs_root.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(opener, str(settings.logs_root))
    except OSError as error:
        logger.exception("Failed to open the configured log directory")
        raise HTTPException(500, "无法打开日志目录，请检查系统文件管理器。") from error
    return {"opened": True}


@app.get("/api/setup/environment")
async def get_setup_environment() -> dict[str, Any]:
    from .services.runtime.environment import setup_environment
    return await asyncio.to_thread(setup_environment, settings)


@app.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    config = get_model_config()
    effective = effective_settings()
    return {
        "data_root": str(settings.data_root),
        "logs_root": str(settings.logs_root),
        "main_log_path": str(settings.logs_root / "main.log"),
        "old_main_log_path": str(settings.logs_root / "oldmain.log"),
        "provider_name": config["provider_name"],
        "openai_base_url": config["base_url"],
        "openai_model": effective.openai_model,
        "models": config["models"],
        "reasoning_effort": config["reasoning_effort"],
        "ai_configured": bool(config["api_key"]),
        "webhook_configured": bool(settings.webhook_url),
        "weixin_configured": bool(
            effective.weixin_bot_token and effective.weixin_user_id
        ),
        "weixin_ready": bool(effective.weixin_bot_token and effective.weixin_user_id and effective.weixin_context_token)
        and not (database.get_setting("weixin_delivery", {}) or {}).get("error"),
    }


@app.get("/api/onboarding")
async def get_onboarding() -> dict[str, Any]:
    return load_onboarding(database)


@app.put("/api/onboarding")
async def update_onboarding(payload: OnboardingUpdate) -> dict[str, Any]:
    return complete_onboarding(database, payload)


@app.get("/api/preferences")
async def get_preferences() -> dict[str, Any]:
    return load_preferences(database).model_dump()


@app.patch("/api/preferences")
async def update_preferences(payload: PreferencesUpdate) -> dict[str, Any]:
    try:
        result = save_preferences(database, payload)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    for job in database.list_jobs():
        if job.get("trigger") == "scheduled" and job["status"] == "queued":
            account = database.get_account(job["account_id"])
            if not account["auto_execute_enabled"] or not account["auto_collect_enabled"]:
                stop_job(database, event_hub, job["id"])
    return result


@app.get("/api/model-usage")
def get_model_usage(
    period: Literal["24h", "7d", "30d", "all"] = "24h",
    model: str = "",
    provider_id: str = "",
    details: bool = False,
    status: Literal["all", "running", "succeeded", "error", "cancelled"] = "all",
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    from .model_usage import model_usage
    return model_usage(database, period=period, model=model, provider_id=provider_id, details=details, status=status, limit=limit, offset=offset, providers=model_providers_view())


@app.get("/api/model-usage/pricing")
def get_usage_pricing() -> dict[str, Any]:
    from .model_usage import pricing_rules
    return {"rules": pricing_rules(database)}


@app.post("/api/model-usage/pricing")
def add_usage_pricing(payload: PricingRule) -> dict[str, Any]:
    from .model_usage import save_pricing
    return save_pricing(database, payload)


@app.get("/api/model-usage/tools")
def get_usage_tools(
    period: Literal["24h", "7d", "30d", "all"] = "24h",
    tool: str = "",
    status: Literal["all", "running", "succeeded", "error"] = "all",
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    from .model_usage import tool_usage
    return tool_usage(database, period=period, tool=tool, status=status, limit=limit, offset=offset)


@app.get("/api/model-config")
async def get_model_settings() -> dict[str, Any]:
    config = get_model_config()
    return {
        "provider_name": config["provider_name"],
        "base_url": config["base_url"],
        "api_key_configured": bool(config["api_key"]),
        "models": config["models"],
        "reasoning_effort": config["reasoning_effort"],
        "roles": config["roles"],
        "capabilities": config["capabilities"],
        "max_concurrency": config["max_concurrency"],
        "requests_per_minute": config["requests_per_minute"],
        "tokens_per_minute": config["tokens_per_minute"],
        "queue_limit": config["queue_limit"],
        "cooldown_seconds": config["cooldown_seconds"],
        "providers": model_providers_view(),
    }


class ReasoningEffortRequest(BaseModel):
    reasoning_effort: str


@app.patch("/api/model-config/reasoning")
async def save_reasoning_effort(payload: ReasoningEffortRequest) -> dict[str, Any]:
    effort = payload.reasoning_effort.strip().lower()
    if effort not in {"none", "minimal", "low", "medium", "high", "xhigh"}:
        raise HTTPException(status_code=400, detail="不支持的思考强度")
    config = load_agent_model_config(database, getattr(database, "settings", settings))
    if config is None:
        raise HTTPException(status_code=409, detail="请先配置模型供应商")
    _store_config(database, config.model_copy(update={"reasoning_effort": effort}))
    return {"reasoning_effort": effort}


@app.put("/api/model-config")
async def save_model_settings(payload: ModelConfigRequest) -> dict[str, Any]:
    reasoning_effort = (payload.reasoning_effort or get_model_config().get("reasoning_effort", "high")).strip().lower()
    if reasoning_effort not in {
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    }:
        raise HTTPException(status_code=400, detail="不支持的思考强度")
    try:
        if payload.providers is not None:
            config = save_multi_provider_config(
                database,
                getattr(database, "settings", settings),
                providers=payload.providers,
                reasoning_effort=reasoning_effort,
                capabilities_by_model=payload.capabilities,
                role_models=payload.roles,
            )
        else:
            models = [item.strip() for item in payload.models if item.strip()]
            if not models:
                raise HTTPException(status_code=400, detail="至少添加一个模型")
            config = save_agent_model_config(
                database,
                getattr(database, "settings", settings),
                provider_name=payload.provider_name.strip() or "custom",
                base_url=payload.base_url.rstrip("/"),
                api_key=payload.api_key,
                models=models,
                reasoning_effort=reasoning_effort,
                capabilities_by_model=payload.capabilities,
                role_models=payload.roles,
                max_concurrency=payload.max_concurrency,
                requests_per_minute=payload.requests_per_minute,
                tokens_per_minute=payload.tokens_per_minute,
                queue_limit=payload.queue_limit,
                cooldown_seconds=payload.cooldown_seconds,
                api_format=payload.api_format,
                use_responses_api=payload.use_responses_api,
            )
    except (ValueError, SecretStoreError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {
        "ok": True,
        "models": [item.model for item in config.models],
        "providers": model_providers_view(),
        "roles": {
            role.value: [
                config.model(model_id).model
                for model_id in route.models
            ]
            for role, route in config.routes.items()
        },
    }


@app.post("/api/model-config/fetch-models")
async def fetch_provider_models(payload: ModelConfigRequest) -> dict[str, Any]:
    api_key = model_request_api_key(payload)
    headers = {"Authorization": f"Bearer {api_key}"}
    if payload.api_format == "anthropic":
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(
                f"{payload.base_url.rstrip('/')}/models",
                headers=headers,
            )
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as error:
        detail = error.response.text.strip()[:500]
        raise HTTPException(
            status_code=400,
            detail=f"服务商拒绝模型列表请求：{detail or error.response.status_code}",
        ) from error
    except (httpx.HTTPError, ValueError) as error:
        raise HTTPException(
            status_code=400,
            detail=f"无法读取模型列表：{error}",
        ) from error
    return {
        "models": [
            item.get("id")
            for item in data.get("data", [])
            if item.get("id")
        ]
    }


@app.post("/api/model-config/test")
async def test_provider_model(payload: ModelConfigRequest) -> dict[str, Any]:
    api_key = model_request_api_key(payload)
    candidates = [item for item in (payload.models or []) if str(item).strip()]
    if not candidates and payload.provider_id:
        data_settings = getattr(database, "settings", settings)
        agent_config = load_agent_model_config(database, data_settings)
        if agent_config:
            candidates = [
                item.model
                for item in agent_config.models
                if item.provider_id == payload.provider_id
            ]
    if not candidates:
        candidates = get_model_config()["models"]
    if not candidates:
        raise HTTPException(status_code=400, detail="请先填写至少一个模型")
    try:
        await ModelGateway.probe_completion(
            database,
            role="verifier_assist",
            attempt_id=f"model-config-test:{datetime.now(timezone.utc).isoformat()}",
            provider_id=payload.provider_id or "default",
            model=candidates[0],
            base_url=payload.base_url.rstrip("/"),
            api_key=api_key,
            messages=[{"role": "user", "content": "只回复 OK"}],
            api_format=payload.api_format,
            use_responses_api=payload.use_responses_api,
        )
    except httpx.HTTPStatusError as error:
        detail = error.response.text.strip()[:500]
        raise HTTPException(
            status_code=400,
            detail=f"模型连接失败：{detail or error.response.status_code}",
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(
            status_code=400,
            detail=f"无法连接模型服务：{error}",
        ) from error
    return {"ok": True}


@app.get("/api/connectors/weixin")
async def get_weixin_connector() -> dict[str, Any]:
    binding = database.get_setting("weixin_binding", {}) or {}
    ledgers = [database.get_setting(ledger_key(account["id"], current_academic_year()), {}) or {}
               for account in database.list_accounts()]
    pending = [ledger for ledger in ledgers if ledger.get("pending")]
    delivery = database.get_setting("weixin_delivery",{}) or {}
    channel = weixin_channel_service.channel_snapshot(database)
    return {
        "configured": bool(binding.get("token") and binding.get("user_id")),
        "ready": (
            bool(
                binding.get("token")
                and binding.get("user_id")
                and channel["context_ready"]
            )
            and channel["state"] == "ready"
            and not delivery.get("error")
        ),
        "state": channel["state"],
        "channel": channel,
        "channel_users": AuthorizationService(database).list_users("weixin"),
        "preferences": notification_preferences(database),
        "examples": notification_examples(),
        "pending_new_assignments": sum(len(ledger["pending"]) for ledger in pending),
        "last_delivery_error": delivery.get("error") or next((ledger["last_error"] for ledger in pending if ledger.get("last_error")), None),
    }


@app.patch("/api/connectors/weixin/preferences")
async def update_notification_preferences(payload: NotificationPreferencesRequest) -> dict[str, bool]:
    preferences = {**notification_preferences(database), **payload.model_dump(exclude_none=True)}
    database.set_setting("notification_preferences", preferences)
    return preferences


@app.post("/api/connectors/weixin/qrcode")
async def create_weixin_qrcode() -> dict[str, Any]:
    result = await weixin_connector.begin_binding(database)
    weixin_channel_service.set_channel_state(database, "pairing")
    return result


@app.post("/api/connectors/weixin/status")
async def check_weixin_qrcode(payload: WeixinStatusRequest) -> dict[str, Any]:
    result = await weixin_connector.check_binding(
        database,
        payload.code,
        payload.verify_code,
    )
    if result.get("status") == "confirmed":
        database.set_setting("weixin_delivery", {})
        weixin_channel_service.set_channel_state(database, "bound")
    return result


@app.post("/api/connectors/weixin/refresh")
async def refresh_weixin_session() -> dict[str, Any]:
    try:
        return await weixin_channel.refresh()
    except weixin_channel_service.WeixinUnbound as error:
        raise HTTPException(409, str(error)) from error


@app.get("/api/agents/channel-users")
async def list_channel_users(channel: str = "weixin") -> list[dict[str, Any]]:
    return AuthorizationService(database).list_users(channel)


@app.put("/api/agents/channel-users/{external_user_id}")
async def set_channel_user(
    external_user_id: str,
    payload: ChannelUserRequest,
) -> dict[str, Any]:
    known_accounts = {account["id"] for account in database.list_accounts()}
    scope = list(dict.fromkeys(
        value.strip()
        for value in payload.account_scope
        if value.strip()
    ))
    if "*" in scope and len(scope) != 1:
        raise HTTPException(400, "全局账号范围不能与其他账号混用")
    unknown = [value for value in scope if value != "*" and value not in known_accounts]
    if unknown:
        raise HTTPException(400, "账号范围包含不存在的本地账号")
    readonly = list(dict.fromkeys(
        value.strip()
        for value in payload.readonly_account_ids
        if value.strip()
    ))
    if any(value not in known_accounts for value in readonly):
        raise HTTPException(400, "只读范围包含不存在的本地账号")
    if any(value not in scope and "*" not in scope for value in readonly):
        raise HTTPException(400, "只读账号必须包含在账号范围内")
    try:
        return AuthorizationService(database).set_user(
            "weixin",
            external_user_id,
            role=payload.role,
            account_scope=scope,
            readonly_account_ids=readonly,
            enabled=payload.enabled,
            display_name=payload.display_name,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@app.delete("/api/agents/channel-users/{external_user_id}")
async def delete_channel_user(external_user_id: str) -> dict[str, bool]:
    deleted = AuthorizationService(database).delete_user(
        "weixin",
        external_user_id,
    )
    if not deleted:
        raise HTTPException(404, "微信用户不存在")
    return {"deleted": True}


@app.get("/api/agents/assistant")
async def get_assistant_state() -> dict[str, Any]:
    outbox = OutboxService(database, effective_settings())
    incidents = IncidentCenter(database, outbox, effective_settings())
    pending_messages = outbox.list_messages(state="pending", limit=1000)
    return {
        "channel": weixin_channel_service.channel_snapshot(database),
        "users": AuthorizationService(database).list_users("weixin"),
        "outbox": {
            "pending": len(pending_messages),
            "sending": len(outbox.list_messages(state="sending", limit=1000)),
            "failed": sum(bool(item.get("last_error")) for item in pending_messages),
        },
        "incidents": incidents.list(status="open", limit=100),
    }


@app.post("/api/accounts")
async def create_account(payload: CreateAccountRequest) -> dict[str, Any]:
    try:
        platform_registry.get(payload.platform)
        if payload.entry_url: platform_url(payload.platform, payload.entry_url)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    account = database.create_account(payload.name.strip() or (platform_spec(payload.platform)["label"] + " · 待授权"), payload.platform, settings)
    if payload.entry_url: database.update_account(account["id"], entry_url=payload.entry_url)
    return database.get_account(account["id"])


@app.patch("/api/accounts/{account_id}")
async def update_account(
    account_id: str,
    payload: UpdateAccountRequest,
) -> dict[str, Any]:
    try:
        account = database.get_account(account_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    if account["platform"] == "chaoxing":
        raise HTTPException(409, "学习通账号名称由平台同步，请通过重新授权更新资料。")
    database.update_account(account_id, name=payload.name.strip())
    return database.get_account(account_id)


@app.get("/api/accounts/{account_id}/avatar")
async def get_account_avatar(account_id: str):
    try: account = database.get_account(account_id)
    except KeyError as error: raise HTTPException(404,"账号不存在") from error
    avatar = (Path(account["profile_dir"])/"avatar.bin").resolve()
    if not avatar.is_relative_to(database.settings.accounts_root.resolve()) or not avatar.is_file() or account.get("avatar_mime") not in {"image/png","image/jpeg","image/webp"}:
        raise HTTPException(404,"平台头像尚未同步")
    return FileResponse(avatar,media_type=account["avatar_mime"],headers={"Cache-Control":"private, max-age=3600","X-Content-Type-Options":"nosniff"})


@app.patch("/api/accounts/{account_id}/collection-schedule")
async def update_collection_schedule(
    account_id: str,
    payload: CollectionScheduleRequest,
) -> dict[str, Any]:
    try:
        account = database.get_account(account_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    value = payload.interval_value if payload.interval_value is not None else account["auto_collect_interval_value"]
    unit = payload.interval_unit or account["auto_collect_interval_unit"]
    if payload.interval_minutes is not None:
        if payload.interval_value is not None or payload.interval_unit is not None:
            raise HTTPException(400, "请使用一种检测间隔格式")
        value, unit = payload.interval_minutes, "min"
    enabled = payload.enabled if payload.enabled is not None else bool(account["auto_collect_enabled"])
    auto_execute = payload.auto_execute if payload.auto_execute is not None else bool(account["auto_execute_enabled"])
    if not enabled: auto_execute = False
    try:
        schedule = AccountSchedule(account_id=account_id, enabled=enabled, auto_execute=auto_execute,
                                   interval_value=value, interval_unit=unit)
        await update_preferences(PreferencesUpdate(schedules=[schedule]))
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return database.get_account(account_id)


@app.delete("/api/accounts/{account_id}")
async def delete_account(account_id: str) -> dict[str, Any]:
    try:
        account = database.get_account(account_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    ensure_account_idle(account_id)
    await preview_manager.invalidate(account_id)
    lease_owner = f"account-delete:{account_id}"
    acquired, _ = database.acquire_resource_leases(
        owner_id=lease_owner,
        owner_kind="auth",
        resource_keys=[f"auth-write:{account_id}"],
        ttl_seconds=60,
    )
    if not acquired:
        raise HTTPException(status_code=409, detail="该账号正在执行授权写入")
    try:
        database.delete_account(account_id)
        shutil.rmtree(database.settings.account_root(account_id), ignore_errors=True)
    finally:
        database.release_resource_leases(lease_owner)
    return {"ok": True}


@app.post("/api/accounts/{account_id}/confirm-authorization")
async def confirm_platform_authorization(account_id: str):
    try: return await platform_auth.confirm_login(database, account_id)
    except (ValueError, RuntimeError) as error: raise HTTPException(409, str(error)) from error
    except KeyError as error: raise HTTPException(404, str(error)) from error


@app.post("/api/accounts/{account_id}/login")
async def login_account(account_id: str) -> dict[str, Any]:
    try:
        account = database.get_account(account_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    ensure_account_idle(account_id)
    await preview_manager.invalidate(account_id)
    ensure_account_idle(account_id)
    return platform_registry.get(account["platform"]).start_login(
        database, account_id, settings
    )


@app.get("/api/accounts/{account_id}/login-status")
async def get_login_status(account_id: str) -> dict[str, Any]:
    result = chaoxing.login_status(account_id)
    if result.get("status") == "success" and result.get("account_id"):
        try:
            database.get_account(result["account_id"])
        except KeyError as error:
            raise HTTPException(404, "授权记录已移除") from error
        return result
    try:
        account = database.get_account(account_id)
    except KeyError as error:
        raise HTTPException(404, "账号不存在") from error
    return platform_registry.get(account["platform"]).login_status(account_id)


@app.post("/api/accounts/{account_id}/refresh-session")
async def refresh_account_session(account_id: str) -> dict[str, Any]:
    try:
        account = database.get_account(account_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    ensure_account_idle(account_id)
    try:
        result = await platform_registry.get(account["platform"]).refresh_session(
            database,
            account_id,
        )
        await preview_manager.invalidate(account_id)
        return result
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/accounts/{account_id}/preview")
async def get_account_preview(
    account_id: str,
    reload: bool = False,
) -> dict[str, Any]:
    ensure_profile_available(account_id)
    try:
        return await preview_manager.screenshot(database, account_id, reload)
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/accounts/{account_id}/open-browser")
async def open_account_browser(account_id: str) -> dict[str, Any]:
    ensure_profile_available(account_id)
    try:
        return await preview_manager.open_interactive(database, account_id)
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/assignments/{assignment_id}/inspect")
async def inspect_assignment(assignment_id: str) -> dict[str, Any]:
    try:
        assignment = database.get_assignment(assignment_id)
        account = database.get_account(assignment["account_id"])
        if account["status"] != "ready": raise HTTPException(409, "请先完成账号授权")
        if account["platform"] == "educoder":
            from .services.educoder.adapter import verify_assignment
            ensure_profile_available(account["id"])
            await verify_assignment(database,assignment_id)
            return database.get_assignment(assignment_id)
        if account["platform"] != "chaoxing": raise HTTPException(409, "该平台尚未支持作答要求检查")
        ensure_profile_available(account["id"])
        return await chaoxing.inspect_assignment(database, assignment_id)
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(409, "未能读取作业页面，请检查授权后重试") from error


@app.post("/api/assignments/{assignment_id}/open")
async def open_assignment(assignment_id: str) -> dict[str, Any]:
    try:
        assignment = database.get_assignment(assignment_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    ensure_profile_available(assignment["account_id"])
    active = next((job_browser_state(item) for item in database.list_jobs() if item["assignment_id"] == assignment_id and job_browser_state(item)["browser_available"]), None)
    if active:
        await focus_job_browser(active["id"])
        return {"ok": True, "message": "已打开该作业的独立任务浏览器", "job_id": active["id"]}
    try:
        return await preview_manager.open_interactive(
            database,
            assignment["account_id"],
            target_url=assignment["task_url"],
            task_id=assignment_id,
        )
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def assignment_account(account_id):
    try: account = database.get_account(account_id)
    except KeyError as error: raise HTTPException(404, str(error)) from error
    try: require_business(account["platform"], "assignments")
    except ValueError as error: raise HTTPException(409, str(error)) from error
    return account


@app.post("/api/accounts/{account_id}/collect")
async def collect_account(
    account_id: str,
    academic_year: int | None = None,
) -> dict[str, Any]:
    account = assignment_account(account_id)
    if academic_year is not None and academic_year != 0 and not 2000 <= academic_year <= 2100:
        raise HTTPException(status_code=422, detail="开课年份无效")
    try:
        return await perform_collection(
            account_id,
            0 if account["platform"] == "educoder" else current_academic_year() if academic_year is None else academic_year,
        )
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Assignment collection failed")
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/accounts/{account_id}/collection-runs")
async def list_account_collection_runs(
    account_id: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    try:
        database.get_account(account_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return database.list_collection_runs(account_id, limit)


@app.get("/api/collection-runs/{run_id}")
async def get_collection_run(run_id: str) -> dict[str, Any]:
    try:
        return database.get_collection_run(run_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


async def perform_collection(
    account_id: str,
    academic_year: int,
    *,
    scheduled: bool = False,
) -> dict[str, Any]:
    ensure_collection_available(account_id, kind=concurrency.KIND_ASSIGNMENT_COLLECTION)
    async with assignment_collection_lock(account_id):
        return await _perform_collection_locked(account_id, academic_year, scheduled=scheduled)


async def _perform_collection_locked(account_id: str, academic_year: int, *, scheduled: bool) -> dict[str, Any]:
    account = database.get_account(account_id)
    if account["platform"] == "educoder": academic_year = 0
    if not platform_spec(account["platform"])["assignments"]:
        raise HTTPException(409,"当前平台请在网课页面采集课程")
    initialize_baseline(database, account_id, academic_year)
    run = database.create_collection_run(account_id, academic_year)
    database.update_account(
        account_id,
        last_collection_at=datetime.now(timezone.utc).isoformat(),
        last_collection_status="running",
        last_collection_error=None,
        last_collection_run_id=run["id"],
    )

    async def update_progress(payload: dict[str, Any]) -> None:
        fields = {
            key: payload[key]
            for key in (
                "progress",
                "current_course",
                "total_courses",
                "processed_courses",
                "failed_courses",
            )
            if key in payload
        }
        database.update_collection_run(run["id"], **fields)

    try:
        async with asyncio.timeout(COLLECTION_TIMEOUT_SECONDS):
            report = await platform_registry.get(account["platform"]).collect_assignments(
                database, account_id, academic_year, run_id=run["id"], progress=update_progress,
                **({"allow_fallback": not scheduled} if account["platform"] == "chaoxing" else {}),
            )
    except TimeoutError as error:
        message = (
            f"采集超过 {COLLECTION_TIMEOUT_SECONDS // 60} 分钟未完成，已中止。"
            "请检查网络与浏览器状态后重新采集。"
        )
        database.finish_collection_run(
            run["id"],
            "failed",
            total_courses=0,
            processed_courses=0,
            failed_courses=0,
            assignment_count=0,
            submittable_count=0,
            error=message,
        )
        raise RuntimeError(message) from error
    except Exception as error:
        database.finish_collection_run(
            run["id"],
            "failed",
            total_courses=0,
            processed_courses=0,
            failed_courses=0,
            assignment_count=0,
            submittable_count=0,
            error=str(error),
        )
        raise
    assignments = report["assignments"]
    if report["failed_courses"] > 0 and (report["processed_courses"] == 0 or report["failed_courses"] == report["total_courses"]):
        error_message = "全部课程采集失败，请展开失败详情查看原因"
        database.finish_collection_run(
            run["id"],
            "failed",
            total_courses=report["total_courses"],
            processed_courses=0,
            failed_courses=report["failed_courses"],
            assignment_count=0,
            submittable_count=0,
            error=error_message,
            errors=report["errors"],
        )
        raise RuntimeError(error_message)
    status = "partial" if report["failed_courses"] else "success"
    submittable_count = sum(
        1
        for item in assignments
        if item.get("status") == "unfinished" and item.get("submittable")
    )
    try:
        failed_course_ids = set(report.get("failed_course_ids") or [])
        if "selected_classes" in report:
            failed_classes = {(item['course_id'], item['class_id']) for item in report['errors']}
            database.finalize_assignment_classes(account_id, run["id"], report["selected_classes"],
                report["unavailable_classes"], failed_classes)
        if "selected_classes" not in report or (academic_year and not report.get("fallback")):
            database.finalize_assignment_snapshot(account_id, academic_year, run["id"], failed_course_ids,
                course_ids=report.get("scope_course_ids"))
        cache_years = report.get("cache_years")
        if cache_years is not None and not report.get("fallback"):
            cache_years = cache_years | {academic_year}
        finished = database.finish_collection_run(
            run["id"],
            status,
            total_courses=report["total_courses"],
            processed_courses=report["processed_courses"],
            failed_courses=report["failed_courses"],
            assignment_count=len(assignments),
            submittable_count=submittable_count,
            error=(
                f"{report['failed_courses']} 个课程采集失败"
                if report["failed_courses"]
                else None
            ),
            errors=report["errors"],
            cache_years=cache_years,
            scope_complete=account["platform"] == "chaoxing" and report.get("scope_complete") is True,
        )
    except Exception as error:
        database.finish_collection_run(
            run["id"],
            "failed",
            total_courses=report["total_courses"],
            processed_courses=report["processed_courses"],
            failed_courses=report["failed_courses"],
            assignment_count=len(assignments),
            submittable_count=submittable_count,
            error=f"保存采集结果失败：{error}",
            errors=report["errors"],
        )
        raise
    verified_ids = {item.get("id") for item in assignments}
    verified = [item for item in database.list_assignments(account_id)
                if item["id"] in verified_ids]
    record_discovery(database, account_id, verified, scheduled=scheduled, complete=status == "success")
    try:
        notification = await notify_new_assignments(database, effective_settings(), account, academic_year,
            verified, scheduled=scheduled, sender=send_completion_notification)
    except Exception as error:
        logger.exception("Collection succeeded but notification bookkeeping failed for account %s", account_id)
        notification = {"status": "failed", "error": str(error)}
    result = {
        "ok": True,
        "count": len(assignments),
        "submittable": submittable_count,
        "run_id": run["id"],
        "status": status,
        "total_courses": report["total_courses"],
        "processed_courses": report["processed_courses"],
        "failed_courses": report["failed_courses"],
        "errors": report["errors"],
        "finished": finished,
        "notification": notification,
        "fallback": bool(report.get("fallback")),
    }
    return result


@app.get("/api/platforms")
async def list_platforms() -> list[dict[str, Any]]:
    return platform_registry.list()


@app.get("/api/assignments")
async def list_assignments(
    account_id: str | None = None,
    academic_year: int | None = None,
    submittable: bool = True,
) -> list[dict[str, Any]]:
    if account_id: assignment_account(account_id)
    records = database.list_assignments(
        account_id=account_id,
        academic_year=academic_year,
        submittable_only=submittable,
        cached=True,
    )
    if account_id and database.get_account(account_id)["platform"] == "educoder":
        from .services.educoder.store import courses
        selected = {item["id"] for item in courses(database,account_id) if item["selected"] and item["active"]}
        records = [item for item in records if item["course_id"] in selected]
    return records


@app.get("/api/semesters")
async def list_semesters(account_id: str | None = None) -> list[str]:
    if account_id: assignment_account(account_id)
    assignments = database.list_assignments(
        account_id=account_id,
        submittable_only=False,
        cached=True,
    )
    return sorted(
        {
            item["semester"]
            for item in assignments
            if item.get("semester")
        },
        reverse=True,
    )


@app.get("/api/assignment-auto-groups")
async def list_assignment_auto_group_settings() -> list[dict[str, Any]]:
    return list_assignment_auto_groups(database)


@app.post("/api/assignment-auto-groups")
async def create_assignment_auto_group(payload: AssignmentAutoGroupRequest) -> dict[str, Any]:
    try:
        values = payload.model_dump()
        values["account_ids"] = list(dict.fromkeys(values["account_ids"]))
        values["course_filters"] = list(dict.fromkeys(
            item.strip() for item in values["course_filters"] if item.strip()
        ))
        created = create_assignment_auto_group_record(database, values)
        return public_assignment_auto_group(database, created["id"])
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@app.post("/api/assignment-auto-groups/courses")
async def list_assignment_auto_group_courses(payload: AssignmentAutoGroupCourseRequest) -> dict[str, Any]:
    try:
        return assignment_auto_group_course_catalog(database, payload.account_ids)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@app.get("/api/assignment-auto-groups/{identifier}")
async def get_assignment_auto_group(identifier: str) -> dict[str, Any]:
    try:
        return public_assignment_auto_group(database, identifier)
    except KeyError as error:
        raise HTTPException(404, str(error)) from error


@app.patch("/api/assignment-auto-groups/{identifier}")
async def update_assignment_auto_group(identifier: str, payload: AssignmentAutoGroupUpdate) -> dict[str, Any]:
    try:
        values = payload.model_dump(exclude_unset=True)
        if "course_filters" in values:
            values["course_filters"] = list(dict.fromkeys(
                item.strip() for item in values["course_filters"] if item.strip()
            ))
        if "account_ids" in values:
            values["account_ids"] = list(dict.fromkeys(values["account_ids"]))
        updated = update_assignment_auto_group_record(database, identifier, values)
        return public_assignment_auto_group(database, updated["id"])
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@app.delete("/api/assignment-auto-groups/{identifier}")
async def delete_assignment_auto_group(identifier: str) -> dict[str, bool]:
    try:
        delete_assignment_auto_group_record(database, identifier)
        return {"deleted": True}
    except KeyError as error:
        raise HTTPException(404, str(error)) from error


@app.post("/api/assignment-auto-groups/{identifier}/scan")
async def scan_assignment_auto_group_now(identifier: str) -> dict[str, Any]:
    try:
        get_assignment_auto_group_record(database, identifier)
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    if identifier in _assignment_group_scan_tasks:
        raise HTTPException(409, "该自动处理分组正在检测，请稍后查看状态")
    task = asyncio.create_task(scan_assignment_auto_group(identifier, manual=True))
    _assignment_group_scan_tasks[identifier] = task
    try:
        await task
        return public_assignment_auto_group(database, identifier)
    finally:
        _assignment_group_scan_tasks.pop(identifier, None)


def ensure_assignment_execution_allowed(assignment_id: str) -> None:
    assignment_account(database.get_assignment(assignment_id)["account_id"])
    from .services.assignments.availability import assignment_expired
    if assignment_expired(database.get_assignment(assignment_id)):
        raise HTTPException(409, "作业已超过截止时间，请重新采集确认最新开放时间。")
    attempts = [job for job in database.list_jobs() if job["assignment_id"] == assignment_id]
    if any(job["status"] == "completed" for job in attempts):
        raise HTTPException(status_code=409, detail="该作业已确认完成并提交，无需重复执行")
    if attempts and attempts[0]["submission_status"] in {"submission_unknown", "submitted_unverified"}:
        # 浏览器初始化阶段就失败的任务没有写入任何答案，允许自动重试；
        # 已填写或进入提交流程后的未知状态仍必须人工核对。
        if not retryable_before_submission(attempts[0]):
            raise HTTPException(status_code=409, detail="该作业提交状态尚未确认，请先在任务详情核对是否已提交，再重试")


def orchestration_guard(kind: str, row: dict[str, Any]) -> str | None:
    try:
        account = database.get_account(row["account_id"])
    except KeyError:
        return "等待账号记录恢复"
    if account["status"] != "ready":
        return "等待账号重新授权"
    if platform_login_in_progress(account["id"]):
        return "等待账号授权结束"
    if kind == "assignment":
        if row.get("trigger") == "scheduled" and (
            not account.get("auto_execute_enabled")
            or not account.get("auto_collect_enabled")
        ):
            return "自动执行已关闭"
        try:
            assignment = database.get_assignment(row["assignment_id"])
        except KeyError:
            return "等待作业记录恢复"
        if not assignment.get("submittable"):
            return "作业当前不可提交"
        blocked = execution_block(assignment)
        if blocked:
            return blocked
        if not effective_settings().openai_api_key:
            return "等待配置模型"
    return None


async def enqueue_assignment(payload: CreateJobRequest, *, trigger="manual") -> dict[str, Any]:
    try:
        assignment = database.get_assignment(payload.assignment_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    account = database.get_account(assignment["account_id"])
    if account["platform"] == "educoder":
        from .services.educoder.store import courses
        if not any(item["selected"] and item["active"] and item["accessible"] and item["id"] == assignment["course_id"] for item in courses(database,account["id"])):
            raise HTTPException(409,"该实验不在当前选择的课堂范围内。")
    if execution_block(assignment):
        raise HTTPException(409, execution_block(assignment))
    if not assignment["submittable"]:
        raise HTTPException(status_code=409, detail="该作业当前不能提交，请重新采集后确认状态")
    if not effective_settings().openai_api_key:
        raise HTTPException(status_code=409, detail="请先在设置中配置并测试模型连接")
    if account["status"] != "ready":
        raise HTTPException(
            status_code=409,
            detail="账号尚未授权，请先刷新 Cookie",
        )
    if platform_login_in_progress(account["id"]):
        raise HTTPException(status_code=409, detail="当前账号仍在授权，请等待登录完成后执行")
    if database.has_active_job_for_assignment(assignment["id"]):
        raise HTTPException(
            status_code=409,
            detail="该作业已有排队或运行中的任务",
        )
    ensure_assignment_execution_allowed(assignment["id"])
    try:
        parent_job_id, attempt = database.next_attempt_for_assignment(
            assignment["id"]
        )
        job = database.create_job(
            assignment["account_id"],
            assignment["id"],
            (load_preferences(database).assignments.educoder_auto_evaluate if payload.auto_evaluate is None else payload.auto_evaluate)
            if account['platform'] == 'educoder' else payload.auto_submit,
            payload.interactive,
            parent_job_id=parent_job_id,
            attempt=attempt,
            trigger=trigger,
        )
    except ActiveJobConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    orchestrator.wake()
    await orchestrator.dispatch()
    return job_payload(job)


@app.post("/api/jobs")
async def create_job(payload: CreateJobRequest) -> dict[str, Any]:
    return await enqueue_assignment(payload)


async def dispatch_automatic_assignments() -> None:
    preferences = load_preferences(database).assignments
    jobs = [job_browser_state(job) for job in database.list_jobs()]
    running = [job for job in jobs if job.get("trigger") == "scheduled" and
               job["status"] in {"queued", "running", "paused", "stopping"}]
    slots = max(0, preferences.concurrency - len(running))
    for item in pending_assignments(database):
        account = database.get_account(item["account_id"])
        identifier = item["assignment_id"]
        if not account["auto_execute_enabled"] or not account["auto_collect_enabled"]:
            mark_pending(database, identifier, reason="自动完成已关闭", state="cancelled")
            continue
        if not item["active"] or not item["submittable"] or item["assignment_status"] not in {"unfinished", "未交", "未完成"}:
            mark_pending(database, identifier, reason="作业已完成或不再可提交", state="skipped")
            continue
        if any(job["assignment_id"] == identifier for job in jobs):
            mark_pending(database, identifier, reason="作业已有执行记录", state="skipped")
            continue
        if execution_block(database.get_assignment(identifier)):
            mark_pending(database, identifier, reason=execution_block(database.get_assignment(identifier)), state="skipped")
            continue
        reason = ""
        if account["status"] != "ready": reason = "等待账号重新授权"
        elif not effective_settings().openai_api_key: reason = "等待配置模型"
        elif platform_login_in_progress(account["id"]): reason = "等待账号授权结束"
        elif slots <= 0: reason = "等待自动执行名额"
        if reason:
            mark_pending(database, identifier, reason=reason)
            continue
        try:
            job = await enqueue_assignment(CreateJobRequest(assignment_id=identifier,
                auto_submit=preferences.auto_submit, interactive=preferences.interactive), trigger="scheduled")
        except HTTPException as error:
            mark_pending(database, identifier, reason=str(error.detail), state="skipped")
        except Exception:
            logger.exception("Automatic assignment dispatch failed for %s", identifier)
            mark_pending(database, identifier, reason="任务创建失败，请检查后台日志", state="failed")
        else:
            jobs.append(job)
            slots -= 1


async def dispatch_assignment_group_items() -> None:
    recover_auto_retry_items(database)
    preferences = load_preferences(database).assignments
    jobs = [job_browser_state(job) for job in database.list_jobs()]
    running = [
        job for job in jobs
        if job.get("trigger") in {"scheduled", "auto_group"}
        and job["status"] in {"queued", "running", "paused", "stopping"}
    ]
    slots = max(0, preferences.concurrency - len(running))
    for item in pending_assignment_auto_group_items(database):
        if slots <= 0:
            break
        assignment = database.get_assignment(item["assignment_id"])
        account = database.get_account(item["account_id"])
        if not assignment.get("active") or not assignment.get("submittable"):
            mark_assignment_auto_group_item(
                database,
                item["group_id"],
                item["assignment_id"],
                state="skipped",
                reason="作业已完成或当前不可提交",
            )
            continue
        blocked = execution_block(assignment)
        if blocked:
            mark_assignment_auto_group_item(
                database,
                item["group_id"],
                item["assignment_id"],
                state="skipped",
                reason=blocked,
            )
            continue
        if not direct_answerable(assignment):
            mark_assignment_auto_group_item(
                database,
                item["group_id"],
                item["assignment_id"],
                state="skipped",
                reason="尚未确认能在浏览器直接完成，请重新检查",
            )
            continue
        if database.has_active_job_for_assignment(item["assignment_id"]):
            continue
        reason = ""
        if account["status"] != "ready":
            reason = "等待账号重新授权"
        elif not effective_settings().openai_api_key:
            reason = "等待配置模型"
        elif platform_login_in_progress(account["id"]):
            reason = "等待账号授权结束"
        if reason:
            mark_assignment_auto_group_item(
                database,
                item["group_id"],
                item["assignment_id"],
                state="pending",
                reason=reason,
            )
            continue
        try:
            job = await enqueue_assignment(
                CreateJobRequest(
                    assignment_id=item["assignment_id"],
                    auto_submit=bool(item["auto_submit"]),
                    interactive=True,
                ),
                trigger="auto_group",
            )
        except HTTPException as error:
            mark_assignment_auto_group_item(
                database,
                item["group_id"],
                item["assignment_id"],
                state="pending",
                reason=str(error.detail),
            )
        except Exception:
            logger.exception(
                "Assignment auto group dispatch failed for %s",
                item["assignment_id"],
            )
            mark_assignment_auto_group_item(
                database,
                item["group_id"],
                item["assignment_id"],
                state="failed",
                reason="任务创建失败，请检查后台日志",
            )
        else:
            mark_assignment_auto_group_item(
                database,
                item["group_id"],
                item["assignment_id"],
                state="queued",
                job_id=job["id"],
            )
            jobs.append(job)
            slots -= 1


async def scan_assignment_auto_group(identifier: str, *, manual: bool = False) -> dict[str, Any]:
    group = get_assignment_auto_group_record(database, identifier)
    if not group["enabled"] and not manual:
        return public_assignment_auto_group(database, identifier)
    start_assignment_auto_group_scan(database, identifier)
    assignments = []
    errors = []
    accounts_checked = 0
    for account_id in group["account_ids"]:
        try:
            account = database.get_account(account_id)
        except KeyError:
            errors.append("账号已不存在")
            continue
        if account["status"] != "ready":
            errors.append(f"{account['name']} 尚未授权")
            continue
        try:
            academic_year = 0 if account["platform"] == "educoder" else current_academic_year()
            scoped_run_id = None
            if not manual and account["platform"] == "chaoxing":
                ensure_collection_available(account_id)
                scoped_run_id = database.recent_complete_assignment_collection(
                    account_id, academic_year, GROUP_COLLECTION_MAX_AGE_SECONDS,
                )
            if not scoped_run_id:
                result = await perform_collection(account_id, academic_year, scheduled=True)
                if result.get("status") != "success":
                    errors.append(f"{account['name']} 采集不完整")
                elif account["platform"] == "chaoxing":
                    scoped_run_id = result.get("run_id")
            accounts_checked += 1
            records = database.list_assignments(
                account_id=account_id,
                academic_year=academic_year,
                submittable_only=False,
            )
            assignments.extend(
                item for item in records if not scoped_run_id or item.get("last_seen_run_id") == scoped_run_id
            )
        except HTTPException as error:
            errors.append(f"{account['name']}：{error.detail}")
        except Exception as error:
            errors.append(f"{account['name']}：{error}")
    complete = bool(group["account_ids"]) and accounts_checked == len(group["account_ids"]) and not errors
    record_assignment_auto_group_discovery(database, group, assignments, complete=complete)
    status = "completed" if complete else "partial" if assignments else "failed"
    finish_assignment_auto_group_scan(
        database,
        identifier,
        status=status,
        error="；".join(errors[:4]),
    )
    await dispatch_assignment_group_items()
    return public_assignment_auto_group(database, identifier)


async def schedule_due_assignment_groups() -> None:
    limit = load_preferences(database).system.collection_concurrency
    for group in list_assignment_auto_groups(database):
        if len(_assignment_group_scan_tasks) >= limit:
            break
        if group["id"] in _assignment_group_scan_tasks or not assignment_auto_group_due(group):
            continue
        task = asyncio.create_task(scan_assignment_auto_group(group["id"]))
        _assignment_group_scan_tasks[group["id"]] = task
        task.add_done_callback(
            lambda finished, identifier=group["id"]: _assignment_group_scan_tasks.pop(identifier, None)
        )


@app.get("/api/jobs")
async def list_jobs() -> list[dict[str, Any]]:
    all_jobs = annotate_queues([job_browser_state(job) for job in database.list_jobs()])
    return [job for job in all_jobs if not job.get("deleted_at")]


@app.delete("/api/jobs/{job_id}")
async def delete_job_task(job_id: str) -> dict[str, Any]:
    try:
        job = job_payload(database.get_job(job_id))
        if "delete" not in job["actions"] and not job.get("deleted_at"):
            raise ActiveJobConflict("请先停止任务并关闭任务浏览器，再删除任务。")
        account = database.get_account(job["account_id"])
        result = database.delete_job_task(job_id)
        for identifier in result["deleted_ids"]:
            try:
                TaskWorkspace.purge_business_data_for_account(
                    account,
                    "assignment",
                    identifier,
                )
            except Exception:
                logger.warning(
                    "Assignment workspace business data cleanup failed",
                    exc_info=True,
                )
        return result
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ActiveJobConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, Any]:
    try:
        return job_payload(database.get_job(job_id))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/jobs/{job_id}/events")
async def get_job_events(job_id: str) -> list[dict[str, Any]]:
    return database.list_events(job_id)


@app.get("/api/jobs/{job_id}/artifacts")
async def get_job_artifacts(job_id: str) -> list[dict[str, Any]]:
    return database.list_artifacts(job_id)


@app.post("/api/jobs/{job_id}/pause")
async def pause_agent_job(job_id: str) -> dict[str, Any]:
    try:
        pause_job(database, event_hub, job_id)
        return job_payload(database.get_job(job_id))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (RuntimeError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/jobs/{job_id}/resume")
async def resume_agent_job(job_id: str) -> dict[str, Any]:
    try:
        resume_job(database, event_hub, job_id)
        orchestrator.wake()
        await orchestrator.dispatch()
        return job_payload(database.get_job(job_id))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (RuntimeError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/jobs/{job_id}/stop")
async def stop_agent_job(job_id: str) -> dict[str, Any]:
    try:
        stop_job(database, event_hub, job_id)
        return job_payload(database.get_job(job_id))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (RuntimeError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/jobs/{job_id}/focus-browser")
async def focus_agent_browser(job_id: str) -> dict[str, Any]:
    try:
        await focus_job_browser(job_id)
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"ok": True}


@app.get("/api/jobs/{job_id}/snapshot")
async def get_job_snapshot(job_id: str) -> dict[str, Any]:
    try:
        return await capture_job_snapshot(job_id)
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/jobs/{job_id}/browser/session")
async def job_browser_session(job_id: str):
    try:
        job_live_browser(job_id)
        return job_browser_tickets.issue(job_id)
    except RuntimeError as error:
        raise HTTPException(409, str(error)) from error


@app.websocket("/api/jobs/{job_id}/browser")
async def job_browser_stream(websocket: WebSocket, job_id: str):
    trace = database.diagnostics.trace("assignment", job_id)
    await serve_browser(websocket, job_id, job_browser_tickets.consume, job_live_browser,
                        on_error=lambda error: trace.exception(error, phase="live_browser"))


@app.post("/api/jobs/{job_id}/finish-intervention")
async def finish_intervention(job_id: str) -> dict[str, Any]:
    try:
        return job_payload(await finish_job_intervention(database, event_hub, job_id))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/jobs/{job_id}/retry")
async def retry_agent_job(job_id: str, payload: RetryJobRequest | None = None) -> dict[str, Any]:
    try:
        original = database.get_job(job_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    if original["status"] in {"queued", "running", "paused", "stopping"}:
        raise HTTPException(status_code=409, detail="任务仍在运行，不能重试")
    blocked = execution_block(database.get_assignment(original["assignment_id"]))
    if blocked: raise HTTPException(409, blocked)
    account = database.get_account(original["account_id"])
    if account["status"] != "ready":
        raise HTTPException(
            status_code=409,
            detail="账号尚未授权，请先刷新 Cookie",
        )
    if platform_login_in_progress(account["id"]):
        raise HTTPException(status_code=409, detail="当前账号仍在授权，请等待登录完成后重试")
    if not original.get("assignment_submittable"):
        raise HTTPException(status_code=409, detail="该作业当前不能提交，请重新采集后核对")
    if not effective_settings().openai_api_key:
        raise HTTPException(status_code=409, detail="请先配置并测试模型连接，再重试任务")
    ensure_assignment_execution_allowed(original["assignment_id"])
    try:
        original = await prepare_job_retry(database, job_id)
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if database.has_active_job_for_assignment(original["assignment_id"]):
        raise HTTPException(
            status_code=409,
            detail="该作业已有排队或运行中的任务",
        )
    try:
        parent_job_id, attempt = database.next_attempt_for_assignment(
            original["assignment_id"]
        )
        job = database.create_job(
            original["account_id"],
            original["assignment_id"],
            (payload.auto_evaluate if payload and payload.auto_evaluate is not None else load_preferences(database).assignments.educoder_auto_evaluate)
            if account['platform'] == 'educoder' else (payload.auto_submit if payload and payload.auto_submit is not None else bool(original["auto_submit"])),
            bool(original["interactive"]),
            parent_job_id=parent_job_id,
            attempt=attempt,
        )
    except ActiveJobConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    orchestrator.wake()
    await orchestrator.dispatch()
    return job_payload(job)


@app.post("/api/jobs/{job_id}/continue")
async def continue_agent_job(job_id: str, payload: ContinueJobRequest | None = None) -> dict[str, Any]:
    try:
        job = database.get_job(job_id)
        blocked = execution_block(database.get_assignment(job["assignment_id"]))
        if blocked: raise HTTPException(409, blocked)
        return job_payload(await continue_job_intervention(database, event_hub, effective_settings(), job_id,
            auto_evaluate=payload.auto_evaluate if payload else None))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (RuntimeError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/jobs/{job_id}/submission-status")
async def verify_job_submission(
    job_id: str,
    payload: SubmissionVerificationRequest,
) -> dict[str, Any]:
    try:
        job = await review_job_submission(
            database,
            event_hub,
            job_id,
            payload.status,
            payload.note.strip(),
        )
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (RuntimeError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    event = database.add_event(
        job_id,
        "submission_verified"
        if payload.status in {"submitted_verified", "filled_verified"}
        else "submission_reviewed",
        (
            "已人工确认提交成功"
            if payload.status == "submitted_verified"
            else (
                "已人工确认填写结果"
                if payload.status == "filled_verified"
                else "已更新人工核对结果"
            )
        ),
        {"submission_status": payload.status, "note": payload.note.strip()},
    )
    await event_hub.publish(job_id, event)
    return job_payload(job)


@app.get("/api/artifacts/{artifact_id}")
async def get_artifact(artifact_id: str) -> FileResponse:
    artifacts = [
        artifact
        for job in database.list_jobs()
        for artifact in database.list_artifacts(job["id"])
    ]
    artifact = next(
        (item for item in artifacts if item["id"] == artifact_id),
        None,
    )
    if not artifact:
        raise HTTPException(status_code=404, detail="凭证不存在")
    path = Path(artifact["path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(path)


@app.websocket("/ws/jobs/{job_id}")
async def job_websocket(websocket: WebSocket, job_id: str, after_id: int = 0) -> None:
    await websocket.accept()
    queue = event_hub.subscribe(job_id)
    last_sent = max(0, after_id)
    async def wait_for_disconnect() -> None:
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass

    disconnected = asyncio.create_task(wait_for_disconnect())
    pending_event: asyncio.Task | None = None
    try:
        for event in database.list_events(job_id, after_id=last_sent):
            await websocket.send_json(event)
            last_sent = max(last_sent, event["id"])
        while True:
            pending_event = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({pending_event, disconnected}, return_when=asyncio.FIRST_COMPLETED)
            if disconnected in done:
                await disconnected
                break
            event = pending_event.result()
            if event.get("id") is not None and event["id"] <= last_sent:
                continue
            await websocket.send_json(event)
            if event.get("id") is not None:
                last_sent = event["id"]
    except WebSocketDisconnect:
        pass
    finally:
        tasks = [task for task in (pending_event, disconnected) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        event_hub.unsubscribe(job_id, queue)


def ensure_learning_start(account_id: str) -> None:
    account = database.get_account(account_id)
    if account["status"] != "ready": raise RuntimeError("账号尚未授权，请先刷新 Cookie")
    if not platform_spec(account["platform"])["learning"]: raise RuntimeError("当前平台没有接入网课")
    if platform_login_in_progress(account_id): raise RuntimeError("该账号正在授权，请先完成登录")


app.include_router(learning_router(learning_service, ensure_collection_available, ensure_learning_start, learning_collection_lock))


@app.post("/api/notifications/test")
async def test_notification(payload: TestWebhookRequest) -> dict[str, Any]:
    effective = effective_settings()
    queued = enqueue_completion_notification(
        database,
        effective,
        {"event": "test", "message": payload.message},
    )
    configured = bool(
        settings.webhook_url
        or (
            effective.weixin_bot_token
            and effective.weixin_user_id
            and effective.weixin_context_token
        )
    )
    return {"ok": any(queued.values()), "configured": configured, "channels": queued}
