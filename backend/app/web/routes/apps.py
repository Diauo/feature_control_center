from __future__ import annotations

from flask import Blueprint, Response, g, jsonify, request, send_file

from app.application.errors import ApplicationError
from app.web.decorators import (
    request_security,
    require_auth,
    require_session_csrf,
    services,
)


blueprint = Blueprint("apps", __name__)

_APP_ASSET_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; connect-src 'self'; font-src 'self' data:; "
    "object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'"
)

_BRIDGE_JS = r"""(function () {
  var match = /^\/app-assets\/([^/]+)\/([^/]+)\//.exec(window.location.pathname);
  var customerFeatureId = match ? decodeURIComponent(match[1]) : "";
  var versionId = match ? decodeURIComponent(match[2]) : "";
  var apiBase = customerFeatureId ? "/api/apps/" + encodeURIComponent(customerFeatureId) + "/api" : "";
  var csrfToken = "";

  async function refreshCsrf() {
    var resp = await window.fetch("/api/auth/csrf", { credentials: "include" });
    var data = await resp.json().catch(function () { return {}; });
    if (data && data.csrfToken) csrfToken = String(data.csrfToken);
    return csrfToken;
  }

  async function rawFetch(url, options, csrf) {
    var headers = new Headers((options && options.headers) || {});
    var isFormData = typeof FormData !== "undefined" && options && options.body instanceof FormData;
    if (options && options.body && !isFormData && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    if (csrf) headers.set("X-CSRF-Token", csrf);
    return window.fetch(url, Object.assign({}, options || {}, { headers: headers, credentials: "include" }));
  }

  async function appFetch(path, options) {
    var normalized = String(path || "");
    if (!normalized.startsWith("/")) normalized = "/" + normalized;
    var url = apiBase + normalized;
    var method = String((options && options.method) || "GET").toUpperCase();
    var unsafe = ["GET", "HEAD", "OPTIONS"].indexOf(method) === -1;
    if (unsafe && !csrfToken) await refreshCsrf();
    var resp = await rawFetch(url, options, unsafe ? csrfToken : "");
    if (unsafe && resp.status === 403) {
      var cloned = await resp.clone().json().catch(function () { return {}; });
      if (cloned && cloned.error && cloned.error.code === "CSRF_INVALID") {
        await refreshCsrf();
        resp = await rawFetch(url, options, csrfToken);
      }
    }
    if (resp.status === 401 && window.parent && window.parent !== window) {
      var authBody = await resp.clone().json().catch(function () { return {}; });
      if (authBody && authBody.error && authBody.error.code === "AUTHENTICATION_REQUIRED") {
        window.parent.postMessage({ type: "fcc:auth-expired" }, window.location.origin);
      }
    }
    var activeVersionId = resp.headers.get("X-FCC-Active-Version-Id") || "";
    if (activeVersionId && versionId && activeVersionId !== versionId && window.parent && window.parent !== window) {
      window.parent.postMessage(
        { type: "fcc:version-changed", activeVersionId: activeVersionId },
        window.location.origin
      );
    }
    return resp;
  }

  async function requestJson(path, options) {
    var resp = await appFetch(path, options);
    var data = await resp.json().catch(function () { return {}; });
    if (!resp.ok) {
      var err = new Error((data && data.error && data.error.message) || "请求失败");
      err.status = resp.status;
      err.code = (data && data.error && data.error.code) || "REQUEST_FAILED";
      err.details = (data && data.error && data.error.details) || {};
      throw err;
    }
    return data;
  }

  function notify(level, title, description) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage(
        { type: "fcc:notify", level: level || "info", title: String(title || ""), description: description ? String(description) : "" },
        window.location.origin
      );
    }
  }

  var hostActionListeners = [];

  function setHostActions(actions) {
    if (!window.parent || window.parent === window) return;
    var normalized = Array.isArray(actions)
      ? actions.slice(0, 4).map(function (item) {
          return {
            id: String((item && item.id) || "").trim().slice(0, 64),
            label: String((item && item.label) || "").trim().slice(0, 24),
            icon: item && item.icon ? String(item.icon).trim().slice(0, 32) : "",
            title: item && item.title ? String(item.title).trim().slice(0, 80) : ""
          };
        }).filter(function (item) { return item.id && item.label; })
      : [];
    window.parent.postMessage({ type: "fcc:set-host-actions", actions: normalized }, window.location.origin);
  }

  function onHostAction(handler) {
    if (typeof handler !== "function") return function () {};
    hostActionListeners.push(handler);
    return function () {
      var idx = hostActionListeners.indexOf(handler);
      if (idx !== -1) hostActionListeners.splice(idx, 1);
    };
  }

  window.addEventListener("message", function (event) {
    if (event.origin !== window.location.origin || event.source !== window.parent) return;
    var payload = event.data;
    if (!payload || typeof payload !== "object" || payload.type !== "fcc:host-action") return;
    var actionId = String(payload.id || "");
    if (!actionId) return;
    for (var i = 0; i < hostActionListeners.length; i += 1) {
      try { hostActionListeners[i](actionId); } catch (_ignored) {}
    }
  });

  window.FCCApp = Object.freeze({
    customerFeatureId: customerFeatureId,
    versionId: versionId,
    apiBase: apiBase,
    fetch: appFetch,
    requestJson: requestJson,
    notify: notify,
    setHostActions: setHostActions,
    onHostAction: onHostAction,
    print: function () { window.print(); }
  });

  window.addEventListener("keydown", function (event) {
    if ((event.ctrlKey || event.metaKey) && String(event.key || "").toLowerCase() === "k") {
      event.preventDefault();
      if (window.parent && window.parent !== window) {
        window.parent.postMessage({ type: "fcc:open-palette" }, window.location.origin);
      }
    }
  });
})();
"""


