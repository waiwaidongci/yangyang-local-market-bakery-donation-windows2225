# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 装车位交接签单

时间一律使用整分时刻，占用区间左闭右开：从 `m` 开始、占用 `d` 分钟的车使用
`[m, m+d)`。同一车位上的两段占用重叠即冲突。

| 动作 | 用途 |
| --- | --- |
| `analyze-bay-queue` | 按原申请与当时开放的车位，统计独立到法中必然排队的比例 |
| `release-bay-handoff` | 签下交接单：每车至少保留一个原报时刻，并尽量延长清洗班借位 |
| `check-bay-arrival` | 车辆到场按单上时刻报到，指给一个仍可行的可用车位 |
| `inspect-bay-handoff` | 凭单号回读签下的时刻、借位安排与已确认靠位 |

`analyze-bay-queue` 输入 `bays`（开放车位）与 `trucks`（每车的 `truck_id`、
可用 `bays`、`duration_minutes`、可到 `times`）。各车独立选择自己的时刻且机会均等，
响应给出 `total_outcomes`、`queued_outcomes` 与 `queue_rate`；当且仅当某组到法
无论如何安排都有人等时，该组才计入排队。

`release-bay-handoff` 额外接收 `slip_id` 与清洗班申请 `cleaning`（`bay_id`、
`window_start`、`window_end`）。响应中每辆车带 `requested_times` 与
`offered_times`，`cleaning.duration_minutes` 为 0 表示借不出车位。若全场无法同时
签下来，返回 409 `handoff_unsignable` 且不写入任何单据。该动作与
`check-bay-arrival` 可使用 Idempotency-Key 重放；重复报到不会改换车位。
`inspect-bay-handoff` 是只读动作，按主键查询，适合岗亭并发回读。
