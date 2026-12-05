# 基礎設施與觀測契約

## Lane

| Lane ID | Namespace | 內部 Gateway Host |
| --- | --- | --- |
| `lane-01` | `sre-bench-lane-01` | `lane-01.sre-bench.test` |
| `lane-02` | `sre-bench-lane-02` | `lane-02.sre-bench.test` |

Gateway 為 `sre-bench-edge/sre-bench`。測試客戶端在專用 VPC 用該 Gateway 的私有位址及對應 Host。維運可用專用 kubeconfig 和 port-forward。Pod 以個別 namespace 的 Service 短名連線。PostgreSQL `astronomy-db:5432`、Kafka `kafka:9092`、Valkey `valkey-cart:6379`、付款 `payment-mock:8080` 與承運 `quote:8080` 按 lane 分開。Kubernetes 所有權標籤為 `sre-bench=true`、`sre-bench-card=k656`。Lane namespace、服務配置與 Deployment 另帶 `sre-bench-lane=<lane>`。

Harness 在兩個 lane namespace 部署 fault-control、lifecycle 與 observations，並管理各自的 Kubernetes 身分和 namespace RBAC。Infra 提供 namespace、Gateway API、私有入口及下列 Collector 與 webhook 接收點。Lane、edge 及 observability namespace 強制 Pod Security `baseline`，build 及 HTTPS namespace 強制 `restricted`。

Lifecycle 用 HTTPS 狀態查詢取得 Deployment 的 image、generation 與 replica 狀態，原生 Role 只操作指定的控制 ConfigMap。觀測 Role 只讀本 lane Events。DB 直接連線限應用與唯讀 SQL 觀測。Pilot 的 Cloud Build、私有 HTTPS、觀測與預算通知介面見 [K656 pilot 接線](pilot-infra.md)。

Reset 與 qualify 都用同 lane 的 observer DSN 執行 `SELECT sre_bench_health.pg_hba_ready()`，結果須為 `t` 才能繼續。函式以布林值回報已掛載的 `pg_hba_file_rules` 是否符合預期規則和順序，觀測身分只取得執行此函式的權限。重建 `accounting-db` PVC 時，PostgreSQL 會在首次開放 TCP 連線前自動執行憑證安裝與觀測授權。維運也可以用 `scripts/lane-credentials.sh <namespace> reset` 或 `qualify` 執行相同檢查。

Lane 元件用掛載的 ServiceAccount 身分存取 `https://kubernetes.default.svc`。Harness 的 egress policy 只對需要 API 的 Pod 放行 TCP 443。這次部署的 Service VIP 為 `10.189.0.1/32`，EndpointSlice 後端為 `10.187.0.2/32`。重建叢集後，從 `default/kubernetes` Service 的 `clusterIP` 和以 `kubernetes.io/service-name=kubernetes` 查到的 EndpointSlice 取得當下位址。

### Lane 節點隔離

`sre-bench-lane-01`、`sre-bench-lane-02` 各使用一個同名 GKE 節點池，固定一台 `n2-standard-4`。GKE 節點池設定 `node-restriction.kubernetes.io/sre-bench-lane=<namespace>` 和 `sre-bench-lane=<namespace>:NoSchedule`，替換節點會繼承。Kubernetes 1.36 的 admission policy 對兩個 lane namespace 的新 Pod 加入同名池和 lane selector 及對應 toleration，包括 harness、Jobs 和探針。共用的 kube-dns、metrics-server 和 konnectivity 使用沒有 taint 的 `sre-bench-system`；node-local-dns 在各節點就近提供快取。

新建環境使用 `scripts/provision.sh cluster` 和 `scripts/deploy.sh lanes`。前者建立節點池，後者安裝 admission 並進行 Pod create server dry-run，等待應用就緒後回收暫用的 `default-pool`。既有環境在 harness 確認兩條 lane 都停排後遷移：

