# K656 pilot 接線

## 建置映像

| 項目 | 值 |
| --- | --- |
| 專案及 Cloud Build 區域 | `corvo-qa`、`asia-east1` |
| 專用來源暫存 | `gs://corvo-qa-sre-bench-k656-build-src/source/` |
| GKE 送件身分 | Namespace `sre-bench-build`、`serviceAccountName: submit` |
| Cloud 送件身分 | `sre-bench-k656-submit@corvo-qa.iam.gserviceaccount.com` |
| Cloud Build 執行身分 | `projects/corvo-qa/serviceAccounts/sre-bench-k656-build@corvo-qa.iam.gserviceaccount.com` |
| 映像前綴 | `asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656/` |

送件 Job 在專用 namespace 執行，透過 GKE Workload Identity 取得短效權杖。將含 Dockerfile 的 tar.gz 以 Cloud Storage JSON API 上傳到 `source/<唯一名稱>.tar.gz`。使用 `POST /upload/storage/v1/b/corvo-qa-sre-bench-k656-build-src/o?uploadType=media&name=<URL 編碼的物件名>`，媒體類型為 `application/gzip`。來源物件滿三天後由 bucket lifecycle 清除。

向 `https://cloudbuild.googleapis.com/v1/projects/corvo-qa/locations/asia-east1/builds` 送件，指定以下欄位並帶上原有的 `steps`、`images`。建置標籤可用 `sre-bench-true` 和 `k656`。

```json
{
  "source": {
    "storageSource": {
      "bucket": "corvo-qa-sre-bench-k656-build-src",
      "object": "source/<唯一名稱>.tar.gz",
      "generation": "<上傳回應的 generation>"
    }
  },
  "serviceAccount": "projects/corvo-qa/serviceAccounts/sre-bench-k656-build@corvo-qa.iam.gserviceaccount.com",
  "options": {"logging": "CLOUD_LOGGING_ONLY"}
}
```

