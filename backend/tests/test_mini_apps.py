from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.domain.identity import ValidationError
from app.infrastructure.models import AuditLogModel
from app.infrastructure.package_inspector import FeaturePackageInspector, PackageLimits
from app.runner.app_host import AppHostManager
from app.runner.dependencies import DependencyPreparer
from app.runner.materializer import RunMaterializer, ScriptIdentity
from app.runner.worker import RunnerWorker
from conftest import initialize
from test_menu_permissions import _create_user, _operator_client
from test_phase_b_features import LIMITS, PASSWORD, upload
from test_phase_c_runner import wait_terminal


def _mini_app_zip(
    name: str,
    *,
    entrypoint: str | None = "run",
    server_entrypoint: str | None = "create_app",
    icon: str = "barcode",
    storage_enabled: bool = True,
    include_index: bool = True,
    extra_code: str = "",
    index_html: str = "<!doctype html><html><body><h1>Mini App</h1><script src='/app-assets/_fcc_bridge.js'></script></body></html>",
    async_factory: bool = False,
) -> bytes:
    metadata: dict[str, Any] = {
        "name": name,
        "description": "微应用测试包",
        "configs": {
            "label": {"type": "string", "label": "标签", "required": True, "default": "alpha"},
            "api_token": {"type": "secret", "label": "接口密钥", "required": True},
        },
        "app": {
            "title": f"{name}页面",
            "icon": icon,
            "ui_dir": "ui",
            "server_entrypoint": server_entrypoint,
            "order": 10,
        },
    }
    if entrypoint is not None:
        metadata["entrypoint"] = entrypoint
    if storage_enabled:
        metadata["storage"] = {"enabled": True, "quota_mb": 128}

    parts = [
        "import sqlite3",
        "from pathlib import Path",
        "from app.sdk import AppHttpError, AppResponse, MiniApp",
        f"__meta__ = {metadata!r}",
    ]
    if entrypoint:
        parts.append(
            f"""
def {entrypoint}(ctx):
    storage = ctx.get_storage_dir()
    if storage is not None:
        conn = sqlite3.connect(storage / 'data.db')
        conn.execute('CREATE TABLE IF NOT EXISTS items (sku TEXT PRIMARY KEY, label TEXT, secret_ok INTEGER)')
        conn.execute(
            'INSERT OR REPLACE INTO items (sku, label, secret_ok) VALUES (?, ?, ?)',
            ('SKU-FROM-JOB', str(ctx.config.get('label')), 1 if ctx.config.get_secret('api_token') else 0),
        )
        conn.commit()
        conn.close()
    ctx.log.info('batch synced', label=ctx.config.get('label'))
"""
        )
    if server_entrypoint:
        def_kw = "async def" if async_factory else "def"
        parts.append(
            f"""
{def_kw} {server_entrypoint}(ctx):
    app = MiniApp(ctx)

    @app.get('/items')
    def list_items(req):
        storage = ctx.get_storage_dir()
        rows = []
        if storage is not None and (storage / 'data.db').exists():
            conn = sqlite3.connect(storage / 'data.db')
            rows = [{{'sku': r[0], 'label': r[1], 'secretOk': bool(r[2])}} for r in conn.execute('SELECT sku, label, secret_ok FROM items ORDER BY sku')]
            conn.close()
        return {{
            'customer': ctx.customer_name,
            'label': ctx.config.get('label'),
            'secretMatch': ctx.config.get_secret('api_token') == 'top-secret-token',
            'actorName': req.display_name,
            'actorRole': req.role,
            'items': rows,
        }}

    @app.post('/items')
    def add_item(req):
        body = req.json()
        sku = str(body.get('sku', '')).strip()
        if not sku:
            raise AppHttpError(400, 'SKU_REQUIRED', 'SKU 不能为空')
        storage = ctx.get_storage_dir()
        assert storage is not None
        conn = sqlite3.connect(storage / 'data.db')
        conn.execute('CREATE TABLE IF NOT EXISTS items (sku TEXT PRIMARY KEY, label TEXT, secret_ok INTEGER)')
        conn.execute('INSERT OR REPLACE INTO items (sku, label, secret_ok) VALUES (?, ?, ?)', (sku, str(ctx.config.get('label')), 1))
        conn.commit()
        conn.close()
        return AppResponse.json({{'created': sku}}, status=201, headers={{'Set-Cookie': 'evil=1; Path=/', 'X-Custom-App': 'yes'}})
    {extra_code}
    return app
"""
        )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("__init__.py", "\n".join(parts))
        if include_index:
            archive.writestr("ui/index.html", index_html)
            archive.writestr("ui/app.js", "console.log('ready');\n")
    return buffer.getvalue()


def _make_app_host_worker(app, runner_id: str = "mini-app-test") -> tuple[RunnerWorker, AppHostManager]:
    services = app.extensions["fcc_services"]
    instance_key = services.instance.prepare_key(True)
    app_host = AppHostManager(
        database=services.database,
        settings=services.settings,
        paths=services.paths,
        config_cipher=services.features.cipher,
        instance_key=instance_key,
        script_identity=ScriptIdentity(),
    )
    worker = RunnerWorker(
        database=services.database,
        settings=services.settings,
        clock=services.clock,
        materializer=RunMaterializer(
            services.database,
            services.paths,
            services.runs.snapshot_cipher,
            ScriptIdentity(),
        ),
        dependency_preparer=DependencyPreparer(
            services.database,
            services.settings,
            services.clock,
            app.extensions["test_environment_builder"],
        ),
        runner_id=runner_id,
        app_host=app_host,
    )
    return worker, app_host


