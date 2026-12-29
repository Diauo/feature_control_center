from __future__ import annotations

import json
import re
import sys
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote

try:
    from .runtime import ConfigView
except ImportError:  # Copied into isolated worker directory by AppHost.
    from _fcc_runtime import ConfigView


_MAX_REQUEST_BODY_BYTES = 20 * 1024 * 1024
_PARAM_PATTERN = re.compile(r"<(?:(int|str):)?([A-Za-z_][A-Za-z0-9_]*)>")


class AppHttpError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class AppLogger:
    def __init__(self, customer_feature_id: str) -> None:
        self._feature_id = customer_feature_id

    def debug(self, message: object, **context: Any) -> None:
        self._write("DEBUG", message, context)

    def info(self, message: object, **context: Any) -> None:
        self._write("INFO", message, context)

    def warning(self, message: object, **context: Any) -> None:
        self._write("WARNING", message, context)

    def error(self, message: object, **context: Any) -> None:
        self._write("ERROR", message, context)

    def _write(self, level: str, message: object, context: dict[str, Any]) -> None:
        payload = json.dumps(
            {
                "kind": "app.log",
                "level": level,
                "customerFeatureId": self._feature_id,
                "message": str(message),
                "context": context,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        print(payload, file=sys.stderr, flush=True)


class AppContext:
    """Isolated runtime context passed to a mini-app's create_app(ctx) factory."""

    def __init__(
        self,
        *,
        customer_id: str,
        customer_name: str,
        feature_id: str,
        definition_id: str,
        version_id: str,
        version_number: int,
        config: dict[str, Any],
        secret_keys: set[str],
        data_source_path: str | None,
        storage_dir: str | None,
        timezone: str,
    ) -> None:
        self.customer_id = customer_id
        self.customer_name = customer_name
        self.feature_id = feature_id
        self.definition_id = definition_id
        self.version_id = version_id
        self.version_number = version_number
        self.config = ConfigView(config, secret_keys)
        self.log = AppLogger(feature_id)
        self.timezone = timezone
        self._data_source_path = data_source_path
        self._storage_dir = storage_dir

    def get_data_source_path(self) -> Path | None:
        return Path(self._data_source_path) if self._data_source_path else None

    def get_storage_dir(self) -> Path | None:
        if not self._storage_dir:
            return None
        path = Path(self._storage_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path


@dataclass(slots=True)
class AppRequest:
    method: str
    path: str
    query_list: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def query(self) -> dict[str, str]:
        return {key: values[-1] if values else "" for key, values in self.query_list.items()}

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    @property
    def user_id(self) -> str:
        return self.header("x-fcc-user-id")

    @property
    def username(self) -> str:
        raw = self.header("x-fcc-username")
        return unquote(raw) if raw else ""

    @property
    def display_name(self) -> str:
        raw = self.header("x-fcc-user-display-name")
        return unquote(raw) if raw else ""

    @property
    def role(self) -> str:
        return self.header("x-fcc-user-role")

    @property
    def request_id(self) -> str:
        return self.header("x-fcc-request-id")

    def json(self) -> Any:
        if not self.body:
            return {}
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppHttpError(400, "INVALID_JSON", "请求 JSON 格式无效") from exc


@dataclass(slots=True)
class AppResponse:
    body: bytes
    status: int = 200
    content_type: str = "application/json; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def json(cls, data: Any, status: int = 200, headers: dict[str, str] | None = None) -> AppResponse:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return cls(body=raw, status=status, content_type="application/json; charset=utf-8", headers=dict(headers or {}))

    @classmethod
    def text(cls, content: str, status: int = 200, content_type: str = "text/plain; charset=utf-8") -> AppResponse:
        return cls(body=content.encode("utf-8"), status=status, content_type=content_type)

    @classmethod
    def bytes(
        cls,
        content: bytes,
        *,
        content_type: str = "application/octet-stream",
        filename: str | None = None,
        status: int = 200,
    ) -> AppResponse:
        extra: dict[str, str] = {}
        if filename:
            ascii_fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("_") or "download.bin"
            encoded = quote(filename, safe="")
            extra["Content-Disposition"] = f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'
        return cls(body=content, status=status, content_type=content_type, headers=extra)


@dataclass(frozen=True, slots=True)
class _Route:
    methods: frozenset[str]
    regex: re.Pattern[str]
    converters: tuple[tuple[str, str], ...]
    handler: Callable[[AppRequest], Any]


class MiniApp:
    """Zero-dependency WSGI micro-router for feature mini-app backends."""

    def __init__(self, context: AppContext | None = None) -> None:
        self.context = context
        self._routes: list[_Route] = []

    def route(self, pattern: str, *, methods: Iterable[str] = ("GET",)) -> Callable[[Callable[[AppRequest], Any]], Callable[[AppRequest], Any]]:
        normalized_methods = frozenset(method.upper() for method in methods)
        regex, converters = self._compile_pattern(pattern)

        def decorator(func: Callable[[AppRequest], Any]) -> Callable[[AppRequest], Any]:
            self._routes.append(_Route(normalized_methods, regex, converters, func))
            return func

        return decorator

    def get(self, pattern: str):
        return self.route(pattern, methods=("GET", "HEAD"))

    def post(self, pattern: str):
        return self.route(pattern, methods=("POST",))

    def put(self, pattern: str):
        return self.route(pattern, methods=("PUT",))

    def patch(self, pattern: str):
        return self.route(pattern, methods=("PATCH",))

    def delete(self, pattern: str):
        return self.route(pattern, methods=("DELETE",))

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> list[bytes]:
        try:
            request = self._build_request(environ)
            response = self._dispatch(request)
        except AppHttpError as exc:
            response = AppResponse.json(
                {"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
                status=exc.status,
            )
        except Exception:
            traceback.print_exc(file=sys.stderr)
            response = AppResponse.json(
                {"error": {"code": "APP_INTERNAL_ERROR", "message": "微应用处理请求时发生内部错误", "details": {}}},
                status=500,
            )
        status_phrase = self._status_line(response.status)
        headers: list[tuple[str, str]] = [
            ("Content-Type", response.content_type),
            ("Content-Length", str(len(response.body))),
        ]
        for key, value in response.headers.items():
            lowered = key.lower()
            if lowered in {"content-type", "content-length", "set-cookie"}:
                continue
            headers.append((key, value))
        start_response(status_phrase, headers)
        if environ.get("REQUEST_METHOD", "GET").upper() == "HEAD":
            return [b""]
        return [response.body]

    def _dispatch(self, request: AppRequest) -> AppResponse:
        matched_path = False
        allowed_methods: set[str] = set()
        for route in self._routes:
            match = route.regex.fullmatch(request.path)
            if not match:
                continue
            matched_path = True
            allowed_methods.update(route.methods)
            if request.method not in route.methods:
                continue
            params: dict[str, Any] = {}
            for name, kind in route.converters:
                raw_val = match.group(name)
                params[name] = int(raw_val) if kind == "int" else raw_val
            request.params = params
            result = route.handler(request)
            return self._coerce_response(result)
        if matched_path:
            raise AppHttpError(
                405,
                "METHOD_NOT_ALLOWED",
                "不支持的请求方法",
                {"allowed": sorted(allowed_methods)},
            )
        raise AppHttpError(404, "APP_ROUTE_NOT_FOUND", "微应用接口不存在")

    @staticmethod
    def _coerce_response(result: Any) -> AppResponse:
        if isinstance(result, AppResponse):
            return result
        if isinstance(result, tuple):
            if len(result) == 2:
                payload, status = result
                headers: dict[str, str] = {}
            elif len(result) == 3:
                payload, status, headers = result
            else:
                raise TypeError("返回值元组只能是 (body, status) 或 (body, status, headers)")
            coerced = MiniApp._coerce_response(payload)
            coerced.status = int(status)
            if isinstance(headers, dict):
                coerced.headers.update({str(k): str(v) for k, v in headers.items()})
            return coerced
        if isinstance(result, (dict, list)):
            return AppResponse.json(result)
        if isinstance(result, bytes):
            return AppResponse.bytes(result)
        if isinstance(result, str):
            return AppResponse.text(result)
        if result is None:
            return AppResponse(body=b"", status=204, content_type="text/plain; charset=utf-8")
        return AppResponse.json(result)

    @staticmethod
    def _build_request(environ: dict[str, Any]) -> AppRequest:
        method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        raw_path = str(environ.get("PATH_INFO", "/") or "/")
        try:
            path = raw_path.encode("latin-1").decode("utf-8")
        except UnicodeError:
            path = raw_path
        if not path.startswith("/"):
            path = "/" + path
        query_string = str(environ.get("QUERY_STRING", ""))
        query_list = parse_qs(query_string, keep_blank_values=True)
        headers: dict[str, str] = {}
        for key, value in environ.items():
            if key.startswith("HTTP_"):
                headers[key[5:].replace("_", "-").lower()] = str(value)
        if environ.get("CONTENT_TYPE"):
            headers["content-type"] = str(environ["CONTENT_TYPE"])
        if environ.get("CONTENT_LENGTH"):
            headers["content-length"] = str(environ["CONTENT_LENGTH"])
        try:
            content_length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError as exc:
            raise AppHttpError(400, "INVALID_CONTENT_LENGTH", "请求长度无效") from exc
        if content_length < 0 or content_length > _MAX_REQUEST_BODY_BYTES:
            raise AppHttpError(413, "PAYLOAD_TOO_LARGE", "请求内容超过微应用大小限制")
        stream = environ.get("wsgi.input")
        body = stream.read(content_length) if stream is not None and content_length > 0 else b""
        return AppRequest(method=method, path=path, query_list=query_list, headers=headers, body=body)

    @staticmethod
    def _compile_pattern(pattern: str) -> tuple[re.Pattern[str], tuple[tuple[str, str], ...]]:
        normalized = "/" + pattern.strip("/") if pattern.strip("/") else "/"
        converters: list[tuple[str, str]] = []
        parts: list[str] = ["^"]
        cursor = 0
        for match in _PARAM_PATTERN.finditer(normalized):
            parts.append(re.escape(normalized[cursor : match.start()]))
            kind = match.group(1) or "str"
            name = match.group(2)
            converters.append((name, kind))
            if kind == "int":
                parts.append(f"(?P<{name}>[0-9]+)")
            else:
                parts.append(f"(?P<{name}>[^/]+)")
            cursor = match.end()
        parts.append(re.escape(normalized[cursor:]))
        parts.append("$")
        return re.compile("".join(parts)), tuple(converters)

    @staticmethod
    def _status_line(status: int) -> str:
        try:
            phrase = HTTPStatus(status).phrase
        except ValueError:
            phrase = "OK"
        return f"{status} {phrase}"