以送件回應的 `metadata.build.id` 在同一 REST 路徑加 `/<id>` 輪詢。成功後用 `results.images[].digest` 組成 `<映像路徑>@sha256:…`，先跑健康基線，再開啟故障機制。執行身分的 registry writer 與節點 reader 只綁定 K656 repository。[Cloud Build 自訂執行身分](https://docs.cloud.google.com/build/docs/securing-builds/configure-user-specified-service-accounts) · [Artifact Registry IAM](https://docs.cloud.google.com/artifact-registry/docs/access-control)

送件時必須明確指定表中的 Cloud Build 執行身分。`sre-bench-build` namespace 強制 Pod Security `restricted`。送件 Job 使用非 root、`RuntimeDefault` seccomp、`allowPrivilegeEscalation: false`，並 drop `ALL` capabilities。

## 私有 HTTPS

| Lane | URL | 位址 |
| --- | --- | --- |
| `lane-01` | `https://lane-01.sre-bench.test` | `10.187.0.6` |
| `lane-02` | `https://lane-02.sre-bench.test` | `10.187.0.6` |

Cloud DNS 私有區域 `sre-bench-k656-private` 只對 K656 VPC 提供這兩筆記錄。HTTPS Gateway 為 `sre-bench-https/sre-bench`。從 lane Pod 執行 `dns_tls` 時，Pod 加上 `sre-bench-https-client: "true"` 並掛載 ConfigMap `sre-bench-gateway-ca` 的 `ca.pem`。對該 lane 網域執行 `curl --cacert /ca/ca.pem https://lane-01.sre-bench.test/api/products`，依 lane 調整網域。憑證包含兩個 DNS 名稱。用網域發送 SNI 及驗證主機名。原 HTTP Gateway `sre-bench-edge/sre-bench` 可供既有探針使用。[GKE Gateway TLS](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/secure-gateway)

## 長期唯讀觀測

在各 lane 的 bridge／verifier Pod 設定 `serviceAccountName: sre-bench-observer` 和 `sre-bench-observer-client: "true"`。此名稱在兩個 namespace 代表各自的身分。

- **SQL** · 掛載同 namespace Secret `sre-bench-observer-db` 的 `dsn`，用檔案內容連線。以 Checkout 回傳的 UUID 當查詢參數。`accounting."order"` 可讀 `order_id` 與 `k656_recorded_at`。`accounting.orderitem` 與 `accounting.shipping` 可按 `order_id` 查 `count(*)`。連線預設交易唯讀，statement timeout 為五秒。使用者可調整交易設定，資料存取仍受欄位層級的授權約束。
- **Kubernetes 事件** · 需要 API 時，在 Pod 設定 `automountServiceAccountToken: true`，使用原生 ServiceAccount token 和掛載的 Kubernetes CA。角色可讀本 lane 的 Events。Secret、Pod 和 Deployment 的直接查詢會被拒絕。
- **R06 CPU** · 掛載 `sre-bench-gateway-ca/ca.pem` 作伺服器信任根。使用另一個 projected `serviceAccountToken`，`audience: sre-bench-observer`、`expirationSeconds: 3600`，每次請求從掛載檔讀新權杖。以 Bearer token 呼叫 `GET https://sre-bench-cpu.sre-bench-observability.svc:8443/v1/catalog-cpu`。回應包含 `namespace`、`metric` 和 `series`。每筆 series 的 `pod`、`value`、`time_ms` 是 Product Catalog 容器的累積 throttled periods 及 Unix 毫秒時間。比較同一 Pod 的前後值，用 Pod 名辨識重建。服務依憑證身分固定 namespace。此 metric 在容器具有 CPU cap 時取樣。[GKE cAdvisor 指標](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/cadvisor-kubelet-metrics)

CPU 查詢服務需要叢集層級 `nodes/metrics` 的 `get`，以及列出節點名稱與內部位址。其 RBAC 不授予 `nodes/proxy`。

## Lifecycle 狀態查詢

在各 lane 的 lifecycle Pod 設定 `serviceAccountName: sre-bench-lifecycle` 和 `app: sre-bench-lifecycle`。以與 CPU 查詢相同的 CA 及 projected token 設定呼叫 `GET https://sre-bench-cpu.sre-bench-observability.svc:8443/v1/workloads/<deployment>`。服務依 token 固定 lane，只回傳允許名單中 Deployment 的 `metadata.name`、`metadata.namespace`、`metadata.generation`、`spec.replicas`、容器名稱與映像，以及 `status.observedGeneration`、`status.readyReplicas`、`status.updatedReplicas`。Harness 的 lifecycle Role 只操作指定的控制 ConfigMap，並用此介面核對 `astronomy-db` replica 就緒，或用前端健康與訂單探針核對 DB 可用性。

## 預算守衛

Pub/Sub topic 為 `projects/corvo-qa/topics/sre-bench-k656-budget`，供 harness 使用的 pull subscription 為 `projects/corvo-qa/subscriptions/sre-bench-k656-budget-guard`。使用有該 subscription `pubsub.subscriptions.consume` 權限的操作身分，從維運環境拉取訊息。

```bash
source scripts/gcp.env.sh
gc pubsub subscriptions pull sre-bench-k656-budget-guard --limit=10 --format=json
```

以訊息屬性的 `budgetId` 核對 K656 預算，從內文讀取 `costAmount`、`budgetAmount`、`costIntervalStart`。記錄決策後用 `gcloud pubsub subscriptions ack` 確認訊息。按帳期處理重送和亂序，累計達 70% 重估，達 85% 停止啟動新工作。Cloud Billing 更新可能延遲，跨月會重新計算。試跑仍須按期限與實際費用核對未計入標籤的 SKU。[Cloud Billing Pub/Sub 通知格式](https://docs.cloud.google.com/billing/docs/how-to/budgets-programmatic-notifications)

## 部署驗證

使用 `sre-bench-build/submit` 送出區域建置 `7b2faffe-9232-4187-8100-ce6d42efa326`，並由 GKE 拉取、執行產出的私有 digest。兩個 lane 皆解析私有 DNS，驗證主機憑證並取得 `/api/products`。各 lane 的 100m CPU 限額探針均取得正值的 throttled periods。觀測身分可查本 lane 事件，跨 lane 事件回應 403。SQL 可查入帳時間及商品與承運筆數，更新與讀取配送地址均遭拒。

審查修正後以 `scripts/verify-review.sh` 在兩個 lane 使用實際 ServiceAccount 驗證。觀測及 lifecycle 身分讀取或列舉應用 DB Secret、Pod、Deployment 均遭拒，受控端點按身分放行。唯讀 SQL 可查訂單欄位，即使解除 session 的唯讀設定，仍無法寫入。管理員帳號的遠端登入也遭拒。帶 Collector 標籤的探針只可連至本 lane 的中央 OTLP 接收器。

### Checkout 上游連線維護

固定版 frontend 的 Node 會在 HTTP/1.1 socket 閒置約 6 秒後關閉連線。Lane-02 的三筆基線 Checkout 503 都在 Envoy 重用同一上游 socket 時發生，距離上一筆 200 完成 6.001–6.005 秒。Frontend proxy 從固定映像內的模板啟動，將 `frontend` upstream cluster 的 idle timeout 設為 4 秒，讓 Envoy 先關閉閒置連線。Checkout POST 維持原有重試政策，SLO 和訂單對帳門檻照常。

部署安排在逐 lane 的維護窗口。用 `infra/render.py lane` 與既有固定 chart 產生 manifest，審閱差異後先套用 `sre-bench-frontend-proxy` ConfigMap，再更新同 namespace 的 `frontend-proxy` Deployment。等 rollout 完成後，驗證私有 HTTPS、查到新版 proxy 的 trace／access log，並跑至少 600 秒獨立無故障基線。檢查 Envoy access log 的 `UC`、Checkout 成功率及逐筆收據和訂單對帳。需要回復時，從維護前的固定版本重新套用原 Deployment，再驗同一段正常流量。

## Terraform 維護

先完成專用 GKE、Registry、lane、Accounting 基線欄位和 observability namespace 的部署。可設定 `SRE_BENCH_CACHE` 和 `SRE_BENCH_KUBECONFIG`。預設使用 `${XDG_CACHE_HOME:-$HOME/.cache}/corvo-srebench` 及該目錄的 `kubeconfig`。State 位於 K656 專用且啟用版本控管的 `gs://corvo-qa-sre-bench-k656-tfstate/pilot/default.tfstate`。使用有權讀寫該 bucket 的維運身分從 repo 根目錄執行以下指令。

```bash
source scripts/gcp.env.sh
scripts/provision.sh observability-pool
scripts/terraform.sh init
scripts/terraform.sh plan -out="$cache/k656.tfplan"
scripts/terraform.sh apply "$cache/k656.tfplan"
```

CA 私鑰與憑證備份於 corvo-qa 的 Secret Manager `sre-bench-k656-ca`。在新工作環境先執行 `scripts/ca.sh restore`，需要該 Secret 的版本存取權。`tls.sh` 發現現行叢集已有 CA 但本機缺少 `ca.pem` 時會停止。HTTPS 和狀態查詢葉憑證有效期為 90 天。輪替時保留 CA，使用 `scripts/terraform.sh plan -replace=terraform_data.tls` 建立計畫，套用後重啟 `sre-bench-observability/sre-bench-cpu` Deployment，再驗證兩個 lane。資料庫憑證及葉憑證由 Kubernetes Secret 提供，Terraform state 不儲存這些值。

### 更新 PostgreSQL 設定與唯讀觀測

套用包含 `sre_bench_health` 授權的 Terraform 前，先在兩個 lane 部署新版 PostgreSQL 設定並完成 DB 初始化。整批維護時可執行 `scripts/deploy.sh lanes`。已有試跑映像或資源配置時，跟 Harness 按 lane 預約空檔，僅更新該 lane 的 `postgresql-init`、`sre-bench-db-config` 和 `astronomy-db` 的 DB 設定，再執行 `scripts/lane-credentials.sh <lane-namespace> install` 及 `qualify`。沿用既有 PVC。每個 lane 通過 `qualify` 且應用健康後才交回 Harness。

兩個 lane 都完成 DB 初始化後，另在共同維護時段確認專用觀測節點池就緒，再審閱並套用 Terraform 計畫。觀測初始化會連線至兩個 lane 的 DB 並輪替觀測 TLS 憑證。套用後重啟 `sre-bench-observability/sre-bench-cpu`，確認 rollout 完成，再執行 `scripts/verify-review.sh`。若同時更新 SigNoz，在共同維護時段執行 `scripts/deploy.sh observability`，依 [SigNoz 升級驗證](observability.md#signoz-升級驗證) 核對讀寫。

回收前執行 `scripts/terraform.sh plan -destroy` 並檢視來源暫存物件，確認試跑結束後執行 `scripts/teardown.sh --confirm-k656`。回收保留 Cloud Build API、版本化 state bucket、CA 備份、預算及 Pub/Sub。最後一筆費用核對完成後 30 天內清理 K656 保留資源，順序見 [結案保留期限](decisions.md#k656-結案保留期限)。
