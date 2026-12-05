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

固定使用現有的兩台 lane 節點，各綁一個 namespace。Kubernetes 1.36 的 admission policy 會為兩個 namespace 中的新 Pod 加入節點選擇條件，涵蓋應用、harness 元件、Jobs 和探針。使用預設排程器，由 namespace 指派節點。

1. 先取得 harness 的雙 lane 停排窗口，等待試跑及一次性 Jobs 結束。保存兩條 lane 的 PVC UID／PV。執行 `scripts/lane-placement.sh --plan`，確認兩台 Ready 節點各配一個 lane，並核對各 lane 和同節點系統 Pod 的 requests 能容納在節點的 allocatable 內。
2. 窗口內執行 `scripts/lane-placement.sh --apply`。以兩個 namespace 的 Pod create server dry-run 檢查 `spec.nodeSelector["sre-bench.node-restriction.kubernetes.io/lane"]`，預期各為自己的 namespace。有其他 Pod selector 時應保留。確認指定 `spec.nodeName` 的 Pod 被拒絕，且在 lane 以外的 namespace 測試沒有新增 selector。
3. 逐 lane 重啟有舊 Pod 的 Deployment 和 StatefulSet，等各自 rollout Ready。通知 harness 重新建立它管理的常駐 Pod。重新建立必要的裸 Pod 前先和其擁有者確認。保留 PVC，確認 UID／PV 相同。
4. 執行 `scripts/lane-placement.sh --verify`。兩條 lane 分別在不同的節點，每個非已完成 Pod 都須帶正確 selector 且坐落在指定節點。並行跑兩條 600 秒健康基線，核對各節點 CPU 和 `scripts/verify-observability.sh` 結果，再交還 harness。

GKE 換機後，新節點沒有 lane 標籤。對應 lane 的 Pod 會等候，避免排去另一條 lane。等替代節點 Ready 後用 `--plan` 檢查分配，再用 `--apply` 補標籤。存活的節點保留原來的 lane。若需回退，在同一停排窗口先移除 `sre-bench-k656-lane-placement` 的 Validating 與 Mutating bindings，再移除 policies 及兩個節點的 lane 標籤。之後重建受影響的工作負載並重驗健康。

## 遙測

- 應用送到同 namespace 的 `otel-collector:4317`（OTLP/gRPC）或 `otel-collector:4318`（OTLP/HTTP，`/v1/metrics`、`/v1/logs`、`/v1/traces`）。Lane Collector 僅能向對應的 `otel-fanout-<lane>.sre-bench-observability` 送 OTLP。中央接收器寫入資源屬性 `srebench.lane` 和 `service.namespace`，保留 `service.name`，去識別後再送往兩條管線。
- Prometheus 與 Loki 查詢使用標籤 `srebench_lane`。Tempo 與 SigNoz 使用資源屬性 `srebench.lane`。比對同一時窗與 UTC 時間，trace ID 為 32 位十六進位，span ID 為 16 位十六進位。
- `sre-bench-observability` 的 Prometheus、Loki、Tempo 與 SigNoz 查詢埠僅供觀測 namespace 內部使用。查詢轉接端應用 lane、UTC 時窗與結果上限約束讀取。跨 lane 觀測與維運 API 只供維運及評分流程。
- 快照使用有界時窗及 lane，保留 backend、查詢、取樣粒度、排序和截斷資訊。以相同輸入查詢比對後端，Kubernetes 狀態使用 `resourceVersion`。原始快照與正式案例的保存地由 harness 管理。

## 告警

Alertmanager 使用 `POST http://alert-receiver.sre-bench-observability:8080/alertmanager`。接收器回應 204，將 `received_at`（UTC）和原生 `payload` 寫入單行 JSON。每筆 `payload.alerts[]` 包含 `status`、`fingerprint`、`startsAt`、`endsAt`、`labels`、`annotations`。harness 可用 `fingerprint`、`status`、`startsAt` 去重，保存首次收件時間。Benchmark 的 SLO 警報有 `alertname`、`srebench_lane`、`severity`、`slo` 標籤。
