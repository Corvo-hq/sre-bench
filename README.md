# sre-bench

AI SRE 實測基準的合成試跑環境。

## GCP 基礎建設

1. 執行 `scripts/provision.sh prepare` 啟用 API、查配額並建立專用網路、Artifact Registry 與節點帳號。
2. 請專案管理員為新建的 `sre-bench-k656-node@corvo-qa.iam.gserviceaccount.com` 授予 `roles/container.defaultNodeServiceAccount`，並確認執行部署的身分可將它附掛至 GKE。部署腳本不會更新專案 IAM。
3. 執行 `scripts/budget.sh` 建立標籤篩選的預算告警。成功後在工作快取留下收據，重跑使用同一份收據。
4. 執行 `scripts/provision.sh cluster` 建立私有叢集並等待節點 Ready。
5. 用 `scripts/cost-report.sh --inventory` 查估價與專用叢集／Registry。結束試跑後執行 `scripts/teardown.sh --confirm-k656` 關閉叢集。加 `--delete-registry` 也清掉專用 Registry。

部署指令使用明確的 `corvo-qa` 及專用 kubeconfig。設計取捨和標記範圍見 [決策紀錄](docs/decisions.md)。
