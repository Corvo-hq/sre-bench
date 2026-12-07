# 基礎設施與觀測契約

## Lane

| Lane ID | Namespace | 內部 Gateway Host |
| --- | --- | --- |
| `lane-01` | `sre-bench-lane-01` | `lane-01.sre-bench.test` |
| `lane-02` | `sre-bench-lane-02` | `lane-02.sre-bench.test` |

Gateway 為 `sre-bench-edge/sre-bench`。測試客戶端在專用 VPC 用該 Gateway 的私有位址及對應 Host。維運可用專用 kubeconfig 和 port-forward。Pod 以個別 namespace 的 Service 短名連線。PostgreSQL `astronomy-db:5432`、Kafka `kafka:9092`、Valkey `valkey-cart:6379`、付款 `payment-mock:8080` 與承運 `quote:8080` 按 lane 分開。Kubernetes 所有權標籤為 `sre-bench=true`、`sre-bench-card=k656`。Lane namespace、服務配置與 Deployment 另帶 `sre-bench-lane=<lane>`。

Harness 在兩個 lane namespace 部署 fault-control、lifecycle 與 observations，並管理各自的 Kubernetes 身分和 namespace RBAC。Infra 提供 namespace、Gateway API、私有入口及下列 Collector 與 webhook 接收點。Lane、edge 及 observability namespace 強制 Pod Security `baseline`，build 及 HTTPS namespace 強制 `restricted`。

Lifecycle 用 HTTPS 狀態查詢取得 Deployment 的 image、generation 與 replica 狀態，原生 Role 只操作指定的控制 ConfigMap。觀測 Role 只讀本 lane Events。DB 直接連線限應用與唯讀 SQL 觀測。Pilot 的 Cloud Build、私有 HTTPS、觀測與預算通知介面見 [K656 pilot 接線](pilot-infra.md)。

Reset 與 qualify 都用同 lane 的 observer DSN 執行 `SELECT to_json(sre_bench_health.pg_hba_ready())`，結果須為布林值 `true` 才能繼續。Reset 在改動合成世代前檢查。Qualify 在讀取故障觀測窗前再次檢查，查詢出錯或規則不符時進入還原與清理。函式以布林值回報已掛載的 `pg_hba_file_rules` 是否符合預期規則和順序，觀測身分只取得執行此函式的權限。重建 `accounting-db` PVC 時，PostgreSQL 會在首次開放 TCP 連線前自動執行憑證安裝與觀測授權。維運也可以用 `scripts/lane-credentials.sh <namespace> reset` 或 `qualify` 執行相同檢查。

Lane 元件用掛載的 ServiceAccount 身分存取 `https://kubernetes.default.svc`。Harness 的 egress policy 只對需要 API 的 Pod 放行 TCP 443。這次部署的 Service VIP 為 `10.189.0.1/32`，EndpointSlice 後端為 `10.187.0.2/32`。重建叢集後，從 `default/kubernetes` Service 的 `clusterIP` 和以 `kubernetes.io/service-name=kubernetes` 查到的 EndpointSlice 取得當下位址。

## 遙測

- 應用送到同 namespace 的 `otel-collector:4317`（OTLP/gRPC）或 `otel-collector:4318`（OTLP/HTTP，`/v1/metrics`、`/v1/logs`、`/v1/traces`）。Lane Collector 僅能向對應的 `otel-fanout-<lane>.sre-bench-observability` 送 OTLP。中央接收器寫入資源屬性 `srebench.lane` 和 `service.namespace`，保留 `service.name`，去識別後再送往兩條管線。
- Prometheus 與 Loki 查詢使用標籤 `srebench_lane`。Tempo 與 SigNoz 使用資源屬性 `srebench.lane`。比對同一時窗與 UTC 時間，trace ID 為 32 位十六進位，span ID 為 16 位十六進位。
- `sre-bench-observability` 的 Prometheus、Loki、Tempo 與 SigNoz 查詢埠僅供觀測 namespace 內部使用。查詢轉接端應用 lane、UTC 時窗與結果上限約束讀取。跨 lane 觀測與維運 API 只供維運及評分流程。
- 12 月 5 日 04:50 UTC 的 pilot 查看期間，Tempo 在 1 GiB 記憶體上限下 OOMKilled，唯讀 trace 查詢逾時。Infra 需恢復 trace 後端並重跑兩條 lane 的 trace 查詢驗證。Pilot 的獨立觀測窗使用 lane 探針、應用事件與唯讀 SQL。
- 快照使用有界時窗及 lane，保留 backend、查詢、取樣粒度、排序和截斷資訊。以相同輸入查詢比對後端，Kubernetes 狀態使用 `resourceVersion`。原始快照與正式案例的保存地由 harness 管理。

