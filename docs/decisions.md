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

依 H301 A 使用 `gcloud projects add-iam-policy-binding` 加上單筆綁定。後續如有其他必要的最小綁定，逐筆記入此表。
