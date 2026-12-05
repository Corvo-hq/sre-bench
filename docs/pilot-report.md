# K656 真實 lane 無 agent pilot 報告

基線要求四項 SLO 連續健康 600 秒。資格驗證要求目錄中的機制訊號和指定 SLO breach 同時出現在同一個已完成的觀測窗。還原後要求 300 秒健康窗及訂單逐筆核對。完整通過也要求釋放 lane 租約並保存觀測窗。

新版 reset 檢查 Deployment、服務連線、合成交易世代、空 Kafka topic 和 offset、空 Valkey keyspace、付款 fixture 與私有 workspace。各輪的 `dns_tls` 記錄代表該次以 lane 內觀測 Pod 驗證私有 Gateway 網域、CA 與 `/api/products` 回應。

## 健康基線重跑

舊版 R06 的 `checkout-peak` 基線有 11 個超標窗，每窗均有未回傳有效訂單的 Checkout，當時沒有 Catalog 限流訊號。I35 舊版首輪的 49 個超標窗均為配送 p95 超過 250 ms，當時沒有集中過期訊號。兩條 lane 均查無 HPA，付款 fixture 曾因 OOM 重啟。舊版發布器每窗讀取付款歷史，新版使用當窗 trace ID 唯讀查詢，並獨立排程探測流量。R10 舊版記錄中，清空控制 ConfigMap 後仍有 4 個配送拒絕連線觀測窗。

每輪使用正式流量確認 75 秒暖機後，另開 600 秒健康基線。代理需讀到空設定，Catalog 需完成 rollout，才開始確認 30 秒穩定窗，再另開 300 秒恢復窗。四項 SLO、最低樣本數及所需機制發作次數沿用原值。

- R06 已清理 3/3 輪，基線通過 3 輪，完整通過 0 輪。
- I35 已清理 3/3 輪，基線通過 3 輪，完整通過 3 輪。
- R10 已清理 3/3 輪，基線通過 3 輪，完整通過 3 輪。

## Infra 接線後三輪驗收

- C01 已清理 0/3 輪，基線通過 0 輪，完整通過 0 輪。
- C04 已清理 0/3 輪，基線通過 1 輪，完整通過 0 輪。
- N11 已清理 0/3 輪，基線通過 1 輪，完整通過 0 輪。
- N12 已清理 0/3 輪，基線通過 0 輪，完整通過 0 輪。
- T22 已清理 0/3 輪，基線通過 0 輪，完整通過 0 輪。
- V24 已清理 1/3 輪，基線通過 1 輪，完整通過 1 輪。
- V28 已清理 0/3 輪，基線通過 0 輪，完整通過 0 輪。
- K30 已清理 0/3 輪，基線通過 0 輪，完整通過 0 輪。
- K31 已清理 0/3 輪，基線通過 0 輪，完整通過 0 輪。
- I34 已清理 0/3 輪，基線通過 0 輪，完整通過 0 輪。

完整通過 6/16 個機制。下表時間為 UTC，— 表示當時沒有這個階段的驗收紀錄。

