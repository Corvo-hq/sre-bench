# K656 報告建置

以 Python 3 產生靜態報告。預設從版本庫的機制目錄與試跑快照重建，輸出目錄可直接用 HTTP 伺服器預覽。

```sh
scripts/public-cases.py .orch/report-preview
python3 -m http.server 8906 --bind 127.0.0.1 --directory .orch/report-preview
```

[機制目錄](../report/data/mechanisms.json)和[試跑快照](../report/data/pilot.json)一起進版控。首頁及試跑頁的主數字為實際完整通過次數除以所有取得 pilot 租約的次數。原輪次與補跑分開呈現，另列各流程的分母、完整通過與至少一次通過的機制數。資料截點取試跑事件時間，費用樣本使用自己的盤點時間。

## 更新資料

從同一份權威 SQLite journal 生成 Markdown 與網頁 JSON。原始 journal 留在受限資料目錄。

```sh
python3 -m harness.live.report "$SRE_BENCH_CACHE/k656-pilot-budget.sqlite" > docs/pilot-report.md
python3 -m harness.live.report "$SRE_BENCH_CACHE/k656-pilot-budget.sqlite" --site-snapshot > report/data/pilot.json
scripts/public-cases.py "$cases_dir" --pilot-snapshot report/data/pilot.json \
  --holdout "$SRE_BENCH_CACHE/sre-bench-holdout/suite.json"
```

題庫檔參數 `--holdout` 可省略。指定題庫時，報告取正式候選和健康對照的案號、機制、難度、合成流量與觸發條件。正式候選的靜態產物放在版本庫之外，交由 Access 保護的入口供團隊瀏覽。

部署沿用 [K656 公開入口](public-access.md)，`cases_dir` 指向建置輸出。既有環境更新時，保留上次生效的發佈參數，產生並審閱 Terraform 計畫，再套用 `public-proxy` 的 ConfigMap 與滾動更新。首頁、`/pilot-report.html`、`/mechanisms.json`、`/report.css`、`/report.js` 和 `/formal-cases.json` 一起部署。

發佈 R06 的接線實測時，為建置命令加上 `--product-results "$reviewed_results"`。輸入是單一合格事件的 JSON，含 `case_id`、`lane`、`run_id` 與四筆 `products`。每筆保留 `product_id`、`status`、`summary`、`root_cause_hit`、`elapsed_seconds`、`input_tokens`、`output_tokens`。逐筆檢查摘要及根因判定後再發布，失敗的根因和未知的 token 欄位用 `null`。

靜態報告在首頁顯示結果。建置同時輸出 `product-results.json`，由 Terraform 掛載至新版控制台的唯讀目錄，沿用 Access 由 `/api/product-results` 提供給已登入使用者。更新控制台映像前先確認沒有 demo worker 持有 lane Lease。部署只使用建置的資料，私有 journal、原始觀測與憑證留在協調程序。
