"""同源 Vue 应用入口与轻量界面上下文。"""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path

from flask import current_app, jsonify, make_response, render_template, request, url_for

from ..utils.app_version import get_app_version
from ..utils.blocking_io import blocking_io


def is_local_management_request() -> bool:
    """要求连接对端和 Host 同时为回环地址，与 Agent 文件管理边界一致。"""
    try:
        host = (
            request.host.split("]", 1)[0].lstrip("[") if request.host.startswith("[") else request.host.split(":", 1)[0]
        )
        local_host = host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
        return local_host and ipaddress.ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


@blocking_io
def _read_ui_assets(asset_root: Path, templates):
    """同一次原生线程任务中读取清单、展开入口依赖并检查去重后的资源路径。"""
    asset_root = asset_root.resolve()
    manifest = json.loads((asset_root / "manifest.json").read_text(encoding="utf-8"))
    entry = manifest["index.html"]
    styles = list(entry.get("css", []))
    imports = []
    visited = set()

    def collect(key):
        if key in visited:
            return
        visited.add(key)
        chunk = manifest[key]
        imports.append(chunk["file"])
        styles.extend(chunk.get("css", []))
        for dependency in chunk.get("imports", []):
            collect(dependency)

    for dependency in entry.get("imports", []):
        collect(dependency)

    import_map = json.loads((asset_root / "importmap.json").read_text(encoding="utf-8"))
    if not isinstance(import_map, dict) or not isinstance(import_map.get("imports"), dict):
        raise ValueError("Invalid frontend import map")
    assets = {entry["file"], *styles, *imports}
    for target in import_map["imports"].values():
        if not isinstance(target, str) or not target.startswith("/static/app/"):
            raise ValueError("Invalid frontend import map target")
        assets.add(target.removeprefix("/static/app/"))
    for name in assets:
        path = (asset_root / name).resolve()
        if not path.is_relative_to(asset_root) or not path.is_file():
            raise ValueError("Invalid frontend asset path")
    return (
        templates.get_template("app.html"),
        import_map,
        entry["file"],
        tuple(dict.fromkeys(styles)),
        tuple(dict.fromkeys(imports)),
    )


def render_ui():
    """在请求上下文中生成 URL 并渲染页面。"""
    try:
        template, import_map, script, styles, imports = _read_ui_assets(
            Path(current_app.static_folder) / "app", current_app.jinja_env
        )

        def asset_url(name):
            return url_for("static", filename="app/" + name)

        html = render_template(
            template,
            import_map=import_map,
            script_url=asset_url(script),
            style_urls=[asset_url(name) for name in styles],
            preload_urls=[asset_url(name) for name in imports],
        )
        response = make_response(html)
    except (OSError, ValueError, KeyError, TypeError):
        current_app.logger.exception("Frontend build assets are unavailable")
        response = make_response(
            "Frontend assets are unavailable. Run npm --prefix frontend ci and npm --prefix frontend run build.", 503
        )
    response.headers["Cache-Control"] = "no-store"
    return response


class UiController:
    """界面上下文只暴露会话状态、版本与功能可见性。"""

    def __init__(self, ctx, auth_service):
        self._config = ctx.config_manager
        self._auth = auth_service
        ctx.flask_app.add_url_rule("/api/ui/bootstrap", "ui_bootstrap", self.bootstrap, methods=["GET"])

    def bootstrap(self):
        auth_enabled = self._auth.is_auth_enabled()
        session = request.cookies.get("session_token")
        authenticated = not auth_enabled or self._auth.validate_session(session)
        config = self._config
        response = jsonify(
            version=get_app_version(),
            username=self._auth.get_session_username(session) or "" if authenticated and auth_enabled else "",
            auth_enabled=auth_enabled,
            authenticated=authenticated,
            features={
                "oauth": authenticated and config.is_oauth_enabled(),
                "api_keys": authenticated and config.is_api_key_management_enabled(),
                "model_mapping": authenticated and config.is_model_mapping_enabled(),
                "whitelist": authenticated and config.is_chat_whitelist_enabled(),
            },
            capabilities={"agents": authenticated and (auth_enabled or is_local_management_request())},
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Cookie, Host"
        return response
