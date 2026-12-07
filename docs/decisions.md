# 基礎建設決策

## S01 私有 GKE 與費用

- 專案為 `corvo-qa`，區域為 `asia-east1`，GKE Standard 控制平面位於 `asia-east1-b`。試跑採單區，以降低成本並保留 Kubernetes 網路與儲存控制。
- 基礎網路、叢集和 lane 由可重跑的 gcloud、kubectl 和 Helm 腳本管理，以雲端標記核對所有權。Pilot 增量由 Terraform 管理，state 遷至獨立、版本化的 K656 bucket `corvo-qa-sre-bench-k656-tfstate`。CA 備份在 Secret Manager `sre-bench-k656-ca`，換機時比對憑證恢復信任根。新生 CA 使用 DNS name constraints，現行 pilot 保留原 CA 以維持已散布的信任。
- 試跑原從一台 `n2-standard-4` 起步，依 Pod requests 自動擴至兩台。O1 維護把 `default-pool` 固定為兩台，另開單節點觀測池。區域 E2 CPU 配額僅 8，N2 配額 32，能容納三台與升級替換。試跑結束可刪除付費叢集。
- 節點使用專用 VPC、無公網 IP、Cloud NAT 與專用服務帳號。管理面停用 IP endpoint，以 Google 的 DNS 端點供維運。端點允許從網際網路連線，存取仍要求 IAM 與 Kubernetes RBAC。K656 採用這項取捨，以現有操作路徑接入 pilot，未變更 VPC Service Controls。應用入口使用區域內部 L7 Gateway。
- GCP 支援標籤的資源設定 `sre-bench=true` 及 `sre-bench-card=k656`。VPC、子網、路由器、服務帳號與自訂角色用 description 記錄所有權。Cloud NAT 以專用 router 和唯一的節點子網核對。回收時讓 Gateway controller 先回收兩個 Gateway 的代管資源並等待 forwarding rules 消失，趁叢集在線完成 Terraform destroy，再刪叢集、專用網路和這次建立的 IAM。帳務確認後手動刪 K656 預算及其 Pub/Sub 資源。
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

### 共享專案與 pilot 範圍

- 依 H301 A 在共享的 `corvo-qa` 試跑。Cloud Build 和 Compute API 首次啟用各自附帶平台資源，依稽核來源核對後清理，見下列紀錄。專用身分的最小權限按上表逐筆管理。
- Cloud Build、私有 HTTPS、R06 CPU 及唯讀 SQL 提供 harness pilot 的接線，依 K656 只開一張 infra PR 的要求納入原分支。S01–S03 的網路、lane 與遙測仍可獨立部署。
- 2026-12-04 23:04:13 UTC，Cloud Build 啟用後由 Google system 帳號將 `roles/cloudbuild.builds.builder` 加到 `410096353860@cloudbuild.gserviceaccount.com`。採審查 M1(a)，只移除這筆本次新增的專案綁定。Terraform apply 與 teardown 都會核對並處理該副作用。由 `sre-bench-build/submit` 實測，指定專用帳號的建置 `7d6586a8-336c-4b0e-a5fb-e82fb64a1037` 成功。省略身分、明確指定 legacy、指定預設 Compute 帳號或 GKE 節點帳號的送件均被拒絕。
- Compute API 於 2026-12-04 19:47:30 UTC 啟用，`default` VPC 在 19:47:39 建立，`default-allow-icmp`、`default-allow-internal`、`default-allow-rdp`、`default-allow-ssh` 在 19:48:08 建立。刪除前確認沒有 VM、forwarding rule、router 或 peering，刪除後重新列舉確認 VPC 與四條規則皆消失。`provision.sh prepare` 對同批啟用的空白預設網路做相同檢查，要求建立時間與原廠規則一致。
- 預算沿用四段門檻，Billing 自動在 K656 topic 給 `billing-budget-alert@system.gserviceaccount.com` `roles/pubsub.publisher`。Harness 從專用 pull subscription 消費通知，70% 重估並在 85% 停止啟動新工作。帳期為曆月，通知與標籤篩選都要和實際費用交叉核對。

## S02 雙 lane 與訂單基線

