# S02 健康基線

2026-12-05（UTC+8）在 `corvo-qa` 的 `sre-bench-k656`，透過內部 Gateway 對兩個 lane 同時執行 600 秒 Locust 基線。每個 lane 使用種子 656、五個使用者、每位使用者每秒約四個任務。任務按 70／20／10 的權重瀏覽、讀購物車與 checkout。Checkout 任務先送一筆寫入購物車請求，故 HTTP 速率高於任務速率。

## 結果

| 指標 | 健康門檻 | lane-01 | lane-02 |
| --- | --- | --- | --- |
| HTTP 請求數／平均每秒速率 | — | 13,144／21.94 | 13,137／21.94 |
| Checkout 成功率 | ≥99% | 100%（1,160／1,160） | 100%（1,160／1,160） |
| Checkout p95 | ≤750 ms | 99.845 ms | 95.061 ms |
| 入帳 p95 | ≤30 秒 | 0.095 秒 | 0.089 秒 |
| 漏單或入帳記錄不完整 | 0 | 0 | 0 |
| 重複訂單 ID | 0 | 0 | 0 |
| 成功 checkout 未恰好付款一次 | 0 | 0 | 0 |
| 失敗 checkout 仍付款 | 0 | 0 | 0 |

兩個 lane 都通過。基線開始時 Collector 正在重部署，前段有部分 OTLP 發送失敗。表中的 SLO 和完整性統計來自這輪完整的 Locust 請求紀錄、PostgreSQL 訂單及付款記錄。Collector 恢復後已另行通過[雙管線探針](observability.md)。

## 方法

- Checkout 成功要求 HTTP 200 和有效的訂單 UUID。Checkout p95 取成功請求的端到端時間。
- 入帳延遲從 checkout 開始計至 PostgreSQL 寫入訂單，並核對至少一筆明細及恰好一筆承運記錄。付款 mock 用 trace ID 核對每筆成功訂單恰好付款一次，失敗請求不應付款。
- 可用 `scripts/baseline.sh --lane lane-01 --seconds 600` 重跑，`lane-02` 同理。JSON 輸出含 run ID、SLO、完整性計數與驗收結果。原始測試 JSON 保存在專用工作快取。
