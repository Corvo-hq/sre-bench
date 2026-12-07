# K656 報告建置

以 Python 3 產生靜態報告。預設從版本庫的機制目錄與試跑快照重建，輸出目錄可直接用 HTTP 伺服器預覽試跑報告。正式結果的無副檔名路徑與樣式由公開代理提供。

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

題庫檔參數 `--holdout` 可省略。指定題庫時，報告取正式候選和健康對照的案號、機制、難度、合成流量與觸發條件。正式候選的輸入留在版本庫之外。H313=B 核准公開這份題目投影，包含案號與機制的對應。正式輪產品容器預設拒絕出網，正式排程前逐產品驗證無法查到公開題庫。

部署沿用 [K656 公開入口](public-access.md)，`cases_dir` 指向建置輸出。既有環境更新時，保留上次生效的發佈參數，產生並審閱 Terraform 計畫，再套用 `public-proxy` 的 ConfigMap 與滾動更新。首頁、`/pilot-report.html`、`/mechanisms.json`、`/report.css`、`/report.js` 、`/formal-cases.json` 和 `/formal-results` 一起部署。

## 正式結果

[報告站](https://bench-cases.corvoai.io/formal-results)與[控制台](https://bench-demo.corvoai.io/formal-results)共用一份靜態頁。以既有的 `public_browsing=true` 部署參數開放匿名 GET/HEAD。Cloudflare Tunnel 把控制台的正式結果頁及該頁的 CSS 送到報告代理。控制台公開首頁的「正式結果」區也從同一路徑讀取已發布的逐輪內容。寫入入口由獨立的員工操作網域處理。

盲評及去敏完成後，請 harness 交付核准公開的 JSON，再由 orch 確認發布時間。審閱公開案號、判定、RCA 全文及 PR 連結，確認文字和連結目標都可公開，並核對逐輪告警時間、用量與費用。每次提供所有已核准輪次的完整快照，保留上一份已發布快照以供回復。快照放在版本庫和站點輸出目錄之外。缺少快照時，產生「正式結果尚未發布」頁。原始評分資料、verifier 的 gold label、執行歷程、遙測與個資勿放入公開快照。

格式範例使用合成內容。

```json
{
  "schema_version": 2,
  "status": "approved",
  "published_at": "2026-12-07T10:00:00Z",
  "results": [
    {
      "product_id": "opensre",
      "case_id": "R06",
      "diagnosis": "correct",
      "repair": "not_attempted",
      "rca": "已核准公開的根因分析文字。",
      "pr_url": null,
      "round": 1,
      "outcome": "submitted",
      "completed_at": "2026-12-07T09:40:10Z",
      "timing": {"rca_ms": 71234},
      "usage": {
        "input_tokens": 20000,
        "output_tokens": 300,
        "cache_write_tokens": 0,
        "cache_read_tokens": 500,
        "usd_micros": 123456
      },
      "pricing_at": "2026-12-01T00:00:00Z",
      "missing_reasons": {}
    }
  ]
}
```

- `product_id` 使用 `opensre`、`nuphos-claude`、`signoz-agent` 或 `holmesgpt`。每一產品、公開案號及輪次組合一筆。同一產品與案號的多輪使用不同的正整數 `round`（上限 1,000,000）。案號使用機制目錄 ID 或已核准公開的 `case_` 加 32 位小寫十六進位數。
- `diagnosis` 使用 `correct`、`incorrect` 或 `not_scored`。`repair` 使用 `verified`、`failed`、`not_attempted` 或 `not_scored`。
- `outcome` 使用 `submitted`（已提交 RCA）、`no_rca`（未產出 RCA）、`rca_timeout`（診斷逾時）、`trigger_failed`（告警觸發失敗）或 `budget_exhausted`（額度截止）。額度截止輪次必填 `budget_exhausted_at`。用量與費用涵蓋截止前已受理的請求，包含截止後才結算的回執。截止前已提交的 RCA 和判定照常顯示。其餘輪次省略截止時間。
- `rca` 是核准公開的產品原文（純文字，最多 8,000 字元）。`submitted` 必填。`rca_timeout` 只有在實際收到逾期 RCA 且有 `timing.rca_ms` 量測時才可附原文。`no_rca` 和 `trigger_failed` 須省略 RCA 或填 `null`。缺 RCA 時，`diagnosis` 填 `not_scored`，`timing.rca_ms` 填 `null`，網站顯示「無 RCA」。未命中的已提交 RCA 會顯示判定及原文。
- `pr_url` 可為 `null`，或無查詢參數及片段的 `https://github.com/OWNER/REPO/pull/NUMBER`。建置拒絕未列出的欄位。輸入與產生的正式頁各限 384 KiB，以保留既有 ConfigMap 的空間。
- `completed_at` 是輪次結束時間。`timing.rca_ms` 是共同參考 SLO 告警首次 firing 至首次 RCA 的毫秒數，上限 86,400,000。未取得參考 firing 或 RCA 時填 `null`。
- `usage` 依 gateway journal 的 `model_receipt` 分列輸入、輸出、快取寫入及快取讀取的 token 數。`usd_micros` 加總 gateway 以供應商用量和 `PRICES` 算出的 `usd_micro`（1 USD = 1,000,000 微美元）。缺少回執而無法確認合計時，受影響的值填 `null`。各值只接受上限 1,000,000,000 的非負整數或 `null`。
- `missing_reasons` 為每個值是 `null` 的量測提供一項原因。使用完整欄位名稱作鍵，例如 `{"timing.rca_ms": "rca_timeout", "usage.output_tokens": "upstream_interrupted"}`。已量得的欄位（包含零）省略原因，全數已知時填 `{}`。兩站在每個缺值旁顯示「未知」及原因。
  - `timing.rca_ms` 允許 `no_reference_alert`、`no_rca`、`rca_timeout`、`trigger_failed` 或 `budget_exhausted`。
  - `usage.*` 允許 `receipt_missing`（缺用量回執）、`upstream_interrupted`（上游中斷、無用量回執）、`rca_timeout`、`trigger_failed` 或 `budget_exhausted`。
  - 缺值原因為 `rca_timeout`、`trigger_failed` 或 `budget_exhausted` 時，須與該輪的 `outcome` 相同。只有缺 RCA 時可用 `no_rca` 原因。
- 時間均須使用 UTC RFC 3339。輪次結束時間不得晚於發布時間，額度截止及費率時間不得晚於輪次結束。費用有值須附 `pricing_at`（gateway 採用的 `PRICES` 版本日期），網站顯示 UTC 日期。費用未知且無費率記錄可填 `null`。
- 正式 v1 快照仍可建置，新增量測顯示「未知」。Demo 接線摘要維持 v1。

demo 接線摘要同樣使用 `schema_version`、`status`、`published_at`、`results` 的核准快照格式。每筆 `results` 有四個欄位。

- `product_id` 使用上列產品 ID，`status` 使用 `completed` 或 `failed`。
- `observed_at` 和兩種快照的 `published_at` 都使用 UTC RFC 3339，例如 `2026-12-07T10:00:00Z`。摘要 `summary` 最多 1,200 字。demo 輸入與產出的 JSON 各限 128 KiB。

建置時沿用 [遙測去敏規則](../infra/telemetry_redaction.py) 檢查 RCA、PR 網址和 demo 摘要全文，另檢查 lane 標籤、sre-bench 內部資源名稱、叢集 DNS（含 .svc 和 .internal 短名）、10.x 內部 IP、題號及注入標籤與目錄中的 profile 名稱。Profile 名稱的連字號和底線視為同一種分隔符。命中會中止建置，錯誤只列出列號、欄位和規則類別。把稿件退回修訂與審閱後重建。已核准案號可放在正式結果的 `case_id` 欄位。

在新的輸出目錄建置，保留現行已核准的試跑、題庫與 demo 摘要。確認兩站將使用同一份快照。

```sh
scripts/public-cases.py "$staging_cases_dir" --pilot-snapshot "$reviewed_pilot_snapshot" \
  --holdout "$existing_approved_suite" --formal-results "$approved_public_export" \
  --demo-results "$approved_demo_export"
```

省略 `--demo-results` 會產生空摘要。Terraform 在 plan 核對建置器產生的 `result-checksums.json`，以攔截手改或漏更新的結果檔。部署和回復都使用完整建置輸出目錄。

以現行 `k656/public` 設定規劃 Terraform，保留既有 Access policy、DNS、lane 設定與 worker digest。新版控制台映像包含正式結果連結與逐輪檢視。因為控制台與 worker 共用 Pod，更新映像前先確認沒有執行中的 demo，請 orch 保留操作驗收時段。計畫應只更新靜態 ConfigMap、代理與控制台部署。若環境尚未有 Tunnel 的正式結果路徑，計畫也會新增該路徑。之後只更新快照時，沿用原映像與 Tunnel 設定。驗收有誤就以先前的部署設定和靜態快照回復。驗收清單見[公開入口](public-access.md#正式結果驗收窗口)。
