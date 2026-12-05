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

## O1 節點隔離後基線

2026-12-05 17:06–17:16（UTC+8），在共享觀測元件搬至 `sre-bench-obs` 後，兩條 lane 同時重跑相同的 600 秒負載。下列是首次隔離的量測，當時 ClickHouse 仍有限制且 lane 池仍允許縮減。

| 指標 | lane-01 | lane-02 |
| --- | --- | --- |
| Checkout 成功率 | 100%（1,160／1,160） | 100%（1,160／1,160） |
| Checkout p95 | 122.588 ms | 147.508 ms |
| 入帳 p95 | 0.110 秒 | 0.134 秒 |
| 漏單、重單或付款核對異常 | 0 | 0 |
| PostgreSQL cgroup 記憶體峰值 | 189.4 MiB | 204.2 MiB |
| PostgreSQL OOM 或容器重啟 | 0 | 0 |

兩條 lane 均通過。付款核對按本輪 trace ID 查詢，讀取量隨本輪筆數增加。在隔離前的一輪，舊核對方法一次載入完整付款歷史，使付款 Pod 中的驗證程序因記憶體不足退出。

兩條 lane 同時負載期間，每台節點約每 20 秒取樣，共 29 筆。驗收時三台節點皆 Ready 且無記憶體、磁碟或 PID 壓力。

| 節點 | CPU p95 | CPU 峰值 |
| --- | --- | --- |
| `default-pool` `6nvb` | 76% | 79% |
| `default-pool` `zxsk` | 27% | 41% |
| `sre-bench-obs` `vzx8` | 81% | 82% |

ClickHouse 取樣最高 2,482m CPU。2.5 核上限在這輪觀測的 6,020 個 cgroup period 中觸發 3,671 次節流。

負載後透過 Grafana 堆疊及 SigNoz 查回兩條 lane 新送出的指標、日誌與 trace。以 SigNoz 的 ClickHouse 應用身分再次查回兩筆新 trace，並確認 Alertmanager webhook 收到測試事件。

### 固定 lane 節點數後的短驗證

17:24–17:27（UTC+8），將 lane 池固定為兩台並重新分散應用後，兩條 lane 各跑 180 秒，均通過。各有 348 筆成功 checkout，漏單、重單和付款核對異常均為零。Checkout p95 分別為 160.556／136.486 ms。每台節點取樣九次，兩台 lane 節點 CPU 峰值為 60%／28%，觀測節點為 77%。兩台 lane 節點保持 Ready 且可排程。這次量測驗證固定節點容量，ClickHouse 資源調整後另跑兩條完整 600 秒基線。

### ClickHouse 資源調整後的基線

2026-12-05 18:01:58–18:11:58（UTC+8），在 Helm revision 8 啟用後，兩條 lane 各重跑 600 秒，均通過。這輪作為後續延遲測試的健康基線。

| 指標 | lane-01 | lane-02 |
| --- | --- | --- |
| Checkout 成功率 | 100%（1,160／1,160） | 100%（1,160／1,160） |
| Checkout p95 | 178.802 ms | 136.650 ms |
| 入帳 p95 | 0.164 秒 | 0.129 秒 |
| 漏單、重單或付款核對異常 | 0 | 0 |
| PostgreSQL cgroup 記憶體峰值 | 242.9 MiB | 264.4 MiB |
| PostgreSQL OOM 或容器重啟 | 0 | 0 |

雙 lane 同時負載期間，每台節點約每 20 秒取樣，共 28 筆。ClickHouse CPU 峰值為 1,895m。Prometheus 和 SigNoz 都按本輪 run ID 查回每條 lane 的 1,160 筆成功 checkout 計數。SigNoz 每條 lane 各有 61 筆累計計數樣本，從 0 到 1,160，跨約 599 秒。

| 節點 | CPU p95 | CPU 峰值 |
| --- | --- | --- |
| `default-pool` `6nvb` | 72% | 80% |
| `default-pool` `zxsk` | 18% | 19% |
| `sre-bench-obs` `vzx8` | 65% | 77% |
