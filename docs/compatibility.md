# Cedar 1.x 接口兼容性约定

本约定从 v1.0.0 正式版起生效。当前候选版沿用 v0.5.0 接口，可用下列约定提前核对集成。运行版本来自 [backend.__version__](../backend/__init__.py)，也可读取本机 `GET /openapi.json` 的 `info.version`。

## 版本和弃用

- 修订版修复缺陷，次版本可增加接口、可选输入、响应字段、工具和事件类型。客户端应忽略未知字段和非终止事件，遇到未知审批操作或权限应暂停并交给用户判断。
- 删除或重命名公开项、改变已有字段类型或默认语义、增加必填参数、放宽已承诺的权限边界，都需要新的主版本。若安全修复必须拦截原先可执行的危险操作，在修复版的更新日志中说明受影响调用和处理方式。
- 弃用时在 [更新日志](../CHANGELOG.md) 和本文标明首次弃用版本、替代方式、迁移示例和最早移除版本。旧入口至少保留一个完整的次版本周期，最早在下一个主版本移除。发布前用旧客户端请求和旧数据验证，公布备份、升级和回滚步骤。当前没有已弃用项。
- 以下列出的调用方式和语义属于兼容范围。界面布局、中文提示原文、内部 Python 模块、数据库表、目录编码、浏览器存储键和模型的具体回答不作为集成接口。持久化格式变化时提供[升级路径](upgrade.md)，避免直接编辑内部文件。

## HTTP

本机同源，路径保留 `/api` 前缀。请求体使用 UTF-8 JSON。除注册和登录外，业务请求需带 `Authorization: Bearer <token>`。可带 `X-Cedar-Workspace`，值为当前绝对路径经 `encodeURIComponent` 编码后的字符串。目标不符返回 409。文件路径以当前项目为基准。

| 方法与路径（省略 /api） | 输入和结果 |
| --- | --- |
| POST /auth/register、/auth/login | `username, password` 换取 `token, user`。用户含 `id, username, created_at` |
| GET /auth/me、POST /auth/logout | 前者返回 `user`，后者撤销当前令牌 |
| GET /workspace、POST /workspace/set、POST /workspace/pick | 查询、用 `path` 设置或请求原生选择器。成功返回 `workspace`，查询无可用目录时为 null。选择器取消或不可用可返回 `ok=false` |
| POST /sessions/sync、GET /sessions/projects | 传 `groups`，按项目绝对路径保存会话数组。查询返回 `projects` 概况，含 `path, sessions, has_kb` |
| GET /files、POST /list、POST /read | 返回 `tree`（空时为 null）、`files` 或 `content`。列表可传 `path`，读取需传 `path`，可传 `offset, limit` |
| POST /write、POST /delete | 传 `path, content` 和可选的 `append`，返回 `path, bytes, mode`。删除只传 `path`，返回 `deleted, backup_path` |
| GET /git/status、POST /git/diff、POST /git/init | 返回 `is_git, branch, files`、指定 `path` 的 `diff` 或初始化后的 `branch` |
| POST /kb/rebuild、GET /kb/progress | 启动或复用后台任务，返回 `started_new, job`。进度的 `status` 为 idle、running、done 或 error |
| POST /chat、POST /chat/stream | 共用下述对话请求、会话和检查点，后者返回事件流 |

普通成功响应含 `ok=true`。先检查 HTTP 状态，再检查业务结果。常见错误为 400 输入或文件操作失败、401 鉴权失败、403 来源或路径被拒、409 工作区或任务冲突、422 参数校验失败、500 服务错误。错误的 `detail` 可能是文本或校验列表。不要解析错误文案来判断能否重试。直接文件写入、删除和 Git 初始化不经过对话审批。

### 对话和审批

每个账号和项目使用独立的 `session_id`。同一会话一次只提交一个请求。新消息、整批批准、整批拒绝、逐项决定、失败重试五选一。

