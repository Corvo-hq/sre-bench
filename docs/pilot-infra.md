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

## 私有 HTTPS

| Lane | URL | 位址 |
| --- | --- | --- |
| `lane-01` | `https://lane-01.sre-bench.test` | `10.187.0.6` |
| `lane-02` | `https://lane-02.sre-bench.test` | `10.187.0.6` |

Cloud DNS 私有區域 `sre-bench-k656-private` 只對 K656 VPC 提供這兩筆記錄。HTTPS Gateway 為 `sre-bench-https/sre-bench`。從 lane Pod 執行 `dns_tls` 時，Pod 加上 `sre-bench-https-client: "true"` 並掛載 ConfigMap `sre-bench-gateway-ca` 的 `ca.pem`。對該 lane 網域執行 `curl --cacert /ca/ca.pem https://lane-01.sre-bench.test/api/products`，依 lane 調整網域。憑證包含兩個 DNS 名稱。用網域發送 SNI 及驗證主機名。原 HTTP Gateway `sre-bench-edge/sre-bench` 可供既有探針使用。[GKE Gateway TLS](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/secure-gateway)

## 長期唯讀觀測

在各 lane 的 bridge／verifier Pod 設定 `serviceAccountName: sre-bench-observer` 和 `sre-bench-observer-client: "true"`。此名稱在兩個 namespace 代表各自的身分。

- **SQL** · 掛載同 namespace Secret `sre-bench-observer-db` 的 `dsn`，用檔案內容連線。以 Checkout 回傳的 UUID 當查詢參數。`accounting."order"` 可讀 `order_id` 與 `k656_recorded_at`。`accounting.orderitem` 與 `accounting.shipping` 可按 `order_id` 查 `count(*)`。連線預設交易唯讀，statement timeout 為五秒。
- **Kubernetes 事件** · 需要 API 時，在 Pod 設定 `automountServiceAccountToken: true`，使用原生 ServiceAccount token 和掛載的 Kubernetes CA。角色可讀本 lane 的 Pods、Deployments 和 Events。
- **R06 CPU** · 掛載 `sre-bench-gateway-ca/ca.pem` 作伺服器信任根。使用另一個 projected `serviceAccountToken`，`audience: sre-bench-observer`、`expirationSeconds: 3600`，每次請求從掛載檔讀新權杖。以 Bearer token 呼叫 `GET https://sre-bench-cpu.sre-bench-observability.svc:8443/v1/catalog-cpu`。回應包含 `namespace`、`metric` 和 `series`。每筆 series 的 `pod`、`value`、`time_ms` 是 Product Catalog 容器的累積 throttled periods 及 Unix 毫秒時間。比較同一 Pod 的前後值，用 Pod 名辨識重建。服務依憑證身分固定 namespace。此 metric 在容器具有 CPU cap 時取樣。[GKE cAdvisor 指標](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/cadvisor-kubelet-metrics)

## 部署驗證

使用 `sre-bench-build/submit` 送出區域建置 `7b2faffe-9232-4187-8100-ce6d42efa326`，並由 GKE 拉取、執行產出的私有 digest。兩個 lane 皆解析私有 DNS，驗證主機憑證並取得 `/api/products`。各 lane 的 100m CPU 限額探針均取得正值的 throttled periods。觀測身分可查本 lane 事件，跨 lane 事件回應 403。SQL 可查入帳時間及商品與承運筆數，更新與讀取配送地址均遭拒。

## Terraform 維護

先完成專用 GKE、Registry、lane、Accounting 基線欄位和 observability namespace 的部署。有對應工作快取和 kubeconfig 的維運者可從 repo 根目錄執行以下指令。現行 state 位於 `$cache/terraform-k656.tfstate`。避免為同一實體資源另建 state。

```bash
source scripts/gcp.env.sh
umask 077
mkdir -p "$cache"
export TF_DATA_DIR="$cache/terraform-data"
export GOOGLE_OAUTH_ACCESS_TOKEN="$(gc auth print-access-token)"
terraform -chdir=infra/terraform init -backend-config="path=$cache/terraform-k656.tfstate"
terraform -chdir=infra/terraform plan -out="$cache/k656.tfplan"
terraform -chdir=infra/terraform apply "$cache/k656.tfplan"
unset GOOGLE_OAUTH_ACCESS_TOKEN
```

CA 私鑰及資料庫密碼僅在維運端的 `$cache/k656-pki` 保存，執行時憑證與 DSN 透過 Kubernetes Secret 提供。保護並備份該目錄。HTTPS 與 CPU 查詢的葉憑證有效期為 90 天。到期前保留原 CA，用 `-replace=terraform_data.tls` 建立輪替計畫。套用後重啟 `sre-bench-observability/sre-bench-cpu` Deployment 讀入新憑證，重新驗證兩個 lane。回收基礎設施前，先檢視 Terraform destroy 計畫及自己的來源暫存物件，趁叢集仍存在處理這批 Terraform 資源。`cloudbuild.googleapis.com` 不會因回收而停用。