def test_mini_app_metadata_validation_and_pure_app_guards(client, tmp_path: Path):
    inspector = FeaturePackageInspector()
    # Dual-capability package passes
    dual = inspector.inspect("dual.zip", _mini_app_zip("双能测试"), LIMITS)
    assert dual.metadata.entrypoint == "run"
    assert dual.metadata.app_schema is not None
    assert dual.metadata.app_schema["icon"] == "barcode"
    assert dual.metadata.storage_schema == {"enabled": True, "quota_mb": 128}

    # Pure-app package without job entrypoint passes
    pure = inspector.inspect("pure.zip", _mini_app_zip("纯应用测试", entrypoint=None), LIMITS)
    assert pure.metadata.entrypoint == ""
    assert pure.metadata.app_schema is not None

    # Invalid icon rejected
    with pytest.raises(ValidationError, match="图标"):
        inspector.inspect("bad-icon.zip", _mini_app_zip("坏图标", icon="evil-svg"), LIMITS)

    # Missing ui/index.html rejected
    with pytest.raises(ValidationError, match="index.html"):
        inspector.inspect("no-ui.zip", _mini_app_zip("缺页面", include_index=False), LIMITS)

    # Async factory rejected
    with pytest.raises(ValidationError, match="同步微应用入口"):
        inspector.inspect("async.zip", _mini_app_zip("异步入口", async_factory=True), LIMITS)

    # Pure-app feature cannot be manually run or scheduled
    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    customer_id = client.get("/api/customers").get_json()["items"][0]["id"]
    uploaded = upload(client, csrf, customer_id, _mini_app_zip("仅页面应用", entrypoint=None), "pure-app.zip")
    assert uploaded.status_code == 201, uploaded.get_json()
    feature = client.get(f"/api/customers/{customer_id}/features").get_json()["items"][0]
    assert feature["hasJob"] is False
    assert feature["hasApp"] is True

    client.put(
        f"/api/customer-features/{feature['id']}/config",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"label": "alpha", "api_token": "top-secret-token"}, "clearSecrets": []},
    )
    run_attempt = client.post(f"/api/customer-features/{feature['id']}/runs", headers={"X-CSRF-Token": csrf})
    assert run_attempt.status_code == 409
    assert run_attempt.get_json()["error"]["code"] == "FEATURE_HAS_NO_JOB"

    sched_attempt = client.post(
        "/api/schedules",
        headers={"X-CSRF-Token": csrf},
        json={
            "customerId": customer_id,
            "customerFeatureId": feature["id"],
            "name": "非法定时",
            "cronExpression": "0 9 * * *",
            "isEnabled": True,
        },
    )
    assert sched_attempt.status_code == 409
    assert sched_attempt.get_json()["error"]["code"] == "FEATURE_HAS_NO_JOB"


def test_mini_app_explicit_permissions_and_customer_isolation(client, app, tmp_path: Path):
    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    customer_a = client.get("/api/customers").get_json()["items"][0]
    customer_b = client.post(
        "/api/admin/customers",
        headers={"X-CSRF-Token": csrf},
        json={"name": "客户乙", "description": ""},
    ).get_json()["customer"]

    uploaded = upload(client, csrf, customer_a["id"], _mini_app_zip("商品条码查询"), "barcode.zip")
    assert uploaded.status_code == 201, uploaded.get_json()
    feature_a = client.get(f"/api/customers/{customer_a['id']}/features").get_json()["items"][0]
    definition_id = feature_a["definitionId"]

    # Admin sees app definitions and sidebar apps immediately
    app_defs = client.get("/api/admin/app-definitions").get_json()["items"]
    assert [item["definitionId"] for item in app_defs] == [definition_id]
    admin_sidebar = client.get(f"/api/apps/sidebar?scope=customer&customerId={customer_a['id']}").get_json()["items"]
    assert len(admin_sidebar) == 1
    assert admin_sidebar[0]["title"] == "商品条码查询页面"

    # Operator linked to customer_a does NOT get app access until explicitly granted
    created = _create_user(client, csrf, username="op-barcode", customer_ids=(customer_a["id"],))
    assert created["user"]["appDefinitionIds"] == []
    op_client, _ = _operator_client(app, created)
    assert op_client.get(f"/api/apps/sidebar?scope=customer&customerId={customer_a['id']}").get_json()["items"] == []
    denied = op_client.get(f"/api/apps/resolve/{definition_id}?customerId={customer_a['id']}")
    assert denied.status_code == 403
    assert denied.get_json()["error"]["code"] == "APP_PERMISSION_REQUIRED"
    assert op_client.get(f"/app-assets/{feature_a['id']}/{feature_a['versionId']}/index.html").status_code == 403

    # Admin grants app permission -> takes effect immediately without relogin
    granted = client.patch(
        f"/api/admin/users/{created['user']['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"appDefinitionIds": [definition_id]},
    )
    assert granted.status_code == 200
    assert granted.get_json()["user"]["appDefinitionIds"] == [definition_id]

    op_sidebar = op_client.get(f"/api/apps/sidebar?scope=customer&customerId={customer_a['id']}").get_json()["items"]
    assert [item["definitionId"] for item in op_sidebar] == [definition_id]
    resolved = op_client.get(f"/api/apps/resolve/{definition_id}?customerId={customer_a['id']}")
    assert resolved.status_code == 200
    assert resolved.get_json()["installed"] is True

    # Operator still cannot access customer_b
    cross = op_client.get(f"/api/apps/resolve/{definition_id}?customerId={customer_b['id']}")
    assert cross.status_code == 403
    assert cross.get_json()["error"]["code"] == "CUSTOMER_ACCESS_DENIED"


