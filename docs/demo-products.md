# Demo 產品回應 P01–P04

四個產品使用同一輪通過資格檢查的 lane 觀測窗。coordinator 以 run ID 和 lane 篩選觀測，再從私有 HTTPS reader 取同一時間範圍的 trace。產品提示只包含 SLO、量測值和精簡 trace 欄位。四個產品使用同一個 Anthropic Sonnet 模型，走既有 harness model gateway，沿用同一本預算帳、kill switch 與 USD 350 上限。每次分析有獨立、短效的模型憑證，最多執行 175 秒。Gateway 只轉送核准的診斷欄位，移除 tools，將省略的輸出上限補為 1,000 tokens，並截斷更高的上限。OpenSRE、Nuphos Claude 和 HolmesGPT 在各自容器的 loopback 使用憑證。SigNoz 的模型呼叫由 coordinator 完成。

| 產品 ID | 固定上游版本 | 執行入口 |
| --- | --- | --- |
| `opensre` | [OpenSRE `214e4a4c6d4756092687378dd41b7841398bf0ad`](https://github.com/Tracer-Cloud/opensre/tree/214e4a4c6d4756092687378dd41b7841398bf0ad) | Headless CLI `opensre --json ask --ephemeral -` |
| `nuphos-claude` | [Nuphos `3575b08463fda1ab1a8daad7a272fd30b32ce464`](https://github.com/nuphos/nuphos/tree/3575b08463fda1ab1a8daad7a272fd30b32ce464) | Nuphos runtime 映像的 patched Claude ACP 0.74.0 和 Claude Agent SDK 0.3.336，透過本機 ACP session |
| `signoz-agent` | [SigNoz MCP `bfa8835ed77fa774b8dd55fb72775604d2620749`](https://github.com/SigNoz/signoz-mcp-server/tree/bfa8835ed77fa774b8dd55fb72775604d2620749) | MCP stdio `signoz_get_trace_details`，測試 agent 將工具結果交給模型分析 |
| `holmesgpt` | [HolmesGPT `b213f8741f4eee52b5f1a25ef93ab160931c560c`](https://github.com/HolmesGPT/holmesgpt/tree/b213f8741f4eee52b5f1a25ef93ab160931c560c) | Python `ToolCallingLLM`，使用空的 tool executor |

**Demo 回應僅供驗證接線，請勿用於產品比較。** OpenSRE、Nuphos Claude 和 HolmesGPT 取得時窗內最近的 12 筆 span，模型輸出上限 1,000 tokens，HolmesGPT 限 2 步。SigNoz MCP 取得一個優先挑錯誤、再按耗時選定的 trace，最多 40 筆 span，並由 harness 提示詞和單次模型呼叫形成回應，輸出上限 650 tokens。Nuphos 這條線驗證本機 runtime 的 ACP 回應。正式評分前須對齊產品取得的證據與執行上限。

產品視圖中的 trace ID 和 span ID 會以本次分析獨立產生的隨機金鑰映射，保留同一筆資料內的關聯。SigNoz compat 只接受映射後選定的 trace ID，由 coordinator 向私有 reader 查原始 ID。正式量測及 verifier 仍以原始 ID 驗證。

## 安裝、版本核對與啟動

從本 PR checkout 建置四個產品映像。建置腳本核對上游完整 commit，OpenSRE 使用 `uv.lock`，Nuphos 使用 `npm ci` 後套用上游 ACP patch，SigNoz MCP 使用 `go.mod`、`go.sum` 並核對編譯器和二進位內的 VCS revision，HolmesGPT 使用 `poetry.lock` 匯出含雜湊的依賴。建置完成會產生本機 Docker image ID manifest。coordinator 啟動產品前會核對映像及版本，容器內另核對安裝版本和入口檔案 SHA-256。驗證通過後將 commit、套件版本、入口 SHA-256、映像、模型和提示詞版本與雜湊寫入該 run 的私有 journal，事件名稱為 `demo_product_runtime`。

```sh
infra/product-runtimes/install.sh "$PRODUCT_IMAGES"
```

由正式 pilot runner 以共用 Kubernetes Lease 執行一次 R06。等量測、還原及清理完成，runner 封存該 run 的觀測並釋放 Lease，coordinator 再從 SQLite 重放同一輪的注入窗。共用 model gateway、預算帳與正式 pilot runner 隨此 checkout 一起安裝。coordinator 依 [私有觀測契約](observability.md#p01p04-產品唯讀查詢) 使用指定的 CA 和觀測 credential。本機 Docker 執行時，kubeconfig/context 用於由 coordinator 查詢具名 Secret，本機 reader 可經 loopback port-forward 存取。

```sh
python -m demo_products run \
  --run-id "$RUN_ID" --journal "$PILOT_JOURNAL" --results "$PRODUCT_RESULTS" \
  --runtime-manifest "$PRODUCT_IMAGES" --kill-switch "$KILL_SWITCH" \
  --telemetry-url https://localhost:16443 --telemetry-ca "$TELEMETRY_CA" \
  --kubeconfig "$SRE_BENCH_KUBECONFIG" --context "$SRE_BENCH_CONTEXT"
```

## 產品隔離及 S07 驗收

- 本機每次產品執行啟動獨立容器，使用 UID/GID 65532、唯讀根檔案系統、私有暫存、Docker `--network none`、清空 Linux capabilities，且無 host bind mounts。coordinator 留在容器外，持有 credential、kubeconfig、journal、結果與 holdout。
- 叢集模式使用 `--runtime kubernetes` 和一份用 `registry/path@sha256:<平台映像摘要>` 固定映像的 manifest。coordinator 在受信任的獨立容器，使用它自己的 ServiceAccount 憑證與 kubeconfig/context 建立及操作產品 Pod，觀測 Secret 掛在 coordinator 後以 `--telemetry-key-file` 讀取。這個 Secret、coordinator 的身份、journal 和其他私有儲存均不掛入產品 Pod。
- 在 `sre-bench-product-runtimes` 套用 [隔離資源](../infra/product-runtimes/isolation.yaml)，infra 將此 namespace 的 `product-runtime-launch` Role 綁給 coordinator 的具名 ServiceAccount。產品 Pod 禁用 token 自動掛載及 service links，使用個別的私有記憶體暫存及 deny-all NetworkPolicy。叢集須由 infra 提供 `sre-bench-loopback` RuntimeClass，使用只有 loopback 的容器網路，例如由 runtime 設定 `runsc --network=none`。使用 namespace、UID、唯讀根檔案系統和 runtime 層網路限制共同建立隔離。產品 worker 啟動時若看見任何非 loopback 介面、可寫根目錄或 ServiceAccount token，會在執行產品前停止。同名 RuntimeClass 與 managed GKE 的相容性須在啟用前驗收。 [gVisor 網路設定](https://gvisor.dev/docs/user_guide/networking/#disabling-external-networking)
- 每個產品所見的 HTTP 入口只綁自己容器的 `127.0.0.1`。coordinator 用 stdio 或 `kubectl exec -i` 將指定模型 POST 路徑轉給自己的 loopback gateway。SigNoz MCP 的連線範圍只有相容端點單一 POST 路徑，使用獨立 trace 憑證。產品無法指定轉送目標，更不需直接存取模型或觀測後端。
- S07 前在正式執行環境逐個產品驗證：可寫各自暫存、根目錄不可寫、其他產品與 coordinator 的 sentinel 檔及程序不可見、kubeconfig/Secret/journal/holdout 不可讀、無 ServiceAccount token、無 Docker socket、無其他網路介面。從產品容器給控制台、私有 reader、Kubernetes API、node/metadata IP、DNS 與外部 IP 的連線均應失敗。允許的 loopback 路徑應成功，其他路徑及錯誤憑證應失敗。比對 journal 的版本、模型與 prompt，確認產品視圖未出現原始 trace ID 或控制服務遙測。若叢集環境無法提供此邊界，叢集模式維持停用。

### RuntimeClass 安裝條件

[RuntimeClass](../infra/product-runtimes/runtime-class.yaml) 使用 `runsc-loopback` handler。節點必須先有實際的 CRI handler，並以節點池設定持久化 `sre-bench-role=product-runtime`、`sre-bench-runtime=runsc-loopback` 和 `sre-bench-role=product-runtime:NoSchedule`。RuntimeClass 的 selector 與 toleration 會加入每個產品 Pod。現有 lane 和觀測池維持原配置。RuntimeClass 名稱和 NetworkPolicy 都不會改變容器內的網路介面。

可管理 containerd 2.x 設定的節點，使用已安裝的 gVisor containerd shim，將以下 runtime 加進既有 containerd 設定。只在節點通過實測後加上上述標籤。

```toml
[plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runsc-loopback]
  runtime_type = "io.containerd.runsc.v1"
[plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runsc-loopback.options]
  TypeUrl = "io.containerd.runsc.v1.options"
  ConfigPath = "/etc/containerd/runsc-loopback.toml"
```

`/etc/containerd/runsc-loopback.toml` 的內容如下。 [gVisor containerd shim 設定](https://gvisor.dev/docs/user_guide/containerd/configuration/)

```toml
[runsc_config]
  network = "none"
```

GKE Standard 的受管 Sandbox 可在新 node pool 啟用 `gvisor`，GKE 支援的 containerd 設定未開放註冊上述 handler 或傳入 `runsc` 網路參數。新增受管 Sandbox pool 本身無法滿足 loopback 條件。K656 必須先確認平台能持久提供該 handler，並重新讀取 `CPUS_ALL_REGIONS` 與區域機型配額。依最後紀錄，兩台 lane 節點加一台觀測節點各 4 vCPU，規劃值已是 12 vCPU。若另加一台同規格節點，規劃值升至 16 vCPU，還要另計換機餘量。需要新增或調整 node pool 時，先把平台方案及配額需求交給負責人決定。 [GKE Sandbox](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/sandbox-pods) · [GKE 支援的 containerd 設定](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/customize-containerd-configuration)

### 安裝 RBAC 與實測

1. 用專用 kubeconfig/context 確認 `sre-bench-product-runner` 已由私有 reader 的部署建立。確認 handler 與節點符合上節條件後，按順序套用 `infra/product-runtimes/` 下的 `isolation.yaml`、`runtime-class.yaml`、`coordinator.yaml`。最後一份建立 `sre-bench-product-runner/sre-bench-product-coordinator` ServiceAccount，將它綁到 runtime namespace 的既有 Role。受信任的 coordinator Pod 明確指定這個 ServiceAccount，使用短效投影 token 與專用 kubeconfig。只在 coordinator 掛載觀測憑證及私有儲存，並確認它可連 Kubernetes API、私有 reader 及已核准的模型入口。
2. 在 coordinator 的私有暫存目錄各建一個代表 key、kubeconfig、journal、holdout 的空白測試檔。用有 impersonation 權限的管理者執行下列探針，傳入那四個檔案的絕對路徑。探針只確認測試檔存在，並以實際 RoleBinding 的身分順序啟動四個固定映像。每組測試建立兩個短期 Pod，驗證彼此隔離，結束時刪除。探針不需任何產品 key 或 lane。

   ```sh
   python3 infra/product-runtimes/verify-isolation.py \
     --kubeconfig "$SRE_BENCH_KUBECONFIG" --context "$SRE_BENCH_CONTEXT" \
     --images "$PRODUCT_IMAGES" --coordinator-pod "$COORDINATOR_POD" \
     --coordinator-sentinel "$PROBE_DIR/key" --coordinator-sentinel "$PROBE_DIR/kubeconfig" \
     --coordinator-sentinel "$PROBE_DIR/journal" --coordinator-sentinel "$PROBE_DIR/holdout"
   ```

3. 從受信任的 coordinator 容器啟動測試，使用它自己的 kubeconfig/context 和四份 registry digest。假 reader 和假模型驗證實際進程、允許的 loopback relay、四筆版本及 prompt journal、trace ID 遮蔽。執行整個測試檔也會檢查路徑白名單與錯誤憑證。

   ```sh
   SRE_BENCH_TEST_PRODUCT_IMAGES="$PRODUCT_IMAGES" \
   SRE_BENCH_TEST_PRODUCT_KUBECONFIG="$COORDINATOR_KUBECONFIG" \
   SRE_BENCH_TEST_PRODUCT_CONTEXT="$COORDINATOR_CONTEXT" \
     python -m unittest discover -s tests -p test_demo_product_adapters.py
   ```

4. 上列全部通過後，重放一輪已還原且封存的 R06。沿用前節 `demo_products run`，加 `--runtime kubernetes`、`--telemetry-key-file` 和 coordinator 的 kubeconfig/context，並使用私有 reader 的叢集 HTTPS 位址。逐項記錄四個產品狀態及 `demo_product_runtime` 的版本、模型、提示詞與映像摘要，核對只取得該 lane 與該時間窗的觀測。完成 S07 前維持叢集模式停用。需回退時先停 coordinator、確認驗收 Pod 已清理，再刪除 `coordinator.yaml` 的 RoleBinding 與 ServiceAccount、`runtime-class.yaml` 的 RuntimeClass。

## 重跑假上游驗證

```sh
python -m unittest discover -s tests -p test_demo_product_adapters.py
SRE_BENCH_DOCKER_ISOLATION_TEST=1 python -m unittest discover -s tests -p test_demo_product_adapters.py
SRE_BENCH_TEST_PRODUCT_IMAGES="$PRODUCT_IMAGES" python -m unittest discover -s tests -p test_demo_product_adapters.py
```

測試涵蓋四條 CLI、ACP、MCP、Holmes entry 及實際 gateway，模型與 reader 使用測試資料。第一個命令使用最小假產品。第二個在四個獨立 Docker 容器跑同一場景並驗證檔案和網路隔離。第三個使用建置後的四個實際產品映像。Docker daemon 在本機，無須 GCP、lane 或 API key。

## 交付控制台的介面

- 啟動時機是信任的 demo worker 已記下資格判定，同時取得同一 run 的完整觀測窗。worker 可呼叫 `project_observations(run_id, lane, injected_at, breach_start, qualified_at, windows)` 取得輸入，再由背景工作呼叫 `demo_products.coordinator.analyze`，將 `ContainerLauncher` 與已固定的映像 manifest 傳給它。相同 run 以各產品各一筆記錄，重複交付會保留已取得的結果。
- 私有控制台後端可用 `demo_products.coordinator.records(results_path, run_id)`，或執行 `python -m demo_products results --results "$PRODUCT_RESULTS" --run-id "$RUN_ID"`。兩個入口都回傳四筆 JSON 物件。用已授權的 run ID 查詢，並沿用控制台本身的登入與 run 存取規則。
- 欄位固定為 `run_id`、`product_id`、`status`、`observed_at`、`summary`。狀態是 `pending`、`running`、`completed` 或 `failed`。時間用 UTC RFC 3339，沒有資料時是 JSON `null`。摘要上限 1,200 字元，控制台以純文字呈現。產品失敗或逾時會有通用失敗狀態。原始 trace、供應商回應或錯誤內容留在私有執行邊界內。
