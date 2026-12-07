# lane-01 產品觀測入口

2026-12-07 核對現場時，Prometheus、Loki 與 Tempo 由兩條 lane 共用，Loki 的租戶分離關閉。逐 lane Collector 只收遙測。既有 ClickHouse 入口使用自己的 JSON 查詢合約。P01 的 Grafana connector 與 P04 的原生工具應透過本入口取用 lane-01 資料。

| 訊號 | 查詢和回傳範圍 |
| --- | --- |
| Prometheus | 限 checkout 計數、延遲 histogram 與有 lane 標籤的 Catalog 容器 CPU／CFS 序列。每個 selector 在上游聚合前帶入 `srebench_lane="lane-01"` 及允許的來源。可用 `rate`、`increase`、基本聚合、除法及 `histogram_quantile`。回傳核准的 workload、outcome、bucket 和數值。 |
| Loki | 以相同 lane 標籤及核准服務查詢，逐 stream 核對 lane。保留 workload、時間、級別與去敏訊息。結構化訊息只取 `message` 或 `msg`，不轉送 metadata。文字篩選對遮蔽後的訊息做區分大小寫的字面比對。 |
| Tempo | TraceQL 搜尋強制 `resource.srebench.lane = "lane-01"`，可再加單一服務條件。完整 trace 的每個 resource batch 與 span 都要通過核對。回傳服務、去敏操作名稱、狀態與症狀、HTTP／RPC 狀態與方法、例外類型與訊息、時間與父子關係。trace／span ID 以當輪別名表示。 |

Tempo 的 trace resource 白名單接受帶 `srebench.lane="lane-01"` 的 `flagd`，讓包含旗標評估的 Checkout trace 保留完整的時間與父子關係。`flagd` span 一律使用固定名稱 `flagd`，只輸出 lane、服務、時間、別名 ID、父子關係及狀態碼。入口捨棄原名、狀態訊息、span attributes 與 events，防止產品從這些欄位讀到旗標名稱、注入值或 gold label。Tempo 的服務篩選和探索、Prometheus 與 Loki 沿用原有服務清單。

標籤與 datasource 探索使用固定清單。入口拒絕任意上游、寫入、管理端點，以及無法限制 scope 的語法。兩條 Prometheus 表單 POST 路徑供 HolmesGPT 查詢，送往上游的一律是 GET。代理會限制併發、速率、回應大小及查詢時間窗。時間窗由可信的 coordinator 給定，最長一小時。R06 的窗口應從本輪開始算，預留 Prometheus 的 30 秒 lookback 或查詢本身要求的歷史長度。以既有 lane Lease 串行執行產品輪次，結束時即收回轉送和清除資源。

lane Collector 與產品入口用同一套文字遮蔽規則，包含憑證、授權 header、URL 帳密、電子郵件、信用卡號、電話及具名的個資欄位。兩條入口都保留症狀，例如 `product-catalog timeout` 或 `DeadlineExceeded`。P03 只接當輪經同一 Collector 遮蔽的資料，與 P01／P04 用同一診斷樣本預演。

具名欄位的未加引號值會遮到下一個欄位分隔符或行尾，包含 `passwd` 等只用空格接值的寫法。自由文字中的街道地址仍可能未被遮蔽，產品預演請使用合成地址。

## Catalog CPU／CFS

`sre-bench-catalog-cadvisor` 在既有觀測池用 5m CPU、64Mi 記憶體 request。內建的 Prometheus scraper 每 15 秒透過 TLS 抓 K656 lane pool 的 kubelet `/metrics/cadvisor`。專用身分只需 list/watch nodes 和 get nodes/metrics。抓取前限制為 K656 既有 lane pool 的內網節點。寫入前只保留兩個 lane namespace 的 `product-catalog` 容器、CPU usage、CFS periods、throttled periods 和 throttled seconds。依 namespace 加上 `srebench_lane`。每次抓取至多 4 個節點、每節點 64 個保留樣本。Pod 與 cgroup ID 留在後端區分 rollout 前後的 counter，產品查詢省略這些欄位。