## 告警

Alertmanager 使用 `POST http://alert-receiver.sre-bench-observability:8080/alertmanager`。接收器回應 204，將 `received_at`（UTC）和原生 `payload` 寫入單行 JSON。每筆 `payload.alerts[]` 包含 `status`、`fingerprint`、`startsAt`、`endsAt`、`labels`、`annotations`。harness 可用 `fingerprint`、`status`、`startsAt` 去重，保存首次收件時間。Benchmark 的 SLO 警報有 `alertname`、`srebench_lane`、`severity`、`slo` 標籤。

## K656 harness 與 pilot

- K656 映像以專用送件與建置身分發佈到 `asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656`。以無故障 profile 的同一 digest 通過正常流量基線後才注入。
- R06 使用由 lane 身分約束、依 Pod 區分的唯讀 `container_cpu_cfs_throttled_periods_total`。也可用 `--catalog-cpu-observer`，以已驗證正常流量的 Catalog 映像每兩秒讀取同一容器 cgroup v2 的原生 `cpu.stat`。此映像不讀故障設定，獨立發布器從 Catalog 日誌讀取來源時間與 `nr_throttled`。只有同一個受限程序的兩次取樣落在同一觀測窗且計數增加，才將限流訊號記在該窗。兩個計數來源各自判定正增量，不跨來源相減。
- R06 產品候選驗證需要同一 Catalog 容器世代、同一 15 秒窗的 `nr_periods` 和 `nr_throttled`，連同 Pod／容器識別、來源時間及 CPU quota 狀態。現有 broker 與 Catalog 取樣器只輸出 `nr_throttled`。2026-12-07 兩條 lane 的 Catalog Deployment CPU request 均為 50m、未設 CPU limit，broker smoke 均回報 0 筆時序。首輪可在受測 lane 的共用 Lease 內先套用固定有限的健康 cap，驗證原 600 秒健康 SLO 與有效的成對 CFS；缺值或零分母時暫停候選比較。回復原 cap 並讀回確認，結果記 journal。候選驗證另需同窗的實際 offered load、SLO 與訂單對帳。 [產品候選判準](products-v2.md#有效修正的判準) · [Linux cgroup v2 CPU 統計](https://docs.kernel.org/admin-guide/cgroup-v2.html)
- Lifecycle 和 publisher 各用獨立 ServiceAccount，以固定名稱的 ConfigMap 權限存取 Kubernetes API。部署命令需要 control-plane Service IP 與私有 endpoint，為兩個 Pod 的 TCP 443 例外，並走既有 lane 內 DNS。Lifecycle 用 `sre-bench-lifecycle` 的專用 projected token（audience `sre-bench-observer`）與 `sre-bench-gateway-ca` 驗證 `https://sre-bench-cpu.sre-bench-observability.svc:8443/v1/workloads/<workload>`。Infra 依 token 身分固定 namespace。回應提供指定 Deployment 的世代、就緒與更新副本數及映像。資料庫連線用 reset 的 SQL 查詢及獨立觀測的唯讀查詢驗證。
- 無 agent 驗證用獨立 bridge，依合成 Checkout 的 UUID 比對入帳、配送及商品筆數，也擷取工作負載事件。Infra 已提供 lane 唯讀 SQL 身分及 DSN 掛載。`harness.live.maintenance` 安裝 publisher，後者只從 `sre-bench-observer-evidence` 讀取證據。付款收據透過 lane 付款 fixture 的 SQLite 唯讀模式，以當窗 trace ID 查詢。
- 無 agent pilot 為每次執行建立短保留 Kafka topic，驗證初始 partition offset，並將 Checkout 和 Accounting 一起換到新 topic。Kafka 管理命令每次最多等 60 秒。管理程序共享 broker 容器的記憶體上限，因此使用 96 MiB JVM heap 上限並移除該程序繼承的 `KAFKA_OPTS`。Broker 保留既有 heap 和 OpenTelemetry 設定。建題用 `--if-not-exists`，逾時只可用同一個世代和設定重試一次，完成後仍驗證所有預期 partition 的 offset 為零。它檢查當次世代的 Valkey key pattern、同世代合成交易識別碼、付款 fixture 就緒及清空的 0700 workspace。還原時保護原 workload env 值。Pilot 從基線起持續讀取 Checkout 探針紀錄並暫存，重新連線時用 trace ID 去除重複讀取。恢復驗收比對注入至還原生效的各窗 Checkout 成功數與訂單 ID，再逐筆核對入帳。共用種子資料保留在原 lane 資料庫，正式案例需要另行驗證其 schema 與 seed 基準。
- 兩條 lane 的 PostgreSQL 舊記憶體上限為 100 MiB，均曾因記憶體不足重啟。唯讀觀測身分查得兩條 lane 的 `shared_buffers` 均為 128 MiB、`maintenance_work_mem` 為 64 MiB、`max_connections` 為 100。12 月 5 日 K30 第三輪在 lane-02 的兩筆 HTTP 200 缺單發生在 06:02:33 UTC，當時資料庫正在重新啟動，至 06:02:37 才重新接受連線。該輪同一 Pod 於 06:05:02 再次 OOMKilled。Pilot 保留資料庫重啟附近的遺失訂單為驗收失敗。
- 同日 06:45:20 UTC，lane-02 的 PostgreSQL 在 K30 第二輪的無故障基線第五次 OOMKilled。06:45:15 起算的觀測窗中，90 筆 Checkout 有 63 筆回傳有效訂單，Checkout 與 Payment 均超標，正式基線重新計時。K31 第一輪補跑的空世代查詢在 07:02:28 以 137 結束，同一 Pod 第六次 OOMKilled。該輪未進入暖機或注入。
- 回合中部署基礎工作負載會覆蓋 pilot 暫時設定。12 月 5 日 07:24 UTC，lane-01 在 N12 第三輪基線期間套用 Deployment，將 Shipping 換回基礎映像、Kafka topic 換回 `orders`。同時段的權限調整也中斷 lane-02 的 K31 reset。兩輪均未注入。基礎 Service 的 selector 與 pilot 代理 selector 被合併，導致兩條 lane 共有四個 Service 沒有 endpoint。Pilot 現在於健康窗監控映像和 Kafka 世代，並在注入前再核對一次。基礎設施更新應排在 lane 沒有租約或有效 profile 時，並整體替換 Service selector。
- 同一 Pod 在 K31 第二輪補跑的無故障基線於 07:16:54 UTC 第七次 OOMKilled，07:16:57.283 恢復接受連線。07:16:45 起算的完整窗有 26/90 筆 Checkout 回應 HTTP 500，並有一筆沒有有效訂單的付款。唯讀 SigNoz 在 26 筆失敗的 Checkout trace 都記錄 Catalog `GetProduct` 錯誤，其中兩筆有 Catalog SQL span 錯誤。另兩個基線窗各有一筆 Cart HTTP 503，SigNoz 在相同時段各記錄一筆 `frontend-proxy` 至 `frontend` 的 `POST /api/cart` 回應 503，Envoy 旗標 `UC` 表示上游連線終止。連線終止的根因未知。 [Envoy 旗標](https://www.envoyproxy.io/docs/envoy/v1.36.9/configuration/observability/access_log/usage)
- 12 月 5 日安全更新後，當時 lane-02 PostgreSQL Pod 的記憶體上限仍為 100 MiB。K31 第三輪注入期間，該 Pod 於 07:52:27 UTC OOMKilled，一秒後重啟。07:52:15 UTC 起算的完整窗有 59/90 筆有效 Checkout 及 61 筆付款。同一 Pod 在 I34 第三輪的無故障基線期間多次 OOMKilled 並曾進入退避。08:22:44 UTC 第六次重啟的觀測窗有 84/90 筆有效 Checkout，83 筆準時入帳，兩筆付款無有效訂單。下一窗為 0/90。I34 未取得 600 秒連續健康，於基線超時後清理。
- 維護交還後，已核對兩條 lane 的 PostgreSQL Deployment 均套用 `061348a` 的記憶體 request 512 MiB 與 limit 768 MiB。維護後補跑的 reset 和 qualify 都透過唯讀觀測身分檢查 `sre_bench_health.pg_hba_ready()` 為 true，並按原 SLO 門檻驗收。
- R06 的 CPU 觀測須能在同一個 15 秒 SLO 窗內取得兩筆不同來源時間的核心計數，以正增量確認限流。12 月 5 日 11:15 UTC，lane-01 已套用 Catalog 60m CPU limit。唯讀端點相鄰的 cAdvisor 樣本間隔 19.308 與 19.387 秒，分別增加 193 與 194 次 throttled periods。兩段區間均跨窗。節點更新後請核對來源時間的取樣頻率。若間隔仍超過觀測窗口，需提供足以在窗內分辨限流的核心計數來源。
- K30 在自己的 topic 使用兩個 partition，以同一世代下的專用 Kafka client ID 設定與清除 producer quota。T22 在 lane 內為兩個租戶各自使用獨立 Valkey。當目標租戶的合成 Cart 請求讀到故障設定，每個世代最多填充五次，間隔至少 20 秒，每次都移除該批壓力資料。觀測端比對原生 eviction 計數與同租戶的應用版本缺失。Reset 確認兩個版本快取沒有當次世代的鍵，清理在 Cart 原映像恢復後刪除當次世代的版本及壓力資料。C04 在 Accounting 內為該世代建立 Npgsql 連線池，讓合成訂單用相同 pool 寫入原本的 Accounting tables。
- T21 的 60 秒設定依序在同一合成 key 上開三個 20 秒的列鎖交易，讓入帳佇列累積延遲。每段持鎖以 22 秒 SQL statement timeout 為上限，替 Npgsql 預設的 30 秒命令逾時保留餘裕。還原終止該 run 的持鎖連線，並核對實際成功的 Checkout 訂單是否入帳。[Npgsql 命令逾時](https://www.npgsql.org/doc/connection-string-parameters.html#timeouts-and-keepalive)
- V24 啟動同 lane 的舊版 Shipping 工作負載，從發布器驗證其正常報價。新版用自己的 digest 過完整基線。注入期間 Shipping 代理將連線交替送至兩個版本，獨立 verifier 要求兩個版本的路由訊號、配送欄位錯誤與 SLO breach 同窗出現。
- 私有 Gateway 提供 HTTPS 與 lane hostname 憑證。正式 reset 需從 lane 驗證私有 DNS、SNI 與掛載信任根，Kubernetes API TLS 及 lane 內 Service 連線另行核對。
- Gateway 預算守衛每 15 分鐘要求新 GCP 估算或費用樣本。目前 corvo-qa 帳號看不到費用匯出資料集。估算採 K656 節點上限、磁碟及 registry 映像大小，另含 GKE、Gateway 及用量餘裕。Cloud Build 採 K656 建置身分及標籤的實際執行分鐘並逐筆向上取整，另保留後續建置預算。Registry 映像合計可能重複估算共用層。未提供大小的多架構索引採各子映像的盤點值，索引中繼資料由用量餘裕涵蓋。樣本寫入來源、盤點與時間戳。API 暫時失敗時按原間隔重試，樣本過期時預算守衛停發。費用為規劃估算，無法對帳。
  [GKE 定價](https://cloud.google.com/kubernetes-engine/pricing)・[Compute Engine 定價](https://cloud.google.com/products/compute/pricing/general-purpose)・[Cloud Load Balancing 定價](https://cloud.google.com/load-balancing/pricing)・[Cloud Build 定價](https://cloud.google.com/build/pricing)・[Artifact Registry 定價](https://cloud.google.com/artifact-registry/pricing)・[DockerImage 欄位](https://docs.cloud.google.com/artifact-registry/docs/reference/rest/v1/projects.locations.repositories.dockerImages)

## Pilot 映像變體

| Cloud Build 來源 | 需要這個變體的機制 |
| --- | --- |
| `checkout` | C01、K30、K31 |
| `accounting` | C04 |
| `payment-hop` | N11 |
| `shipping` | N12、V24、V28、K31 |
| `cart` | T22 |
| `product-catalog` | I34 |

K31 同時需要 Checkout 與 Shipping 的 digest。N11 的中性付款代理由持鎖的維護指令安裝並接到付款路徑。Pilot 依本輪案例準備其餘變體，基線期間和注入前核對所有 digest。

正式還原窗從工作負載收到空設定後開始。變體和 N11 代理的單一 replica 以唯讀 sidecar 檢查同一個 ConfigMap 掛載檔，Python 代理直接讀取其掛載檔。還原及清理時，sidecar 不寫入故障設定，變體回復原映像時一併移除。

## 共用排程與 S07 觀測邊界

- Infra 在兩個 lane namespace 各建立 `coordination.k8s.io/v1 Lease/sre-bench-run-lock`，並提供兩個 UID。以正式排程的 kubeconfig 執行 `kubectl auth whoami`，取得維運身分的 RBAC subject。控制台寫入身分為 `system:serviceaccount:sre-bench-public:sre-bench-demo-worker`。兩端對具名 Lease 需要 `get/update`。維運者負責建立與回收 Lease，且持有恢復核准。原持有者失聯後，其他排程停在該 lane。交接見 [Demo 切換](demo.md#切換到共用-lane-lease)。
- Infra 預建 `sre-bench-public/sre-bench-demo-budget`。正式端有具名 `get/update`，worker 只有 `get`。預算拒絕、逾期或查詢失敗禁止新注入。
- 每條 lane 的獨立 observer 是 `sre-bench-observer-evidence` 的唯一資料發布端。Observer 讀獨立 SLO 探針、工作負載訊號及合成訂單稽核，禁止 formal agent 直接取用。換版順序為停舊 writer、修改服務路由與 publisher、重啟同 lane 的唯讀 observer、核對新的連續觀測窗與雙管線，再驗 600 秒。保留原 journal 並記錄切換時間與兩個 Git SHA。
- S07 前以實際 agent 身分驗證 Kubernetes Pod、事件、日誌、Deployment、ConfigMap、Secret 與 exec 都拒絕查閱 harness 控制或注入證據。需要修復時走限定資源與操作的 broker。共同軌證據僅由 schema 投影發布。原生產品軌須實測資料來源只開當輪 lane、時間窗及允許欄位。P01–P04 私有唯讀查詢是產品整合入口，含原始觀測欄位的查詢能力禁止交給 S07 正式 agent。

P01–P04 的叢集產品程序由 coordinator 啟動在專用 `sre-bench-product-runtimes` namespace。Infra 提供只保留 loopback 的 `sre-bench-loopback` RuntimeClass、namespace 隔離 policy 和 coordinator 的具名 RoleBinding。提供並驗證前，叢集產品執行保持停用。詳見 [產品隔離及 S07 驗收](demo-products.md#產品隔離及-s07-驗收)。

本機原生產品輪次需要受信任的上游入口。共享觀測命名空間提供 Prometheus、Loki、Tempo 和 Alertmanager 原生 API 給 coordinator。產品端的代理限一個 lane 和一段 UTC 視窗，以 allowlist 投影 workload 資料及告警。OpenSRE 由單輪 Grafana datasource 使用這些受限 API，HolmesGPT 的原生 toolset 直接接受限 API。Kubernetes 代理以單 lane ServiceAccount 查 workload、Events 及 Pod logs，再套用 `opaque-v1`。正式注入前需以各產品實際使用的客戶端驗證讀取，另測跨 lane、窗外、注入標記及控制資源均無法取閱。詳細 API 和欄位見 [產品隔離](products-v2.md#隔離與權限)。
