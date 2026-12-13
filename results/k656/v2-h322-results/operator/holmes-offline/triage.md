# HolmesGPT R06 退出原因排查

正式輪 `dc55680ce960438b81afda9fb0285a9d` 保留三筆用量回執、退出碼 1、無 RCA。沒有 stderr、下一次 count 或預算拒絕紀錄。三筆加總為 67,418 個等價輸入與 1,172 輸出 tokens，依既有公式反推上游三筆 count 為 19,920、20,480、21,613。當時單輪等價輸入上限為 120,000，下一筆最多可接受 count 23,871。若為 23,872，計入預留係數後即超過上限。

以相同的 HolmesGPT 映像 `sha256:4b763ba139c9e62ba0d15cc8b294aac69bf9853971b9f189073c8cfabef83916`、版本 `b213f8741f4eee52b5f1a25ef93ab160931c560c`、原生 CLI、`configure()`、loopback relay 與 gateway 規則，在本機改用合成告警、遙測、唯讀 Kube 回應和模型。重現三筆 count 與 usage，再控制第四次 count。沒有使用正式憑證、雲端模型或叢集，沒有取 Lease 或注入。

| 第四次 count | 上游生成 | 結果 |
| --- | --- | --- |
| 23,871 | 4 次 | 原生工具流程完成，解碼出 RCA。 |
| 23,872 | 3 次 | 第四次生成之前 HTTP 429，含重試共 6 次拒絕，分類為 `run_token_limit`。CLI 退出 1、無 RCA。去敏 stderr 為 4,096 bytes，私有核對確認有 429 與 rate-limit 錯誤類型。 |

固定版安裝和設定可完成診斷。單輪上限能重現正式輪的外觀，正式輪是否觸及單輪上限仍未知，留待有效性判定，暫不計分。額度截止欄位留空，OpenSRE 依原交接送評分。H322 上限維持 USD 13。維運者通報正式環境後來新增 Metoro DaemonSet，沒有查詢或變更該元件。任何正式輪的重跑須先獲 orch 核准，並把環境變更列入當輪紀錄。

從 native runner worktree 以 `PYTHONPATH=.:tests:infra/product-observation` 執行 `holmes-offline-replay.py` 可以重現。旁邊的 `23871.json`、`23872.json` 為統計摘要，SQLite 檔僅供維運診斷。