1. 新消息传 `message`，可传 `perm`。默认 `ask`，`auto` 可自动批准内置文件变更。插件创建、升级与运行均需人工审批。
2. 收到 `need_approval=true` 后展示 `action.writes`。每项含 `tool_call_id, tool, mode, path, content`，精确替换的 `old_text` 是原文，`content` 是新文本。沿用原会话，原样回传 `action.workspace` 和 `action.approval_id`。可传 `approve=true`、`deny=true` 或 `decisions` 对象。逐项审批中未列出的变更按拒绝处理。旧客户端可省略批次 ID，此时无法识别过期卡片，新的集成务必带上。
3. 每次成功返回 `steps` 和 `plan`。步骤用 `tcId` 关联工具调用。计划含 `goal` 及 `items`，每项含 `tool_call_id, tool, target, condition, decision, status, attempts, evidence, retryable`。最终结果另含 `reply, incomplete`。拒绝的操作单独记录，不能只看 `ok` 判断文件是否修改。
4. 若有 `retry_id`，只提交原会话、工作区和最新重试 ID。仅重试符合条件的失败项。冲突或连接中断后先检查当前状态和磁盘，避免重放写操作。

## SSE

`POST /api/chat/stream` 使用 `text/event-stream`。按 UTF-8 增量解码，以空行分隔事件。忽略 `: ping` 注释。每个 `data:` 携带一个 JSON 对象，按 `type` 分派。

| type | 处理 |
| --- | --- |
| status | 显示 `label` |
| think_delta、think_note | 追加 `delta` 或显示 `text` 提示 |
| tool_start、tool_end | 按 `id` 配对，读取 `tool, desc`，结束时读取 `state`（ok 或 err） |
| answer_delta、answer | 追加 `delta` 或用 `text` 替换当前答案 |
| done、error | 正常结束时为 `done`，其余字段与普通成功响应一致。流内失败为 `error`，读取 `detail` |

建流前仍可返回 HTTP 错误。完整流以一个终止事件结束，待审批也会发出 `done`。没有终止事件就断开时，执行结果未知。分片数量、心跳间隔和可选事件顺序不固定。

## MCP 和插件

使用 [stdio 配置](../README.md#接入其他-mcp-客户端)，通过 `tools/list` 发现参数，按名称用 `tools/call` 调用。独立客户端使用账号 1 当前工作区，必须自行审批写入和插件调用。检查协议错误、工具错误标志以及文本结果中的 `Error:` 前缀。不要依赖描述文案或工具排列顺序。受管连接的元数据和内部分发工具不对外承诺。

- 内置只读工具为 `read_file`、`list_directory`、`file_info`、`grep_search`、`git_status`、`git_diff`、`search_knowledge`。`rebuild_knowledge` 启动后台任务。变更工具为 `write_file`、`replace_in_file`、`create_directory`、`move_file`、`delete_file`。既有参数、必填性和默认值见 [签名测试](../tests/test_contract.py) 和 [工具定义](../backend/mcpsvc/server.py)。
- 启用插件后可用 `create_tool(name, description, code, parameters, overwrite, timeout, version, permissions)`，前三项必填。名称须匹配 `[a-z][a-z0-9_]{1,47}`，不能与保留名称冲突。推荐入口 `def run(...)`，仅具名参数，必填项由 Python 默认值决定。`parameters.properties` 可声明 string、integer、number、boolean、array、object。调用时不接受额外参数。
- 默认版本 `1.0.0`，超时 25 秒，权限为 `{"read":[],"network":false}`。使用 `safe_path` 读取授权副本，建议返回可序列化为 JSON 的值。升级需 `overwrite=true`，版本递增且保留停用状态。新建、升级或变更权限后重新发现工具并重新审批。第三方插件的具体功能由作者维护。平台要求、资源限制和旧插件迁移见 [运行指南](../README.md#插件运行与迁移)。