1. 等試跑及一次性 Jobs 結束，記錄兩條 lane 的 PVC UID／PV。用 `scripts/lane-placement.sh --plan` 核對節點池、現有 Pod 分布、節點可分配量及替換所需配額。
2. 執行 `scripts/provision.sh lane-pools`。為即將啟動的試跑或正式跑設定維護排除，指令見下節。執行 `scripts/lane-placement.sh --apply`，腳本在兩個 namespace 以 server dry-run 分別驗證新 Pod 的 selector 和 toleration，以及拒絕直接指定節點。
3. 逐 lane 對有舊 Pod 的 Deployment 和 StatefulSet 執行 rollout restart 並等 Ready，保留原本的 images、設定及 PVC。由 harness 重新建立其常駐裸 Pod。核對 PVC UID／PV。
4. 執行 `scripts/lane-placement.sh --retire-default`。腳本檢查舊池只剩 DaemonSet、共用系統副本或已完成的 Pod，再 cordon 和 drain。待共用系統副本和 kube-dns 移到系統池且 Ready 才刪舊池。若 drain 或就緒檢查失敗，保留舊池，必要時用 `kubectl uncordon` 解除舊節點的 cordon 並修復共用服務。
5. 執行 `scripts/lane-placement.sh --verify`。從兩個 lane 的 `deploy/quote` 分別用 `python -c 'import socket; socket.getaddrinfo("kubernetes.default.svc.cluster.local", 443)'` 測 DNS。並行重跑兩條 600 秒健康基線，核對節點 CPU 與 `scripts/verify-observability.sh`，確認兩套遙測和查詢皆恢復後交還 harness。

在回收舊池前，要回退可在同一停排窗口解除舊節點 cordon，移除 `sre-bench-k656-lane-placement` 的 Validating 與 Mutating bindings 及 policies，將受影響的 template 還原至原本的 selector 和 toleration，再重建 Pod 並驗證健康。已回收舊池時，先以相同 K656 標籤和原有節點帳號重建同區的兩台 `n2-standard-4` 舊池並等 Ready，再還原工作負載。

#### 全區 CPU 配額維持 12 核時的替代遷移

H311 的 22 核申請若被拒，或送件滿 24 小時後額度仍為 12 核，改採這個備案。先完成下列容量驗證、逐 lane 部署支援及審查，再向 harness 約兩條 lane 的新停排窗口。現有腳本依賴系統池及兩個新 lane 池同時就緒，備案需要支援分段建立池、逐 namespace 啟用 admission，以及驗證共用系統副本在觀測池。維護時段和具名排除適用於兩種遷移方式。

1. 先做容量核對。2026-12-05，觀測節點可分配 3,920m CPU，包含 #7 的 requests 為 3,799m CPU／9,702 MiB。待遷移的 12 個共用副本另需 371m CPU／645 MiB，合計 4,170m，超出 250m。調整觀測工作負載的 requests 並用雙 lane 負載驗證，留至少 200m CPU 餘裕，依這次快照需騰出 450m。保留 ClickHouse 已驗證的 2 核 request 及記憶體設定。若核對後餘裕不足，或雙 lane 負載下 DNS、Collector 與 ClickHouse 未通過，先保留舊池與現有排程，停止這次遷移。同時核對舊池一台節點能暫時承載兩條 lane；此次兩條 lane 合計 2,393m CPU／8,074 MiB，須再計入其餘 Pod、DaemonSet、Pod 數及 rollout 額外副本。
2. 將共用 kube-dns、metrics-server、konnectivity 等副本移到既有的四核 `sre-bench-obs`。以 GKE 節點池設定移除觀測池的自訂 taint，保留觀測工作負載的節點選擇條件。兩個新 lane 池保留專屬 taint，node-local-dns 與必要的 DaemonSet 仍依節點執行。先備份既有 taint 和 Pod 配置。雙 lane 停排後，暫時 cordon 兩台舊節點，現有 Pod 可繼續執行。逐批驅逐共用副本並確認新 Pod 在觀測池 Ready，每批都從兩條 lane 驗證 DNS。至少保有一個 Ready 的 kube-dns endpoint。搬妥後解除要留下的舊節點的 cordon，並回讀觀測池模板。回收舊池前再檢查共用副本放置，必要時逐批搬回觀測池。[GKE 節點池 taint](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/update-existing-nodepools)
3. 兩條 lane 停排，保存 PVC UID／PV 並確認一次性 Jobs 已結束。在觀測池通過 DNS 與遙測驗證後，關閉 `default-pool` 的 autoscaler。Cordon／drain 舊池的一台節點，確認兩條 lane 的 Pod 在留下的一台 Ready，再用 GKE resize 把舊池從兩台縮成一台。等用量降到 8 核才建立 `sre-bench-lane-01`。這一步先騰出 4 核，才能在 12 核上限內建立第一個四核池。[GKE 節點池縮減](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/resizing-a-cluster)
4. 只為 lane-01 啟用 admission，重新部署 lane-01 原有工作負載並驗證放置、DNS、PVC 和遙測。lane-02 維持原選擇條件。確認共用服務仍在觀測池且 lane-01 正常後，停止 lane-02 工作負載並正常關閉有狀態服務，保留 PVC，再 drain 並回收 `default-pool` 最後一台節點。用量再次降到 8 核後建立 `sre-bench-lane-02`，啟用其 admission 並恢復工作負載。共計三個四核池，遷移過程的配額用量上限依序為 12 → 8 → 12 → 8 → 12。單節點池的維護若需換機，須確認 12 核下的升級策略可先釋放原節點，並在停排窗口承擔該 lane 的中斷。
5. 核對雙 lane PVC 與節點放置、兩條 lane 的 DNS、觀測池 CPU、雙觀測管線及 #7 代理健康。並行重跑兩條 600 秒健康基線後才恢復排程。預估雙 lane 停排 45–70 分鐘，建議預留 90 分鐘作業窗。第一次縮池的 Pod 重排估影響 2–8 分鐘，lane-01 最後重排估 3–8 分鐘，lane-02 回收最後一台舊節點後到新池接手估 10–20 分鐘。這些是排程估算，需依實際 GKE 建池、PVC 掛載與 DNS 恢復時間更新。
6. 回退時維持停排。舊池已縮減時先核對配額；必要時先停止已遷移 lane、保留 PVC，再回收同一個新池，等釋出 4 核才恢復舊池容量。依階段還原 admission、Pod 選擇條件、舊池 autoscaler 及觀測池 taint。確認舊池上的共用系統副本、兩條 lane、PVC、DNS 和雙觀測管線後再交還。

