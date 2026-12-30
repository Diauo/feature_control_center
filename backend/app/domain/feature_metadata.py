from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from croniter import CroniterBadCronError, croniter

from app.domain.identity import ValidationError


_CONFIG_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,79}$")
_FEATURE_KEY = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_ENTRYPOINT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")
_SECRET_PARTS = {"secret", "token", "password", "passwd", "api_key", "app_key", "access_key"}
_CONFIG_TYPES = {"string", "integer", "number", "boolean", "enum", "text", "secret"}
_REPORT_TYPES = {"string", "integer", "number", "boolean"}
APP_ICON_WHITELIST = frozenset(
    {
        "app-window",
        "barcode",
        "boxes",
        "clipboard-list",
        "database",
        "file-spreadsheet",
        "layers",
        "layout-grid",
        "package",
        "printer",
        "qr-code",
        "scan-barcode",
        "search",
        "shopping-bag",
        "store",
        "table",
        "truck",
        "warehouse",
        "wrench",
    }
)
_REPORT_RESERVED_KEYS = {
    "sequence",
    "status",
    "reason",
    "reason_code",
    "reasoncode",
    "reported_at",
    "reportedat",
}


@dataclass(frozen=True, slots=True)
class NormalizedFeatureMetadata:
    name: str
    description: str
    entrypoint: str
    config_schema: dict[str, dict[str, Any]]
    data_source_schema: dict[str, Any] | None
    report_schema: dict[str, Any] | None
    warnings: tuple[str, ...]
    app_schema: dict[str, Any] | None = None
    storage_schema: dict[str, Any] | None = None
    schedules_schema: tuple[dict[str, Any], ...] = ()
    key: str | None = None
    group: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "entrypoint": self.entrypoint,
            "configs": self.config_schema,
            "data_source": self.data_source_schema,
            "report": self.report_schema,
            "app": self.app_schema,
            "storage": self.storage_schema,
        }
        if self.schedules_schema:
            payload["schedules"] = list(self.schedules_schema)
        if self.key:
            payload["key"] = self.key
        if self.group:
            payload["group"] = self.group
        return payload


