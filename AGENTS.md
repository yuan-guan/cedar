# Cedar 项目指引

## 版本管理

使用语义化版本号 `主版本号.次版本号.修订号`，Git 标签和 GitHub Release 统一加小写 `v` 前缀，例如 `v0.2.0`。

- 主版本号用于不兼容的重大变更，次版本号用于向后兼容的新功能，修订号用于向后兼容的缺陷修复。
- `0.x` 为初始开发期，功能阶段用次版本号区分。影响兼容性的变化要在更新日志中写明迁移步骤。
- 从 `v0.2.0` 起，唯一的运行时版本来源为 [backend/__init__.py](backend/__init__.py) 的 `__version__`。FastAPI 直接引用该值。发布时从这里读取版本生成标签，避免在其他代码中重复维护。
- 已发布标签保留原指向。发布后需要修正代码时，按变更性质发布新版本。

### 版本规划

各阶段的任务清单、进度和验收标准见 [PLAN.md](PLAN.md)。完成任务并验证后勾选对应条目，发布后同步更新阶段状态。

| 版本 | 目标 |
| --- | --- |
| `v0.1.0` | 首个开源版本，补标初始提交 `701549e`，保留当时的 FastAPI 元数据 |
| `v0.2.0` | 审批、工作区隔离、文件保护与知识库可靠性 |
| `v0.3.0` | 模块化重构、自动化测试与 GitHub Actions 持续集成 |
| `v0.4.0` | 增强 Agent 的任务规划与执行结果核验 |
| `v0.5.0` | 插件体系与执行隔离 |
| `v1.0.0` | 首个稳定版本，明确兼容性承诺 |

规划可随实际交付调整。只为已完成并获授权发布的版本创建标签和 Release。

## 发布流程

1. 核对当前分支、远程仓库、分支进度、已有标签和 Release。检查待提交内容，排除本地密钥、工作区数据和生成的自定义工具。
2. 更新 `backend.__version__`，在 [CHANGELOG.md](CHANGELOG.md) 顶部添加版本、日期、中文变更摘要和升级注意事项。配置或使用方式变化时同步更新 README 和 `.env.example`。
3. 执行项目构建与非浏览器检查。当前前端是静态资源，无单独构建步骤。在根目录执行以下命令。

   ```bash
   .venv/bin/python -m compileall -q backend tests
   .venv/bin/python -m unittest discover -v
   node --check frontend/js/app.js
   bash -n start.sh
   git diff --check
   ```

4. 仅暂存本次发布文件，运行 `git diff --cached --check` 并审阅暂存差异。提交后核对提交内容与测试版本一致。使用带说明的 Git 标签。

   ```bash
   tag="v$(.venv/bin/python -c 'from backend import __version__; print(__version__)')"
   git tag -a "$tag" -m "Cedar $tag" HEAD
   git push --atomic origin main "refs/tags/$tag"
   ```

5. 从更新日志提取本版的中文说明，通过 GitHub CLI 发布，例如 `gh release create "$tag" --verify-tag --title "Cedar $tag" --notes-file "$notes_file"`，其中 `notes_file` 指向本次发布说明。补发历史版本时使用 `--latest=false`。
6. 核对远程分支和标签指向的提交、Release 页面、中文说明与最新版标记，向用户提供链接。若推送已成功而 Release 创建失败，先检查远程状态，只补齐缺失的发布步骤。

## 前端浏览器测试规范

- 前端改动完成后默认运行项目要求的构建和非浏览器测试。
- 除非用户明确要求前端验收，否则一律不得启用 Chrome 调试、打开或操作浏览器进行前端验收，也不得委派子智能体执行。即使构建和现有测试无法覆盖页面表现或交互，也不得自行启用。
- 需要进行 Chrome 验收时，优先派遣使用 `gpt-6.1-terra` 模型的子智能体负责页面视觉检查和交互测试，推理强度默认为 `medium`。复杂缺陷由主智能体分析根因。
- 优先通过 Chrome 官方扩展复用用户本地 Chrome 及已有登录态。
- 优先复用目标项目已打开的标签页。
- 禁止默认通过 Playwright、Puppeteer 等启动独立浏览器实例。
- 同一测试任务复用浏览器连接和标签页。
- 需要隔离环境、独立实例或无头浏览器时，先征得用户同意。
- 测试结束后清理自行创建的临时标签页和浏览器实例。
- 不关闭用户原有的标签页和浏览器窗口。
- 优先使用局部 DOM 查询，减少完整页面快照和截图。
