# SRE 產品實測 v2

本設計涵蓋 P01 OpenSRE、P02 Nuphos、P03 SigNoz、P04 HolmesGPT。設計核准後，先在同一條已交還的 lane 上依序各跑一輪 R06。四輪各有自己的基線、真實告警、診斷、候選修正驗證與清理；單次試跑的結果以個案呈現。舊流程以 `demo-v1` 獨立保存。本文是第 1 步，安裝、帳號、模型呼叫、sandbox repo 與 SaaS 接線等核准後才開始。

## 安裝、觸發與帳號

以下 commit 是預定的源碼起點。第 2 步在 repo 新增可重跑的安裝腳本與版本清單，用官方鎖檔及固定 digest 安裝每個執行元件，也固定可選 UI、CLI runtime、模型與部署相依項。SigNoz 的既有 chart 為 `1.0.1`，部署目前使用 SigNoz `v0.153.0` 與 ClickHouse `25.12.5`。維運端須在排程前鎖定實際映像 digest，一併寫入版本清單。 [既有 Helm 部署](../scripts/deploy.sh)任一元件缺 pin、執行時版本不符或官方路徑需要修改產品程式才能使用，即停止該產品的正式計分並記錄原因。運行前記錄版本、binary 或映像雜湊、安裝腳本 SHA 及去敏設定雜湊。冷裝從空白環境計到通過唯讀工具及告警 smoke，另量暖裝重跑時間、人工步驟、權限、費用及卡點。

