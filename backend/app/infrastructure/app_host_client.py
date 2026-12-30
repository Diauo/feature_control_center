from __future__ import annotations

import http.client
import json
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from app.application.errors import ApplicationError
from app.infrastructure.paths import AppPaths
from app.security.crypto import derive_key


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 30.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


@dataclass(frozen=True, slots=True)
class ProxiedResponse:
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    active_version_id: str = ""


class AppHostClient:
    """Internal HTTP client used by Web to communicate with Runner's AppHostManager."""

    def __init__(self, paths: AppPaths, instance_key: bytes) -> None:
        self.paths = paths
        self.auth_token = derive_key(instance_key, b"app-host-ipc").hex()

    def proxy(
        self,
        *,
        customer_feature_id: str,
        state_fingerprint: str,
        method: str,
        subpath: str,
        query_string: str,
        headers: dict[str, str],
        body: bytes,
        timeout_seconds: int = 30,
    ) -> ProxiedResponse:
        endpoint = self._read_endpoint()
        encoded_subpath = quote(subpath.lstrip("/"), safe="/:@!$&'()*+,;=-._~")
        target = f"/_internal/proxy/{quote(customer_feature_id, safe='')}/{encoded_subpath}"
        if query_string:
            if any(ord(ch) < 33 or ord(ch) > 126 for ch in query_string):
                query_string = quote(query_string, safe="=&%:@!$'()*+,;/-._~?")
            target = f"{target}?{query_string}"
        outbound = dict(headers)
        outbound["X-FCC-Host-Auth"] = self.auth_token
        outbound["X-FCC-State-Fingerprint"] = state_fingerprint
        if body:
            outbound["Content-Length"] = str(len(body))
        return self._request(endpoint, method, target, outbound, body, timeout=float(timeout_seconds + 5))

    def invalidate(self, customer_feature_id: str) -> None:
        try:
            endpoint = self._read_endpoint()
        except ApplicationError:
            return
        try:
            self._request(
                endpoint,
                "POST",
                f"/_internal/invalidate/{quote(customer_feature_id, safe='')}",
                {"X-FCC-Host-Auth": self.auth_token},
                b"",
                timeout=3.0,
            )
        except ApplicationError:
            return

    def purge_storage(self, customer_feature_id: str) -> bool | None:
        """Ask Runner (root on Linux) to stop any worker and remove private storage.

        Returns True/False if Runner handled the request, or None if Runner is offline.
        """
        try:
            endpoint = self._read_endpoint()
        except ApplicationError:
            return None
        try:
            response = self._request(
                endpoint,
                "POST",
                f"/_internal/purge-storage/{quote(customer_feature_id, safe='')}",
                {"X-FCC-Host-Auth": self.auth_token},
                b"",
                timeout=10.0,
            )
            if response.status == 200:
                payload = json.loads(response.body.decode("utf-8", errors="replace"))
                return bool(payload.get("storageCleared", False))
            return None
        except (ApplicationError, ValueError, json.JSONDecodeError):
            return None

    def _read_endpoint(self) -> dict[str, Any]:
        descriptor = self.paths.app_host_dir / "endpoint.json"
        if not descriptor.is_file():
            raise ApplicationError(
                "APP_HOST_UNAVAILABLE",
                "微应用运行宿主未在线，请确认 Runner 服务正在运行",
                status=503,
            )
        try:
            data = json.loads(descriptor.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ApplicationError(
                "APP_HOST_UNAVAILABLE",
                "无法读取微应用宿主状态，请确认 Runner 服务正常",
                status=503,
            ) from exc
        if not isinstance(data, dict) or data.get("mode") not in {"unix", "tcp"}:
            raise ApplicationError("APP_HOST_UNAVAILABLE", "微应用宿主配置无效", status=503)
        return data

    def _request(
        self,
        endpoint: dict[str, Any],
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes,
        *,
        timeout: float,
    ) -> ProxiedResponse:
        try:
            connection: http.client.HTTPConnection
            if endpoint["mode"] == "unix":
                connection = _UnixHTTPConnection(str(endpoint["socketPath"]), timeout=timeout)
            else:
                connection = http.client.HTTPConnection(
                    str(endpoint["host"]),
                    int(endpoint["port"]),
                    timeout=timeout,
                )
            try:
                connection.request(method, target, body=body if body else None, headers=headers)
                response = connection.getresponse()
                data = response.read()
                resp_headers = list(response.getheaders())
                return ProxiedResponse(status=response.status, headers=resp_headers, body=data)
            finally:
                connection.close()
        except TimeoutError as exc:
            raise ApplicationError("APP_REQUEST_TIMEOUT", "微应用响应超时", status=504) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise ApplicationError(
                "APP_HOST_UNAVAILABLE",
                "无法连接微应用宿主，请确认 Runner 服务正在运行",
                status=503,
            ) from exc