def _normalize_feature_key(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValidationError("INVALID_FEATURE_KEY", "功能标识 key 必须是字符串")
    cleaned = unicodedata.normalize("NFKC", value).strip().lower()
    if not cleaned:
        return None
    if not _FEATURE_KEY.fullmatch(cleaned):
        raise ValidationError(
            "INVALID_FEATURE_KEY",
            "功能标识 key 须以小写英文字母开头，由 2-64 位小写字母、数字、下划线或短横线组成",
        )
    return cleaned


def normalize_feature_metadata(raw: object, archive_files: set[str]) -> NormalizedFeatureMetadata:
    if not isinstance(raw, dict):
        raise ValidationError("INVALID_FEATURE_META", "__meta__ 必须是字典字面量")
    warnings: list[str] = []
    name = _clean_text(raw.get("name"), "功能名称", 120, required=True)
    key = _normalize_feature_key(raw.get("key"))
    top_group = _clean_text(raw.get("group", ""), "业务分组", 40, required=False)
    description = _clean_text(raw.get("description", ""), "功能说明", 500, required=False)
    app_schema, nested_storage = _normalize_app(raw.get("app"), name, description, top_group, archive_files)
    effective_group = (app_schema.get("group") if app_schema else "") or top_group
    top_storage = _normalize_storage(raw.get("storage"))
    if top_storage is not None and nested_storage is not None:
        raise ValidationError("DUPLICATE_STORAGE_SCHEMA", "storage 不能同时在顶层和 app 内重复声明")
    storage_schema = top_storage if top_storage is not None else nested_storage

    raw_entrypoint = raw.get("entrypoint", None if app_schema is not None else "run")
    if raw_entrypoint is None or raw_entrypoint == "":
        if app_schema is None:
            raise ValidationError("INVALID_ENTRYPOINT", "entrypoint 必须是当前模块中的函数名")
        entrypoint = ""
    else:
        if not isinstance(raw_entrypoint, str):
            raise ValidationError("INVALID_ENTRYPOINT", "entrypoint 必须是当前模块中的函数名")
        entrypoint = raw_entrypoint.strip()
        if not _ENTRYPOINT.fullmatch(entrypoint):
            raise ValidationError("INVALID_ENTRYPOINT", "entrypoint 必须是当前模块中的函数名")

    config_schema = _normalize_configs(raw.get("configs", {}), warnings)
    data_source_schema = _normalize_data_source(raw.get("data_source"), archive_files, warnings)
    report_schema = _normalize_report(raw.get("report"))
    schedules_schema = _normalize_schedules(raw.get("schedules"), entrypoint)
    if "customer" in raw:
        warnings.append("已忽略旧元数据中的 customer；客户归属由平台操作决定。")
    return NormalizedFeatureMetadata(
        name=name,
        description=description,
        entrypoint=entrypoint,
        config_schema=config_schema,
        data_source_schema=data_source_schema,
        report_schema=report_schema,
        warnings=tuple(warnings),
        app_schema=app_schema,
        storage_schema=storage_schema,
        schedules_schema=schedules_schema,
        key=key,
        group=effective_group,
    )


def _normalize_schedules(value: object, default_entrypoint: str) -> tuple[dict[str, Any], ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValidationError("INVALID_SCHEDULES_SCHEMA", "schedules 必须是列表")
    if len(value) > 10:
        raise ValidationError("INVALID_SCHEDULES_SCHEMA", "单个功能包最多声明 10 个预置定时任务")
    normalized: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ValidationError("INVALID_SCHEDULES_SCHEMA", "schedules 中的每一项必须是字典")
        raw_key = item.get("key")
        if not isinstance(raw_key, str) or not _FEATURE_KEY.fullmatch(unicodedata.normalize("NFKC", raw_key).strip().lower()):
            raise ValidationError(
                "INVALID_SCHEDULE_KEY",
                "预置定时任务 key 须以小写英文字母开头，由 2-64 位小写字母、数字、下划线或短横线组成",
            )
        key = unicodedata.normalize("NFKC", raw_key).strip().lower()
        if key in seen_keys:
            raise ValidationError("DUPLICATE_SCHEDULE_KEY", f"预置定时任务 key 重复：{key}")
        seen_keys.add(key)

        name = _clean_text(item.get("name"), f"定时任务 {key} 的名称", 120, required=True)
        raw_cron = item.get("cron")
        if not isinstance(raw_cron, str):
            raise ValidationError("INVALID_SCHEDULE_CRON", f"定时任务 {key} 必须提供 5 段 Cron 表达式")
        cron_expr = " ".join(raw_cron.strip().split())
        if not 1 <= len(cron_expr) <= 120 or len(cron_expr.split(" ")) != 5:
            raise ValidationError("INVALID_SCHEDULE_CRON", f"定时任务 {key} 的 Cron 必须是标准 5 段表达式")
        try:
            valid_cron = bool(croniter.is_valid(cron_expr))
        except (CroniterBadCronError, ValueError, KeyError) as exc:
            raise ValidationError("INVALID_SCHEDULE_CRON", f"定时任务 {key} 的 Cron 表达式无效") from exc
        if not valid_cron:
            raise ValidationError("INVALID_SCHEDULE_CRON", f"定时任务 {key} 的 Cron 表达式无效")

        raw_entry = item.get("entrypoint")
        if raw_entry is None or raw_entry == "":
            entry = default_entrypoint
        elif isinstance(raw_entry, str) and _ENTRYPOINT.fullmatch(raw_entry.strip()):
            entry = raw_entry.strip()
        else:
            raise ValidationError("INVALID_SCHEDULE_ENTRYPOINT", f"定时任务 {key} 的 entrypoint 无效")
        if not entry:
            raise ValidationError(
                "SCHEDULE_REQUIRES_ENTRYPOINT",
                f"定时任务 {key} 必须指向一个有效的入口函数（或在顶层声明 entrypoint）",
            )

        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValidationError("INVALID_SCHEDULE_ENABLED", f"定时任务 {key} 的 enabled 必须是布尔值")

        description = _clean_text(item.get("description", ""), f"定时任务 {key} 的说明", 200, required=False)
        normalized.append(
            {
                "key": key,
                "name": name,
                "cron": cron_expr,
                "entrypoint": entry,
                "enabled": enabled,
                "description": description,
            }
        )
    return tuple(normalized)


def _normalize_storage(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return {"enabled": True, "quota_mb": 512} if value else None
    if not isinstance(value, dict):
        raise ValidationError("INVALID_STORAGE_SCHEMA", "storage 必须是布尔值或字典")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValidationError("INVALID_STORAGE_SCHEMA", "storage.enabled 必须是布尔值")
    if not enabled:
        return None
    raw_quota = value.get("quota_mb", 512)
    if isinstance(raw_quota, bool) or not isinstance(raw_quota, int) or not 1 <= raw_quota <= 10_240:
        raise ValidationError("INVALID_STORAGE_QUOTA", "storage.quota_mb 必须是 1 到 10240 的整数（MiB）")
    return {"enabled": True, "quota_mb": raw_quota}


def _normalize_app(
    value: object,
    default_name: str,
    default_description: str,
    default_group: str,
    archive_files: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if value is None:
        return None, None
    if not isinstance(value, dict):
        raise ValidationError("INVALID_APP_SCHEMA", "app 必须是字典")
    title = _clean_text(value.get("title", default_name[:80]), "应用名称", 80, required=True)
    description = _clean_text(value.get("description", default_description), "应用说明", 500, required=False)
    group = _clean_text(value.get("group", default_group), "应用业务分组", 40, required=False)
    raw_icon = value.get("icon", "layout-grid")
    if not isinstance(raw_icon, str):
        raise ValidationError("INVALID_APP_ICON", "app.icon 必须是字符串")
    icon = raw_icon.strip().lower()
    if icon not in APP_ICON_WHITELIST:
        raise ValidationError("INVALID_APP_ICON", f"不支持的应用图标：{icon}")
    ui_dir = _safe_archive_path(
        value.get("ui_dir", "ui"),
        code="INVALID_APP_UI_DIR",
        label="app.ui_dir",
    ).rstrip("/")
    index_entry = f"{ui_dir}/index.html"
    if index_entry not in archive_files:
        raise ValidationError("APP_UI_INDEX_REQUIRED", f"微应用包必须包含 {index_entry}")
    raw_server = value.get("server_entrypoint", "create_app")
    if raw_server is None or raw_server == "":
        server_entrypoint: str | None = None
    else:
        if not isinstance(raw_server, str) or not _ENTRYPOINT.fullmatch(raw_server.strip()):
            raise ValidationError("INVALID_APP_ENTRYPOINT", "app.server_entrypoint 必须是当前模块中的函数名")
        server_entrypoint = raw_server.strip()
    raw_order = value.get("order", 100)
    if isinstance(raw_order, bool) or not isinstance(raw_order, int) or not 0 <= raw_order <= 10_000:
        raise ValidationError("INVALID_APP_ORDER", "app.order 必须是 0 到 10000 的整数")
    nested_storage = _normalize_storage(value.get("storage"))
    return (
        {
            "title": title,
            "description": description,
            "group": group,
            "icon": icon,
            "ui_dir": ui_dir,
            "server_entrypoint": server_entrypoint,
            "order": raw_order,
        },
        nested_storage,
    )


def _normalize_report(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValidationError("INVALID_REPORT_SCHEMA", "report 必须是字典")
    raw_columns = value.get("columns")
    if not isinstance(raw_columns, (list, tuple)) or not 1 <= len(raw_columns) <= 30:
        raise ValidationError("INVALID_REPORT_COLUMNS", "report.columns 必须包含 1 到 30 个字段")

    columns: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, raw_column in enumerate(raw_columns, start=1):
        if not isinstance(raw_column, dict):
            raise ValidationError("INVALID_REPORT_COLUMN", f"报表第 {index} 个字段必须是字典")
        raw_key = raw_column.get("key")
        if not isinstance(raw_key, str) or not _CONFIG_KEY.fullmatch(raw_key):
            raise ValidationError("INVALID_REPORT_COLUMN_KEY", f"报表第 {index} 个字段键名无效")
        key = raw_key.strip()
        normalized_key = key.casefold()
        if normalized_key in seen:
            raise ValidationError("DUPLICATE_REPORT_COLUMN", f"报表字段 {key} 重复")
        if normalized_key in _REPORT_RESERVED_KEYS:
            raise ValidationError("REPORT_COLUMN_RESERVED", f"报表字段 {key} 使用了平台保留名称")
        if _looks_secret(key):
            raise ValidationError("REPORT_SECRET_FIELD_FORBIDDEN", f"报表字段 {key} 疑似包含密钥，不允许登记")
        field_type = str(raw_column.get("type", "string")).strip().lower()
        if field_type not in _REPORT_TYPES:
            raise ValidationError("INVALID_REPORT_COLUMN_TYPE", f"报表字段 {key} 的类型 {field_type!r} 不受支持")
        seen.add(normalized_key)
        columns.append(
            {
                "key": key,
                "label": _clean_text(raw_column.get("label", key), f"报表字段 {key} 的标签", 80, required=True),
                "type": field_type,
            }
        )
    return {
        "title": _clean_text(value.get("title", "执行结果"), "报表标题", 120, required=True),
        "item_label": _clean_text(value.get("item_label", "数据"), "报表对象名称", 40, required=True),
        "columns": columns,
    }


def _normalize_configs(value: object, warnings: list[str]) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        raise ValidationError("INVALID_CONFIG_SCHEMA", "configs 必须是字典")
    if len(value) > 100:
        raise ValidationError("TOO_MANY_CONFIGS", "单个功能最多声明 100 个配置项")
    result: dict[str, dict[str, Any]] = {}
    for raw_key, raw_spec in value.items():
        if not isinstance(raw_key, str) or not _CONFIG_KEY.fullmatch(raw_key):
            raise ValidationError("INVALID_CONFIG_KEY", f"配置键 {raw_key!r} 格式无效")
        if raw_key in result:
            raise ValidationError("DUPLICATE_CONFIG_KEY", f"配置键 {raw_key} 重复")
        if isinstance(raw_spec, (tuple, list)) and len(raw_spec) == 2:
            default, description = raw_spec
            secret = _looks_secret(raw_key)
            inferred_type = "secret" if secret else _infer_type(default)
            result[raw_key] = {
                "type": inferred_type,
                "label": raw_key,
                "description": _clean_text(description, f"配置 {raw_key} 的说明", 500, required=False),
                "required": True if secret else default is None,
            }
            if default is not None and not secret:
                result[raw_key]["default"] = _validate_scalar(inferred_type, default, raw_key, None)
            elif default is not None and secret:
                warnings.append(f"配置 {raw_key} 疑似密钥，旧包中的默认值已丢弃，必须在平台内重新填写。")
            warnings.append(f"配置 {raw_key} 使用旧式二元组，已转换为 {inferred_type} 类型。")
            continue
        if not isinstance(raw_spec, dict):
            raise ValidationError("INVALID_CONFIG_FIELD", f"配置 {raw_key} 的定义必须是字典")
        field_type = str(raw_spec.get("type", "string")).strip().lower()
        if field_type == "float":
            field_type = "number"
        if field_type not in _CONFIG_TYPES:
            raise ValidationError("INVALID_CONFIG_TYPE", f"配置 {raw_key} 的类型 {field_type!r} 不受支持")
        required = raw_spec.get("required", "default" not in raw_spec)
        if not isinstance(required, bool):
            raise ValidationError("INVALID_CONFIG_FIELD", f"配置 {raw_key} 的 required 必须是布尔值")
        normalized: dict[str, Any] = {
            "type": field_type,
            "label": _clean_text(raw_spec.get("label", raw_key), f"配置 {raw_key} 的标签", 80, required=True),
            "description": _clean_text(
                raw_spec.get("description", ""), f"配置 {raw_key} 的说明", 500, required=False
            ),
            "required": required,
        }
        options: list[Any] | None = None
        if field_type == "enum":
            raw_options = raw_spec.get("options")
            if not isinstance(raw_options, (list, tuple)) or not 1 <= len(raw_options) <= 100:
                raise ValidationError("INVALID_ENUM_OPTIONS", f"配置 {raw_key} 必须声明 1 到 100 个枚举选项")
            options = []
            for option in raw_options:
                if isinstance(option, bool) or not isinstance(option, (str, int, float)):
                    raise ValidationError("INVALID_ENUM_OPTIONS", f"配置 {raw_key} 的枚举选项格式无效")
                if option not in options:
                    options.append(option)
            normalized["options"] = options
        for bound in ("min", "max"):
            if bound in raw_spec:
                number = raw_spec[bound]
                if isinstance(number, bool) or not isinstance(number, (int, float)):
                    raise ValidationError("INVALID_CONFIG_BOUND", f"配置 {raw_key} 的 {bound} 必须是数字")
                normalized[bound] = number
        if "min" in normalized and "max" in normalized and normalized["min"] > normalized["max"]:
            raise ValidationError("INVALID_CONFIG_BOUND", f"配置 {raw_key} 的最小值不能大于最大值")
        if "default" in raw_spec:
            if field_type == "secret" and raw_spec["default"] not in (None, ""):
                raise ValidationError("SECRET_DEFAULT_FORBIDDEN", f"密钥配置 {raw_key} 不能在功能包中携带默认值")
            if field_type != "secret":
                default = _validate_scalar(field_type, raw_spec["default"], raw_key, options)
                if required and (default is None or (field_type in {"string", "text"} and default == "")):
                    raise ValidationError("CONFIG_REQUIRED_DEFAULT", f"必填配置 {raw_key} 的默认值不能为空")
                _validate_bounds(default, normalized, raw_key, "默认值")
                normalized["default"] = default
        result[raw_key] = normalized
    return result


def _normalize_data_source(
    value: object,
    archive_files: set[str],
    warnings: list[str],
) -> dict[str, Any] | None:
    if value is None:
        inferred = [name for name in archive_files if PurePosixPath(name).name.casefold().startswith("datasource.")]
        if len(inferred) > 1:
            raise ValidationError("AMBIGUOUS_DATA_SOURCE", "发现多个 dataSource 文件，请在元数据中明确声明")
        if not inferred:
            return None
        filename = inferred[0]
        suffix = PurePosixPath(filename).suffix.lower()
        warnings.append("已从旧功能包中的 dataSource 文件推断必需数据源，请尽快补充 data_source 元数据。")
        return {
            "filename": filename,
            "required": True,
            "extensions": [suffix] if suffix else [],
            "description": "功能数据源",
        }
    if not isinstance(value, dict):
        raise ValidationError("INVALID_DATA_SOURCE_SCHEMA", "data_source 必须是字典")
    filename = _safe_archive_path(value.get("filename"))
    required = value.get("required", False)
    if not isinstance(required, bool):
        raise ValidationError("INVALID_DATA_SOURCE_SCHEMA", "data_source.required 必须是布尔值")
    raw_extensions = value.get("extensions")
    if raw_extensions is None:
        suffix = PurePosixPath(filename).suffix.lower()
        extensions = [suffix] if suffix else []
    elif isinstance(raw_extensions, (list, tuple)) and len(raw_extensions) <= 30:
        extensions = []
        for extension in raw_extensions:
            if not isinstance(extension, str):
                raise ValidationError("INVALID_DATA_SOURCE_EXTENSION", "数据源扩展名必须是字符串")
            normalized = extension.strip().lower()
            if not normalized.startswith(".") or len(normalized) > 20 or "/" in normalized or "\\" in normalized:
                raise ValidationError("INVALID_DATA_SOURCE_EXTENSION", f"数据源扩展名 {extension!r} 无效")
            if normalized not in extensions:
                extensions.append(normalized)
    else:
        raise ValidationError("INVALID_DATA_SOURCE_EXTENSION", "data_source.extensions 格式无效")
    declared_suffix = PurePosixPath(filename).suffix.lower()
    if declared_suffix and extensions and declared_suffix not in extensions:
        raise ValidationError(
            "DATA_SOURCE_EXTENSION_MISMATCH",
            "默认数据源文件的扩展名必须包含在 data_source.extensions 中",
        )
    return {
        "filename": filename,
        "required": required,
        "extensions": extensions,
        "description": _clean_text(
            value.get("description", ""), "数据源说明", 500, required=False
        ),
    }


def _safe_archive_path(
    value: object,
    *,
    code: str = "INVALID_DATA_SOURCE_FILENAME",
    label: str = "数据源文件名",
) -> str:
    if not isinstance(value, str):
        raise ValidationError(code, f"{label}不能为空")
    normalized = unicodedata.normalize("NFKC", value).strip()
    path = PurePosixPath(normalized)
    if (
        not normalized
        or normalized.startswith("/")
        or "\\" in normalized
        or "//" in normalized
        or any(part in {"", ".", ".."} for part in path.parts)
        or (path.parts and ":" in path.parts[0])
        or len(normalized) > 255
    ):
        raise ValidationError(code, f"{label}必须是功能包内的安全相对路径")
    return normalized


def _validate_scalar(field_type: str, value: object, key: str, options: list[Any] | None) -> Any:
    if value is None:
        return None
    if field_type in {"string", "text"}:
        if not isinstance(value, str):
            raise ValidationError("INVALID_CONFIG_DEFAULT", f"配置 {key} 的默认值必须是字符串")
        if len(value) > 10_000:
            raise ValidationError("INVALID_CONFIG_DEFAULT", f"配置 {key} 的默认值过长")
        return value
    if field_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError("INVALID_CONFIG_DEFAULT", f"配置 {key} 的默认值必须是整数")
        return value
    if field_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValidationError("INVALID_CONFIG_DEFAULT", f"配置 {key} 的默认值必须是数字")
        if not math.isfinite(value):
            raise ValidationError("INVALID_CONFIG_DEFAULT", f"配置 {key} 的数字必须是有限值")
        return value
    if field_type == "boolean":
        if not isinstance(value, bool):
            raise ValidationError("INVALID_CONFIG_DEFAULT", f"配置 {key} 的默认值必须是布尔值")
        return value
    if field_type == "enum":
        if value not in (options or []):
            raise ValidationError("INVALID_CONFIG_DEFAULT", f"配置 {key} 的默认值不在枚举选项中")
        return value
    return value


def validate_config_value(key: str, schema: dict[str, Any], value: object) -> Any:
    """Validate one customer value using the package schema."""
    field_type = str(schema["type"])
    validated = _validate_scalar(field_type, value, key, schema.get("options"))
    _validate_bounds(validated, schema, key, "配置值")
    return validated


def _validate_bounds(value: object, schema: dict[str, Any], key: str, label: str) -> None:
    if value is None:
        return
    field_type = str(schema.get("type", ""))
    measure: int | float | None = None
    if field_type in {"string", "text"} and isinstance(value, str):
        measure = len(value)
    elif field_type in {"integer", "number"} and not isinstance(value, bool) and isinstance(value, (int, float)):
        measure = value
    if measure is not None and "min" in schema and measure < schema["min"]:
        raise ValidationError("CONFIG_VALUE_OUT_OF_RANGE", f"配置 {key} 的{label}小于允许范围")
    if measure is not None and "max" in schema and measure > schema["max"]:
        raise ValidationError("CONFIG_VALUE_OUT_OF_RANGE", f"配置 {key} 的{label}大于允许范围")


def _clean_text(value: object, label: str, maximum: int, *, required: bool) -> str:
    if not isinstance(value, str):
        if not required and value is None:
            return ""
        raise ValidationError("INVALID_FEATURE_META", f"{label}必须是字符串")
    cleaned = unicodedata.normalize("NFKC", value).strip()
    if required and not cleaned:
        raise ValidationError("INVALID_FEATURE_META", f"{label}不能为空")
    if len(cleaned) > maximum or any(unicodedata.category(char).startswith("C") for char in cleaned):
        raise ValidationError("INVALID_FEATURE_META", f"{label}包含不支持的字符或长度超限")
    return cleaned


def _looks_secret(key: str) -> bool:
    normalized = key.casefold()
    return any(part in normalized for part in _SECRET_PARTS)


def _infer_type(value: object) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "string"
