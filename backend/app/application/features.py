from __future__ import annotations

import hashlib
import json
import shutil
import sys
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer

from app.application.audit import RequestMetadata, add_audit
from app.application.auth import AuthContext, AuthService
from app.application.errors import ApplicationError, AuthorizationError, ConflictError
from app.application.runs import ACTIVE_RUN_STATUSES
from app.application.schedules import CronSchedule
from app.application.settings import SettingsService
from app.domain.feature_metadata import validate_config_value
from app.domain.identity import MenuKey, UserRole, ValidationError
from app.domain.time import Clock
from app.infrastructure.database import Database
from app.infrastructure.models import (
    CustomerFeatureDataSourceRevisionModel,
    CustomerFeatureModel,
    CustomerModel,
    FeatureConfigValueModel,
    FeatureDefinitionModel,
    FeatureVersionDefaultDataSourceModel,
    FeatureVersionModel,
    RunModel,
    RuntimeEnvironmentModel,
    ScheduledTaskModel,
    UserCustomerModel,
)
from app.infrastructure.package_inspector import FeaturePackageInspector
from app.infrastructure.runtime_environment import dependency_request_fingerprint
from app.security.config_cipher import ConfigCipher


_UNSET = Ellipsis


@dataclass(frozen=True, slots=True)
class DownloadedFile:
    filename: str
    content: bytes
    sha256: str


@dataclass(frozen=True, slots=True)
class ExecutionInputs:
    customer_feature_id: str
    feature_version_id: str
    data_source_revision_id: str | None
    config: dict[str, Any]


