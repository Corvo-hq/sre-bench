# S03 觀測驗收

2026-12-05 04:15（UTC+8）在 `corvo-qa` 的 `sre-bench-k656` 執行 `scripts/verify-observability.sh`。探針從每個 lane 發送一筆值為 100 的 metric、一筆 ERROR log 與一個錯誤 span，並用同一時窗查回兩條觀測管線。

| 驗證 | lane-01 | lane-02 |
| --- | --- | --- |
| Prometheus／SigNoz 值 | 100／100 | 100／100 |
| Loki／SigNoz 事件數 | 1／1 | 1／1 |
| Tempo／SigNoz trace ID | `a56ce7faad0648a0a75a79c074beddba` | `d855e35baf304c3387151b0ed7a6bc96` |
| 錯誤型別 | `SyntheticParity` | `SyntheticParity` |
| 另一個 lane 的查詢結果 | 0 筆 | 0 筆 |
| 本 lane PostgreSQL、Kafka、Valkey、OTLP | 4／4 可達 | 4／4 可達 |
| 其他 lane 的四個服務及共享 Prometheus、SigNoz OTLP | 6／6 可解析，0／6 可連線 | 6／6 可解析，0／6 可連線 |

同時核對 log 和 span 的合成 email 屬性已移除，且 SigNoz 的 log 和 span 保留相同 trace ID。原始探針 JSON 可從工作快取取得或用同一指令重跑。

`promtool` 驗證三條 checkout／ledger 規則。現場查詢確認兩個 lane 的 checkout 次數、checkout 延遲和入帳延遲皆已送入 Prometheus。另送一筆測試告警至 Alertmanager，核對接收器的 JSON 包含該筆告警與 UTC 收件時間。測試告警驗證 Alertmanager 的傳遞，規則實際觸發留待 pilot 的受控故障驗證。

兩個 `HTTPRoute` 共用 `10.187.0.4` 的 `INTERNAL_MANAGED` forwarding rule。四個專用 namespace 的 Service 均未使用 LoadBalancer 或 NodePort。

2026-12-05 審查修正後，在兩個 lane 重跑雙後端探針。Prometheus／SigNoz metric、Loki／SigNoz log、Tempo／SigNoz trace、跨 lane 隔離、規則檢查與 Alertmanager webhook 均通過。一般 lane Pod 到本 lane DB 的 TCP 5432 也已收緊。新版額外用帶 Collector 標籤的 Pod 和真實觀測、lifecycle 身分核對權限，步驟見 [K656 pilot 接線](pilot-infra.md)。

## ClickHouse 密碼輪替

`scripts/deploy.sh observability` 會為 `sre_bench_signoz` 和 `clickhouse_operator` 分別建立或沿用帶 K656 標籤的 Secret `sre-bench-clickhouse-auth` 和 `sre-bench-clickhouse-operator-auth`。各自使用獨立的隨機密碼。首次部署新版時，Helm 會移除 chart 原先產生的 operator Secret。

兩條 lane 都暫停後，一次輪替一個帳號。在 repo 根目錄使用 Bash，並保持命令追蹤關閉。先依下節記下 CHI 的 task ID，以及待輪替帳號在 `chop-generated-users.xml` 的現行雜湊供程序內比對。下例輪替 operator。輪替應用帳號時，將 `secret` 改為 `sre-bench-clickhouse-auth`、`account` 改為 `sre_bench_signoz`。

```bash
set -euo pipefail
set +x
source scripts/gcp.env.sh
obs() { kubectl --context="$SRE_BENCH_CONTEXT" -n sre-bench-observability "$@"; }
secret=sre-bench-clickhouse-operator-auth
account=clickhouse_operator
test "$(obs get secrets -l "$labels" --field-selector "metadata.name=$secret" -o name)" = "secret/$secret"
python3 - "$account" <<'PY' | obs patch secret "$secret" --type=merge --patch-file=/dev/stdin -o name
import hashlib
import json
import secrets
import sys

password = secrets.token_hex(32)
print(json.dumps({"stringData": {
    "username": sys.argv[1],
    "password": password,
    "password_sha256_hex": hashlib.sha256(password.encode()).hexdigest(),
}}))
PY
```

