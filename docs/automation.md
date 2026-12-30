# 自动化任务

Nosis 运行期间，Bridge 进程中的 `RuntimeServices` 管理所有自动化任务。需要在客户端关闭后继续运行时，可使用常驻的 `nosis-server`，包括 `--no-http` 模式。独立 Bridge 退出时会停止触发器。

## 工具

主 Agent 通过 `automation` 工具管理任务。创建时提供 1–80 字符的标题、完整的本地执行指令和一个触发器。指令应保留用户的原始意图、执行目标与约束。

```json
{
  "action": "create",
  "automation": {
    "title": "工作日检查报告",
    "prompt": "每个工作日检查工作区内的构建报告，列出失败项和对应日志路径。只读检查，不修改文件。",
    "trigger": {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "Asia/Shanghai"},
    "session": "dedicated",
    "max_runs": 10
  }
}
```

| action | 参数与效果 |
| --- | --- |
| `list` | 默认查询活跃和排队中的任务。可传 `include_inactive`、`limit`（默认 20，最多 50）、`offset`。返回前 100 字符的指令预览及 `next_offset`。 |
| `get` | 使用 `automation_id` 查询完整定义、目标会话、运行次数、最近的触发器异常和事件截断标记。 |
| `update` | 传 `automation_id` 和非空 `changes`。可修改标题、指令、触发器、`enabled`、`end_at`、`max_runs` 和独立会话的权限。 |
| `delete` | 指定 `automation_id`，删除定义、取消订阅。保留 Session 和运行记录。 |
| `list_events` | 查询已启用 MCP Server 的事件类型，可按 `server` 过滤。返回 `items` 和各服务器的 `errors`。 |

默认的 `dedicated` 在创建时分配独立 Session，继承当前工作区、模型和权限。后续触发复用同一个目标。`current` 直接绑定当前主会话，不接受 `permission_preset`。二者都记录 `origin_session_id` 与 `target_session_id`，创建后不能重新绑定。Turn 使用目标会话当时的权限，不能弹出审批或提问。

`max_runs` 是正整数，按提交到队列的 Turn 计数，包括失败或取消的 Turn。重叠跳过、空轮询、条件检测失败和未命中都不计数。`end_at` 需要带时区的 ISO-8601 时间。更新时传 `null` 可移除对应限制。暂停阻止后续触发，已提交的 Turn 仍按队列执行。

## 触发器

- `{"type":"once","at":"2030-05-10T08:30:00+08:00"}` 只执行一次。
- `{"type":"interval","seconds":900}` 按固定间隔执行，可用 `start_at` 指定带时区的起点。
- `cron` 使用五字段表达式和 IANA 时区，默认 UTC。时间任务保留原有的错过执行及重叠跳过策略。

### MCP 事件

先调用 `{"action":"list_events"}`，依据返回的 `server`、`name` 和 `inputSchema` 创建订阅。例如，某个服务声明了以下事件时，可以使用这个触发器。

```json
{"type":"mcp_event","server":"builds","name":"build.finished","arguments":{"project":"demo"}}
```

Nosis 通过 [MCP Events 扩展](https://modelcontextprotocol.io/extensions/events/overview) 的 `server/discover` 协商能力，分页调用 `events/list`。模型只看到当前部署可以订阅的事件及其名称、描述、参数结构和载荷结构。触发器只保存事件来源、名称和过滤参数，任务 prompt 留在本地。

MCP 客户端在每次建立订阅时，根据事件声明和当前部署的接收能力，按以下顺序选用一种交付方式。任务无需指定交付方式。重启后可以重新选择，并从已保存的游标继续。

| 优先级 | 交付方式 | 使用条件 |
| --- | --- | --- |
| 1 | HTTPS Webhook | 部署已为该 MCP 服务接入可信的 HTTPS 接收端。客户端通过 `events/subscribe` 订阅、按租约续期，通过 `events/unsubscribe` 取消。 |
| 2 | 推流 | Runtime 可维持长连接，服务端支持 `events/stream`。 |
| 3 | 轮询 | 服务端支持 `events/poll`，客户端按服务端建议的间隔查询。 |

内置 Bridge 支持推流和轮询，不开放公网回调端口。仅开启 GUI 的 HTTP 服务不会启用 Webhook。没有可用交付方式时，`list_events` 隐藏该事件，直接创建也会被拒绝。

创建或启用即订阅。将 `enabled` 改为 `false` 时，客户端会停止轮询、关闭推流或注销 Webhook。恢复时沿用上一次的游标，能否补发取决于服务端的重放能力。`truncated=true` 表示服务端报告有缺口。替换触发器会清除旧游标、待交付事件和条件状态。订阅异常可通过 `trigger_error` 查看，修复后暂停再启用可重新订阅。

### Probe

先用已有的文件工具编写工作区内的 Python 脚本，在同一工作区沙箱测试后注册。例如下面的脚本检查报告是否出现。

```python
import json
from pathlib import Path

report = Path("build/report.json")
print(json.dumps({"matched": report.is_file(), "data": {"path": str(report)}}))
```

```json
{"type":"probe","script":"checks/report.py","seconds":60}
```

脚本使用标准库，通过 `python -I -S -B -X utf8 -` 的标准输入执行，工作目录为任务工作区。每次检查要求启用 shell，目标 Session 仍绑定原工作区并拥有无人值守工作区权限。即使拥有 Full Access 也只使用平台的工作区沙箱。最多并行两次检测，同一任务只允许一次在途检测。脚本上限 64 KiB，超时 5 秒，标准输出上限 16 KiB。

脚本应以零退出码结束，只输出一个 JSON 对象，包含布尔值 `matched` 和可选的 `data`。初始条件为假。首次为真时唤醒，持续为真时不重复触发。检测失败不会重置条件。检测过程不调用模型。

## 投递与恢复

触发器只提交工作。Session 串行队列按接收顺序执行用户输入、自动化 Turn 和后台结果。自动化不会抢占已有 Turn，也不会注入正在处理的输入。自动化 Turn 本身允许取消，拒绝中途 steer。Bridge 通过 `automation_turn_started` 通知已附着的客户端。消息使用 `origin=automation`，外部数据按不可信 JSON 处理，不能授予权限。

`automation.jsonl` 保存定义、触发器状态、待交付事件和执行记录。事件和游标在同一条记录中提交。按每个订阅的事件 ID 去重，保留待处理 ID 以及最近 256 个 ID。单个 MCP 事件最多 32 KiB。一次最多合并 16 条事件，剩余事件等待该任务的前一次 Turn 完成后继续投递。重启后恢复排队中的事件批次，已开始而未完成的 Turn 标记为中断，以免重复执行副作用。

升级至 Bridge 13 时，请在停止 Nosis 后运行 [Session 迁移脚本](../scripts/README.md)。脚本更新工具开关和历史消息来源。旧 `schedule.jsonl` 中的任务定义不会自动启用。