class FeatureService:
    def __init__(
        self,
        database: Database,
        settings: SettingsService,
        auth: AuthService,
        clock: Clock,
        inspector: FeaturePackageInspector,
        cipher: ConfigCipher,
        *,
        app_storage_root: Path | None = None,
        app_assets_root: Path | None = None,
        on_feature_invalidated: Callable[[str], None] | None = None,
        on_feature_storage_purge: Callable[[str], bool | None] | None = None,
    ) -> None:
        self.database = database
        self.settings = settings
        self.auth = auth
        self.clock = clock
        self.inspector = inspector
        self.cipher = cipher
        self.app_storage_root = app_storage_root
        self.app_assets_root = app_assets_root
        self.on_feature_invalidated = on_feature_invalidated
        self.on_feature_storage_purge = on_feature_storage_purge

    def register_package(
        self,
        *,
        actor: AuthContext,
        customer_id: str,
        filename: str,
        content: bytes,
        activate_immediately: bool = False,
        request: RequestMetadata,
    ) -> dict[str, Any]:
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor)
        try:
            package = self.inspector.inspect(
                filename,
                content,
                self.settings.package_limits(),
                self.settings.allowed_package_formats(),
            )
            if package.default_data_source and (
                not package.default_data_source.content
                or len(package.default_data_source.content) > self.settings.data_source_max_bytes()
            ):
                raise ValidationError("DEFAULT_DATA_SOURCE_SIZE_INVALID", "包内默认数据源为空或超过系统大小限制")
        except ValidationError as exc:
            with self.database.session() as db:
                add_audit(
                    db,
                    now=self.clock.now(),
                    request=request,
                    action="admin.feature_version.upload",
                    outcome="denied",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="feature_package",
                    details={"errorCode": exc.code, "packageSize": len(content)},
                )
            raise
        now = self.clock.now()
        feature_key = package.metadata.key
        with self.database.session() as db:
            self._require_customer_access(db, actor, customer_id)
            normalized_name = unicodedata.normalize("NFKC", package.metadata.name).strip().casefold()
            definition = None
            if feature_key:
                definition = db.scalar(
                    select(FeatureDefinitionModel).where(FeatureDefinitionModel.feature_key == feature_key)
                )
                if definition is not None:
                    if definition.name_normalized != normalized_name:
                        conflict = db.scalar(
                            select(FeatureDefinitionModel.id).where(
                                FeatureDefinitionModel.name_normalized == normalized_name,
                                FeatureDefinitionModel.id != definition.id,
                            )
                        )
                        if conflict is not None:
                            raise ConflictError(
                                "FEATURE_NAME_CONFLICT",
                                f"名称「{package.metadata.name}」已被其他功能占用，请更换名称",
                                status=409,
                            )
                        definition.name = package.metadata.name
                        definition.name_normalized = normalized_name
                else:
                    by_name = db.scalar(
                        select(FeatureDefinitionModel).where(FeatureDefinitionModel.name_normalized == normalized_name)
                    )
                    if by_name is not None:
                        if by_name.feature_key is not None and by_name.feature_key != feature_key:
                            raise ConflictError(
                                "FEATURE_NAME_CONFLICT",
                                f"名称「{package.metadata.name}」已绑定标识 {by_name.feature_key}，与新包 key={feature_key} 冲突",
                                status=409,
                            )
                        by_name.feature_key = feature_key
                        definition = by_name
            else:
                definition = db.scalar(
                    select(FeatureDefinitionModel).where(FeatureDefinitionModel.name_normalized == normalized_name)
                )

            if definition is None:
                definition = FeatureDefinitionModel(
                    id=uuid.uuid4().hex,
                    feature_key=feature_key,
                    name=package.metadata.name,
                    name_normalized=normalized_name,
                    created_at=now,
                    created_by=actor.user_id,
                )
                db.add(definition)
                db.flush()
            definition_id = definition.id
            duplicate = db.scalar(
                select(FeatureVersionModel.id).where(
                    FeatureVersionModel.feature_definition_id == definition.id,
                    FeatureVersionModel.package_sha256 == package.package_sha256,
                )
            )
            if duplicate:
                deleted_registration = db.scalar(select(CustomerFeatureModel).where(
                    CustomerFeatureModel.customer_id == customer_id,
                    CustomerFeatureModel.feature_definition_id == definition.id,
                    CustomerFeatureModel.is_deleted.is_(True),
                ))
                duplicate_version = db.get(FeatureVersionModel, duplicate) if deleted_registration else None
                if duplicate_version is None or duplicate_version.status not in ("READY", "PREPARING"):
                    raise ConflictError("FEATURE_PACKAGE_EXISTS", "这个功能包内容已经登记过", status=409)
                default = db.scalar(
                    select(FeatureVersionDefaultDataSourceModel)
                    .options(undefer(FeatureVersionDefaultDataSourceModel.content))
                    .where(FeatureVersionDefaultDataSourceModel.feature_version_id == duplicate_version.id)
                )
                self._revive_customer_feature(
                    db,
                    deleted_registration,
                    version=duplicate_version,
                    config_schema=self._config_schema(duplicate_version),
                    data_schema=self._data_schema(duplicate_version),
                    default_source=default,
                    actor_user_id=actor.user_id,
                    now=now,
                )
                self._provision_preset_schedules(
                    db,
                    feature=deleted_registration,
                    version=duplicate_version,
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    request=request,
                    now=now,
                )
                revived_feature_id = deleted_registration.id
                add_audit(
                    db,
                    now=now,
                    request=request,
                    action="admin.feature_version.upload",
                    outcome="success",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="feature_version",
                    target_id=duplicate_version.id,
                    details={"definitionId": definition.id, "version": duplicate_version.version_number, "customerId": customer_id, "restored": True},
                )
                duplicate_version_id = duplicate_version.id
                restored_duplicate = True
            else:
                restored_duplicate = False
                revived_feature_id = None
                duplicate_version_id = None
        if restored_duplicate and duplicate_version_id is not None:
            if revived_feature_id:
                self._purge_app_storage(revived_feature_id)
            return {
                "version": self.get_version(duplicate_version_id),
                "activatedForCustomer": True,
                "restored": True,
                "activationSkippedReason": None,
                "activationNotice": None,
            }

        with self.database.session() as db:
            self._require_customer_access(db, actor, customer_id)
            definition = db.get(FeatureDefinitionModel, definition_id)
            assert definition is not None
            version_number = (db.scalar(select(func.max(FeatureVersionModel.version_number)).where(
                FeatureVersionModel.feature_definition_id == definition.id
            )) or 0) + 1
            environment: RuntimeEnvironmentModel | None = None
            version_status = "READY"
            prepare_error = None
            if package.requirements_text:
                fingerprint = dependency_request_fingerprint(package.requirements_text, package.offline_wheels)
                environment = db.scalar(
                    select(RuntimeEnvironmentModel).where(RuntimeEnvironmentModel.request_fingerprint == fingerprint)
                )
                if environment is None:
                    environment = RuntimeEnvironmentModel(
                        id=uuid.uuid4().hex,
                        request_fingerprint=fingerprint,
                        resolved_fingerprint=None,
                        python_version=f"{sys.version_info.major}.{sys.version_info.minor}",
                        requirements_text=package.requirements_text,
                        resolved_lock_text=None,
                        wheel_manifest_json=None,
                        environment_path=None,
                        status="PREPARING",
                        failure_summary=None,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(environment)
                    db.flush()
                    version_status = "PREPARING"
                elif environment.status == "READY":
                    version_status = "READY"
                elif environment.status == "FAILED":
                    environment.status = "PREPARING"
                    environment.failure_summary = None
                    environment.updated_at = now
                    version_status = "PREPARING"
                else:
                    version_status = "PREPARING"
            version = FeatureVersionModel(
                id=uuid.uuid4().hex,
                feature_definition_id=definition.id,
                version_number=version_number,
                name=package.metadata.name,
                description=package.metadata.description,
                entrypoint=package.metadata.entrypoint,
                metadata_json=json.dumps(package.metadata.as_dict(), ensure_ascii=False, separators=(",", ":")),
                metadata_warnings_json=json.dumps(package.metadata.warnings, ensure_ascii=False),
                config_schema_json=json.dumps(package.metadata.config_schema, ensure_ascii=False, separators=(",", ":")),
                data_source_schema_json=json.dumps(package.metadata.data_source_schema, ensure_ascii=False, separators=(",", ":")) if package.metadata.data_source_schema else None,
                app_schema_json=json.dumps(package.metadata.app_schema, ensure_ascii=False, separators=(",", ":")) if package.metadata.app_schema else None,
                storage_schema_json=json.dumps(package.metadata.storage_schema, ensure_ascii=False, separators=(",", ":")) if package.metadata.storage_schema else None,
                schedules_schema_json=json.dumps(list(package.metadata.schedules_schema), ensure_ascii=False, separators=(",", ":")) if package.metadata.schedules_schema else None,
                package_filename=package.package_filename,
                package_sha256=package.package_sha256,
                package_size=len(package.package_content),
                package_blob=package.package_content,
                source_encoding=package.source_encoding,
                requirements_text=package.requirements_text,
                runtime_environment_id=environment.id if environment else None,
                status=version_status,
                prepare_error=prepare_error,
                uploaded_by=actor.user_id,
                created_at=now,
            )
            db.add(version)
            db.flush()
            if package.default_data_source:
                default = package.default_data_source
                db.add(FeatureVersionDefaultDataSourceModel(
                    feature_version_id=version.id,
                    filename=default.filename,
                    size=len(default.content),
                    sha256=default.sha256,
                    content=default.content,
                ))
            customer_feature = db.scalar(select(CustomerFeatureModel).where(
                CustomerFeatureModel.customer_id == customer_id,
                CustomerFeatureModel.feature_definition_id == definition.id,
            ))
            restored = customer_feature is not None and customer_feature.is_deleted
            if restored:
                self._revive_customer_feature(
                    db,
                    customer_feature,
                    version=version,
                    config_schema=package.metadata.config_schema,
                    data_schema=package.metadata.data_source_schema,
                    default_source=package.default_data_source,
                    actor_user_id=actor.user_id,
                    now=now,
                )
                self._provision_preset_schedules(
                    db,
                    feature=customer_feature,
                    version=version,
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    request=request,
                    now=now,
                )
            activated = customer_feature is None or restored
            activation_skipped_reason: str | None = None
            activation_notice: str | None = None
            invalidated_feature_id: str | None = None
            if customer_feature is None:
                customer_feature = CustomerFeatureModel(
                    id=uuid.uuid4().hex,
                    customer_id=customer_id,
                    feature_definition_id=definition.id,
                    feature_version_id=version.id,
                    display_name=version.name,
                    description=version.description,
                    is_enabled=True,
                    status="PREPARING" if version.status == "PREPARING" else "ACTIVE",
                    current_data_source_revision_id=None,
                    created_at=now,
                    updated_at=now,
                    created_by=actor.user_id,
                )
                db.add(customer_feature)
                db.flush()
                self._initialize_config_defaults(db, customer_feature.id, package.metadata.config_schema, actor.user_id, now)
                if package.default_data_source:
                    revision = self._create_data_source_revision(
                        db, customer_feature.id, 1, "DEFAULT", version.id,
                        package.default_data_source.filename, package.default_data_source.content, actor.user_id, now,
                    )
                    customer_feature.current_data_source_revision_id = revision.id
                customer_feature.status = self._derive_status(customer_feature, version, package.metadata.data_source_schema)
                self._provision_preset_schedules(
                    db,
                    feature=customer_feature,
                    version=version,
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    request=request,
                    now=now,
                )
            elif not restored and activate_immediately:
                active_runs = db.scalar(
                    select(func.count(RunModel.request_id)).where(
                        RunModel.customer_feature_id == customer_feature.id,
                        RunModel.status.in_(("QUEUED", "STARTING", "RUNNING", "STOPPING")),
                    )
                )
                schema = package.metadata.data_source_schema
                current_rev = (
                    db.get(CustomerFeatureDataSourceRevisionModel, customer_feature.current_data_source_revision_id)
                    if customer_feature.current_data_source_revision_id
                    else None
                )
                incompatible = bool(
                    current_rev
                    and schema
                    and schema.get("extensions")
                    and PurePath(current_rev.filename).suffix.lower() not in schema["extensions"]
                )
                if version.status != "READY":
                    activation_skipped_reason = "VERSION_PREPARING"
                    activation_notice = "新版本正在后台准备依赖环境，待状态变为 READY 后请点击「用于当前客户」切换。"
                elif active_runs:
                    activation_skipped_reason = "FEATURE_RUN_ACTIVE"
                    activation_notice = "当前客户该功能有任务正在排队或运行，已安全保留旧版本执行；待任务结束后请点击「用于当前客户」切换。"
                elif incompatible:
                    activation_skipped_reason = "DATA_SOURCE_INCOMPATIBLE"
                    activation_notice = "新版本数据源格式与当前文件不兼容，暂未自动切换，请在确认后手动切换。"
                else:
                    self._apply_version_switch_in_tx(
                        db,
                        feature=customer_feature,
                        version=version,
                        use_default_data_source=False,
                        actor=actor,
                        now=now,
                        request=request,
                    )
                    activated = True
                    invalidated_feature_id = customer_feature.id
            add_audit(
                db,
                now=now,
                request=request,
                action="admin.feature_version.upload",
                outcome="success",
                actor_user_id=actor.user_id,
                session_id=actor.session_id,
                target_type="feature_version",
                target_id=version.id,
                details={
                    "definitionId": definition.id,
                    "version": version_number,
                    "customerId": customer_id,
                    "activated": activated,
                    "restored": restored,
                    "activateImmediately": activate_immediately,
                    "activationSkippedReason": activation_skipped_reason,
                },
            )
            version_id = version.id
            revived_id = customer_feature.id if restored and customer_feature is not None else None
        if revived_id:
            self._purge_app_storage(revived_id)
        if invalidated_feature_id:
            self._notify_invalidated(invalidated_feature_id)
        return {
            "version": self.get_version(version_id),
            "activatedForCustomer": activated,
            "restored": restored,
            "activationSkippedReason": activation_skipped_reason,
            "activationNotice": activation_notice,
        }

    def retry_prepare(self, *, actor: AuthContext, version_id: str, request: RequestMetadata) -> dict[str, Any]:
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor)
        with self.database.session() as db:
            version = db.scalar(select(FeatureVersionModel).where(
                FeatureVersionModel.id == version_id
            ))
            if version is None:
                raise ConflictError("FEATURE_VERSION_NOT_FOUND", "功能版本不存在", status=404)
            if not version.runtime_environment_id:
                return self._version_dict(db, version)
            environment = db.get(RuntimeEnvironmentModel, version.runtime_environment_id)
            if environment is None:
                raise ConflictError("ENVIRONMENT_NOT_FOUND", "依赖环境记录不存在", status=409)
            environment.status = "PREPARING"
            environment.failure_summary = None
            environment.updated_at = self.clock.now()
            linked = db.scalars(select(FeatureVersionModel).where(
                FeatureVersionModel.runtime_environment_id == environment.id
            )).all()
            for item in linked:
                item.status = "PREPARING"
                item.prepare_error = None
            add_audit(db, now=self.clock.now(), request=request, action="admin.feature_version.prepare.retry", outcome="success", actor_user_id=actor.user_id, session_id=actor.session_id, target_type="feature_version", target_id=version.id)
        return self.get_version(version_id)

    @staticmethod
    def _version_group(version: FeatureVersionModel | None) -> str:
        if version is None:
            return ""
        if version.app_schema_json:
            app_schema = json.loads(version.app_schema_json)
            grp = str(app_schema.get("group") or "").strip()
            if grp:
                return grp
        meta = json.loads(version.metadata_json or "{}")
        return str(meta.get("group") or "").strip()

    def list_definitions(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        search: str = "",
        kind: str = "",
        group: str = "",
        customer_id: str | None = None,
        membership: str = "",
        actor: AuthContext | None = None,
    ) -> tuple[list[dict[str, Any]], int, list[str], int | None, int | None]:
        if kind and kind not in {"app", "job_only"}:
            raise ConflictError("INVALID_FEATURE_KIND", "功能形态筛选值无效")
        if membership and membership not in {"installed", "available"}:
            raise ConflictError("INVALID_FEATURE_MEMBERSHIP", "功能归属筛选值无效")
        needle = search.strip().casefold()
        group_filter = group.strip()
        with self.database.session() as db:
            installed_def_ids: set[str] | None = None
            if customer_id:
                if actor is not None:
                    self._require_customer_access(db, actor, customer_id)
                installed_def_ids = set(
                    db.scalars(
                        select(CustomerFeatureModel.feature_definition_id).where(
                            CustomerFeatureModel.customer_id == customer_id,
                            CustomerFeatureModel.is_deleted.is_(False),
                        )
                    ).all()
                )
            definitions = db.scalars(
                select(FeatureDefinitionModel).order_by(FeatureDefinitionModel.name)
            ).all()
            all_entries: list[dict[str, Any]] = []
            groups_set: set[str] = set()
            installed_count = 0 if installed_def_ids is not None else None
            available_count = 0 if installed_def_ids is not None else None
            for definition in definitions:
                versions = db.scalars(
                    select(FeatureVersionModel)
                    .where(FeatureVersionModel.feature_definition_id == definition.id)
                    .order_by(FeatureVersionModel.version_number.desc())
                ).all()
                latest = versions[0] if versions else None
                latest_group = self._version_group(latest)
                has_app = any(bool(v.app_schema_json) for v in versions)
                if latest_group:
                    groups_set.add(latest_group)
                if needle:
                    haystack = " ".join(
                        [
                            definition.name,
                            definition.feature_key or "",
                            latest_group,
                            latest.description if latest else "",
                        ]
                    ).casefold()
                    if needle not in haystack:
                        continue
                if kind == "app" and not has_app:
                    continue
                if kind == "job_only" and has_app:
                    continue
                if group_filter == "__ungrouped__":
                    if latest_group:
                        continue
                elif group_filter and latest_group != group_filter:
                    continue
                if installed_def_ids is not None:
                    is_inst = definition.id in installed_def_ids
                    if is_inst:
                        installed_count = (installed_count or 0) + 1
                    else:
                        available_count = (available_count or 0) + 1
                    if membership == "installed" and not is_inst:
                        continue
                    if membership == "available" and is_inst:
                        continue
                active_customer_count = int(
                    db.scalar(
                        select(func.count(CustomerFeatureModel.id)).where(
                            CustomerFeatureModel.feature_definition_id == definition.id,
                            CustomerFeatureModel.is_deleted.is_(False),
                        )
                    )
                    or 0
                )
                version_ids = [v.id for v in versions]
                total_run_count = (
                    int(
                        db.scalar(
                            select(func.count(RunModel.request_id)).where(
                                RunModel.feature_version_id.in_(version_ids)
                            )
                        )
                        or 0
                    )
                    if version_ids
                    else 0
                )
                can_delete_def = active_customer_count == 0 and total_run_count == 0
                delete_def_reason = None
                if active_customer_count > 0:
                    delete_def_reason = f"仍有 {active_customer_count} 个客户正在使用该功能，请先从相关客户移除"
                elif total_run_count > 0:
                    delete_def_reason = f"留有 {total_run_count} 条历史运行记录，为保障审计留痕不可彻底删除"
                latest_ready = next((v.id for v in versions if v.status == "READY"), None)
                all_entries.append(
                    {
                        "id": definition.id,
                        "key": definition.feature_key,
                        "name": definition.name,
                        "group": latest_group,
                        "hasApp": has_app,
                        "activeCustomerCount": active_customer_count,
                        "totalRunCount": total_run_count,
                        "canDeleteDefinition": can_delete_def,
                        "deleteDefinitionBlockedReason": delete_def_reason,
                        "latestReadyVersionId": latest_ready,
                        "createdAt": definition.created_at,
                        "versions": [self._version_dict(db, version) for version in versions],
                    }
                )
            total = len(all_entries)
            start = max(0, (page - 1) * page_size)
            paged = all_entries[start : start + page_size]
            return paged, total, sorted(groups_set), installed_count, available_count

    def list_app_definitions(self) -> list[dict[str, Any]]:
        """List all feature definitions that declare a mini-app UI."""
        with self.database.session() as db:
            definitions = db.scalars(
                select(FeatureDefinitionModel).order_by(FeatureDefinitionModel.name)
            ).all()
            items: list[dict[str, Any]] = []
            for definition in definitions:
                version = db.scalar(
                    select(FeatureVersionModel)
                    .where(
                        FeatureVersionModel.feature_definition_id == definition.id,
                        FeatureVersionModel.app_schema_json.is_not(None),
                    )
                    .order_by(FeatureVersionModel.version_number.desc())
                    .limit(1)
                )
                if version is None or not version.app_schema_json:
                    continue
                app_schema = json.loads(version.app_schema_json)
                items.append(
                    {
                        "definitionId": definition.id,
                        "key": definition.feature_key,
                        "name": definition.name,
                        "title": str(app_schema.get("title") or definition.name),
                        "description": str(app_schema.get("description") or version.description),
                        "group": self._version_group(version),
                        "icon": str(app_schema.get("icon") or "layout-grid"),
                        "order": int(app_schema.get("order", 100)),
                    }
                )
            items.sort(key=lambda item: (item["order"], item["title"]))
            return items

    def get_version(self, version_id: str) -> dict[str, Any]:
        with self.database.session() as db:
            version = db.get(FeatureVersionModel, version_id)
            if version is None:
                raise ConflictError("FEATURE_VERSION_NOT_FOUND", "功能版本不存在", status=404)
            return self._version_dict(db, version)

    def list_customer_features(self, actor: AuthContext, customer_id: str) -> list[dict[str, Any]]:
        with self.database.session() as db:
            customer = self._require_customer_access(db, actor, customer_id)
            rows = db.scalars(select(CustomerFeatureModel).where(
                CustomerFeatureModel.customer_id == customer_id,
                CustomerFeatureModel.is_deleted.is_(False),
            ).order_by(CustomerFeatureModel.display_name)).all()
            active_runs = self._active_runs_by_feature(db, [row.id for row in rows])
            return [
                self._customer_feature_dict(
                    db, row, customer_name=customer.name, active_run=active_runs.get(row.id)
                )
                for row in rows
            ]

    def list_scoped_customer_features(
        self,
        actor: AuthContext,
        *,
        customer_id: str | None,
        page: int,
        page_size: int,
        search: str = "",
        status: str = "",
        kind: str = "",
        group: str = "",
    ) -> tuple[list[dict[str, Any]], int, list[str]]:
        if status and status not in {"PREPARING", "ACTIVE", "WAITING_DATA_SOURCE", "DEPENDENCY_FAILED", "DISABLED"}:
            raise ConflictError("INVALID_FEATURE_STATUS", "功能状态筛选值无效")
        if kind and kind not in {"app", "job", "job_only"}:
            raise ConflictError("INVALID_FEATURE_KIND", "功能形态筛选值无效")
        needle = search.strip().casefold()
        group_filter = group.strip()
        with self.database.session() as db:
            statement = (
                select(CustomerFeatureModel, CustomerModel.name, FeatureVersionModel, FeatureDefinitionModel.feature_key)
                .join(CustomerModel, CustomerModel.id == CustomerFeatureModel.customer_id)
                .join(FeatureVersionModel, FeatureVersionModel.id == CustomerFeatureModel.feature_version_id)
                .join(FeatureDefinitionModel, FeatureDefinitionModel.id == CustomerFeatureModel.feature_definition_id)
                .where(
                    CustomerModel.is_active.is_(True),
                    CustomerFeatureModel.is_deleted.is_(False),
                )
            )
            if customer_id:
                self._require_customer_access(db, actor, customer_id)
                statement = statement.where(CustomerFeatureModel.customer_id == customer_id)
            elif actor.role is not UserRole.ADMIN:
                statement = statement.join(
                    UserCustomerModel,
                    UserCustomerModel.customer_id == CustomerFeatureModel.customer_id,
                ).where(UserCustomerModel.user_id == actor.user_id)
            if status:
                statement = statement.where(CustomerFeatureModel.status == status)
            if kind == "app":
                statement = statement.where(FeatureVersionModel.app_schema_json.is_not(None))
            elif kind == "job":
                statement = statement.where(FeatureVersionModel.entrypoint != "")
            elif kind == "job_only":
                statement = statement.where(FeatureVersionModel.app_schema_json.is_(None))

            rows = db.execute(
                statement.order_by(CustomerModel.name, CustomerFeatureModel.display_name)
            ).all()

            groups_set: set[str] = set()
            filtered: list[tuple[CustomerFeatureModel, str]] = []
            for feature, cust_name, version, fkey in rows:
                grp = self._version_group(version)
                if grp:
                    groups_set.add(grp)
                if needle:
                    haystack = " ".join(
                        [feature.display_name, feature.description, cust_name, fkey or "", grp]
                    ).casefold()
                    if needle not in haystack:
                        continue
                if group_filter == "__ungrouped__":
                    if grp:
                        continue
                elif group_filter and grp != group_filter:
                    continue
                filtered.append((feature, cust_name))

            total = len(filtered)
            start = max(0, (page - 1) * page_size)
            paged = filtered[start : start + page_size]
            active_runs = self._active_runs_by_feature(db, [feature.id for feature, _ in paged])
            return (
                [
                    self._customer_feature_dict(
                        db, feature, customer_name=name, active_run=active_runs.get(feature.id)
                    )
                    for feature, name in paged
                ],
                total,
                sorted(groups_set),
            )

    def copy_to_customers(
        self,
        *,
        actor: AuthContext,
        source_customer_feature_id: str,
        target_customer_ids: list[str],
        request: RequestMetadata,
    ) -> list[dict[str, Any]]:
        """Share immutable code while creating customer-owned defaults and data-source rows."""
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor)
        unique_targets = list(dict.fromkeys(item.strip() for item in target_customer_ids if item.strip()))
        if not unique_targets:
            raise ConflictError("COPY_TARGET_REQUIRED", "请至少选择一个目标客户")
        if len(unique_targets) > 200:
            raise ConflictError("COPY_TARGET_LIMIT", "一次最多复制到 200 个客户")

        with self.database.session() as db:
            source = self._require_customer_feature(db, actor, source_customer_feature_id)
            source_customer_id = source.customer_id
            definition_id = source.feature_definition_id
            version_id = source.feature_version_id
            version = db.get(FeatureVersionModel, version_id)
            if version is None or version.status != "READY":
                raise ConflictError("VERSION_NOT_READY", "来源功能的当前版本尚未准备完成", status=409)

        results: list[dict[str, Any]] = []
        for customer_id in unique_targets:
            try:
                result = self._copy_to_customer(
                    actor=actor,
                    source_customer_id=source_customer_id,
                    definition_id=definition_id,
                    version_id=version_id,
                    target_customer_id=customer_id,
                    request=request,
                )
            except ApplicationError as exc:
                result = {
                    "customerId": customer_id,
                    "status": "FAILED",
                    "customerFeatureId": None,
                    "message": exc.message,
                    "errorCode": exc.code,
                }
                with self.database.session() as db:
                    add_audit(
                        db,
                        now=self.clock.now(),
                        request=request,
                        action="admin.customer_feature.copy",
                        outcome="denied",
                        actor_user_id=actor.user_id,
                        session_id=actor.session_id,
                        target_type="customer",
                        target_id=customer_id,
                        details={
                            "sourceCustomerFeatureId": source_customer_feature_id,
                            "errorCode": exc.code,
                        },
                    )
            except IntegrityError:
                result = {
                    "customerId": customer_id,
                    "status": "FAILED",
                    "customerFeatureId": None,
                    "message": "目标客户状态刚刚发生变化，请刷新后重试",
                    "errorCode": "COPY_CONCURRENT_CHANGE",
                }
                with self.database.session() as db:
                    add_audit(
                        db,
                        now=self.clock.now(),
                        request=request,
                        action="admin.customer_feature.copy",
                        outcome="denied",
                        actor_user_id=actor.user_id,
                        session_id=actor.session_id,
                        target_type="customer",
                        target_id=customer_id,
                        details={
                            "sourceCustomerFeatureId": source_customer_feature_id,
                            "errorCode": "COPY_CONCURRENT_CHANGE",
                        },
                    )
            results.append(result)
        return results

    def _copy_to_customer(
        self,
        *,
        actor: AuthContext,
        source_customer_id: str,
        definition_id: str,
        version_id: str,
        target_customer_id: str,
        request: RequestMetadata,
    ) -> dict[str, Any]:
        if target_customer_id == source_customer_id:
            raise ConflictError("COPY_SOURCE_CUSTOMER", "不能把功能复制回来源客户")
        now = self.clock.now()
        revived_feature_id: str | None = None
        result: dict[str, Any]
        with self.database.session() as db:
            target = db.get(CustomerModel, target_customer_id)
            if target is None or not target.is_active:
                raise ConflictError("CUSTOMER_NOT_AVAILABLE", "目标客户不存在或已停用", status=404)
            version = db.get(FeatureVersionModel, version_id)
            if version is None or version.status != "READY" or version.feature_definition_id != definition_id:
                raise ConflictError("VERSION_NOT_READY", "来源功能版本已不可用", status=409)
            existing = db.scalar(
                select(CustomerFeatureModel).where(
                    CustomerFeatureModel.customer_id == target_customer_id,
                    CustomerFeatureModel.feature_definition_id == definition_id,
                )
            )
            if existing is not None and existing.is_deleted:
                default = db.scalar(
                    select(FeatureVersionDefaultDataSourceModel)
                    .options(undefer(FeatureVersionDefaultDataSourceModel.content))
                    .where(FeatureVersionDefaultDataSourceModel.feature_version_id == version.id)
                )
                self._revive_customer_feature(
                    db,
                    existing,
                    version=version,
                    config_schema=self._config_schema(version),
                    data_schema=self._data_schema(version),
                    default_source=default,
                    actor_user_id=actor.user_id,
                    now=now,
                )
                self._provision_preset_schedules(
                    db,
                    feature=existing,
                    version=version,
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    request=request,
                    now=now,
                )
                add_audit(
                    db,
                    now=now,
                    request=request,
                    action="admin.customer_feature.copy",
                    outcome="success",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="customer_feature",
                    target_id=existing.id,
                    details={"sourceCustomerId": source_customer_id, "targetCustomerId": target_customer_id, "restored": True},
                )
                revived_feature_id = existing.id
                result = {
                    "customerId": target_customer_id,
                    "status": "COPIED",
                    "customerFeatureId": existing.id,
                    "message": "已恢复该客户此前删除的功能（历史记录保留）",
                }
            elif existing is not None:
                add_audit(
                    db,
                    now=now,
                    request=request,
                    action="admin.customer_feature.copy",
                    outcome="ignored",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="customer_feature",
                    target_id=existing.id,
                    details={"sourceCustomerId": source_customer_id, "targetCustomerId": target_customer_id},
                )
                return {
                    "customerId": target_customer_id,
                    "status": "SKIPPED_EXISTS",
                    "customerFeatureId": existing.id,
                    "message": "目标客户已经注册这个功能",
                }
            else:
                copied = CustomerFeatureModel(
                    id=uuid.uuid4().hex,
                    customer_id=target_customer_id,
                    feature_definition_id=definition_id,
                    feature_version_id=version.id,
                    display_name=version.name,
                    description=version.description,
                    is_enabled=True,
                    status="ACTIVE",
                    max_runtime_seconds=None,
                    current_data_source_revision_id=None,
                    created_at=now,
                    updated_at=now,
                    created_by=actor.user_id,
                )
                db.add(copied)
                db.flush()
                schema = self._config_schema(version)
                self._initialize_config_defaults(db, copied.id, schema, actor.user_id, now)
                default = db.scalar(
                    select(FeatureVersionDefaultDataSourceModel)
                    .options(undefer(FeatureVersionDefaultDataSourceModel.content))
                    .where(FeatureVersionDefaultDataSourceModel.feature_version_id == version.id)
                )
                if default is not None:
                    revision = self._create_data_source_revision(
                        db,
                        copied.id,
                        1,
                        "DEFAULT",
                        version.id,
                        default.filename,
                        default.content,
                        actor.user_id,
                        now,
                    )
                    db.flush()
                    copied.current_data_source_revision_id = revision.id
                copied.status = self._derive_status(copied, version, self._data_schema(version))
                self._provision_preset_schedules(
                    db,
                    feature=copied,
                    version=version,
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    request=request,
                    now=now,
                )
                add_audit(
                    db,
                    now=now,
                    request=request,
                    action="admin.customer_feature.copy",
                    outcome="success",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="customer_feature",
                    target_id=copied.id,
                    details={
                        "sourceCustomerId": source_customer_id,
                        "targetCustomerId": target_customer_id,
                        "versionId": version.id,
                        "initializedDefaultDataSource": default is not None,
                    },
                )
                db.flush()
                result = {
                    "customerId": target_customer_id,
                    "status": "COPIED",
                    "customerFeatureId": copied.id,
                    "message": "复制完成",
                }
        if revived_feature_id:
            self._purge_app_storage(revived_feature_id)
        return result

    def delete_customer_feature(
        self,
        *,
        actor: AuthContext,
        customer_feature_id: str,
        request: RequestMetadata,
    ) -> dict[str, Any]:
        """软删除功能登记：保留登记行与版本记录（历史运行可查），清空客户侧配置与数据源。"""
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor, max_age_seconds=120)  # 高危操作：要求刚刚验证过密码
        now = self.clock.now()
        with self.database.session() as db:
            feature = self._require_customer_feature(db, actor, customer_feature_id)
            active = db.scalar(
                select(func.count(RunModel.request_id)).where(
                    RunModel.customer_feature_id == feature.id,
                    RunModel.status.in_(ACTIVE_RUN_STATUSES),
                )
            )
            if active:
                raise ConflictError("FEATURE_RUN_ACTIVE", "该功能有正在处理的任务，请先停止或等待完成", status=409)
            feature_id = feature.id
            feature_customer_id = feature.customer_id
            feature_definition_id = feature.feature_definition_id
            config_count = db.execute(
                delete(FeatureConfigValueModel).where(FeatureConfigValueModel.customer_feature_id == feature.id)
            ).rowcount
            schedule_count = db.execute(
                delete(ScheduledTaskModel).where(ScheduledTaskModel.customer_feature_id == feature.id)
            ).rowcount
            revisions = db.scalars(
                select(CustomerFeatureDataSourceRevisionModel).where(
                    CustomerFeatureDataSourceRevisionModel.customer_feature_id == feature.id
                )
            ).all()
            revision_purged = 0
            revision_blanked = 0
            for revision in revisions:
                referenced = db.scalar(
                    select(RunModel.request_id).where(RunModel.data_source_revision_id == revision.id).limit(1)
                )
                if referenced:
                    revision.content = b""
                    revision_blanked += 1
                else:
                    db.delete(revision)
                    revision_purged += 1
            feature.current_data_source_revision_id = None
            feature.is_deleted = True
            feature.deleted_at = now
            feature.deleted_by = actor.user_id
            feature.is_enabled = False
            feature.updated_at = now

        # Commit soft-delete first so concurrent readers cannot respawn a warm worker while storage is purged.
        storage_cleared = self._purge_app_storage(feature_id)
        if not storage_cleared:
            self._notify_invalidated(feature_id)
        with self.database.session() as db:
            add_audit(
                db,
                now=now,
                request=request,
                action="admin.customer_feature.delete",
                outcome="success",
                actor_user_id=actor.user_id,
                session_id=actor.session_id,
                target_type="customer_feature",
                target_id=feature_id,
                details={
                    "customerId": feature_customer_id,
                    "definitionId": feature_definition_id,
                    "configCount": config_count,
                    "scheduleCount": schedule_count,
                    "revisionPurged": revision_purged,
                    "revisionBlanked": revision_blanked,
                    "storageCleared": storage_cleared,
                },
            )
        return {
            "deleted": True,
            "customerFeatureId": feature_id,
            "configCount": config_count,
            "scheduleCount": schedule_count,
            "revisionPurged": revision_purged,
            "revisionBlanked": revision_blanked,
            "storageCleared": storage_cleared,
        }

    def delete_version(
        self,
        *,
        actor: AuthContext,
        version_id: str,
        request: RequestMetadata,
    ) -> dict[str, Any]:
        """删除单个未在使用的历史代码版本（保留功能定义与其他版本）。"""
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor, max_age_seconds=120)
        now = self.clock.now()
        definition_removed = False
        with self.database.session() as db:
            version = db.get(FeatureVersionModel, version_id)
            if version is None:
                raise ConflictError("FEATURE_VERSION_NOT_FOUND", "功能版本不存在", status=404)
            definition_id = version.feature_definition_id
            version_number = version.version_number
            version_name = version.name

            active_customers = int(
                db.scalar(
                    select(func.count(CustomerFeatureModel.id)).where(
                        CustomerFeatureModel.feature_version_id == version.id,
                        CustomerFeatureModel.is_deleted.is_(False),
                    )
                )
                or 0
            )
            if active_customers > 0:
                raise ConflictError(
                    "VERSION_IN_USE",
                    f"代码版本 {version_number} 正在被 {active_customers} 个客户使用，请先切换客户版本后再删除",
                    status=409,
                )

            active_runs = int(
                db.scalar(
                    select(func.count(RunModel.request_id)).where(
                        RunModel.feature_version_id == version.id,
                        RunModel.status.in_(("QUEUED", "STARTING", "RUNNING", "STOPPING")),
                    )
                )
                or 0
            )
            if active_runs > 0:
                raise ConflictError("VERSION_RUN_ACTIVE", "该版本有正在排队或运行的任务，暂时不能删除", status=409)

            total_runs = int(
                db.scalar(
                    select(func.count(RunModel.request_id)).where(
                        RunModel.feature_version_id == version.id,
                    )
                )
                or 0
            )
            if total_runs > 0:
                raise ConflictError(
                    "VERSION_HAS_RUN_HISTORY",
                    f"代码版本 {version_number} 留有 {total_runs} 条历史运行记录，为保障审计追溯完整性不可删除",
                    status=409,
                )

            other_version = db.scalar(
                select(FeatureVersionModel)
                .where(
                    FeatureVersionModel.feature_definition_id == definition_id,
                    FeatureVersionModel.id != version.id,
                )
                .order_by(FeatureVersionModel.version_number.desc())
                .limit(1)
            )

            soft_deleted_refs = db.scalars(
                select(CustomerFeatureModel).where(
                    CustomerFeatureModel.feature_version_id == version.id,
                    CustomerFeatureModel.is_deleted.is_(True),
                )
            ).all()
            if other_version is not None:
                for ref in soft_deleted_refs:
                    ref.feature_version_id = other_version.id
                db.flush()
                db.delete(version)
            else:
                # This is the last version of the definition; ensure no active customers/runs remain.
                remaining_active = int(
                    db.scalar(
                        select(func.count(CustomerFeatureModel.id)).where(
                            CustomerFeatureModel.feature_definition_id == definition_id,
                            CustomerFeatureModel.is_deleted.is_(False),
                        )
                    )
                    or 0
                )
                if remaining_active > 0:
                    raise ConflictError("VERSION_IN_USE", "该功能仍有客户正在使用，无法删除最后一个版本", status=409)
                for ref in soft_deleted_refs:
                    ref_runs = int(
                        db.scalar(
                            select(func.count(RunModel.request_id)).where(RunModel.customer_feature_id == ref.id)
                        )
                        or 0
                    )
                    if ref_runs > 0:
                        raise ConflictError(
                            "VERSION_HAS_RUN_HISTORY",
                            "该版本为唯一版本且关联历史运行记录，不可删除",
                            status=409,
                        )
                    db.delete(ref)
                db.flush()
                db.delete(version)
                db.flush()
                definition = db.get(FeatureDefinitionModel, definition_id)
                if definition is not None:
                    db.delete(definition)
                    definition_removed = True

            add_audit(
                db,
                now=now,
                request=request,
                action="admin.feature_version.delete",
                outcome="success",
                actor_user_id=actor.user_id,
                session_id=actor.session_id,
                target_type="feature_version",
                target_id=version_id,
                target_name=f"{version_name} v{version_number}",
                details={
                    "definitionId": definition_id,
                    "versionNumber": version_number,
                    "definitionRemoved": definition_removed,
                },
            )

        self._purge_version_assets(version_id)
        return {
            "deleted": True,
            "versionId": version_id,
            "versionNumber": version_number,
            "definitionRemoved": definition_removed,
        }

    def delete_definition(
        self,
        *,
        actor: AuthContext,
        definition_id: str,
        request: RequestMetadata,
    ) -> dict[str, Any]:
        """彻底清理已无任何客户使用且无历史运行记录的废弃功能定义及全部版本。"""
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor, max_age_seconds=120)
        now = self.clock.now()
        purged_version_ids: list[str] = []
        with self.database.session() as db:
            definition = db.get(FeatureDefinitionModel, definition_id)
            if definition is None:
                raise ConflictError("FEATURE_DEFINITION_NOT_FOUND", "功能定义不存在", status=404)
            definition_name = definition.name
            active_customers = int(
                db.scalar(
                    select(func.count(CustomerFeatureModel.id)).where(
                        CustomerFeatureModel.feature_definition_id == definition.id,
                        CustomerFeatureModel.is_deleted.is_(False),
                    )
                )
                or 0
            )
            if active_customers > 0:
                raise ConflictError(
                    "DEFINITION_IN_USE",
                    f"仍有 {active_customers} 个客户正在使用「{definition_name}」，请先从相关客户移除后再彻底清理",
                    status=409,
                )
            versions = db.scalars(
                select(FeatureVersionModel).where(FeatureVersionModel.feature_definition_id == definition.id)
            ).all()
            purged_version_ids = [v.id for v in versions]
            if purged_version_ids:
                run_count = int(
                    db.scalar(
                        select(func.count(RunModel.request_id)).where(
                            RunModel.feature_version_id.in_(purged_version_ids)
                        )
                    )
                    or 0
                )
                if run_count > 0:
                    raise ConflictError(
                        "DEFINITION_HAS_RUN_HISTORY",
                        f"「{definition_name}」留有 {run_count} 条历史运行记录，为保障审计追溯不可彻底删除",
                        status=409,
                    )
            soft_deleted_features = db.scalars(
                select(CustomerFeatureModel).where(
                    CustomerFeatureModel.feature_definition_id == definition.id
                )
            ).all()
            for cf in soft_deleted_features:
                db.delete(cf)
            db.flush()
            db.delete(definition)
            add_audit(
                db,
                now=now,
                request=request,
                action="admin.feature_definition.delete",
                outcome="success",
                actor_user_id=actor.user_id,
                session_id=actor.session_id,
                target_type="feature_definition",
                target_id=definition_id,
                target_name=definition_name,
                details={"purgedVersionCount": len(purged_version_ids)},
            )

        for vid in purged_version_ids:
            self._purge_version_assets(vid)
        return {
            "deleted": True,
            "definitionId": definition_id,
            "purgedVersionCount": len(purged_version_ids),
        }

    def install_for_customer(
        self,
        *,
        actor: AuthContext,
        definition_id: str,
        customer_id: str,
        version_id: str | None = None,
        request: RequestMetadata,
    ) -> dict[str, Any]:
        """从平台已登记的功能版本库，为当前客户一键开通或恢复此前移除的功能。"""
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor)
        now = self.clock.now()
        revived_feature_id: str | None = None
        restored = False
        with self.database.session() as db:
            customer = self._require_customer_access(db, actor, customer_id)
            definition = db.get(FeatureDefinitionModel, definition_id)
            if definition is None:
                raise ConflictError("FEATURE_DEFINITION_NOT_FOUND", "功能定义不存在", status=404)
            if version_id:
                version = db.get(FeatureVersionModel, version_id)
                if version is None or version.feature_definition_id != definition.id:
                    raise ConflictError("VERSION_DEFINITION_MISMATCH", "所选版本不属于这个功能", status=409)
            else:
                version = db.scalar(
                    select(FeatureVersionModel)
                    .where(
                        FeatureVersionModel.feature_definition_id == definition.id,
                        FeatureVersionModel.status == "READY",
                    )
                    .order_by(FeatureVersionModel.version_number.desc())
                    .limit(1)
                )
            if version is None or version.status != "READY":
                raise ConflictError("VERSION_NOT_READY", "该功能暂无已就绪（READY）的代码版本可开通", status=409)

            existing = db.scalar(
                select(CustomerFeatureModel).where(
                    CustomerFeatureModel.customer_id == customer.id,
                    CustomerFeatureModel.feature_definition_id == definition.id,
                )
            )
            default = db.scalar(
                select(FeatureVersionDefaultDataSourceModel)
                .options(undefer(FeatureVersionDefaultDataSourceModel.content))
                .where(FeatureVersionDefaultDataSourceModel.feature_version_id == version.id)
            )
            if existing is not None and not existing.is_deleted:
                raise ConflictError("FEATURE_ALREADY_INSTALLED", "当前客户已经开通此功能", status=409)
            if existing is not None and existing.is_deleted:
                self._revive_customer_feature(
                    db,
                    existing,
                    version=version,
                    config_schema=self._config_schema(version),
                    data_schema=self._data_schema(version),
                    default_source=default,
                    actor_user_id=actor.user_id,
                    now=now,
                )
                feature = existing
                restored = True
                revived_feature_id = existing.id
            else:
                feature = CustomerFeatureModel(
                    id=uuid.uuid4().hex,
                    customer_id=customer.id,
                    feature_definition_id=definition.id,
                    feature_version_id=version.id,
                    display_name=version.name,
                    description=version.description,
                    is_enabled=True,
                    status="ACTIVE",
                    max_runtime_seconds=None,
                    current_data_source_revision_id=None,
                    created_at=now,
                    updated_at=now,
                    created_by=actor.user_id,
                )
                db.add(feature)
                db.flush()
                self._initialize_config_defaults(db, feature.id, self._config_schema(version), actor.user_id, now)
                if default is not None:
                    revision = self._create_data_source_revision(
                        db,
                        feature.id,
                        1,
                        "DEFAULT",
                        version.id,
                        default.filename,
                        default.content,
                        actor.user_id,
                        now,
                    )
                    db.flush()
                    feature.current_data_source_revision_id = revision.id
                feature.status = self._derive_status(feature, version, self._data_schema(version))

            self._provision_preset_schedules(
                db,
                feature=feature,
                version=version,
                actor_user_id=actor.user_id,
                session_id=actor.session_id,
                request=request,
                now=now,
            )
            add_audit(
                db,
                now=now,
                request=request,
                action="admin.customer_feature.install",
                outcome="success",
                actor_user_id=actor.user_id,
                session_id=actor.session_id,
                target_type="customer_feature",
                target_id=feature.id,
                target_name=feature.display_name,
                details={
                    "customerId": customer.id,
                    "definitionId": definition.id,
                    "versionId": version.id,
                    "versionNumber": version.version_number,
                    "restored": restored,
                },
            )
            result = self._customer_feature_dict(db, feature, customer_name=customer.name)

        if revived_feature_id:
            self._purge_app_storage(revived_feature_id)
        return {"feature": result, "restored": restored}

    def _revive_customer_feature(
        self,
        db: Any,
        feature: CustomerFeatureModel,
        *,
        version: FeatureVersionModel,
        config_schema: dict[str, Any],
        data_schema: dict[str, Any] | None,
        default_source: Any,
        actor_user_id: str,
        now: int,
    ) -> None:
        """恢复已删除的功能登记：复用同一行，历史运行记录自然延续。"""
        feature.is_deleted = False
        feature.deleted_at = None
        feature.deleted_by = None
        feature.feature_version_id = version.id
        feature.display_name = version.name
        feature.description = version.description
        feature.is_enabled = True
        feature.max_runtime_seconds = None
        feature.current_data_source_revision_id = None
        feature.updated_at = now
        self._initialize_config_defaults(db, feature.id, config_schema, actor_user_id, now)
        if default_source is not None:
            last_number = db.scalar(
                select(func.max(CustomerFeatureDataSourceRevisionModel.revision_number)).where(
                    CustomerFeatureDataSourceRevisionModel.customer_feature_id == feature.id
                )
            ) or 0
            revision = self._create_data_source_revision(
                db,
                feature.id,
                last_number + 1,
                "DEFAULT",
                version.id,
                default_source.filename,
                default_source.content,
                actor_user_id,
                now,
            )
            feature.current_data_source_revision_id = revision.id
        feature.status = self._derive_status(feature, version, data_schema)

    def set_enabled(
        self,
        *,
        actor: AuthContext,
        customer_feature_id: str,
        enabled: bool | None,
        max_runtime_seconds: int | None | object = _UNSET,
        request: RequestMetadata,
    ) -> dict[str, Any]:
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor)
        if enabled is not None and not isinstance(enabled, bool):
            raise ConflictError("INVALID_ENABLED", "启用状态必须是布尔值")
        if max_runtime_seconds is not _UNSET and (
            max_runtime_seconds is not None
            and (
                isinstance(max_runtime_seconds, bool)
                or not isinstance(max_runtime_seconds, int)
                or not 1 <= max_runtime_seconds <= 2_592_000
            )
        ):
            raise ConflictError("INVALID_MAX_RUNTIME", "最长运行时间必须留空或设为 1 到 2592000 秒")
        with self.database.session() as db:
            feature = self._require_customer_feature(db, actor, customer_feature_id)
            version = db.get(FeatureVersionModel, feature.feature_version_id)
            if enabled is not None:
                feature.is_enabled = enabled
            if max_runtime_seconds is not _UNSET:
                feature.max_runtime_seconds = max_runtime_seconds
            feature.updated_at = self.clock.now()
            feature.status = self._derive_status(feature, version, self._data_schema(version))
            add_audit(db, now=self.clock.now(), request=request, action="admin.customer_feature.policy.update", outcome="success", actor_user_id=actor.user_id, session_id=actor.session_id, target_type="customer_feature", target_id=feature.id, details={"enabled": feature.is_enabled, "maxRuntimeSeconds": feature.max_runtime_seconds})
            result = self._customer_feature_dict(db, feature)
        self._notify_invalidated(customer_feature_id)
        return result

    def activate_version(self, *, actor: AuthContext, customer_feature_id: str, version_id: str, use_default_data_source: bool, request: RequestMetadata) -> dict[str, Any]:
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor)
        now = self.clock.now()
        with self.database.session() as db:
            feature = self._require_customer_feature(db, actor, customer_feature_id)
            version = db.get(FeatureVersionModel, version_id)
            if version is None or version.feature_definition_id != feature.feature_definition_id:
                raise ConflictError("VERSION_DEFINITION_MISMATCH", "所选版本不属于这个功能", status=409)
            if version.status != "READY":
                raise ConflictError("VERSION_NOT_READY", "依赖尚未准备完成，不能启用这个版本", status=409)
            self._apply_version_switch_in_tx(
                db,
                feature=feature,
                version=version,
                use_default_data_source=use_default_data_source,
                actor=actor,
                now=now,
                request=request,
            )
            result = self._customer_feature_dict(db, feature)
        self._notify_invalidated(customer_feature_id)
        return result

    def _apply_version_switch_in_tx(
        self,
        db: Any,
        *,
        feature: CustomerFeatureModel,
        version: FeatureVersionModel,
        use_default_data_source: bool,
        actor: AuthContext,
        now: int,
        request: RequestMetadata,
    ) -> None:
        schema = self._data_schema(version)
        current = db.get(CustomerFeatureDataSourceRevisionModel, feature.current_data_source_revision_id) if feature.current_data_source_revision_id else None
        incompatible = bool(current and schema and schema.get("extensions") and PurePath(current.filename).suffix.lower() not in schema["extensions"])
        if incompatible and not use_default_data_source:
            raise ConflictError(
                "DATA_SOURCE_INCOMPATIBLE",
                "当前数据源格式与新版本不兼容；请明确选择使用新版本默认文件后再切换",
                status=409,
            )
        if use_default_data_source:
            default = db.scalar(select(FeatureVersionDefaultDataSourceModel).options(undefer(FeatureVersionDefaultDataSourceModel.content)).where(
                FeatureVersionDefaultDataSourceModel.feature_version_id == version.id
            ))
            if default is None:
                raise ConflictError("DEFAULT_DATA_SOURCE_MISSING", "新版本没有可用于重置的默认数据源", status=409)
            next_number = (db.scalar(select(func.max(CustomerFeatureDataSourceRevisionModel.revision_number)).where(
                CustomerFeatureDataSourceRevisionModel.customer_feature_id == feature.id
            )) or 0) + 1
            revision = self._create_data_source_revision(db, feature.id, next_number, "DEFAULT", version.id, default.filename, default.content, actor.user_id, now)
            feature.current_data_source_revision_id = revision.id
        old_schema = self._config_schema(db.get(FeatureVersionModel, feature.feature_version_id))
        new_schema = self._config_schema(version)
        existing_rows = list(db.scalars(select(FeatureConfigValueModel).where(
            FeatureConfigValueModel.customer_feature_id == feature.id
        )))
        existing_keys: set[str] = set()
        for row in existing_rows:
            spec = new_schema.get(row.config_key)
            compatible = spec is not None and old_schema.get(row.config_key, {}).get("type") == spec.get("type")
            if compatible and spec["type"] != "secret":
                try:
                    validate_config_value(row.config_key, spec, json.loads(row.value_json) if row.value_json is not None else None)
                except (ValidationError, ValueError, TypeError):
                    compatible = False
            if compatible:
                existing_keys.add(row.config_key)
            else:
                db.delete(row)
        self._initialize_config_defaults(db, feature.id, {key: value for key, value in new_schema.items() if key not in existing_keys}, actor.user_id, now)
        feature.feature_version_id = version.id
        feature.display_name = version.name
        feature.description = version.description
        feature.updated_at = now
        feature.status = self._derive_status(feature, version, schema)
        db.flush()
        self._provision_preset_schedules(
            db,
            feature=feature,
            version=version,
            actor_user_id=actor.user_id,
            session_id=actor.session_id,
            request=request,
            now=now,
        )
        add_audit(
            db,
            now=now,
            request=request,
            action="admin.customer_feature.version.activate",
            outcome="success",
            actor_user_id=actor.user_id,
            session_id=actor.session_id,
            target_type="customer_feature",
            target_id=feature.id,
            details={
                "versionId": version.id,
                "resetDataSource": use_default_data_source or incompatible,
                "removedConfigKeys": sorted(set(old_schema) - set(new_schema)),
            },
        )

    def get_config(
        self,
        actor: AuthContext,
        customer_feature_id: str,
        request: RequestMetadata | None = None,
    ) -> dict[str, Any]:
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        with self.database.session() as db:
            feature = self._require_customer_feature(db, actor, customer_feature_id)
            version = db.get(FeatureVersionModel, feature.feature_version_id)
            schema = self._config_schema(version)
            values = {row.config_key: row for row in db.scalars(select(FeatureConfigValueModel).where(
                FeatureConfigValueModel.customer_feature_id == feature.id
            ))}
            fields = []
            for key, spec in schema.items():
                field = {"key": key, **spec}
                row = values.get(key)
                if spec["type"] == "secret":
                    field["isSet"] = bool(row and row.encrypted_value)
                else:
                    field["value"] = json.loads(row.value_json) if row and row.value_json is not None else spec.get("default")
                fields.append(field)
            if request is not None:
                add_audit(
                    db,
                    now=self.clock.now(),
                    request=request,
                    action="admin.customer_feature.config.view",
                    outcome="success",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="customer_feature",
                    target_id=feature.id,
                    details={"fieldCount": len(fields), "secretFieldCount": sum(1 for item in fields if item["type"] == "secret")},
                )
            return {
                "customerFeatureId": feature.id,
                "fields": fields,
                "complete": self._config_complete(schema, values),
                "maxRuntimeSeconds": feature.max_runtime_seconds,
            }

    def update_config(self, *, actor: AuthContext, customer_feature_id: str, values: dict[str, Any], clear_secrets: list[str], request: RequestMetadata) -> dict[str, Any]:
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        self.auth.require_recent_auth(actor)
        now = self.clock.now()
        with self.database.session() as db:
            feature = self._require_customer_feature(db, actor, customer_feature_id)
            version = db.get(FeatureVersionModel, feature.feature_version_id)
            schema = self._config_schema(version)
            unknown = (set(values) | set(clear_secrets)) - set(schema)
            if unknown:
                raise ConflictError("UNKNOWN_CONFIG_KEY", f"包含未知配置项：{', '.join(sorted(unknown))}")
            for key in clear_secrets:
                if schema[key]["type"] != "secret":
                    raise ConflictError("INVALID_SECRET_KEY", f"配置 {key} 不是密钥")
                row = db.get(FeatureConfigValueModel, (feature.id, key))
                if row:
                    db.delete(row)
            for key, value in values.items():
                spec = schema[key]
                if spec["type"] == "secret":
                    if not isinstance(value, str) or not value or len(value) > 10_000:
                        raise ValidationError("INVALID_SECRET_VALUE", f"密钥配置 {key} 必须是 1 到 10000 字符的字符串")
                    row = db.get(FeatureConfigValueModel, (feature.id, key))
                    if row is None:
                        row = FeatureConfigValueModel(customer_feature_id=feature.id, config_key=key)
                        db.add(row)
                    row.value_type = "secret"
                    row.value_json = None
                    row.encrypted_value = self.cipher.encrypt(feature.id, key, value.encode("utf-8"))
                else:
                    validated = validate_config_value(key, spec, value)
                    if spec.get("required") and (validated is None or (spec["type"] in {"string", "text"} and validated == "")):
                        raise ValidationError("CONFIG_REQUIRED", f"配置 {key} 不能为空")
                    row = db.get(FeatureConfigValueModel, (feature.id, key))
                    if row is None:
                        row = FeatureConfigValueModel(customer_feature_id=feature.id, config_key=key)
                        db.add(row)
                    row.value_type = spec["type"]
                    row.value_json = json.dumps(validated, ensure_ascii=False, separators=(",", ":"))
                    row.encrypted_value = None
                row.updated_at = now
                row.updated_by = actor.user_id
            db.flush()
            stored = {row.config_key: row for row in db.scalars(select(FeatureConfigValueModel).where(
                FeatureConfigValueModel.customer_feature_id == feature.id
            ))}
            if not self._config_complete(schema, stored):
                raise ConflictError("CONFIG_REQUIRED", "仍有必填配置未设置")
            feature.updated_at = now
            self._auto_enable_preset_schedules(
                db,
                feature=feature,
                actor_user_id=actor.user_id,
                session_id=actor.session_id,
                request=request,
                now=now,
            )
            add_audit(db, now=now, request=request, action="admin.customer_feature.config.update", outcome="success", actor_user_id=actor.user_id, session_id=actor.session_id, target_type="customer_feature", target_id=feature.id, details={"changedKeys": sorted(values), "clearedKeys": sorted(clear_secrets)})
        self._notify_invalidated(customer_feature_id)
        return self.get_config(actor, customer_feature_id)

    def data_source_metadata(self, actor: AuthContext, customer_feature_id: str) -> dict[str, Any]:
        with self.database.session() as db:
            feature = self._require_customer_feature(db, actor, customer_feature_id)
            version = db.get(FeatureVersionModel, feature.feature_version_id)
            revision = db.get(CustomerFeatureDataSourceRevisionModel, feature.current_data_source_revision_id) if feature.current_data_source_revision_id else None
            return {"schema": self._data_schema(version), "current": self._revision_dict(revision) if revision else None}

    def replace_data_source(self, *, actor: AuthContext, customer_feature_id: str, filename: str, content: bytes, request: RequestMetadata) -> dict[str, Any]:
        if not content or len(content) > self.settings.data_source_max_bytes():
            raise ConflictError("DATA_SOURCE_SIZE_INVALID", "数据源为空或超过系统大小限制")
        safe_name = self._safe_upload_filename(filename)
        now = self.clock.now()
        with self.database.session() as db:
            feature = self._require_customer_feature(db, actor, customer_feature_id)
            version = db.get(FeatureVersionModel, feature.feature_version_id)
            schema = self._data_schema(version)
            if schema is None:
                raise ConflictError("DATA_SOURCE_NOT_DECLARED", "这个功能没有声明数据源")
            suffix = PurePath(safe_name).suffix.lower()
            if schema.get("extensions") and suffix not in schema["extensions"]:
                raise ConflictError("DATA_SOURCE_EXTENSION_INVALID", f"只允许上传：{', '.join(schema['extensions'])}")
            next_number = (db.scalar(select(func.max(CustomerFeatureDataSourceRevisionModel.revision_number)).where(
                CustomerFeatureDataSourceRevisionModel.customer_feature_id == feature.id
            )) or 0) + 1
            revision = self._create_data_source_revision(db, feature.id, next_number, "UPLOAD", version.id, safe_name, content, actor.user_id, now)
            feature.current_data_source_revision_id = revision.id
            feature.updated_at = now
            feature.status = self._derive_status(feature, version, schema)
            add_audit(db, now=now, request=request, action="customer_feature.data_source.replace", outcome="success", actor_user_id=actor.user_id, session_id=actor.session_id, target_type="customer_feature", target_id=feature.id, details={"revision": next_number, "filename": safe_name, "sha256": revision.sha256.hex()})
            result = {"schema": schema, "current": self._revision_dict(revision)}
        self._notify_invalidated(customer_feature_id)
        return result

    def download_data_source(
        self, actor: AuthContext, customer_feature_id: str, request: RequestMetadata | None = None
    ) -> DownloadedFile:
        with self.database.session() as db:
            feature = self._require_customer_feature(db, actor, customer_feature_id)
            if not feature.current_data_source_revision_id:
                raise ConflictError("DATA_SOURCE_MISSING", "当前没有可下载的数据源", status=404)
            revision = db.scalar(select(CustomerFeatureDataSourceRevisionModel).options(undefer(CustomerFeatureDataSourceRevisionModel.content)).where(
                CustomerFeatureDataSourceRevisionModel.id == feature.current_data_source_revision_id
            ))
            if revision is None:
                raise ConflictError("DATA_SOURCE_MISSING", "当前数据源记录不存在", status=404)
            if request is not None:
                add_audit(
                    db,
                    now=self.clock.now(),
                    request=request,
                    action="customer_feature.data_source.download",
                    outcome="success",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="customer_feature",
                    target_id=feature.id,
                    details={"revision": revision.revision_number, "filename": revision.filename, "sha256": revision.sha256.hex()},
                )
            return DownloadedFile(revision.filename, revision.content, revision.sha256.hex())

    def download_default_data_source(
        self, actor: AuthContext, version_id: str, request: RequestMetadata | None = None
    ) -> DownloadedFile:
        self._require_menu(actor, MenuKey.FEATURE_ADMIN)
        with self.database.session() as db:
            row = db.scalar(select(FeatureVersionDefaultDataSourceModel).options(undefer(FeatureVersionDefaultDataSourceModel.content)).where(
                FeatureVersionDefaultDataSourceModel.feature_version_id == version_id
            ))
            if row is None:
                raise ConflictError("DEFAULT_DATA_SOURCE_MISSING", "这个版本没有默认数据源", status=404)
            if request is not None:
                add_audit(
                    db,
                    now=self.clock.now(),
                    request=request,
                    action="admin.feature_version.default_data_source.download",
                    outcome="success",
                    actor_user_id=actor.user_id,
                    session_id=actor.session_id,
                    target_type="feature_version",
                    target_id=version_id,
                    details={"filename": row.filename, "sha256": row.sha256.hex()},
                )
            return DownloadedFile(row.filename, row.content, row.sha256.hex())

    def capture_execution_inputs(self, customer_feature_id: str) -> ExecutionInputs:
        """Capture immutable identifiers before Phase C creates a run record."""
        with self.database.session() as db:
            feature = db.get(CustomerFeatureModel, customer_feature_id)
            if feature is None:
                raise ConflictError("CUSTOMER_FEATURE_NOT_FOUND", "客户功能不存在", status=404)
            version = db.get(FeatureVersionModel, feature.feature_version_id)
            schema = self._config_schema(version)
            rows = {row.config_key: row for row in db.scalars(select(FeatureConfigValueModel).where(
                FeatureConfigValueModel.customer_feature_id == feature.id
            ))}
            if feature.status != "ACTIVE" or not self._config_complete(schema, rows):
                raise ConflictError("FEATURE_NOT_RUNNABLE", "功能尚未满足运行条件", status=409)
            values: dict[str, Any] = {}
            for key, spec in schema.items():
                row = rows.get(key)
                if spec["type"] == "secret":
                    values[key] = self.cipher.decrypt(feature.id, key, row.encrypted_value).decode("utf-8")
                elif row and row.value_json is not None:
                    values[key] = json.loads(row.value_json)
                else:
                    values[key] = spec.get("default")
            return ExecutionInputs(feature.id, version.id, feature.current_data_source_revision_id, values)

    @staticmethod
    def _initialize_config_defaults(db: Any, customer_feature_id: str, schema: dict[str, dict[str, Any]], actor_id: str, now: int) -> None:
        for key, spec in schema.items():
            if spec["type"] != "secret" and "default" in spec:
                db.add(FeatureConfigValueModel(
                    customer_feature_id=customer_feature_id,
                    config_key=key,
                    value_type=spec["type"],
                    value_json=json.dumps(spec["default"], ensure_ascii=False, separators=(",", ":")),
                    encrypted_value=None,
                    updated_at=now,
                    updated_by=actor_id,
                ))

    @staticmethod
    def _create_data_source_revision(db: Any, feature_id: str, number: int, kind: str, version_id: str, filename: str, content: bytes, actor_id: str, now: int) -> CustomerFeatureDataSourceRevisionModel:
        revision = CustomerFeatureDataSourceRevisionModel(
            id=uuid.uuid4().hex,
            customer_feature_id=feature_id,
            revision_number=number,
            source_kind=kind,
            source_feature_version_id=version_id,
            filename=filename,
            size=len(content),
            sha256=hashlib.sha256(content).digest(),
            content=content,
            uploaded_by=actor_id,
            created_at=now,
        )
        db.add(revision)
        return revision

    @staticmethod
    def _config_schema(version: FeatureVersionModel | None) -> dict[str, dict[str, Any]]:
        return json.loads(version.config_schema_json) if version else {}

    @staticmethod
    def _data_schema(version: FeatureVersionModel | None) -> dict[str, Any] | None:
        return json.loads(version.data_source_schema_json) if version and version.data_source_schema_json else None

    @staticmethod
    def _config_complete(schema: dict[str, dict[str, Any]], values: dict[str, FeatureConfigValueModel]) -> bool:
        for key, spec in schema.items():
            if not spec.get("required"):
                continue
            row = values.get(key)
            if spec["type"] == "secret":
                if not row or not row.encrypted_value:
                    return False
            elif not row and "default" not in spec:
                return False
            elif row:
                if row.value_json == "null":
                    return False
                if spec["type"] in {"string", "text"} and json.loads(row.value_json) == "":
                    return False
        return True

    @staticmethod
    def _derive_status(feature: CustomerFeatureModel, version: FeatureVersionModel | None, data_schema: dict[str, Any] | None) -> str:
        if not feature.is_enabled:
            return "DISABLED"
        if version is None or version.status == "PREPARING":
            return "PREPARING"
        if version.status == "DEPENDENCY_FAILED":
            return "DEPENDENCY_FAILED"
        if data_schema and data_schema.get("required") and not feature.current_data_source_revision_id:
            return "WAITING_DATA_SOURCE"
        return "ACTIVE"

    def _require_customer_access(self, db: Any, actor: AuthContext, customer_id: str) -> CustomerModel:
        customer = db.get(CustomerModel, customer_id)
        if customer is None or not customer.is_active:
            raise ConflictError("CUSTOMER_NOT_AVAILABLE", "客户不存在或已停用", status=404)
        if actor.role is not UserRole.ADMIN:
            link = db.get(UserCustomerModel, (actor.user_id, customer_id))
            if link is None:
                raise AuthorizationError("CUSTOMER_ACCESS_DENIED", "无权访问这个客户", status=403)
        return customer

    def _require_customer_feature(self, db: Any, actor: AuthContext, feature_id: str) -> CustomerFeatureModel:
        feature = db.get(CustomerFeatureModel, feature_id)
        if feature is None:
            raise ConflictError("CUSTOMER_FEATURE_NOT_FOUND", "客户功能不存在", status=404)
        if feature.is_deleted:
            raise ConflictError("FEATURE_DELETED", "功能已删除，重新上传后可恢复", status=409)
        self._require_customer_access(db, actor, feature.customer_id)
        return feature

    @staticmethod
    def _require_menu(actor: AuthContext, *menu_keys: str) -> None:
        if not actor.has_menu(*menu_keys):
            raise AuthorizationError("MENU_PERMISSION_REQUIRED", "当前账号没有访问该菜单的权限", status=403)

    @staticmethod
    def _app_schema(version: FeatureVersionModel | None) -> dict[str, Any] | None:
        return json.loads(version.app_schema_json) if version and version.app_schema_json else None

    @staticmethod
    def _storage_schema(version: FeatureVersionModel | None) -> dict[str, Any] | None:
        return json.loads(version.storage_schema_json) if version and version.storage_schema_json else None

    @staticmethod
    def _schedules_schema(version: FeatureVersionModel | None) -> list[dict[str, Any]]:
        if version is None or not version.schedules_schema_json:
            return []
        parsed = json.loads(version.schedules_schema_json)
        return parsed if isinstance(parsed, list) else []

    def _provision_preset_schedules(
        self,
        db: Any,
        *,
        feature: CustomerFeatureModel,
        version: FeatureVersionModel,
        actor_user_id: str | None,
        session_id: str | None,
        request: RequestMetadata,
        now: int,
    ) -> list[ScheduledTaskModel]:
        """Idempotently register declarative schedules declared in __meta__.schedules."""
        specs = self._schedules_schema(version)
        if not specs:
            return []
        stored_configs = {
            row.config_key: row
            for row in db.scalars(
                select(FeatureConfigValueModel).where(
                    FeatureConfigValueModel.customer_feature_id == feature.id
                )
            )
        }
        config_complete = self._config_complete(self._config_schema(version), stored_configs)
        existing_rows = {
            row.preset_key: row
            for row in db.scalars(
                select(ScheduledTaskModel).where(
                    ScheduledTaskModel.customer_feature_id == feature.id,
                    ScheduledTaskModel.preset_key.is_not(None),
                )
            )
        }
        timezone_name = self.settings.timezone_name()
        created: list[ScheduledTaskModel] = []
        for spec in specs:
            key = str(spec["key"])
            entrypoint_spec = str(spec.get("entrypoint") or version.entrypoint or "").strip()
            entrypoint_override = entrypoint_spec if entrypoint_spec and entrypoint_spec != version.entrypoint else None
            existing = existing_rows.get(key)
            if existing is not None:
                # Respect operator edits to name/cron/is_enabled; only keep entrypoint target aligned.
                if existing.entrypoint != entrypoint_override:
                    existing.entrypoint = entrypoint_override
                    existing.updated_at = now
                continue
            cron_expr = CronSchedule.normalize(str(spec["cron"]))
            wants_enabled = bool(spec.get("enabled", True))
            should_enable = wants_enabled and config_complete
            auto_enable = wants_enabled and not config_complete
            next_run_at = CronSchedule.next_after(cron_expr, now, timezone_name) if should_enable else None
            task = ScheduledTaskModel(
                id=uuid.uuid4().hex,
                customer_id=feature.customer_id,
                customer_feature_id=feature.id,
                preset_key=key,
                entrypoint=entrypoint_override,
                auto_enable_on_config=auto_enable,
                name=str(spec["name"])[:120],
                cron_expression=cron_expr,
                timezone=timezone_name,
                is_enabled=should_enable,
                next_run_at=next_run_at,
                last_scheduled_for=None,
                last_handled_at=None,
                last_run_request_id=None,
                last_outcome=None,
                last_message=None,
                missed_count=0,
                created_at=now,
                updated_at=now,
                created_by=actor_user_id,
            )
            db.add(task)
            db.flush()
            add_audit(
                db,
                now=now,
                request=request,
                action="schedule.preset.create",
                outcome="success",
                actor_user_id=actor_user_id,
                session_id=session_id,
                target_type="schedule",
                target_id=task.id,
                details={
                    "customerFeatureId": feature.id,
                    "presetKey": key,
                    "cron": cron_expr,
                    "entrypoint": entrypoint_override or version.entrypoint,
                    "enabled": should_enable,
                    "autoEnableOnConfig": auto_enable,
                },
            )
            created.append(task)
        return created

    def _auto_enable_preset_schedules(
        self,
        db: Any,
        *,
        feature: CustomerFeatureModel,
        actor_user_id: str | None,
        session_id: str | None,
        request: RequestMetadata,
        now: int,
    ) -> None:
        pending = db.scalars(
            select(ScheduledTaskModel).where(
                ScheduledTaskModel.customer_feature_id == feature.id,
                ScheduledTaskModel.auto_enable_on_config.is_(True),
            )
        ).all()
        if not pending:
            return
        timezone_name = self.settings.timezone_name()
        for task in pending:
            task.auto_enable_on_config = False
            if not task.is_enabled:
                task.is_enabled = True
                task.timezone = timezone_name
                task.next_run_at = CronSchedule.next_after(task.cron_expression, now, timezone_name)
                task.updated_at = now
                add_audit(
                    db,
                    now=now,
                    request=request,
                    action="schedule.preset.auto_enabled",
                    outcome="success",
                    actor_user_id=actor_user_id,
                    session_id=session_id,
                    target_type="schedule",
                    target_id=task.id,
                    details={
                        "customerFeatureId": feature.id,
                        "presetKey": task.preset_key,
                        "cron": task.cron_expression,
                    },
                )

    def _notify_invalidated(self, customer_feature_id: str) -> None:
        if self.on_feature_invalidated is not None:
            try:
                self.on_feature_invalidated(customer_feature_id)
            except Exception:
                pass

    def _purge_app_storage(self, customer_feature_id: str) -> bool:
        if self.on_feature_storage_purge is not None:
            try:
                remote_result = self.on_feature_storage_purge(customer_feature_id)
                if remote_result is not None:
                    return remote_result
            except Exception:
                pass
        if self.app_storage_root is None:
            return False
        root = self.app_storage_root.resolve()
        target = (root / customer_feature_id).resolve()
        if target.parent != root or target.is_symlink() or not target.exists():
            return False
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()

    def _purge_version_assets(self, version_id: str) -> None:
        if self.app_assets_root is None:
            return
        root = self.app_assets_root.resolve()
        target = (root / version_id).resolve()
        if target.parent != root or target.is_symlink() or not target.exists():
            return
        shutil.rmtree(target, ignore_errors=True)

    @staticmethod
    def _active_runs_by_feature(db: Any, feature_ids: list[str]) -> dict[str, RunModel]:
        if not feature_ids:
            return {}
        rows = db.scalars(
            select(RunModel)
            .where(
                RunModel.customer_feature_id.in_(feature_ids),
                RunModel.status.in_(ACTIVE_RUN_STATUSES),
            )
            .order_by(RunModel.queued_at, RunModel.request_id)
        ).all()
        mapping: dict[str, RunModel] = {}
        for run in rows:
            mapping.setdefault(run.customer_feature_id, run)
        return mapping

    def _customer_feature_dict(
        self,
        db: Any,
        feature: CustomerFeatureModel,
        *,
        customer_name: str | None = None,
        active_run: Any = _UNSET,
    ) -> dict[str, Any]:
        version = db.get(FeatureVersionModel, feature.feature_version_id)
        definition = db.get(FeatureDefinitionModel, feature.feature_definition_id)
        if customer_name is None:
            customer = db.get(CustomerModel, feature.customer_id)
            customer_name = customer.name if customer else ""
        revision = db.get(CustomerFeatureDataSourceRevisionModel, feature.current_data_source_revision_id) if feature.current_data_source_revision_id else None
        config_values = {row.config_key: row for row in db.scalars(select(FeatureConfigValueModel).where(
            FeatureConfigValueModel.customer_feature_id == feature.id
        ))}
        app_schema = self._app_schema(version)
        storage_schema = self._storage_schema(version)
        has_job = bool(version and version.entrypoint)
        if active_run is _UNSET:
            active_run = (
                db.scalar(
                    select(RunModel)
                    .where(
                        RunModel.customer_feature_id == feature.id,
                        RunModel.status.in_(ACTIVE_RUN_STATUSES),
                    )
                    .order_by(RunModel.queued_at, RunModel.request_id)
                    .limit(1)
                )
                if has_job
                else None
            )
        return {
            "id": feature.id,
            "customerId": feature.customer_id,
            "customerName": customer_name,
            "definitionId": feature.feature_definition_id,
            "key": definition.feature_key if definition else None,
            "versionId": feature.feature_version_id,
            "versionNumber": version.version_number if version else None,
            "name": feature.display_name,
            "description": feature.description,
            "group": self._version_group(version),
            "isEnabled": feature.is_enabled,
            "status": feature.status,
            "hasJob": bool(version and version.entrypoint),
            "hasApp": app_schema is not None,
            "appSchema": app_schema,
            "storageSchema": storage_schema,
            "schedulesSchema": self._schedules_schema(version),
            "maxRuntimeSeconds": feature.max_runtime_seconds,
            "configurationComplete": self._config_complete(self._config_schema(version), config_values),
            "dataSourceSchema": self._data_schema(version),
            "dataSource": self._revision_dict(revision) if revision else None,
            "activeRun": (
                {
                    "requestId": active_run.request_id,
                    "status": active_run.status,
                    "queuedAt": active_run.queued_at,
                    "startedAt": active_run.started_at,
                }
                if active_run is not None
                else None
            ),
            "updatedAt": feature.updated_at,
        }

    def _version_dict(self, db: Any, version: FeatureVersionModel) -> dict[str, Any]:
        default = db.get(FeatureVersionDefaultDataSourceModel, version.id)
        environment = db.get(RuntimeEnvironmentModel, version.runtime_environment_id) if version.runtime_environment_id else None
        app_schema = self._app_schema(version)
        storage_schema = self._storage_schema(version)
        active_customer_count = int(
            db.scalar(
                select(func.count(CustomerFeatureModel.id)).where(
                    CustomerFeatureModel.feature_version_id == version.id,
                    CustomerFeatureModel.is_deleted.is_(False),
                )
            )
            or 0
        )
        run_count = int(
            db.scalar(
                select(func.count(RunModel.request_id)).where(
                    RunModel.feature_version_id == version.id,
                )
            )
            or 0
        )
        can_delete = active_customer_count == 0 and run_count == 0
        delete_reason = None
        if active_customer_count > 0:
            delete_reason = f"当前有 {active_customer_count} 个客户正在使用该版本"
        elif run_count > 0:
            delete_reason = f"留有 {run_count} 条历史运行记录，不可直接删除"
        return {
            "id": version.id,
            "definitionId": version.feature_definition_id,
            "versionNumber": version.version_number,
            "name": version.name,
            "description": version.description,
            "group": self._version_group(version),
            "entrypoint": version.entrypoint,
            "hasJob": bool(version.entrypoint),
            "hasApp": app_schema is not None,
            "status": version.status,
            "prepareError": version.prepare_error,
            "packageFilename": version.package_filename,
            "packageSize": version.package_size,
            "packageSha256": version.package_sha256.hex(),
            "sourceEncoding": version.source_encoding,
            "requirements": version.requirements_text.splitlines(),
            "warnings": json.loads(version.metadata_warnings_json),
            "configSchema": json.loads(version.config_schema_json),
            "dataSourceSchema": self._data_schema(version),
            "reportSchema": json.loads(version.metadata_json).get("report"),
            "appSchema": app_schema,
            "storageSchema": storage_schema,
            "schedulesSchema": self._schedules_schema(version),
            "defaultDataSource": {"filename": default.filename, "size": default.size, "sha256": default.sha256.hex()} if default else None,
            "environment": {"id": environment.id, "status": environment.status, "requestFingerprint": environment.request_fingerprint, "resolvedFingerprint": environment.resolved_fingerprint, "failure": environment.failure_summary} if environment else None,
            "activeCustomerCount": active_customer_count,
            "runCount": run_count,
            "canDelete": can_delete,
            "deleteBlockedReason": delete_reason,
            "createdAt": version.created_at,
        }

    @staticmethod
    def _revision_dict(revision: CustomerFeatureDataSourceRevisionModel | None) -> dict[str, Any] | None:
        if revision is None:
            return None
        return {"id": revision.id, "revisionNumber": revision.revision_number, "sourceKind": revision.source_kind, "sourceVersionId": revision.source_feature_version_id, "filename": revision.filename, "size": revision.size, "sha256": revision.sha256.hex(), "createdAt": revision.created_at}

    @staticmethod
    def _safe_upload_filename(filename: str) -> str:
        name = unicodedata.normalize("NFKC", PurePath(filename.replace("\\", "/")).name).strip()
        if (
            not name
            or name in {".", ".."}
            or ":" in name
            or len(name) > 255
            or any(unicodedata.category(char).startswith("C") for char in name)
        ):
            raise ConflictError("INVALID_DATA_SOURCE_FILENAME", "数据源文件名无效")
        return name
