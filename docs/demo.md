# K656 Demo

入口為 [bench-demo.corvoai.io](https://bench-demo.corvoai.io/)。各站使用既有的 Cloudflare Access，僅允許 `@corvoai.io` 的 One-time PIN。每站有自己的 Access audience，Tunnel 在進入叢集前驗證 JWT。叢集內入口為 ClusterIP。

## 服務盤點

兩條 lane 的應用共用同一操作頁，各頁可選 lane。API 對照 OpenTelemetry Demo 3.1.0 的協定。[gRPC 定義](https://github.com/open-telemetry/opentelemetry-demo/blob/3.1.0/pb/demo.proto)

| 已部署服務 | 類型 | 操作入口 |
| --- | --- | --- |
| Frontend、Frontend Proxy、lane HTTPS gateway | UI 與商店 API | [商店 1](https://bench-shop-1.corvoai.io/)、[商店 2](https://bench-shop-2.corvoai.io/) |
| Ad | gRPC | [bench-ad](https://bench-ad.corvoai.io/) 查廣告 |
| Cart | gRPC | [bench-cart](https://bench-cart.corvoai.io/) 讀 demo 購物車 |
| Checkout | gRPC | [bench-checkout](https://bench-checkout.corvoai.io/) 下單，等待共用租約 |
| Currency | gRPC | [bench-currency](https://bench-currency.corvoai.io/) 換算幣別 |
| Email | HTTP | [bench-email](https://bench-email.corvoai.io/) 訂單確認，等待共用租約 |
| Image Provider | HTTP | [bench-image-provider](https://bench-image-provider.corvoai.io/) 查服務狀態。商品圖片由商店顯示 |
| Payment | gRPC | [bench-payment](https://bench-payment.corvoai.io/) 合成付款，等待共用租約 |
| Product Catalog | gRPC | [bench-product-catalog](https://bench-product-catalog.corvoai.io/) 搜尋商品 |
| Quote | HTTP | [bench-quote](https://bench-quote.corvoai.io/) 依件數取得運費 |
| Recommendation | gRPC | [bench-recommendation](https://bench-recommendation.corvoai.io/) 查推薦商品 |
| Shipping | gRPC | [bench-shipping](https://bench-shipping.corvoai.io/) 取得運費 |
| Accounting、Fraud Detection | 事件 consumer | 私有，從合成交易的 trace 和入帳觀測 |
| Kafka、PostgreSQL、Valkey Cart、Valkey 版本 A/B、ClickHouse、Keeper | 資料庫與訊息服務 | 私有 |
| Payment Mock、Payment/Payment Hop proxy、Quote/Shipping origin 和 proxy | 合成依賴與故障 fixture | 私有，由相應的操作頁呼叫業務服務 |
| Flagd、fault-control、lifecycle、publisher、harness observer、私有 harness coordinator | 控制與觀測 | 私有，後續由 Demo 呼叫具共用租約的 coordinator |
| OTLP Collector、fanout、SigNoz Collector、ClickHouse Operator、CPU/workload status、alert receiver | 遙測接收與內部維運 | 私有 |
| Alertmanager、Loki、Tempo | 內部告警、日誌、trace | 私有 |
| SigNoz | UI | [bench-signoz](https://bench-signoz.corvoai.io/)，Demo 窗口使用完整 UI，先過 Access，再用 SigNoz 帳號登入 |
| Prometheus | 查詢頁 | [bench-prometheus](https://bench-prometheus.corvoai.io/)，PromQL GET |
| Grafana | 未部署 | 沒有網頁入口 |
| OpenSRE、Nuphos、SigNoz Agent、HolmesGPT | 未接線 | Demo 顯示各產品的回應位置 |

API 表單只發送預先定義的 HTTP 或 gRPC 方法。瀏覽器選擇固定 lane，後端以對應的 Service DNS 和專用 NetworkPolicy 發出請求。部署不掛 Kubernetes API token。操作紀錄寫入 Pod stdout，包含 Access 帳號、時間、lane、方法和結果。請求內容與上游回應不進稽核 log。

## 部署與驗收

1. 由 `infra/demo` 建置映像，推送到既有私有 K656 Artifact Registry，再將 `demo-console@sha256:…` 完整值填到私有 Terraform 設定的 `demo_image`。避免把 registry 登入權杖或其他憑證放進建置 context。
2. 從已核對 SHA-256 的公開 `mechanisms.json` 和已 pin 的私有 suite Git commit 建立目錄。只有 UI 需要的欄位進入既有 K656 namespace 的 Secret。原始 `suite.json`、seed 和 `gold` 仍在私有 repo。先確認私有來源的存取授權及工作目錄權限。

   ```bash
   source scripts/gcp.env.sh
   scripts/demo-catalogue.py --mechanisms "$mechanisms_file" \
     --holdout-repo "$private_holdout_checkout" --holdout-ref "$holdout_commit" \
     --output "$SRE_BENCH_CACHE/demo-cases.json"
   kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-public create secret generic demo-catalogue \
     --from-file="cases.json=$SRE_BENCH_CACHE/demo-cases.json" \
     --save-config=false
   ```

   更新既有 Secret 時，以 `create secret … --dry-run=client -o json | kubectl replace -f -` 經管道傳輸，勿把輸出存入日誌。Secret 和本機暫存均不進 Git 或 Terraform state。
3. 沿用 [公開入口](public-access.md) 的 `k656/public` backend、Access IdP、現有五站開關與管理員驗證。先執行 `scripts/public-cloudflare.py check-dns --demo-only --inputs "$config"`。套用 `expose_demo=true` 和 `publish_demo=false`，等待 `deployment/demo-console` Ready，檢查 Access 設定及隧道 JWT audience。這一步只接 Prometheus 查詢，API 頁的 lane 網路規則隨發布建立。Demo Pod 使用觀測池 50m CPU request 和 64Mi 記憶體 request，先核對觀測節點容量及既有 12 核配額。
4. 與 harness 確認 Demo 窗口後，套用 `publish_demo=true` 與 `full_signoz=true`。核對計畫只更動 K656。以 Access 帳號登入，再用已建立的 SigNoz 管理員 `yuankai@corvoai.io` 登入完整 UI。管理員密碼從 [公開入口](public-access.md) 的 Secret 指令直接送往剪貼簿。代理阻擋註冊頁和註冊 API，既有原生帳號及角色仍由 SigNoz 驗證。
5. 逐站確認匿名 `/` 與 API 路徑回 302 到核准的 Access team。確認公司信箱 PIN 登入、外部信箱被拒、完整 SigNoz UI 可登入而註冊回 404、案例數為 36 公開機制加 432 Holdout 和 144 替補。從 API 頁操作兩個 lane，核對選定 lane 與真實回應。
6. 完整演練要等共用 coordinator 接線。用控制台選一案和一條 lane，驗證 benchmark 租約有效時回「benchmark 使用中」。在取得同一把租約後跑完注入、觀測、還原、健康與清理。截圖與錄影存到 `$SRE_BENCH_CACHE/demo-evidence`，避免收錄 PIN、Cookie 或管理員密碼。

## Harness 接線

目前控制台可搜尋所有投影案例、看兩條 lane 的 Prometheus 讀值，並開啟 SigNoz 和 Prometheus。案例是否能執行須由 harness 回報。持有正式租約的 coordinator 必須是同一個本機檔案系統、同一個 queue 鎖及同一個 SQLite journal。獨立 Pod 的 SQLite 無法協調既有排程。目前注入、還原與改動 lane 狀態的 API 維持停用。

接線後，瀏覽器送出 `case_id`、`lane` 或已建立的 `run_id`，由 coordinator 查找既有案例設定、支援能力及原始執行資料。介面需要回傳執行階段與忙碌狀態，控制台用 `run_id` 查詢同一次操作。事件記錄 Access 帳號、UTC 時間、案例和 lane。還原後沿用 harness 的恢復觀測窗和清理驗收，兩者成功後釋放 lane。Prometheus 短窗讀值供操作時查看，正式健康狀態取自 harness 的完整觀測窗。

產品接線後由私有 coordinator 以 `run_id` 回傳各產品摘要，欄位為 `run_id`、`product_id`、`status`、`observed_at` 與 `summary`。產品 ID 為 `opensre`、`nuphos-claude`、`signoz-agent` 或 `holmesgpt`。狀態可為 `pending`、`running`、`completed` 或 `failed`。回應文字由控制台以純文字呈現，產品執行權限仍由 harness 管理。

## 交還及回收

正式 run 前先恢復 `full_signoz=false`，並依原觀測規則撤下兩站觀測入口。把 `publish_demo`、`expose_demo` 兩者設為 `false`，撤回演練入口與 API，確認沒有 demo lease、私有路由與新增的 DNS 再交還 harness。完整回收按 [公開入口](public-access.md) 的 teardown，namespace 隨專用 Terraform state 回收時同時移除目錄 Secret。依保存要求刪除工作站的題庫投影及驗收材料。
