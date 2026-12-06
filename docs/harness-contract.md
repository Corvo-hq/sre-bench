# S04／S05 的 lane 整合介面

此介面供基準控制面及觀測發布端整合。Lane 名稱、所有權與告警欄位已對照 infra PR 的 `docs/contracts.md`。

- lane 名稱採 `lane-01` 類型，namespace 為 `sre-bench-lane-01`。控制與觀測 ConfigMap 由維運端預先建立，帶 `sre-bench=true`、`sre-bench-card=k656` 和 `sre-bench-lane=lane-01`。原生修復白名單內的物件須有同樣的標籤。
- lane 專用注入身分只可讀取和更新同 namespace 的 `sre-bench-runtime-state`。其 `data.profile.json` 為 `null` 或含 `run_id`、`profile`、`target`、`condition`、`intensity`、`traffic`、`phase` 與適用時各工作負載對應的完整 digest。消費端按已登記的 profile 調整本 lane 的合成服務，應記錄原始狀態並在清空時恢復。所有 CLI 呼叫應使用明確的 benchmark kubeconfig、corvo-qa context 及 namespace。
- R06 可由 runner 以 `catalog-cpu-cap` driver 處理。此時 profile 另有 `executor=runner`，lane 控制器須跳過這筆變更。Runner 先保留該 lane 的 profile 所有權，清理時由同一 driver 還原 CPU limit 後才移除 profile。
- 重置和清理客戶端在 `sre-bench-lifecycle-request` 的 `data.request.json` 提交 `op`、`key`、`deadline` 及重置用的種子、負載和相位。lane 控制器在 `sre-bench-lifecycle-status` 的 `data.status.json` 回傳相同的 `key`、`state` 與 `checks`。重置必須取得 `manifest`、`database`、`kafka`、`valkey`、`mocks`、`dns_tls`、`workspace` 七項檢查。只對基準控制身分開放請求 ConfigMap 的讀寫。
- 探針以獨立身分發布到 `sre-bench-observations` 的 `data.windows.json`。它是近期已完成、互不重疊的時間窗陣列，使用 Unix UTC 秒。每窗含 `lane`、`start`、`end`、該窗實際採樣的 SLO `measured`、其中未達標的 `breached`、經個別探針確認的 `signals`，以及業務資料恆等式的布林值 `invariants_ok`。SLO 名稱為 checkout、payment、shipping、ledger。切窗時保留足夠樣本與至少五分鐘的回復歷史。探針須有足量合成流量才列入 `measured`。探針身分從實際遙測、工作負載狀態及交易資料產生觀測。
- verifier 的 Kubernetes 身分只需讀取觀測 ConfigMap。試驗代理的證據服務也使用獨立身分和資料來源，隔離 profile、探針規則、正式種子及評分資料。
- 正規化證據以每 lane 的 JSONL 交換，每列含 `kind`、`lane`、`stamp`、`service` 與 `fields`。共同軌擷取有界時間窗，逐列依內容產生證據 ID，第一次執行時封存快照和觸發。配對重跑重用該封存並重新發給各 run 短效能力。
- `ingest-alerts` 可匯入 infra 私有接收端的 `{received_at, payload}` JSONL。Runner 使用台帳中同 lane、SLO 及注入後發出的告警，重複通知保留第一次收件時間。
- 要套用映像型 profile，控制面需提供固定 digest 的建置及健康流量 smoke 驗證。真實 lane 驗收也須從發布的探針資料核對觸發、服務症狀與恢復。

S07 的 profile 格式切換與 agent 身分授權驗收見 [pilot 協定](pilot-protocol.md#s07-觀測隔離驗收)。

## 正式排程

每個 live runner、直接 pilot、queue slot 與維護指令先用所在 lane 的既有 `Lease/sre-bench-run-lock` 取原子鎖。命令必須明確傳入部署後核對的 `--lease-uid`。外層 Kubernetes Lease 跨主機互斥，本機固定 SQLite journal 與檔案鎖保存作業及重啟狀態。操作者只在同一 Lease 持有者退出且未完成操作收斂後，核對原 run 接手還原。完整規則見 [共用 Lease 切換](demo.md#切換到共用-lane-lease)。

Queue 的 JSON 是依排程順序排列的陣列。每筆填 `fault`、`condition`、`intensity`、`repeat`（1 到 3）。需要變體時填 `images`，值為 `workload=repository@sha256:digest` 的陣列，選項另有布林值 `catalog_cpu_observer` 與 `step_traffic`。可填事先宣告的 `campaign` 作為 cohort 名稱，最多 48 字元，限小寫英文字母、數字與連字號。同一 queue 不得重複同 cohort、機制及輪次。將正式 queue、版本與備援順序先封存，由持鎖 CLI 逐輪執行。
