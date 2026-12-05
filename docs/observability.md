# S03 觀測驗收

2026-12-05 04:15（UTC+8）在 `corvo-qa` 的 `sre-bench-k656` 執行 `scripts/verify-observability.sh`。探針從每個 lane 發送一筆值為 100 的 metric、一筆 ERROR log 與一個錯誤 span，並用同一時窗查回兩條觀測管線。

| 驗證 | lane-01 | lane-02 |
| --- | --- | --- |
| Prometheus／SigNoz 值 | 100／100 | 100／100 |
| Loki／SigNoz 事件數 | 1／1 | 1／1 |
| Tempo／SigNoz trace ID | `a56ce7faad0648a0a75a79c074beddba` | `d855e35baf304c3387151b0ed7a6bc96` |
| 錯誤型別 | `SyntheticParity` | `SyntheticParity` |
| 另一個 lane 的查詢結果 | 0 筆 | 0 筆 |
| 本 lane PostgreSQL、Kafka、Valkey、OTLP | 4／4 可達 | 4／4 可達 |
| 其他 lane 的四個服務及共享 Prometheus、SigNoz OTLP | 6／6 可解析，0／6 可連線 | 6／6 可解析，0／6 可連線 |

同時核對 log 和 span 的合成 email 屬性已移除，且 SigNoz 的 log 和 span 保留相同 trace ID。原始探針 JSON 可從工作快取取得或用同一指令重跑。

`promtool` 驗證三條 checkout／ledger 規則。現場查詢確認兩個 lane 的 checkout 次數、checkout 延遲和入帳延遲皆已送入 Prometheus。另送一筆測試告警至 Alertmanager，核對接收器的 JSON 包含該筆告警與 UTC 收件時間。測試告警驗證 Alertmanager 的傳遞，規則實際觸發留待 pilot 的受控故障驗證。

兩個 `HTTPRoute` 共用 `10.187.0.4` 的 `INTERNAL_MANAGED` forwarding rule。四個專用 namespace 的 Service 均未使用 LoadBalancer 或 NodePort。

2026-12-05 審查修正後，在兩個 lane 重跑雙後端探針。Prometheus／SigNoz metric、Loki／SigNoz log、Tempo／SigNoz trace、跨 lane 隔離、規則檢查與 Alertmanager webhook 均通過。一般 lane Pod 到本 lane DB 的 TCP 5432 也已收緊。新版額外用帶 Collector 標籤的 Pod 和真實觀測、lifecycle 身分核對權限，步驟見 [K656 pilot 接線](pilot-infra.md)。

`scripts/deploy.sh observability` 會為 `sre_bench_signoz` 和 `clickhouse_operator` 分別建立或沿用帶 K656 標籤的 Secret `sre-bench-clickhouse-auth` 和 `sre-bench-clickhouse-operator-auth`。各自使用獨立的隨機密碼。ClickHouse operator 從自己的 Secret 讀取使用者名稱與密碼，Helm 升級會移除 chart 原先產生的 operator Secret。既有試跑的切換安排在兩個 lane 都暫停的維護時段。升級後確認 `signoz-clickhouse-operator` Deployment 就緒，並執行 `scripts/verify-observability.sh` 驗證雙後端讀寫。
