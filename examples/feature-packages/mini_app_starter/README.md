# 微应用起步模板（一包双能）

本目录演示如何编写一个同时具备**批处理同步任务**与**左侧菜单交互页面**的微应用功能包：

- `__init__.py`：
  - `__meta__.entrypoint` 声明手动/定时批处理任务 `run(ctx)`；
  - `__meta__.app` 声明左侧导航栏页面（标题、图标、静态前端目录 `ui` 与 WSGI 工厂函数 `create_app`）；
  - `__meta__.storage` 启用客户功能专属的持久化目录，批处理任务与交互页面通过 `ctx.get_storage_dir()` 共享同一个隔离 SQLite 库。
- `ui/`：构建好的静态前端资源，必须包含 `index.html`，不得使用内联 `<script>`（遵循平台 `script-src 'self'` CSP），通过 `/app-assets/_fcc_bridge.js` 提供的 `window.FCCApp` 调用隔离后端接口与平台通知/打印能力。

打包时直接压缩本目录内容（使 `__init__.py` 与 `ui/` 位于归档根目录），上传到「功能管理」即可。