重新啟動 `deployment/signoz-clickhouse-operator` 並等候 rollout 完成。Secret 名稱相同時，重跑 Helm 會沿用原 Pod 設定，已啟動的 Pod 要靠 rollout 重新載入密碼。若 CHI 沒有產生新任務，給 `clickhouseinstallation/signoz-clickhouse` 一個新的 `spec.taskID` 觸發調和，例如將 `uuid.uuid4()` 產生的 UUID 用 `kubectl patch --type=merge` 寫入。等 CHI 的新任務到達 `Completed` 並確認伺服器側雜湊已更新。

若輪替應用帳號，等 ClickHouse 套用新雜湊後，重啟 `statefulset/signoz` 和 `deployment/signoz-otel-collector`，讓它們重新讀取環境變數。保留現有 CHI、StatefulSet 與資料卷。確認下節檢查全部通過再恢復試跑。若輪替失敗，維持暫停並先定位尚未套用新設定的元件；光做 Helm rollback 無法還原獨立管理的 Secret。

## SigNoz 升級驗證

在共同維護時段從 repo 根目錄執行 `scripts/deploy.sh observability`。等 operator、SigNoz StatefulSet、Collector 與 ClickHouse 就緒後，驗證下列項目。

1. 升級前記下 `clickhouseinstallation/signoz-clickhouse` 的 `.status.taskID`。升級或輪替後確認 `.status.status` 是 `Completed`，且 `.status.taskID` 與先前不同。檢查新 operator Pod 在該次調和期間的日誌，確認沒有 `Authentication failed` 或 `Code: 516`。
2. 從 `chi-signoz-clickhouse-common-usersd` 的 `chop-generated-users.xml` 解析待切換帳號的 `password_sha256_hex`，只回報比對結果。首次切換時，`clickhouse_operator` 須離開原廠預設雜湊；後續輪替時，待輪替帳號的雜湊須與輪替前不同。以新 exporter Pod 的 ClickHouse 指標確認 operator 帳號可實際查詢。
3. 執行 `scripts/verify-observability.sh`。兩個 lane 各送出帶唯一識別碼的新指標、日誌和 trace。SigNoz 依 trace ID、`baseline.parity` span 名稱和 lane 標籤查回探針。確認兩條觀測管線都查回該筆資料、跨 lane 查詢回空，且總結果為 `passed: true`。再用以 `secretKeyRef` 載入 `sre-bench-clickhouse-auth` 的探針，以 `sre_bench_signoz` 查詢剛寫入的 trace，核對應用帳號可以讀取。只記錄查詢是否成功及探針識別碼。

本機可用鎖定版本的 Collector 重播同一支探針，核對 trace ID、span 名稱、lane 標籤和去敏結果。先在 Docker 快取備妥 `infra/images.json` 鎖定的 Collector 映像，再執行下列離線測試。

```bash
SRE_BENCH_TEST_COLLECTOR=1 python3 -m unittest discover -s infra/product-observation -p test_verify_observability.py -v
```

### 觀測節點或 ClickHouse 資源變更

先確認兩條 lane 共同停排，並記下既有 PVC 和節點位置。觀測 Deployment、Helm hooks 與觀測 namespace 的審查探針都使用專用觀測池。升級會重啟共享 ClickHouse，期間可能有短暫遙測缺口。保留既有 PVC，待 ClickHouse 就緒、雙管線能查回新資料後開始驗收。

- 確認 ClickHouse 容器申請 2 核與 6 GiB，容器記憶體上限為 10 GiB，並查詢伺服器的 `max_server_memory_usage` 為 8 GiB。取消 CPU 配額後，cAdvisor 可能停止輸出該容器的 CFS quota 及節流時序。此時核對容器 cgroup 的 `cpu.max` 為 `max`，並比較前後兩次 `cpu.stat` 的 `nr_throttled`。有 cAdvisor 計數時，對同一容器實例用 `Δcontainer_cpu_cfs_throttled_periods_total / Δcontainer_cpu_cfs_periods_total`。
- 保留至少 30 分鐘的 Collector、兩個中央 fan-out 日誌與節點狀態。檢查寫入失敗、`code: 241`、`Dropping data`、Pod 重啟與新增的 lane `ScaleDown` 事件。這段時間同時跑兩條 lane 各 600 秒的健康基線，並記錄兩台 lane 節點及觀測節點的 CPU。
- 以 fresh parity 探針及 SigNoz 應用身分查詢收尾，確認兩條 lane 的新資料均可查回，再交還 Harness。後續延遲實驗以這次健康基線為參照。

