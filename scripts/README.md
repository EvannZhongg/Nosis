# Scripts

`scripts/` 存放从源码安装和手动维护脚本。它们不属于 `nosis-agent` 包（`pyproject.toml` 只打包 `agent_core`、`agent_runtime` 和 `interfaces`），也不参与运行时装配。

| 脚本 | 用途 |
| --- | --- |
| `install.py` | 构建前端与沙箱、按锁文件创建项目环境并注册全局命令 |
| `migrate_sessions.py` | 迁移 Turn 来源与交互模式、历史缓存用量、ask_user 问答结构及 Session 元数据 |
| `backfill_metadata.py` | 统一补全 Workspace 与 Session 元数据 |
| `rebuild_directory.py` | 从元数据与 Journal 重建 SQLite 目录和历史搜索索引 |
| `benchmark_bridge_startup.py` | 手动基准：对比每会话独立进程与常驻 Bridge 的模型调用开销 |

## install.py

准备 Python >= 3.11、Node.js >= 22（含 npm）、uv 和 Rust stable，并确保命令可在 PATH 中找到。从源码安装只需运行：

```bash
python scripts/install.py --server
python scripts/install.py --server --dev
```

默认安装运行依赖，`--server` 添加 HTTP / WebSocket 支持，`--dev` 添加测试与打包依赖。脚本先检查 uv、Node.js、npm 和 Cargo 是否可用，并校验 Node.js >= 22；Windows 使用 `npm.cmd`。检查通过后，在仓库根目录依次执行：

1. `npm ci`，按 `package-lock.json` 安装前端依赖。
2. `npm run build`，构建 TUI、GUI、飞书及共享协议与客户端。
3. `cargo build --release --locked --manifest-path nosis-sandbox/Cargo.toml`，构建原生沙箱程序。
4. `uv sync --locked`，按所选参数同步 Python 依赖，将环境固定在项目 `.venv`。

任一步失败都会停止，不继续后续构建或注册命令。全部成功后，脚本将 `.venv` 中由包元数据生成的启动器复制到 `uv tool dir --bin` 指定的命令目录，并执行 `uv tool update-shell` 设置 PATH。三个平台均复用生成启动器中指向项目 Python 的路径，不创建独立工具环境，也不在启动时重新同步依赖。

首次设置后按提示重开终端，即可在任意目录运行 `nosis`、`nosis-server` 和 `nosis-bridge`。依赖、前端或原生 helper 修改后，重新运行安装脚本即可完成安装、构建与入口更新；移动源码目录后也需重新安装。使用过 `uv tool install` 的环境应先执行 `uv tool uninstall nosis-agent`。

## rebuild_directory.py

缺库、缺表或打开时发现数据库损坏会触发自动重建。若需手动刷新已有记录，先退出 Nosis（包括常驻宿主和 Bridge），在仓库根目录执行以下命令之一。

```bash
python scripts/rebuild_directory.py
python scripts/rebuild_directory.py --sessions-dir /path/to/sessions
```

脚本读取指定 Session 根目录（默认 `~/.nosis/sessions`）下的 `workspace.json`、`session.json` 和 Journal，在一个事务中重建同级 `directory.sqlite` 的 `workspaces`、`sessions` 与 `documents`，包括嵌套子会话。脚本不改写 JSON 或 Journal，不补缺失字段。离线修改元数据或 Journal 后，可再次执行此脚本同步目录与搜索索引。

## backfill_metadata.py

完全退出 Nosis（TUI、GUI、常驻宿主与 Bridge）后执行：

```bash
python scripts/backfill_metadata.py
python scripts/backfill_metadata.py --sessions-dir /path/to/sessions
```

默认目录为 `~/.nosis/sessions`。脚本扫描根目录下的 Workspace、各 Session 和嵌套 `subagents` 会话，跳过隐藏目录及 Artifact，不改写 Journal。每个 Workspace 先补 `workspace.json`，再补 Session 字段，避免迁移写入产生的文件修改时间影响 Workspace 历史时间推算。

已有 `workspace.json` 仅在 `name` 为空时补全名称，保留其余字段；名称非空的文件不改写。