- 使用 Kubernetes namespace 分隔兩份 OpenTelemetry Demo 3.1.0，Helm chart 0.42.8 固定 SHA-256，執行映像鎖 OCI digest。各 lane 的 PostgreSQL、Kafka 與付款記錄各用專屬磁碟。Valkey 保存可重建的購物車狀態。
- 付款 mock 以 trace ID 做冪等鍵，SQLite 保存付款結果。承運 mock 使用合成地址產生報價。Kafka 使用單 broker，Controller 開機時可經本 lane Service 找到自己。端點由 Gateway Host 分流。
- 每個 lane 的 PostgreSQL 管理員和應用密碼分開隨機產生。`sre-bench-lane-db` Secret 提供 `postgres-password`、`app-password` 及 Accounting、Product Catalog 各自的 DSN。部署以 `secretKeyRef` 注入，且同步輪替既有磁碟中的 PostgreSQL 角色密碼。TCP 5432 只開給 Accounting、Product Catalog 和唯讀觀測 Pod。`pg_hba` 限制 Pod 網段的資料庫、登入角色和認證方式，遠端禁止使用管理員帳號。事件與 lifecycle Role 移除直接讀取 Pod 與 Deployment 的權限，lifecycle 改用受控 HTTPS 狀態查詢。
- 2026-12-05，I34 第三輪的 PostgreSQL OOM 造成健康基線逾時。兩條 lane 在維護窗口的工作集為 57／66 MiB，容器 cgroup 峰值為 93.2／100.0 MiB，舊上限為 100 MiB。實測 `shared_buffers` 為 128 MiB，`work_mem` 為每個查詢執行節點 4 MiB，雜湊操作可用 8 MiB，autovacuum 最多三個 worker 各用 64 MiB。把 `astronomy-db` 的記憶體 request 設為 512 MiB、limit 設為 768 MiB，為並行查詢、維護和檔案快取預留空間，沿用 PostgreSQL 參數與 50m CPU request。兩台節點的記憶體排程用量在調整前為 52%／47%，足以容納兩個 request 的增量。
- Lane、edge 和觀測 namespace 強制 Pod Security `baseline`。Build 和 HTTPS namespace 強制 `restricted`。
- 固定 Locust 種子 656，各 lane 五個使用者每秒各約四個任務。任務權重為瀏覽、購物車、checkout 各 70／20／10，checkout 另有一次寫入購物車，因此 HTTP 請求速率略高於任務速率。訂單 ID 與 trace ID 用於對帳，付款 mock 只取得冪等鍵和合成收據 ID。
- 健康門檻為 checkout 成功率至少 99%、成功 checkout p95 不超過 750 ms、入帳 p95 不超過 30 秒，並要求成功訂單、明細和承運記錄齊全及恰好一次付款。入帳時間自該筆 checkout 開始計。

## S03 觀測收集與告警

