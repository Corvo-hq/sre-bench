# Pilot 驗證與重跑協定

每次取得 pilot 租約計一次，以 run UUID 記錄。基線失敗、未實際注入、機制或 SLO 未達標、對帳失敗、清理失敗及中斷皆留在原分母。報告同時列出注入、資格通過及完整通過，並按流程分開。曾通過一次的機制數供覆蓋率參考。

試跑前鎖定條件、強度、digest、流量、lane、執行順序和三個編號輪次。以同一版程式、觀測路徑及驗證規則連續跑三輪，至少兩輪完整通過才保留該條件。每輪同一案例只有一次判定。負面結果保留原條件與輪次。若要改條件或版本，先寫新排程並開新 cohort。預先依機制分類、條件、強度與案例 ID 排出同分層替補，逐一遞補未達標的條件。替補有自己的三輪及分母。

只有能由獨立來源證明的 harness 或雲端中斷可補原輪，例如雲端中斷事件或 API Server 不可用。保留原 run 與證據，記錄替補及原 run ID、判定時間和外部證據。SLO 超標、機制訊號缺失、無訊號且超標或恢復逾時都保留為該輪判定。報告上的 harness 分類供調查。Queue 遇到任何非零退出即停，新工作由維護人員按原排程、外部證據及清理結果提交。報告依流程及具名 cohort 列出資格。未標記的歷史輪次保留原紀錄。重複輪次由維護人員核對外部替補證據，自動報告在查驗前顯示未合格。

## 歷史流程與驗收

| 流程 | 判定和操作 |
| --- | --- |
| legacy | 舊觀測及 reset。逐次保留實際寫入的階段。 |
| unknown | 識別流程前中止或缺紀錄。 |
| observed-v2 | 獨立 publisher、唯讀 observer、私有 DNS/TLS 與付款 namespace 檢查，以及 reset／qualify 的 pg_hba 檢查。暖機 75 秒，基線 600 秒，還原生效後等 30 秒穩定，再驗 300 秒連續健康。資格每個 episode 至少一個 15 秒共現窗。D16、D17、T21 的 Opus 複驗使用受審版和此流程。 |
| observed-v3 | 同一觀測管線。注入所需每個 digest 都須用於同一 run 的 600 秒正常流量基線。每個 episode 要求兩個連續 15 秒共現窗，重複 episode 之間要量到對應 SLO 恢復。最後一個資源還原後，以同世代再驗 300 秒健康並封存，才關閉 lifecycle、釋放共用 Kubernetes Lease。 |

健康窗要求四項 SLO 均可量測、未超標、訂單不變式成立、當輪機制訊號已消失。原始門檻見 [probe](../harness/live/probe.py)。清理後核對原 Kafka 環境值、測試 topic 已移除、變體工作負載回到固定原 digest、暫用購物車與 SQL 資源按當輪清除、世代已關閉且 profile 為空。Reset 檢查合成識別碼和當輪 key pattern、起始 Kafka offset、服務連線、空白工作區及工作負載就緒。其他世代可能仍有資料。DNS/TLS 檢查查私有網域、CA 及 Gateway 回應。每筆成功 Checkout 另與唯讀訂單資料核對唯一入帳、配送與商品。

## 觀測來源及限制

每筆紀錄列出機制與 SLO 共現的完整窗數及全部注入窗數。服務 SLO 來自無注入寫權的 Checkout、Shipping、付款和入帳觀測。部分機制的指標由執行程式提供，再由唯讀 bridge 蒐集。這提供觸發與服務受影響的共現證據。正式長窗告警是否成立由告警管線量測。

資格判定分開記錄採樣截止和發布截止。Pilot 及沿用它的正式產品 runner 在 `qualify_pg_hba` 通過後維持原 270 秒採樣期限。共用 `Runner` 沿用原 300 秒資格階段作為採樣期限。Publisher 最早在窗結束 42 秒後發布，缺付款證據時可等至 90 秒，runner 因此再保留 105 秒收齊截止前已結束的窗。等候期間仍持有 Lease，故障維持啟用。收到合格窗即可繼續，發布截止後逾時則進入還原。Journal 的 `qualification_window` 記錄 `start`、`window_end` 和 `publication_deadline`，可與 publisher log 的發布時間比對。兩個連續 15 秒共現窗、機制訊號、SLO 和健康門檻照原規則判定。使用新版本開跑時，依上方協定另開 cohort。

調查逾時時，先用同一世代的觀測快照比對窗的起訖、`signals`、`measured`、`breached` 與 `invariants_ok`，再對照 publisher log 的寫出時間。若只量到 Checkout 和 Shipping，依窗時間核對 observer bridge 的付款／入帳查詢和 `sre-bench-observer-evidence` 的發布情況。連續健康仍須重算，掉窗與實際超標都會中斷累計。