### 2026-12-05 資源調整驗收

- Helm revision 8 於 18:01:43–18:31:49（UTC+8）觀察 30 分 6 秒，包含雙 lane 並行的 600 秒基線。ClickHouse 的 `cpu.max` 為 `max 100000`，`nr_throttled` 增量為 0。移除配額後 cAdvisor 無該容器的 CFS 時序。ClickHouse cgroup 記憶體峰值 6.97 GiB，OOM 與容器重啟均為 0。[兩條 lane 基線](baseline.md#clickhouse-資源調整後的基線)
- SigNoz Collector、兩個中央轉送器和兩個 lane Collector 均無 `Code: 241`、寫入失敗或丟棄。兩台 lane 節點均維持 Ready，autoscaler 回報 `NoCandidates`，觀察期間無新增 `ScaleDown`。兩條 lane 各 3 個 PVC 與觀測服務的 6 個 PVC 均保留相同 UID 與 PV。
- 觀察結束後，兩個 lane 的新指標、日誌及 trace 均可在 Grafana 堆疊與 SigNoz 查回，跨 lane 查詢回空。Alertmanager webhook 收件成功，operator exporter 回傳 ClickHouse 指標，SigNoz 應用帳號也查回兩個新 trace。

### ClickHouse 直方圖函式

ClickHouse 重建時，init container 會把 `histogramQuantile` 複製到共用的 `user_scripts` 目錄。K656 的觀測網路不允許 Pod 連外，函式由 K656 Artifact Registry 的固定 digest 提供。映像使用 SigNoz chart 1.0.1 指定的 Linux amd64 版本。

重建映像時，從 [SigNoz 的 histogram-quantile v0.0.1 release](https://github.com/SigNoz/signoz/releases/tag/histogram-quantile%2Fv0.0.1) 下載 `histogram-quantile_linux_amd64.tar.gz`，與 `infra/observability/histogram-udf.Dockerfile` 一起送到 [K656 專用 Cloud Build](pilot-infra.md#建置映像)。Dockerfile 會檢查上游封存檔的 SHA-256。使用 `--platform=linux/amd64` 建置 `signoz-histogram-udf`，把成功建置回傳的 digest 寫入 `infra/observability/signoz.yaml`。

## P01–P04 產品唯讀查詢

產品使用私有 HTTPS 服務 `telemetry-reader.sre-bench-product-query.svc.cluster.local`。入口從 SigNoz 的 ClickHouse 查資料，採用獨立的 Bearer 憑證和固定的參數化 SQL。原生 SigNoz API、任意 SQL、寫入和設定操作皆不在介面內。P03 若用 SigNoz MCP，需透過 adapter 將遙測查詢對應到下表的路徑。

`scripts/product-query.sh install` 使用 K656 專用 kubeconfig 建立入口、Secret 和 ClickHouse SQL 帳號。帳號只有四張表的 `SELECT`，讀取 K656 單一 shard 的本機日誌、trace、指標樣本及指標時序。伺服器固定 `readonly=1`、`allow_ddl=0`，每個查詢上限 6 秒、1 個 ClickHouse 執行緒、256 MiB、250 列。入口最多同時跑兩個查詢。Collector、原生 SigNoz、公開 Access、lane 工作負載與排程器沿用原有設定。入口放在觀測節點池，Kubernetes API token 不掛入容器。實際的 API key 和資料庫密碼分開存在 Kubernetes Secret，安裝與驗證只輸出狀態及查詢筆數。

Kubeconfig runner 繼續使用 `sre-bench-product-query/Secret/sre-bench-product-query` 的 `api-key`，可在本機經 loopback port-forward 連到該 namespace 的 `service/telemetry-reader`，將 base URL 改為 `https://localhost:<port>`。叢集內 runner 在 `sre-bench-product-runner` 執行，Pod 加上 `sre-bench-app=product-runner`，停用 ServiceAccount token 自動掛載，從同名 Secret 取同一把 API key。兩種 runner 都從各自 namespace 的 `ConfigMap/telemetry-reader-ca` 取得 `ca.crt`，由 runner 組成 `Authorization: Bearer …`。harness 只授予產品所需的具名 Secret 讀權；模型無須接觸 Secret 或 API key。建立 runner Pod 的權限只授予 runner namespace，因為 gateway namespace 保管 ClickHouse 密碼和 TLS 簽發金鑰。

四條路徑皆為 HTTPS POST，使用 JSON 和 `Authorization` header。必填 `lane`（`lane-01` 或 `lane-02`）、`start_ms`、`end_ms`，時間是 Unix 毫秒，上限一小時，`end_ms` 不包含在結果。可選 `limit`，預設 100，範圍 1–250。回應為 `{"rows":[…]}`。401 表示憑證驗證失敗，429 表示同時查詢數已滿，503 表示查詢未完成。

| 路徑 | 其他欄位 | 回傳 |
| --- | --- | --- |
| `/v1/logs` | 可選 `service`、`trace_id`、`contains` | `time_ms`、`service`、`trace_id`、`span_id`、`severity`、`message` |
| `/v1/traces` | 可選 `service`、`trace_id`、`contains` | `time_ms`、`service`、`trace_id`、`span_id`、`operation`、`duration_nano`、`has_error` |
| `/v1/metrics` | 必填 `metric`，可選 `service` | `time_ms`、`value`、`series`（時序指紋） |
| `/v1/metric-names` | 可選 `service`、`contains` | `metric`（從 lane 的時序登錄發現候選名稱，可能含查詢時間窗之前一小時內的名稱） |

`scripts/product-query.sh verify` 檢查 TLS 有效期（至少 14 天）、兩條 lane 的四種查詢、拒絕無效憑證及管理 API，也核對帳號授權與設定。它以實際 ClickHouse reader 憑證確認九種操作都回權限錯誤，涵蓋寫入、DDL、系統操作、設定、外部來源及受限系統表。寫入使用零筆資料，ALTER 只指定既有欄位。正向查詢使用目前資料且接受空窗。

從 #12 升級時，先跑 `scripts/product-query.sh prepare-tls`，讓 runner 重讀含舊憑證與新 CA 的信任包，再跑 `scripts/product-query.sh install` 切換服務憑證並發布固定 CA。現有叢集內 runner 的 Pod 需移到 `sre-bench-product-runner`；本機 runner 的服務名及 Secret 參照維持原樣。新環境直接跑 `install`。

`CronJob/telemetry-reader-renew` 每天檢查 90 天效期的服務憑證，剩餘 30 天以內便續發。入口在後續握手時載入新憑證，runner 沿用同一個 CA。續發工作只可透過 Kubernetes API 讀取及更新具名的服務憑證 Secret。可用 `kubectl -n sre-bench-product-query get jobs` 檢查執行紀錄；若需立即檢查，用 `kubectl -n sre-bench-product-query create job --from=cronjob/telemetry-reader-renew telemetry-reader-renew-manual`。簽發 CA 效期三年，需在到期前 90 天安排輪替。暫停 CronJob 並等在途工作結束，替換簽發 CA Secret 後執行 `prepare-tls`。讓 runner 更新信任後再跑 `install`，驗證成功後恢復 CronJob。

換 API key 時先停止 `Deployment/telemetry-reader`，刪除 gateway 的 API Secret 後重跑 `install`，讓兩個 namespace 的 Secret 一併更新，並讓 runner 重新載入。停用入口時先刪服務、工作負載及續發 CronJob，再刪 `sre-bench-product-query`、`sre-bench-product-runner` 和觀測 namespace 的 `NetworkPolicy/product-query-clickhouse`，最後用本機管理連線刪除 `sre_bench_k656_product_reader`。全叢集 teardown 會一併清掉這些叢集內資源。
