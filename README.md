# Cedar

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
| 复用项目惯例 | “创建一个工具，检查每篇 Markdown 文档是否包含负责人和更新日期，列出缺项。” | 审阅生成的 Python 代码，之后可再次调用 |

## 快速开始

以下命令适用于 macOS 和 Linux，请在 Cedar 项目根目录执行。准备好 Python（本项目使用 Python 3.13 验证）和 [Ollama](https://ollama.com/)。查看版本差异还需要 Git。

### 1. 准备本地模型

启动 Ollama 桌面应用，或在另一个终端运行 `ollama serve`。然后下载默认模型：

```bash
ollama pull qwen2.5-coder:14b
ollama pull bge-m3
```

第一个模型负责对话和工具调用。第二个模型用于知识库检索，如果只想先试试读写文件和全文搜索，可以稍后再下载。

### 2. 安装并启动 Cedar

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
[ -f .env ] || cp .env.example .env
.venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 3200
```

打开 [本地工作台](http://127.0.0.1:3200)，首次使用请注册本地账号。FastAPI 同时提供网页和 API，无需单独构建前端。

上面的命令只监听本机。`./start.sh` 也能启动 Cedar，但它通过 [backend/main.py](backend/main.py) 监听 `0.0.0.0:3200`。同一实例的工作目录由各账号共享，请勿将服务直接暴露到公网。

### 3. 试一次只改一行的任务

在另一个终端创建临时项目，复制最后输出的目录路径：

```bash
demo=$(mktemp -d)
printf 'PORT=3200\n' > "$demo/server.conf"
printf '本地访问 http://localhost:3000\n示例服务 http://localhost:4000\n' > "$demo/README.md"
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

## 如何查找项目里的信息

**知道要找什么**时，可以直接搜索函数名、报错或配置项。全文搜索支持正则表达式和文件类型过滤，返回路径、行号和上下文，无需先建索引。

**只记得大意**时，打开「索引」并点击「重建知识库索引」。Cedar 在后台将源码、Markdown 等文本切片，结合向量语义检索与 BM25 关键词检索，再用 RRF 合并排名。你可以按问题找回相关片段和来源文件。

索引按项目保存，不解析 PDF 或 Word 文档。大量修改文件或切换向量模型后，请重建索引。核对刚改过的内容时，直接读取文件即可。

## 谁能修改文件

对话中的权限选项位于输入框下方，浏览器会记住上次选择。

- **始终询问（默认）**。读取、搜索和查看 Git 状态可直接执行。写入、替换、创建目录、移动、删除，以及创建和调用自定义工具，都会暂停等待审批。同一批操作可以只批准其中几项。
- **帮我批准**。上述操作会自动执行，包括运行自定义 Python 工具。只在信任项目内容和工具代码时使用。

有三处边界值得留意：

- **审批范围**。审批由 Cedar 的对话流程执行。直接调用文件 API 或从其他客户端连接 MCP 时，不经过这套审批。
- **删除与恢复**。内置 `delete_file` 只删除单个文件，删除前会把原文件备份到 `~/.cedar/trash/`。文件树的删除按钮直接调用 `/api/delete`，不会创建这份备份。重要项目请先提交改动或另做备份。
- **自定义工具**。`create_tool` 会将 Python 工具保存到 [backend/custom_tools/](backend/custom_tools/)，注册后即可使用，重启后仍会加载。工具在独立子进程中运行，拥有运行 Cedar 的系统用户权限。工作目录和超时限制无法提供系统级隔离，批准前请检查代码和参数。

## 模型与数据

默认设置见 [.env.example](.env.example)。修改 `.env` 后重启服务。

| 配置 | 默认值 | 用途 |
| --- | --- | --- |
| `LLM_BASE_URL` | `http://127.0.0.1:11434/v1` | OpenAI 兼容接口 |
| `LLM_API_KEY` | `ollama` | 本地 Ollama 使用的占位值 |
| `LLM_MODEL` | `qwen2.5-coder:14b` | 选择支持工具调用的对话模型 |
| `EMBEDDING_MODEL` | `bge-m3` | 生成文档和查询向量 |
| `EMBEDDING_BASE_URL`、`EMBEDDING_API_KEY` | 沿用对话服务的地址和密钥 | 可单独指定向量服务 |
| `AGENT_WORKSPACE` | 项目下的 `workspace/` | 尚未选定有效工作目录时使用 |
| `CEDAR_HOME` | `~/.cedar` | 存放账号、工作区状态、会话、索引和删除备份 |

**切换到远程服务前，请确认哪些数据可以发送。** 对话服务会收到消息和工具返回的文件内容。向量服务会收到建索引时的文本片段和检索时的查询。若只想把对话切到云端，请显式将 `EMBEDDING_BASE_URL` 和 `EMBEDDING_API_KEY` 保留为本地 Ollama 的配置。

## 开发与集成

| 入口 | 实现 |
| --- | --- |
| [工作台](frontend/js/app.js) | 展示流式回复、工具轨迹、审批卡、文件预览和 Git 差异 |
| [对话 API](backend/api/chat.py) | `POST /api/chat/stream` 用 SSE 推送事件，`POST /api/chat` 返回完整结果 |
| [Agent](backend/agent.py) | LangGraph 编排模型与工具调用，用 SQLite 保存审批中断点，结束前对照工具结果检查任务完成情况 |
| [MCP 服务](backend/mcpsvc/server.py) | 通过 stdio 提供[文件、检索与 Git 工具](backend/tools/)，并加载自定义工具 |
| [知识库](backend/tools/kb.py) | 文本切片、向量生成、关键词检索和排序，后台任务由 [kb_job.py](backend/kb_job.py) 管理 |

### 调用 HTTP API

启动后可在 [API 文档](http://127.0.0.1:3200/docs) 查看接口和请求参数。通过 `POST /api/auth/register` 或 `POST /api/auth/login` 获取令牌，后续业务请求携带 `Authorization: Bearer <token>`。

当对话返回 `need_approval: true` 时，沿用原来的 `session_id`，将 `action.workspace` 作为 `workspace` 传回。用 `action.writes` 中的 `tool_call_id` 逐项决定，例如 `{"decisions":{"call_1":true,"call_2":false}}`。也可传 `approve: true` 或 `deny: true` 处理整批操作。

### 接入其他 MCP 客户端

对于支持 `cwd` 的 stdio 客户端，将下面两处 `/path/to/cedar` 替换为 Cedar 项目的绝对路径。启动目录用于加载 Python 模块，工具操作的目标目录由 Cedar 当前工作区决定。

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
