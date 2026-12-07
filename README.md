# sre-bench

AI SRE 實測基準的合成試跑環境。

## GCP 基礎建設

1. 執行 `scripts/provision.sh prepare` 啟用 API、查配額並建立專用網路、Artifact Registry 與節點帳號。腳本會辨識並清理本次 API 啟用建立的空 `default` VPC，並依 H301 A 補上專用節點帳號的角色。部署身分須能將該帳號附掛至 GKE。
2. 執行 `scripts/budget.sh` 設定標籤篩選的預算與 Pub/Sub 通知。重跑會使用工作快取的收據，也可用 `SRE_BENCH_BUDGET_ID` 指定同一資源。
3. 執行 `scripts/provision.sh cluster` 建立私有叢集、兩個單節點 lane 池與共用系統池，並設定每日維護時段。
4. 用 `scripts/cost-report.sh --inventory` 查估價與專用叢集、Registry。

部署指令使用 `corvo-qa` 及專用 kubeconfig。可用 `SRE_BENCH_CACHE` 和 `SRE_BENCH_KUBECONFIG` 指定路徑。設計取捨和標記範圍見 [決策紀錄](docs/decisions.md)。

## 部署與驗證

部署使用 Helm 3、kubectl、Python 3 與 PyYAML。主機保留 chart 快取和驗證輸出即可，服務及 Locust 都在 GKE 執行。

```sh
scripts/deploy.sh lanes
scripts/deploy.sh observability
scripts/baseline.sh --lane lane-01 --seconds 600
scripts/baseline.sh --lane lane-02 --seconds 600
scripts/verify-observability.sh
```

`scripts/deploy.sh observability` 會先建立並等待專用觀測節點池。`scripts/deploy.sh lanes` 會安裝並驗證 lane admission。既有環境在雙 lane 停排窗口依[遷移步驟](docs/contracts.md#lane-節點隔離)處理。試跑與正式跑啟動前先核對[維護排除](docs/contracts.md#gke-維護窗口)。兩個 lane 可平行驗證。Namespace、入口、告警與遙測欄位見[共同契約](docs/contracts.md)，實測見[健康基線](docs/baseline.md)與[觀測驗收](docs/observability.md)。依 [K656 pilot 接線](docs/pilot-infra.md)部署 Cloud Build、私有 HTTPS 與唯讀觀測後，執行 `scripts/verify-review.sh` 驗證 lane 的實際身分及網路權限。

公開入口依 [K656 公開入口](docs/public-access.md)分階段發布與回收。試跑資料與本機預覽方式見[報告建置](docs/report-site.md)。

試跑結束後，先回收已發布的公開入口，再審閱 Terraform destroy 計畫，再執行 `scripts/teardown.sh --confirm-k656`。腳本會先回收兩個 Gateway 和 Terraform 管理的資源，再刪叢集及專用的網路、帳號和 IAM。加 `--delete-registry` 可刪除專用 Registry。最後一筆費用核對完成後 30 天內清理保留資源，見 [結案保留期限](docs/decisions.md#k656-結案保留期限)。

## Harness 本機驗證

```sh
export UV_PROJECT_ENVIRONMENT="$HOME/.cache/corvo-srebench/k656-venv"
export SRE_BENCH_TEST_DIR="$HOME/.cache/corvo-srebench"
mkdir -p "$SRE_BENCH_TEST_DIR"
uv sync --locked --no-install-project
uv run --no-sync python -m harness validate
uv run --no-sync python -m unittest discover -s tests -v
```

`harness.runner.Runner` 使用 lane lifecycle client、獨立 verifier、agent session 和模型 gateway。共同軌可重播相同證據，原生軌經統一告警啟動，oracle 使用同流程量測無代理自然恢復。

`python -m harness schedule --pilot --seed <排序種子> <私人案例檔> lane-01 lane-02` 可在受控執行端產生排程。此命令輸出不透明案號及 run 分派，選案、注入與評分使用獨立權限管理的私人資料。用 `python -m harness ingest-alerts --help` 匯入私有告警紀錄，用 `python -m harness export-review --help` 匯出盲審 CSV，用 `python -m harness.analysis --help` 重算配對統計。

## Lane 接線

```sh
uv run --no-sync python -m harness readiness \
  --kubeconfig "$HOME/.cache/corvo-srebench/kubeconfig" \
  --context gke_corvo-qa_asia-east1-b_sre-bench-k656 lane-01 lane-02
```

這項唯讀檢查列出缺少的受管 ConfigMap。四組產品目前提供 adapter stub，模型 gateway 以假上游通過測試。

`harness.live.maintenance` 在共用 Lease 下安裝 lifecycle、獨立觀測發布器及私有依賴代理。每條 lane 由 `harness.live.evidence` 唯讀觀測入帳、核心計數器與服務事件。`harness.cloud_cost` 將 GCP 資源估算送入共用 journal。

`harness.live.pilot --help` 提供單輪試跑，`harness.live.pilot_queue --help` 依預先排定的條件執行。`harness.live.variant` 產生供 K656 Cloud Build 使用的來源。發動故障前，每個指定 digest 都必須通過同一次執行的 600 秒健康基線。還原後以同一次執行再驗 300 秒健康。操作方式、真實資料及判定見 [共用 Lease 切換](docs/demo.md#切換到共用-lane-lease)、[試跑協定](docs/pilot-protocol.md)及[逐次報告](docs/pilot-report.md)。
