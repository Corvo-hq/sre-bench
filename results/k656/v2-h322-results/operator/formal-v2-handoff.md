# K656 正式結果 v2 交接

格式依 sre-bench main `7085465ad7f4a3a76b0ee7ca867538958658dc99`（#23）的 `docs/report-site.md`。建置器、規格與 14 項測試的檔案雜湊已與 main 核對。這兩輪草稿以當時的 `formal_v2_draft.py` 從唯讀 journal 產生，`completed_at` 以該輪正式 Lease 釋放的 UTC 時間為準。`rca_ms` 由共用參考告警首次 firing 到保留第一個 RCA 計算。以每筆模型 reservation 與 receipt 的配對確認完整性。缺回執時在各受影響數值填 `null`，並在 `missing_reasons` 記錄原因。可確認的小計與預算守衛保留額只留在私有維運紀錄。

後續草稿用 PR #25 head `8c4fcd79172565a16c2bad1b14ae95c8fb62418d` 的 `python -m harness.product_results JOURNAL RUN --round N --pricing-at UTC`，由首次守衛截止事件帶入 v2 欄位及截止前回執。兩筆原輪草稿維持原判定。

OpenSRE 第一輪已有正式告警及獨立 verifier 的合格事件。產品有一筆上游呼叫中斷，這輪未取得 RCA，也沒有候選修正。v2 快照以 `no_rca` 表示結果，量測缺值顯示「上游中斷，未取得用量回執」。保留原輪交由評分者判定是否有效。OpenSRE 的較早輪次未完成正式產品告警與啟動，個別留在私有嘗試紀錄。

HolmesGPT 第一輪也由正式 SLO 告警啟動，故障窗的原生遙測通過取證檢查。CLI 以代碼 1 結束，未保留 stderr、RCA 或候選修正，無法確定退出原因。三筆模型請求均有回執，合計 5 個未快取輸入、1,172 個輸出、21,612 個快取寫入、40,396 個快取讀取 tokens，模型費用 USD 0.110760。沒有確認額度截止的證據。回復後 516 筆訂單全部對帳，Catalog 原 CPU 設定已還原，清理後連續 300 秒健康窗通過，lane-01 的 Lease 於 08:45:06 UTC 釋放。

`../formal-results-v2-review.json` 收錄兩個正式 R06 輪次。兩列已用 main 建置器的驗證與本機渲染核對。兩輪均無 RCA，故告警至診斷耗時保留「未知（未產出 RCA）」。H322 模型守衛的保守支出合計 USD 0.250995，含 OpenSRE 缺回執的 USD 0.134904。該保留額只計入守衛，公開欄位仍是未知。

草稿的 `status` 為 `pending_review`，建置器會拒絕直接發布。等有效性審查、RCA 盲評與去敏完成、orch 批准對外後，將所有已核准結果列合併，設定正式 UTC `published_at`，再用 main 建置器驗證。控制台與報告站使用同一份核准快照。留存上一份快照、建置器 head 與產出校驗值供回復。

## HolmesGPT 有效性覆核

HolmesGPT 原輪暫不計分。相同固定映像與 runner 設定的本機對照可完成 RCA，也能用單輪 token 預留拒絕重現退出碼 1。原輪沒有第四次請求或 stderr，原因仍未知，額度截止欄位留空。詳見 `holmes-offline/triage.md`。OpenSRE 依原交接送評分。維運通知叢集後來新增 Metoro，重跑任何正式輪前須先經 orch 核准並記錄這項環境差異。