def test_mini_app_end_to_end_job_storage_proxy_security_and_lifecycle(client, app, tmp_path: Path):
    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    customer_a = client.get("/api/customers").get_json()["items"][0]
    customer_b = client.post(
        "/api/admin/customers",
        headers={"X-CSRF-Token": csrf},
        json={"name": "客户乙", "description": ""},
    ).get_json()["customer"]

    uploaded = upload(client, csrf, customer_a["id"], _mini_app_zip("库存微应用"), "dual-app.zip")
    assert uploaded.status_code == 201, uploaded.get_json()
    feature_a = client.get(f"/api/customers/{customer_a['id']}/features").get_json()["items"][0]
    configured = client.put(
        f"/api/customer-features/{feature_a['id']}/config",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"label": "warehouse-a", "api_token": "top-secret-token"}, "clearSecrets": []},
    )
    assert configured.status_code == 200

    # Verify static asset security headers vs platform headers
    asset_resp = client.get(f"/app-assets/{feature_a['id']}/{feature_a['versionId']}/index.html")
    assert asset_resp.status_code == 200
    assert b"Mini App" in asset_resp.data
    assert asset_resp.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in asset_resp.headers["Content-Security-Policy"]
    bridge_resp = client.get("/app-assets/_fcc_bridge.js")
    assert bridge_resp.status_code == 200 and b"window.FCCApp" in bridge_resp.data
    assert client.get("/api/health/live").headers["X-Frame-Options"] == "DENY"

    # Start Runner with AppHost, run batch job -> writes to private storage
    services = app.extensions["fcc_services"]
    worker, app_host = _make_app_host_worker(app)
    worker.start()
    try:
        run_req = client.post(f"/api/customer-features/{feature_a['id']}/runs", headers={"X-CSRF-Token": csrf})
        assert run_req.status_code == 202
        request_id = run_req.get_json()["run"]["requestId"]
        run = wait_terminal(worker, services, request_id)
        assert run.status == "SUCCEEDED"

        # Mini-app API reads SQLite written by batch job + receives decoded Chinese display name
        listed = client.get(f"/api/apps/{feature_a['id']}/api/items")
        assert listed.status_code == 200, listed.get_json()
        body = listed.get_json()
        assert body["customer"] == "客户甲"
        assert body["label"] == "warehouse-a"
        assert body["secretMatch"] is True
        assert body["actorName"] == "测试管理员"
        assert body["actorRole"] == "admin"
        assert body["items"] == [{"sku": "SKU-FROM-JOB", "label": "warehouse-a", "secretOk": True}]
        assert app_host.active_worker_count() == 1

        # Mutating call requires CSRF; strips Set-Cookie; writes audit log
        no_csrf = client.post(f"/api/apps/{feature_a['id']}/api/items", json={"sku": "SKU-NO-CSRF"})
        assert no_csrf.status_code == 403
        created_item = client.post(
            f"/api/apps/{feature_a['id']}/api/items",
            headers={"X-CSRF-Token": csrf},
            json={"sku": "SKU-FROM-APP"},
        )
        assert created_item.status_code == 201, created_item.get_json()
        assert created_item.get_json() == {"created": "SKU-FROM-APP"}
        assert "Set-Cookie" not in created_item.headers
        assert created_item.headers.get("X-Custom-App") == "yes"

        with services.database.session() as db:
            audit = db.scalar(
                select(AuditLogModel).where(
                    AuditLogModel.action == "app.api.mutate",
                    AuditLogModel.target_id == feature_a["id"],
                )
            )
            assert audit is not None
            assert json.loads(audit.details_json)["subpath"] == "/items"

        # Config change invalidates warm worker so next request sees updated value
        updated_cfg = client.put(
            f"/api/customer-features/{feature_a['id']}/config",
            headers={"X-CSRF-Token": csrf},
            json={"values": {"label": "warehouse-a-v2"}, "clearSecrets": []},
        )
        assert updated_cfg.status_code == 200
        refreshed = client.get(f"/api/apps/{feature_a['id']}/api/items").get_json()
        assert refreshed["label"] == "warehouse-a-v2"
        assert len(refreshed["items"]) == 2

        # Copy to Customer B: Customer B gets its own empty private storage
        copied = client.post(
            f"/api/admin/customer-features/{feature_a['id']}/copy",
            headers={"X-CSRF-Token": csrf},
            json={"targetCustomerIds": [customer_b["id"]]},
        )
        assert copied.status_code == 200
        feature_b_id = copied.get_json()["items"][0]["customerFeatureId"]
        client.put(
            f"/api/customer-features/{feature_b_id}/config",
            headers={"X-CSRF-Token": csrf},
            json={"values": {"label": "warehouse-b", "api_token": "top-secret-token"}, "clearSecrets": []},
        )
        listed_b = client.get(f"/api/apps/{feature_b_id}/api/items")
        assert listed_b.status_code == 200
        assert listed_b.get_json()["customer"] == "客户乙"
        assert listed_b.get_json()["items"] == []

        # App host settings update works
        settings_updated = client.put(
            "/api/admin/settings",
            headers={"X-CSRF-Token": csrf},
            json={"values": {"apps.max_warm_workers": 4, "apps.idle_timeout_seconds": 120, "apps.request_timeout_seconds": 15}},
        )
        assert settings_updated.status_code == 200
        assert settings_updated.get_json()["values"]["apps.max_warm_workers"] == 4

        # Soft deleting customer feature A stops worker and purges private storage while preserving runs
        storage_a = services.paths.app_storage_dir / feature_a["id"]
        assert storage_a.is_dir()
        deleted = client.delete(f"/api/admin/customer-features/{feature_a['id']}", headers={"X-CSRF-Token": csrf})
        assert deleted.status_code == 200, deleted.get_json()
        assert deleted.get_json()["storageCleared"] is True
        assert not storage_a.exists()
        assert client.get(f"/api/runs/{request_id}").status_code == 200
    finally:
        worker.shutdown()
    assert app_host.active_worker_count() == 0


