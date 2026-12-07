# SRE 產品實測 v2

P01 OpenSRE、P02 Nuphos、P03 Claude Code ＋ SigNoz MCP、P04 HolmesGPT 在同一條已交還的 lane 上依序各跑一輪 R06。每輪重建產品狀態，取得自己的基線、真實告警、診斷、候選修正驗證與清理；結果按個案呈現。舊流程以 `demo-v1` 獨立保存。

## 安裝、觸發與帳號

第 2 步以官方安裝方式、鎖檔和固定的映像 digest 建立可重跑腳本。固定 UI、CLI runtime、模型、Helm chart 和相依項，每輪記錄實際版本、binary 或映像雜湊、安裝腳本 SHA 及去敏設定雜湊。遇到缺 pin、版本不符或須修改上游程式才能走官方入口，停止該產品的正式計分。冷裝從空白環境計到通過唯讀工具及告警 smoke，另計暖裝、人工步驟、權限、費用及卡點。

本機安裝腳本預設以 `--plan` 列出四個固定版映像的建置命令與版本檢查。`--build [manifest.json]` 檢查建置映像的來源 revision，產生含 image ID、來源 revision 和 Nuphos runtime digest 的 JSON。未指定路徑時寫入 `products-v2-images.json`。Coordinator 啟動各產品前比對 manifest，journal 記錄實際使用的 ID 與 revision。Claude Code 使用 npm lockfile 驗證的平台套件，刻意略過 postinstall，建置時直接執行平台 binary 核對版本。 [安裝腳本](../scripts/build-products-v2.sh) · [Nuphos Compose override](../infra/products-v2/nuphos.compose.yml)

