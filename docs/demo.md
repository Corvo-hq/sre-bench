# K656 Demo

入口為 [bench-demo.corvoai.io](https://bench-demo.corvoai.io/)。各站使用既有的 Cloudflare Access，僅允許 `@corvoai.io` 的 One-time PIN。每站有自己的 Access audience。Tunnel 與 Demo origin 都驗證 RS256 簽章、簽發者、audience 與到期時間。Demo origin 從既有 Access team 的 JWKS 端點取得輪替的公開金鑰。ClusterIP 的 NetworkPolicy 只允許 Tunnel connector 連入。

## 服務盤點

兩條 lane 的應用共用同一操作頁，各頁可選 lane。API 對照 OpenTelemetry Demo 3.1.0 的協定。[gRPC 定義](https://github.com/open-telemetry/opentelemetry-demo/blob/3.1.0/pb/demo.proto)

| 已部署服務 | 類型 | 操作入口 |
| --- | --- | --- |
| Frontend、Frontend Proxy、lane HTTPS gateway | UI 與商店 API | [商店 1](https://bench-shop-1.corvoai.io/)、[商店 2](https://bench-shop-2.corvoai.io/) |
| Ad | gRPC | [bench-ad](https://bench-ad.corvoai.io/) 查廣告 |
| Cart | gRPC | [bench-cart](https://bench-cart.corvoai.io/) 讀 demo 購物車 |
| Checkout | gRPC | [bench-checkout](https://bench-checkout.corvoai.io/) 下單，待驗證合成交易 fixture |
| Currency | gRPC | [bench-currency](https://bench-currency.corvoai.io/) 換算幣別 |
| Email | HTTP | [bench-email](https://bench-email.corvoai.io/) 訂單確認，待驗證合成交易 fixture |
| Image Provider | HTTP | [bench-image-provider](https://bench-image-provider.corvoai.io/) 查服務狀態。商品圖片由商店顯示 |
| Payment | gRPC | [bench-payment](https://bench-payment.corvoai.io/) 合成付款，待驗證合成交易 fixture |
| Product Catalog | gRPC | [bench-product-catalog](https://bench-product-catalog.corvoai.io/) 搜尋商品 |
| Quote | HTTP | [bench-quote](https://bench-quote.corvoai.io/) 依件數取得運費 |
| Recommendation | gRPC | [bench-recommendation](https://bench-recommendation.corvoai.io/) 查推薦商品 |
| Shipping | HTTP | [bench-shipping](https://bench-shipping.corvoai.io/) 取得運費 |
| Accounting、Fraud Detection | 事件 consumer | 私有，從合成交易的 trace 和入帳觀測 |
| Kafka、PostgreSQL、Valkey Cart、Valkey 版本 A/B、ClickHouse、Keeper | 資料庫與訊息服務 | 私有 |
| Payment Mock、Payment/Payment Hop proxy、Quote/Shipping origin 和 proxy | 合成依賴與故障 fixture | 私有，由相應的操作頁呼叫業務服務 |
| Flagd、fault-control、lifecycle、publisher、harness observer、私有 harness coordinator | 控制與觀測 | 私有。Demo 經共用租約委派給 coordinator |
| OTLP Collector、fanout、SigNoz Collector、ClickHouse Operator、CPU/workload status、alert receiver | 遙測接收與內部維運 | 私有 |
| Alertmanager、Loki、Tempo | 內部告警、日誌、trace | 私有 |
| SigNoz | UI | [bench-signoz](https://bench-signoz.corvoai.io/)，Demo 窗口使用完整 UI，先過 Access，再用 SigNoz 帳號登入 |
| Prometheus | 查詢頁 | [bench-prometheus](https://bench-prometheus.corvoai.io/)，PromQL GET |
| Grafana | 未部署 | 沒有網頁入口 |
| OpenSRE、Nuphos、SigNoz Agent、HolmesGPT | 未接線 | Demo 顯示各產品的回應位置 |

API 表單只發送預先定義的 HTTP 或 gRPC 方法。瀏覽器選擇固定 lane。後端先查共用 coordinator，有租約、故障 profile 或 coordinator 離線時拒絕呼叫，其餘透過對應的 Service DNS 和專用 NetworkPolicy 發出。唯讀呼叫也會產生流量，因此只在 harness 確認停排的窗口發布操作頁。部署不掛 Kubernetes API token。

## 部署與驗收

共用 harness coordinator 尚在原主機時，可把 `expose_demo`、`publish_demo` 和 `demo_catalogue_only` 設成 `true`，常駐發布案例控制台。此模式只有 `bench-demo.corvoai.io`，關閉 lane 操作、狀態輪詢和 worker bridge，只保留既有的商店及查詢連結。正式排程和 demo worker 遷移時須共用同一個 journal 和兩組 lane 鎖，完成交接與互斥驗證後才開放注入及還原。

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
3. 沿用 [公開入口](public-access.md) 的 `k656/public` backend、Access IdP、現有五站開關與管理員驗證。先執行 `scripts/public-cloudflare.py check-dns --demo-only --inputs "$config"`。套用 `expose_demo=true` 和 `publish_demo=false`，等待 `deployment/demo-console` Ready，檢查 Access 設定及隧道 JWT audience。API 頁的 lane 網路規則隨發布建立。Demo Pod 使用觀測池 50m CPU request 和 64Mi 記憶體 request，先核對觀測節點容量及既有 12 核配額。
4. 與 harness 確認 Demo 窗口後，套用 `publish_demo=true` 與 `full_signoz=true`。核對計畫只更動 K656。以 Access 帳號登入，再用 owner 指定的 SigNoz 管理員帳號登入完整 UI。管理員密碼從 [公開入口](public-access.md) 的 Secret 指令直接送往剪貼簿。代理阻擋註冊頁和註冊 API，既有原生帳號及角色仍由 SigNoz 驗證。開啟 Dashboards 與 Traces Explorer 核對 session 及查詢，確認網路面板未出現 429。
5. 逐站確認匿名 `/` 與 API 路徑回 302 到核准的 Access team。確認公司信箱 PIN 登入、外部信箱被拒、完整 SigNoz UI 可登入而註冊回 404、案例數為 36 公開機制加 432 Holdout 和 144 替補。從 API 頁操作兩個 lane，核對選定 lane 與真實回應。
6. 啟動下節的 worker。用控制台選 `R06` 和一條 lane，驗證 benchmark 租約有效時回「benchmark 使用中」。在取得同一把租約後跑完注入、觀測、還原、健康與清理。截圖與錄影存到 `$SRE_BENCH_CACHE/demo-evidence`，避免收錄 PIN、Cookie 或管理員密碼。

## 啟動共用 harness worker

Worker 跟現行 K656 queue 放在同一台主機，使用同一個 `k656-pilot-budget.sqlite`、`k656-queue-<lane>.lock` 和 `<lane>.lock`。它透過 Kubernetes API 驗證的 `port-forward` 主動向 Demo Pod 取指令。Pod 的 worker listener 只有 loopback 可達，憑證由專用 Secret 掛入，不經瀏覽器、Cloudflare 或 Terraform。先在 coordinator 主機的私有工作目錄建立 bridge key。

```bash
source scripts/gcp.env.sh
(umask 077; set -o noclobber; python3 -c 'import secrets; print(secrets.token_hex(32))' > "$SRE_BENCH_CACHE/demo-bridge-key")
kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-public create secret generic demo-bridge \
  --from-file="key=$SRE_BENCH_CACHE/demo-bridge-key" --save-config=false
kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-public port-forward \
  --address 127.0.0.1 deployment/demo-console 18091:8091
```

套用 `expose_demo=true` 時，Terraform 建立 `sre-bench-public/sre-bench-demo-worker` ServiceAccount，並在 `sre-bench-lane-01`、`sre-bench-lane-02` 各建立一組 Role 和 RoleBinding。Worker 可讀取具名的 R06 Deployment，僅能 patch `accounting`、`checkout` 和 `product-catalog`，且只能更新具名的 fault-control、lifecycle request 和 observer evidence ConfigMap。R06 以既有 fault-control ConfigMap 的標籤驗證 lane 歸屬。Kafka、資料庫、Valkey 和獨立 observer 的現行 harness 流程需要在兩條 lane 內讀 Pod 日誌和執行 `exec`。RBAC 無法依 Pod label 限制這兩個 subresource，因此權限涵蓋這兩條 lane 內動態命名的 Pod。Worker 對 Secrets API、其他 namespace 資源及叢集資源無額外權限。

操作者保留原本的 K656 kubeconfig 供 port-forward 和簽發短效 TokenRequest 使用。在 coordinator 主機的私有目錄執行下列指令產生 worker 專用 kubeconfig。腳本驗證實際 Kubernetes 身分後才原子替換檔案，檔案權限為 `0600`。常駐部署每 10 分鐘以原操作者身分重跑第一行，監控失敗並在憑證到期前恢復簽發。Worker 每次呼叫 Kubernetes 重新讀取該檔。撤下 demo 前先停止並完成清理，再停續發、刪除本機 kubeconfig，最後關閉 `expose_demo` 以回收 ServiceAccount 和兩組綁定。

在同一主機的另一個程序啟動唯一的 worker。`approved_harness_checkout` 指向審查過、含 K656 現場功能的 harness checkout。`r06_observer_image` 取自已通過現場 R06 試跑的 observer 映像 digest。Worker 啟動時核對 ServiceAccount 身分。確認主機與 Pod 時鐘同步。常駐部署由程序管理器監督 worker 和 port-forward 並在異常退出時重啟，worker 會在 bridge 恢復後繼續輪詢。

```bash
scripts/demo-worker-kubeconfig.sh
python3 scripts/demo-worker.py --harness "$approved_harness_checkout" \
  --kubeconfig "$SRE_BENCH_CACHE/demo-worker.kubeconfig" \
  --journal "$SRE_BENCH_CACHE/k656-pilot-budget.sqlite" \
  --bridge-key "$SRE_BENCH_CACHE/demo-bridge-key" --r06-image "$r06_observer_image"
```

啟動前，以 worker 的 kubeconfig 跑下列授權檢查。兩條 lane 的具名 ConfigMap 讀取、product-catalog patch 和 Pod exec 須回 `yes`。讀取 Secret、變更 RoleBinding、執行觀測 namespace 的 Pod exec，以及讀取叢集 Namespace 都須回 `no`。

```bash
worker_kubectl=(kubectl --kubeconfig "$SRE_BENCH_CACHE/demo-worker.kubeconfig" --context "$SRE_BENCH_CONTEXT")
for lane in sre-bench-lane-01 sre-bench-lane-02; do
  "${worker_kubectl[@]}" auth can-i get configmap/sre-bench-fault-control -n "$lane"
  "${worker_kubectl[@]}" auth can-i patch deployment/product-catalog -n "$lane"
  "${worker_kubectl[@]}" auth can-i create pods --subresource=exec -n "$lane"
  "${worker_kubectl[@]}" auth can-i get secrets -n "$lane"
  "${worker_kubectl[@]}" auth can-i patch rolebindings -n "$lane"
done
"${worker_kubectl[@]}" auth can-i create pods --subresource=exec -n sre-bench-observability
"${worker_kubectl[@]}" auth can-i get namespace/sre-bench-lane-01
```

Worker 自啟動到還原完成都持有 journal 同目錄的 `k656-demo-worker.lock`。第二個 worker 會立即結束。控制台用唯讀連線查 SQLite 租約，並讀 lane 的故障 profile。只有執行或補做還原才會拿 queue 和 runner 的鎖。排程器在兩輪之間可能尚無租約，按注入時仍由兩把鎖、DB 交易和 profile 確認 lane 是否可用。

同一條 lane 的 `sre-bench-observer-evidence` 每次只能由一個取樣程序寫入。Demo worker 自取租約起到清理完成負責取樣，收集付款收據、入帳與故障訊號。允許操作 demo 的 lane 勿另開常駐的 `python -m harness.live.evidence --observer` 程序，包含故障還原及 worker 重啟補做清理期間。Harness 專用的取樣程序由 harness 隨正式 run 的占用期管理。交接時，前一個執行者的取樣程序須在釋放 lane 租約前結束。若發現仍有獨立取樣程序在寫入，先由擁有者確認並完成該程序的交接。

已通過 Access 的公司同事都可要求還原目前的 demo run。程序結束前會送出還原並等待各 run，重新啟動會補做既有 demo run 的還原。驗證或清理失敗時保留租約，等待重試。

公開目錄的 `R06` 產品目錄 CPU cap 是目前可執行的案例。它沿用 pilot 的 `browse-peak` 條件、60m CPU 上限、`step` 注入流量、`early` 階段和 `browse-step` lifecycle 流量。其他案例與尚未驗證的 holdout 組合可瀏覽。Checkout、Payment 和 Email 寫入等候相容的合成流量 fixture。

Kubernetes Pod stdout 記錄收到的操作、HTTP 結果、已驗證的 Access 帳號及可用的 lane、case 和 run ID。以 `kubectl logs -n sre-bench-public deployment/demo-console` 查詢。共用 journal 的 `demo_*` 事件記錄接受操作後的租約、驗證和還原結果，可用 run ID 核對。請求和上游回應內容留在稽核紀錄之外。

## 操作 Demo

1. 在核准窗口開啟控制台，用公司信箱的 PIN 登入。
2. 選擇 `R06` 和 harness 交給你的 lane，點「注入」。先暖機 75 秒，再取得 600 秒連續健康基線。基線或訊號需要重等時，從點選到「注入已生效」最多約 30 分鐘。
3. 畫面顯示「注入已生效」後，沿 Prometheus 或 SigNoz 連結查看同一個 lane 的變化。控制台顯示 harness 最新完整觀測窗的結帳成功率、結帳 p95 和 30 秒內入帳率。相同觀測窗供 Verifier 確認故障訊號與 SLO breach。確認後最多保留 180 秒。
4. 點「還原」。還原生效後先等 30 秒穩定，再等 300 秒連續健康。訂單核對及清理通過後，畫面顯示「健康，已清理」，此時才能交還 lane。

產品接線後由私有 coordinator 以 `run_id` 回傳各產品摘要，欄位為 `run_id`、`product_id`、`status`、`observed_at` 與 `summary`。產品 ID 為 `opensre`、`nuphos-claude`、`signoz-agent` 或 `holmesgpt`。狀態可為 `pending`、`running`、`completed` 或 `failed`。回應文字由控制台以純文字呈現，產品執行權限仍由 harness 管理。

## 交還及回收

先停止接受新的 Demo 操作，確認各 run 已還原、恢復健康並清理。以 SIGTERM 關閉 worker 並等程序結束，再停止 port-forward。把 `full_signoz`、`publish_demo`、`expose_demo` 設為 `false`，撤回演練入口、DNS 及 lane API 的網路規則。正式 run 另外依原觀測規則撤下兩站觀測入口。核對沒有 demo lease 或故障 profile，並從 `sre-bench-public` 刪除 `demo-catalogue` 和 `demo-bridge` Secret 後交還 harness。完整回收沿用 [公開入口](public-access.md) 的 teardown。依保存要求刪除工作站的 bridge key、題庫投影及驗收材料。