def test_starter_mini_app_example_runs_end_to_end_and_evicts_lru(client, app, tmp_path: Path):
    starter_dir = Path(__file__).resolve().parents[2] / "examples" / "feature-packages" / "mini_app_starter"
    assert starter_dir.is_dir()

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for file_path in sorted(starter_dir.rglob("*")):
            if file_path.is_file() and file_path.name != "README.md":
                archive.write(file_path, file_path.relative_to(starter_dir).as_posix())
    package_bytes = buffer.getvalue()

    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    customer_a = client.get("/api/customers").get_json()["items"][0]
    customer_b = client.post(
        "/api/admin/customers",
        headers={"X-CSRF-Token": csrf},
        json={"name": "客户乙", "description": ""},
    ).get_json()["customer"]

    uploaded = upload(client, csrf, customer_a["id"], package_bytes, "mini_app_starter.zip")
    assert uploaded.status_code == 201, uploaded.get_json()
    feature_a = client.get(f"/api/customers/{customer_a['id']}/features").get_json()["items"][0]
    client.put(
        f"/api/customer-features/{feature_a['id']}/config",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"source_label": "深圳主仓", "api_token": "starter-secret"}, "clearSecrets": []},
    )
    copied = client.post(
        f"/api/admin/customer-features/{feature_a['id']}/copy",
        headers={"X-CSRF-Token": csrf},
        json={"targetCustomerIds": [customer_b["id"]]},
    ).get_json()
    feature_b_id = copied["items"][0]["customerFeatureId"]
    client.put(
        f"/api/customer-features/{feature_b_id}/config",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"source_label": "香港分仓", "api_token": "starter-secret-b"}, "clearSecrets": []},
    )

    # Limit warm workers to 1 to verify LRU eviction
    client.put(
        "/api/admin/settings",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"apps.max_warm_workers": 1}},
    )

    services = app.extensions["fcc_services"]
    worker, app_host = _make_app_host_worker(app, runner_id="starter-e2e")
    worker.start()
    try:
        run_id = client.post(
            f"/api/customer-features/{feature_a['id']}/runs",
            headers={"X-CSRF-Token": csrf},
        ).get_json()["run"]["requestId"]
        assert wait_terminal(worker, services, run_id).status == "SUCCEEDED"

        meta_a = client.get(f"/api/apps/{feature_a['id']}/api/meta")
        assert meta_a.status_code == 200, meta_a.get_json()
        assert meta_a.get_json()["sourceLabel"] == "深圳主仓"
        assert meta_a.get_json()["hasSecret"] is True

        items_a = client.get(f"/api/apps/{feature_a['id']}/api/items?q=SKU-DEMO-001").get_json()["items"]
        assert [item["code"] for item in items_a] == ["SKU-DEMO-001"]

        added = client.post(
            f"/api/apps/{feature_a['id']}/api/items",
            headers={"X-CSRF-Token": csrf},
            json={"code": "SKU-MANUAL-9", "title": "手工录入商品"},
        )
        assert added.status_code == 201
        assert app_host.active_worker_count() == 1

        # Accessing customer B evicts customer A's warm worker (max_warm_workers=1)
        meta_b = client.get(f"/api/apps/{feature_b_id}/api/meta")
        assert meta_b.status_code == 200
        assert meta_b.get_json()["sourceLabel"] == "香港分仓"
        assert app_host.active_worker_count() == 1

        # Static assets from starter ui/ serve cleanly
        assert client.get(f"/app-assets/{feature_a['id']}/{feature_a['versionId']}/app.js").status_code == 200
        assert client.get(f"/app-assets/{feature_a['id']}/{feature_a['versionId']}/styles.css").status_code == 200
    finally:
        worker.shutdown()
    assert app_host.active_worker_count() == 0


