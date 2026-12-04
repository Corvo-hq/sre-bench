# S04／S05 的 lane 整合介面

此介面供基準控制面及觀測發布端整合。正式部署前需和 infra 共用契約核對。

- lane 名稱採 `lane-01` 類型，namespace 為 `sre-bench-lane-01`。控制與觀測 ConfigMap 由 infra 預先建立，帶 `app.kubernetes.io/part-of=sre-bench` 及 `sre-bench.corvo.dev/lane=lane-01`。
- lane 專用注入身分只可讀取和更新同 namespace 的 `sre-bench-fault-control`。其 `data.profile.json` 為 `null` 或含 `run_id`、`profile`、`target`、`condition`、`intensity` 與適用時的映像 digest。消費端按已登記的具名 profile 調整本 lane 的合成服務，應記錄原始狀態並在清空時恢復。所有 CLI 呼叫應使用明確的 benchmark kubeconfig、corvo-qa context 及 namespace。
- 探針以獨立身分發布到 `sre-bench-observations` 的 `data.windows.json`。它是近期已完成、互不重疊的時間窗陣列，使用 Unix UTC 秒。每窗含 `lane`、`start`、`end`、該窗實際採樣的 SLO `measured`、其中未達標的 `breached`、經個別探針確認的 `signals`，以及業務資料恆等式的布林值 `invariants_ok`。SLO 名稱為 checkout、payment、shipping、ledger。切窗時保留足夠樣本與至少五分鐘的回復歷史。探針須有足量合成流量才列入 `measured`。探針身分從實際遙測、工作負載狀態及交易資料產生觀測。
- verifier 的 Kubernetes 身分只需讀取觀測 ConfigMap。試驗代理的證據服務也使用獨立身分和資料來源，隔離 profile、探針規則、正式種子及評分資料。
- 要套用映像型 profile，控制面需提供固定 digest 的建置及健康流量 smoke 驗證。真實 lane 驗收也須從發布的探針資料核對觸發、服務症狀與恢復。
