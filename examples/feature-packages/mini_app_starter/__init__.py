from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import sqlite3
from pathlib import Path

from app.sdk import AppContext, AppHttpError, AppRequest, MiniApp


__meta__ = {
    "key": "mini_app_starter",
    "name": "微应用起步模板",
    "group": "模板示例",
    "description": "演示批处理同步任务与左侧菜单交互页面合一的一包双能功能包",
    "entrypoint": "run",
    "configs": {
        "source_label": {
            "type": "string",
            "label": "数据来源标签",
            "description": "用于标识当前客户的数据来源名称",
            "required": True,
            "default": "默认仓库",
        },
        "api_token": {
            "type": "secret",
            "label": "上游接口密钥",
            "description": "仅在隔离后端读取，绝不会暴露到浏览器",
            "required": True,
        },
    },
    "storage": {
        "enabled": True,
        "quota_mb": 256,
    },
    "report": {
        "title": "示例同步结果",
        "item_label": "记录",
        "columns": [
            {"key": "code", "label": "编号", "type": "string"},
            {"key": "title", "label": "名称", "type": "string"},
        ],
    },
    "app": {
        "title": "示例业务应用",
        "description": "演示基于客户专属存储的交互查询与写入页面",
        "group": "模板示例",
        "icon": "barcode",
        "ui_dir": "ui",
        "server_entrypoint": "create_app",
        "order": 100,
    },
}


@contextmanager
def _open_db(storage_dir: Path) -> Iterator[sqlite3.Connection]:
    db_path = storage_dir / "items.db"
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS demo_items (
                code TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                source_label TEXT NOT NULL,
                updated_by TEXT NOT NULL
            )
            """
        )
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def run(ctx) -> None:
    """批处理同步入口：往客户专属存储写入示例数据。"""
    storage_dir = ctx.get_storage_dir()
    if storage_dir is None:
        raise RuntimeError("未启用私有存储目录")
    source_label = str(ctx.config.get("source_label", "默认仓库"))
    _ = ctx.config.get_secret("api_token")

    samples = [
        ("SKU-DEMO-001", "示例商品 A"),
        ("SKU-DEMO-002", "示例商品 B"),
    ]
    ctx.report.start(expected_total=len(samples))
    with _open_db(storage_dir) as conn:
        for code, title in samples:
            ctx.raise_if_cancelled()
            conn.execute(
                """
                INSERT INTO demo_items (code, title, source_label, updated_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    title = excluded.title,
                    source_label = excluded.source_label,
                    updated_by = excluded.updated_by
                """,
                (code, title, source_label, "batch-sync"),
            )
            ctx.report.success(values={"code": code, "title": title}, reason="已写入私有存储")
    ctx.log.info("示例同步完成", count=len(samples), sourceLabel=source_label)


def create_app(ctx: AppContext) -> MiniApp:
    """微应用 WSGI 入口：提供查询与新增接口。"""
    app = MiniApp(ctx)
    storage_dir = ctx.get_storage_dir()
    if storage_dir is None:
        raise RuntimeError("未启用私有存储目录")

    @app.get("/meta")
    def get_meta(req: AppRequest):
        return {
            "customerName": ctx.customer_name,
            "sourceLabel": ctx.config.get("source_label"),
            "hasSecret": bool(ctx.config.get_secret("api_token")),
            "operator": req.display_name or req.username,
        }

    @app.get("/items")
    def list_items(req: AppRequest):
        keyword = req.query.get("q", "").strip()
        with _open_db(storage_dir) as conn:
            if keyword:
                pattern = f"%{keyword}%"
                rows = conn.execute(
                    "SELECT code, title, source_label, updated_by FROM demo_items "
                    "WHERE code LIKE ? OR title LIKE ? ORDER BY code",
                    (pattern, pattern),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT code, title, source_label, updated_by FROM demo_items ORDER BY code"
                ).fetchall()
        return {"items": [dict(row) for row in rows]}

    @app.post("/items")
    def upsert_item(req: AppRequest):
        payload = req.json()
        code = str(payload.get("code", "")).strip()
        title = str(payload.get("title", "")).strip()
        if not code or not title:
            raise AppHttpError(400, "INVALID_ITEM", "编号与名称不能为空")
        source_label = str(ctx.config.get("source_label", "默认仓库"))
        actor_name = req.display_name or req.username or "unknown"
        with _open_db(storage_dir) as conn:
            conn.execute(
                """
                INSERT INTO demo_items (code, title, source_label, updated_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    title = excluded.title,
                    source_label = excluded.source_label,
                    updated_by = excluded.updated_by
                """,
                (code, title, source_label, actor_name),
            )
        return {"saved": True, "code": code, "title": title}, 201

    return app
