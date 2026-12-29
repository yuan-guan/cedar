# Cedar

[最新正式版](https://github.com/yuan-guan/cedar/releases/latest) · [候选版 v1.0.0-rc.1](https://github.com/yuan-guan/cedar/releases/tag/v1.0.0-rc.1) · [更新日志](CHANGELOG.md) · [升级与回滚](docs/upgrade.md) · [接口兼容性](docs/compatibility.md) · [贡献指南](CONTRIBUTING.md) · [安全报告](SECURITY.md) · [MIT 许可](LICENSE)

**让 AI 在本地项目里找出依据，由你决定哪些修改写入文件。**

Cedar 是一款面向开发者和文档维护者的开源 AI 工作台。选一个本地目录，用自然语言描述任务，就能在同一处查阅源码和文档、审阅修改、核对结果。

比如，服务已经换了端口，启动文档却还指向旧地址。你可以直接告诉 Cedar：

> 对照启动配置检查 README 里的访问地址。告诉我依据在哪个文件、哪一行，只修改写错的地址，保留其他示例。

对话中的工具轨迹会显示 Cedar 查了哪些文件，审批卡会列出准备替换的原文和新内容。默认的「始终询问」模式会在修改前暂停，你可以逐项批准或拒绝。执行后，打开文件预览核对结果，或在 Git 项目里直接查看差异。

Cedar 采用**本地优先**的设计。默认用 Ollama 在本机运行对话和检索模型，无需云端 API 密钥。你也可以接入自己的 OpenAI 兼容服务，或将 Cedar 的工具接入其他 MCP 客户端。

## 在项目里可以做什么

| 任务 | 试着这样说 | 如何核对 |
| --- | --- | --- |
| 接手代码库 | “从登录接口跟到令牌校验，列出沿途的文件和函数。” | 按路径和行号回到源码 |
| 整理散落的资料 | “从本月的会议记录中整理已决定和待确认的事项，写入决策记录，每条附上来源。” | 对照原文，审阅待写入的内容 |
| 核对发布说明 | “检查当前 Git 差异，找出影响用户的改动，只更新 CHANGELOG 的未发布章节。” | 在「变更」里检查实际改动 |
| 复用项目惯例（需开启自定义工具） | “创建一个工具，检查每篇 Markdown 文档是否包含负责人和更新日期，列出缺项。” | 创建和调用前审阅 Python 代码 |

## 快速开始

请在 Cedar 项目根目录执行。已有安装请先阅读[升级与回滚指南](docs/upgrade.md)。对话和语义检索需要 [Ollama](https://ollama.com/) 或兼容的模型服务，查看版本差异需要 Git。

| 环境 | v1.0.0 支持范围 |
| --- | --- |
| 核心工作台 | macOS 和 Linux（glibc），使用标准 CPython 3.13.x。Linux 请手动输入工作目录。Windows 和其他 Python 版本暂未纳入验证 |
| Python 依赖 | 使用 [requirements.txt](requirements.txt) 指定的直接依赖版本，间接依赖由 pip 解析。每次升级使用独立虚拟环境 |
| 可选功能 | 仅插件执行需要 [本地 Docker 隔离环境](#插件运行与迁移)。Node.js 24 和 Bash 用于开发检查，工作台无需 npm 构建 |

### 1. 准备本地模型

启动 Ollama 桌面应用，或在另一个终端运行 `ollama serve`。然后下载默认模型：

```bash
ollama pull qwen2.5-coder:14b
ollama pull bge-m3
```

第一个模型负责对话和工具调用。第二个模型用于知识库检索，如果只想先试试读写文件和全文搜索，可以稍后再下载。

### 2. 安装并启动 Cedar

如果本机的 3.13 解释器叫 `python3`，先用 `python3 --version` 确认版本，再用它替换下方的 `python3.13`。

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
[ -f .env ] || cp .env.example .env
.venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 3200
```

打开 [本地工作台](http://127.0.0.1:3200)，首次使用请注册本地账号。FastAPI 同时提供网页和 API，无需单独构建前端。

安装依赖后也可以用 `./start.sh` 启动。两种方式默认都只监听本机 `127.0.0.1:3200`。每个账号分别保存工作目录，但所有账号都能选择运行 Cedar 的系统用户可访问的目录。请仅在可信的本机环境使用。

### 3. 试一次只改一行的任务

在另一个终端创建临时项目，复制最后输出的目录路径：

```bash
demo=$(mktemp -d)
before=$(mktemp -d)
printf 'PORT=3200\n' > "$demo/server.conf"
printf '本地访问 http://localhost:3000\n示例服务 http://localhost:4000\n' > "$demo/README.md"
cp -p "$demo/README.md" "$before/README.md"
echo "$demo"
```

1. 打开「命令面板」（⌘K / Ctrl+K），选择「手动输入工作目录」，粘贴路径并应用。macOS 也可以从输入框下方的项目菜单选择本地目录。
2. 确认权限为「始终询问」，发送下面的任务。

   > 读取 server.conf 和 README.md。用 server.conf 里的 PORT 修正 README.md 的本地访问地址，使用精确替换，别改示例服务。修改后重新读取文件核对。

3. 在审批卡中核对目标文件和替换内容。批准后，在「文件」中打开 `README.md`，预期只有第一行发生变化。

```diff
-本地访问 http://localhost:3000
+本地访问 http://localhost:3200
 示例服务 http://localhost:4000
```

回到创建临时项目的终端，先检查差异。`diff` 应只显示上述一行替换。

```bash
diff -u "$before/README.md" "$demo/README.md"
```

确认后再恢复原文，同时保留修改后的副本。`cmp` 无输出并成功退出表示恢复后的文件与备份逐字节一致。精确替换不会自动创建删除备份。

```bash
mv "$demo/README.md" "$before/updated.md" &&
  cp -p "$before/README.md" "$demo/README.md" &&
  cmp "$before/README.md" "$demo/README.md"
```

## 如何查找项目里的信息

**知道要找什么**时，可以直接搜索函数名、报错或配置项。全文搜索支持正则表达式和文件类型过滤，返回路径、行号和上下文，无需先建索引。

**只记得大意**时，打开「索引」并点击「重建知识库索引」。Cedar 在后台将源码、Markdown 等文本切片，结合向量语义检索与 BM25 关键词检索，再用 RRF 合并排名。你可以按问题找回相关片段和来源文件。

索引按项目保存，不解析 PDF 或 Word 文档。大量修改文件或切换向量模型后，请重建索引。核对刚改过的内容时，直接读取文件即可。

**从 v0.5.0 升级**时，保留账号、项目绝对路径和向量模型即可复用 `index.npz`。早期的 pickle 索引需重新构建。会话列表依赖浏览器本地存储，升级前请按[数据清单](docs/upgrade.md)备份。

## 谁能修改文件

对话中的权限选项位于输入框下方，浏览器按账号记住选择。切换权限只影响新任务。已经弹出的审批卡以你在卡片上的决定为准。

- **始终询问（默认）**。读取、搜索和查看 Git 状态可直接执行。写入、替换、创建目录、移动和删除都会暂停等待审批。可以只批准一部分。只要有操作被拒绝，Cedar 就会在处理完这批操作后结束本轮。
- **帮我批准**。自动执行内置文件变更。涉及自定义工具的批次仍需人工确认。

有三处边界值得留意：

- **审批范围**。审批由 Cedar 的对话流程执行。直接调用文件 API 或从其他客户端连接 MCP 时，不经过这套审批。
- **删除与恢复**。文件树和内置 `delete_file` 都只删除单个普通文件，删除前先备份到 `~/.cedar/trash/`。备份失败时保留原文件。重要项目请另做备份。
- **自定义工具默认关闭**。插件按账号和项目保存。创建、升级和调用分别审批，插件只接收已授权文件的副本。详见[插件运行与迁移](#插件运行与迁移)。

## 查看任务进度与重试

展开回复下方的「任务进度」，可以逐项查看操作对象、完成条件、审批决定和核验结果。计划随模型提出的工具调用逐轮补充，和审批断点一起保存在本机会话中。

写入、追加和替换会回读文件并核对完整内容。移动会检查原路径和目标，删除会核对原路径和备份内容。若工具超时且磁盘状态不足以确认结果，Cedar 会标为「待核验」，请先检查文件。

只有已批准、明确失败且文件内容未变的写入和替换操作可以点击「重试失败项」，每项最多重试两次。重试沿用原参数，跳过已成功或被拒绝的操作。若文件在此期间发生变化，Cedar 会停止该项写入。发起新任务后，原任务的重试入口失效。

## 插件运行与迁移

只有需要运行 Python 插件时才需要 Docker。先准备可信的本地 Docker 服务和 `python:3.12-slim` 镜像，再设置 `CEDAR_CUSTOM_TOOLS=true` 并重启。Cedar 不会自动拉取镜像。没有可用的隔离环境时，插件执行会被阻止，内置工具仍可使用。

| 环境 | 支持情况 |
| --- | --- |
| macOS + Colima | 已实测本地 Unix 套接字、Linux 容器和 cgroup v2 |
| Linux + Docker | 使用同一执行路径，需要本地 Unix 套接字和 cgroup v2，尚未在原生 Linux 主机验收 |
| Windows、远程 Docker 或无法确认资源限制 | 阻止执行 |

在对话中请求创建插件时，说明需要读取的具体文件。审批卡会显示版本、入口、参数、Python 代码和权限。每次调用只复制 `permissions.read` 中列出的相对文件，默认不复制文件。最多 32 个普通文件，合计不超过 2 MiB，拒绝符号链接和硬链接。`permissions.network` 只能为 `false`。插件可用 `safe_path("docs/guide.md").read_text()` 读取副本，输出可能发送给当前对话模型，批准前请核对文件与参数。

每次执行使用独立的非 root 容器，禁用外部网络，根文件系统只读。容器不挂载项目目录，临时工作区上限 8 MiB。限制为 0.5 个 CPU、128 MiB 内存、16 个进程和 256 KiB 输出。超时默认为 25 秒，可设为 2 至 60 秒。退出后销毁容器。要写回项目，请使用内置文件工具。

### 管理与升级

清单位于 `$CEDAR_HOME/plugins/u<账号 ID>/<项目键>/`。新插件从 `1.0.0` 开始，默认在当前账号和项目启用。升级时向 `create_tool` 提交完整代码、参数、权限和 `overwrite=true`，指定更高的三段版本号或省略版本号自动增加修订号。升级保留停用状态。代码、版本、权限或启用状态改变后，需拒绝原审批并重新发起。

从 v0.4.0 或更早版本升级时，原 `backend/custom_tools/*.json` 保留在原处，不会自动加载。拒绝旧版待审批的插件操作。逐个检查旧工具的源码，用本地管理命令按项目导入。导入的插件默认停用且无文件权限，需要读取文件时先通过对话升级并声明权限。

以下示例使用账号 1 和插件名 `check_docs`。请替换为本机账号 ID、实际项目目录和清单名。管理命令由本机用户执行，不经过对话审批。

```bash
.venv/bin/python -m backend.plugins --account 1 --workspace /path/to/project import-legacy check_docs
.venv/bin/python -m backend.plugins --account 1 --workspace /path/to/project list
.venv/bin/python -m backend.plugins --account 1 --workspace /path/to/project enable check_docs
```

用 `disable` 停用插件。`remove` 只删除目标账号和项目中的插件清单，旧清单仍保留。独立 stdio 客户端需重新拉取工具列表，并自行配置审批。

## 模型与数据

默认设置见 [.env.example](.env.example)。修改 `.env` 后重启服务。

| 配置 | 默认值 | 用途 |
| --- | --- | --- |
| `LLM_BASE_URL` | `http://127.0.0.1:11434/v1` | OpenAI 兼容接口 |
| `LLM_API_KEY` | `ollama` | 本地 Ollama 使用的占位值 |
| `LLM_MODEL` | `qwen2.5-coder:14b` | 选择支持工具调用的对话模型 |
| `EMBEDDING_MODEL` | `bge-m3` | 生成文档和查询向量 |
| `EMBEDDING_BASE_URL`、`EMBEDDING_API_KEY` | 沿用对话服务的地址和密钥 | 可单独指定向量服务 |
| `AGENT_WORKSPACE` | 项目下的 `workspace/` | 仅在账号从未选择工作目录时使用 |
| `CEDAR_CUSTOM_TOOLS` | `false` | 是否允许创建和加载自定义 Python 工具 |
| `CEDAR_HOME` | `~/.cedar` | 存放账号、工作区状态、插件、会话、索引和删除备份 |

**切换到远程服务前，请确认哪些数据可以发送。** 对话服务会收到消息和工具返回的文件内容。向量服务会收到建索引时的文本片段和检索时的查询。若只想把对话切到云端，请显式将 `EMBEDDING_BASE_URL` 和 `EMBEDDING_API_KEY` 保留为本地 Ollama 的配置。

## 开发与集成

参阅[版本规划](AGENTS.md#版本规划)、[开发与发布规范](AGENTS.md)和[接口兼容性约定](docs/compatibility.md)。

| 入口 | 实现 |
| --- | --- |
| [工作台](frontend/js/app.js) | 展示流式回复、工具轨迹、审批卡、文件预览和 Git 差异 |
| [对话 API](backend/api/chat.py) | `POST /api/chat/stream` 用 SSE 推送事件，`POST /api/chat` 返回完整结果 |
| [Agent](backend/agent.py) | LangGraph 编排模型与工具调用，用 SQLite 保存审批中断点，结束前对照工具结果检查任务完成情况 |
| [MCP 服务](backend/mcpsvc/server.py) | 通过 stdio 提供[文件、检索与 Git 工具](backend/tools/)，并加载自定义工具 |
| [知识库](backend/tools/kb.py) | 文本切片、向量生成、关键词检索和排序，后台任务由 [kb_job.py](backend/kb_job.py) 管理 |

### 模块与依赖方向

后端从 [chat.py](backend/api/chat.py) 调用 [agent.py](backend/agent.py) 的 `run_agent_graph` 和 `stream_agent_graph`。两个入口共用同一会话和审批断点。[graph.py](backend/agent_runtime/graph.py) 负责图路由、编译和 SQLite 连接，[context.py](backend/agent_runtime/context.py) 区分可持久化的图状态与单次请求的事件队列。

- [model.py](backend/agent_runtime/model.py) 调用模型，由 [responses.py](backend/agent_runtime/responses.py) 处理文本工具调用、分片标签和最终回复。
- [planning.py](backend/agent_runtime/planning.py) 在执行前记录每批工具调用，[outcomes.py](backend/agent_runtime/outcomes.py) 核对文件结果和重试资格。受管 MCP 在工作区写锁内再次检查重试前的文件状态。
- [approval.py](backend/agent_runtime/approval.py) 生成审批卡、校验恢复请求，收到决定后执行获准变更。同批只读调用复用 [execution.py](backend/agent_runtime/execution.py)。两个模块都通过 [mcp_client.py](backend/agent_runtime/mcp_client.py) 调用工具。
- [verification.py](backend/agent_runtime/verification.py) 根据工具结果检查完成情况。它和执行节点共用 [tool_calls.py](backend/agent_runtime/tool_calls.py) 的参数解析与失败判定。节点不反向导入对话入口。

前端由 [index.html](frontend/index.html) 加载 ES 模块 [app.js](frontend/js/app.js)，负责绑定页面事件和组装以下模块。各模块都不依赖 `app.js`，通用的元素创建、转义和时间格式化放在 [ui.js](frontend/js/ui.js)。

| 模块 | 职责 |
| --- | --- |
| [api.js](frontend/js/api.js) | 设置鉴权、工作区请求头，解析 SSE 分片并丢弃旧账号或旧项目的响应 |
| [sessions.js](frontend/js/sessions.js) | 管理会话和导航状态，按账号保存并按项目同步 |
| [approval.js](frontend/js/approval.js) | 渲染审批卡，组装逐项决定，按工具调用 ID 更新状态或回滚 |
| [plan.js](frontend/js/plan.js) | 展示任务计划、逐项证据和重试入口 |
| [preview.js](frontend/js/preview.js) | 读取文件并高亮预览，忽略已过期的读取结果 |
| [kb.js](frontend/js/kb.js) | 发起重建，串行轮询进度，切换工作区时停止旧轮询 |

### 调用 HTTP API

启动后可在 [API 文档](http://127.0.0.1:3200/docs) 查看接口和请求参数。通过 `POST /api/auth/register` 或 `POST /api/auth/login` 获取令牌，后续业务请求携带 `Authorization: Bearer <token>`。

建议每个会话使用唯一的 `session_id`。工作区请求可携带 `X-Cedar-Workspace`，值为当前绝对路径经 `encodeURIComponent` 编码后的字符串。工作目录不匹配时服务返回 HTTP 409。

当对话返回 `need_approval: true` 时，沿用原来的 `session_id`，将 `action.workspace` 和 `action.approval_id` 分别作为 `workspace` 和 `approval_id` 传回。用 `action.writes` 中的 `tool_call_id` 逐项决定，例如 `{"decisions":{"call_1":true,"call_2":false}}`。未列出的变更视为拒绝。也可传 `approve: true` 或 `deny: true` 处理整批操作。

普通响应与 SSE 的 `done` 事件都包含 `plan.goal` 和 `plan.items`。每项记录 `tool_call_id`、`tool`、`target`、`condition`、`decision`、`status`、`attempts`、`evidence` 和 `retryable`。最终结果保留 `incomplete`，用户主动拒绝的操作单独计数。

若最终结果有 `retry_id`，可向任一对话接口提交原 `session_id`、`workspace` 和该 `retry_id`，重试当前检查点中符合条件的操作。重试请求与消息、审批决定互斥。每次以最新结果为准，过期请求会收到 HTTP 409 或 SSE 的 `error` 事件。

### 接入其他 MCP 客户端

对于支持 `cwd` 的 stdio 客户端，将下面两处 `/path/to/cedar` 替换为 Cedar 项目的绝对路径。启动目录用于加载 Python 模块，独立 stdio 客户端每次调用时使用首个本地账号的当前工作目录。

```json
{
  "mcpServers": {
    "cedar": {
      "command": "/path/to/cedar/.venv/bin/python",
      "args": ["-m", "backend.mcpsvc.server"],
      "cwd": "/path/to/cedar"
    }
  }
}
```

连接前请核对当前工作目录，并在客户端中配置工具调用权限。

### 离线检查

持续集成使用 Python 3.13 和 Node.js 24。在仓库根目录执行以下命令，安装依赖后只需运行最后一行。前端直接提供静态文件，无需安装 npm 包或构建。

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
bash scripts/check.sh
```

默认检查跳过需要 Docker 的集成测试。已准备本地镜像时，运行 `CEDAR_TEST_DOCKER=1 .venv/bin/python -m unittest -v tests.test_plugins`，验证真实对话审批、文件和网络权限、超时及异常退出后的清理。

[GitHub Actions](.github/workflows/ci.yml) 在每个 PR 和推送到 `main` 时，在 macOS 和 Ubuntu 执行同一份[检查脚本](scripts/check.sh)，覆盖依赖一致性、Python 编译、离线测试、全部前端模块语法、Node 测试、Shell 语法和 Git 差异检查。CI 还指定 v0.5.0 源码进行[跨版本演练](docs/upgrade.md#开发者复现跨版本演练)，并执行 `.venv/bin/python scripts/check_startup.py` 检查真实服务启动。测试使用临时工作区和模拟模型，无需配置密钥、启动 Ollama 或打开浏览器。

单独检查后端可运行 `.venv/bin/python -m unittest discover -v`。[接口对照测试](tests/test_chat.py) 通过本地 MCP 实际写入临时文件，关闭并重新打开 SQLite 检查点，核对两种接口的审批结果和重复提交行为。单独检查前端可运行 `node --test tests/*.test.mjs`。
