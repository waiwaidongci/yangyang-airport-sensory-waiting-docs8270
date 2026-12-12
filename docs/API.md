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

## 答复抽查动作

抽查动作同样走 `POST /v1/actions/{action}`，字段、限值与错误码见
[答复抽查操作说明](SPOTCHECK.md)：

| 动作 | 说明 |
| --- | --- |
| `make-spot-batch` | 按点名对与两条限值制签，不可行时返回 422 且不落库 |
| `read-spot-batch` | 回读签型、对照总数、最坏漏签数与制签快照 |
| `register-spot-draw` | 登记抽到的签号，并发只认一个且重试不改结果 |
| `read-spot-report` | 读取可签比例与 2K 无偏估计报告 |
| `record-spot-review` | 仅针对抽中三份答复的迟到复核 |
| `issue-spot-guide` | 复核通过且当下资料、权限检查通过后签发 |
| `publish-spot-material` | 登记现行资料版次 |
| `find-spot-receipt` | 按指南号回查已签发回执 |
