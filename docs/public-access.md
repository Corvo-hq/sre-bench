# K656 公開入口

Demo 窗口的完整 SigNoz UI、案例控制台及 API 操作頁見 [K656 Demo](demo.md)。以下為一般觀測入口的設定。

H303 採一層子網域。發布前先確認 corvoai.io 現有的 Cloudflare Universal SSL 憑證有效且涵蓋以下名稱。

| 網址 | 內容 |
| --- | --- |
| [bench-shop-1.corvoai.io](https://bench-shop-1.corvoai.io/) | lane-01 商店 |
| [bench-shop-2.corvoai.io](https://bench-shop-2.corvoai.io/) | lane-02 商店 |
| [bench-signoz.corvoai.io](https://bench-signoz.corvoai.io/) | SigNoz 近期 trace 與 trace ID 查詢 |
| [bench-prometheus.corvoai.io](https://bench-prometheus.corvoai.io/) | PromQL 表單與唯讀查詢 API |
| [bench-cases.corvoai.io](https://bench-cases.corvoai.io/) | 試跑報告、故障機制目錄、正式候選題目與正式結果 |

目前觀測堆疊未部署 Grafana，因此沒有 Grafana 入口。Prometheus 允許 GET/HEAD 的 query、query_range、labels、label values、series，查詢有速率與等待時間上限。商店代理阻擋旗標設定、負載產生、遙測接收及其他管理路徑。SigNoz 查詢頁須另以受邀 Viewer 帳號登入，管理員透過私有介面管理帳號。公開代理僅提供登入、最多 50 筆近期 trace 的固定查詢、依 trace ID 查詢。代理自行產生時間範圍及查詢內容，並拒絕任意 SQL、註冊與管理 API。

人工購物會經過同一個 lane 的服務，訂單、延遲和錯誤會計入 lane 的遙測。請將人工瀏覽與試跑錯開。測試結帳只用合成資料。

## 發布

1. 等 H304 確認 IdP。Google 須為受公司管理的 Google Workspace（`google-apps`），模式 `google`，Access 須認可 MFA。經 H304 授權採用驗證碼時，先確認外部轉寄、外部成員或共用信箱皆無法藉此登入，再填 `email_pin`、`email_pin_approved=true` 和 One-time PIN ID。兩種模式都只允許 `@corvoai.io` 的 24 小時工作階段。各受保護 hostname 有獨立 Access application，Tunnel 也會檢查該 app 專屬的 JWT audience。`public_browsing=true` 時，報告站與案例目錄供匿名瀏覽，員工操作移至 `bench-demo-control.corvoai.io`。
2. 準備 Cloudflare token，帳戶權限為 Cloudflare Tunnel Edit、Access Apps and Policies Edit、Access Identity Providers Read、Access Organizations Read。Zone 權限為 DNS Edit、Zone Read、SSL and Certificates Read，範圍只限 corvoai.io。帳戶層級權限涵蓋整個帳戶。Token 使用 24 小時效期並限部署工作站的出口 IP，發布、維護或回收完成後在 Cloudflare 撤銷並記錄時間。從權限為 0600 的檔案載入，保持 shell trace 關閉。驗證並抄錄查詢回傳的非秘密欄位到工作目錄外的 `public.tfvars.json`。

   ```bash
   source scripts/gcp.env.sh
   export CLOUDFLARE_API_TOKEN="$(<"$SRE_BENCH_CACHE/cloudflare-token")"
   scripts/public-cloudflare.py discover
   ```

   檔案須包含 `account_id`、`zone_id`、`access_team`、`access_idp_id`、`access_idp_mode`、`access_key_ips`、`kubeconfig`、`kube_context` 和絕對路徑 `cases_dir`。`access_idp_id` 填入所選 IdP 的 ID。`hostnames` 可覆寫上表五個名稱。Cloudflare 簽章服務 IPv4 位址變動時，重新執行 discover 並先更新 egress 政策。
3. 產生靜態快照並檢查同名 DNS、重疊 Access app 與 TLS。建置預設讀取 repo 中的試跑快照與機制目錄。指定本機 `suite.json` 才會加入正式候選與健康對照的展示欄位。原始題庫保留在部署工作站，站點只掛載靜態產物。試跑資料更新方式見[報告建置](report-site.md)。

   ```bash
   config="$SRE_BENCH_CACHE/public.tfvars.json"
   scripts/public-cases.py "$(jq -er .cases_dir "$config")" \
     --holdout "$SRE_BENCH_CACHE/sre-bench-holdout/suite.json"
   scripts/public-cloudflare.py preflight --inputs "$config"
   terraform -chdir=infra/public init -backend-config="bucket=$state_bucket" -backend-config=prefix=k656/public
   terraform -chdir=infra/public plan -var-file="$config" -out="$SRE_BENCH_CACHE/public-core.tfplan"
   terraform -chdir=infra/public apply "$SRE_BENCH_CACHE/public-core.tfplan"
   ```

   若網站已有公開結果，依[結果發布流程](report-site.md#正式結果)把現行核准快照一起建置，並保留整份輸出供回復。

   兩個開關預設關閉。第一階段只建立專用 namespace、Access 和 Tunnel 設定。檢視 plan，確認沒有 DNS 或非 K656 資源變更。後端沿用 K656 版本化 bucket，prefix 專屬公開入口。
4. 寫入 Kubernetes Secret，再開啟 connector。它和代理只排到 `sre-bench-obs`，合計 CPU request 150m、記憶體 request 192Mi。先檢查節點剩餘容量，並和 harness 約定可做驗收的時段。Token 經 stdin 寫入 `sre-bench-public/cloudflared-token`，Terraform 只引用 Secret 名稱。輪替時在 Cloudflare 對這條 tunnel 更新 token，重跑 install-token，並重啟 cloudflared Deployment 確認新 token 接通。

   ```bash
   scripts/public-cloudflare.py install-token --inputs "$config" \
     --tunnel-id "$(terraform -chdir=infra/public output -raw tunnel_id)"
   terraform -chdir=infra/public plan -var-file="$config" -var=deploy_connector=true -out="$SRE_BENCH_CACHE/public-connector.tfplan"
   terraform -chdir=infra/public apply "$SRE_BENCH_CACHE/public-connector.tfplan"
   kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-public rollout status deploy/cloudflared
   kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-public rollout status deploy/public-proxy
   ```

   Connector 只出站到 Cloudflare Tunnel TCP 7844、Access 簽章服務 TCP 443、指定內部 Service 和叢集 DNS。代理的 egress 限定兩條 lane 的 frontend-proxy、SigNoz、Prometheus 和叢集 DNS。
5. 啟用觀測入口前，取得 owner 指定的管理員信箱。從工作站透過私有 Kubernetes port-forward 初始化，腳本將隨機密碼寫進 `sre-bench-observability/sre-bench-signoz-admin`，只輸出非秘密的組織 UUID。將 UUID 存入 `config` 的 `signoz_org_id`。啟用觀測路由時 Terraform 會再次驗證此私有管理員。若 SigNoz 已初始化卻缺少本 Secret，請由 owner 從私有介面恢復帳號，再協調同名 Secret。

   ```bash
   scripts/public-signoz.py bootstrap --email "$SIGNOZ_ADMIN_EMAIL" \
     --context "$SRE_BENCH_CONTEXT" --kubeconfig "$(jq -er .kubeconfig "$config")"
   kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-observability \
     port-forward --address=127.0.0.1 service/signoz 18080:8080
   ```

   部署後，管理員在有 GKE 讀取授權的私有工作站執行下列指令。Linux Wayland 使用 `wl-copy`，macOS 把最後一行換成 `pbcopy`。關閉剪貼簿歷史與同步，貼到公司核准的密碼管理器後清除剪貼簿。

   ```bash
   source scripts/gcp.env.sh
   set -o pipefail
   kubectl --context "$SRE_BENCH_CONTEXT" -n sre-bench-observability \
     get secret sre-bench-signoz-admin -o jsonpath='{.data.password}' |
     base64 -d |
     wl-copy --paste-once
   ```

   管理員在 `http://127.0.0.1:18080` 登入。若需交接，由既有管理員使用核准的密碼管理器分享。從私有介面邀請個別 `@corvoai.io` Viewer，使用者完成邀請後可登入查詢頁。密碼輪替時同步更新私有 SigNoz 帳號和 Secret，然後執行 `public-signoz.py check` 驗證。
6. 重新檢查 DNS、TLS 與所有 Access app，只以 Terraform state 裡的 ID 和對應網址辨識本站的 app。若先發布兩個商店與 cases 共三個網址，使用 `expose_observability=false`。發布觀測入口則用 `true`。

   ```bash
   apps="$SRE_BENCH_CACHE/public-access-app-ids.json"
   terraform -chdir=infra/public output -json access_app_ids > "$apps"
   scripts/public-cloudflare.py check-dns --inputs "$config" --owned-apps "$apps"
   terraform -chdir=infra/public plan -var-file="$config" -var=deploy_connector=true \
     -var=publish_dns=true -var=expose_observability=true -out="$SRE_BENCH_CACHE/public-dns.tfplan"
   terraform -chdir=infra/public apply "$SRE_BENCH_CACHE/public-dns.tfplan"
   unset CLOUDFLARE_API_TOKEN
   ```

   在已建立核心資源但尚未發布時可用同一份 ID 重跑 preflight。若三個其他網址已發布，重開觀測網址時以 `check-dns --observability-only` 加上 `--owned-apps`。套用後在 Cloudflare 撤銷此 token。

## 驗收

- 用無 cookie 的 HTTPS GET 檢查受 Access 保護的入口，包括員工操作、商店、Prometheus 與 SigNoz。應回 302 到核准的 Access team。`public_browsing=true` 時，報告站及案例目錄改按下節驗收。
- 由 `@corvoai.io` 登入，在兩個商店分別確認目錄與購物車，並在 harness 核准時段用合成資料驗證結帳。用受邀 Viewer 查看近期 lane traces 並查詢一個 trace ID。確認公開入口拒絕任意 ClickHouse SQL、SigNoz 註冊、邀請、API key 和資料保留設定。Google 模式要實測 Workspace MFA。Prometheus 執行首頁預填查詢，確認兩條 lane 各有時序資料。Cases 驗證首頁、題目篩選與搜尋、正式候選分頁和逐輪紀錄。再用非公司帳號確認拒絕，並在已登入的瀏覽器確認兩個商店的管理路徑、Prometheus 寫入和 reload、cases 的 `/suite.json`、`/sre-bench-holdout`、`/catalog/` 與 `/.git/config` 都無法存取。
- 記錄狀態碼和結果即可。請勿記錄登入 redirect 的完整查詢字串、cookie 或任何 token。

## 正式結果驗收窗口

等 harness 完成盲評與去敏、orch 確認發布後，安排 15 分鐘驗收。控制台映像更新前先確認 demo 已閒置。請一位能收取 `@corvoai.io` PIN 的員工協助操作，另用沒有登入狀態的瀏覽器並行確認公開頁面。

| 測項 | 預期 |
| --- | --- |
| 匿名開啟 [報告首頁](https://bench-cases.corvoai.io/)、[逐輪紀錄](https://bench-cases.corvoai.io/pilot-report.html)與[控制台案例目錄](https://bench-demo.corvoai.io/) | 200，可瀏覽題目與報告 |
| 從兩站首頁開[報告站正式結果](https://bench-cases.corvoai.io/formal-results)及[控制台正式結果](https://bench-demo.corvoai.io/formal-results) | 匿名 200，兩頁的發布時間與內容一致，逐輪的告警至診斷耗時、token 與費用一致，RCA 可展開，PR 連結有效，CSS 載入成功 |
| 在控制台公開首頁查看「正式結果」區 | 逐輪內容與報告站正式結果一致，缺測顯示「未知」，實測的零保留 |
| 匿名讀取兩站的 `/formal-results.html`、`/formal-results.json` 與 `/formal-results/raw` | 404 |
| 對兩個公開網域匿名 POST `/api/run/inject`、`/api/run/restore`、`/api/operate` 與 `/formal-results` | 403，沒有 lane 操作 |
| 匿名向[員工操作入口](https://bench-demo-control.corvoai.io/)開頁或 POST 注入／還原 | 302 到既有 Access team |
| 在員工操作入口測 PIN | 非公司信箱被拒，`@corvoai.io` 員工可登入並看到操作介面 |

驗收寫入邊界只送空的匿名測試請求。實際注入或還原另依 demo 的 Lease、預算及 harness 排程程序執行。只記錄狀態碼與驗收結果。

## Holdout 時段

Harness 只在已撤下觀測入口後安排 holdout。以現有 `config`、`deploy_connector=true`、`publish_dns=true` 套用 `expose_observability=false`，確認兩筆 DNS 記錄與兩條 tunnel 路由皆已移除，再交給 harness。清理結束後依發布步驟重開並驗收。

## 回收

1. 上述 Terraform 根目錄用相同 `config`，計畫及套用 `deploy_connector=true`、`publish_dns=false`，暫時沿用當前的 `expose_observability` 值。確認計畫只移除本入口的 DNS 記錄，待記錄失效。
2. 用同一份 `config` 計畫並套用 `deploy_connector=false`、`publish_dns=false`、`expose_observability=false`。確認 cloudflared Pod 已結束，Cloudflare 顯示 tunnel 無連線。
3. 執行 `terraform -chdir=infra/public plan -destroy -var-file="$config" -out="$SRE_BENCH_CACHE/public-destroy.tfplan"`。審閱並套用計畫，回收專用 Access apps、policy、Tunnel、namespace（含 connector Secret）及 NetworkPolicy。確認 state 為空、unset 並撤銷 token。整個 benchmark 的 teardown 會檢查公開 state 與 namespace 已清理，觀測 namespace 的管理員 Secret 隨 benchmark 叢集清除。Access IdP、Cloudflare zone、憑證及其他應用由原本負責人管理。