- 2026-12-05，O1 複審量到 lane 節點 CPU 99–100%，同節點 ClickHouse 約用 2.3 核，原 request 350m 且未設上限。保留 `default-pool` 給兩條 lane，新增同區、同可用區的一台 `n2-standard-4` 專用池 `sre-bench-obs`，以 `sre-bench-role=observability:NoSchedule` 與必要的 node affinity 分流。中央 Collector、SigNoz、ClickHouse、Keeper、Prometheus、Loki、Tempo、告警與 CPU 觀測服務使用觀測池。lane 應用、lane Collector 與基線 Jobs 固定使用 lane 池。
- 新池沿用現有控制平面、同區資料卷與網路。2026-12-05 查價，台灣區 `n2-standard-4` 按需 USD 0.224904／小時，另加 30 GiB 標準開機磁碟，合計約增加 USD 5.45／日。兩台 lane 節點加一台觀測節點的 pilot 日估從 USD 17.30–20.48 升至 USD 22.75–25.93。14 天上緣約 USD 363。負責人於 2026-12-05 確認保留 14 天計畫、維持 USD 350 停排門檻並接受提早停排。花費上限由負責人在試跑後決定。Harness 維持既有預算通知及 85% 停止啟動新工作的程序。[Compute Engine 定價](https://cloud.google.com/products/compute/pricing/general-purpose) · [Persistent Disk 定價](https://cloud.google.com/compute/disks-image-pricing)
- 首次隔離時有約 22 秒 Prometheus exporter 丟棄資料，ClickHouse 重啟期間 SigNoz 寫入曾失敗。調整 lane 排程也會重啟原有工作負載。此類維護需安排兩條 lane 都停排，並保留既有 PVC。後續延遲比較使用完成節點與 ClickHouse 調整後的新 600 秒基線。[調整後基線](baseline.md#clickhouse-資源調整後的基線)
- 首次隔離負載結束後，GKE autoscaler 以 CPU requests 計算 `zxsk` 約 26% 使用率，開始排空節點，驅逐 18 個 lane Pod 並重掛資料卷。將 lane 池最小及最大節點數皆設為 2 後，縮減在 GKE 回報 `min size reached` 時停止，兩台節點均恢復排程。此調整維持上列兩台 lane 節點的日估。舊設定若在整日閒置時維持一台，保留第二台節點與 30 GiB 標準開機磁碟約再增加 USD 5.45／日。
- 初次隔離保留 2.5 核 CPU 上限，ClickHouse 的 CFS 週期仍有 58–64% 被節流，重啟後 SigNoz 寫入也曾到達 3.60 GiB 的伺服器記憶體門檻。維持 2 核 CPU request，移除 CPU limit，使 ClickHouse 能使用專用節點未占用的 CPU。首次部署將容器上限設為 6 GiB、伺服器上限設為 5 GiB，雙 lane 負載仍有 `Code: 241`，ClickHouse cgroup 記憶體峰值達 5.24 GiB。將記憶體 request 提高為 6 GiB、容器上限提高為 10 GiB、`max_server_memory_usage` 設為 8 GiB，為伺服器追蹤範圍外的用量留 2 GiB。調整前觀測池的記憶體 requests 為 6,438 MiB，調整後約 9,510 MiB，節點可分配約 13,273 MiB，維持原有節點規格和數量。觀測節點 CPU requests 為 3,649m／3,920m（93%）。新增觀測服務或調高既有 CPU request 前，先檢查節點可分配量並重新估算容量。
- Lane Collector 只對應本 lane 的中央 OTLP 接收器。同一筆資料在中央經 lane 標記與去識別後送往兩套後端，健康探針保留完整樣本。查詢埠限觀測 namespace，出站限 namespace 內、叢集 DNS、指定 Pod 連 API 的 TCP 443，以及 CPU 服務連專用節點網段 TCP 10250。
- SigNoz 使用固定 Helm chart 1.0.1，保留 chart 的 ClickHouse migrator。Collector 採固定設定，部署時由 post-renderer 移除 OpAMP 參數，避免初始管理設定讓 OTLP 接收器停在空管線。SigNoz stats reporter 和 PostHog 均關閉。 [SigNoz Collector 靜態模式](https://github.com/SigNoz/signoz-otel-collector#standalone-mode)
- Prometheus 警報使用五分鐘統計窗、最低有效樣本數及兩分鐘持續時間。Alertmanager 將事件送進內部記錄接收器，保留收到時間及原始 webhook 欄位供驗證。

### Lane 運算隔離

- Opus #8 B1 採兩個固定大小的單節點 lane 池。每個池使用一台 `n2-standard-4`，節點在同一可用區以沿用 PVC。Pool template 設定受 NodeRestriction 保護的 label 和 lane taint。工作負載渲染和 admission 都使用相同條件，涵蓋 harness 的工作負載與探針。Admission 要求 `default-scheduler`，叢集維持 `BALANCED` 排程設定。
- 共用 kube-dns、metrics-server、konnectivity 等系統副本使用一台 untainted `e2-standard-2` 的 `sre-bench-system`，避開 lane 的 CPU 或網路故障注入。node-local-dns 及其他必要的 DaemonSet 仍依節點執行。系統池本身、控制平面和可用區仍是共用依賴。注入 CPU 或 DNS 故障時監看另一條 lane 的 DNS 與健康。
- 2026-12-05 查價，台灣區 `e2-standard-2` 按需 USD 0.07759188／小時，含 30 GiB 標準開機磁碟約新增 USD 1.91／日。完成遷移後 pilot 估 USD 24.66–27.84／日，14 天上緣約 USD 390。既有叢集遷移時維持舊兩台節點至 lane 和共用服務搬遷完成，重疊期間約再加 USD 0.45／小時。維持 14 天計畫、USD 350 停排門檻及提早停排的決定。[Compute Engine 台灣區定價](https://cloud.google.com/products/compute/pricing/general-purpose) · [Persistent Disk 定價](https://cloud.google.com/compute/disks-image-pricing)
- 叢集維持 REGULAR release channel，每日台北時間 02:00–06:00 維護。用實際試跑和正式跑時程建立 `sre-bench-k656-pilot` 與 `sre-bench-k656-official` 維護排除，範圍為 `no_minor_or_node_upgrades`。自動修復仍啟用。單台節點替換時該 lane 可能暫停，GKE 新節點會繼承設定並接回工作負載。遇到節點替換或共享服務中斷，停止受影響 lane、判定重疊結果無效，通過新的健康基線才恢復排程。遷移與恢復步驟見 [Lane 節點隔離](contracts.md#lane-節點隔離)。
- Teardown 維持維護政策至 Gateway 與 Terraform 資源清理完成，刪除 K656 叢集時一併移除專用節點池、admission policies、維護時段和兩個具名排除。
- H311 申請全區 CPU 額度由 12 核增至 22 核，Google 仍核給 12 核。備案讓共用系統服務與觀測堆疊使用同一個四核池，兩條 lane 仍各有專用四核池。這會讓 DNS 與觀測共享 CPU 和節點故障域。按現有三台四核節點的估價，試跑每天 USD 22.75–25.93，省去原方案的系統池 USD 1.91／日，14 天上緣約 USD 363。維持 14 天計畫與 USD 350 停排門檻。實際容量檢查、中斷和回退條件見 [12 核替代遷移](contracts.md#全區-cpu-配額維持-12-核時的替代遷移)。

## K656 結案保留期限

- Teardown 後保留版本化 GCS state、Secret Manager CA 備份、預算與 Pub/Sub，供復原及結清帳務。結案負責人在最後一筆 K656 費用核對完成時記錄結案日期，並在該日起 30 個曆日內手動清理。
- 清理前確認沒有活躍 lane、待處理帳務或復原需求。先移除 K656 的 Billing 預算 `SRE Bench K656 (corvo-qa)`，再刪除 `sre-bench-k656-budget-guard` subscription 和 `sre-bench-k656-budget` topic，最後刪除 `sre-bench-k656-ca` 及 `gs://corvo-qa-sre-bench-k656-tfstate` 的所有物件版本和 bucket。同步刪除維運快取中的 K656 CA 私鑰與舊 state 封存檔。GCS soft delete 依 bucket 政策在刪除後另保留 7 天。
- State 不存密碼或私鑰，保留期間仍適用專案 Viewer 繼承的 bucket 讀取權。結案紀錄只保存必要的費用、測試結果與資源清理時間。

## K656 公開入口

- H303 選用 corvoai.io 的單層 `bench-*` 子網域及既有 Universal SSL。只管理五個新增的 proxied CNAME。H304 確認後以一個 Access IdP 限定公司信箱，24 小時工作階段。Cloudflared 用各應用專屬 audience 再驗證 JWT。
- 公開入口在獨立 Terraform state 和 `sre-bench-public` namespace。Connector 與代理排到觀測池，DNS 最後發布、最先撤回。Tunnel token 直接進 Kubernetes Secret。公開材料來自經雜湊驗證的兩個公開來源，Prometheus 經唯讀代理，商店管理路徑保持私有。
- 人工商店操作會進入所在 lane 的真實遙測。驗收結帳與人工使用須和 harness 試跑錯開。

### K656 公開觀測入口

- 公開 SigNoz 採專用的固定 trace 查詢頁，私有 SigNoz 提供管理與 Viewer 邀請。發布前由營運者以保存於 K656 Secret 的隨機管理員密碼驗證組織與 root 帳號，使用者只在私有介面完成邀請。
- H304 須確認受管理的 Google Workspace 和 MFA，或核准公司信箱驗證碼並確認共用與外部轉寄信箱均不會取得 Access。Cloudflare 的 Tunnel 和 Access 編輯權限涵蓋帳戶，用短效期和工作站出口 IP 限制，每次操作後撤銷並補記時間。
- 審查現場觀測池 CPU request 3649m／3920m，加上代理和 connector 150m 後預估 3799m（96.9%），餘 121m。發布後補記實測依據及兩個 Pod 的排程狀態。
- Holdout 開始前移除 SigNoz 與 Prometheus 的 DNS 和 tunnel 路由。兩條 lane 完成清理後再驗收重開。完整回收需先停公開 DNS 和 connector，再銷毀公開入口 Terraform。

## K656 Harness 實作取捨

- 首批 16 種試跑候選為 C01、C04、R06、R10、N11、N12、D16、D17、T21、T22、V24、V28、K30、K31、I34、I35。每類兩種，兼顧同步結帳、非同步入帳、版本相容性與可在診斷時限內重現的週期故障。
- 公開目錄定義可測機制、允許的控制項與參數範圍。正式案例選中的組合、種子和評分資料須留在私人 holdout，測試代理只接收不透明案號及診斷證據。
- 注入器以 CAS 更新 lane 已存在且有擁有標籤的 ConfigMap。它提交宣告式 profile，lane 控制器負責消化 profile 和補償實際變更。獨立 verifier 根據服務探針與觀測窗口驗證機制及業務後果。間歇性故障須看到至少兩次發作，中間含一個已測且達標的窗口。
- 本地測試使用記憶體儲存及獨立合成觀測窗口，覆蓋目錄各列的介面、作用域、注入冪等及回復條件。真實驗收須有 profile 消費端、實際負載、觀測發布端及映像來源。
- T21 保留 5、10、20 秒的資料鎖強度。60 秒設定由連續三筆 20 秒的列鎖交易組成。首輪注入後約 36 秒，PostgreSQL 記錄入帳觸發器中的 SQL 被取消，該輪有一筆成功 Checkout 查無入帳紀錄。分段持鎖降低單筆入帳等待達到 30 秒命令逾時的風險。獨立 verifier 讀取實際阻塞與入帳紀錄。
- I35 的配送報價代理以單一上游結算席位重現集中過期的排隊。單筆結算的最短服務時間設為 35 ms。本機並行重播時，四筆分散過期的 p95 約 140 ms，十六筆集中過期的 p95 約 559 ms。
- 真實 lane 的正式流量先取得連續 75 秒健康暖機窗，再開十分鐘基線，基線最多等候 20 分鐘。R10、I35 還原時確認代理的掛載檔已讀到空設定，R06 確認 Catalog rollout 完成。取得兩個連續的 15 秒健康觀測窗後，再開始計算五分鐘恢復窗。恢復窗最多等候 12 分鐘，並核對從注入到還原生效期間的所有成功訂單。
- I34 首輪的兩個背景 gzip worker 在沒有 CPU 上限的 Catalog 上測得壓縮爭用，Checkout 未同窗超標。新版 Catalog 的 gRPC 查詢與維護壓縮共用兩個工作槽，並以相同映像驗證無壓縮時的正常流量。注入沿用每 40 秒最多執行 3 秒的實際 gzip 工作。獨立觀測仍要求至少兩次分開的同窗壓縮訊號及 Checkout SLO breach。
- 觀測 bridge 按當窗合成 trace ID 用 SQLite 唯讀索引查詢付款收據。真實 lane 舊版每窗掃描整份付款歷史，兩條 lane 都曾出現付款 fixture OOM。觀測發布與探測流量各自排程，期限屆滿仍缺收據的時窗保留付款量測缺口。
- S05 使用 Kubernetes Lease 作為外層互斥，並保留單機 SQLite 台帳和每 lane 檔案鎖。未清理完成的試驗保留租約，完成操作員補償及健康重驗才放行。共同軌保存快照與原始觸發，以獨立 session 重跑。
- Gateway 以 input 等價 token、output token 及美金百萬分位記帳，開跑前預留 API 費用與 GCP 後續費用。雲端估值過期或上游用量無法確認會停發。Anthropic token 計數屬估值，因此預留安全餘量，回執超過預留會停止發放。
- 正式 rubric 的證據條件由評分端與同 lane、同時窗且 agent 曾取得的快照列比對。盲審抽樣按產品、軌別和類別分層，匯出移除產品欄位。
- R06 的 lane executor 直接調整 Catalog CPU limit，保存原值並用 UID 與 resourceVersion 驗證變更。`browse-peak` 可提高瀏覽流量，`checkout-peak` 平均每秒六次 Checkout，將同批的三次請求平滑安排在同一個半秒內。第一輪真實試跑已觀察到 CPU 限流並完成還原，Checkout 維持在 SLO 內。
- R06 的兩條 lane 都保留 Catalog 的 50m CPU request。150m Checkout 尖峰的三輪皆觀測到內核限流，也通過原定十分鐘基線。限流和 Checkout 超標未在同一觀測窗出現。補驗採用 60m CPU cap 與既有的每秒 40 次請求瀏覽尖峰，沿用同一個 Checkout SLO、基線和恢復要求。Executor 會拒絕低於或等於 lane request 的 cap。
- N11 首輪的 500 ms 設定已觸發付款 hop 延遲，驗證期間的 Checkout p95 仍在 750 ms 以內。目錄與付款代理增加 700 ms 設定作為補驗，保留原有強度及同窗驗收條件。新代理依固定 digest 重新通過正常流量基線後才套用此設定。
- C04 與 N11 的首輪在恢復後遇到唯讀入帳查詢錯誤。`accounting.shipping` 的主鍵是配送追蹤 ID。查詢計畫顯示舊版按 Checkout 訂單各跑一次配送全表掃描。改以同一批訂單彙總配送筆數，只掃描一次配送表。入帳時間、配送與商品筆數仍逐筆核對，觀測身分和五秒 SQL 逾時保留。
- K31 的六筆 Checkout 突發在無故障時已塞住兩槽及四槽的配送連線池，兩次暖機皆觀察到 pool wait。後續使用 `checkout-retry-burst`，每半秒送三筆 Checkout，讓四槽池有空間承接上一批的請求。注入期間實際 Quote 503 在 450 ms 後回應，以觀察重試是否跨突發占用槽位。Quote 錯誤比例、Shipping 重試策略、連線槽等待訊號及 Checkout SLO 沿用原判定，三個階段統一使用同一流量和 digest。
- ClickHouse 維護後的 K31 首輪有 15 個完整注入窗確認 Quote 503、Shipping 重試及 Checkout／Shipping SLO breach，未觀察到 Checkout 配送連線池等待。下一次補驗準備將目標 Quote 的 503 延遲至 650 ms。同一請求的兩次嘗試預計跨越兩個 500 ms 的流量間隔，讓下一批請求有機會等候已被占用的配送槽。無故障流量仍走原代理路徑，恢復、資格判定與 SLO 門檻沿用原設定。此校準須在真實 lane 通過基線與完整驗收。
- V28 第二輪在無故障基線出現兩次 Checkout 到 Shipping 的 HTTP EOF，相隔約 600.5 秒。當時 Shipping Service 指向 harness 的 TCP 代理，代理在連線存活 600 秒後強制結束轉送。現由任何方向的資料刷新同一個 600 秒閒置計時，連線數上限與故障設定沿用原值。基線仍要求 600 秒連續達標。
### Demo 與正式排程共用 Lane Lease

- 每條 lane 預建具名 `Lease/sre-bench-run-lock`。正式端與 demo worker pin 同一份 harness `lease-v1` helper，兩端以 UID、holder、transition 與條件更新互斥。由原持有者完成還原、健康檢查與清理才釋放。過期保留 holder，維護確認原程序退出與未完成請求收斂後，才能用同一 run 接手還原。
- 正式排程沿用本機 SQLite、排程鎖及預算。Kubernetes 管理 demo worker，該 worker 只讀正式排程發布的預算判定，並以 5 GiB 獨占 PVC 保存自己的復原紀錄。觀測池增加 50m CPU 和 96Mi 記憶體 request，沿用既有節點。每 lane 的獨立 harness observer 繼續是 evidence ConfigMap 的唯一 writer。
- 遷移在同一個停排窗口切換兩端。案例瀏覽可先常駐，個別 API 操作頁和完整 SigNoz 依窗口開啟。雙 lane 的 600 秒基線、兩端競爭以及 R06 還原驗證通過後再恢復排程。[切換與復原程序](demo.md#切換到共用-lane-lease)
### P01–P04 觀測憑證

原生 SigNoz Viewer 可向與 Collector 共用的可寫 ClickHouse 帳號送 SQL。P01–P04 使用獨立的私有 HTTPS 查詢入口。應用層只接受 lane、時間窗及查詢篩選參數；資料庫層以獨立密碼、固定唯讀設定和四張表的 SELECT grants 保護判分資料。入口使用既有觀測池與 ClickHouse，沒有新增 node pool、LoadBalancer 或公開 DNS。每個請求的時間窗和同時查詢數都有上限，以維持觀測寫入和 lane 基線的可比較性。部署及輪替見 [觀測維護](observability.md#p01p04-產品唯讀查詢)。

Gateway namespace 保存 DB 密碼與 TLS 簽發 CA。叢集內 runner 在獨立 namespace，只取得產品 API key 和公開信任憑證。TLS 每日檢查並提前續發，使用同一 CA 讓 runner 沿用既有信任設定。
