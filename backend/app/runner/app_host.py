from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import undefer

from app.application.settings import SettingsService
from app.domain.identity import ValidationError
from app.infrastructure.database import Database
from app.infrastructure.models import (
    CustomerFeatureDataSourceRevisionModel,
    CustomerFeatureModel,
    CustomerModel,
    FeatureConfigValueModel,
    FeatureVersionModel,
    RuntimeEnvironmentModel,
)
from app.infrastructure.package_inspector import extract_feature_package
from app.infrastructure.paths import AppPaths
from app.infrastructure.runtime_permissions import (
    RuntimePermissionError,
    prepare_app_host_root,
    prepare_app_storage_root,
    prepare_runs_root,
)
from app.runner.materializer import ScriptIdentity
from app.security.config_cipher import ConfigCipher
from app.security.crypto import derive_key


logger = logging.getLogger(__name__)

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
        "set-cookie",
    }
)
_FORWARD_REQUEST_HEADERS = frozenset(
    {
        "accept",
        "accept-language",
        "content-type",
        "x-fcc-user-id",
        "x-fcc-username",
        "x-fcc-user-display-name",
        "x-fcc-user-role",
        "x-fcc-request-id",
    }
)
_MAX_PROXY_BODY_BYTES = 20 * 1024 * 1024
_SAFE_FEATURE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class AppHostError(RuntimeError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(slots=True)
class _WarmWorker:
    customer_feature_id: str
    state_fingerprint: str
    work_dir: Path
    process: subprocess.Popen[bytes]
    mode: str
    socket_path: str | None
    host: str | None
    port: int | None
    worker_token: str
    last_used_monotonic: float = field(default_factory=time.monotonic)
    in_flight: int = 0
    retired: bool = False
    terminated: bool = False
    drain_threads: tuple[threading.Thread, ...] = ()

    def is_alive(self) -> bool:
        return self.process.poll() is None


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 30.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class _ThreadedTCPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if hasattr(socket, "AF_UNIX"):
    class _ThreadedUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        server_name = "fcc-app-host"
        server_port = 0
else:
    _ThreadedUnixHTTPServer = None  # type: ignore[assignment]


class AppHostManager:
    """Scale-to-zero isolated mini-app process supervisor hosted inside Runner."""

    def __init__(
        self,
        *,
        database: Database,
        settings: SettingsService,
        paths: AppPaths,
        config_cipher: ConfigCipher,
        instance_key: bytes,
        script_identity: ScriptIdentity,
        web_gid: int | None = None,
    ) -> None:
        self.database = database
        self.settings = settings
        self.paths = paths
        self.config_cipher = config_cipher
        self.auth_token = derive_key(instance_key, b"app-host-ipc").hex()
        self.script_identity = script_identity
        self.web_gid = web_gid
        self.workers_root = (paths.temp_dir / "app-workers").resolve()
        self._lock = threading.RLock()
        self._spawn_locks: dict[str, threading.Lock] = {}
        self._workers: OrderedDict[str, _WarmWorker] = OrderedDict()
        self._retiring: dict[int, _WarmWorker] = {}
        self._server: Any = None
        self._server_thread: threading.Thread | None = None
        self._started = False
        self._shutting_down = False
        self._socket_file: Path | None = None
        self.endpoint_info: dict[str, Any] | None = None

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._shutting_down = False
            self._prepare_roots()
            self._cleanup_stale_worker_dirs()
            handler_cls = self._build_handler()
            socket_path = self.paths.app_host_dir / "host.sock"
            use_unix = (
                os.name != "nt"
                and _ThreadedUnixHTTPServer is not None
                and len(str(socket_path).encode("utf-8")) <= 95
            )
            if use_unix:
                socket_path.unlink(missing_ok=True)
                server = _ThreadedUnixHTTPServer(str(socket_path), handler_cls)
                if self.web_gid is not None:
                    os.chown(socket_path, 0, self.web_gid)
                    os.chmod(socket_path, 0o660)
                else:
                    os.chmod(socket_path, 0o600)
                self._socket_file = socket_path
                endpoint = {
                    "mode": "unix",
                    "socketPath": str(socket_path),
                    "pid": os.getpid(),
                    "startedAt": int(time.time()),
                }
            else:
                server = _ThreadedTCPServer(("127.0.0.1", 0), handler_cls)
                port = int(server.server_address[1])
                endpoint = {
                    "mode": "tcp",
                    "host": "127.0.0.1",
                    "port": port,
                    "pid": os.getpid(),
                    "startedAt": int(time.time()),
                }
            self._server = server
            self._server_thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.25},
                name="fcc-app-host",
                daemon=True,
            )
            self._server_thread.start()
            self._write_endpoint_descriptor(endpoint)
            self.endpoint_info = endpoint
            self._started = True
            logger.info("微应用宿主已启动：%s", endpoint["mode"])

    def shutdown(self) -> None:
        with self._lock:
            if not self._started:
                return
            self._shutting_down = True
            server = self._server
            thread = self._server_thread
            self._server = None
            self._server_thread = None
            workers = list(self._workers.values())
            retiring = list(self._retiring.values())
            self._workers.clear()
            self._retiring.clear()
            self._started = False
            self.endpoint_info = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except OSError:
                pass
        if thread is not None:
            thread.join(timeout=3)
        for worker in (*workers, *retiring):
            self._terminate_worker(worker)
        (self.paths.app_host_dir / "endpoint.json").unlink(missing_ok=True)
        if self._socket_file is not None:
            self._socket_file.unlink(missing_ok=True)
            self._socket_file = None

    def reap_idle(self) -> None:
        idle_limit = self.settings.app_host().idle_timeout_seconds
        now = time.monotonic()
        expired: list[_WarmWorker] = []
        with self._lock:
            for feature_id, worker in list(self._workers.items()):
                if not worker.is_alive() or (
                    worker.in_flight == 0 and (now - worker.last_used_monotonic) >= idle_limit
                ):
                    expired.append(self._workers.pop(feature_id))
        for worker in expired:
            self._retire_or_terminate(worker)

    def invalidate(self, customer_feature_id: str) -> bool:
        worker: _WarmWorker | None = None
        with self._lock:
            worker = self._workers.pop(customer_feature_id, None)
        if worker is not None:
            self._retire_or_terminate(worker)
            return True
        return False

    def purge_storage(self, customer_feature_id: str) -> bool:
        """Stop any warm worker (waiting briefly for in-flight requests) and delete customer app storage."""
        if not _SAFE_FEATURE_ID.fullmatch(customer_feature_id):
            raise AppHostError(400, "INVALID_FEATURE_ID", "客户功能标识无效")
        worker: _WarmWorker | None = None
        with self._lock:
            worker = self._workers.pop(customer_feature_id, None)
            if worker is not None:
                worker.retired = True
        if worker is not None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with self._lock:
                    if worker.in_flight <= 0:
                        break
                time.sleep(0.05)
            self._terminate_worker(worker)
        storage_root = self.paths.app_storage_dir.resolve()
        target = (storage_root / customer_feature_id).resolve()
        if target.parent != storage_root or target.is_symlink() or not target.exists():
            return False
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()

    def active_worker_count(self) -> int:
        with self._lock:
            return sum(1 for worker in self._workers.values() if worker.is_alive())

    def proxy_request(
        self,
        *,
        customer_feature_id: str,
        state_fingerprint: str,
        method: str,
        target_path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        app_settings = self.settings.app_host()
        worker = self._acquire_worker(customer_feature_id, state_fingerprint, app_settings.max_warm_workers)
        timeout = float(app_settings.request_timeout_seconds)
        forward_headers = {
            key: value for key, value in headers.items() if key.lower() in _FORWARD_REQUEST_HEADERS
        }
        forward_headers["X-FCC-Worker-Token"] = worker.worker_token
        if body:
            forward_headers["Content-Length"] = str(len(body))
        try:
            connection: http.client.HTTPConnection
            if worker.mode == "unix" and worker.socket_path:
                connection = _UnixHTTPConnection(worker.socket_path, timeout=timeout)
            else:
                assert worker.host and worker.port
                connection = http.client.HTTPConnection(worker.host, worker.port, timeout=timeout)
            try:
                connection.request(method, target_path, body=body if body else None, headers=forward_headers)
                response = connection.getresponse()
                response_body = response.read(_MAX_PROXY_BODY_BYTES + 1)
                if len(response_body) > _MAX_PROXY_BODY_BYTES:
                    raise AppHostError(502, "APP_RESPONSE_TOO_LARGE", "微应用响应体超过平台限制")
                response_headers = [
                    (key, value)
                    for key, value in response.getheaders()
                    if key.lower() not in _HOP_BY_HOP_HEADERS
                ]
                return response.status, response_headers, response_body
            finally:
                connection.close()
        except TimeoutError as exc:
            raise AppHostError(504, "APP_REQUEST_TIMEOUT", "微应用请求处理超时") from exc
        except (OSError, http.client.HTTPException) as exc:
            if not worker.is_alive():
                self._evict_worker_if_same(customer_feature_id, worker)
            raise AppHostError(502, "APP_WORKER_UNAVAILABLE", "微应用进程不可用，请重试") from exc
        finally:
            self._release_worker(worker)

    def _evict_worker_if_same(self, customer_feature_id: str, worker: _WarmWorker) -> None:
        evicted: _WarmWorker | None = None
        with self._lock:
            if self._workers.get(customer_feature_id) is worker:
                evicted = self._workers.pop(customer_feature_id, None)
        if evicted is not None:
            self._retire_or_terminate(evicted)

    def _feature_spawn_lock(self, customer_feature_id: str) -> threading.Lock:
        with self._lock:
            lock = self._spawn_locks.get(customer_feature_id)
            if lock is None:
                lock = threading.Lock()
                self._spawn_locks[customer_feature_id] = lock
            return lock

    def _acquire_worker(
        self,
        customer_feature_id: str,
        state_fingerprint: str,
        max_warm_workers: int,
    ) -> _WarmWorker:
        # Fast path: reuse healthy matching warm worker under global lock.
        with self._lock:
            if self._shutting_down:
                raise AppHostError(503, "APP_HOST_STOPPING", "微应用宿主正在停止")
            existing = self._workers.get(customer_feature_id)
            if existing is not None and existing.is_alive() and existing.state_fingerprint == state_fingerprint:
                existing.last_used_monotonic = time.monotonic()
                existing.in_flight += 1
                self._workers.move_to_end(customer_feature_id)
                return existing

        # Slow path: serialize spawn per customer_feature_id so concurrent cold requests share one worker.
        with self._feature_spawn_lock(customer_feature_id):
            evicted: list[_WarmWorker] = []
            with self._lock:
                if self._shutting_down:
                    raise AppHostError(503, "APP_HOST_STOPPING", "微应用宿主正在停止")
                existing = self._workers.get(customer_feature_id)
                if existing is not None:
                    if existing.is_alive() and existing.state_fingerprint == state_fingerprint:
                        existing.last_used_monotonic = time.monotonic()
                        existing.in_flight += 1
                        self._workers.move_to_end(customer_feature_id)
                        return existing
                    evicted.append(self._workers.pop(customer_feature_id))
                while len(self._workers) >= max_warm_workers:
                    idle_key = next((key for key, item in self._workers.items() if item.in_flight == 0), None)
                    if idle_key is not None:
                        evicted.append(self._workers.pop(idle_key))
                    else:
                        _, oldest = self._workers.popitem(last=False)
                        evicted.append(oldest)
            for old in evicted:
                self._retire_or_terminate(old)

            worker = self._spawn_worker(customer_feature_id, state_fingerprint)
            with self._lock:
                if self._shutting_down:
                    should_kill = True
                else:
                    should_kill = False
                    worker.in_flight = 1
                    worker.last_used_monotonic = time.monotonic()
                    self._workers[customer_feature_id] = worker
                    self._workers.move_to_end(customer_feature_id)
            if should_kill:
                self._terminate_worker(worker)
                raise AppHostError(503, "APP_HOST_STOPPING", "微应用宿主正在停止")
            return worker

    def _release_worker(self, worker: _WarmWorker) -> None:
        terminate_now = False
        with self._lock:
            worker.in_flight = max(0, worker.in_flight - 1)
            worker.last_used_monotonic = time.monotonic()
            if worker.retired and worker.in_flight == 0:
                self._retiring.pop(id(worker), None)
                terminate_now = True
        if terminate_now:
            self._terminate_worker(worker)

    def _retire_or_terminate(self, worker: _WarmWorker) -> None:
        terminate_now = False
        with self._lock:
            worker.retired = True
            if worker.in_flight == 0:
                self._retiring.pop(id(worker), None)
                terminate_now = True
            else:
                self._retiring[id(worker)] = worker
        if terminate_now:
            self._terminate_worker(worker)

    def _spawn_worker(self, customer_feature_id: str, state_fingerprint: str) -> _WarmWorker:
        with self.database.session() as db:
            feature = db.get(CustomerFeatureModel, customer_feature_id)
            if feature is None or feature.is_deleted:
                raise AppHostError(404, "CUSTOMER_FEATURE_NOT_FOUND", "客户功能不存在或已删除")
            if not feature.is_enabled or feature.status != "ACTIVE":
                raise AppHostError(409, "FEATURE_NOT_ACTIVE", "该应用功能尚未处于可用状态")
            customer = db.get(CustomerModel, feature.customer_id)
            if customer is None or not customer.is_active:
                raise AppHostError(404, "CUSTOMER_NOT_AVAILABLE", "客户不存在或已停用")
            version = db.scalar(
                select(FeatureVersionModel)
                .options(undefer(FeatureVersionModel.package_blob))
                .where(FeatureVersionModel.id == feature.feature_version_id)
            )
            if version is None or version.status != "READY":
                raise AppHostError(409, "FEATURE_VERSION_NOT_READY", "功能依赖尚未准备完成")
            if not version.app_schema_json:
                raise AppHostError(409, "FEATURE_HAS_NO_APP", "该功能未声明微应用页面")
            app_schema = json.loads(version.app_schema_json)
            server_entrypoint = app_schema.get("server_entrypoint")
            if not server_entrypoint:
                raise AppHostError(404, "APP_BACKEND_DISABLED", "该微应用为纯静态页面，未提供后端接口")
            if hashlib.sha256(version.package_blob).digest() != version.package_sha256:
                raise AppHostError(500, "PACKAGE_INTEGRITY_FAILED", "功能包内容校验失败")

            config_schema = json.loads(version.config_schema_json)
            stored_rows = {
                row.config_key: row
                for row in db.scalars(
                    select(FeatureConfigValueModel).where(FeatureConfigValueModel.customer_feature_id == feature.id)
                )
            }
            config: dict[str, Any] = {}
            secret_keys: list[str] = []
            missing: list[str] = []
            for key, spec in config_schema.items():
                row = stored_rows.get(key)
                if spec["type"] == "secret":
                    secret_keys.append(key)
                    if row is None or not row.encrypted_value:
                        if spec.get("required"):
                            missing.append(key)
                        continue
                    config[key] = self.config_cipher.decrypt(feature.id, key, row.encrypted_value).decode("utf-8")
                elif row is not None and row.value_json is not None:
                    config[key] = json.loads(row.value_json)
                elif "default" in spec:
                    config[key] = spec["default"]
                elif spec.get("required"):
                    missing.append(key)
                else:
                    config[key] = None
            if missing:
                raise AppHostError(409, "FEATURE_CONFIG_INCOMPLETE", "功能仍有必填配置未设置")

            data_schema = json.loads(version.data_source_schema_json) if version.data_source_schema_json else None
            data_source = None
            if feature.current_data_source_revision_id:
                data_source = db.scalar(
                    select(CustomerFeatureDataSourceRevisionModel)
                    .options(undefer(CustomerFeatureDataSourceRevisionModel.content))
                    .where(CustomerFeatureDataSourceRevisionModel.id == feature.current_data_source_revision_id)
                )
                if data_source is None or data_source.customer_feature_id != feature.id:
                    raise AppHostError(409, "DATA_SOURCE_SNAPSHOT_INVALID", "当前数据源记录无效")
                if hashlib.sha256(data_source.content).digest() != data_source.sha256:
                    raise AppHostError(500, "DATA_SOURCE_INTEGRITY_FAILED", "数据源内容校验失败")
            if data_schema and data_schema.get("required") and data_source is None:
                raise AppHostError(409, "DATA_SOURCE_REQUIRED", "功能需要先上传数据源")

            environment_path = None
            if version.runtime_environment_id:
                environment = db.get(RuntimeEnvironmentModel, version.runtime_environment_id)
                if environment is None or environment.status != "READY" or not environment.environment_path:
                    raise AppHostError(409, "FEATURE_ENVIRONMENT_NOT_READY", "功能依赖环境不可用")
                environment_path = environment.environment_path

            storage_schema = json.loads(version.storage_schema_json) if version.storage_schema_json else None
            package_blob = bytes(version.package_blob)
            package_filename = version.package_filename
            customer_id = feature.customer_id
            customer_name = customer.name
            definition_id = feature.feature_definition_id
            version_id = version.id
            version_number = version.version_number

        work_dir = (self.workers_root / f"{customer_feature_id}-{secrets.token_hex(4)}").resolve()
        if work_dir.parent != self.workers_root:
            raise AppHostError(500, "APP_WORK_DIR_INVALID", "微应用工作目录无效")
        package_dir = work_dir / "package"
        package_dir.mkdir(parents=True, mode=0o700)
        process: subprocess.Popen[bytes] | None = None
        try:
            try:
                extract_feature_package(package_filename, package_blob, package_dir)
            except ValidationError as exc:
                raise AppHostError(500, "PACKAGE_EXTRACT_FAILED", "微应用功能包解包失败") from exc

            data_source_path: Path | None = None
            if data_source is not None and data_schema and isinstance(data_schema.get("filename"), str):
                parts = PurePosixPath(data_schema["filename"]).parts
                target = (package_dir / Path(*parts)).resolve()
                if not target.is_relative_to(package_dir.resolve()):
                    raise AppHostError(500, "DATA_SOURCE_PATH_INVALID", "数据源声明路径越界")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data_source.content)
                data_source_path = target

            storage_dir: Path | None = None
            if storage_schema and storage_schema.get("enabled"):
                storage_dir = self._prepare_storage_dir(customer_feature_id)

            sdk_dir = Path(__file__).parents[1] / "sdk"
            shutil.copyfile(sdk_dir / "runtime.py", work_dir / "_fcc_runtime.py")
            shutil.copyfile(sdk_dir / "mini_app.py", work_dir / "_fcc_mini_app.py")
            shutil.copyfile(sdk_dir / "app_bootstrap.py", work_dir / "_fcc_app_bootstrap.py")
            shim_dir = work_dir / "app" / "sdk"
            shim_dir.mkdir(parents=True)
            (work_dir / "app" / "__init__.py").write_text("", encoding="utf-8")
            (shim_dir / "__init__.py").write_text(
                "from _fcc_runtime import FeatureCancelled, FeatureContext\n"
                "from _fcc_mini_app import AppContext, AppHttpError, AppRequest, AppResponse, MiniApp\n"
                "__all__ = [\n"
                "    'AppContext', 'AppHttpError', 'AppRequest', 'AppResponse',\n"
                "    'FeatureCancelled', 'FeatureContext', 'MiniApp',\n"
                "]\n",
                encoding="utf-8",
                newline="\n",
            )
            (work_dir / "home").mkdir(exist_ok=True)
            (work_dir / "tmp").mkdir(exist_ok=True)

            worker_socket = work_dir / "w.sock"
            listen_mode = (
                "unix"
                if os.name != "nt" and hasattr(socket, "AF_UNIX") and len(str(worker_socket).encode("utf-8")) <= 95
                else "tcp"
            )
            worker_token = secrets.token_urlsafe(24)
            timezone_name = self.settings.timezone_name()
            input_file = work_dir / "input.json"
            input_file.write_text(
                json.dumps(
                    {
                        "customerId": customer_id,
                        "customerName": customer_name,
                        "customerFeatureId": customer_feature_id,
                        "definitionId": definition_id,
                        "versionId": version_id,
                        "versionNumber": version_number,
                        "serverEntrypoint": server_entrypoint,
                        "config": config,
                        "secretKeys": secret_keys,
                        "packageDir": str(package_dir),
                        "dataSourcePath": str(data_source_path) if data_source_path else None,
                        "storageDir": str(storage_dir) if storage_dir else None,
                        "timezone": timezone_name,
                        "listenMode": listen_mode,
                        "socketPath": str(worker_socket),
                        "workerToken": worker_token,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
                newline="\n",
            )

            python_executable = self._python_executable(environment_path)
            self._secure_tree(work_dir)
            command = [
                str(python_executable),
                "-u",
                "-B",
                str(work_dir / "_fcc_app_bootstrap.py"),
                str(input_file),
            ]
            identity_options: dict[str, Any] = {}
            if os.name != "nt" and self.script_identity.uid is not None and self.script_identity.gid is not None:
                identity_options = {
                    "user": self.script_identity.uid,
                    "group": self.script_identity.gid,
                    "extra_groups": [],
                }
            process = subprocess.Popen(
                command,
                cwd=package_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._sanitized_environment(work_dir, timezone_name),
                close_fds=True,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                **identity_options,
            )
            assert process.stdout is not None and process.stderr is not None
            ready_result: dict[str, Any] = {}
            ready_event = threading.Event()

            def read_ready_and_drain_stdout() -> None:
                try:
                    first_line = process.stdout.readline(16_384)
                    if first_line:
                        try:
                            parsed = json.loads(first_line.decode("utf-8", errors="replace").strip())
                            if isinstance(parsed, dict):
                                ready_result.update(parsed)
                        except json.JSONDecodeError:
                            pass
                    ready_event.set()
                    while chunk := process.stdout.readline(16_384):
                        text = chunk.decode("utf-8", errors="replace").strip()
                        if text:
                            logger.info("mini-app[%s] stdout: %s", customer_feature_id[:8], text[:500])
                finally:
                    ready_event.set()
                    process.stdout.close()

            def drain_stderr() -> None:
                try:
                    while chunk := process.stderr.readline(16_384):
                        text = chunk.decode("utf-8", errors="replace").strip()
                        if text:
                            logger.warning("mini-app[%s] stderr: %s", customer_feature_id[:8], text[:1_000])
                finally:
                    process.stderr.close()

            t_out = threading.Thread(target=read_ready_and_drain_stdout, daemon=True)
            t_err = threading.Thread(target=drain_stderr, daemon=True)
            t_out.start()
            t_err.start()

            if not ready_event.wait(timeout=15.0) or not ready_result.get("ready"):
                raise AppHostError(502, "APP_WORKER_START_FAILED", "微应用进程启动失败，请查看 Runner 程序日志")
        except BaseException:
            if process is not None:
                self._kill_process(process)
            shutil.rmtree(work_dir, ignore_errors=True)
            raise

        return _WarmWorker(
            customer_feature_id=customer_feature_id,
            state_fingerprint=state_fingerprint,
            work_dir=work_dir,
            process=process,
            mode=str(ready_result.get("mode", "tcp")),
            socket_path=ready_result.get("socketPath"),
            host=ready_result.get("host"),
            port=ready_result.get("port"),
            worker_token=worker_token,
            drain_threads=(t_out, t_err),
        )

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        manager = self

        class _AppHostRequestHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return None

            def log_error(self, format: str, *args: Any) -> None:
                logger.warning("app-host HTTP error: " + format, *args)

            def address_string(self) -> str:
                if isinstance(self.client_address, tuple) and self.client_address:
                    return str(self.client_address[0])
                return "unix"

            def _verify_auth(self) -> bool:
                supplied = self.headers.get("X-FCC-Host-Auth", "")
                if not hmac.compare_digest(supplied, manager.auth_token):
                    self._send_json(403, {"error": {"code": "HOST_UNAUTHORIZED", "message": "Forbidden", "details": {}}})
                    return False
                return True

            def _handle_any(self) -> None:
                if not self._verify_auth():
                    return
                split = urlsplit(self.path)
                path = split.path
                if self.command == "GET" and path == "/_internal/health":
                    self._send_json(200, {"status": "ok", "warmWorkers": manager.active_worker_count()})
                    return
                if self.command == "POST" and path.startswith("/_internal/invalidate/"):
                    feature_id = path.removeprefix("/_internal/invalidate/").strip("/")
                    if not _SAFE_FEATURE_ID.fullmatch(feature_id):
                        self._send_json(400, {"error": {"code": "INVALID_FEATURE_ID", "message": "无效标识", "details": {}}})
                        return
                    stopped = manager.invalidate(feature_id)
                    self._send_json(200, {"invalidated": stopped})
                    return
                if self.command == "POST" and path.startswith("/_internal/purge-storage/"):
                    feature_id = path.removeprefix("/_internal/purge-storage/").strip("/")
                    if not _SAFE_FEATURE_ID.fullmatch(feature_id):
                        self._send_json(400, {"error": {"code": "INVALID_FEATURE_ID", "message": "无效标识", "details": {}}})
                        return
                    try:
                        cleared = manager.purge_storage(feature_id)
                    except AppHostError as exc:
                        self._send_json(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": {}}})
                        return
                    self._send_json(200, {"storageCleared": cleared})
                    return
                if path.startswith("/_internal/proxy/"):
                    remainder = path.removeprefix("/_internal/proxy/")
                    parts = remainder.split("/", 1)
                    customer_feature_id = parts[0]
                    if not _SAFE_FEATURE_ID.fullmatch(customer_feature_id):
                        self._send_json(400, {"error": {"code": "INVALID_FEATURE_ID", "message": "无效标识", "details": {}}})
                        return
                    subpath = "/" + parts[1] if len(parts) > 1 else "/"
                    if split.query:
                        target_path = f"{subpath}?{split.query}"
                    else:
                        target_path = subpath
                    fingerprint = self.headers.get("X-FCC-State-Fingerprint", "")
                    try:
                        content_length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        self._send_json(400, {"error": {"code": "INVALID_CONTENT_LENGTH", "message": "请求长度无效", "details": {}}})
                        return
                    if content_length < 0 or content_length > _MAX_PROXY_BODY_BYTES:
                        self._send_json(413, {"error": {"code": "PAYLOAD_TOO_LARGE", "message": "请求过大", "details": {}}})
                        return
                    body = self.rfile.read(content_length) if content_length > 0 else b""
                    try:
                        status, resp_headers, resp_body = manager.proxy_request(
                            customer_feature_id=customer_feature_id,
                            state_fingerprint=fingerprint,
                            method=self.command,
                            target_path=target_path,
                            headers={key: value for key, value in self.headers.items()},
                            body=body,
                        )
                    except AppHostError as exc:
                        self._send_json(
                            exc.status,
                            {"error": {"code": exc.code, "message": exc.message, "details": {}}},
                        )
                        return
                    self.send_response(status)
                    for key, value in resp_headers:
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(resp_body)
                    return
                self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "Not Found", "details": {}}})

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = _handle_any
            do_POST = _handle_any
            do_PUT = _handle_any
            do_PATCH = _handle_any
            do_DELETE = _handle_any
            do_HEAD = _handle_any
            do_OPTIONS = _handle_any

        return _AppHostRequestHandler

    def _prepare_roots(self) -> None:
        if self.script_identity.gid is not None:
            prepare_runs_root(self.workers_root, self.script_identity.gid)
        else:
            self.workers_root.mkdir(parents=True, exist_ok=True)
        if self.web_gid is not None:
            prepare_app_host_root(self.paths.app_host_dir, self.web_gid)
        else:
            self.paths.app_host_dir.mkdir(parents=True, exist_ok=True)

    def _cleanup_stale_worker_dirs(self) -> None:
        if not self.workers_root.is_dir():
            return
        for child in list(self.workers_root.iterdir()):
            if child.is_symlink():
                child.unlink(missing_ok=True)
            elif child.is_dir():
                shutil.rmtree(child, ignore_errors=True)

    def _prepare_storage_dir(self, customer_feature_id: str) -> Path:
        storage_root = self.paths.app_storage_dir.resolve()
        if self.script_identity.gid is None:
            storage_root.mkdir(parents=True, exist_ok=True)
        else:
            try:
                prepare_app_storage_root(storage_root, self.script_identity.gid)
            except RuntimePermissionError as exc:
                raise AppHostError(500, "APP_STORAGE_PERMISSION_ERROR", "无法准备私有存储根目录") from exc
        storage_dir = (storage_root / customer_feature_id).resolve()
        if storage_dir.parent != storage_root:
            raise AppHostError(500, "APP_STORAGE_INVALID", "私有存储目录无效")
        if storage_dir.is_symlink():
            raise AppHostError(500, "APP_STORAGE_INVALID", "私有存储目录不能是符号链接")
        storage_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(storage_dir, 0o700)
            if self.script_identity.uid is not None and self.script_identity.gid is not None:
                os.chown(storage_dir, self.script_identity.uid, self.script_identity.gid)
        except OSError as exc:
            raise AppHostError(500, "APP_STORAGE_PERMISSION_ERROR", "无法设置私有存储目录权限") from exc
        return storage_dir

    def _write_endpoint_descriptor(self, endpoint: dict[str, Any]) -> None:
        target = self.paths.app_host_dir / "endpoint.json"
        temp = target.with_suffix(".json.tmp")
        temp.write_text(json.dumps(endpoint, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
        if self.web_gid is not None:
            os.chown(temp, 0, self.web_gid)
            os.chmod(temp, 0o640)
        os.replace(temp, target)

    def _python_executable(self, environment_path: str | None) -> Path:
        if not environment_path:
            return Path(sys.executable).resolve()
        environment = Path(environment_path).resolve()
        allowed_root = (self.paths.runtime_cache / "environments").resolve()
        if not environment.is_relative_to(allowed_root):
            raise AppHostError(500, "ENVIRONMENT_PATH_INVALID", "依赖环境路径不在平台缓存目录内")
        executable = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not executable.is_file():
            raise AppHostError(500, "ENVIRONMENT_PYTHON_MISSING", "依赖环境的 Python 解释器不存在")
        return executable

    def _secure_tree(self, root: Path) -> None:
        for path in [root, *root.rglob("*")]:
            try:
                os.chmod(path, 0o700 if path.is_dir() else 0o600)
                if self.script_identity.uid is not None and self.script_identity.gid is not None:
                    os.chown(path, self.script_identity.uid, self.script_identity.gid)
            except OSError as exc:
                raise AppHostError(500, "APP_WORK_DIR_PERMISSION_ERROR", "无法设置微应用工作目录权限") from exc

    @staticmethod
    def _sanitized_environment(work_dir: Path, timezone_name: str) -> dict[str, str]:
        environment = {
            "PYTHONUTF8": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONNOUSERSITE": "1",
            "HOME": str(work_dir / "home"),
            "TMPDIR": str(work_dir / "tmp"),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "TZ": timezone_name,
        }
        if os.name == "nt":
            for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "PATH"):
                if value := os.environ.get(key):
                    environment[key] = value
        return environment

    def _terminate_worker(self, worker: _WarmWorker) -> None:
        with self._lock:
            if worker.terminated:
                return
            worker.terminated = True
            self._retiring.pop(id(worker), None)
        self._kill_process(worker.process)
        for thread in worker.drain_threads:
            thread.join(timeout=1.5)
        shutil.rmtree(worker.work_dir, ignore_errors=True)

    @staticmethod
    def _kill_process(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        try:
            if os.name == "nt":
                process.terminate()
            else:
                os.killpg(process.pid, 15)
        except OSError:
            pass
        try:
            process.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            else:
                os.killpg(process.pid, 9)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
