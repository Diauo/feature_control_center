from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import secrets
import shutil
import threading
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import undefer

from app.application.audit import RequestMetadata, add_audit
from app.application.auth import AuthContext
from app.application.errors import ApplicationError, AuthorizationError, ConflictError
from app.application.features import FeatureService
from app.application.settings import SettingsService
from app.domain.identity import UserRole, ValidationError
from app.domain.time import Clock
from app.infrastructure.app_host_client import AppHostClient, ProxiedResponse
from app.infrastructure.database import Database
from app.infrastructure.models import (
    CustomerFeatureDataSourceRevisionModel,
    CustomerFeatureModel,
    CustomerModel,
    FeatureConfigValueModel,
    FeatureDefinitionModel,
    FeatureVersionModel,
    UserCustomerModel,
)
from app.infrastructure.package_inspector import extract_feature_package
from app.infrastructure.paths import AppPaths


_MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
}

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class MiniAppService:
    """Authorization, static UI extraction, and API proxying for customer mini-apps."""

    def __init__(
        self,
        database: Database,
        settings: SettingsService,
        paths: AppPaths,
        app_host_client: AppHostClient,
        clock: Clock,
    ) -> None:
        self.database = database
        self.settings = settings
        self.paths = paths
        self.app_host_client = app_host_client
        self.clock = clock
        self._extract_lock = threading.Lock()

    def list_sidebar_apps(self, actor: AuthContext, *, customer_id: str | None) -> list[dict[str, Any]]:
        with self.database.session() as db:
            if customer_id:
                customer = self._require_customer_access(db, actor, customer_id)
                rows = db.execute(
                    select(CustomerFeatureModel, FeatureVersionModel, FeatureDefinitionModel.feature_key)
                    .join(FeatureVersionModel, FeatureVersionModel.id == CustomerFeatureModel.feature_version_id)
                    .join(FeatureDefinitionModel, FeatureDefinitionModel.id == CustomerFeatureModel.feature_definition_id)
                    .where(
                        CustomerFeatureModel.customer_id == customer.id,
                        CustomerFeatureModel.is_deleted.is_(False),
                        CustomerFeatureModel.is_enabled.is_(True),
                        FeatureVersionModel.app_schema_json.is_not(None),
                    )
                ).all()
                items: list[dict[str, Any]] = []
                for feature, version, feature_key in rows:
                    if not actor.has_app(feature.feature_definition_id):
                        continue
                    app_schema = json.loads(version.app_schema_json or "{}")
                    storage_schema = json.loads(version.storage_schema_json) if version.storage_schema_json else None
                    complete = self._is_config_complete(db, feature, version)
                    items.append(
                        {
                            "customerFeatureId": feature.id,
                            "definitionId": feature.feature_definition_id,
                            "key": feature_key,
                            "customerId": feature.customer_id,
                            "customerName": customer.name,
                            "versionId": version.id,
                            "versionNumber": version.version_number,
                            "name": feature.display_name,
                            "title": str(app_schema.get("title") or feature.display_name),
                            "description": str(app_schema.get("description") or feature.description),
                            "group": FeatureService._version_group(version),
                            "icon": str(app_schema.get("icon") or "layout-grid"),
                            "order": int(app_schema.get("order", 100)),
                            "status": feature.status,
                            "configurationComplete": complete,
                            "hasJob": bool(version.entrypoint),
                            "hasBackend": bool(app_schema.get("server_entrypoint")),
                            "storageEnabled": bool(storage_schema and storage_schema.get("enabled")),
                        }
                    )
                items.sort(key=lambda item: (item["order"], item["title"]))
                return items

            # "全部客户" scope: list distinct authorized apps registered for any accessible active customer.
            statement = (
                select(CustomerFeatureModel, FeatureVersionModel, FeatureDefinitionModel.feature_key)
                .join(FeatureVersionModel, FeatureVersionModel.id == CustomerFeatureModel.feature_version_id)
                .join(FeatureDefinitionModel, FeatureDefinitionModel.id == CustomerFeatureModel.feature_definition_id)
                .join(CustomerModel, CustomerModel.id == CustomerFeatureModel.customer_id)
                .where(
                    CustomerModel.is_active.is_(True),
                    CustomerFeatureModel.is_deleted.is_(False),
                    CustomerFeatureModel.is_enabled.is_(True),
                    FeatureVersionModel.app_schema_json.is_not(None),
                )
            )
            if actor.role is not UserRole.ADMIN:
                statement = statement.join(
                    UserCustomerModel,
                    UserCustomerModel.customer_id == CustomerFeatureModel.customer_id,
                ).where(UserCustomerModel.user_id == actor.user_id)
            by_definition: dict[str, dict[str, Any]] = {}
            for feature, version, feature_key in db.execute(
                statement.order_by(FeatureVersionModel.version_number.desc(), CustomerFeatureModel.updated_at.desc())
            ).all():
                if not actor.has_app(feature.feature_definition_id):
                    continue
                if feature.feature_definition_id in by_definition:
                    continue
                app_schema = json.loads(version.app_schema_json or "{}")
                storage_schema = json.loads(version.storage_schema_json) if version.storage_schema_json else None
                by_definition[feature.feature_definition_id] = {
                    "customerFeatureId": None,
                    "definitionId": feature.feature_definition_id,
                    "key": feature_key,
                    "customerId": None,
                    "customerName": "",
                    "versionId": version.id,
                    "versionNumber": version.version_number,
                    "name": feature.display_name,
                    "title": str(app_schema.get("title") or feature.display_name),
                    "description": str(app_schema.get("description") or feature.description),
                    "group": FeatureService._version_group(version),
                    "icon": str(app_schema.get("icon") or "layout-grid"),
                    "order": int(app_schema.get("order", 100)),
                    "status": "ACTIVE",
                    "configurationComplete": True,
                    "hasJob": bool(version.entrypoint),
                    "hasBackend": bool(app_schema.get("server_entrypoint")),
                    "storageEnabled": bool(storage_schema and storage_schema.get("enabled")),
                }
            result = list(by_definition.values())
            result.sort(key=lambda item: (item["order"], item["title"]))
            return result

    def resolve_customer_app(
        self,
        actor: AuthContext,
        *,
        definition_id: str,
        customer_id: str,
    ) -> dict[str, Any]:
        if not actor.has_app(definition_id):
            raise AuthorizationError("APP_PERMISSION_REQUIRED", "当前账号没有访问该应用页面的权限", status=403)
        with self.database.session() as db:
            customer = self._require_customer_access(db, actor, customer_id)
            definition = db.get(FeatureDefinitionModel, definition_id)
            if definition is None:
                raise ConflictError("APP_DEFINITION_NOT_FOUND", "应用模块不存在", status=404)
            feature = db.scalar(
                select(CustomerFeatureModel).where(
                    CustomerFeatureModel.customer_id == customer.id,
                    CustomerFeatureModel.feature_definition_id == definition.id,
                    CustomerFeatureModel.is_deleted.is_(False),
                )
            )
            if feature is None:
                return {
                    "installed": False,
                    "definitionId": definition.id,
                    "definitionName": definition.name,
                    "customerId": customer.id,
                    "customerName": customer.name,
                }
            version = db.get(FeatureVersionModel, feature.feature_version_id)
            if version is None or not version.app_schema_json:
                return {
                    "installed": False,
                    "definitionId": definition.id,
                    "definitionName": definition.name,
                    "customerId": customer.id,
                    "customerName": customer.name,
                }
            app_schema = json.loads(version.app_schema_json)
            storage_schema = json.loads(version.storage_schema_json) if version.storage_schema_json else None
            data_schema = json.loads(version.data_source_schema_json) if version.data_source_schema_json else None
            revision = (
                db.get(CustomerFeatureDataSourceRevisionModel, feature.current_data_source_revision_id)
                if feature.current_data_source_revision_id
                else None
            )
            complete = self._is_config_complete(db, feature, version)
            ready = feature.is_enabled and feature.status == "ACTIVE" and version.status == "READY" and complete
            return {
                "installed": True,
                "ready": ready,
                "customerFeatureId": feature.id,
                "definitionId": definition.id,
                "key": definition.feature_key,
                "customerId": customer.id,
                "customerName": customer.name,
                "versionId": version.id,
                "versionNumber": version.version_number,
                "name": feature.display_name,
                "title": str(app_schema.get("title") or feature.display_name),
                "description": str(app_schema.get("description") or feature.description),
                "group": FeatureService._version_group(version),
                "icon": str(app_schema.get("icon") or "layout-grid"),
                "isEnabled": feature.is_enabled,
                "status": feature.status,
                "configurationComplete": complete,
                "hasJob": bool(version.entrypoint),
                "hasBackend": bool(app_schema.get("server_entrypoint")),
                "storageEnabled": bool(storage_schema and storage_schema.get("enabled")),
                "entryUrl": f"/app-assets/{feature.id}/{version.id}/index.html",
                "apiBaseUrl": f"/api/apps/{feature.id}/api",
                "dataSourceSchema": data_schema,
                "dataSource": FeatureService._revision_dict(revision),
            }

    def resolve_asset(
        self,
        actor: AuthContext,
        *,
        customer_feature_id: str,
        version_id: str,
        asset_path: str,
    ) -> tuple[Path, str]:
        with self.database.session() as db:
            feature = self._require_authorized_app_feature(db, actor, customer_feature_id)
            if not feature.is_enabled:
                raise ConflictError("FEATURE_DISABLED", "该应用已停用，无法访问页面资源", status=409)
            if feature.feature_version_id != version_id:
                raise ConflictError("APP_VERSION_MISMATCH", "应用版本已切换，请刷新页面", status=409)
            version = db.scalar(
                select(FeatureVersionModel)
                .options(undefer(FeatureVersionModel.package_blob))
                .where(FeatureVersionModel.id == version_id)
            )
            if version is None or not version.app_schema_json:
                raise ConflictError("APP_NOT_FOUND", "应用页面资源不存在", status=404)
            app_schema = json.loads(version.app_schema_json)
            ui_dir = str(app_schema.get("ui_dir") or "ui").strip("/")
            package_filename = version.package_filename
            package_blob = bytes(version.package_blob)

        version_root = self._ensure_assets_extracted(version_id, ui_dir, package_filename, package_blob)
        ui_root = (version_root / Path(*PurePosixPath(ui_dir).parts)).resolve()
        if not ui_root.is_relative_to(version_root.resolve()) or not ui_root.is_dir():
            raise ConflictError("APP_ASSET_NOT_FOUND", "应用静态资源目录不存在", status=404)

        requested = asset_path.strip("/") or "index.html"
        parts = PurePosixPath(requested).parts
        if any(part in {"", ".", ".."} for part in parts) or "\\" in requested or "\x00" in requested:
            raise ApplicationError("INVALID_ASSET_PATH", "资源路径无效", status=400)
        candidate = (ui_root / Path(*parts)).resolve()
        if not candidate.is_relative_to(ui_root) or candidate.is_symlink() or not candidate.is_file():
            raise ConflictError("APP_ASSET_NOT_FOUND", "应用静态资源不存在", status=404)
        mimetype = _MIME_OVERRIDES.get(candidate.suffix.lower())
        if mimetype is None:
            guessed, _ = mimetypes.guess_type(candidate.name)
            mimetype = guessed or "application/octet-stream"
        return candidate, mimetype

    def proxy_api(
        self,
        actor: AuthContext,
        *,
        customer_feature_id: str,
        method: str,
        subpath: str,
        query_string: str,
        headers: dict[str, str],
        body: bytes,
        request_meta: RequestMetadata,
    ) -> ProxiedResponse:
        with self.database.session() as db:
            feature = self._require_authorized_app_feature(db, actor, customer_feature_id)
            if not feature.is_enabled or feature.status != "ACTIVE":
                raise ConflictError("FEATURE_NOT_ACTIVE", "该应用尚未处于可用状态", status=409)
            version = db.get(FeatureVersionModel, feature.feature_version_id)
            if version is None or version.status != "READY":
                raise ConflictError("FEATURE_VERSION_NOT_READY", "功能依赖尚未准备完成", status=409)
            if not version.app_schema_json:
                raise ConflictError("FEATURE_HAS_NO_APP", "该功能未声明微应用", status=409)
            app_schema = json.loads(version.app_schema_json)
            if not app_schema.get("server_entrypoint"):
                raise ConflictError("APP_BACKEND_DISABLED", "该微应用未提供后端接口", status=404)
            if not self._is_config_complete(db, feature, version):
                raise ConflictError("FEATURE_CONFIG_INCOMPLETE", "功能仍有必填配置未设置", status=409)
            active_version_id = version.id
            state_fingerprint = self._compute_state_fingerprint(db, feature, version, self.settings.timezone_name())

        forward_headers = dict(headers)
        forward_headers["X-FCC-User-Id"] = actor.user_id
        forward_headers["X-FCC-Username"] = quote(actor.username, safe="")
        forward_headers["X-FCC-User-Display-Name"] = quote(actor.display_name, safe="")
        forward_headers["X-FCC-User-Role"] = actor.role.value
        forward_headers["X-FCC-Request-Id"] = request_meta.request_id

        timeout_seconds = self.settings.app_host().request_timeout_seconds
        response = self.app_host_client.proxy(
            customer_feature_id=customer_feature_id,
            state_fingerprint=state_fingerprint,
            method=method.upper(),
            subpath=subpath,
            query_string=query_string,
            headers=forward_headers,
            body=body,
            timeout_seconds=timeout_seconds,
        )
        if method.upper() in _MUTATING_METHODS:
            with self.database.session() as db:
                add_audit(
                    db,
                    now=self.clock.now(),
                    request=request_meta,
                    action="app.api.mutate",
                    outcome="success" if response.status < 400 else "failure",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="customer_feature",
                    target_id=customer_feature_id,
                    details={
                        "method": method.upper(),
                        "subpath": ("/" + subpath.lstrip("/"))[:200],
                        "status": response.status,
                    },
                )
        return ProxiedResponse(
            status=response.status,
            headers=response.headers,
            body=response.body,
            active_version_id=active_version_id,
        )

    def _ensure_assets_extracted(
        self, version_id: str, ui_dir: str, package_filename: str, package_blob: bytes
    ) -> Path:
        assets_root = self.paths.app_assets_dir.resolve()
        assets_root.mkdir(parents=True, exist_ok=True)
        target = (assets_root / version_id).resolve()
        if target.parent != assets_root:
            raise ApplicationError("INVALID_VERSION_ID", "版本编号无效", status=400)
        marker = target / ".fcc-assets-ready"
        if marker.is_file():
            return target
        with self._extract_lock:
            if marker.is_file():
                return target
            staging = assets_root / f".staging-{version_id}-{secrets.token_hex(4)}"
            staging.mkdir(parents=True, exist_ok=True)
            try:
                extract_feature_package(package_filename, package_blob, staging, prefix=ui_dir)
                (staging / ".fcc-assets-ready").write_text("ok\n", encoding="utf-8")
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
                os.replace(staging, target)
            except ValidationError as exc:
                shutil.rmtree(staging, ignore_errors=True)
                raise ConflictError("APP_ASSET_EXTRACT_FAILED", "应用静态资源解包失败", status=500) from exc
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            return target

    @staticmethod
    def _compute_state_fingerprint(
        db: Any,
        feature: CustomerFeatureModel,
        version: FeatureVersionModel,
        timezone_name: str,
    ) -> str:
        digest = hashlib.sha256()
        digest.update(version.id.encode("utf-8"))
        digest.update(b"\0")
        digest.update((feature.current_data_source_revision_id or "").encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(feature.updated_at).encode("ascii"))
        digest.update(b"\0")
        digest.update(timezone_name.encode("utf-8"))
        rows = db.scalars(
            select(FeatureConfigValueModel)
            .where(FeatureConfigValueModel.customer_feature_id == feature.id)
            .order_by(FeatureConfigValueModel.config_key)
        ).all()
        for row in rows:
            digest.update(b"\0")
            digest.update(row.config_key.encode("utf-8"))
            digest.update(b"=")
            if row.value_json is not None:
                digest.update(row.value_json.encode("utf-8"))
            if row.encrypted_value is not None:
                digest.update(row.encrypted_value)
        return digest.hexdigest()[:32]

    def _require_authorized_app_feature(
        self, db: Any, actor: AuthContext, customer_feature_id: str
    ) -> CustomerFeatureModel:
        feature = db.get(CustomerFeatureModel, customer_feature_id)
        if feature is None or feature.is_deleted:
            raise ConflictError("CUSTOMER_FEATURE_NOT_FOUND", "客户功能不存在或已删除", status=404)
        self._require_customer_access(db, actor, feature.customer_id)
        if not actor.has_app(feature.feature_definition_id):
            raise AuthorizationError("APP_PERMISSION_REQUIRED", "当前账号没有访问该应用页面的权限", status=403)
        return feature

    @staticmethod
    def _require_customer_access(db: Any, actor: AuthContext, customer_id: str) -> CustomerModel:
        customer = db.get(CustomerModel, customer_id)
        if customer is None or not customer.is_active:
            raise ConflictError("CUSTOMER_NOT_AVAILABLE", "客户不存在或已停用", status=404)
        if actor.role is not UserRole.ADMIN and db.get(UserCustomerModel, (actor.user_id, customer_id)) is None:
            raise AuthorizationError("CUSTOMER_ACCESS_DENIED", "无权访问这个客户", status=403)
        return customer

    @staticmethod
    def _is_config_complete(
        db: Any,
        feature: CustomerFeatureModel,
        version: FeatureVersionModel,
    ) -> bool:
        schema = json.loads(version.config_schema_json)
        rows = {
            row.config_key: row
            for row in db.scalars(
                select(FeatureConfigValueModel).where(FeatureConfigValueModel.customer_feature_id == feature.id)
            )
        }
        return FeatureService._config_complete(schema, rows)