@blueprint.get("/api/apps/sidebar")
@require_auth()
def list_sidebar_apps():
    scope = request.args.get("scope", "customer").strip().lower()
    customer_id = request.args.get("customerId", "").strip() or None
    if scope not in {"all", "customer"}:
        raise ApplicationError("CUSTOMER_SCOPE_INVALID", "客户范围无效", status=400)
    if scope == "customer" and customer_id is None:
        return jsonify({"items": []})
    items = services().mini_apps.list_sidebar_apps(
        g.auth,
        customer_id=None if scope == "all" else customer_id,
    )
    return jsonify({"items": items})


@blueprint.get("/api/apps/resolve/<definition_id>")
@require_auth()
def resolve_app(definition_id: str):
    customer_id = request.args.get("customerId", "").strip()
    if not customer_id:
        raise ApplicationError("CUSTOMER_REQUIRED", "请先选择一个具体客户", status=400)
    return jsonify(
        services().mini_apps.resolve_customer_app(
            g.auth,
            definition_id=definition_id,
            customer_id=customer_id,
        )
    )


@blueprint.get("/app-assets/_fcc_bridge.js")
@require_auth()
def serve_bridge_script():
    response = Response(_BRIDGE_JS, mimetype="application/javascript; charset=utf-8")
    response.headers["Cache-Control"] = "private, no-cache"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Content-Security-Policy"] = _APP_ASSET_CSP
    return response


@blueprint.get("/app-assets/<customer_feature_id>/<version_id>/")
@blueprint.get("/app-assets/<customer_feature_id>/<version_id>/<path:asset_path>")
@require_auth()
def serve_app_asset(customer_feature_id: str, version_id: str, asset_path: str = "index.html"):
    asset_file, mimetype = services().mini_apps.resolve_asset(
        g.auth,
        customer_feature_id=customer_feature_id,
        version_id=version_id,
        asset_path=asset_path,
    )
    response = send_file(asset_file, mimetype=mimetype, max_age=0)
    response.headers["Cache-Control"] = "private, no-cache"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Content-Security-Policy"] = _APP_ASSET_CSP
    return response


@blueprint.route(
    "/api/apps/<customer_feature_id>/api",
    defaults={"subpath": ""},
    methods=["GET", "HEAD", "OPTIONS"],
)
@blueprint.route(
    "/api/apps/<customer_feature_id>/api/",
    defaults={"subpath": ""},
    methods=["GET", "HEAD", "OPTIONS"],
)
@blueprint.route(
    "/api/apps/<customer_feature_id>/api/<path:subpath>",
    methods=["GET", "HEAD", "OPTIONS"],
)
@require_auth()
def proxy_app_read(customer_feature_id: str, subpath: str):
    return _proxy(customer_feature_id, subpath)


@blueprint.route(
    "/api/apps/<customer_feature_id>/api",
    defaults={"subpath": ""},
    methods=["POST", "PUT", "PATCH", "DELETE"],
)
@blueprint.route(
    "/api/apps/<customer_feature_id>/api/",
    defaults={"subpath": ""},
    methods=["POST", "PUT", "PATCH", "DELETE"],
)
@blueprint.route(
    "/api/apps/<customer_feature_id>/api/<path:subpath>",
    methods=["POST", "PUT", "PATCH", "DELETE"],
)
@require_auth()
@require_session_csrf
def proxy_app_write(customer_feature_id: str, subpath: str):
    return _proxy(customer_feature_id, subpath)


_MAX_APP_REQUEST_BODY_BYTES = 20 * 1024 * 1024


_BLOCKED_PLUGIN_RESPONSE_HEADERS = frozenset(
    {
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "set-cookie",
        "content-security-policy",
        "content-security-policy-report-only",
        "x-frame-options",
        "x-content-type-options",
        "strict-transport-security",
        "cross-origin-opener-policy",
        "cross-origin-resource-policy",
        "cross-origin-embedder-policy",
        "access-control-allow-origin",
        "access-control-allow-credentials",
        "access-control-allow-headers",
        "access-control-allow-methods",
        "clear-site-data",
        "x-fcc-active-version-id",
    }
)


def _proxy(customer_feature_id: str, subpath: str) -> Response:
    outbound_headers: dict[str, str] = {}
    for key in ("Accept", "Accept-Language", "Content-Type"):
        value = request.headers.get(key)
        if value:
            outbound_headers[key] = value
    raw_body = request.stream.read(_MAX_APP_REQUEST_BODY_BYTES + 1)
    if len(raw_body) > _MAX_APP_REQUEST_BODY_BYTES:
        raise ApplicationError("REQUEST_TOO_LARGE", "请求内容超过微应用 20 MiB 大小限制", status=413)
    proxied = services().mini_apps.proxy_api(
        g.auth,
        customer_feature_id=customer_feature_id,
        method=request.method,
        subpath=subpath,
        query_string=request.query_string.decode("ascii", errors="ignore"),
        headers=outbound_headers,
        body=raw_body,
        request_meta=request_security().metadata(request),
    )
    response = Response(proxied.body, status=proxied.status)
    for key, value in proxied.headers:
        lowered = key.lower()
        if lowered in _BLOCKED_PLUGIN_RESPONSE_HEADERS:
            continue
        if lowered == "content-type":
            response.headers["Content-Type"] = value
        else:
            response.headers.add(key, value)
    response.headers.setdefault("Cache-Control", "no-store")
    if proxied.active_version_id:
        response.headers["X-FCC-Active-Version-Id"] = proxied.active_version_id
    return response