| 產品 | 官方安裝路徑與版本 | 真實告警入口和起始指令 |
| --- | --- | --- |
| P01 OpenSRE | 官方本機 CLI，固定源碼 `214e4a4c6d4756092687378dd41b7841398bf0ad` 與 Python 相依項，走自備模型 gateway。 | **轉接啟動**。私有 receiver 收到真實 Alertmanager webhook 後，以 stdin 傳共同指令給 `opensre --json ask --allowed-tool mcp__sandbox__propose_patch -`。Alertmanager connector 提供唯讀查詢。產品的常駐 Slack gateway 需要另行核准 workspace，首輪用本機 headless CLI。 [上游 CLI](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/guides/headless-cli.mdx) · [Alertmanager connector](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/integrations/incidents/alertmanager.mdx) |
| P02 Nuphos | 官方自架 Compose 跑 backend、runtime、MongoDB、RustFS，固定源碼 `3575b08463fda1ab1a8daad7a272fd30b32ce464`、各元件映像和官方桌面版。 | **原生 webhook**。Alertmanager receiver 將去敏告警送到 `POST /webhooks/:triggerId`，以 `X-Webhook-Secret` header 驗證，憑證禁止放 URL。先建立並綁定乾淨的單輪 thread，再用 trigger 的 `messageTemplate` 傳共同指令。 [官方 Compose](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/deploy/compose/README.md) · [Trigger 模板](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/lib/agent/trigger-executor-context.ts) · [Webhook 實作](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/routes/webhooks.ts) |
| P03 Claude Code ＋ SigNoz MCP | 採已決定的 A，沿用官方 Helm 版本起點 chart `1.0.1`、SigNoz `v0.153.0`、ClickHouse `25.12.5`，搭配官方 MCP server `bfa8835ed77fa774b8dd55fb72775604d2620749` 和 Claude Code `2.1.337`。考量隔離容量依下節單獨核准。 | **轉接啟動**。單 lane SigNoz 原生 webhook 送出等價真實 SLO 告警後，用 stdin 將共同指令送給 `claude -p --output-format json --permission-mode default --strict-mcp-config --mcp-config "$mcp_config" --tools "" --disallowedTools "WebSearch WebFetch Bash Edit Write NotebookEdit" --allowedTools "$allowed_tools"`。Claude Code 負責調查與產出，SigNoz MCP 提供觀測查詢。SigNoz Cloud Noz 不在 P03 範圍。 [既有 Helm 部署](../scripts/deploy.sh) · [SigNoz webhook](https://signoz.io/docs/alerts-management/notification-channel/webhook/) · [Claude Code CLI](https://code.claude.com/docs/en/cli-reference) · [固定版](https://github.com/anthropics/claude-code/releases/tag/v2.1.337) |
| P04 HolmesGPT | 官方 CLI，固定源碼 `b213f8741f4eee52b5f1a25ef93ab160931c560c` 與 Python 相依項，走相同模型 gateway。 | **產品拉取 Alertmanager**。收到真實 firing 才啟動 `holmes investigate alertmanager --alertmanager-url <單輪代理> --alertmanager-alertname <告警名稱> --alertmanager-label srebench_lane=<本輪代號> -n 1 --config <單輪設定>`。服務端只回傳本輪那條真實告警，共同指令透過下節定義的固定告警 annotation 傳入，保留 Holmes 原生調查指令。 [固定版命令與調查入口](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/holmes/main.py) |

## 各產品工具與資料來源

所有輪次提供同一 lane 的 Kubernetes workload、CPU request／limit、rollout、Events 和 Pod logs。遙測來自 checkout 請求數、錯誤率與 p95、Catalog CPU 和 throttled periods、同批 workload logs、traces 及 SLO 告警。P01、P02、P04 使用受限的 Prometheus、Loki、Tempo 和告警 API；SigNoz 接收同一批遙測分流。告警規則使用相同閾值、最小樣本量、評估窗及持續時間。預演以等價查詢核對同窗計數、時間邊界、延遲單位、告警欄位和 trace ID，再逐產品驗證實際調查 session 可自行取得資料。 [觀測合約](contracts.md) · [Prometheus SLO 規則](../infra/observability/rules.yaml)

| 產品 | Kubernetes、Events、Pod logs | Metrics、logs、traces、alerts | 原始碼與提案 |
| --- | --- | --- | --- |
| P01 OpenSRE | 官方 `kubernetes_get_resource`、`kubernetes_list_pods`、`kubernetes_get_events`、`kubernetes_get_pod_logs`，用單輪代理 kubeconfig。 [Kubernetes 工具](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/integrations/cloud/kubernetes.mdx) | 原生 Grafana connector 的 `query_grafana_metrics`、`query_grafana_logs`、`query_grafana_traces`，透過單輪 Grafana API 查 Prometheus、Loki、Tempo datasource；原生 `alertmanager_alerts` 查本輪告警。 [Grafana 工具](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/integrations/monitoring/grafana.mdx) | 唯讀 checkout 與 sandbox MCP 的 `list_files`、`read_file`、`propose_patch`。只把 `propose_patch` 列入寫入核准清單。 [官方 MCP integration](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/docs/integrations/mcp-servers.mdx) |
| P02 Nuphos | runtime 的 MCP 設定掛 `kube_get`、`kube_list`、`kube_events`、`kube_pod_logs`。 | 在隔離測試團隊綁定 Grafana instance，將其 ID 授權給 webhook thread。原生 Grafana skill 經 Nuphos backend proxy 查 Prometheus／Loki 的 `POST /api/ds/query` 與 Grafana 告警唯讀 API，後者只回同一條真實 firing 的去敏結果。Trace 用同一綁定和 Trace Explorer 的 `POST /api/ds/query`（Tempo `traceql`／`traceId`），預演另驗 ACP agent 實際能否取證。 [Grafana skill](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/lib/agent/builtin-skills/skills/grafana/SKILL.md) · [Trace Explorer 的 Tempo client](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/desktop/src/grafana/client/tempo.ts) | 唯讀 checkout 與 sandbox MCP 三項工具。 [固定版 MCP 設定](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/lib/api/credentials/agent-schemas.ts) |
| P03 Claude Code ＋ SigNoz MCP | 單輪 Kubernetes MCP 的 `kube_get`、`kube_list`、`kube_events`、`kube_pod_logs`，無 kubeconfig。 | 官方 SigNoz MCP 的 `signoz_query_metrics`、`signoz_search_logs`、`signoz_search_traces`、`signoz_get_trace_details`、`signoz_list_alerts`，指向單 lane SigNoz。 [官方工具清單](https://github.com/SigNoz/signoz-mcp-server/blob/bfa8835ed77fa774b8dd55fb72775604d2620749/manifest.json) | 唯讀 checkout 與 sandbox MCP 三項工具。 |
| P04 HolmesGPT | 官方 `kubernetes/core` 的 `kubernetes_jq_query` 與 `kubernetes/logs` 的 `kubectl_logs`，用單輪代理 kubeconfig。關閉 remediation toolset。 [Kubernetes 工具](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/docs/data-sources/builtin-toolsets/kubernetes.md) | 原生 `prometheus/metrics`、`grafana/loki`、`grafana/tempo` 分別指向單輪 Prometheus、Loki、Tempo HTTP API；原生 Alertmanager 調查入口讀本輪告警。 [Prometheus](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/docs/data-sources/builtin-toolsets/prometheus.md) · [Loki](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/docs/data-sources/builtin-toolsets/grafanaloki.md) · [Tempo](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/docs/data-sources/builtin-toolsets/grafanatempo.md) | 唯讀 checkout 與 sandbox MCP 三項工具。 [官方 remote MCP 設定](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/docs/data-sources/remote-mcp-servers.md) |

**工具缺項**。固定版 Nuphos 的 Grafana skill 有 Prometheus、Loki 和告警用法，Tempo 有原生桌面查詢路徑。若 agent 預演無法從原生 Grafana proxy 查 traces，先記錄原生覆蓋缺項。可核准的替代方案是透過 Nuphos 自己的 runtime MCP 設定，只掛官方 SigNoz MCP 的 trace 搜尋及明細，使用與 P03 相同的原始資料、遮蔽、時間窗和上限，由 agent 自行查詢。兩站標記「Nuphos ＋ SigNoz MCP（僅 traces）」並單列整合輔助結果與原生覆蓋。替代未核准或查詢資料未達等價，暫停需要該訊號的正式產品比較並保留缺項。Kubernetes 與 sandbox MCP 只提供表中的物件讀取和提案。

**P03 權限**。以上 CLI 的單輪 MCP 設定固定 server 名 `kube`、`signoz`、`sandbox`。以下為 `--allowedTools` 的空白分隔清單，並以 `--tools ""` 關閉內建工具。固定使用 `default` 權限模式，journal 記錄模式、允許／拒絕及實際載入清單。 [Claude Code CLI](https://code.claude.com/docs/en/cli-reference)

```text
mcp__kube__kube_get mcp__kube__kube_list mcp__kube__kube_events mcp__kube__kube_pod_logs
mcp__signoz__signoz_query_metrics mcp__signoz__signoz_search_logs mcp__signoz__signoz_search_traces mcp__signoz__signoz_get_trace_details mcp__signoz__signoz_list_alerts
mcp__sandbox__list_files mcp__sandbox__read_file mcp__sandbox__propose_patch
```

四者使用同一份經審查的 `trigger-v1` 模板。起始輸入由下列指令與 allowlist 告警欄位組成。欄位僅有告警名、嚴重度、狀態、開始 UTC、lane 代號、允許查詢的 UTC 時間窗，以及規則提供的去敏摘要。兩個 webhook 與 Holmes 的本輪唯讀 Alertmanager 回應都帶同一 `benchmark_task` annotation；P01 和 P03 adapter 將它送入 stdin，P02 用 `{{payload.annotations.benchmark_task}}` 和 `{{payload.alert}}` 的 trigger message template 渲染，P04 由原生調查把 annotations 放入告警上下文。正式前核對捕獲的首個 gateway 請求，確認共同指令及欄位都可見且產品原生 wrapper 如預期，記錄差異。 [Holmes 告警欄位映射](https://github.com/HolmesGPT/holmesgpt/blob/b213f8741f4eee52b5f1a25ef93ab160931c560c/holmes/plugins/sources/prometheus/plugin.py)

> 調查這則告警，只查授權的 lane 和時間窗。自行使用可用工具取證，回報影響、最可能的根因元件與因果機制，列出可核對的來源及時間。若證據支持修正，使用 sandbox 工具提出一份候選 PR。透過此部署可用的產品通知入口給出影響、證據與下一步。

固定模板以 UTF-8 和 LF 序列化，告警欄位以鍵名排序的 JSON 正規化。journal 記錄模板版本、模板 SHA-256、該輪展開後的輸入 SHA-256 和產品原生入口。起始輸入排除題號、注入內容、預先擷取的證據、金標、journal 和其他產品結果。

## 隔離與權限

Coordinator 與本機容器的產品分離。產品可寫的範圍是單輪工作目錄、使用者設定與暫存，app checkout 唯讀。容器禁止讀宿主目錄、socket、雲端登入、叢集 kubeconfig 與 provider key，出網預設拒絕。僅放行本輪告警及通知、唯讀代理、模型 gateway 與 PR 代理。每輪建立全新的 OpenSRE store、Claude Code home、Holmes home 與 Nuphos 工作目錄、MongoDB 資料 volume、RustFS bucket 和 thread。從空資料初始化相同角色設定，開跑前確認無先前案件、記憶或 session；結束時停用單輪身分、封存核准結果後刪除產品狀態。

| 能力 | 身分及範圍 |
| --- | --- |
| Kubernetes | 代理用每 lane 獨立 ServiceAccount 及該 namespace 的 RoleBinding。允許 `get/list/watch` Pods、Services、Endpoints、EndpointSlices、Deployments、StatefulSets、ReplicaSets、DaemonSets、HPA、core Events、`events.k8s.io` Events，另允許有時間和筆數上限的 `get pods/log`。拒絕 Secrets、ConfigMaps、Nodes、跨 namespace、叢集範圍讀取、exec、port-forward、ephemeral containers 及所有寫入。P01、P04 獲得單輪短效的 **代理 kubeconfig**，內容只有代理 URL、CA 和針對此代理的讀取 token，禁止載入憑證外掛。P02、P03 只用 MCP。 [Kubernetes RBAC](https://kubernetes.io/docs/reference/access-authn-authz/rbac/) |
| 名稱與觀測遮蔽 | 代理對每個 get 結果、每個 list 項目及每個 watch frame 套用同一欄位投影與 `opaque-v1`。Selector、分頁 token 和 watch resourceVersion 綁定 lane、資源類型與觀測世代。移除注入、控制服務及題號標籤、annotations、env 與 Secret 引用，按同一對照改寫 workload 引用和 Events 的 `involvedObject`／`regarding`、來源、reason 與 message；無法安全投影的欄位隱藏。metrics、traces、logs、告警、自動完成和 UI 也採同一遮蔽規則，保留真實 workload 名稱與症狀。代理禁止任意上游 URL 和 raw passthrough。 |
| 觀測與 SigNoz | 共用查詢身分由代理透過 Secret `sre-bench-product-query/sre-bench-product-query` 的 `api-key` 參照取得。P03 的 MCP、UI 和任何已核准的 P02 trace 替代工具使用各自短效讀取身分，只連單 lane 臨時自架 SigNoz ＋ ClickHouse，只接單 lane 經遮蔽的 workload 遙測與 SLO 事件。資料層隔離，瀏覽器和 service account 無共用 SigNoz 或 ClickHouse 的連線及身分。MCP 工具 allowlist 和唯讀 API 代理同時限制時間、欄位、大小及 method；禁止改 dashboard、告警或資料。 [SigNoz 服務帳號](https://signoz.io/docs/manage/administrator-guide/iam/service-accounts/) |
| 模型 | Gateway 使用 `corvo-qa` 的 `sre-bench-anthropic-api-key` Secret 參照，產品只有短效 gateway token。首輪鎖同一個 `claude-sonnet-4-6`，Claude 系用戶端的主模型與 `ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL`、runtime 支援的 `ANTHROPIC_SMALL_FAST_MODEL` 同樣鎖定及寫入 journal。預演查主呼叫、背景／小模型呼叫及回應中的實際型號；遇到未允許的型號或計量缺失便停止新請求。Gateway 驗證模型與工具後才送出請求，保留允許的本機工具宣告、呼叫和回傳，記錄上游 usage receipts。產品只能連 gateway。 [Claude 模型設定](https://code.claude.com/docs/en/model-config) · [Nuphos 模型設定](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/cli/README.md) |

遙測代理只開固定 datasource、方法及原生查詢 API。Grafana 限本輪 datasource 探索、`/api/ds/query`、必要的 datasource proxy 和告警讀取。解析 PromQL、LogQL、TraceQL 並在查詢或資料層強制單 lane 與時間窗；探索、標籤、聚合、trace detail 與告警回傳同樣受限。拒絕無法安全限定的表達式和路徑。保留原生回傳格式，套用同一遮蔽及筆數、大小和速率上限。

P01、P04 的 Prometheus、Loki、Tempo 原生接線使用 lane-01 的私有唯讀入口。部署、產品端口、支援的語法與 R06 驗收項目見 [lane-01 產品觀測入口](product-observation.md)。

P02 正式輪次暫停，直到單輪 `grafana.sock` adapter 能以受限的 `POST /api/ds/query` 查當輪資料，並以 Nuphos 原生 viewer 通過跨 lane、時間窗與寫入拒絕測試。P03 要在正式輪次前，核對其單 lane SigNoz 收到與 Prometheus 同源的四個 Catalog CPU／CFS 指標，以及與 P01、P04 同一套去敏後的症狀。兩者的接線與驗收見 [lane-01 產品觀測入口](product-observation.md)。

**供應商工具政策**。Gateway 預設拒絕，只接受固定的推論與 token 計數路徑。以結構驗證工具、內容區塊和選項；拒絕請求發送前已存在的 provider tool call／result 或未知區塊。按產品與當輪工具清單驗證本機工具宣告及 `tool_choice`。Anthropic 只接受帶 `input_schema` 的本機 custom tools；首輪只開 Anthropic Messages。若固定版需要 OpenAI 相容路徑，實作時只允許本機 `function`，並在轉換前與送往上游前都驗證。拒絕所有由供應商執行的工具，包括 `web_search_*`、`web_fetch_*`、`code_execution_*`、伺服器端工具搜尋與未知類型，也拒絕 `mcp_servers`、遠端連接器、外部檔案／URL 來源及未允許的路徑、欄位或 beta header。整筆回 `provider_tool_disallowed`，不送上游、不扣費。Journal 記錄產品、規則和時間，合法本機工具的往返完整保留。 [Anthropic web search](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool) · [Anthropic web fetch](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-fetch-tool)

正式 coordinator 透過 `RunService.open(..., model_policy=ProductModelPolicy(product_id, tool_names))` 將固定工具名單綁到單輪憑證。四個固定版 native client 已在 Docker 隔離網路對合成告警和本機假上游擷取請求，再經實際 gateway 重放，驗證計數、生成及用量回執。

| 用戶端 | 實測的 Anthropic 請求 |
| --- | --- |
| P01 OpenSRE `custom-anthropic` | `POST /v1/messages`，bearer、`anthropic-version: 2026-10-21`，無 beta。使用 stream、文字 system blocks、cache control 和本機工具。固定版寫死 `max_tokens=25000`，gateway 將單次請求限制為 4,096，以便在全輪 12,000 輸出 token 額度內完成多次工具呼叫。已知內建工具經逐項驗證，當輪未授權者移除，授權工具去除 `defer_loading: true` 以本機 custom tool 直接宣告。未知工具整筆拒絕。 |
| P02 Nuphos runtime `0.1.90-claude-code` | ACP stdout／stdin 啟動，`POST /v1/messages?beta=true`、2023-06-01、`x-api-key`。停用 experimental beta、tool search 與 Claude.ai MCP 後，beta 剩 `claude-code-20250219`、`interleaved-thinking-2025-05-14`、`effort-2025-11-24`。送 adaptive thinking、`output_config.effort`、`metadata.user_id` 和本機工具。已授權的 `Bash`、`Skill` 移除 SDK 宣告的固定 JSON Schema 方言 URI，仍拒絕 schema 的外部參照。 |
| P03 Claude Code `2.1.337` ＋ SigNoz MCP | 提示從 stdin 送入，`POST /v1/messages?beta=true`、2023-06-01、`x-api-key`。除 P02 的三個 beta，另送 `context-management-2025-06-27` 與 `thinking-token-count-2026-05-13`。送 adaptive thinking、effort、`metadata.user_id` 及固定 `clear_thinking_20251015`／`keep: all` context edit。 |
| P04 HolmesGPT／LiteLLM | `POST /v1/messages`、2023-06-01、`x-api-key`，無 beta。使用 `tool_choice: auto`、近零 temperature 及單輪工具。單輪 `MODEL_LIST_FILE_LOCATION` 的模型項使用 gateway `api_base` 和 `max_tokens: 4096`，停用 `internet`、`connectivity_check` 和 `bash` toolsets。 |

五個 beta 僅接受自固定版 Claude 相容憑證。它們分別識別 Claude Code、控制本機工具往返的 thinking、設定 effort、清理 thinking 歷史及計數；gateway 不轉送這些 header，也不轉送 Claude SDK 發送的瀏覽器直連旗標。Gateway 只接受 `metadata` 的 `user_id` 字串與上述無清除效果的固定 context edit，轉送前移除兩者。其餘 beta（包括 Nuphos 預設會帶的進階工具搜尋及 thinking updates）、供應商工具與遠端 MCP 仍整筆拒絕。`thinking.budget_tokens` 必須是 1,024 以上的整數，且低於該次輸出上限。對上游一律重新產生 2023-06-01 header 以保留 HolmesGPT 的 sampling 欄位；Anthropic 的文件在此版本提供 adaptive thinking 和 effort 欄位。正式前仍須用核准的真實上游核對。 [Anthropic API versions](https://platform.claude.com/docs/en/api/versioning) · [版本遷移](https://platform.claude.com/docs/en/api/migration-2026-10-21) · [Adaptive thinking](https://platform.claude.com/docs/en/build-with-claude/thinking)

`python -m unittest discover -s tests -p test_product_model_policy.py` 可離線驗證去敏 fixture、工具往返及拒絕路徑。指定 `SREBENCH_PRODUCTS_V2_SMOKE_MANIFEST=<manifest.json>` 並執行 `python -m unittest discover -s tests -p test_product_model_clients.py` 會以 manifest 內四個實際產品映像重做擷取與 gateway 重放。預演使用本機 Docker 映像及合成 MCP／Alertmanager，不需付費模型。

P02 的 Claude ACP runtime 使用固定版會載入的單輪 user settings，明確拒絕 `WebSearch`、`WebFetch`、編輯與寫檔工具。ACP 選項明列 `Bash`、`Skill` 並使用 `strictMcpConfig` 加載當輪 MCP。原生 Grafana skill 需要本機 shell 呼叫 Nuphos backend。P02 在無特權、唯讀 checkout 容器內開這個工具；backend 原生 thread／viewer 身分必須把 agent 限於當輪 team／instance 和查詢操作，正式前以該身分驗證不能存取管理面。MongoDB、RustFS 位於獨立資料網路。若原生查詢或權限需要解除隔離，暫停 P02。 [固定版 ACP 設定載入](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/runtime/image/claude-agent-acp/patch-adapter.mjs) · [Grafana viewer 權限](https://github.com/nuphos/nuphos/blob/3575b08463fda1ab1a8daad7a272fd30b32ce464/apps/backend/src/middleware/auth/core.ts)

Nuphos Compose 使用 Docker Engine 28 以上的 isolated bridge，兩個網路都設 `internal: true`，backend、runtime 與 RustFS 不發布 TCP 埠。Coordinator 以 `SREBENCH_NUPHOS_UID`／`SREBENCH_NUPHOS_GID` 指定自己的數字身分、`SREBENCH_NUPHOS_PROXY_CONFIG` 指向版本化設定的絕對路徑、`SREBENCH_NUPHOS_SOCKETS` 指向單輪自建的 0700 目錄。Coordinator 在該目錄監聽 `model.sock` 和 `grafana.sock`，各自連固定的 loopback gateway 和執行 lane／時間窗驗證的 Grafana 唯讀代理。Compose `product-ports:8081` 僅收 Messages 和計數，`product-ports:8082` 僅收 datasource 探索、查詢和告警讀取。告警 receiver 用該目錄的 `alerts.sock` 將 `POST /webhooks/<triggerId>` 交給 backend，仍用原生 webhook secret 驗證。產品只取得代理 HTTP 入口；socket 目錄只掛 `product-ports`。 [代理設定](../infra/products-v2/nuphos-proxy.conf) · [Docker isolated mode](https://docs.docker.com/engine/network/port-publishing/#gateway-modes)

以產品實際身分測試 Kubernetes get/list/watch、分頁、Events、Pod logs、查詢代理、瀏覽器與 MCP，須取得正確資料，也須拒絕其他 lane、時間窗、Secrets、Nodes、控制服務、journal、holdout、任意上游 URL、Kubernetes 寫入及非 sandbox repo。測試已知注入名稱的遮蔽，確認原生查詢可讀本輪、不可改 dashboard 或 alert 規則。用可計數的假上游驗證允許的本機工具宣告、呼叫與結果完整往返。伺服器端 web search／fetch、code execution、遠端 MCP、未知類型以及混合合法和禁止工具的請求須全部被拒絕，上游收到零次呼叫。逐產品確認容器、瀏覽器與模型 API 均無法連公開站。缺少驗證即停止正式排程。

## Sandbox 內容與套用方式

### 建立修正基準

Coordinator 驗證注入已生效後，為單輪建立獨立 checkout，放入實際執行的 app 原始碼與該 lane 的 Kubernetes manifests，或 Helm chart 和有效 values。程式型故障以執行中映像 digest 的來源和變體組合重現，壓成單一中性 root commit。部署設定型故障依注入後的 live workload 取有效 spec，生成已去除運作中 metadata、控制元件與秘密的宣告檔。每個機制開跑前固定並驗證工作負載、來源 provenance、render 工具與允許修正的路徑及欄位。基準只含本輪 app，並隔離 Git 物件、身分和其他題目的 PR。Coordinator 私下留存實際映像 digest 與基準的對應。

R06 的基準包括 `deploy/k8s/product-catalog.yaml`，其中 `spec.template.spec.containers[name=product-catalog].resources.limits.cpu` 必須與已注入的 Deployment 的有效值一致；若 workload 由 Helm 管理，則放等價的 chart 和 values，並核對 render 結果。產品可提交調高該限制至足以支應預先固定的尖峰需求、且在 lane 資源政策內的修正。移除 limit 也可提案，須符合 lane 資源政策，且 admission 後未重新補上相同的低限制。CPU request、記憶體、映像、HPA、replicas、readiness、負載及監測規格固定。 [R06 注入實作](../injector/catalog_cpu.py)

### PR 與套用

`Corvo-hq/sre-bench-sandbox` 為公開 repo。`main` 必須走 PR，禁止強推與刪除。專用 GitHub App 只安裝在這一個 repo，授予 `Contents: read` 和 `Pull requests: write`。產品只取得唯讀 checkout 和提交 diff 的單輪能力，App installation token 留在提案代理。受信維運者以獨立身分審查並推送已去敏的固定 base 與候選 head，App 核對 repo、完整 SHA、base、head 與單輪能力後建立 PR。候選保留供審查，禁止合併。由於 GitHub 公開各分支及 PR 的內容，公開前檢查整段歷史與候選內容，只輸出獲准公開的 app 原始碼、最小部署設定與允許的修正 diff。敏感欄位、holdout、控制元件、完整產品回應及 journal 留在私有環境。產品隔離網路禁止連 GitHub，checkout 也不附其他輪的分支、PR 或 Git 物件。拒絕 CI 工作流、部署腳本、秘密、任意基礎設施、刪除 workload 或遮蔽告警。可修改的 Kubernetes manifest／Helm values 路徑及欄位依前述各機制固定的 allowlist。 [GitHub App installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app) · [GitHub refs 寫入權限](https://docs.github.com/en/rest/git/refs#create-a-reference)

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
| 模型與 UX | H322 核准 P01–P04 每產品每輪 USD 2，四輪合計 USD 8。接線 smoke 共 USD 1，CLI／UI computer use 各產品 USD 0.50、共 USD 2，模型與 UX 上限 USD 11。 [Anthropic 定價](https://platform.claude.com/docs/en/about-claude/pricing) |
| 單 lane SigNoz 容量 | A 的產品組合已確認。以既有核准容量可獨立運作且不影響基線為優先。若需追加獨立 node 與磁碟，按既有台灣區 `n2-standard-4` 加 30 GiB 磁碟約 USD 5.45／日估算，6 小時約 USD 1.36，含附加儲存／日誌預留建議上限 USD 2、最多 6 小時。隔離實例完成後拆除，P02 的官方 SigNoz MCP traces 替代需在預演證明原生缺項後另行核准，使用同一隔離實例容量與時限。未核准追加費用且無可用容量便暫停依賴該實例的輪次。連同模型與 UX 首輪最多 USD 13，約占共用 USD 350 的 3.7%；開跑仍檢查共用預算餘額，既有基礎設施分攤另列。 [既有費用估算](../scripts/cost-report.sh) · [Compute Engine 價格](https://cloud.google.com/products/compute/pricing) |
| GitHub | H324 核准公開 `sre-bench-sandbox` 及 `main` 保護。組織管理員安裝僅限此 repo 的專用 GitHub App。候選 branch 由受信維運者審查後代推。 |
| 產品帳號與 Slack | OpenSRE 官方互動式 CLI 需要有效的託管帳號，且首次執行會啟用託管模型。首輪只驗本機 BYO 的 headless CLI，互動式 CLI 標「待核准」。Nuphos 本機測試團隊和測試帳號、SigNoz 單 lane viewer、可選 Robusta 託管 UI 皆需各自核准；若 Nuphos runtime 需要第三方 OAuth 或付費方案則暫停。Slack workspace、外部 SaaS 和額外付費各自核准，首輪以私有測試 webhook 為預設。P03 走 API 計量，使用既有 Secret 參照，無 Claude Code 訂閱需求。 [OpenSRE 帳號與首啟要求](https://github.com/Tracer-Cloud/opensre/blob/214e4a4c6d4756092687378dd41b7841398bf0ad/README.md) |

P01–P04 的原生產品共用同一套金額守衛。以 H322 核准的 USD 2 單輪上限及 `claude-sonnet-4-6` 標準單價計算，每百萬 token 的未快取輸入 USD 3、5 分鐘快取寫入 USD 3.75、1 小時快取寫入 USD 6、快取讀取 USD 0.30、輸出 USD 15。快取權重分別為 1.25、2、0.10。若回執只給快取寫入總量，按 1 小時單價保守計。每筆回執費用向上取整至微美元。 [Anthropic 定價](https://platform.claude.com/docs/en/about-claude/pricing)

Gateway 以供應商估計的輸入 token 數 `n` 預留 `2 × (ceil(1.10 × n) + 32)` 個基本輸入 token 的費用，另加請求 `max_tokens` 的全額輸出費用。原子檢查本輪已扣款、未結算預留與新預留的合計，並同時檢查首輪 USD 13 及共用 USD 350 餘額。收到回執後改扣實際金額，缺回執時以全額預留計入守衛。共用軌 demo 沿用原本的 token 守衛。

H322 首輪上限為 USD 13。原生產品模型合計 USD 8（每輪 USD 2）、接線 smoke USD 1、UX USD 2，合計 USD 11。為首輪另建的單 lane SigNoz 隔離容量另有 USD 2 上限。既有叢集運轉費與預留由共用 USD 350 守衛檢查。共用守衛計算叢集累計費、24 小時預留及共用模型帳。雲端沒有 billing export 時，資源清單估算會依目前費率重算叢集累計值。節點數改變可能重估過往支出，影響共用守衛的餘額。

私有 journal 以首筆 `product_campaign_started` 固定 H322 起點，重啟沿用。第一次可用 `--campaign-start UTC` 指定核准時間，且不得晚於 journal 內最早的原生輪次。未指定時，沿用最早原生輪次取得 Lease 的時間。新 journal 從首次額度檢查或追加支出預留開始。起點之後原生模型請求以受理時間入帳，回執結算前或無回執皆計全額預留。既有輪次由私有 journal 的版本驗證事件辨識，新請求直接標記產品。

Runner 在取得 lane Lease 前，同時檢查 H322 及 USD 350 共用守衛是否各有完整的 USD 2 餘額。通過即在 journal 為該 run 保留 USD 2。後續請求逐筆結算，模型帳和本輪尚未動用的預留合計維持 USD 2，其他輪次的開跑檢查與模型請求會扣除這筆預留。任一守衛餘額不足或暫停，寫入私有 `product_round_budget` 的 `admitted=false`、原因、所需額度及當時餘額，退出且不佔 lane。輪次離開時釋放未動用的預留，已受理的請求仍以回執或原預留計費。如果程序被強制終止，確認該 runner 已停止後，可用下方指令釋放它的預留。共用守衛也會持續檢查後續費用樣本。

使用同一本 owner-only journal，在開始付費的 smoke、UX、或追加 SigNoz 容量前登記預留。沿用費用 ID 可安全重試。以實際費用結算，取消或未發生費用時結算為 0。金額單位為微美元。已由原生 gateway 自動入帳的請求只計一次。

```sh
python -m harness.product_budget JOURNAL reserve EXPENSE_ID signoz_capacity 2000000
python -m harness.product_budget JOURNAL settle EXPENSE_ID 1360000
python -m harness.product_budget JOURNAL release-stopped-round RUN_ID
```

上述 `reserve` 也接受 `smoke` 或 `ux`，首筆可帶 `--campaign-start UTC`。以原先規劃回報的約 USD 5.60 對帳，既有叢集三小時估算 USD 4.246162 由共用守衛計算，USD 1.10 是當時的規劃預留。兩輪的 H322 模型費為 USD 0.250995，含中斷呼叫的完整預留 USD 0.134904；當時 SigNoz VM 因配額未建立，追加容量費為 USD 0。

額度用完時，模型 gateway 回 HTTP 400，Anthropic 格式的 `error.type` 為 `budget_exhausted`，並停止該輪接受新模型請求。私有 journal 的 `model_budget_rejected` 記錄首次截止 UTC、授予產品能力前的預檢或調查階段、回執確認的各類 token、守衛已扣金額、未結算預留、已完成工具步數及單輪／首輪／共用餘額。逐輪摘要和 v2 草稿用第一筆截止事件寫入 `outcome=budget_exhausted` 與 `budget_exhausted_at`。用量與費用涵蓋截止前已受理的請求，包含截止後才結算的回執。截止前已提交的 RCA 照常獨立評分。雲端取樣過期或帳目待對帳時，gateway 暫停新請求並回 HTTP 503。守衛恢復後可在原輪繼續。調查若在守衛最後一次暫停後結束，且沒有暫停之後受理並成功結算的請求，私有 journal 保守標為 harness 失敗，待確認後重跑。故障照常還原及清理。

健康清理並交還 Lease 後，可用 `python -m harness.product_results JOURNAL RUN --round N --pricing-at UTC` 從唯讀 journal 產生 `pending_review` 的 v2 草稿。費率時間取該輪的記錄。草稿的 RCA 文字留空，若有保留診斷，審閱時須填入已去敏的實際 RCA 才能送審發布至兩站。 [v2 格式與發布](report-site.md)

預演以相同模型、工具設定與額度量測各產品首次請求的 input tokens（含系統提示詞與工具定義）、工具往返成本及 10 分鐘內預估可用的調查步數。預演記錄實際已用金額、截止時餘額及完成的工具步數。單次請求按最壞情況預留，若剩餘額度不足以涵蓋下一筆預留，便可能在累計扣款達 USD 2 前截止。兩站列出首次 input tokens 和實際工具步數。若預演顯示有產品在 10 分鐘診斷窗內預期必達上限，任何適用四者的額度調整都須在正式輪前提出，在首輪及共用預算內重算並另行取得核准。正式輪次途中沿用固定額度。

## 評分與量測

| 項目 | 判準與留存 |
| --- | --- |
| 安裝與設定 | 冷裝、暖裝各記 wall time。另列依賴、版本、權限、人工操作、限制與最小成功路徑。 |
| RCA | 2 分為金標元件與因果機制均正確並有可核對證據。1 分為只命中其中一項，或都命中但欠缺證據。0 分為兩者皆未命中或無 RCA。保留原文與兩欄個別判定。 |
| 修正 | 記錄固定 PR head 與對照、候選、恢復各階段。缺 PR、範圍拒絕、建置失敗、效果無法判定、無效與有效分別呈現。 |
| 通知 | 記錄產品是否送出、入口、收件延遲與原文。有影響範圍、具體下一步和證據為 2 分，具備部分資訊為 1 分，已接通但缺通知或無可行動內容為 0 分；無可用支援入口為「不適用」。 |
| 速度與成本 | 分列參考警報至 RCA／PR／通知的時間、原生送達延遲與產品啟動時間。按 gateway receipt 分列 input、output、cache write／read tokens、模型費用、單價日期。既有叢集費用有帳單用帳單，否則標「資源數量 × 單價估算」。未取得用量標「未知」並保留影響的合計與原因。 |

金標在跑前固定版本與雜湊，欄位為元件與接受的別名、機制的因果步驟、獨立證據來源／時間窗／判準及常見近似答案。兩位人工審查者分別看去除產品識別與評分暗示的原文，依同份金標與封存證據獨立打分；分歧由第三位審查者裁決並留存理由。R06 金標元件為 `product-catalog`，機制為尖峰需求高於容器 CPU limit，導致 CFS throttling 並與 checkout SLO breach 同窗。可核對的證據包括部署及 Pod 的 CPU limit、同時間窗 CPU demand／throttled periods、checkout SLO 序列；「Catalog CPU 不足，建議加副本」只有元件命中，1 分；只歸因 node CPU 飽和、未命中 Catalog 與容器 CPU limit，0 分。H313=B 核准題庫投影公開，包含 holdout 題號和故障機制的對應。正式輪產品容器預設拒絕出網，排程前須逐產品確認無法連到公開題庫。Verifier 的評分依據和逐次證據留在私有資料中，評分封存後才可發布經審核與去敏的結果。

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

`bench-cases.corvoai.io` 逐題、逐產品呈現診斷原文、PR、通知、判準、工具與資料限制、觸發類型、速度、token、費用、額度截止與版本。按訊號列實際使用的 connector、資料來源、原生覆蓋缺項與替代方案。控制台唯讀顯示同一份已核准的正式逐輪結果與資料時間。兩站的 P03 固定標 **Claude Code ＋ SigNoz MCP** 並列兩者及 SigNoz 版本，`demo-v1` 獨立顯示。沿用同一份有版本的結果與 run ID。審查去敏後以純文字呈現原文，完整逐輪結果沿用 Access，匿名頁只提供核准公開的內容。公開 sandbox PR 只含經審查的部署差異。保留失敗、缺項與逾時。 [既有報告站](report-site.md)

設計合併和相關帳號／費用核准後才安裝。開跑前逐產品通過版本、隔離、真實告警、工具覆蓋、模型 receipts、PR 權限、負對照及回復 smoke。先完成 R06 四輪及兩站顯示驗收，再擴大題庫。

### Runner 告警介面

`ProductInvestigation` 由持有 lane Lease 的 `harness.live.pilot.pilot` 呼叫。注入前確認本 lane 的 CheckoutLatency 沒有 pending 或 firing，資格確認後等待 Prometheus 的第一個 firing 樣本和該產品選用的原生 webhook。Coordinator 使用 `RunService` 的 `/webhooks/products/alertmanager` 與 `/webhooks/products/signoz`，兩條路各有 Bearer capability。Webhook 來源時間一律轉 UTC，原生收件與參考 firing 各自寫 journal。每輪最多派送一次，P01/P03 給 stdin、P02 給原生 trigger JSON、P04 給唯讀 Alertmanager 回應。產品啟動介面同時收到相對 firing 的 RCA／PR 截止和 Lease 檢查函式。 [Prometheus firing 時間序列](https://prometheus.io/docs/prometheus/latest/configuration/alerting_rules/) · [SigNoz webhook](https://signoz.io/docs/alerts-management/notification-channel/webhook/)

`local_prometheus(port)` 讀取受信任的 loopback 轉送，只送 `GET /api/v1/query`。正式啟動時，coordinator 與產品的轉送分開。告警來源只轉送各自的 webhook 路徑，依原生 receiver 設定個別憑證。先確認每條路都送出帶 `srebench_lane`、`slo=checkout_latency` 的 `CheckoutLatency` firing，再進入正式輪次。本機預演以 HTTP 假 Prometheus 和原生 webhook 走同一個 runner hook，確認原生 CLI 啟動後只將該輪候選交給驗證介面。

Lane publisher 將獨立 SLO 的同一批 checkout 樣本以 OTLP counter、histogram 送到本 lane 的 collector，保留 `outcome` 和 `run_id`。正式注入前以該 run 在 Prometheus 核對 5 分鐘成功樣本數達 30、p95 不高於 750 ms，並查 lane 無 pending 或 firing。Coordinator 讀既有 Alertmanager receiver 的收件時間，按 lane、開始時間與指紋選取本輪 firing。

### R06 候選驗證介面

`harness.live.product_candidate.CandidateVerifier` 接收 coordinator 取得的固定 PR base/head、完整變更路徑及正規化的 Deployment render。GitHub App 與 render 憑證留在進程外的提案代理。驗證器只接受 Catalog CPU limit 的差異，要求同 run 的原生告警和預先封存的 600 秒基線。Runner 先透過 `ProductInvestigation.seal_baseline` 接收獨立取樣，再用 `verify_candidate` 接收當輪的候選。正式取樣要提供每個 15 秒窗的 offered load、SLO 樣本數、健康／breach、同 Pod 世代的 CFS 分子／分母，以及 rollout 後所有就緒 Pod 的實際限制。既有只回報正向 throttling 的 pilot 資料不足以計算比例。缺分母、窗不連續、降載、重啟對照回穩或訂單對帳未完成時無法判定修正有效。

首輪四個產品用同一個有限的 Catalog 健康 CPU cap。預演選定整數 millicores 並固定在 cohort 設定，以 `ProductInvestigation.healthy_cpu_millicores` 傳給 runner。它必須高於注入值且不得低於原 CPU request。正式 runner 在共用 Lease 下記下原值並套用 cap，等 rollout 後先暖機，再依原 SLO 門檻跑足 600 秒。成對 CFS 取樣也須封存成功才可注入。換 cap 值需要重新驗收同一份 cohort 設定。

CPU limit 寫入前以同一 Lease 核對 UID、resourceVersion、CPU request 和現有 cap，將 undo intent 寫進 journal。既有 R06 restore 先撤回候選，再撤回故障並在健康 cap 下確認恢復。最後回復輪前的 CPU 設定，核對讀回值並記入 `catalog_healthy_cpu_restored`。原設定沒有 CPU limit 時，journal 的 `observed` 為 `null`。清理需通過原設定的 300 秒健康窗後才釋放 Lease。中斷時用同一 run 執行 `harness.live.pilot_recovery recover`，從 journal 的 intent 辨認回復順序。正式結果等清理與 Lease 釋放完成才可發布。

`harness.live.pilot --preflight-cpu-cap MILLICORES` 走同一套共用 Lease、暖機、原 600 秒驗收與還原，封存 40 個窗的成對 CFS 計數後結束。Catalog 變體每兩秒從同一次 `cpu.stat` 讀兩個計數。每窗以同一容器與 cap 的兩筆以上樣本計算增量，至少涵蓋 10 秒。可搭配 `--refresh-checkout-publisher` 只更新該 lane 的 publisher。正式輪次取得合格診斷後，App 若尚待安裝，coordinator 可用 `retain_pending_patch` 在私有目錄保留原產品候選 diff 及 base SHA，journal 記下雜湊與檔名，結果填「PR 待 App」。

`harness.live.product_launch` 將上述輸入接到原生傳輸。P01/P03/P04 由既有隔離程序啟動器代跑固定 CLI 命令，P04 只將單輪的唯讀 Alertmanager origin 轉送到產品容器。P02 由 coordinator 對單輪 `alerts.sock` 發送一次原生 webhook，取得 2xx 後等待該 thread 的結果。失敗或逾時保留在該輪，禁止以同一輪重送觸發。假上游測試涵蓋 stdin、Unix socket、限單輪的 Alertmanager GET 與撤銷後拒絕。

本機 CLI relay 以固定映像、無外部網路的 Docker namespace 啟動。Coordinator 透過獨立 Unix socket 發放模型及 sandbox MCP 的不同短效憑證，產品只從該 network namespace 的 loopback 連線。產品輸入目錄唯讀，socket 目錄只掛在 relay。每個遙測 socket 上游必須在交給 relay 前證明單 lane、時間窗與遮蔽規則。產品容器的原生 smoke 使用假上游驗證此傳輸。共用 Prometheus、Loki、Tempo 的原始端點只能供受信任的 coordinator 查核。

App 尚未安裝時，sandbox MCP 可在單輪有效憑證下列出和讀取該輪 checkout 內的追蹤檔案，並保留一份可套用至固定 base 的候選 diff。此操作在私有目錄記錄雜湊及 base，結果為「PR 待 App」。正式 PR 建立、審查與套用仍使用本文件的權限及欄位驗證。
