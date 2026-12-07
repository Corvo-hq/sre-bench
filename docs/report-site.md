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

## 兩站共用正式產品結果

協調器封存輪次與原始結果。確認 lane 已清理、Lease 已釋放、完成盲評與去敏審查後，將經核准的正式逐輪結果整理為 `version: 1` JSON。檔案頂層包含 `version`、`reviewed_at`（UTC）和 `runs`。將成功、失敗與逾時的輪次一併納入。未取得用量用 `null` 並填 `usage_note`。已知模型費用以整數美元百萬分之一記錄，填寫 `pricing_at`。P03 同時填 Claude Code、SigNoz MCP 與 SigNoz 版本。欄位格式與測試樣例可在結果載入器與測試找到。 [結果載入器](../scripts/product_results.py) · [合成測試樣例](../tests/test_product_publication.py)

```sh
scripts/public-cases.py "$cases_dir" --pilot-snapshot report/data/pilot.json \
  --product-results "$SRE_BENCH_CACHE/reviewed-product-results-v1.json"
```

省略 `--product-results` 會產生空白正式結果。指定時只接已審查可發布的正式輪次，私有 sandbox PR 僅接受該 repo 的 PR URL。診斷與通知原文作純文字顯示。完整資料和共用顯示程式進入 Access 保護的 `public-proxy` ConfigMap。報告站呈現全部已發布輪次，控制台掛載同一份檔案，呈現每個產品最新一輪與相同資料時間。部署時確認報告站、控制台各自需要 Access，並在兩站比對至少一筆 run ID、根因、用量和 PR 結果。控制台的 demo-v1 接線區維持獨立。
