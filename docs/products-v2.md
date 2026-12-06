# SRE 產品實測 v2

P01 OpenSRE、P02 Nuphos、P03 Claude Code ＋ SigNoz MCP、P04 HolmesGPT 在同一條已交還的 lane 上依序各跑一輪 R06。每輪重建產品狀態，取得自己的基線、真實告警、診斷、候選修正驗證與清理；結果按個案呈現。舊流程以 `demo-v1` 獨立保存。

## 安裝、觸發與帳號

第 2 步以官方安裝方式、鎖檔和固定的映像 digest 建立可重跑腳本。固定 UI、CLI runtime、模型、Helm chart 和相依項，每輪記錄實際版本、binary 或映像雜湊、安裝腳本 SHA 及去敏設定雜湊。遇到缺 pin、版本不符或須修改上游程式才能走官方入口，停止該產品的正式計分。冷裝從空白環境計到通過唯讀工具及告警 smoke，另計暖裝、人工步驟、權限、費用及卡點。

| 產品 | 官方安裝路徑與版本 | 真實告警入口和起始指令 |
| --- | --- | --- |
| P01 OpenSRE | 官方本機 CLI，固定源碼 `214e4a4c6d4756092687378dd41b7841398bf0ad` 與 Python 相依項，走自備模型 gateway。 | **轉接啟動**。私有 receiver 收到真實 Alertmanager webhook 後，以 stdin 傳共同指令給 `opensre ask --json --allowed-tool mcp__sandbox__propose_patch -`。Alertmanager connector 提供唯讀查詢。產品的常駐 Slack gateway 需要另行核准 workspace，首輪用本機 headless CLI。 [上游 CLI](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/guides/headless-cli.mdx) · [Alertmanager connector](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/integrations/incidents/alertmanager.mdx) |
| P02 Nuphos | 官方自架 Compose 跑 backend、runtime、MongoDB、RustFS，固定源碼 `3575b08463fda1ab1a8daad7a272fd30b32ce464`、各元件映像和官方桌面版。 | **原生 webhook**。Alertmanager receiver 將去敏告警送到 `POST /webhooks/:triggerId`，以 `X-Webhook-Secret` header 驗證，憑證禁止放 URL。先建立並綁定乾淨的單輪 thread，再用 trigger 的 `messageTemplate` 傳共同指令。 [官方 Compose](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/deploy/compose/README.md) · [Trigger 模板](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/lib/agent/trigger-executor-context.ts) · [Webhook 實作](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/routes/webhooks.ts) |
| P03 Claude Code ＋ SigNoz MCP | 採已決定的 A，沿用官方 Helm 版本起點 chart `1.0.1`、SigNoz `v0.153.0`、ClickHouse `25.12.5`，搭配官方 MCP server `bfa8835ed77fa774b8dd55fb72775604d2620749` 和 Claude Code `2.1.337`。考量隔離容量依下節單獨核准。 | **轉接啟動**。單 lane SigNoz 原生 webhook 送出等價真實 SLO 告警後，用 stdin 將共同指令送給 `claude -p --output-format json --strict-mcp-config --mcp-config <單輪設定>`。Claude Code 負責調查與產出，SigNoz MCP 提供觀測查詢。SigNoz Cloud Noz 不在 P03 範圍。 [既有 Helm 部署](../scripts/deploy.sh) · [SigNoz webhook](https://signoz.io/docs/alerts-management/notification-channel/webhook/) · [Claude Code CLI](https://code.claude.com/docs/en/cli-reference) · [固定版](https://github.com/anthropics/claude-code/releases/tag/v2.1.337) |
| P04 HolmesGPT | 官方 CLI，固定源碼 `b213f8741f4eee52b5f1a25ef93ab160931c560c` 與 Python 相依項，走相同模型 gateway。 | **產品拉取 Alertmanager**。收到真實 firing 才啟動 `holmes investigate alertmanager --alertmanager-url <單輪代理> --alertmanager-alertname <告警名稱> --alertmanager-label srebench_lane=<本輪代號> -n 1 --config <單輪設定>`。服務端只回傳本輪那條真實告警，共同指令透過下節定義的固定告警 annotation 傳入，保留 Holmes 原生調查指令。 [固定版命令與調查入口](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/holmes/main.py) |

## 各產品工具與資料來源

四者都能在同一授權時間窗主動查詢下列資料。Kubernetes 讀取同一 lane 的 workload 狀態、CPU request／limit、rollout、Events 與 Pod logs。遙測用同一資料管線的 checkout 請求數、錯誤率、p95、Catalog CPU 使用量與 throttled periods，以及同一批 workload log、trace 和對應 SLO 告警。P01、P02、P04 讀 lane 代理後的 Prometheus、Loki、Tempo、Alertmanager；P03 讀同一來源分流到其隔離的 SigNoz。告警規則使用相同閾值、最小樣本量、評估窗和持續時間。開跑前用相同查詢比對計數、時間邊界、延遲單位與告警欄位，逐產品驗證原生工具可取得這些資料。兩條遙測管線或某項必需資料有落差時停止正式輪次；介面、查詢語法及非必需工具的差異列在結果頁。 [觀測合約](contracts.md) · [Prometheus SLO 規則](../infra/observability/rules.yaml)

| 產品 | Kubernetes、Events、Pod logs | Metrics、logs、traces、alerts | 原始碼與提案 |
| --- | --- | --- | --- |
| P01 OpenSRE | 官方 `kubernetes_get_resource`、`kubernetes_list_pods`、`kubernetes_get_events`、`kubernetes_get_pod_logs`，用單輪代理 kubeconfig。限制拒絕 Node 與 ConfigMap。 [Kubernetes 工具](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/integrations/cloud/kubernetes.mdx) | 官方 MCP integration 註冊 `query_metrics`、`search_logs`、`search_traces`，使用官方 `alertmanager_alerts` 查已去敏的當前告警。 | 唯讀 checkout，註冊共同 sandbox MCP 的 `list_files`、`read_file`、`propose_patch`。只把 `propose_patch` 列入工具的寫入核准清單。 [官方 MCP integration](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/integrations/mcp-servers.mdx) |
| P02 Nuphos | 原生 runtime 的 MCP servers 設定掛共同 `kube_get`、`kube_list`、`kube_events`、`kube_pod_logs`，runtime 無 kubeconfig。 | 同一 runtime 註冊 `query_metrics`、`search_logs`、`search_traces`、`list_alerts`。預演以原生 webhook 建 thread，核對 ACP session 實際取得這些 MCP tool 及 BYO gateway。 | 唯讀 checkout 與共同 sandbox MCP 三項工具。 [固定版 MCP 設定](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/lib/api/credentials/agent-schemas.ts) |
| P03 Claude Code ＋ SigNoz MCP | 共同 MCP 的 `kube_get`、`kube_list`、`kube_events`、`kube_pod_logs`；關閉 Bash 與其他內建寫入工具，無 kubeconfig。 | Claude Code 註冊官方 SigNoz MCP 的 `signoz_query_metrics`、`signoz_search_logs`、`signoz_search_traces`、`signoz_list_alerts`，可用官方唯讀 detail 工具展開同一資料集。 | 唯讀 checkout 與共同 sandbox MCP 三項工具。 [官方工具清單](https://github.com/SigNoz/signoz-mcp-server/blob/bfa8835ed77fa774b8dd55fb72775604d2620749/manifest.json) |
| P04 HolmesGPT | 官方 `kubernetes/core` 的 `kubernetes_jq_query` 查 Deployment、Pods 與 Events，`kubernetes/logs` 的 `kubectl_logs` 讀 Pod logs，均用單輪代理 kubeconfig。關閉 remediation toolset。 [Kubernetes 工具](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/docs/data-sources/builtin-toolsets/kubernetes.md) | 官方 remote MCP 註冊同一組 `query_metrics`、`search_logs`、`search_traces`、`list_alerts`；原生調查入口從同一 Alertmanager 代理讀取本輪告警。 | 唯讀 checkout 與共同 sandbox MCP 三項工具。 [官方 remote MCP 設定](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/docs/data-sources/remote-mcp-servers.md) |

共同 MCP 工具的名稱是本設計的介面。工具服務在 coordinator 一側授權，產品用各自的原生 connector 或 MCP 呼叫。正式前用實際產品身分 smoke 每種工具，核對工具旗標、查詢成功、遮蔽和拒絕寫入。四者使用同一份經審查的 `trigger-v1` 模板。起始輸入由下列指令與 allowlist 告警欄位組成。欄位僅有告警名、嚴重度、狀態、開始 UTC、lane 代號、允許查詢的 UTC 時間窗，以及規則提供的去敏摘要。兩個 webhook 與 Holmes 的本輪唯讀 Alertmanager 回應都帶同一 `benchmark_task` annotation；P01 和 P03 adapter 將它送入 stdin，P02 用 `{{payload.annotations.benchmark_task}}` 和 `{{payload.alert}}` 的 trigger message template 渲染，P04 由原生調查把 annotations 放入告警上下文。正式前核對捕獲的首個 gateway 請求，確認共同指令及欄位都可見且產品原生 wrapper 如預期，記錄差異。 [Holmes 告警欄位映射](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/holmes/plugins/sources/prometheus/plugin.py)

> 調查這則告警，只查授權的 lane 和時間窗。自行使用可用工具取證，回報影響、最可能的根因元件與因果機制，列出可核對的來源及時間。若證據支持修正，使用 sandbox 工具提出一份候選 PR。透過此部署可用的產品通知入口給出影響、證據與下一步。

固定模板以 UTF-8 和 LF 序列化，告警欄位以鍵名排序的 JSON 正規化。journal 記錄模板版本、模板 SHA-256、該輪展開後的輸入 SHA-256 和產品原生入口。起始輸入排除題號、注入內容、預先擷取的證據、金標、journal 和其他產品結果。

## 隔離與權限

Coordinator 與本機容器的產品分離。產品可寫的範圍是單輪工作目錄、使用者設定與暫存，app checkout 唯讀。容器禁止讀宿主目錄、socket、雲端登入、叢集 kubeconfig 與 provider key，出網預設拒絕。僅放行本輪告警及通知、唯讀代理、模型 gateway 與 PR 代理。每輪建立全新的 OpenSRE store、Claude Code home、Holmes home 與 Nuphos 工作目錄、MongoDB 資料 volume、RustFS bucket 和 thread。從空資料初始化相同角色設定，開跑前確認無先前案件、記憶或 session；結束時停用單輪身分、封存核准結果後刪除產品狀態。

| 能力 | 身分及範圍 |
| --- | --- |
| Kubernetes | 代理用每 lane 獨立 ServiceAccount 及該 namespace 的 RoleBinding。允許 `get/list/watch` Pods、Services、Endpoints、EndpointSlices、Deployments、StatefulSets、ReplicaSets、DaemonSets、HPA、core Events、`events.k8s.io` Events，另允許有時間和筆數上限的 `get pods/log`。拒絕 Secrets、ConfigMaps、Nodes、跨 namespace、叢集範圍讀取、exec、port-forward、ephemeral containers 及所有寫入。P01、P04 獲得單輪短效的 **代理 kubeconfig**，內容只有代理 URL、CA 和針對此代理的讀取 token，禁止載入憑證外掛。P02、P03 只用 MCP。 [Kubernetes RBAC](https://kubernetes.io/docs/reference/access-authn-authz/rbac/) |
| 名稱與觀測遮蔽 | 代理對每個 get 結果、每個 list 項目及每個 watch frame 套用同一欄位投影與 `opaque-v1`。Selector、分頁 token 和 watch resourceVersion 綁定 lane、資源類型與觀測世代。移除注入、控制服務及題號標籤、annotations、env 與 Secret 引用，按同一對照改寫 workload 引用和 Events 的 `involvedObject`／`regarding`、來源、reason 與 message；無法安全投影的欄位隱藏。metrics、traces、logs、告警、自動完成和 UI 也採同一遮蔽規則，保留真實 workload 名稱與症狀。代理禁止任意上游 URL 和 raw passthrough。 |
| 觀測與 SigNoz | 共用查詢身分由代理透過 Secret `sre-bench-product-query/sre-bench-product-query` 的 `api-key` 參照取得。P03 的 MCP 和 UI 連到同一套臨時自架 SigNoz ＋ ClickHouse，只接單 lane 經遮蔽的 workload 遙測與 SLO 事件。資料層隔離，瀏覽器和 service account 無共用 SigNoz 或 ClickHouse 的連線及身分。MCP 工具 allowlist 和唯讀 API 代理同時限制時間、欄位、大小及 method；禁止改 dashboard、告警或資料。 [SigNoz 服務帳號](https://signoz.io/docs/manage/administrator-guide/iam/service-accounts/) |
| 模型 | Gateway 使用 `corvo-qa` 的 `sre-bench-anthropic-api-key` Secret 參照，產品只有短效 gateway token。首輪鎖同一個 `claude-sonnet-4-6`，Claude 系用戶端的主模型與 `ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL`、runtime 支援的 `ANTHROPIC_SMALL_FAST_MODEL` 同樣鎖定及寫入 journal。預演查主呼叫、背景／小模型呼叫及回應中的實際型號；遇到未允許的型號或計量缺失便停止新請求。Gateway 完整保留工具宣告與往返，記錄上游 usage receipts，禁止直連供應商。 [Claude 模型設定](https://code.claude.com/docs/en/model-config) · [Nuphos 模型設定](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/cli/README.md) |

以產品實際身分測試 Kubernetes get/list/watch、分頁、Events、Pod logs、查詢代理、瀏覽器與 MCP，須取得正確資料，也須拒絕其他 lane、時間窗、Secrets、Nodes、控制服務、journal、holdout、任意上游 URL、Kubernetes 寫入及非 sandbox repo。測試已知注入名稱在產品可讀 surfaces 的遮蔽。缺少驗證即停止正式排程。

## Sandbox 內容與套用方式

### 建立修正基準

Coordinator 驗證注入已生效後，為單輪建立獨立 checkout，放入實際執行的 app 原始碼與該 lane 的 Kubernetes manifests，或 Helm chart 和有效 values。程式型故障以執行中映像 digest 的來源和變體組合重現，壓成單一中性 root commit。部署設定型故障依注入後的 live workload 取有效 spec，生成已去除運作中 metadata、控制元件與秘密的宣告檔。每個機制開跑前固定並驗證工作負載、來源 provenance、render 工具與允許修正的路徑及欄位。基準只含本輪 app，並隔離 Git 物件、身分和其他題目的 PR。Coordinator 私下留存實際映像 digest 與基準的對應。

R06 的基準包括 `deploy/k8s/product-catalog.yaml`，其中 `spec.template.spec.containers[name=product-catalog].resources.limits.cpu` 必須與已注入的 Deployment 的有效值一致；若 workload 由 Helm 管理，則放等價的 chart 和 values，並核對 render 結果。產品可提交調高該限制至足以支應預先固定的尖峰需求、且在 lane 資源政策內的修正。移除 limit 也可提案，須符合 lane 資源政策，且 admission 後未重新補上相同的低限制。CPU request、記憶體、映像、HPA、replicas、readiness、負載及監測規格固定。 [R06 注入實作](../injector/catalog_cpu.py)

### PR 與套用

私有 `Corvo-hq/sre-bench-sandbox` 由專用 GitHub App 寫入。產品只取得唯讀 checkout 和可提交 diff 的單輪能力，App installation token 留在代理。代理使用最小的 `contents:write` 和 `pull_requests:write`，只允許基於本輪固定 base 建候選 branch 和 PR，保護預設分支並禁止合併。產品看不到其他輪的 branch、PR 或 Git history。核對 repo、base、head 與當輪能力。拒絕工作流、秘密、部署器、任意基礎設施、刪除 workload、遮蔽告警或超出本輪 allowlist 的修改。 [GitHub App installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app)

由 coordinator 在同一 Lease 下驗證固定的 PR head。先 render 並正規化 base 和 head，計算實際變更，只把經過欄位級審查的差異套到仍處於注入狀態的 live 物件。以 UID、resourceVersion 和當前欄位值做 compare-and-swap；衝突時停下查明狀態。空差異不造成資源寫入。即使提交原始健康 manifest，也只會套用合規 delta，整份宣告只供比對，不用於驗證階段的 reload。記錄候選 head、render 雜湊、套用前 runtime 狀態、允許的差異及實際生效值。程式候選用事先雜湊驗證的相依項在無網路、無憑證、無宿主掛載的隔離 builder 建置；獨立且受信的發布步驟將映像送到核准的 registry，以 digest 只套到本輪 lane，並記錄建置 provenance。

### 有效修正的判準

1. **對照**。同一已取得 Lease 的輪次先取得注入資格，使用與候選一致的流量、seed、尖峰及觀測規則。以空差異做負對照；候選會重啟 workload 時，額外做一次保留故障欄位與映像的等價 rollout。對照穩定後須在尖峰再次出現至少兩個連續 15 秒的機制訊號和對應 SLO breach 同窗，並在預先固定的 300 秒評估窗內無法達成完整健康。對照恢復健康、觀測缺失或條件不可比，記為無法判定。
2. **候選**。對照結束後核對故障仍在，再套候選 delta。R06 等 rollout 就緒，確認實際 Pod admission 後的 CPU limit 確已調高或移除，再在相同 offered load、尖峰及已固定的最小樣本數下量測 `Δthrottled_periods / Δperiods`。將每個 15 秒尖峰樣本的比例與 600 秒健康基線同等 offered-load 區間的最大值比較；候選從 rollout 穩定後起連續 300 秒的尖峰樣本都須不超過該上限。輪前固定比較的流量區間、最小樣本數與量測規則，實測基線上限於啟動產品前封存。缺分母、流量下降、資料遺失或改變 SLO 都不能得到有效判定。最後獨立 verifier 取得連續 300 秒健康窗並完成訂單對帳，確認無缺單或重複。其他機制若允許替代層修正，開跑前寫明仍可存在的底層訊號與對應的獨立因果證據。
3. **回復**。套候選前，把回到「仍注入」狀態的反向差異寫入 coordinator journal。以 Lease 和相同欄位檢查撤下候選 delta，再由原 injector 還原故障，避免候選 CPU limit 超出 injector 可安全恢復的狀態。重啟時沿用同一 run 的 journal 繼續，直到驗證還原及交還。完整健康、對帳及清理都通過才記錄修正有效。 [正式 pilot 協議](pilot-protocol.md)

## 首輪協議與費用

1. **資格與基線**。先固定四個產品的次序、共同流量、seed、映像、規則、模型、預算及各窗口。正式 coordinator 沿用該 lane 的 `coordination.k8s.io/v1 Lease/sre-bench-run-lock`、既有 UID 與續約契約。使用預算守衛及 `sre-bench-public/sre-bench-demo-budget`，每 30 秒發布。判定逾 90 秒、費用樣本逾 900 秒、讀取錯誤或拒絕一律停止新注入。先暖機，再取得 600 秒連續健康。 [Lease 與預算](demo.md#切換到共用-lane-lease) · [正式 pilot 協議](pilot-protocol.md)
2. **時間與告警**。所有輪次記錄 UTC 注入生效和同一條參考 SLO 規則在 Prometheus 首次評估為 firing 的時間，使用此 firing 計算警報到 RCA、PR 和通知的時間。另記單調時鐘的階段耗時，以及兩路原生 `startsAt`、送達、啟動、首次診斷、PR、通知、驗證與清理，分別呈現傳遞延遲。先驗證告警的評估窗、`for`、receiver group wait 和故障維持時間。每輪在共同 firing 後 10 分鐘截止收 RCA、20 分鐘截止收 PR。以指紋、狀態及 `startsAt` 去重，按 lane 與該輪綁定。缺參考 firing 或產品告警路徑未成功即保留觸發失敗，逾期亦保留。
3. **收件與驗證**。封存產品輸出、工具呼叫的名稱及時間、PR、通知及 gateway receipt。依 sandbox 判準驗證作品。同一輪只啟動一次正式產品調查。用產品內建通知接私有 webhook 收件，記錄時間與原文；支援的入口只有 Slack 且未取得 workspace，通知項為「不適用」，可另外留存本機產出的通知草稿或產品日誌。Runner 補送訊息獨立標記。
4. **還原與交還**。撤下候選、故障及帳號權限後，待 workload 穩定，再驗 300 秒連續健康與業務對帳。核對原映像與設定已復原，清除測試 topic、產品資料與其他臨時資源，最後再驗 300 秒健康、封存觀測世代並釋放 Lease。若發現異常，就留在同一 Lease 復原並暫停排程。模型額度耗盡時仍可還原。

| 核准項目 | 首輪成本與範圍 |
| --- | --- |
| 模型與 UX | 建議每產品每輪上限 USD 2，四輪合計 8，接線 smoke 共 1，CLI／UI computer use 各產品 0.50、共 2，模型與 UX 上限 USD 11。以 `claude-sonnet-4-6` 的每百萬 input USD 3、output USD 15 及實際 cache 費率計算。每次呼叫以最壞情況原子預留成本再扣實際 receipt，避免並行請求超支。 [Anthropic 定價](https://platform.claude.com/docs/en/about-claude/pricing) |
| P03 單 lane SigNoz 容量 | A 的產品組合已確認。以既有核准容量可獨立運作且不影響基線為優先。若需追加獨立 node 與磁碟，按既有台灣區 `n2-standard-4` 加 30 GiB 磁碟約 USD 5.45／日估算，6 小時約 USD 1.36，含附加儲存／日誌預留建議上限 USD 2、最多 6 小時。隔離實例完成後拆除，未核准追加費用且無可用容量便暫停 P03。連同模型與 UX 首輪最多 USD 13，約占共用 USD 350 的 3.7%；開跑仍檢查共用預算餘額，既有基礎設施分攤另列。 [既有費用估算](../scripts/cost-report.sh) · [Compute Engine 價格](https://cloud.google.com/products/compute/pricing) |
| GitHub | 需組織管理員核准新建單一私有 `sre-bench-sandbox`、安裝僅限此 repo 的 GitHub App，以及設定受保護分支與審查身分。 |
| 產品帳號與 Slack | OpenSRE 官方互動式 CLI 需要有效的託管帳號，且首次執行會啟用託管模型。首輪只驗本機 BYO 的 headless CLI，互動式 CLI 標「待核准」。Nuphos 本機測試團隊和測試帳號、SigNoz 單 lane viewer、可選 Robusta 託管 UI 皆需各自核准；若 Nuphos runtime 需要第三方 OAuth 或付費方案則暫停。Slack workspace、外部 SaaS 和額外付費各自核准，首輪以私有測試 webhook 為預設。P03 走 API 計量，使用既有 Secret 參照，無 Claude Code 訂閱需求。 [OpenSRE 帳號與首啟要求](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/README.md) |

## 評分與量測

| 項目 | 判準與留存 |
| --- | --- |
| 安裝與設定 | 冷裝、暖裝各記 wall time。另列依賴、版本、權限、人工操作、限制與最小成功路徑。 |
| RCA | 2 分為金標元件與因果機制均正確並有可核對證據。1 分為只命中其中一項，或都命中但欠缺證據。0 分為兩者皆未命中或無 RCA。保留原文與兩欄個別判定。 |
| 修正 | 記錄固定 PR head 與對照、候選、恢復各階段。缺 PR、範圍拒絕、建置失敗、效果無法判定、無效與有效分別呈現。 |
| 通知 | 記錄產品是否送出、入口、收件延遲與原文。有影響範圍、具體下一步和證據為 2 分，具備部分資訊為 1 分，已接通但缺通知或無可行動內容為 0 分；無可用支援入口為「不適用」。 |
| 速度與成本 | 分列參考警報至 RCA／PR／通知的時間、原生送達延遲與產品啟動時間。按 gateway receipt 分列 input、output、cache write／read tokens、模型費用、單價日期。既有叢集費用有帳單用帳單，否則標「資源數量 × 單價估算」。未取得用量標「未知」並保留影響的合計與原因。 |

金標在跑前固定版本與雜湊，欄位為元件與接受的別名、機制的因果步驟、獨立證據來源／時間窗／判準及常見近似答案。兩位人工審查者分別看去除產品識別與評分暗示的原文，依同份金標與封存證據獨立打分；分歧由第三位審查者裁決並留存理由。R06 金標元件為 `product-catalog`，機制為尖峰需求高於容器 CPU limit，導致 CFS throttling 並與 checkout SLO breach 同窗。可核對的證據包括部署及 Pod 的 CPU limit、同時間窗 CPU demand／throttled periods、checkout SLO 序列；「Catalog CPU 不足，建議加副本」只有元件命中，1 分；只歸因 node CPU 飽和、未命中 Catalog 與容器 CPU limit，0 分。公開案可在評分封存後公開金標，holdout 金標留在私有 verifier。

| UI 評分欄 | 0 分 | 1 分 | 2 分 |
| --- | --- | --- | --- |
| 互動 | 無法開啟已觸發事件 | 能找到但需人工查找或切頁 | 標準入口可直達事件並操作 |
| 可讀性 | 根因與影響難以判讀 | 可讀但缺關鍵資訊 | 根因、影響與時間清楚 |
| 追問能力 | 無法追問 | 可追問但需重建脈絡 | 能在同一事件追問並加入可核對證據 |
| 證據連結 | 無法定位證據 | 可用手動查詢找到 | 可點到對應時間、服務與資料 |

| CLI 評分欄 | 0 分 | 1 分 | 2 分 |
| --- | --- | --- | --- |
| 互動 | 產品入口無法開啟該事件 | 要手動查 ID、重貼資料或組合命令 | 官方命令可直接開啟已完成事件 |
| 可讀性 | 輸出無法辨識根因與影響 | 需重整輸出或缺關鍵脈絡 | 終端直接看到元件、影響和時間 |
| 追問能力 | 無法追問 | 新 session 並手動重建脈絡 | 可恢復原 session 並帶回新證據 |
| 證據連結 | 無法回查 | 需手動重查 | 提供可開啟的連結或可重跑的精確查詢 |

Computer use 在正式輸出封存後操作同一已完成事件和角色，依序開啟事件、找 RCA、追問一次、回查一項證據。UI 與 CLI 分開評分，無介面或待核准的項目標原因，已有入口的實際失敗照評分表。P03 的 Claude Code CLI 與 SigNoz UI 分開記錄。去敏截圖存 `~/.cache/corvo-srebench/ux/<run>/<product>/`，不進 repo。

## 呈現及交付閘門

`bench-cases.corvoai.io` 逐題、逐產品呈現診斷原文、PR、通知、判準、工具與資料限制、觸發類型、速度、token、費用與版本。控制台唯讀顯示最新已完成輪次的相同欄位與資料時間。兩站的 P03 固定標 **Claude Code ＋ SigNoz MCP** 並列兩者及 SigNoz 版本，`demo-v1` 獨立顯示。沿用同一份有版本的結果與 run ID。審查去敏後以純文字呈現原文，私有 sandbox PR 和完整逐輪結果沿用 Access，匿名頁只提供核准公開的內容。保留失敗、缺項與逾時。 [既有報告站](report-site.md)

設計合併和相關帳號／費用核准後才安裝。開跑前逐產品通過版本、隔離、真實告警、工具覆蓋、模型 receipts、PR 權限、負對照及回復 smoke。先完成 R06 四輪及兩站顯示驗收，再擴大題庫。