Bridge 每次輪詢先把讀到的 Checkout 樣本留在記憶體，依世代、trace 和訂單去重。窗開始 48 秒後才比對付款與入帳，超過 120 秒就淘汰樣本。這讓已讀取的樣本跨過 kubelet 日誌輪替仍可對帳。若橋接器重啟，或樣本在首次成功讀取前已輪替，該窗仍可能缺證據。升級 bridge 時在排程空檔，依現有單一寫入者流程切換，並確認新窗四項皆可量測。

| 機制 | 觸發訊號來源 |
| --- | --- |
| R06 | Product Catalog 的 cgroup 或 cAdvisor CPU 限流計數，另有工作負載 CPU 設定紀錄。 |
| T21 | PostgreSQL 的活動連線與 blocking PID 關係。 |
| T22 | Valkey 版本實際讀取與庫存／購物車回應，由購物車變體記錄。 |
| K30 | Kafka 配額與 producer 狀態，以及 checkout backlog 的程式紀錄。 |
| C01、C04、N12、V28、I34、K31 | Checkout、Accounting、Shipping、Catalog 變體的 deadline、連線池、重試或佇列紀錄。 |
| D16、R10、N11、D17、V24、I35 | 付款／傳輸／報價測試服務及客戶端操作事件。 |

變體或代理操作事件覆蓋大多數機制。正式報告應標明仍缺獨立觸發指標的機制。共同診斷軌只提供 lane、時間及服務範圍內的固定欄位投影。原始 profile、探針、注入程式日誌、掛載及 SQL 定義留給受信任的控制與觀測身分。正式產品原生軌須在 S07 前用實際 agent 身分驗證資料隔離。

## S07 觀測隔離驗收

在空閒 lane 以本版源碼建置變體及私有 proxy，固定 digest 並透過原 pilot 流程依序驗證 600 秒基線、注入、機制與 SLO 同窗、還原及清理。兩端 writer 都換到本版後，開啟 `SRE_BENCH_PROFILE_FORMAT=opaque-v1`。新版應用及代理可讀兩種格式，舊映像只讀既有格式。切換前先讓 lane 的活動 profile 清空，核對觀測程式接受新舊 marker，並在需回退時先用同 Lease 還原該輪。控制面內部維持以目錄名稱選 driver。profile 的代碼只用於移除 lane 資料裡的機制名稱。

獨立觀測程式透過受限 Kubernetes 日誌與既有觀測管線讀取原始 marker。產品的私有遙測 reader 需部署同版查詢，在資料庫排除各訊號的控制服務，以及日誌的新舊 marker。用 observer 與實際產品身分查同一段演練時間，確認 observer 取得機制訊號，產品仍讀到一般服務症狀。使用產品身分分別查日誌、traces、metric 樣本和 metric 名稱，確認四個端點均排除控制服務送出的資料。原生軌須以實際 agent kubeconfig 執行下列驗收，核對所有原生 agent 身分對兩條 lane 的實際授權。

```sh
python3 -m harness.live.agent_isolation lane-01 \
  --inventory-kubeconfig "$TRUSTED_INVENTORY_KUBECONFIG" \
  --agent-kubeconfig "$AGENT_KUBECONFIG" --agent-subject "$AGENT_SUBJECT" --context "$BENCH_CONTEXT"
```

清單涵蓋目前存在的 Pod、工作負載、具名 ConfigMap、服務拓撲、Lease、兩個 Events API 與叢集層級的 Nodes。用受信任的清單身分取物件名稱，再以 agent 本身的憑證確認 Kubernetes 授權拒絕。也要驗證該身分不能另取叢集憑證、連到原始 SigNoz／ClickHouse 或直接存取 kubelet。對外呈現的 Kubernetes 診斷資料走共同診斷軌的欄位投影。用寫入 broker 辦理原生軌修復。任何隔離檢查失敗先停排 S07，保持 agent 與控制、觀測及 holdout 的憑證分離。

原生產品程序另須通過 [產品容器隔離驗收](demo-products.md#產品隔離及-s07-驗收)。需從實際執行的產品容器驗證 coordinator 檔案與網路不可達、資料經核准的 loopback 入口，以及映像與提示詞身分已記錄。

## 操作

`python -m harness.live.pilot_queue JOURNAL LANE QUEUE.json --kubeconfig … --context … --lease-uid …` 依序讀取排程。排程格式見 [lane 契約](harness-contract.md)。原 writer 失聯時使用 `python -m harness.live.pilot_recovery recover JOURNAL LANE RUN --kubeconfig … --context … --lease-uid … --previous-writer-stopped`。先確認原 writer 與子程序已停、操作結果已收斂。復原結果會留下自動事件，原嘗試判定仍保留。人工註記使用 `python -m harness.live.pilot_recovery note JOURNAL RUN --code operator --text …`，原文留在受限 journal，公開報表只呈現是否有人工註記。