def test_mini_app_hardening_concurrent_cold_start_utf8_paths_headers_and_cleanup(client, app, tmp_path: Path):
    from concurrent.futures import ThreadPoolExecutor

    extra_routes = """
    @app.get('/echo/<sku>')
    def echo_sku(req):
        return AppResponse.json(
            {'sku': req.params['sku'], 'label': ctx.config.get('label')},
            headers={
                'X-Frame-Options': 'ALLOWALL',
                'Access-Control-Allow-Origin': '*',
                'Content-Security-Policy': "default-src *",
                'Set-Cookie': 'pwn=1',
            },
        )
"""
    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    customer_id = client.get("/api/customers").get_json()["items"][0]["id"]
    uploaded = upload(
        client,
        csrf,
        customer_id,
        _mini_app_zip("安全加固测试", extra_code=extra_routes),
        "hardening.zip",
    )
    assert uploaded.status_code == 201, uploaded.get_json()
    feature = client.get(f"/api/customers/{customer_id}/features").get_json()["items"][0]
    client.put(
        f"/api/customer-features/{feature['id']}/config",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"label": "first", "api_token": "top-secret-token"}, "clearSecrets": []},
    )

    services = app.extensions["fcc_services"]
    # Static asset extraction must ONLY extract ui/ and never leak __init__.py
    asset = client.get(f"/app-assets/{feature['id']}/{feature['versionId']}/index.html")
    assert asset.status_code == 200
    extracted_dir = services.paths.app_assets_dir / feature["versionId"]
    assert (extracted_dir / "ui" / "index.html").is_file()
    assert not (extracted_dir / "__init__.py").exists()

    # Stale crashed worker directories are scrubbed on AppHost startup
    stale_dir = services.paths.temp_dir / "app-workers" / "stale-crash-dir"
    stale_dir.mkdir(parents=True, exist_ok=True)
    (stale_dir / "input.json").write_text('{"secret":"old"}', encoding="utf-8")

    worker, app_host = _make_app_host_worker(app, runner_id="hardening-test")
    worker.start()
    assert not stale_dir.exists()
    try:
        # 6 concurrent cold-start requests must all succeed and spawn only 1 worker
        spawn_count = 0
        original_spawn = app_host._spawn_worker

        def counting_spawn(*args, **kwargs):
            nonlocal spawn_count
            spawn_count += 1
            return original_spawn(*args, **kwargs)

        app_host._spawn_worker = counting_spawn  # type: ignore[method-assign]

        def call_once(index: int):
            return app_host.proxy_request(
                customer_feature_id=feature["id"],
                state_fingerprint="cold-start-fp",
                method="GET",
                target_path=f"/echo/SKU-{index}",
                headers={"X-FCC-User-Id": "u1", "X-FCC-Username": "admin", "X-FCC-User-Role": "admin"},
                body=b"",
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(call_once, range(6)))
        assert all(status == 200 for status, _, _ in results)
        assert spawn_count == 1
        assert app_host.active_worker_count() == 1

        # Chinese UTF-8 path parameter & literal %20 (encoded as %2520) without double-unquote
        zh_resp = client.get(f"/api/apps/{feature['id']}/api/echo/白色T恤-001")
        assert zh_resp.status_code == 200, zh_resp.get_json()
        assert zh_resp.get_json()["sku"] == "白色T恤-001"
        # Blocked security headers from plugin must NOT override platform headers
        assert zh_resp.headers.get("X-Frame-Options") == "DENY"
        assert "Access-Control-Allow-Origin" not in zh_resp.headers
        assert "Set-Cookie" not in zh_resp.headers
        assert "default-src *" not in zh_resp.headers.get("Content-Security-Policy", "")

        pct_resp = client.get(f"/api/apps/{feature['id']}/api/echo/SKU%2520A")
        assert pct_resp.status_code == 200
        assert pct_resp.get_json()["sku"] == "SKU%20A"

        # Same-second config change (frozen clock!) still changes state fingerprint and refreshes worker
        client.put(
            f"/api/customer-features/{feature['id']}/config",
            headers={"X-CSRF-Token": csrf},
            json={"values": {"label": "second-same-second"}, "clearSecrets": []},
        )
        after_cfg = client.get(f"/api/apps/{feature['id']}/api/echo/check")
        assert after_cfg.status_code == 200
        assert after_cfg.get_json()["label"] == "second-same-second"

        # Runner-side purge_storage works via AppHost RPC even if local storage_root is disabled on Web
        storage_dir = services.paths.app_storage_dir / feature["id"]
        storage_dir.mkdir(parents=True, exist_ok=True)
        (storage_dir / "private.db").write_bytes(b"sqlite-data")
        original_root = services.features.app_storage_root
        services.features.app_storage_root = None
        try:
            deleted = client.delete(f"/api/admin/customer-features/{feature['id']}", headers={"X-CSRF-Token": csrf})
            assert deleted.status_code == 200, deleted.get_json()
            assert deleted.get_json()["storageCleared"] is True
            assert not storage_dir.exists()
        finally:
            services.features.app_storage_root = original_root
    finally:
        worker.shutdown()