單一 scraper 在同一次讀取後經 OTLP 送相同資料點至共用 Prometheus 與 SigNoz。P03 的正式產品身分仍只使用當輪獨立 SigNoz。Coordinator 建立該輪 OTLP 路由時，將同一來源的 CPU datapoints 依 `srebench_lane` 和本輪時間窗過濾後送進臨時 SigNoz，checkout、logs 與 traces 沿用同一 lane 的去敏 fanout。接線及驗收是 P03 開跑條件，需用實際 MCP 身分核對四個 CPU 序列及其時間窗。含兩條 lane 的共用 SigNoz 只供平台驗證分流。

`scripts/deploy.sh observability` 包含 scraper。若只要部署或回收 scraper，使用 `python3 infra/render.py cadvisor` 產生這組資源。環境變數 `SRE_BENCH_API_IPS` 沿用部署腳本取得的 Kubernetes Service IPv4 與 EndpointSlice IPv4，NetworkPolicy 才能允許 node discovery。回收時將同一份輸出交給 `kubectl delete -f -`，包含專用 RBAC。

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
| P01 OpenSRE | Grafana base URL `http://127.0.0.1:8082`。固定版 CLI 需要非空 `GRAFANA_READ_TOKEN` 才會註冊 Grafana。harness 傳入非秘密佔位字串 `srebench-loopback`，代理轉送時捨棄產品的認證 header。使用 UID `prometheus`、`loki`、`tempo`，Grafana connector 用 `GET /api/datasources` 及原生 datasource proxy 路徑。 |
| P02 Nuphos | **暫停正式產品輪次**。沿用本輪 team／viewer、單輪 thread 與 `grafana.sock`，待 adapter 實作、驗收後啟用。Adapter 必須解析 `POST /api/ds/query`，只接受三個固定 datasource UID 和本入口支援的查詢，經本入口強制 lane、時間窗和欄位，再轉成 Grafana data frame。Alert API 只讀本輪去敏事件。拒絕未核准 UID、表達式、上游 URL、請求 header 與任何寫入；驗收必須確認業務查詢成功且混入 lane-02、窗口外資料或寫入都被擋。 |
| P04 HolmesGPT | `prometheus/metrics`、`grafana/loki`、`grafana/tempo` 依序指向 `http://127.0.0.1:8083`、`http://127.0.0.1:8084`、`http://127.0.0.1:8085`。8085 relay 允許健康檢查、限 scope 的搜尋、固定標籤的探索，以及 `GET /api/v2/traces/<32hex>`。先搜尋取得當輪 trace 別名，再讀明細。 |

## Harness 本機接線

`harness.live.product_native.native_cli` 只接受 P01、P04 和 lane-01。Coordinator 傳入已固定的本機 port-forward 埠、單輪輸入與 socket 目錄，以及 `KubernetesScope`。Scope 和 #19 observer 使用相同 UTC 起訖時間。Scope 傳入實際 Lease handle 的 `assert_owned`。代理在查詢前與回應前檢查租約及時間，續約仍由正式 runner 負責。HolmesGPT 的單輪設定使用 `holmes_native_toolsets()` 的工具設定。

Coordinator 透過已登入的 GKE DNS 端點模擬使用當輪獨立的 lane ServiceAccount。Role 限該 lane 的 Pods、Services、Endpoints、Events、Deployments、ReplicaSets、StatefulSets、DaemonSets、HPA 和 EndpointSlices 的 `get/list/watch`，以及 `get pods/log`。產品使用 `/input/kubeconfig`，其中只有 `https://127.0.0.1:8086`、單輪 CA 和本機讀取 token。TLS 私鑰只掛載於 relay。

Kubernetes 保留核准 workload 名稱、CPU／記憶體 request 與 limit、replica、狀態、單輪事件及日誌級別。Pod、ReplicaSet、事件與 UID 採同輪別名。分頁和有限 watch 使用受同輪資源與 selector 約束的游標。支援核准欄位的精確相等及不相等條件。拒絕跨 namespace、叢集資源、Secrets、任意轉送與寫入。Pod logs 限輪內、最多 400 行，回傳時間與級別。

