# lane-01 產品觀測入口

2026-12-07 核對現場時，Prometheus、Loki 與 Tempo 由兩條 lane 共用，Loki 的租戶分離關閉。逐 lane Collector 只收遙測。既有 ClickHouse 入口使用自己的 JSON 查詢合約。P01 的 Grafana connector 與 P04 的原生工具應透過本入口取用 lane-01 資料。

| 訊號 | 查詢和回傳範圍 |
| --- | --- |
| Prometheus | 限 checkout 計數、延遲 histogram 與有 lane 標籤的容器 CPU／CFS 序列。每個 selector 在上游聚合前帶入 `srebench_lane="lane-01"` 及允許的來源。可用 `rate`、`increase`、基本聚合、除法及 `histogram_quantile`。回傳核准的 workload、outcome、bucket 和數值。 |
| Loki | 以相同 lane 標籤及核准服務查詢，逐 stream 核對 lane。回傳服務、時間和固定字串的級別，原始訊息和 structured metadata 皆省略。可用精確服務條件及對投影後字串做文字篩選。 |
| Tempo | TraceQL 搜尋強制 `resource.srebench.lane = "lane-01"`，可再加單一服務條件。上游完整 trace 的每個 resource batch 與 span 都要通過核對。透過單輪暫存提供已驗證的明細。回傳服務、狀態、時間與父子關係，trace／span ID 以當輪別名表示，原始名稱和屬性皆省略。 |

標籤與 datasource 探索使用固定清單。入口拒絕任意上游、寫入、管理端點，以及無法限制 scope 的語法。兩條 Prometheus 表單 POST 路徑供 HolmesGPT 查詢，送往上游的一律是 GET。代理會限制併發、速率、回應大小及查詢時間窗。時間窗由可信的 coordinator 給定，最長一小時。R06 的窗口應從本輪開始算，預留 Prometheus 的 30 秒 lookback 或查詢本身要求的歷史長度。以既有 lane Lease 串行執行產品輪次，結束時即收回轉送和清除資源。

## 審查後部署

先檢查既有觀測節點有至少 10m CPU 及 48Mi 記憶體的未配置 request。2026-12-07 查到觀測節點可配置 3920m，已請求 3904m。入口用既有觀測池的一個 Pod，limit 為 50m CPU、128Mi 記憶體。部署沒有新 node pool、Service、Gateway、磁碟或外部端點。如果僅靠現有節點排不下，停止部署。

從簽核版本在 repo 根目錄執行。由 coordinator 將 `RUN_START`、`RUN_END` 設為同一輪的 UTC Unix 秒數，並在取得 lane-01 Lease 後繪製及套用。只有可信的 coordinator 可調整時間窗或建立 port-forward。

```bash
source scripts/gcp.env.sh
manifest="$(mktemp)"
python3 infra/product-observation/manifest.py --start "$RUN_START" --end "$RUN_END" > "$manifest"
kubectl --context "$SRE_BENCH_CONTEXT" apply -f "$manifest"
rm "$manifest"
kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-product-observation \
  rollout status deploy/lane-01-observer --timeout=90s
kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-product-observation \
  port-forward --address 127.0.0.1 deploy/lane-01-observer 18080:8080
```

Pod 只在 loopback 監聽。NetworkPolicy 只准它到三個觀測後端的查詢埠及 DNS。coordinator 將自己的 `127.0.0.1:18080` 經既有單輪 Unix socket relay 接進無網路的產品容器。產品僅取得下表的本機 URL，Kubernetes 身分與 port-forward 保留在 coordinator。

| 產品 | 容器內接線 |
| --- | --- |
| P01 OpenSRE | Grafana base URL `http://127.0.0.1:8082`，read token 欄位留空。使用 UID `prometheus`、`loki`、`tempo`，Grafana connector 用 `GET /api/datasources` 及原生 datasource proxy 路徑。 |
| P04 HolmesGPT | `prometheus/metrics`、`grafana/loki`、`grafana/tempo` 依序指向 `http://127.0.0.1:8083`、`http://127.0.0.1:8084`、`http://127.0.0.1:8085`。harness 現有 8085 relay allowlist 要補 `GET /api/echo` 和 `GET /api/v2/traces/<32hex>`，使用 tag values 工具時也補 `GET /api/v2/search/tag/<允許欄位>/values`。先搜尋取得當輪 trace 別名，再讀明細。 |

每輪結束時先停 Unix socket relay 和它使用的 port-forward。移除專用 namespace 和本次新增的三條上游 ingress policy，然後依 harness 程序交還 Lease。

```bash
kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-observability delete networkpolicy \
  products-lane-01-reader-prometheus products-lane-01-reader-loki products-lane-01-reader-tempo
kubectl --context "$SRE_BENCH_CONTEXT" delete namespace sre-bench-product-observation
```

## 驗收

```bash
python3 -m unittest discover -s infra/product-observation -v
```

本機測試以兩條 lane 的 fixture 覆蓋相同服務、帶原文的日誌、跨 lane 或部分 trace、舊樣本、到期、寫入及管理路徑。部署後以產品 relay 驗證同樣的拒絕條件，另確認產品容器無法直連共用後端、Pod IP 或任意 URL，並核對短暫試跑對觀測節點的 CPU 影響。

2026-12-07 透過暫時唯讀的本機 port-forward 查詢現場後端，確認有 lane-01 的 checkout p95、Loki 日誌與 Tempo 明細。未找到最近 30 分鐘帶 lane 標籤的 Catalog CFS 序列。R06 計分前要用實際產品身分核對同輪 checkout 計數、p95、Catalog CPU／CFS、日誌級別與 trace，並與私有 verifier 對帳。若某項證據缺少，依 products-v2 停止該項正式比較並記錄缺項。
