# K656 Demo

[案例目錄](https://bench-demo.corvoai.io/)和[報告](https://bench-cases.corvoai.io/)開放瀏覽。[員工操作](https://bench-demo-control.corvoai.io/)仍使用 Cloudflare Access，只允許 `@corvoai.io` 的 One-time PIN。員工操作與各服務的受保護入口各有自己的 Access audience。Tunnel 與 Demo origin 都驗證 RS256 簽章、簽發者、audience 與到期時間。Demo origin 從既有 Access team 的 JWKS 端點取得輪替的公開金鑰。ClusterIP 的 NetworkPolicy 只允許 Tunnel connector 連入。

部署時設 `public_browsing=true`。在變更前以 Cloudflare API 確認新操作域名無其他 DNS 或重疊 Access app，且區域憑證涵蓋它。檢查 Terraform plan 中的 Access、Tunnel、DNS 與叢集變更都對應本次兩個站點，再確認 worker journal 無活動 demo run。公開控制台僅服務靜態檔案、設定、題目投影與核准的產品摘要，所有 POST 回 403。操作域名保留每站 audience 驗證、同站 `Origin` 檢查、共用 Lease 與預算門檻。個別服務操作域名仍依原設定管理。

兩站共用[正式結果](report-site.md#正式結果)，由 harness 完成盲評與去敏後提供核准快照。控制台公開首頁的正式結果區會顯示同一份逐輪資料，包含參考告警到診斷耗時、模型 token 用量與模型費用。

核准公開的 demo 接線摘要用報告建置器的 `--demo-results` 參數發布。建置會先檢查格式和去敏規則，再產生 Terraform 使用的 `product-results.json`。原始產品回應、私有 journal 和遙測留在執行端。未提供快照時，公開頁會顯示尚無公開結果。[發布格式與檢查](report-site.md#正式結果)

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

API 表單只發送預先定義的 HTTP 或 gRPC 方法。瀏覽器選擇固定 lane。後端先查共用 coordinator，有租約、故障 profile 或 coordinator 離線時拒絕呼叫，其餘透過對應的 Service DNS 和專用 NetworkPolicy 發出。唯讀呼叫也會產生流量，因此只在 harness 確認停排的窗口發布操作頁。控制台容器不掛 Kubernetes API token。

## 部署與驗收

把 `expose_demo`、`publish_demo` 和 `demo_catalogue_only` 設成 `true` 可常駐發布案例控制台與商店及查詢連結。以案例模式完成驗收和共用鎖交接後，再開放 lane 注入及還原。個別服務操作頁由 `expose_demo_api` 控制，只在 harness 核准停排的窗口發布。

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
3. 沿用 [公開入口](public-access.md) 的 `k656/public` backend、Access IdP、現有五站開關與管理員驗證。先執行 `scripts/public-cloudflare.py check-dns --demo-only --inputs "$config"`。套用 `expose_demo=true` 和 `publish_demo=false`，等待 `deployment/demo-console` Ready，檢查 Access 設定及隧道 JWT audience。API 頁的 lane 網路規則隨 `expose_demo_api` 和 `publish_demo` 一起開啟才建立。觀測池上控制台 request 為 50m／64Mi，啟用 worker 再加 30m／96Mi。套用前先核對觀測節點餘裕。Kubelet 直接向 Pod origin 查 `/ready`，公開網域的 `/ready` 固定回 404。
4. 與 harness 確認 Demo 窗口後，套用 `publish_demo=true`、`expose_demo_api=true` 與 `full_signoz=true`。操作頁與完整 SigNoz 驗收後關閉對應開關。核對計畫只更動 K656。以 Access 帳號登入，再用 owner 指定的 SigNoz 管理員帳號登入完整 UI。管理員密碼從 [公開入口](public-access.md) 的 Secret 指令直接送往剪貼簿。代理阻擋註冊頁和註冊 API，既有原生帳號及角色仍由 SigNoz 驗證。開啟 Dashboards 與 Traces Explorer 核對 session 及查詢，確認網路面板未出現 429。
5. 依[公開入口驗收](public-access.md#正式結果驗收窗口)確認案例目錄與報告可匿名瀏覽、公開網域拒絕 POST，操作網域的匿名請求回 302 到核准的 Access team。確認公司信箱 PIN 登入、外部信箱被拒、完整 SigNoz UI 可登入而註冊回 404、案例數為 36 公開機制加 432 Holdout 和 144 替補。從 API 頁操作兩個 lane，核對選定 lane 與真實回應。
6. 依下節與 harness 同步切換 Lease，再由控制台選 `R06` 驗證注入與還原。截圖與錄影存到 `$SRE_BENCH_CACHE/demo-evidence`，避免收錄 PIN、Cookie 或管理員密碼。

## 切換到共用 Lane Lease

正式排程、權威 SQLite journal 和 GCP 費用取樣留在原主機。Demo worker 由 Kubernetes 管理，與控制台容器共用 Pod，透過 `127.0.0.1:8091` 和 `demo-bridge` Secret 通訊。只有 worker 掛載專用 ServiceAccount 的輪替權杖。它使用 `demo-worker-journal` 的 5 GiB `ReadWriteOncePod` PVC 保存還原 journal、Checkout 稽核和本機 worker 單例鎖。既有每 lane 的 harness observer 繼續獨占寫入 `sre-bench-observer-evidence`。

1. 與 harness 核對兩端都載入已審查的同一份 `lease-v1` helper。介面最初基準為 [harness commit 784222b](https://github.com/Corvo-hq/sre-bench/commit/784222bebe9b0190ab70159a048bb4a2dba67d63)。確認正式 runner、pilot queue、直接 CLI 與維護入口都已共用 Lease，並準備好正式排程的預算發布器。實際部署將已審查的 #2 完整 head SHA pin 給兩端，並確認 worker 使用同一版 runtime ConfigMap、代理名稱和 digest 規則。
2. 建置兩個 release 映像，推到既有 K656 Artifact Registry，再將 digest 寫入私有設定。Worker 的建置只取指定 Git SHA 的 `catalog`、`harness`、`injector` 及本 checkout 的 worker 程式。以已通過 R06 現場試跑的 observer 映像填 `demo_worker_release.r06_image`。

   ```bash
   scripts/build-demo-worker.sh "$approved_harness_sha" "$worker_image_tag"
   docker push "$worker_image_tag"
   ```

3. 取得雙 lane 空檔並停排，等正式 run 清理完。確認本機 queue 和 lane 鎖可取得、正式 SQLite 無活動租約、兩條 lane 的 profile、lifecycle、部署與 Kafka topic 均已恢復。原本的 worker、port-forward 和直接寫入入口都應停用。以 `scripts/terraform.sh` 正常 plan/apply 建立兩個空的 `Lease/sre-bench-run-lock`。在核心 Terraform 的 `harness_lease_writer` 填入正式排程維運身分的 RBAC subject。以正式排程專用 context 的 `kubectl auth whoami` 核對。把兩個 `metadata.uid` 分別放入兩端設定。Public Terraform 先保留案例模式，以同一已驗證的 User 作為 `demo_budget_publisher`，建立 `sre-bench-public/sre-bench-demo-budget`。

   ```bash
   source scripts/gcp.env.sh
   for lane in lane-01 lane-02; do
     kubectl --context "$SRE_BENCH_CONTEXT" -n "sre-bench-$lane" \
       get lease sre-bench-run-lock -o 'custom-columns=UID:.metadata.uid,HOLDER:.spec.holderIdentity,TRANSITION:.spec.leaseTransitions'
   done
   ```

4. 仍在案例模式時，由正式維護端取得每 lane 的 Lease 執行遷移。確認獨立 bridge 的舊程序已退出，以同一份審查版程式在相同唯讀身分、同一 lane 啟動一個新 bridge。檢查 `sre-bench-observer-evidence` 的新取樣與兩條中央觀測管線，確認既有 journal 已封存至上一輪。維護與正式排程使用同一個絕對路徑 SQLite。發布器常駐啟動後檢查 UTC 判定更新，準備控制台私有 bridge key。檔案與值不進 Git、Terraform 或事件。已有該 Secret 時保留其值。

   ```bash
   python3 -m harness.live.maintenance "$journal" "$lane" \
     --kubeconfig "$KUBECONFIG" --context "$SRE_BENCH_CONTEXT" --lease-uid "$lane_uid" \
     --api-address "$private_api_vip" --api-address "$private_api_endpoint" \
     --payment-image "$approved_c4_digest"
   python3 -m harness.live.demo_budget "$journal" \
     --kubeconfig "$KUBECONFIG" --context "$SRE_BENCH_CONTEXT"
   ```

   已證實斷開的歷史合成 Kafka topic 可逐個傳入 `--retire-topic`。維護驗證舊 profile 為空、無活動 lifecycle、原工作負載 digest 符合預期，再切到中性命名並移除舊控制與 SQL 物件。維護中斷時，停排並以 `--resume RUN --previous-writer-stopped` 接手同一筆。預算發布程序每 30 秒更新，由值班操作環境監控。

   ```bash
   (umask 077; set -o noclobber; python3 -c 'import secrets; print(secrets.token_hex(32))' > "$SRE_BENCH_CACHE/demo-bridge-key")
   kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-public create secret generic demo-bridge \
     --from-file="key=$SRE_BENCH_CACHE/demo-bridge-key" --save-config=false
   ```

5. 把 worker digest、已審查的 `harness_commit`、兩個 `lane_lease_uids` 與 R06 digest 一起填在 `demo_worker_release`。維持 `publish_demo=true`，套用 `demo_catalogue_only=false`。確認同一 Pod 兩個容器 Ready。API Server 的出站 NetworkPolicy 套用到整個 Pod，只有 worker 掛載 API 憑證。各 lane 只給 worker 指定 Lease 的 `get/update`、指定 Deployment 與兩個控制 ConfigMap 的更新權、既有 R06 所需的 lane 內 Pod 日誌和 exec。確認 worker 無法建立、刪除或 patch Lease，無法更新 evidence 或 budget、讀 Secrets 或對其他 namespace 執行 Pod exec。記錄兩端 Git SHA、映像 digest、UID 及測試結果。
6. 驗證兩條 lane 的狀態、雙觀測管線和各 600 秒健康基線。讓正式 runner 實際持有其中一條 lane 的 Lease，確認該 lane 的 demo 狀態與注入都回 `409`，另一條 lane 可獨立取得。再從控制台執行一次 R06，確認 demo 持鎖期間正式端會延後執行。還原、對帳與清理完成才驗證正式端能再取得同一把鎖，最後恢復排程。匿名瀏覽網域的 POST 應回 403，員工操作網域的匿名請求應由 Access 回 302。

持有者每 15 秒續約，每次 lane 寫入前檢查持有者、UID 與 transition。續約暫時失敗時，worker 停止新的注入操作、要求還原並每 2 秒重試。期限內重新確認同一持有者後，原 run 繼續還原。自最後一次確認起滿 30 秒仍無法續約，或確認持有者、UID 或 transition 已變更時，worker 停止所有寫入、取消本機的 kubectl，並保留 journal 等待維護。Lease 的 120 秒過期提示會保留 holder。狀態輪詢只讀 Lease 與 demo journal，排程占用及待還原回 409，無法驗證回 503。已通過 Access 的公司同事可以要求正在執行的 demo run 原持有者還原。

正式端的預算發布器每 30 秒投影一次判定。Worker 在準備前和注入前核對 `sre-bench-demo-budget`，判定超過 90 秒、使用的費用樣本超過 900 秒、拒絕或無法驗證時停止新注入。還原及健康查詢可繼續。

### 失聯或重啟後還原

Pod 收到 SIGTERM 時會停止接單，通知各 lane 的原 run 還原並等待結束。Kubernetes 最多給 1500 秒。觀測或對帳超時、Lease 失聯或 grace period 用盡時，維護人員依下列程序用持久化 journal 完成還原。

1. 保留 PVC 和 Lease，停止該 lane 排程。由維護人員確認原 writer 和子程序已退出，並核對 API 請求、Kafka 管理與 lifecycle 操作都已收斂，原 run 的 journal、profile 和 lifecycle 都一致。Lease 換 UID 或原 writer 仍可能寫入時維持停排。
2. 確認可以接手後，在 `sre-bench-public/sre-bench-demo-recovery` ConfigMap 只放獲准的對象。該 lane 的 key 為 `lane-01.json` 或 `lane-02.json`，值為包含 `run_id`、`lease_uid`、`holder` 和整數 `transition` 的 JSON，全部取自原 run 與目前 Lease。只有原先尚未寫入 lane 且搶鎖結果不明，才可用目前的空 holder（JSON `null`）核對並撤銷本機意圖。用維護帳號更新單一 key，避免覆蓋另一條 lane 的核准。
3. Worker 核對掛載的核准、journal 與 Lease 後，以同一個 `run_id` 條件更新成 recovery holder，只做原 run 的補償、健康驗證與清理。核對新 holder 後移除該核准 key。若原 release 已成功而 SQLite 確認尚未寫入，worker 會用原 release intent 與 Lease transition 核對並補完本機結案。若清理不完整，保留占用並交回維護人員。

公開目錄的 `R06` 產品目錄 CPU cap 是目前可執行的案例。它沿用 pilot 的 `browse-peak` 條件、60m CPU 上限、`step` 注入流量、`early` 階段和 `browse-step` lifecycle 流量。其他案例可瀏覽。Checkout、Payment 和 Email 寫入等候相容的合成流量 fixture。

用 `kubectl logs -n sre-bench-public deployment/demo-console -c console` 查收到的操作、已驗證 Access 帳號與 HTTP 結果，`-c worker` 查 worker 故障。PVC 上的 `demo_*` journal 事件依 run ID 記錄租約、驗證和還原結果。請求和上游回應內容留在操作稽核以外。

## 操作 Demo

1. 從公開控制台點「員工操作（PIN）」，用公司信箱的 PIN 登入。
2. 選擇 `R06` 和控制台顯示可用的 lane，點「注入」。先暖機 75 秒，再取得 600 秒連續健康基線。基線或訊號需要重等時，從點選到「注入已生效」最多約 30 分鐘。
3. 畫面顯示「注入已生效」後，沿 Prometheus 或 SigNoz 連結查看同一個 lane 的變化。控制台顯示 harness 最新完整觀測窗的結帳成功率、結帳 p95 和 30 秒內入帳率。Verifier 要求連續兩個 15 秒窗同時出現故障訊號與 SLO breach。確認後最多保留 180 秒。
4. 點「還原」。還原生效後先等 30 秒穩定，再等 300 秒連續健康。訂單核對、原映像與 Kafka topic 復原後，再確認 300 秒連續健康並關閉觀測世代。畫面顯示「健康，已清理」時才交還 lane。

產品接線後由私有 coordinator 以 `run_id` 回傳各產品摘要，欄位為 `run_id`、`product_id`、`status`、`observed_at` 與 `summary`。產品 ID 為 `opensre`、`nuphos-claude`、`signoz-agent` 或 `holmesgpt`。狀態可為 `pending`、`running`、`completed` 或 `failed`。回應文字由控制台以純文字呈現，產品執行權限仍由 harness 管理。

啟動方式與控制台查詢介面見 [Demo 產品回應](demo-products.md)。

## 交還及回收

通知 harness 停排並停止新的 demo 操作，確認兩條 lane 各自已還原、健康、清理並釋放。切回 `demo_catalogue_only=true` 時維持 `demo_worker_release`，保留 journal PVC。關閉 `expose_demo_api` 與 `full_signoz`，撤回操作頁和完整 SigNoz。核對 worker 已退出，正式排程要回退舊協議時，等叢集內 worker 停寫且兩個 Lease 都空，再啟動舊排程。未完成還原的 lane 維持停排。完整回收前匯出需保留的稽核，將 `publish_demo`、`expose_demo` 設為 `false`，清除 `demo_budget_publisher` 與 `demo_worker_release`，依 [公開入口](public-access.md) 流程回收 DNS、Access 與公用 namespace 中的 Secrets、預算投影和 journal PVC，再回收核心 Terraform 的兩個 Lease。刪除工作站的 bridge key、題庫投影及到期驗收材料。
