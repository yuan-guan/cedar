# 参与 Cedar 开发

普通缺陷和功能建议请使用 [Issue 模板](https://github.com/yuan-guan/cedar/issues/new/choose)。安全问题请按 [安全报告指南](SECURITY.md) 私下提交。项目采用 [MIT 许可证](LICENSE)，提交前请确认你有权按此许可提供改动。

1. 从最新 `main` 建立主题分支。按 [快速开始](README.md#快速开始) 创建 CPython 3.13 虚拟环境，安装依赖。开发检查还需要 Git、Bash 和 Node.js 24，无需 npm 包、模型或密钥。
2. 参照 [模块与依赖方向](README.md#模块与依赖方向) 限定改动范围。用临时目录和模拟模型增加可重复的测试。修改协议、审批或数据格式前先检查 [兼容性约定](docs/compatibility.md)，同步维护文档、升级步骤和更新日志。
3. 执行 `bash scripts/check.sh`。插件执行改动还应在本地镜像就绪时运行 `CEDAR_TEST_DOCKER=1 bash scripts/check.sh`。跨版本演练见 [升级指南](docs/upgrade.md)。默认不做浏览器验收，详见 [项目规范](AGENTS.md)。
4. 用 `git status --short`、`git diff --cached` 和 `git diff --cached --check` 核对待提交文件。不要提交本地配置、数据、生成的插件或含隐私的日志。
5. 向 `main` 提交 PR，说明用户可观察到的变化、测试环境与结果、跳过项、兼容性和回滚方式。等待 CI 通过。版本号、带说明的标签和 GitHub Release 由维护者在获得发布授权后统一处理。
