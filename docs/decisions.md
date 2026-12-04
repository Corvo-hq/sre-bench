# 基礎建設決策

## S01 私有 GKE 與費用

- 專案為 `corvo-qa`，區域為 `asia-east1`，GKE Standard 控制平面位於 `asia-east1-b`。試跑採單區，以降低成本並保留 Kubernetes 網路與儲存控制。
- 以可重跑的 gcloud 腳本管理少量具固定名稱的資源，以雲端標記核對所有權。腳本可以從部分完成的狀態重跑，避免在共享專案另設遠端 Terraform state。標記不符時停止。
- 試跑從一台 `n2-standard-4` 起步，依 Pod requests 自動擴至兩台。區域 E2 CPU 配額僅 8，N2 配額 32，能容納兩台與升級替換。Standard 保留一台最低節點，試跑結束可刪除付費叢集。
- 節點使用專用 VPC、無公網 IP、Cloud NAT 與專用服務帳號。管理面停用 IP endpoint，走 Google 提供的 DNS 管理端點並要求 IAM 與 Kubernetes RBAC。應用入口使用區域內部 L7 Gateway。
- GCP 支援標籤的資源一律設定 `sre-bench=true` 及 `sre-bench-card=k656`。VPC、子網、路由器與服務帳號用 description 記錄所有權。Cloud NAT 不提供標籤欄位，僅掛在卡片的專用 router。Teardown 會驗證標籤，並讓 Gateway controller 回收代管資源。無標籤的基礎網路與服務帳號保留。
- 預算提醒採 USD 350 的 50%、70%、85%、100%。帳務幣別為 TWD，預算額以 2026-12-04 臺銀美元即期買賣中間價 32.995 換算，取整為 TWD 11,548。提醒依 `corvo-qa` 及 `sre-bench=true` 篩選。費用目標 USD 250 另以日估和試跑期限追蹤。部分網路費無法依標籤歸屬，需另外核對。[臺銀美元歷史匯率](https://rate.bot.com.tw/xrt/quote/l6m/USD) · [Billing Budget API](https://docs.cloud.google.com/billing/docs/reference/budget/rest/v1/billingAccounts.budgets)

[Google Cloud GKE 網路隔離](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/latest/network-isolation) · [GKE 定價](https://cloud.google.com/kubernetes-engine/pricing) · [Compute Engine 定價](https://cloud.google.com/products/compute/pricing/general-purpose) · [Cloud NAT 定價](https://cloud.google.com/nat/pricing)

### H301 A 最小 IAM 授權

| 範圍 | 自建服務帳號 | 新增角色 | 用途 |
| --- | --- | --- | --- |
| `corvo-qa` | `sre-bench-k656-node@corvo-qa.iam.gserviceaccount.com` | `roles/container.defaultNodeServiceAccount` | GKE 節點註冊、系統日誌與監控 |
| `asia-east1/sre-bench-k656` Artifact Registry | `sre-bench-k656-build@corvo-qa.iam.gserviceaccount.com` | `roles/artifactregistry.writer` | 發布 pilot 映像至此 repository |
| `asia-east1/sre-bench-k656` Artifact Registry | `sre-bench-k656-node@corvo-qa.iam.gserviceaccount.com` | `roles/artifactregistry.reader` | 節點依 digest 拉取 pilot 映像 |
| `corvo-qa-sre-bench-k656-build-src` bucket | `sre-bench-k656-build@corvo-qa.iam.gserviceaccount.com` | `projects/corvo-qa/roles/sreBenchK656SourceGet` | 依物件名稱及世代讀取暫存來源 |
| `corvo-qa-sre-bench-k656-build-src` bucket | `sre-bench-k656-submit@corvo-qa.iam.gserviceaccount.com` | `roles/storage.objectCreator` | 上傳新的暫存物件 |
| `corvo-qa` | `sre-bench-k656-build@corvo-qa.iam.gserviceaccount.com` | `roles/logging.logWriter` | 建置日誌送到 Cloud Logging |
| `corvo-qa` | `sre-bench-k656-submit@corvo-qa.iam.gserviceaccount.com` | `projects/corvo-qa/roles/sreBenchK656Submit` | 呼叫專案層級的 `cloudbuild.builds.create`、`cloudbuild.builds.get` |
| `sre-bench-k656-build@corvo-qa.iam.gserviceaccount.com` | `sre-bench-k656-submit@corvo-qa.iam.gserviceaccount.com` | `roles/iam.serviceAccountUser` | 送件時指定專用建置身分 |
| `sre-bench-k656-submit@corvo-qa.iam.gserviceaccount.com` | `corvo-qa.svc.id.goog[sre-bench-build/submit]` | `roles/iam.workloadIdentityUser` | 讓指定 KSA 取得短效送件身分 |

依 H301 A 以各資源的 `gcloud … add-iam-policy-binding` 加入必要的成員。Pilot Terraform apply 執行 `infra/terraform/build-iam.sh`，可在中斷後安全重跑。Cloud Build API、服務帳號、IAM 角色與 DNS 記錄類型沒有資源 labels 欄位。服務帳號和自訂角色使用說明標記，DNS A 記錄從屬有標籤的 K656 私有區域。

## S02 雙 lane 與訂單基線

- 使用 Kubernetes namespace 分隔兩份 OpenTelemetry Demo 3.1.0，Helm chart 0.42.8 固定 SHA-256，執行映像鎖 OCI digest。各 lane 的 PostgreSQL、Kafka 與付款記錄各用專屬磁碟。Valkey 保存可重建的購物車狀態。
- 付款 mock 以 trace ID 做冪等鍵，SQLite 保存付款結果。承運 mock 使用合成地址產生報價。Kafka 使用單 broker，Controller 開機時可經本 lane Service 找到自己。端點由 Gateway Host 分流。
- 固定 Locust 種子 656，各 lane 五個使用者每秒各約四個任務。任務權重為瀏覽、購物車、checkout 各 70／20／10，checkout 另有一次寫入購物車，因此 HTTP 請求速率略高於任務速率。訂單 ID 與 trace ID 用於對帳，付款 mock 只取得冪等鍵和合成收據 ID。
- 健康門檻為 checkout 成功率至少 99%、成功 checkout p95 不超過 750 ms、入帳 p95 不超過 30 秒，並要求成功訂單、明細和承運記錄齊全及恰好一次付款。入帳時間自該筆 checkout 開始計。

## S03 觀測收集與告警

- 每 lane 一個 OTLP Collector，同一筆資料經 lane 標記與去識別後送往兩套後端，健康探針保留完整樣本。共享後端維持 ClusterIP，普通 lane Pod 僅可送往本 lane Collector，後端另接受具 Collector 標籤的 Pod。
- SigNoz 使用固定 Helm chart 1.0.1，保留 chart 的 ClickHouse migrator。Collector 採固定設定，部署時由 post-renderer 移除 OpAMP 參數，避免初始管理設定讓 OTLP 接收器停在空管線。 [SigNoz Collector 靜態模式](https://github.com/SigNoz/signoz-otel-collector#standalone-mode)
- Prometheus 警報使用五分鐘統計窗、最低有效樣本數及兩分鐘持續時間。Alertmanager 將事件送進內部記錄接收器，保留收到時間及原始 webhook 欄位供驗證。
