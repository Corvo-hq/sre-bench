# K656 實測結果封存

K656（AI SRE 產品實測）已於 2026-12-13 停止。這個資料夾保存停止前的實驗結果，供日後查閱；不再更新。

## 資料夾

| 資料夾 | 內容 | 日期 |
| --- | --- | --- |
| `report-site/` | 報告站最終靜態檔（Opus 版，`f7e7f54`）：案例、機制與 pilot 報告頁 | 2026-12-06 |
| `pilot/` | 無 agent pilot 的報告（JSON 與中期 Markdown）及預算／事件帳本 SQLite | 2026-12-05 至 2026-12-08 |
| `demo-evidence/` | Demo 環境建置與 R06 實測窗的證據：Terraform plan／apply 紀錄、映像建置、觀測紀錄與截圖 | 2026-12-05 |
| `manual-k31/` | K31 手動重跑紀錄 | 2026-12-07 |
| `v2-h322-results/` | v2（H322）正式產品輪次：OpenSRE 與 HolmesGPT 嘗試紀錄、正式結果草稿、lane 證據、維運腳本與有效性審查 | 2026-12-07 |
| `v2-h322-env/` | v2 執行環境的建置紀錄、Grafana 映像參照與 SigNoz 啟動腳本 | 2026-12-07 |

## 處理說明

- 本機路徑中的使用者名稱改為 `[redacted]`（含 `pilot/k656-pilot-budget.sqlite` 的 4 筆 `events.payload`），其餘內容未改動。
- 未收錄：憑證與金鑰、kubeconfig、`.env`、tfvars、Terraform plan 檔、建置暫存、`__pycache__`、候選程式的 git bundle，以及標為私有的維運紀錄（`prelaunch-attempts-private.json`、盲評對照 `escrow.tsv`、`review-image-auth.log`）。
