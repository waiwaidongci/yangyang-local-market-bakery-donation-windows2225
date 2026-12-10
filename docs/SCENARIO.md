# 街坊面包捐赠批次与取件窗的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`recommend-bakery-donation-pickup` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-bakery-donation-lots` | `accepted` |
| 2 | `publish-donation-windows` | `version` |
| 3 | `measure-donation-lot-splits` | `revision`、`incident_count` |
| 4 | `recommend-bakery-donation-pickup` | `status`、`revision` |
| 5 | `measure-donation-lot-splits` | `revision`、`opened` |
| 6 | `diagnose-incidents` | `incident_count` |
| 7 | `release-donation-handoff` | HTTP 409 |
| 8 | `recommend-bakery-donation-pickup` | `status`、`options` |
| 9 | `measure-donation-lot-splits` | `revision`、`closed` |
| 10 | `compare-invariant-residuals` | `changed_rule_count` |
| 11 | `recommend-bakery-donation-pickup` | `status`、`revision` |
| 12 | `release-donation-handoff` | `status`、`revision` |
| 13 | `inspect-release` | `current_validity` |