def test_mini_app_strict_audit_regressions(client, app, tmp_path: Path):
    """Regression suite covering Unicode usernames, trailing slash, disabled assets,
    Unix-socket address_string, retiring worker shutdown, revive storage cleanup,
    scheduled dual->pure-app upgrade, app.ui_dir error code, and bridge auth check.
    """
    extra_routes = """
    @app.get('/')
    def root_get(req):
        return {'root': True, 'username': req.username, 'displayName': req.display_name}

    @app.post('/')
    def root_post(req):
        return {'posted': True, 'username': req.username}, 201
"""
    # 1. Invalid app.ui_dir reports INVALID_APP_UI_DIR (not INVALID_DATA_SOURCE_FILENAME)
    bad_ui_buf = io.BytesIO()
    with zipfile.ZipFile(bad_ui_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "__init__.py",
            "__meta__ = {'name': '坏目录', 'app': {'title': '坏目录', 'ui_dir': '../escape', 'server_entrypoint': None}}\n",
        )
        zf.writestr("ui/index.html", "<h1>x</h1>")
    with pytest.raises(ValidationError) as exc_info:
        FeaturePackageInspector().inspect("bad-ui.zip", bad_ui_buf.getvalue(), LIMITS)
    assert exc_info.value.code == "INVALID_APP_UI_DIR"

    # 2. Bridge script only triggers auth-expired for AUTHENTICATION_REQUIRED
    bridge = client.get("/app-assets/_fcc_bridge.js")
    assert bridge.status_code == 401  # requires auth

    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    bridge_authed = client.get("/app-assets/_fcc_bridge.js")
    assert bridge_authed.status_code == 200
    assert b"AUTHENTICATION_REQUIRED" in bridge_authed.data

    customer = client.get("/api/customers").get_json()["items"][0]
    dual_pkg = _mini_app_zip("审计回归应用", entrypoint="run", extra_code=extra_routes)
    uploaded = upload(client, csrf, customer["id"], dual_pkg, "audit-dual.zip")
    assert uploaded.status_code == 201, uploaded.get_json()
    feature = client.get(f"/api/customers/{customer['id']}/features").get_json()["items"][0]
    definition_id = feature["definitionId"]
    client.put(
        f"/api/customer-features/{feature['id']}/config",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"label": "ok", "api_token": "top-secret-token"}, "clearSecrets": []},
    )

    # 3. Unicode Chinese username calling mini-app API works end-to-end (no latin-1 crash)
    created_zh = _create_user(
        client,
        csrf,
        username="仓库操作员01",
        customer_ids=(customer["id"],),
    )
    client.patch(
        f"/api/admin/users/{created_zh['user']['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"appDefinitionIds": [definition_id]},
    )
    zh_client, zh_csrf = _operator_client(app, created_zh)

    services = app.extensions["fcc_services"]
    worker, app_host = _make_app_host_worker(app, runner_id="audit-regressions")
    worker.start()
    try:
        # Unix socket empty client_address must not throw IndexError
        handler_cls = app_host._build_handler()
        dummy = handler_cls.__new__(handler_cls)
        dummy.client_address = ""
        assert dummy.address_string() == "unix"

        # Trailing slash GET & POST /api/apps/{id}/api/ works with Unicode username
        root_get = zh_client.get(f"/api/apps/{feature['id']}/api/")
        assert root_get.status_code == 200, root_get.get_json()
        assert root_get.get_json() == {"root": True, "username": "仓库操作员01", "displayName": "仓库操作员01"}

        root_post = zh_client.post(
            f"/api/apps/{feature['id']}/api/",
            headers={"X-CSRF-Token": zh_csrf},
            json={"hello": "world"},
        )
        assert root_post.status_code == 201, root_post.get_json()
        assert root_post.get_json()["username"] == "仓库操作员01"

        # Oversized body without Content-Length (Waitress chunked simulation) is rejected with 413 in Web
        oversized = zh_client.post(
            f"/api/apps/{feature['id']}/api/",
            headers={"X-CSRF-Token": zh_csrf, "Content-Type": "application/octet-stream"},
            input_stream=io.BytesIO(b"x" * (20 * 1024 * 1024 + 8)),
            environ_base={"wsgi.input_terminated": True},
        )
        assert oversized.status_code == 413
        assert oversized.get_json()["error"]["code"] == "REQUEST_TOO_LARGE"

        # Retiring-but-in-flight worker is tracked in _retiring and cleaned up by shutdown
        warm = app_host._workers[feature["id"]]
        warm.in_flight = 1
        app_host.invalidate(feature["id"])
        assert feature["id"] not in app_host._workers
        assert id(warm) in app_host._retiring
        assert warm.is_alive()
    finally:
        worker.shutdown()
    assert not warm.is_alive()
    assert not app_host._retiring

    # 4. Disabled customer feature blocks /app-assets/... with 409 FEATURE_DISABLED
    disabled = client.patch(
        f"/api/admin/customer-features/{feature['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"isEnabled": False},
    )
    assert disabled.status_code == 200
    blocked_asset = client.get(f"/app-assets/{feature['id']}/{feature['versionId']}/index.html")
    assert blocked_asset.status_code == 409
    assert blocked_asset.get_json()["error"]["code"] == "FEATURE_DISABLED"

    # Re-enable feature
    client.patch(
        f"/api/admin/customer-features/{feature['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"isEnabled": True},
    )

    # 5. Scheduled dual feature upgraded to pure-app version -> scheduler skips cleanly instead of crashing
    sched_resp = client.post(
        "/api/schedules",
        headers={"X-CSRF-Token": csrf},
        json={
            "customerId": customer["id"],
            "customerFeatureId": feature["id"],
            "name": "每日同步",
            "cronExpression": "0 9 * * *",
            "isEnabled": True,
        },
    )
    assert sched_resp.status_code == 201
    sched_id = sched_resp.get_json()["schedule"]["id"]

    pure_v2 = _mini_app_zip("审计回归应用", entrypoint=None, extra_code=extra_routes)
    v2_upload = upload(client, csrf, customer["id"], pure_v2, "audit-pure-v2.zip")
    assert v2_upload.status_code == 201, v2_upload.get_json()
    v2_id = v2_upload.get_json()["version"]["id"]
    act = client.post(
        f"/api/admin/customer-features/{feature['id']}/activate-version",
        headers={"X-CSRF-Token": csrf},
        json={"versionId": v2_id, "useDefaultDataSource": False},
    )
    assert act.status_code == 200

    # Force schedule due now and run handle_due
    from app.infrastructure.models import ScheduledTaskModel

    with services.database.session() as db:
        task_row = db.get(ScheduledTaskModel, sched_id)
        assert task_row is not None
        task_row.next_run_at = services.clock.now()
    handled = services.schedules.handle_due(sched_id)
    assert handled is not None
    assert handled["lastOutcome"] == "SKIPPED_UNAVAILABLE"

    # Re-enabling schedule on pure-app version via PUT is also rejected cleanly
    upd_sched = client.put(
        f"/api/schedules/{sched_id}",
        headers={"X-CSRF-Token": csrf},
        json={"name": "每日同步", "cronExpression": "0 9 * * *", "isEnabled": True},
    )
    assert upd_sched.status_code == 409
    assert upd_sched.get_json()["error"]["code"] == "FEATURE_HAS_NO_JOB"

    # 6. Soft-delete + stale storage left behind (simulating offline Runner on Linux) -> revive purges it
    deleted = client.delete(f"/api/admin/customer-features/{feature['id']}", headers={"X-CSRF-Token": csrf})
    assert deleted.status_code == 200
    stale_storage = services.paths.app_storage_dir / feature["id"]
    stale_storage.mkdir(parents=True, exist_ok=True)
    (stale_storage / "leftover.db").write_bytes(b"stale-data")

    revived = upload(client, csrf, customer["id"], pure_v2, "audit-pure-v2.zip")
    assert revived.status_code == 201, revived.get_json()
    assert revived.get_json()["restored"] is True
    assert not stale_storage.exists()

    # 7. Upload with activateImmediately=true: succeeds when idle, safely skips when a run is active
    dual_v3 = _mini_app_zip("审计回归应用", entrypoint="run", extra_code=extra_routes + "\n# v3\n")
    v3_auto = client.post(
        "/api/admin/features/versions",
        headers={"X-CSRF-Token": csrf},
        data={
            "customerId": customer["id"],
            "activateImmediately": "true",
            "package": (io.BytesIO(dual_v3), "audit-v3.zip"),
        },
        content_type="multipart/form-data",
    )
    assert v3_auto.status_code == 201, v3_auto.get_json()
    v3_body = v3_auto.get_json()
    assert v3_body["activatedForCustomer"] is True
    assert v3_body["activationSkippedReason"] is None

    # Re-fill config so a run can be queued, then upload v4 with activateImmediately=true while run is QUEUED
    client.put(
        f"/api/customer-features/{feature['id']}/config",
        headers={"X-CSRF-Token": csrf},
        json={"values": {"label": "ok", "api_token": "top-secret-token"}, "clearSecrets": []},
    )
    queued = client.post(f"/api/customer-features/{feature['id']}/runs", headers={"X-CSRF-Token": csrf})
    assert queued.status_code == 202, queued.get_json()

    dual_v4 = _mini_app_zip("审计回归应用", entrypoint="run", extra_code=extra_routes + "\n# v4\n")
    v4_guarded = client.post(
        "/api/admin/features/versions",
        headers={"X-CSRF-Token": csrf},
        data={
            "customerId": customer["id"],
            "activateImmediately": "true",
            "package": (io.BytesIO(dual_v4), "audit-v4.zip"),
        },
        content_type="multipart/form-data",
    )
    assert v4_guarded.status_code == 201, v4_guarded.get_json()
    v4_body = v4_guarded.get_json()
    assert v4_body["activatedForCustomer"] is False
    assert v4_body["activationSkippedReason"] == "FEATURE_RUN_ACTIVE"
    assert v4_body["activationNotice"]

    # Active version stays on v3 while run is queued
    cf_after = client.get(f"/api/customers/{customer['id']}/features").get_json()["items"][0]
    assert cf_after["versionId"] == v3_body["version"]["id"]

    # 8. Mini-app proxy exposes X-FCC-Active-Version-Id matching current version
    worker2, _ = _make_app_host_worker(app, runner_id="audit-ver-hdr")
    worker2.start()
    try:
        resp_hdr = zh_client.get(f"/api/apps/{feature['id']}/api/")
        assert resp_hdr.status_code == 200
        assert resp_hdr.headers.get("X-FCC-Active-Version-Id") == v3_body["version"]["id"]
    finally:
        worker2.shutdown()