生成文件包含 `workspace_id`（现有目录名，即绝对路径的 URL 编码）、`path`（解码后的绝对路径）、`name`（路径目录名；根目录使用路径 anchor，如 `F:\` 或 `/`）、`created`、`updated`。时间统一使用 UTC ISO 8601 格式：`created` 取各 Session 首条事件的最早时间；无事件的 Session 使用 Journal 或 `session.json` 的文件创建时间（系统不提供时使用修改时间）。`updated` 取这些文件的最近修改时间，且不早于 `created`。历史打开 Session 的时间未被记录，因此补全值只能由现有文件推算；补全后正常使用 Session 会继续刷新 `updated`。

已有 `session.json` 只补缺失字段，保留所有已有字段和值。Session ID 取目录名，Workspace ID 取所属 Workspace 目录名，子 Agent 继承同一 Workspace ID。时间按该 Session 的首条事件与文件时间推算，规则与 Workspace 相同。缺少 `session.json` 的 Journal 可先用 `migrate_sessions.py` 生成基础元数据。

升级到 SQLite 目录版本 2 前，已有会话需运行本脚本。脚本按 Journal 顺序统计 `context_archived` 事件，将次数写入 `compression_count`，将最后一次事件的 `item_cursor` 写入 `archived_item_cursor`。没有压缩时两者均为 0。尚未结束的 Turn 中已生效的压缩也计入，失败或重试的模型调用不计入。

脚本还从 Journal 恢复缺少的标题、活动标记和最后一次 Turn 结束时的 `item_cursor`。结束事件没有游标时，按该事件之前的 `message_appended` 数量计算，排除后续未结束的 Turn。缺少的 `routing_summary` 和 `routing_summary_item_cursor` 分别初始化为 `null` 和 `0`。没有 Journal 的记录使用新会话的默认字段，不会出现在会话列表中。

写入复用 Core 的元数据格式与原子文件替换。补全了任一 Workspace 或 Session 后，脚本自动从元数据重建同级 `directory.sqlite`。重复运行不会改写字段已齐备的文件，Runtime 不包含旧数据补全逻辑。

## migrate_sessions.py

Session Journal 是 append-only 的 JSONL 记录。当前 Runtime 校验 Turn 和 Job 的状态转移，并直接读取 `turn_started` 的 `source`、`interactive` 和模型用量的缓存字段。缺少这些字段或在 Job 完成后才记录逐题答案的旧日志必须先迁移。升级后、首次启动 Nosis 之前执行（需要 Python >= 3.11）：

```bash
# 先完全退出 Nosis（TUI、GUI 与 Bridge），再执行
python scripts/migrate_sessions.py
python scripts/migrate_sessions.py --sessions-dir /path/to/sessions
```

默认目录为 `~/.nosis/sessions`。脚本行为：

- 逐行校验 JSON；遇到非法事件立即中止，出错日志不改写。
- 只处理会话自身的日志（文件名与所在目录同名），Artifact 等其它 `.jsonl` 不受影响。
- 按 Session 加锁。Windows 下跳过仍由 Runtime 持有写入权的 Journal，并打印对应路径。
- 迁移自动化来源。已有 `scheduled` 以及通过同级 `schedule.jsonl` 或 `automation.jsonl` 运行记录识别的无来源 Turn 会写入 `source=automation`、`interactive=false`，对应首条任务消息写入 `origin=automation`。子会话缺失来源时使用 `delegation`。离线迁移时请一并提供运行日志。
- 同级 `agent_config.json` 中主 Agent 与角色的 `scheduled_task` 开关改名为 `automation`，保留显式指定的新值，修改前备份为 `agent_config.json.bak`。脚本不迁移旧任务定义。
- 为 `model_completed.usage` 补充缺失的缓存读写字段，值为 `null`；已有数值（含 `0`）和 `usage: null` 保持不变。历史缓存命中量无法从总 token 数还原，不纳入会话命中率的分子和分母。
- 将 `ask_user` 的历史单题参数改为 `questions` 数组，单题固定使用 `id: "q1"`、`multiple: false`，补齐 `allow_free_text`，移除旧的 `background` 参数。同步更新助手消息中的 Tool Call 和 `tool_started` 事件；无效参数原文和失败结果保留。
- 将同步工具结果与后台 Job 的旧单题答案改为 `questions` / `answers`，选项答案保存为 `options: [{id, label}]`，文字答案保留原文。同步工具结果仍使用工具系统的 `ok/output` 包装。
- 移除已完成提问 Job 的整组 `result_content`，保留统计摘要。将整组答案拆为逐题的 `job_result_available` 事件，已有逐题记录不重复生成。旧版脚本追加在完成事件后的答案移至 Job 完成前。已交付的整组答案改用逐题 ID 确认，历史消息正文保留。
- 写回前用 Core 回放校验状态转移。改写时按事件顺序重新编号 `seq`，保留已有 `event_id`。非法转移导致迁移中止，原日志不改写。
- 优先从原 Tool Call 恢复完整的问题和选项；只有单题 Job 结果而没有原调用时，保留结果中已有的问题文字，不虚构丢失的选项。已投递的历史文字不改写。
- 需要改写的日志先保存一份 `<name>.jsonl.bak`（内容是这次迁移前的日志），后续再次需要迁移时会覆盖该备份。
- 通过同目录临时文件加原子替换写回，并保留原文件权限。
- 幂等：字段齐备的日志不改写也不生成备份，运行结果输出 `Migrated 0 Session journal(s), skipped N already up to date.`。

迁移只在脚本中执行，Runtime 不补字段、不自动迁移旧日志。
