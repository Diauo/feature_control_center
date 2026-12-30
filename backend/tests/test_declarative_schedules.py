"""声明式预置定时任务（__meta__.schedules）与自定义定时入口的端到端测试。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from sqlalchemy import select

from app.infrastructure.models import AuditLogModel, RunEventModel, ScheduledTaskModel
from test_bootstrap_and_sessions import initialize

PASSWORD = "StrongPassword123!"
from test_phase_b_features import upload
from test_phase_c_runner import make_worker, wait_terminal


def _schedule_pkg(
    name: str,
    *,
    key: str = "demo_sched_pkg",
    require_secret: bool = False,
    schedules: list[dict] | None = None,
    extra_funcs: str = "",
) -> bytes:
    cfg = {
        "mode": {"type": "string", "required": True, "default": "live"},
    }
    if require_secret:
        cfg["api_token"] = {"type": "secret", "required": True}
    meta = {
        "key": key,
        "name": name,
        "entrypoint": "run",
        "configs": cfg,
        "storage": {"enabled": True, "quota_mb": 64},
        "app": {
            "title": name,
            "icon": "boxes",
            "ui_dir": "ui",
            "server_entrypoint": "create_app",
        },
    }
    if schedules is not None:
        meta["schedules"] = schedules
    init_py = f"""
__meta__ = {meta!r}

def run(ctx):
    ctx.log.info("ENTRYPOINT_RUN_EXECUTED")

def sync_incremental(ctx):
    ctx.log.info("ENTRYPOINT_INCREMENTAL_EXECUTED")

def create_app(ctx):
    from app.sdk import MiniApp
    app = MiniApp(ctx)
    @app.get("/ping")
    def ping(req):
        return {{"ok": True}}
    return app
{extra_funcs}
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("__init__.py", init_py.strip() + "\n")
        zf.writestr("ui/index.html", "<!doctype html><h1>ok</h1>")
    return buf.getvalue()


