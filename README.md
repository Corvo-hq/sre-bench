# sre-bench

AI SRE 實測基準的合成試跑環境。

## GCP 基礎建設

1. 執行 `scripts/provision.sh prepare` 啟用 API、查配額並建立專用網路、Artifact Registry 與節點帳號。腳本會辨識並清理本次 API 啟用建立的空 `default` VPC，並依 H301 A 補上專用節點帳號的角色。部署身分須能將該帳號附掛至 GKE。
2. 執行 `scripts/budget.sh` 設定標籤篩選的預算與 Pub/Sub 通知。重跑會使用工作快取的收據，也可用 `SRE_BENCH_BUDGET_ID` 指定同一資源。
3. 執行 `scripts/provision.sh cluster` 建立私有叢集並等待節點 Ready。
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

`scripts/deploy.sh observability` 會先建立並等待專用觀測節點池。兩個 lane 可平行驗證。Namespace、入口、告警與遙測欄位見[共同契約](docs/contracts.md)，實測見[健康基線](docs/baseline.md)與[觀測驗收](docs/observability.md)。依 [K656 pilot 接線](docs/pilot-infra.md)部署 Cloud Build、私有 HTTPS 與唯讀觀測後，執行 `scripts/verify-review.sh` 驗證 lane 的實際身分及網路權限。

試跑結束後，先審閱 Terraform destroy 計畫，再執行 `scripts/teardown.sh --confirm-k656`。腳本會先回收兩個 Gateway 和 Terraform 管理的資源，再刪叢集及專用的網路、帳號和 IAM。加 `--delete-registry` 可刪除專用 Registry。最後一筆費用核對完成後 30 天內清理保留資源，見 [結案保留期限](docs/decisions.md#k656-結案保留期限)。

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

`harness.live.deploy` 部署 lifecycle 與獨立觀測發布器。`harness.live.evidence` 補上對應 lane 的唯讀入帳、核心計數器與服務事件，`harness.cloud_cost` 把 GCP 資源估算送入同一份 journal。結合 `harness.live.proxy` 安裝的私有依賴代理後，可執行已接線機制的無 agent pilot。`harness.live.pilot --help` 列出執行方式，`harness.live.report <journal>` 輸出真實執行報告。各 lane 要求 10 分鐘基線和 5 分鐘恢復，故障映像試驗也用同一 digest 的基線當作 smoke。

`harness.live.variant` 由固定版本的 OpenTelemetry Demo 來源產出六種 Cloud Build context。`harness.live.variant_rollout` 在無故障 profile 時以 registry digest 準備正常流量 smoke。T22 另外用 `harness.live.cart_cache` 在 lane 建立合成購物車的租戶快取。叢集前置條件、reset 範圍與最新試跑紀錄見 [lane 契約](docs/contracts.md) 及 [pilot 報告](docs/pilot-report.md)。

依 infra 提供的專用暫存位置送出建置。`DEMO_SOURCE` 指向上游 Git checkout，`VARIANT_CONTEXT` 指向還不存在的目錄，`WORKLOAD` 可用 `checkout`、`shipping`、`product-catalog`、`payment-hop`、`accounting` 或 `cart`。如果 infra 指定專用建置身分，送出時加上其 `--service-account`。

```sh
image_substitution=$(python -m harness.live.variant "$DEMO_SOURCE" "$VARIANT_CONTEXT" "$WORKLOAD")
gcloud builds submit "$VARIANT_CONTEXT" --async --quiet --project=corvo-qa \
  --gcs-source-staging-dir "$K656_BUILD_STAGING_URI" \
  --config "$VARIANT_CONTEXT/cloudbuild.json" --substitutions "$image_substitution"
```

用 `gcloud builds describe <build-id> --project=corvo-qa` 查看狀態和 `results.images` 的 digest。建置記錄寫入 Cloud Logging。

`harness.live.observer` 在各 lane 安裝使用 `sre-bench-observer` 的觀測 Pod。`smoke` 會驗證私有 HTTPS 入口、本 lane 的 Kubernetes 事件 API 及唯讀 SQL 權限。部署完成後，為 `harness.live.evidence` 及 `harness.live.pilot` 加上 `--observer`，使入帳核對及 Catalog CPU 證據透過該身分讀取。Pilot 的 reset 會記錄私有 DNS 與 TLS 的驗收結果。

[Lane 整合介面](docs/harness-contract.md) · [實作取捨](docs/decisions.md)