def test_immutable_feature_key_rename_and_group_filtering(client, tmp_path: Path):
    """Uploading a renamed package with the same key appends a new version instead of splitting definitions."""
    session = initialize(client, tmp_path / "data", password=PASSWORD)
    csrf = session["csrfToken"]
    customer = client.get("/api/customers").get_json()["items"][0]

    def make_pkg(*, key: str, name: str, group: str, with_app: bool = True, tag: str = "v1") -> bytes:
        buf = io.BytesIO()
        app_block = (
            f'"app": {{"title": {name!r}, "group": {group!r}, "icon": "boxes", "ui_dir": "ui", "server_entrypoint": "create_app", "order": 10}},'
            if with_app
            else ""
        )
        init_src = (
            "from app.sdk import MiniApp\n"
            f"__meta__ = {{'key': {key!r}, 'name': {name!r}, 'group': {group!r}, 'description': '{tag}', 'entrypoint': 'run', {app_block}}}\n"
            "def run(ctx): pass\n"
            "def create_app(ctx): return MiniApp(ctx)\n"
        )
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("__init__.py", init_src)
            if with_app:
                zf.writestr("ui/index.html", f"<h1>{name} {tag}</h1>")
        return buf.getvalue()

    # Upload v1 under old Chinese name with immutable key
    r1 = upload(client, csrf, customer["id"], make_pkg(key="order_hub", name="旧订单工具", group="仓配物流", tag="v1"), "v1.zip")
    assert r1.status_code == 201, r1.get_json()
    def_id_1 = r1.get_json()["version"]["definitionId"]

    # Upload v2 with a brand-new Chinese name but SAME key -> stays under the SAME definition as version 2!
    r2 = upload(
        client,
        csrf,
        customer["id"],
        make_pkg(key="order_hub", name="仓配订单中心", group="仓配物流", tag="v2"),
        "v2.zip",
    )
    assert r2.status_code == 201, r2.get_json()
    assert r2.get_json()["version"]["definitionId"] == def_id_1
    assert r2.get_json()["version"]["versionNumber"] == 2

    # Upload a second pure-job package in another group
    r3 = upload(
        client,
        csrf,
        customer["id"],
        make_pkg(key="finance_sync", name="财务对账同步", group="财务核算", with_app=False, tag="v1"),
        "fin.zip",
    )
    assert r3.status_code == 201, r3.get_json()

    # Admin definitions filter by group, kind, and key search
    defs_all = client.get("/api/admin/feature-definitions").get_json()
    assert set(defs_all["groups"]) == {"仓配物流", "财务核算"}
    assert len(defs_all["items"]) == 2
    by_key = client.get("/api/admin/feature-definitions?search=order_hub").get_json()["items"]
    assert len(by_key) == 1 and by_key[0]["name"] == "仓配订单中心" and len(by_key[0]["versions"]) == 2
    jobs_only = client.get("/api/admin/feature-definitions?kind=job_only").get_json()["items"]
    assert [item["key"] for item in jobs_only] == ["finance_sync"]

    # Customer features filter by single customer + group + kind
    cf_all = client.get(f"/api/customer-features?scope=customer&customerId={customer['id']}").get_json()
    assert set(cf_all["groups"]) == {"仓配物流", "财务核算"}
    cf_app = client.get(
        f"/api/customer-features?scope=customer&customerId={customer['id']}&kind=app&group=%E4%BB%93%E9%85%8D%E7%89%A9%E6%B5%81"
    ).get_json()
    assert [item["key"] for item in cf_app["items"]] == ["order_hub"]
    assert cf_app["groups"] == ["仓配物流"]

    # Granular deletion & library install/restore/purge lifecycle
    v1_id = r1.get_json()["version"]["id"]
    v2_id = r2.get_json()["version"]["id"]
    cf_order_id = cf_app["items"][0]["id"]

    # v1 is currently active -> cannot be deleted (409 VERSION_IN_USE)
    del_v1_busy = client.delete(f"/api/admin/feature-versions/{v1_id}", headers={"X-CSRF-Token": csrf})
    assert del_v1_busy.status_code == 409
    assert del_v1_busy.get_json()["error"]["code"] == "VERSION_IN_USE"

    # Switch customer to v2 -> now v1 can be safely deleted without affecting v2 or customer feature!
    sw = client.post(
        f"/api/admin/customer-features/{cf_order_id}/activate-version",
        headers={"X-CSRF-Token": csrf},
        json={"versionId": v2_id, "useDefaultDataSource": False},
    )
    assert sw.status_code == 200
    del_v1_ok = client.delete(f"/api/admin/feature-versions/{v1_id}", headers={"X-CSRF-Token": csrf})
    assert del_v1_ok.status_code == 200, del_v1_ok.get_json()
    assert del_v1_ok.get_json()["deleted"] is True
    assert del_v1_ok.get_json()["definitionRemoved"] is False

    # Definition still has v2 and is still active for customer
    def_after = client.get("/api/admin/feature-definitions?search=order_hub").get_json()["items"][0]
    assert [v["id"] for v in def_after["versions"]] == [v2_id]
    assert def_after["canDeleteDefinition"] is False

    # Removing from customer leaves definition in platform library; one-click install restores it without re-uploading ZIP!
    rm_cf = client.delete(f"/api/admin/customer-features/{cf_order_id}", headers={"X-CSRF-Token": csrf})
    assert rm_cf.status_code == 200
    lib_view = client.get(
        f"/api/admin/feature-definitions?customerId={customer['id']}&membership=available"
    ).get_json()
    assert [item["key"] for item in lib_view["items"]] == ["order_hub"]
    assert lib_view["counts"] == {"installed": 1, "available": 1}
    inst_view = client.get(
        f"/api/admin/feature-definitions?customerId={customer['id']}&membership=installed"
    ).get_json()
    assert [item["key"] for item in inst_view["items"]] == ["finance_sync"]

    restored = client.post(
        f"/api/admin/feature-definitions/{def_id_1}/install",
        headers={"X-CSRF-Token": csrf},
        json={"customerId": customer["id"]},
    )
    assert restored.status_code == 200, restored.get_json()
    assert restored.get_json()["restored"] is True
    assert restored.get_json()["feature"]["versionId"] == v2_id

    # Removing again and then purging unused definition cleans everything cleanly
    assert client.delete(f"/api/admin/customer-features/{cf_order_id}", headers={"X-CSRF-Token": csrf}).status_code == 200
    purged = client.delete(f"/api/admin/feature-definitions/{def_id_1}", headers={"X-CSRF-Token": csrf})
    assert purged.status_code == 200, purged.get_json()
    assert purged.get_json()["deleted"] is True
    assert client.get("/api/admin/feature-definitions?search=order_hub").get_json()["items"] == []
