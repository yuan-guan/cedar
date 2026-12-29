# 从 v0.5.0 升级和回滚

本指南适用于同一台机器、同一个系统用户和不变的项目绝对路径。当前候选版沿用 v0.5.0 数据格式，无需转换数据库或重装插件。**始终保留旧代码、旧虚拟环境和一份停机备份。** 先在副本上试运行，确认无误后再开始日常工作。

## 1. 清点数据并停机

在原工作台记录账号、工作目录、待审批任务和插件启用状态。确认知识库任务已结束，关闭工作台标签页，停止 Cedar 服务和独立 MCP 客户端。不要让新旧实例同时访问同一份数据。

| 位置 | 包含什么 | 升级时如何处理 |
| --- | --- | --- |
| 旧代码目录的 `.env`、启动环境变量 | 模型服务、密钥、目录和插件开关 | 备份并逐项比较 [.env.example](../.env.example)。环境变量优先，保留自己设置的值 |
| `CEDAR_HOME`（默认 `~/.cedar`） | `auth.sqlite`、`checkpoints.sqlite`、`workspace_state*`、`sessions/`、`plugins/`、`trash/` 及 SQLite 伴随文件 | 整目录复制，保留账号与路径对应关系。若设置了 `TRACE_AUTH_DB`，另备份该数据库及同名的 WAL、SHM 文件 |
| 浏览器站点数据 | 会话列表、当前会话、审批卡、偏好和令牌 | 保持同一浏览器配置、协议、主机名和端口。按浏览器的方式备份配置，不要清除站点数据 |
| 各项目、旧代码下的 `workspace/` | 实际文件、未提交改动和未跟踪文件 | 单独备份。切换代码目录时显式指定旧的工作区绝对路径 |

`sessions/u<账号>/<项目键>/conversations.json` 是前端同步到磁盘的副本。当前工作台从浏览器本地存储载入侧栏，**不会从该文件自动导入会话**。SQLite 检查点负责恢复任务。不要把浏览器侧栏、任务检查点和项目文件当作同一份备份。

## 2. 创建并检查备份

在旧代码根目录执行。示例使用默认数据路径和默认账号库。若在 `.env` 中设置了 `CEDAR_HOME`，请将 `data` 改为实际绝对路径，Shell 不会自动读取该文件。备份目录必须在数据目录和项目之外，且仅自己可读。以下每段命令如有失败，先停下检查。

```bash
umask 077
old="$PWD"
data="$HOME/.cedar"
backup=$(mktemp -d "$HOME/cedar-backup.XXXXXXXX")
printf '停机备份保存在 %s\n' "$backup"
test -f "$data/auth.sqlite" && cp -Rp "$data" "$backup/home" && diff -qr "$data" "$backup/home"
if [ -f "$old/.env" ]; then
  cp -p "$old/.env" "$backup/config.env" && cmp "$old/.env" "$backup/config.env"
fi
```

记录打印的路径，并单独备份项目文件。若没有 `auth.sqlite`，确认是否使用了外置账号库或指向了错误的目录。外置账号库也要在停机后复制，试运行时显式将 `TRACE_AUTH_DB` 指向其独立副本。不要把备份提交到 Git 或发到问题报告中。

## 3. 在新目录试运行

把目标版本解压或检出到独立目录。在同一终端进入该目录，保留上一步的变量。以下命令假设使用默认账号库。核对 `.env` 后再启动，特别注意模型地址、插件开关和工作目录。试运行使用另一份数据副本，原数据和备份均保留。

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
if [ -f "$backup/config.env" ]; then
  cp -p "$backup/config.env" .env
else
  cp .env.example .env
fi
trial=$(mktemp -d "$HOME/cedar-trial.XXXXXXXX")
cp -Rp "$backup/home" "$trial/home" && diff -qr "$backup/home" "$trial/home"
CEDAR_HOME="$trial/home" .venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 3201
```

试运行仍会访问原项目，先选择 [README 临时示例](../README.md#3-试一次只改一行的任务)。示例使用独立端口 3201，避免临时会话写入原站点的浏览器存储。不要在试运行中处理真实审批、修改原项目或创建需要保留的数据。正式切换后再回到原端口检查会话。

- 用原账号登录，核对工作区路径。在示例项目确认审批前文件不变，批准后只有指定行变化，随后按示例恢复。对已删除的文件，核对返回的 `backup_path`，先复制到空目录比较，再恢复到未被占用的原路径。
- 索引位于项目会话下的 `kb/index.npz`。向量模型和项目路径未变时可直接检索。模型、向量维度或路径变化时重新选目录并重建。早期 pickle 索引不再加载。
- 插件清单按账号和项目保存。用 [管理命令](../README.md#管理与升级) 核对版本、权限和启用状态。v0.4.0 及更早的共享工具需审查后手动导入，拒绝旧插件审批。插件发生变化时重新申请审批。
- 试运行结束后停机。确认通过后，在新代码目录按原配置启动，**去掉试运行的路径覆盖**，核对实际使用的 `CEDAR_HOME` 和账号库。刷新同源工作台，再核对待审批卡和磁盘内容。只处理当前仍有效的审批。

## 4. 失败恢复与回滚

若仅试运行失败，停止新进程，保留试运行副本排查。切回旧目录、原环境和原数据即可。若正式切换后数据已变化，先停止所有写入，另存新产生的文件并记录未完成操作。停机备份之后的消息、账号和令牌变更不在备份中。

下例使用第 2 步的变量和默认账号库。恢复到新目录，避免覆盖损坏现场。原代码目录和配置在升级过程中保持不变。若旧配置已变，从 `config.env` 核对恢复，外置账号库也应切回同一时间点的副本。

```bash
recovery=$(mktemp -d "$HOME/cedar-recovery.XXXXXXXX")
cp -Rp "$backup/home" "$recovery/home" &&
  diff -qr "$backup/home" "$recovery/home" &&
  cd "$old" &&
  CEDAR_HOME="$recovery/home" ./start.sh
```

登录后核对账号、项目、索引、插件和文件。回滚会重新出现备份时的待审批卡，可能也会恢复旧令牌。先核实磁盘，拒绝已执行或不确定的旧操作，避免重复写入。若需长期使用恢复目录，将 `CEDAR_HOME` 的绝对路径同步写入旧版配置和独立 MCP 客户端。项目文件需从独立备份或版本控制恢复。

## 开发者复现跨版本演练

在有 `v0.5.0` 标签的仓库根目录运行。旧源码默认复用当前解释器，若指定的旧目录已有 `.venv` 则使用其解释器。只指定可信的源码目录。

```bash
previous=$(mktemp -d)
git archive refs/tags/v0.5.0 backend frontend | tar -x -C "$previous"
CEDAR_UPGRADE_FROM="$previous" .venv/bin/python -m unittest -v tests.test_upgrade
```

[回归测试](../tests/test_upgrade.py) 用临时账号、文件和数据目录创建待审批检查点，模拟账号库损坏，恢复备份并批准，验证删除备份、回滚和旧版拒绝。模型输出和向量由测试提供。未指定旧目录时使用当前代码演练重启。另可执行 `.venv/bin/python scripts/check_startup.py` 验证临时本机端口上的真实服务，检查结束后自动退出。
