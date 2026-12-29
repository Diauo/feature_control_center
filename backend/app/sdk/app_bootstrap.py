from __future__ import annotations

import hmac
import importlib.util
import json
import os
import signal
import socket
import socketserver
import sys
import threading
import traceback
from pathlib import Path
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

try:
    from .mini_app import AppContext
except ImportError:  # Copied into isolated worker directory by AppHost.
    from _fcc_mini_app import AppContext


def _load_feature(package_dir: Path):
    entry = package_dir / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "feature_package",
        entry,
        submodule_search_locations=[str(package_dir)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载微应用入口模块")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    sys.path.insert(0, str(package_dir))
    spec.loader.exec_module(module)
    return module


def _wrap_token_auth(wsgi_app: Any, worker_token: str):
    def middleware(environ: dict[str, Any], start_response):
        supplied = str(environ.pop("HTTP_X_FCC_WORKER_TOKEN", ""))
        if not hmac.compare_digest(supplied, worker_token):
            body = b'{"error":{"code":"WORKER_UNAUTHORIZED","message":"Unauthorized","details":{}}}'
            start_response(
                "403 Forbidden",
                [("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(len(body)))],
            )
            return [body]
        return wsgi_app(environ, start_response)

    return middleware


class _QuietWSGIHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return None

    def address_string(self) -> str:
        if isinstance(self.client_address, tuple) and self.client_address:
            return str(self.client_address[0])
        return "127.0.0.1"

    def get_environ(self) -> dict[str, Any]:
        if not isinstance(self.client_address, tuple) or len(self.client_address) < 2:
            self.client_address = ("127.0.0.1", 0)
        return super().get_environ()


class _ThreadedTCPWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


if hasattr(socket, "AF_UNIX"):
    class _ThreadedUnixWSGIServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        application: Any = None
        server_name: str = "fcc-app-worker"
        server_port: int = 0

        def server_bind(self) -> None:
            super().server_bind()
            self.setup_environ()

        def setup_environ(self) -> None:
            env = self.base_environ = {}
            env["SERVER_NAME"] = self.server_name
            env["GATEWAY_INTERFACE"] = "CGI/1.1"
            env["SERVER_PORT"] = str(self.server_port)
            env["REMOTE_HOST"] = ""
            env["CONTENT_LENGTH"] = ""
            env["SCRIPT_NAME"] = ""

        def get_app(self):
            return self.application

        def set_app(self, application) -> None:
            self.application = application
else:
    _ThreadedUnixWSGIServer = None  # type: ignore[assignment]


def main() -> int:
    if len(sys.argv) != 2:
        print("App worker 启动参数无效", file=sys.stderr, flush=True)
        return 2
    input_file = Path(sys.argv[1]).resolve()
    payload = json.loads(input_file.read_text(encoding="utf-8"))

    context = AppContext(
        customer_id=payload["customerId"],
        customer_name=payload["customerName"],
        feature_id=payload["customerFeatureId"],
        definition_id=payload["definitionId"],
        version_id=payload["versionId"],
        version_number=int(payload["versionNumber"]),
        config=payload["config"],
        secret_keys=set(payload["secretKeys"]),
        data_source_path=payload.get("dataSourcePath"),
        storage_dir=payload.get("storageDir"),
        timezone=payload.get("timezone", "UTC"),
    )

    try:
        module = _load_feature(Path(payload["packageDir"]).resolve())
        factory = getattr(module, payload["serverEntrypoint"], None)
        if not callable(factory):
            raise RuntimeError(f"微应用入口 {payload['serverEntrypoint']} 不存在或不可调用")
        wsgi_app = factory(context)
        if not callable(wsgi_app):
            raise RuntimeError("微应用入口函数必须返回可调用的 WSGI 应用")
        secured = _wrap_token_auth(wsgi_app, str(payload["workerToken"]))

        listen_mode = payload.get("listenMode", "tcp")
        if listen_mode == "unix" and _ThreadedUnixWSGIServer is not None:
            socket_path = str(payload["socketPath"])
            try:
                os.unlink(socket_path)
            except FileNotFoundError:
                pass
            server = _ThreadedUnixWSGIServer(socket_path, _QuietWSGIHandler)
            os.chmod(socket_path, 0o600)
            server.set_app(secured)
            ready = {"ready": True, "mode": "unix", "socketPath": socket_path}
        else:
            server = _ThreadedTCPWSGIServer(("127.0.0.1", 0), _QuietWSGIHandler)
            server.set_app(secured)
            port = int(server.server_address[1])
            ready = {"ready": True, "mode": "tcp", "host": "127.0.0.1", "port": port}
    except Exception:
        traceback.print_exc(file=sys.stderr)
        print(json.dumps({"ready": False}, ensure_ascii=False), flush=True)
        return 1

    def _shutdown(_signum, _frame) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, _shutdown)

    print(json.dumps(ready, ensure_ascii=False, separators=(",", ":")), flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