#### GKE 維護窗口

每日維護時段為台北時間 02:00–06:00。每次開跑前依核准的 UTC 起訖填入下列參數，`phase` 使用 `pilot` 或 `official`：

```sh
scripts/maintenance.sh set "$phase" "$start_utc" "$end_utc"
scripts/maintenance.sh verify "$phase" "$start_utc" "$end_utc"
```

GKE 必須回報 `NO_MINOR_OR_NODE_UPGRADES` 且涵蓋完整時窗。若同名排除的時間不足，先調整並查核 K656 的排除，再放行開跑。維護排除期間 GKE 仍可自動修復、做控制平面修補及執行必要的緊急維護。受影響的 lane 先停排，標記與中斷重疊的測試結果無效。替換節點 Ready 後重驗 placement、DNS、基線及遙測，再恢復排程。共用服務中斷時兩條 lane 都走此程序。

## 遙測

- 應用送到同 namespace 的 `otel-collector:4317`（OTLP/gRPC）或 `otel-collector:4318`（OTLP/HTTP，`/v1/metrics`、`/v1/logs`、`/v1/traces`）。Lane Collector 僅能向對應的 `otel-fanout-<lane>.sre-bench-observability` 送 OTLP。中央接收器寫入資源屬性 `srebench.lane` 和 `service.namespace`，保留 `service.name`，去識別後再送往兩條管線。
- Prometheus 與 Loki 查詢使用標籤 `srebench_lane`。Tempo 與 SigNoz 使用資源屬性 `srebench.lane`。比對同一時窗與 UTC 時間，trace ID 為 32 位十六進位，span ID 為 16 位十六進位。
- `sre-bench-observability` 的 Prometheus、Loki、Tempo 與 SigNoz 查詢埠僅供觀測 namespace 內部使用。查詢轉接端應用 lane、UTC 時窗與結果上限約束讀取。跨 lane 觀測與維運 API 只供維運及評分流程。
- 快照使用有界時窗及 lane，保留 backend、查詢、取樣粒度、排序和截斷資訊。以相同輸入查詢比對後端，Kubernetes 狀態使用 `resourceVersion`。原始快照與正式案例的保存地由 harness 管理。

## 告警

Alertmanager 使用 `POST http://alert-receiver.sre-bench-observability:8080/alertmanager`。接收器回應 204，將 `received_at`（UTC）和原生 `payload` 寫入單行 JSON。每筆 `payload.alerts[]` 包含 `status`、`fingerprint`、`startsAt`、`endsAt`、`labels`、`annotations`。harness 可用 `fingerprint`、`status`、`startsAt` 去重，保存首次收件時間。Benchmark 的 SLO 警報有 `alertname`、`srebench_lane`、`severity`、`slo` 標籤。