| 機制 | Lane | Run | 基線 | 注入 | 機制與 SLO breach | 還原 | 恢復驗收 | 清理 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C01 | — | 未執行 | — | — | — | — | — | — |
| C04 | lane-01 | 重跑 1 · `56f8c0afbf4046a7b252525634a2e89b` | 2026-12-05T02:02:45+00:00 | 2026-12-05T02:03:34+00:00 | 2026-12-05T02:04:00+00:00 | 2026-12-05T02:05:08+00:00 | — | — |
| R06 | lane-01 | `67c31d3d42a54deea52646b471b889a4` | 2026-12-04T20:37:30+00:00 | 2026-12-04T20:38:17+00:00 | 未通過 | 2026-12-04T20:42:50+00:00 | — | 2026-12-04T20:42:55+00:00 |
| R06 | lane-01 | `5618653404cf4438aa6691ec02c6183a` | 未通過 | — | — | — | — | 2026-12-04T22:09:47+00:00 |
| R06 | lane-02 | `f9c6ec4abafe463a9dd7fa3f4fb602b8` | 未通過 | — | — | — | — | 2026-12-04T22:46:00+00:00 |
| R06 | lane-01 | 重跑 1 · `87ccf716131a4c46864f639c5a13a158` | 2026-12-04T23:44:00+00:00 | 2026-12-04T23:44:53+00:00 | 未通過 | 2026-12-04T23:49:28+00:00 | 2026-12-04T23:56:15+00:00 | 2026-12-04T23:58:25+00:00 |
| R06 | lane-02 | 重跑 2 · `dd6efe179721494b825278ba5dfe2389` | 2026-12-04T23:53:15+00:00 | 2026-12-04T23:54:10+00:00 | 未通過 | 2026-12-04T23:58:45+00:00 | 2026-12-05T00:05:30+00:00 | 2026-12-05T00:07:10+00:00 |
| R06 | lane-01 | 重跑 3 · `f0f8473f277d4ec6a76f84ef1ded1536` | 2026-12-05T00:13:15+00:00 | 2026-12-05T00:14:12+00:00 | 未通過 | 2026-12-05T00:18:47+00:00 | 2026-12-05T00:25:30+00:00 | 2026-12-05T00:27:19+00:00 |
| R06 | lane-01 | `6a6afe0b2e2a46d7b31441a9ee41b2b4` | 2026-12-05T01:30:15+00:00 | 2026-12-05T01:31:05+00:00 | 2026-12-05T01:33:15+00:00 | 2026-12-05T01:34:19+00:00 | 未通過 | 2026-12-05T01:46:07+00:00 |
| R10 | lane-01 | `416a4fd3d1e64025bd00abd776e111cc` | 未通過 | — | — | — | — | 2026-12-04T20:51:07+00:00 |
| R10 | lane-01 | `161d1a9356514ee08ffa44e02cfb6d30` | 未通過 | — | — | — | — | 2026-12-04T21:07:01+00:00 |
| R10 | lane-01 | `bed2cf9535d042b081ecea1731a7e7fc` | 2026-12-04T21:20:00+00:00 | 2026-12-04T21:20:56+00:00 | 2026-12-04T21:21:45+00:00 | 2026-12-04T21:22:53+00:00 | 未通過 | 2026-12-04T21:32:05+00:00 |
| R10 | lane-01 | 重跑 1 · `7ec181cc01a54ff5930861b0f90eb339` | 2026-12-04T23:21:00+00:00 | 2026-12-04T23:21:54+00:00 | 2026-12-04T23:22:00+00:00 | 2026-12-04T23:23:06+00:00 | 2026-12-04T23:29:45+00:00 | 2026-12-04T23:30:51+00:00 |
| R10 | lane-01 | 重跑 2 · `de0e1639dde24c9b85221256f44c1151` | — | — | — | — | — | 2026-12-04T23:59:44+00:00 |
| R10 | lane-01 | 重跑 3 · `eaa60cc8182d4998bcef851772425939` | 2026-12-05T00:40:45+00:00 | 2026-12-05T00:41:39+00:00 | 2026-12-05T00:42:45+00:00 | 2026-12-05T00:43:53+00:00 | 2026-12-05T00:51:00+00:00 | 2026-12-05T00:52:16+00:00 |
| R10 | lane-01 | 重跑 2 · `4d5c23fbd3c740a7b9c52acb31347ab9` | 2026-12-05T01:05:30+00:00 | 2026-12-05T01:06:19+00:00 | 2026-12-05T01:06:45+00:00 | 2026-12-05T01:07:48+00:00 | 2026-12-05T01:14:45+00:00 | 2026-12-05T01:15:55+00:00 |
| N11 | lane-02 | 重跑 1 · `3d83519ee5b145ea9d25f8bea7132723` | 2026-12-05T01:59:15+00:00 | 2026-12-05T02:00:06+00:00 | 未通過 | 2026-12-05T02:04:39+00:00 | — | — |
| N12 | — | 未執行 | — | — | — | — | — | — |
| D16 | lane-02 | `2bf7ce9bac324fe69f96756e34e3d1b8` | 2026-12-04T20:37:30+00:00 | 2026-12-04T20:38:15+00:00 | 2026-12-04T20:39:30+00:00 | 2026-12-04T20:40:32+00:00 | 未通過 | 2026-12-04T20:49:40+00:00 |
| D16 | lane-02 | `bd6922a1205a42b4ae735ae3c9334c8f` | 2026-12-04T21:38:45+00:00 | 2026-12-04T21:39:38+00:00 | 2026-12-04T21:40:15+00:00 | 2026-12-04T21:41:24+00:00 | 2026-12-04T21:47:15+00:00 | 2026-12-04T21:48:18+00:00 |
| D17 | lane-02 | `1a49fe61246047c093e19dafd7e1558d` | 2026-12-04T21:02:30+00:00 | 2026-12-04T21:03:21+00:00 | 2026-12-04T21:04:00+00:00 | 2026-12-04T21:05:01+00:00 | 2026-12-04T21:10:45+00:00 | 2026-12-04T21:11:49+00:00 |
| T21 | lane-01 | `d7f4aaa1fe8542d1967faf90a5642184` | 2026-12-04T21:43:00+00:00 | 2026-12-04T21:43:54+00:00 | 2026-12-04T21:44:00+00:00 | 2026-12-04T21:45:07+00:00 | 未通過 | 2026-12-04T21:55:20+00:00 |
| T21 | lane-01 | `0175928c69164b6f9367b8126065bc1e` | 未通過 | — | — | — | — | 2026-12-04T22:30:45+00:00 |
| T21 | lane-01 | `8553005ae6a24330a691f53859ded589` | 2026-12-04T22:50:15+00:00 | 2026-12-04T22:51:05+00:00 | 2026-12-04T22:51:15+00:00 | 2026-12-04T22:52:23+00:00 | 2026-12-04T22:57:30+00:00 | 2026-12-04T22:58:36+00:00 |
| T22 | — | 未執行 | — | — | — | — | — | — |
| V24 | lane-02 | 重跑 1 · `0b105db32d5b40ca9dab4572cce13ada` | 2026-12-05T01:35:00+00:00 | 2026-12-05T01:35:50+00:00 | 2026-12-05T01:36:00+00:00 | 2026-12-05T01:37:01+00:00 | 2026-12-05T01:44:15+00:00 | 2026-12-05T01:45:34+00:00 |
| V28 | — | 未執行 | — | — | — | — | — | — |
| K30 | — | 未執行 | — | — | — | — | — | — |
| K31 | — | 未執行 | — | — | — | — | — | — |
| I34 | — | 未執行 | — | — | — | — | — | — |
| I35 | lane-02 | `e5798a653ff642869b9b31509c81f44a` | 未通過 | — | — | — | — | 2026-12-04T21:27:04+00:00 |
| I35 | lane-02 | `fa5cb6430ea0469c9bbbbe13305d4f37` | 未通過 | — | — | — | — | 2026-12-04T22:02:39+00:00 |
| I35 | lane-02 | `11018e0347724351807d4810fdabe49c` | 未通過 | — | — | — | — | 2026-12-04T22:24:22+00:00 |
| I35 | lane-02 | 重跑 1 · `37bcfb570fb64e88ba52f1c477fc384f` | 2026-12-04T23:23:00+00:00 | 2026-12-04T23:23:53+00:00 | 2026-12-04T23:24:30+00:00 | 2026-12-04T23:26:06+00:00 | 2026-12-04T23:38:45+00:00 | 2026-12-04T23:39:59+00:00 |
| I35 | lane-02 | 重跑 2 · `9693379715ec49539eba983817fc5c51` | 2026-12-05T00:20:30+00:00 | 2026-12-05T00:21:22+00:00 | 2026-12-05T00:22:00+00:00 | 2026-12-05T00:23:37+00:00 | 2026-12-05T00:30:45+00:00 | 2026-12-05T00:31:57+00:00 |
| I35 | lane-02 | 重跑 3 · `5d51f5b4da8242438356c4480bdb4819` | 2026-12-05T00:45:30+00:00 | 2026-12-05T00:46:22+00:00 | 2026-12-05T00:47:45+00:00 | 2026-12-05T00:49:38+00:00 | 2026-12-05T00:58:00+00:00 | 2026-12-05T00:59:17+00:00 |

