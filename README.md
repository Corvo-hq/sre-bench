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

公開入口依 [K656 公開入口](docs/public-access.md)分階段發布與回收。試跑資料與本機預覽方式見[報告建置](docs/report-site.md)。

試跑結束後，先回收已發布的公開入口，再審閱 Terraform destroy 計畫，再執行 `scripts/teardown.sh --confirm-k656`。腳本會先回收兩個 Gateway 和 Terraform 管理的資源，再刪叢集及專用的網路、帳號和 IAM。加 `--delete-registry` 可刪除專用 Registry。最後一筆費用核對完成後 30 天內清理保留資源，見 [結案保留期限](docs/decisions.md#k656-結案保留期限)。
