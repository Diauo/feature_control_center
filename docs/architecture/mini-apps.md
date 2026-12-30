# 可拔插微应用底座（Mini-App Runtime）

## 1. 背景

平台原有能力面向「批处理脚本（Job）」：手动/定时创建运行任务，由 Runner 启动一次性子进程、流式采集日志并封存报表。随着业务需要提供交互式复杂页面（如商品全量信息与 SKU 条码查询、打印、本地数据读写与作业流），平台新增**可拔插微应用底座**，在不将商品/库存等领域模型引入平台主干的前提下，允许功能包以与现有批处理包一致的方式上传、版本管理、多客户隔离与按人授权。

## 2. 功能包能力扩展（向下 100% 兼容）

`__meta__` 新增可选的 `app` 与 `storage` 声明，静态 AST 检查不导入、不执行上传代码：

- **仅声明 `entrypoint`**：传统批处理功能包，行为不变；
- **仅声明 `app`**：纯微应用页面（`entrypoint` 可省略，平台拒绝为其创建运行任务或定时任务）；
- **同时声明 `entrypoint` 与 `app`（一包双能）**：同一客户功能共享配置、加密密钥、数据源与私有持久化存储，批处理任务负责同步/计算，交互页面负责实时查询与操作。

`__meta__` 同时新增可选的 `key` 与 `group` 标识，用于多模块扩展与演进：

- `key`：可选不可变英文标识（`^[a-z][a-z0-9_-]{1,63}$`）；声明后作为功能定义的持久化归并键，模块改名不再分裂版本线；
- `group`：可选业务分组名（如 `"仓配物流"`、`"财务对账"`），也可在 `app.group` 中覆盖；用于侧边栏自动分组、应用中心、工作台与功能管理筛选。

`app` 字段：

- `title`：左侧导航栏与页头展示名称（1–80 字符）；
- `icon`：预设 Lucide 图标白名单名称（防止任意 SVG 注入）；
- `ui_dir`：归档内静态前端目录（默认 `ui`，必须包含 `{ui_dir}/index.html`）；
- `server_entrypoint`：同步 WSGI 工厂函数名（默认 `create_app`，返回 `MiniApp` 或任意标准 WSGI 应用；设为 `None` 表示纯静态页面）；
- `order`：左侧导航栏排序权重（0–10000，默认 100）；
- `group`：可选应用展示分组，未声明时继承顶层 `__meta__.group`。

`storage` 字段：`{"enabled": True, "quota_mb": 512}`，启用后平台为每个 `customer_feature_id` 分配独立持久化目录 `data/app-storage/{customer_feature_id}/`：

- 批处理任务与微应用后端均通过 `ctx.get_storage_dir()` 访问同一目录（例如存放插件专属 SQLite WAL 数据库）；
- 随 `data/` 一同备份恢复；复制到其他客户时不拷贝；软删除客户功能时先停用对应微应用进程再清理私有目录。

## 3. 安全隔离与进程托管

遵循平台既有边界（Web 以低权限 `fcc` 运行，绝不 `import` 上传代码；Runner 负责降权到 `fcc-script`）：

- **静态前端**：Web 按 `feature_version_id` 仅提取归档中 `ui_dir/` 下的静态资源（不释放 `__init__.py` 或 `wheels/`）至 `data/tmp/app-assets/`，经 `/app-assets/{customer_feature_id}/{version_id}/...` 提供只读访问；仅对该路径返回 `X-Frame-Options: SAMEORIGIN` 与定制 CSP（`script-src 'self'`、`frame-ancestors 'self'`、`img-src 'self' data: blob: https:`），平台其余路径继续保持 `DENY` / `frame-ancestors 'none'`。注意：单域名部署下，为支持带会话鉴权的静态子资源加载与页内打印，微应用 `iframe` 运行于同源上下文，因此微应用包仍属于**管理员级受信任代码**（与后端功能脚本同级信任边界），不可用于托管不受信任的外部页面。
- **隔离微应用宿主（App Host）**：集成在 Runner 内，通过 Linux UDS（`root:fcc 0660`，阻止 `fcc-script` 访问）或本地回环端口 + `instance.key` 派生 HMAC 鉴权接收 Web 反代请求：
  - 按需在 `fcc-script` 低权限用户 + 该版本隔离 venv 下拉起微应用 WSGI 子进程；按 `customer_feature_id` 串行化冷启动并通过在途引用计数保护并发请求；
  - 每个子进程配备独立随机 Worker Token 校验，反代强制剥离插件响应中的 `Set-Cookie` 与安全策略覆写头（CSP / `X-Frame-Options` / `HSTS` / CORS 等）；
  - Runner 启动时自动清理异常崩溃残留的 `data/tmp/app-workers/` 临时目录；软删除客户功能时通过 Runner 以高权限停止对应 Worker 并彻底清除 `data/app-storage/{customer_feature_id}/`；
  - 支持最大常驻进程数（LRU 淘汰）、空闲自动回收，以及基于版本 + 数据源 + 配置内容哈希的状态指纹热重建；
  - 系统设置「微应用宿主」可配置 `apps.max_warm_workers`、`apps.idle_timeout_seconds`、`apps.request_timeout_seconds`。

## 4. 导航、显式权限与多模块治理

- 数据库迁移 `0013_mini_apps`：为 `feature_version` 增加 `app_schema_json`、`storage_schema_json`，并新增 `user_feature_app_grant (user_id, feature_definition_id)` 表。
- 数据库迁移 `0014_feature_keys_and_groups`：为 `feature_definition` 增加 `feature_key` 唯一索引列，使跨版本改名稳定归并到同一定义。
- 数据库迁移 `0015_declarative_schedules`：支持 `__meta__.schedules` 声明式预置定时任务（含 `preset_key` 幂等去重、可选自定义 `entrypoint` 与 `auto_enable_on_config` 配置就绪自动激活），微应用缓存刷新自动纳入系统「定时任务」统一管理。
- 管理员默认可访问全部微应用；业务员默认**不自动获得**新上传微应用的访问权，需管理员在「用户管理」中按应用模块显式勾选授权（即时生效，无需重新登录），同时叠加客户归属隔离校验。
- 左侧导航栏在固定系统导航下方动态展示「业务应用」区：应用超过 5 个或存在 2 个及以上分组时自动按分组折叠，支持个人常用星标置顶；新增 `/apps`「应用中心」卡片总览页，顶部与全局快捷键 `Ctrl + K` 提供快捷跳转（支持通过 `_fcc_bridge.js` 穿透微应用 iframe 呼出）。
- 宿主页（`AppHostView`）采用 100vh 锁定视口消除双滚动条，通过沙箱 `iframe` + `/app-assets/_fcc_bridge.js` 自动桥接 CSRF、登录过期、平台通知、页面打印、`Ctrl + K` 转发以及微应用自定义顶栏动作（`setHostActions` / `onHostAction`，渲染于「配置」左侧）；代理响应头 `X-FCC-Active-Version-Id` 发现当前客户版本切换时，宿主页顶部弹出非阻断式「立即刷新到新版」提示条，不打断操作员当前任务。