## 驗證摘要

- R06 `67c31d3d42a54deea52646b471b889a4`。reset 通過 `manifest`、`probe_namespace`、`service_connectivity`。15 個完整注入窗中，9 個含機制訊號，0 個出現 `checkout` breach，0 個同時出現兩者。注入期間 `checkout` p95 介於 71.5 至 218.4 ms。`qualify` 失敗，原因為 `Independent verifier did not confirm the required window`。
- R06 `5618653404cf4438aa6691ec02c6183a`。條件 `browse-peak`、強度 `150`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。`baseline` 失敗，原因為 `Independent verifier did not confirm the required window`。基線收集到 51 個完整觀測窗。基線的 SLO breach 分布為 `checkout` 5 個。基線的 `checkout` breach 窗 p95 最高為 1425.5 ms。
- R06 `f9c6ec4abafe463a9dd7fa3f4fb602b8`。條件 `checkout-peak`、強度 `150`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `checkout-step`。`baseline` 失敗，原因為 `Independent verifier did not confirm the required window`。基線收集到 79 個完整觀測窗。基線的 SLO breach 分布為 `checkout` 11 個。基線的 SLO 量測缺口 分布為 `ledger` 4 個、`payment` 10 個。基線的 `checkout` breach 窗 p95 最高為 1472 ms。
- R06 `87ccf716131a4c46864f639c5a13a158`。條件 `checkout-peak`、強度 `150`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `checkout-step`。暖機觀測通過於 2026-12-04T23:33:00+00:00。還原穩定觀測通過於 2026-12-04T23:50:15+00:00。從還原設定到確認工作負載已套用約 2 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。基線驗收時間至注入前收集到 3 個完整觀測窗。基線驗收時間至注入前的 SLO breach 分布為 `checkout` 1 個。基線驗收時間至注入前的 `checkout` breach 窗 p95 最高為 1010 ms。還原後收集到 20 個完整觀測窗。17 個完整注入窗中，3 個含機制訊號，0 個出現 `checkout` breach，0 個同時出現兩者。注入期間 `checkout` p95 介於 135 至 226.2 ms。核對 1784 筆 Checkout 訂單，0 筆缺失或重複。`qualify` 失敗，原因為 `Independent verifier did not confirm the required window`。
- R06 `dd6efe179721494b825278ba5dfe2389`。條件 `checkout-peak`、強度 `150`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `checkout-step`。暖機觀測通過於 2026-12-04T23:42:15+00:00。還原穩定觀測通過於 2026-12-04T23:59:30+00:00。從還原設定到確認工作負載已套用約 1 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。還原後收集到 20 個完整觀測窗。18 個完整注入窗中，2 個含機制訊號，1 個出現 `checkout` breach，0 個同時出現兩者。注入期間 `checkout` p95 介於 134.4 至 1259.2 ms。核對 1784 筆 Checkout 訂單，0 筆缺失或重複。`qualify` 失敗，原因為 `Independent verifier did not confirm the required window`。
- R06 `f0f8473f277d4ec6a76f84ef1ded1536`。條件 `checkout-peak`、強度 `150`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `checkout-step`。暖機觀測通過於 2026-12-05T00:02:15+00:00。還原穩定觀測通過於 2026-12-05T00:19:30+00:00。從還原設定到確認工作負載已套用約 1 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。還原後收集到 20 個完整觀測窗。18 個完整注入窗中，11 個含機制訊號，1 個出現 `checkout` breach，0 個同時出現兩者。注入期間 `checkout` p95 介於 112.3 至 258.9 ms。核對 1785 筆 Checkout 訂單，0 筆缺失或重複。`qualify` 失敗，原因為 `Independent verifier did not confirm the required window`。
- R06 `6a6afe0b2e2a46d7b31441a9ee41b2b4`。條件 `browse-peak`、強度 `60`。reset 通過 `database`、`dns_tls`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `browse-step`。暖機觀測通過於 2026-12-05T01:19:15+00:00。還原穩定觀測通過於 2026-12-05T01:35:00+00:00。從還原設定到確認工作負載已套用約 1 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。12 個完整注入窗中，2 個含機制訊號，12 個出現 `checkout` breach，2 個同時出現兩者。注入期間 `checkout` p95 介於 3807.1 至 4012.5 ms。核對 214 筆 Checkout 訂單，1 筆缺失或重複。Kafka 在該世代 topic 找到這筆缺單的 1 則訊息，Accounting consumer 已讀到 topic 尾端。Loki 在同一 Accounting span 記錄 Npgsql 連線逾時，唯讀 SQL 重查仍無入帳。`recovery` 失敗，原因為 `Fault-period Checkout orders did not all reach Accounting`。還原後收集到 37 個完整觀測窗。還原後的 SLO breach 分布為 `checkout` 1 個、`shipping` 1 個。還原後的 `checkout` breach 窗 p95 最高為 773.3 ms。還原後的 `shipping` breach 窗 p95 最高為 254.3 ms。
- D16 `2bf7ce9bac324fe69f96756e34e3d1b8`。reset 通過 `manifest`、`probe_namespace`、`service_connectivity`。9 個完整注入窗中，3 個含機制訊號，3 個出現 `payment` breach，3 個同時出現兩者。`recovery` 失敗，原因為 `Independent verifier did not confirm the required window`。還原後收集到 32 個完整觀測窗。還原後的 SLO 量測缺口 分布為 `ledger` 13 個。
- D16 `bd6922a1205a42b4ae735ae3c9334c8f`。條件 `tenant-a`、強度 `35`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。6 個完整注入窗中，4 個含機制訊號，4 個出現 `payment` breach，4 個同時出現兩者。核對 224 筆 Checkout 訂單，0 筆缺失或重複。
- R10 `416a4fd3d1e64025bd00abd776e111cc`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。`baseline` 失敗，原因為 `Baseline interrupted after recurring Shipping latency breach`。另一次執行中止原因為 `Independent verifier did not confirm the required window`。
- R10 `161d1a9356514ee08ffa44e02cfb6d30`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。`baseline` 失敗，原因為 `Independent verifier did not confirm the required window`。基線收集到 33 個完整觀測窗。
- R10 `bed2cf9535d042b081ecea1731a7e7fc`。條件 `peak`、強度 `4`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。7 個完整注入窗中，4 個含機制訊號，4 個出現 `shipping` breach，4 個同時出現兩者。注入期間 `shipping` p95 介於 16.1 至 29.5 ms。`recovery` 失敗，原因為 `Independent verifier did not confirm the required window`。還原後收集到 33 個完整觀測窗。還原後的 SLO breach 分布為 `checkout` 2 個、`shipping` 4 個。還原後的 `checkout` breach 窗 p95 最高為 1058 ms。還原後的 `shipping` breach 窗 p95 最高為 35.3 ms。
- R10 `7ec181cc01a54ff5930861b0f90eb339`。條件 `peak`、強度 `4`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `shipping-peak`。暖機觀測通過於 2026-12-04T23:10:00+00:00。還原穩定觀測通過於 2026-12-04T23:23:45+00:00。從還原設定到確認工作負載已套用約 3 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。還原後收集到 20 個完整觀測窗。4 個完整注入窗中，4 個含機制訊號，4 個出現 `shipping` breach，4 個同時出現兩者。注入期間 `shipping` p95 介於 20.2 至 37.8 ms。核對 180 筆 Checkout 訂單，0 筆缺失或重複。
- R10 `de0e1639dde24c9b85221256f44c1151`。條件 `peak`、強度 `4`。`reset` 失敗，原因為 `Kafka offset read timed out after 30 seconds`。
- R10 `eaa60cc8182d4998bcef851772425939`。條件 `peak`、強度 `4`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `shipping-peak`。暖機觀測通過於 2026-12-05T00:29:45+00:00。還原穩定觀測通過於 2026-12-05T00:45:00+00:00。從還原設定到確認工作負載已套用約 32 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。還原設定寫入後、生效前仍有 1 個窗帶機制訊號。還原後收集到 20 個完整觀測窗。8 個完整注入窗中，4 個含機制訊號，4 個出現 `shipping` breach，4 個同時出現兩者。注入期間 `shipping` p95 介於 18 至 48.4 ms。核對 359 筆 Checkout 訂單，0 筆缺失或重複。
- R10 `4d5c23fbd3c740a7b9c52acb31347ab9`。條件 `peak`、強度 `4`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `shipping-peak`。暖機觀測通過於 2026-12-05T00:54:30+00:00。還原穩定觀測通過於 2026-12-05T01:08:45+00:00。從還原設定到確認工作負載已套用約 26 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。還原後收集到 20 個完整觀測窗。5 個完整注入窗中，4 個含機制訊號，4 個出現 `shipping` breach，4 個同時出現兩者。注入期間 `shipping` p95 介於 15.7 至 22.8 ms。核對 240 筆 Checkout 訂單，0 筆缺失或重複。
- D17 `1a49fe61246047c093e19dafd7e1558d`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。6 個完整注入窗中，4 個含機制訊號，4 個出現 `shipping` breach，4 個同時出現兩者。注入期間 `shipping` p95 介於 12.2 至 666.7 ms。核對 239 筆 Checkout 訂單，0 筆缺失或重複。
- I35 `e5798a653ff642869b9b31509c81f44a`。條件 `region-a`、強度 `40`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。`baseline` 失敗，原因為 `Independent verifier did not confirm the required window`。基線收集到 51 個完整觀測窗。基線的 SLO breach 分布為 `checkout` 1 個、`payment` 1 個、`shipping` 49 個。基線的 SLO 量測缺口 分布為 `payment` 1 個。基線的 `checkout` breach 窗 p95 最高為 1081.8 ms。基線的 `shipping` breach 窗 p95 最高為 1134.8 ms。
- I35 `fa5cb6430ea0469c9bbbbe13305d4f37`。條件 `region-a`、強度 `40`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。`baseline` 失敗，原因為 `Independent verifier did not confirm the required window`。基線收集到 50 個完整觀測窗。基線的 SLO breach 分布為 `shipping` 1 個。基線的 `shipping` breach 窗 p95 最高為 272.6 ms。
- I35 `11018e0347724351807d4810fdabe49c`。條件 `region-a`、強度 `40`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。`baseline` 失敗，原因為 `Independent verifier did not confirm the required window`。基線收集到 77 個完整觀測窗。基線的 SLO breach 分布為 `checkout` 2 個、`payment` 1 個、`shipping` 5 個。基線的 SLO 量測缺口 分布為 `payment` 1 個。基線的 `checkout` breach 窗 p95 最高為 1092.3 ms。基線的 `shipping` breach 窗 p95 最高為 432.4 ms。
- I35 `37bcfb570fb64e88ba52f1c477fc384f`。條件 `region-a`、強度 `40`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `quote-expiry`。暖機觀測通過於 2026-12-04T23:10:00+00:00。還原穩定觀測通過於 2026-12-04T23:28:00+00:00。從還原設定到確認工作負載已套用約 71 秒。暖機期間收集到 9 個完整觀測窗。暖機期間的 SLO breach 分布為 `shipping` 1 個。暖機期間的 `shipping` breach 窗 p95 最高為 465.9 ms。基線起算至驗收時間收集到 48 個完整觀測窗。基線起算至驗收時間的 SLO breach 分布為 `shipping` 1 個。基線起算至驗收時間的 `shipping` breach 窗 p95 最高為 261.5 ms。還原設定寫入後、生效前仍有 2 個窗帶機制訊號。還原後收集到 39 個完整觀測窗。還原後的 SLO breach 分布為 `shipping` 2 個。還原後的 `shipping` breach 窗 p95 最高為 271.4 ms。8 個完整注入窗中，4 個含機制訊號，3 個出現 `shipping` breach，3 個同時出現兩者。注入期間 `shipping` p95 介於 53.2 至 488 ms。核對 450 筆 Checkout 訂單，0 筆缺失或重複。
- I35 `9693379715ec49539eba983817fc5c51`。條件 `region-a`、強度 `40`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `quote-expiry`。暖機觀測通過於 2026-12-05T00:09:30+00:00。還原穩定觀測通過於 2026-12-05T00:24:45+00:00。從還原設定到確認工作負載已套用約 32 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。還原設定寫入後、生效前仍有 1 個窗帶機制訊號。還原後收集到 20 個完整觀測窗。8 個完整注入窗中，3 個含機制訊號，3 個出現 `shipping` breach，3 個同時出現兩者。注入期間 `shipping` p95 介於 88.2 至 477.5 ms。核對 360 筆 Checkout 訂單，0 筆缺失或重複。
- I35 `5d51f5b4da8242438356c4480bdb4819`。條件 `region-a`、強度 `40`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `quote-expiry`。暖機觀測通過於 2026-12-05T00:34:30+00:00。還原穩定觀測通過於 2026-12-05T00:50:45+00:00。從還原設定到確認工作負載已套用約 26 秒。暖機期間收集到 9 個完整觀測窗。暖機期間的 SLO breach 分布為 `shipping` 1 個。暖機期間的 `shipping` breach 窗 p95 最高為 488.8 ms。基線起算至驗收時間收集到 40 個完整觀測窗。還原設定寫入後、生效前仍有 1 個窗帶機制訊號。還原後收集到 25 個完整觀測窗。還原後的 SLO breach 分布為 `shipping` 2 個。還原後的 `shipping` breach 窗 p95 最高為 291.5 ms。12 個完整注入窗中，3 個含機制訊號，3 個出現 `shipping` breach，3 個同時出現兩者。注入期間 `shipping` p95 介於 76.4 至 498.7 ms。核對 480 筆 Checkout 訂單，0 筆缺失或重複。
- T21 `d7f4aaa1fe8542d1967faf90a5642184`。條件 `dataset-a`、強度 `60`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。4 個完整注入窗中，4 個含機制訊號，2 個出現 `ledger` breach，2 個同時出現兩者。核對 180 筆 Checkout 訂單，1 筆缺失或重複。`recovery` 失敗，原因為 `Fault-period Checkout orders did not all reach Accounting`。還原後收集到 37 個完整觀測窗。還原後的 SLO breach 分布為 `checkout` 2 個。還原後的 SLO 量測缺口 分布為 `payment` 1 個。還原後的 `checkout` breach 窗 p95 最高為 1098.8 ms。
- T21 `0175928c69164b6f9367b8126065bc1e`。條件 `dataset-a`、強度 `60`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `steady`。`baseline` 失敗，原因為 `Independent verifier did not confirm the required window`。基線收集到 77 個完整觀測窗。基線的 SLO breach 分布為 `checkout` 3 個、`payment` 1 個。基線的 SLO 量測缺口 分布為 `ledger` 1 個、`payment` 1 個。基線的 `checkout` breach 窗 p95 最高為 1149.2 ms。
- T21 `8553005ae6a24330a691f53859ded589`。條件 `dataset-a`、強度 `60`。reset 通過 `database`、`kafka`、`manifest`、`mocks`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `steady`。4 個完整注入窗中，4 個含機制訊號，2 個出現 `ledger` breach，2 個同時出現兩者。核對 180 筆 Checkout 訂單，0 筆缺失或重複。
- V24 `0b105db32d5b40ca9dab4572cce13ada`。條件 `region-a`、強度 `30`。基線使用映像 `asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656/shipping-quote-retry@sha256:c75727086f490b354047292b72aab4fdc91e14234d2f33fb56d639fbc3f6d94f`。reset 通過 `database`、`dns_tls`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `steady`。暖機觀測通過於 2026-12-05T01:24:00+00:00。還原穩定觀測通過於 2026-12-05T01:38:15+00:00。從還原設定到確認工作負載已套用約 35 秒。暖機期間收集到 8 個完整觀測窗。基線起算至驗收時間收集到 40 個完整觀測窗。還原設定寫入後、生效前仍有 1 個窗帶機制訊號。還原後收集到 20 個完整觀測窗。4 個完整注入窗中，4 個含機制訊號，4 個出現 `shipping` breach，4 個同時出現兩者。注入期間 `shipping` p95 介於 30.4 至 162.9 ms。核對 216 筆 Checkout 訂單，0 筆缺失或重複。
- N11 `3d83519ee5b145ea9d25f8bea7132723`。條件 `tenant-a`、強度 `500`。基線使用映像 `asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656/payment-hop@sha256:6322e4d0b98767c8e26e2426770ef86f71ab30bec31dbf47650bceda515029c9`。reset 通過 `database`、`dns_tls`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `checkout-step`。暖機觀測通過於 2026-12-05T01:48:15+00:00。還原穩定觀測通過於 2026-12-05T02:06:30+00:00。從還原設定到確認工作負載已套用約 67 秒。
- C04 `56f8c0afbf4046a7b252525634a2e89b`。條件 `peak`、強度 `1`。基線使用映像 `asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656/accounting-pool@sha256:e0fa036c841efe1f653bde45eb85538c946bfb1ab95681f0047b56f7e0812237`。reset 通過 `database`、`dns_tls`、`kafka`、`manifest`、`mocks`、`payment_namespace`、`probe_namespace`、`service_connectivity`、`valkey`、`workspace`。流量設定為 `checkout-step`。暖機觀測通過於 2026-12-05T01:48:45+00:00。還原穩定觀測通過於 2026-12-05T02:06:00+00:00。從還原設定到確認工作負載已套用約 13 秒。
