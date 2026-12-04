# sre-bench

AI SRE 實測基準的合成試跑環境。

## GCP 基礎建設

1. 執行 `scripts/provision.sh prepare` 啟用 API、查配額並建立專用網路、Artifact Registry 與節點帳號。
2. 確認新建的 `sre-bench-k656-node@corvo-qa.iam.gserviceaccount.com` 已依 H301 A 取得 `roles/container.defaultNodeServiceAccount`，且部署身分可將它附掛至 GKE。從零重建時，按[決策紀錄](docs/decisions.md)新增這筆綁定。
3. 執行 `scripts/budget.sh` 建立標籤篩選的預算告警。成功後在工作快取留下收據，重跑使用同一份收據。
4. 執行 `scripts/provision.sh cluster` 建立私有叢集並等待節點 Ready。
5. 用 `scripts/cost-report.sh --inventory` 查估價與專用叢集／Registry。

部署指令使用明確的 `corvo-qa` 及專用 kubeconfig。設計取捨和標記範圍見 [決策紀錄](docs/decisions.md)。

## 部署與驗證

部署使用 Helm 3、kubectl、Python 3 與 PyYAML。主機保留 chart 快取和驗證輸出即可，服務及 Locust 都在 GKE 執行。

```sh
scripts/deploy.sh lanes
scripts/deploy.sh observability
scripts/baseline.sh --lane lane-01 --seconds 600
scripts/baseline.sh --lane lane-02 --seconds 600
scripts/verify-observability.sh
```

兩個 lane 可平行驗證。Namespace、入口、告警與遙測欄位見[共同契約](docs/contracts.md)，實測見[健康基線](docs/baseline.md)與[觀測驗收](docs/observability.md)。Pilot 另依 [K656 pilot 接線](docs/pilot-infra.md)部署 Cloud Build、私有 HTTPS 與唯讀觀測資源。結束試跑後執行 `scripts/teardown.sh --confirm-k656` 關閉叢集，加 `--delete-registry` 可一併清除專用 Registry。