Coordinator 持有正式 Lease 期間，為已部署的 observer 設定單輪 UTC 時窗並驗證其程式雜湊。輪後先停 Unix socket relay 和 port-forward，再還原 observer 原時窗並清掉當輪新增的唯讀 RoleBinding、Role 和 ServiceAccount。Harness 確認原工作負載通過健康窗後交還 Lease。

正式驗收依序查 Prometheus、Loki 和 Tempo。若 observer 回 429，驗收等一個限速窗口，再用相同條件重試一次。第二次被拒或其他 HTTP 錯誤即停止該階段。

固定版 HolmesGPT 在註冊 Loki 與 Tempo 時各送一個固定的示範查詢。Relay 只把這兩個精確探針改寫為核准的 checkout 讀取，保留 Loki 的起訖時間。Scoped observer 回成功時，relay 回空的標準查詢結果。正式取證仍走產品原生的查詢與相同的 scope 檢查。

固定版 OpenSRE 使用本機 `tool_search` 發現按需載入的工具。模型 gateway 先保留這些工具定義，收到同一對話中對應的搜尋結果才把已核准的定義加入下一次模型請求。Gateway 保留搜尋結果文字，移除供應商專用的延遲載入欄位及參照，並持續拒絕伺服器端工具。新工具定義會改變當輪模型請求的快取前綴，實際 token 與費用依收據記錄。

## 私有執行診斷

產品 CLI 失敗時，coordinator 從 stderr 去除終端控制碼，遮蔽含折行的當輪能力憑證，再套用與觀測入口共用的文字去敏規則，保留最多 4,096 個 UTF-8 bytes 的尾端。結果連同退出碼寫入僅檔案擁有者可存取的 journal 事件 `product_cli_diagnostics`。超過 1 MiB 的串流會繼續讀到結束，事件只記 `capture_limit`，避免保存截斷的憑證或私鑰。擷取、去敏或寫入失敗時盡可能留下不含文字的 `capture_failed` 記錄，原始產品錯誤照常傳回。stderr 只保留於私有 journal。

原生產品 gateway 在第一次額度拒絕時，記錄 `model_budget_rejected` 的截止 UTC、階段、已扣用量、守衛已扣金額與餘額。用單輪 journal 對照退出碼、拒絕分類及既有回執。生成前被擋下的請求只會留下拒絕事件。保留原生產品單輪的 `budget_exhausted` 結果；共同軌 demo 沿用既有預算回應。若舊輪缺少截止記錄與 stderr，本機重現後仍應保留當次退出原因未知。 [原生產品額度與結果格式](products-v2.md#首輪協議與費用)

## 驗收

```bash
python3 -m unittest discover -s infra/product-observation -v
SREBENCH_PRODUCTS_V2_SMOKE_MANIFEST=/path/to/pinned-images.json \
  python3 -m unittest discover -s tests -p test_product_native.py -v
```

本機測試以兩條 lane 的 fixture 覆蓋 cAdvisor 篩選、同服務日誌、症狀保留與去敏、跨 lane 或部分 trace、舊樣本、到期、寫入及管理路徑。部署後以產品 relay 驗證同樣的拒絕條件，另確認產品容器無法直連共用後端、Pod IP 或任意 URL，並核對短暫試跑對觀測節點的 CPU 影響。預演把被拒的查詢語法或工具記為覆蓋缺項，逐產品用相同方式回報。遇到 422 用 `sum by (container)` 或 `sum by (service_name)` 明確聚合。

2026-12-07 在現場 Prometheus 查到健康 Catalog 的 CPU usage。健康 Deployment 無 CPU limit，因此 kubelet 不產生該容器的 CFS counters。用 lane-01 內獨立且有 CPU limit 的短命驗收 Pod 實測，同名 `product-catalog` 容器有四條 CPU／CFS 序列，包括 `container_cpu_cfs_throttled_periods_total{srebench_lane="lane-01",container="product-catalog"}`。驗收 Pod 已移除。正式 R06 計分前再用實際產品身分核對同輪 checkout 計數、p95、故障期間的 Catalog CPU／CFS、日誌症狀與 trace，並與私有 verifier 對帳。若缺少證據，依 products-v2 暫停該項正式比較並記錄缺項。