def test_declarative_schedules_auto_provision_auto_enable_and_custom_entrypoint(client, app, tmp_path: Path):
    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    customer = client.get("/api/customers").get_json()["items"][0]

    pkg_v1 = _schedule_pkg(
        "预置定时演示",
        require_secret=True,
        schedules=[
            {
                "key": "incremental_sync",
                "name": "预置定时演示 · 增量同步",
                "cron": "*/15 * * * *",
                "entrypoint": "sync_incremental",
                "enabled": True,
                "description": "每 15 分钟增量拉取",
            },
            {
                "key": "nightly_full",
                "name": "预置定时演示 · 夜间全量",
                "cron": "0 3 * * *",
                "enabled": False,
            },
        ],
    )
    uploaded = upload(client, csrf, customer["id"], pkg_v1, "sched-v1.zip")
    assert uploaded.status_code == 201, uploaded.get_json()
    feature = client.get(f"/api/customers/{customer['id']}/features").get_json()["items"][0]

    # 必填 secret 尚未配置：enabled=True 的预置任务应先以停用建档并标记 autoEnableOnConfig=True
    sched_res = client.get(f"/api/schedules?scope=customer&customerId={customer['id']}")
    assert sched_res.status_code == 200
    items = {item["presetKey"]: item for item in sched_res.get_json()["items"]}
    assert set(items) == {"incremental_sync", "nightly_full"}
    assert items["incremental_sync"]["isEnabled"] is False
    assert items["incremental_sync"]["autoEnableOnConfig"] is True
    assert items["incremental_sync"]["entrypoint"] == "sync_incremental"
    assert items["nightly_full"]["isEnabled"] is False
    assert items["nightly_full"]["autoEnableOnConfig"] is False
    assert items["nightly_full"]["entrypoint"] is None

    # 补齐必填配置后，autoEnableOnConfig=True 的任务应自动启用，而 enabled=False 的保持停用
    reauth = client.post("/api/auth/reauthenticate", headers={"X-CSRF-Token": csrf}, json={"password": PASSWORD})
    assert reauth.status_code == 200
    cfg_res = client.put(
        f"/api/customer-features/{feature['id']}/config",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"mode": "live", "api_token": "secret-123"}, "clearSecrets": []},
    )
    assert cfg_res.status_code == 200, cfg_res.get_json()

    sched_after = {
        item["presetKey"]: item
        for item in client.get(f"/api/schedules?scope=customer&customerId={customer['id']}").get_json()["items"]
    }
    assert sched_after["incremental_sync"]["isEnabled"] is True
    assert sched_after["incremental_sync"]["autoEnableOnConfig"] is False
    assert sched_after["incremental_sync"]["nextRunAt"] is not None
    assert sched_after["nightly_full"]["isEnabled"] is False

    # 管理员手动改 Cron 后，升级新版本不覆盖管理员配置，但会补齐新增的预置任务
    inc_id = sched_after["incremental_sync"]["id"]
    edited = client.put(
        f"/api/schedules/{inc_id}",
        headers={"X-CSRF-Token": csrf},
        json={
            "name": "自定义名称",
            "cronExpression": "*/30 * * * *",
            "isEnabled": True,
        },
    )
    assert edited.status_code == 200

    pkg_v2 = _schedule_pkg(
        "预置定时演示",
        require_secret=True,
        schedules=[
            {
                "key": "incremental_sync",
                "name": "新版默认名不应覆盖",
                "cron": "*/5 * * * *",
                "entrypoint": "sync_incremental",
                "enabled": True,
            },
            {
                "key": "hourly_check",
                "name": "新增每小时校验",
                "cron": "0 * * * *",
                "enabled": True,
            },
        ],
    )
    up_v2 = client.post(
        "/api/admin/features/versions",
        headers={"X-CSRF-Token": csrf},
        data={
            "customerId": customer["id"],
            "activateImmediately": "true",
            "package": (io.BytesIO(pkg_v2), "sched-v2.zip"),
        },
        content_type="multipart/form-data",
    )
    assert up_v2.status_code == 201, up_v2.get_json()
    sched_v2 = {
        item["presetKey"]: item
        for item in client.get(f"/api/schedules?scope=customer&customerId={customer['id']}").get_json()["items"]
    }
    assert sched_v2["incremental_sync"]["name"] == "自定义名称"
    assert sched_v2["incremental_sync"]["cronExpression"] == "*/30 * * * *"
    assert "hourly_check" in sched_v2
    assert sched_v2["hourly_check"]["isEnabled"] is True

    # 真正触发 incremental_sync 定时任务，验证 Runner 调用的是 sync_incremental(ctx) 而非 run(ctx)
    services = app.extensions["fcc_services"]
    now = services.clock.now()
    with services.database.session() as db:
        task = db.get(ScheduledTaskModel, inc_id)
        assert task is not None
        task.next_run_at = now - 1
    handled = services.schedules.handle_due(inc_id)
    assert handled is not None
    assert handled["lastOutcome"] == "ENQUEUED"
    request_id = handled["lastRunRequestId"]
    assert request_id is not None

    worker = make_worker(app, "sched-entrypoint-worker")
    try:
        finished = wait_terminal(worker, services, request_id)
        assert finished.status == "SUCCEEDED"
    finally:
        worker.shutdown()

    with services.database.session() as db:
        messages = [
            ev.message
            for ev in db.scalars(select(RunEventModel).where(RunEventModel.run_request_id == request_id))
        ]
        audit_actions = [
            row.action
            for row in db.scalars(
                select(AuditLogModel).where(
                    AuditLogModel.action.in_(("schedule.preset.create", "schedule.preset.auto_enabled"))
                )
            )
        ]
    assert any("ENTRYPOINT_INCREMENTAL_EXECUTED" in m for m in messages)
    assert not any("ENTRYPOINT_RUN_EXECUTED" in m for m in messages)
    assert "schedule.preset.create" in audit_actions
    assert "schedule.preset.auto_enabled" in audit_actions


def test_declarative_schedules_rejects_invalid_cron_and_missing_entrypoint(client, app, tmp_path: Path):
    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    customer = client.get("/api/customers").get_json()["items"][0]

    bad_cron = _schedule_pkg(
        "非法Cron",
        key="bad_cron_pkg",
        schedules=[{"key": "s1", "name": "坏周期", "cron": "not a cron"}],
    )
    res1 = upload(client, csrf, customer["id"], bad_cron, "bad-cron.zip")
    assert res1.status_code == 400
    assert res1.get_json()["error"]["code"] == "INVALID_SCHEDULE_CRON"

    missing_entry = _schedule_pkg(
        "缺入口函数",
        key="missing_entry_pkg",
        schedules=[{"key": "s1", "name": "缺函数", "cron": "0 * * * *", "entrypoint": "nonexistent_fn"}],
    )
    res2 = upload(client, csrf, customer["id"], missing_entry, "missing-entry.zip")
    assert res2.status_code == 400
    assert res2.get_json()["error"]["code"] == "SCHEDULE_ENTRYPOINT_NOT_FOUND"
