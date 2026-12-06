# Demo 產品回應 P01–P04

四個產品使用同一輪通過資格檢查的 lane 觀測窗。coordinator 以 run ID 和 lane 篩選觀測，再從私有 HTTPS reader 取同一時間範圍的 trace。產品提示只包含 SLO、量測值和精簡 trace 欄位。四個產品使用同一個 Anthropic Sonnet 模型，走既有 harness model gateway，沿用同一本預算帳、kill switch 與 USD 350 上限。每個產品取得獨立、短效的 loopback 模型憑證，最多執行 175 秒。模型請求只轉送文字診斷欄位，產品的寫入、shell 與原生修復工具維持停用。

| 產品 ID | 固定上游版本 | 執行入口 |
| --- | --- | --- |
| `opensre` | [OpenSRE `214e4a4c6d4756092687378dd41b7841398bf0ad`](https://github.com/Tracer-Cloud/opensre/tree/214e4a4c6d4756092687378dd41b7841398bf0ad) | Headless CLI `opensre --json ask --ephemeral -` |
| `nuphos-claude` | [Nuphos `3575b08463fda1ab1a8daad7a272fd30b32ce464`](https://github.com/nuphos/nuphos/tree/3575b08463fda1ab1a8daad7a272fd30b32ce464) | Nuphos runtime 映像的 patched Claude ACP 0.74.0 和 Claude Agent SDK 0.3.336，透過本機 ACP session |
| `signoz-agent` | [SigNoz MCP `bfa8835ed77fa774b8dd55fb72775604d2620749`](https://github.com/SigNoz/signoz-mcp-server/tree/bfa8835ed77fa774b8dd55fb72775604d2620749) | MCP stdio `signoz_get_trace_details`，測試 agent 將工具結果交給模型分析 |
| `holmesgpt` | [HolmesGPT `b213f8741f4eee52b5f1a25ef93ab160931c560c`](https://github.com/HolmesGPT/holmesgpt/tree/b213f8741f4eee52b5f1a25ef93ab160931c560c) | Python `ToolCallingLLM`，使用空的 tool executor |

Nuphos 這條線驗證本機 runtime 的 ACP 回應，Nuphos SaaS 後端與對話介面另屬部署範圍。SigNoz MCP 先用私有 reader 從指定時窗選一個 trace，再以一次性的 loopback URL 和憑證取該 trace 的 span。轉接器使用預先核准的 lane、時間範圍、trace ID 與列數。其他三個產品使用同一 reader 的一批精簡 span。這個 demo 驗證回應與資料流，正式評分及所有產品身分的隔離驗收在 S07 執行。

## 安裝及啟動

使用固定 commit 的上游安裝方式。OpenSRE 和 HolmesGPT 各自使用獨立 Python 虛擬環境，SigNoz MCP 使用該 checkout 的 Go 版本建置。Nuphos 使用 runtime checkout 裡 `apps/runtime/image/claude-agent-acp` 的 package lock 執行 `npm ci`，再依同層 Dockerfile 執行 `patch-adapter.mjs`。將 Node 的 bin 加到傳入的 `--search-path`。建立本機 JSON 檔保存四個入口的絕對路徑，其中 HolmesGPT 使用其虛擬環境的 Python 解譯器。

共用 model gateway、預算帳與正式 pilot runner 隨此 checkout 一起安裝。模型 credential 由 gateway 在執行時取得。coordinator 依 [私有觀測契約](observability.md#p01p04-產品唯讀查詢) 取得固定的 CA 和觀測 credential。本機用指定 kubeconfig/context 經 loopback port-forward，叢集內可用 `--telemetry-key-file` 指向已掛載的檔案。資料查詢的 TLS 驗證使用 `--telemetry-ca`，coordinator 只將衍生資料和短效模型憑證交給產品。

由正式 pilot runner 以共用 Kubernetes Lease 執行一次 R06。等量測、還原及清理完成，runner 封存該 run 的觀測並釋放 Lease，coordinator 再從 SQLite 重放同一輪的注入窗。回應完成時間自然晚於注入，觀測內容仍是該注入窗的資料。

```sh
python -m demo_products run \
  --run-id "$RUN_ID" --journal "$PILOT_JOURNAL" --results "$PRODUCT_RESULTS" \
  --commands "$PRODUCT_COMMANDS" --kill-switch "$KILL_SWITCH" \
  --telemetry-url https://localhost:16443 --telemetry-ca "$TELEMETRY_CA" \
  --kubeconfig "$SRE_BENCH_KUBECONFIG" --context "$SRE_BENCH_CONTEXT" \
  --search-path "$PATH"
```

## 交付控制台的介面

- 啟動時機是信任的 demo worker 已記下資格判定，同時取得同一 run 的完整觀測窗。worker 可呼叫 `project_observations(run_id, lane, injected_at, breach_start, qualified_at, windows)` 取得輸入，再由背景工作呼叫 `demo_products.coordinator.analyze`。同一 run 以各產品各一筆記錄，重複交付會保留已取得的結果。
- 私有控制台後端可用 `demo_products.coordinator.records(results_path, run_id)`，或執行 `python -m demo_products results --results "$PRODUCT_RESULTS" --run-id "$RUN_ID"`。兩個入口都回傳四筆 JSON 物件。用已授權的 run ID 查詢，並沿用控制台本身的登入與 run 存取規則。
- 欄位固定為 `run_id`、`product_id`、`status`、`observed_at`、`summary`。狀態是 `pending`、`running`、`completed` 或 `failed`。時間用 UTC RFC 3339，沒有資料時是 JSON `null`。摘要上限 1,200 字元，控制台以純文字呈現。產品失敗或逾時會有通用失敗狀態。原始 trace、供應商回應或錯誤內容留在私有執行邊界內。
