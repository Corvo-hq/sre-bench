# K656 報告建置

以 Python 3 產生靜態報告。預設從版本庫的機制目錄與試跑快照重建，輸出目錄可直接用 HTTP 伺服器預覽。

```sh
scripts/public-cases.py .orch/report-preview
python3 -m http.server 8906 --bind 127.0.0.1 --directory .orch/report-preview
```

[機制目錄](../report/data/mechanisms.json)取自 [harness PR #2](https://github.com/Corvo-hq/sre-bench/pull/2) 的 `harness/s04-s05` 分支，固定於 commit `cffba06`。[試跑快照](../report/data/pilot.json)以 `k656-pilot-report.json` 的日誌和[同一 commit 的試跑表格](https://github.com/Corvo-hq/sre-bench/blob/cffba0617c79ae6c251912e8eb3df3d1fb6450db/docs/pilot-report.md)合併。資料截點取現有紀錄時間，預算樣本有自己的盤點時間。

首頁進度以「至少一筆完整通過」計算機制數。階段圖表和題卡以實際試跑紀錄為單位，首次執行與每次補跑各計一筆。完整通過需要健康基線、注入後的機制訊號與服務超標出現在同一觀測窗、還原、恢復驗收、訂單核對和清理。四款產品的正式評分尚待實測。

## 更新資料

以下指令讀取既有資料並重新建站。`pilot_json` 指向已匯出的事件陣列，`pilot_markdown` 指向已完成彙整的報告，用來補足事件匯出之後的試跑與費用樣本。需要改用另一版機制目錄時傳入 `--catalog /path/to/mechanisms.json`。

```sh
scripts/public-cases.py "$cases_dir" \
  --pilot-json "$pilot_json" --pilot-markdown "$pilot_markdown" \
  --holdout "$SRE_BENCH_CACHE/sre-bench-holdout/suite.json"
```

想保留本次試跑快照供版本審閱，可在同一指令加 `--write-pilot-snapshot report/data/pilot.json`。題庫檔參數 `--holdout` 可省略，預覽就只顯示機制和試跑紀錄。指定題庫時，報告僅取正式候選和健康對照的案號、機制、難度、合成流量與觸發條件。正式候選的靜態產物放在版本庫之外，交由 Access 保護的入口供團隊瀏覽。

部署沿用 [K656 公開入口](public-access.md)，`cases_dir` 指向建置輸出。既有環境更新時，保留上次生效的發佈參數，產生並審閱 Terraform 計畫，再套用 `public-proxy` 的 ConfigMap 與滾動更新。首頁、`/pilot-report.html`、`/mechanisms.json`、`/report.css`、`/report.js` 和 `/formal-cases.json` 一起部署。
