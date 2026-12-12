# 答复抽查（spot-check）操作说明

西厅早班的六份问询由班长组成一批，新增的抽查动作在同一套事务接口、SQLite
WAL 存储和 HTTP/CLI 入口下运行。两个柜台都使用班长账号，所有写动作支持
`Idempotency-Key` 重放。

## 抽样与制签的数学约定

- 每批固定六份答复，位置编号 1–6；制签产生六张签，每张签写三份不同答复。
- 合规签型要求每份答复恰好在三张签上出现，因此质检员均匀抽一张签时，每份
  答复被抽中的概率都是 3/6 = 1/2。
- 设签上可签答复数为 K（0–3），报告给出比例 K/3，并用 2K 无偏估计整批六份
  中可签的总数：每份答复入样概率为 1/2，E[2K] 正好等于整批可签总数，抽签
  带来的波动不会系统性偏高或偏低。
- 师傅点名的一对答复每同处一张签就计一次对照机会；`comparison_total` 是所有
  点名人对的同签次数之和。
- 对任意一对答复，最坏漏签数 = 六张签里两张答复都不在的签数。两份答复最多
  覆盖 3+3 个签位，因此最坏漏签数不可能低于 2。
- 服务枚举全部 550 个合规签型，按“先最大化对照总数、再最小化最坏漏签数”的
  字典序选 Pareto 最优签型，同分时取字典序最小的规范布局，结果对相同输入
  完全确定。枚举结果按点名对集合缓存（有界 LRU），两柜台并发制签的实测
  p95 约十几毫秒，满足 250 毫秒预算。

## 动作清单

| 动作 | 用途 |
| --- | --- |
| `make-spot-batch` | 提交批号、班长、六份答复、点名对和两条限值，制签或返回无法抽查 |
| `read-spot-batch` | 班长凭批号回读六张签内容、对照次数、最坏漏签数和制签时快照 |
| `register-spot-draw` | 柜台凭批号登记现场抽到的签号；并发只认一个，重试不改签号和报告 |
| `read-spot-report` | 凭批号读取抽查报告（比例、可签数、无偏估计） |
| `record-spot-review` | 迟到复核，仅允许本批抽中的三份答复；结论 passed/rejected |
| `issue-spot-guide` | 复核通过且当下资料与权限检查均通过时签发指南 |
| `publish-spot-material` | 登记一版现行资料，供签发时的当下资料检查引用 |
| `find-spot-receipt` | 按指南号回查已签发回执 |

### `make-spot-batch` 请求

```json
{
  "batch_id": "west-morning-1",
  "supervisor": "banzhang-1",
  "min_comparisons": 4,
  "max_worst_miss": 2,
  "named_pairs": [[1, 2], [3, 4], [1, 5]],
  "replies": [
    {"question_id": "q-1", "answer_seq": 1, "issuable": true,
     "reason": "morning material v7", "material_version": "mat-v7"}
  ]
}
```

- `replies` 必须恰好六项，`question_id` 互不相同；`(question_id, answer_seq)`
  全局唯一，保证一次答复只参加一批。
- `named_pairs` 取 1–15 个不同的位置对，每对只能点一次；同对反向写法视为重复。
- 同时满足 `comparison_total >= min_comparisons` 且
  `worst_miss <= max_worst_miss` 才落库；否则返回 422
  `spot_design_infeasible`，本批不留任何数据，班长应改限值或放弃本批抽查。
- `max_worst_miss < 2` 一定无法满足，这是组合下界而非实现限制。
- 每份答复的 `issuable` 是制签瞬间的可签快照；之后临时封路告示生效、通道
  重新开放或资料换版都不会改写报告。

### 登记与报告

`register-spot-draw` 以批号为主键写入唯一登记行。两个柜台并发登记不同签号
时，一个事务先提交即生效，其余请求返回 `replayed: true` 和同一份报告；
重试不会改换已登记的签号。报告字段：

- `sampled_positions`：签上三份答复的位置；
- `issuable_sampled`、`issuable_ratio: [K, 3]`、`issuable_percent`：当时可签
  占比；
- `estimated_issuable_total`：2K，整批可签总数的无偏估计。

### 暂停、复核与签发

- 登记成功后，抽中的三份答复即处于抽查暂停状态：未复核不能签发，已备好未发
  的指南同样等待；未抽中的答复不受本批影响，照常办理。
- `record-spot-review` 只接受抽中位置，非抽中位置返回 422
  `spot_review_outside_sample`。同一答复的复核结论一次定稿，重复且一致的请求
  幂等返回，结论冲突返回 409 `spot_review_conflict`。
- `issue-spot-guide` 要求复核结论为 `passed`，并显式传入当下的
  `permission_ok`、`material_ok` 和 `current_material_version`（资料版次须先经
  `publish-spot-material` 登记）。判错（rejected）的答复永久不再签发；旅客
  后续追问走原有问答流程照常受理。
- 已签发指南按 `guide_id` 经 `find-spot-receipt` 永久可查原回执，重复签发请求
  幂等返回同一回执。

## 错误码

| HTTP | code | 含义 |
| --- | --- | --- |
| 403 | `spot_supervisor_denied` | 非本批班长账号访问 |
| 403 | `spot_permission_denied` | 当下权限检查未过 |
| 404 | `spot_batch_unknown` / `spot_reply_unknown` / `spot_receipt_unknown` | 批号、答复位置或回执不存在 |
| 409 | `spot_batch_exists` / `spot_reply_already_batched` | 批号占用，或答复已参加过一批 |
| 409 | `spot_not_registered` | 未登记抽签就读报告或发起复核 |
| 409 | `spot_review_conflict` / `spot_material_unknown` | 复核结论冲突，或资料版次未登记 |
| 410 | `spot_reply_rejected` / `spot_material_stale` | 答复判错禁签，或当下资料检查未过 |
| 422 | `spot_design_infeasible` / `spot_review_outside_sample` | 限值无法满足，或复核对象不在抽中三份内 |