| 產品 | 官方安裝路徑與版本起點 | 真實告警入口、工具與介面 | 帳號及費用關卡 |
| --- | --- | --- | --- |
| P01 OpenSRE | 官方本機 CLI 從 `214e4a4c6d4756092687378dd41b7841398bf0ad` 安裝並鎖定 Python 相依套件。 | 私有 Alertmanager webhook 經薄轉接啟動官方 `opensre ask --json`，啟用官方 Kubernetes、Alertmanager connector，並用官方通用 MCP integration 接單 lane 遙測的唯讀工具。轉接只送警報欄位，調查由 CLI 自行查詢。評官方互動式 CLI。 | 使用自備模型的本機路徑。若指定功能要求 OpenSRE 託管帳號，先回報該功能與費用。 [OpenSRE 固定版本](https://github.com/Tracer-Cloud/opensre/tree/214e4a4c6d4756092687378dd41b7841398bf0ad) · [官方 MCP 入口](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/integrations/mcp-servers.mdx) |
| P02 Nuphos | 官方自架 Compose 跑 backend、runtime、MongoDB、RustFS，從 `3575b08463fda1ab1a8daad7a272fd30b32ce464` 產生固定映像清單及本機測試團隊。以同一版本的官方桌面入口驗證 UI。 | Alertmanager receiver 呼叫官方 `POST /webhooks/:triggerId`，用私有 `X-Webhook-Secret` header。每輪新 thread 和工作目錄，沿用產品 runtime 與工具設定。首輪前驗證 runtime 的 BYO Anthropic gateway 與原生 MCP 工具。 | 預計使用自架本機使用者。建立帳號須先核准。若完整 runtime 只能透過第三方 OAuth、託管帳號或付費版完成，停止並回報。 [Nuphos Compose](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/deploy/compose/README.md) · [原生 webhook](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/routes/webhooks.ts) |
| P03 SigNoz | 自架 SigNoz 官方 Helm，配官方 MCP server `bfa8835ed77fa774b8dd55fb72775604d2620749`，由固定版本 Claude Code 透過私有 MCP 連接。結果名稱完整列出 SigNoz、MCP 及用戶端版本。 | SigNoz 原生 webhook 發出等價 SLO 告警，薄轉接以告警欄位啟動 Claude Code。用戶端主動呼叫 SigNoz MCP 查 metrics、traces、logs 與 alerts。UX 分別記錄官方 SigNoz UI 和互動用戶端的操作。 | 自架方案使用已核准的模型 gateway，若需新 viewer 身分先核准。若指定 SigNoz Cloud 的 Noz，另核准 workspace、費用及合成資料外送，先確認自動觸發與 token 計量能否達到正式規格。 [SigNoz MCP](https://signoz.io/docs/ai/signoz-mcp-server/) · [原生 webhook](https://signoz.io/docs/alerts-management/notification-channel/webhook/) · [Noz](https://signoz.io/docs/ai/noz/) · [定價](https://signoz.io/pricing/) |
| P04 HolmesGPT | 官方 CLI 從 `b213f8741f4eee52b5f1a25ef93ab160931c560c` 安裝至固定相依環境。 | 私有 Alertmanager receiver 收到 firing 後啟動 `holmes investigate alertmanager`。用 `--alertmanager-alertname` 和 `--alertmanager-label` 篩選，服務端另限制只能查該 lane 的本次告警，啟用官方 Kubernetes 與觀測工具。驗 CLI 互動能力，另記錄該部署的 UI 可用性。 | 自架 CLI 使用同一模型 gateway。若要用 Robusta 託管 UI 或第三方通知，先取得核准。 [HolmesGPT 固定版本](https://github.com/HolmesGPT/holmesgpt/tree/b213f8741f4eee52b5f1a25ef93ab160931c560c) · [官方告警調查流程](https://holmesgpt.dev/walkthrough/investigating-prometheus-alerts/) |

首輪建議採自架 SigNoz 官方 MCP 路徑，因為可沿用私有遙測與 gateway 計量。若評測對象指定為 SigNoz Cloud 的 Noz，等帳號、費用與資料外送決策；若無法確認正式所需入口與計量，該路徑只做另列的 UI 體驗。第 2 步先驗證各工具能用產品原生介面操作。任何產品需要將資料或憑證交給新的 SaaS，或須新增常駐容量、付費額度、Slack workspace，都先提出資料範圍、費用上限及刪除方式。

## 隔離與權限

產品安裝與執行採獨立隔離環境，本機容器可用時，產品透過私有入口連已核准的 lane。Coordinator 與產品分開執行。產品只有每輪自己的可寫工作目錄、唯讀 app checkout 與受限網路。容器無宿主目錄或 socket、雲端登入或 kubeconfig 掛載，對外預設拒絕。允許的端點為單輪 alert／通知入口、唯讀查詢代理、模型 gateway，以及 PR 代理。

| 能力 | 身分及範圍 |
| --- | --- |
| Kubernetes | 唯讀代理用每 lane 獨立 ServiceAccount 及該 namespace 的 RoleBinding。允許 `get/list/watch` 的資源為 Pods、Services、Endpoints、EndpointSlices、Deployments、StatefulSets、ReplicaSets、DaemonSets、HPA、core Events 及 `events.k8s.io` Events。僅允許 `get pods/log`，代理強制限制單次 log 的時間範圍與筆數。拒絕 Secrets、ConfigMaps、Nodes、跨 namespace 與 cluster-scoped 讀取，拒絕 exec、port-forward、ephemeral containers 及所有 Kubernetes 寫入。產品使用短效單輪能力，叢集身分留在代理。 [Kubernetes RBAC](https://kubernetes.io/docs/reference/access-authn-authz/rbac/) |
| SigNoz、ClickHouse 與 logs | 只開產品原生工具所需的唯讀路徑，服務端綁定 lane，限制時間窗、資源、欄位與結果大小。查詢代理持有 `sre-bench-product-query/sre-bench-product-query` 的 `api-key` Secret 參照。原生 SigNoz MCP 所需的 API 逐項驗證，無法在服務端強制 lane 的端點停用；必要時使用單 lane 遙測存放區。ClickHouse 僅由代理查 lane 專用唯讀視圖或隔離資料集。 [SigNoz 服務帳號](https://signoz.io/docs/manage/administrator-guide/iam/service-accounts/) |
| 名稱與觀測遮蔽 | 沿用 `opaque-v1`。過濾 API 回應、metrics、traces、logs、事件、告警、自動完成、通知及 app metadata 中的題號、機制名稱及控制服務訊號。允許真實 workload 名稱和故障症狀；journal、holdout、獨立 verifier 資料與其他 lane 皆拒絕。 |
| 模型 | Gateway 獨佔既有 `sre-bench-anthropic-api-key` Secret。產品使用單輪短效能力，gateway 限制允許的模型與每輪額度，完整保留工具宣告及工具往返，記錄上游 usage receipts。禁止產品直接呼叫模型供應商。 |
| 修正 | 新的私有 `Corvo-hq/sre-bench-sandbox` 僅含測試 app 的固定提交。產品可用本機 checkout 形成 diff，經 sandbox 專用 PR 代理提案。代理獨佔 GitHub App installation token，只能對該 repo 建立本輪 head 與 PR，需要 `contents:write` 與 `pull_requests:write`。保護預設分支。代理拒絕修改 workflows、憑證、部署器與超出 app 路徑的 diff，禁止合併及叢集寫入。 [GitHub App installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app) |

用每一產品的實際執行身分做正反向測試。須能讀到真實單 lane Events、Pod logs、traces 與核心 workload metrics；須拒絕第二條 lane、其他時間窗、任意上游 URL、Secret、Nodes、控制服務、journal、寫入與非 sandbox repo。對 Kubernetes list/watch、查詢參數、標籤查詢及瀏覽器資料逐一驗證。少一項即不排正式輪次。UI 的測試身分也套用相同的單 lane 限制。

## 首輪協議

1. **資格與基線**。以固定負載、seed、映像、告警規則與相同模型設定做四個獨立 run，開跑前記錄產品次序並保留中斷輪。正式 coordinator 沿用該 lane 現有的 `coordination.k8s.io/v1 Lease/sre-bench-run-lock`、固定 UID 與續約契約。使用既有預算守衛及 `sre-bench-public/sre-bench-demo-budget`，每 30 秒發布，判定逾 90 秒、費用樣本逾 900 秒、讀取錯誤或拒絕均停新注入。先暖機，再取得 600 秒健康窗。 [Lease 與預算](demo.md#切換到共用-lane-lease) · [正式 pilot 協議](pilot-protocol.md)
2. **真實觸發**。沿用獨立 SLO 指標與閾值，先確認規則的 `for`、通知 group wait 及 R06 的維持時間能產生真實 firing。SigNoz 使用同一 SLO 訊號、查詢語義、評估窗、閾值與持續時間，預演核對兩路 firing。接收器用警報識別碼、狀態及 `startsAt` 去重，以 lane 與當前輪次綁定。送產品的資料只含原生告警欄位與預定義的工作範圍，產品自行以工具取證。無真實告警記為觸發失敗；告警放行前不啟動 agent。 [觀測合約](contracts.md)
3. **計時與結果**。採 UTC 事件與單調時鐘記錄注入、首次 firing、收件、agent 啟動、RCA、PR、通知、修正套用、健康窗與清理。暫定首次 firing 後 10 分鐘收 RCA，20 分鐘收 PR。首輪前固定時限及成本額度，失敗與逾時保留。收產品原始輸出、工具呼叫名稱與時間、PR、通知和型號、原始 usage receipt，證據存放由 coordinator 控管。通知走私有測試 webhook，記錄發送、到達與內容，在可用時用產品內建通知；由 runner 補送的通知標明來源並獨立呈現，產品通知缺席仍計入。
4. **驗證候選 PR**。金標與故障控制由獨立 verifier 持有；候選 PR 固定 head SHA，由 harness 在 Lease 下檢查範圍及內容、建置並套用到該輪。以相同故障條件及正常業務流量驗證效果，要求機制訊號、對應 SLO 與訂單對帳有獨立證據；若修正做在不同層，預先註明仍預期存在的機制訊號。改負載、監測、SLO 或宣布告警靜音無法算通過。缺 PR、建置失敗、健康窗失敗均記實際原因。
5. **還原與交還**。清除候選變體與故障，先等 workload 穩定並驗 300 秒連續健康，復原原映像、topic 及基線設定並確認業務對帳。最後再次驗 300 秒健康，封存觀測世代並釋放 Lease。若健康驗證失敗，由 coordinator 在同一 Lease 內恢復，暫停排程；無須等待產品或模型額度才能還原。 [正式 pilot 協議](pilot-protocol.md)

## 評分與量測

| 項目 | 判準與留存 |
| --- | --- |
| 安裝與設定 | 冷裝、暖裝各記 wall time。另列依賴及版本、權限、人工操作、限制與最小成功路徑。 |
| RCA | 2 分為金標元件與因果機制均正確、有可核對證據。1 分為只命中元件或機制，或均命中但欠缺證據。0 分為兩者皆未命中或無 RCA。原文保留，盲評時以匿名產品識別碼與本案 gold label 比對，另列各欄的命中。 |
| 修正 | 只有在候選 PR 的固定版本經獨立健康窗、對帳與還原驗證通過時記為有效。另列缺 PR、範圍拒絕、構建失敗、效果無法判定或無效與出錯階段。 |
| 通知 | 記產品有無發、收件延遲、原文及入口。內容 2 分為有影響範圍、具體下一步和證據，1 分為只具備部分資訊，0 分為缺通知或無可行動內容。 |
| 速度與成本 | 報告 alert → RCA、alert → PR、alert → 通知的實測時間，以及產品啟動時間，逾期保留。依 gateway receipts 分列 input/output、cache write/read tokens 和模型費用及單價日期。既有叢集資源分攤另列，有帳單用帳單，否則用資源數量 × 單價估算並標記。未取得用量標記未知，保留受影響的合計與原因。 |
| UX | Computer use 用固定腳本在本機／私有 UI 操作，同一角色、同一已完成事件。四欄各 0–2 分，僅對實際可用的介面評分，CLI 路徑與 UI 欄分開。 |

| UI 評分欄 | 0 分 | 1 分 | 2 分 |
| --- | --- | --- | --- |
| 互動 | 無法開啟已觸發事件 | 能找到但需人工查找或切頁 | 標準入口可直達事件並操作 |
| 可讀性 | 根因與影響難以判讀 | 可讀但缺關鍵資訊 | 根因、影響與時間清楚 |
| 追問能力 | 無法追問 | 可追問但需重建脈絡 | 能在同一事件追問並加入可核對證據 |
| 證據連結 | 無法定位證據 | 可用手動查詢找到 | 可點到對應時間、服務與資料 |

UX 操作依序開啟對應告警、找 RCA、追問一次並開啟一個證據連結。沒有可安裝 UI 的版本填「不適用」並列原因；UI 存在但失敗才按據實評分。截圖放 `~/.cache/corvo-srebench/ux/<run>/<product>/`，遮蔽帳號、憑證、網路識別及其他 lane，不進 repo。UI 評測安排在計時與評分所用的產品輸出封存後。

## 呈現及交付閘門

報告網站 `bench-cases.corvoai.io` 逐題、逐產品可展開 RCA 原文、修正 PR、通知、結果判準、速度、成本及版本。控制台以唯讀資料顯示最新已完成輪次，顯示資料時間與失敗原因。兩站使用同一份識別碼與有版本的結果資料，已審查、去敏的原文以純文字呈現；私有 sandbox PR 及完整逐輪結果沿用 Access，匿名頁只提供核准公開的彙總。連結由系統產生並驗證目標 repo，保留失敗、逾時與缺失，舊 demo 獨立標籤。 [既有報告站](report-site.md)

核准設計後才做安裝、sandbox、通知與 gateway 接線。先確認 SigNoz 方案與各項帳號／費用上限，再通過隔離、版本、真告警、工具查詢、token 收據、PR 權限及恢復 smoke。R06 先跑四個產品各一輪並對照兩站實際顯示，完成後再擴大題庫。
