"""Render the real-lane pilot record from the append-only journal."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from catalog.loader import load_catalog
from injector.verifier import SLOS

BASELINE_RETESTS = ("R06", "I35", "R10")
INFRA_RETESTS = ("C01", "C04", "N11", "N12", "T22", "V24", "V28", "K30", "K31", "I34")
POST_MAINTENANCE_RETESTS = ("R06", "K30", "K31")
REQUIRED_STAGES = {"baseline", "inject", "qualified", "restore", "recovery", "cleanup", "pilot_lease_released"}


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def read(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT seq, stamp, run_id, kind, payload FROM events
            WHERE run_id IN (SELECT run_id FROM events WHERE kind='pilot_lease_acquired')
            ORDER BY seq""").fetchall()
    return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]


def read_cloud_budget(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        row = db.execute("""SELECT payload FROM events
            WHERE run_id='' AND kind='cloud_budget' ORDER BY seq DESC LIMIT 1""").fetchone()
    return json.loads(row[0]) if row else None


def summarize(events):
    runs = defaultdict(dict)
    for row in events:
        run = runs[row["run_id"]]
        kind = row["kind"]
        stage = row["payload"] | {"stamp": row["stamp"]}
        if kind in {"failed", "cleanup_error"} and kind in run:
            run.setdefault("additional_failures", []).append(stage)
        else:
            run[kind] = stage
    by_mechanism = defaultdict(list)
    for run_id, stages in runs.items():
        lease = stages["pilot_lease_acquired"]
        by_mechanism[lease["mechanism"]].append((run_id, lease["lane"], stages))
    return by_mechanism


def window_diagnostics(windows, phase, signals=()):
    if not windows:
        return []
    facts = [f"{phase}收集到 {len(windows)} 個完整觀測窗"]
    breached = {slo: sum(slo in window["breached"] for window in windows) for slo in SLOS}
    missing = {slo: sum(slo not in window["measured"] for window in windows) for slo in SLOS}
    for description, counts in (("SLO breach", breached), ("SLO 量測缺口", missing)):
        affected = "、".join(f"`{slo}` {count} 個" for slo, count in sorted(counts.items()) if count)
        if affected:
            facts.append(f"{phase}的 {description} 分布為 {affected}")
    signal_counts = {signal: sum(signal in window["signals"] for window in windows) for signal in signals}
    seen_signals = "、".join(f"`{signal}` {count} 個" for signal, count in sorted(signal_counts.items()) if count)
    if seen_signals:
        facts.append(f"{phase}觀測到 {seen_signals}")
    for slo in ("checkout", "shipping"):
        points = [window.get("counts", {}).get(f"{slo}_p95_ms") for window in windows if slo in window["breached"]]
        measured = [point for point in points if point is not None]
        if measured:
            facts.append(f"{phase}的 `{slo}` breach 窗 p95 最高為 {max(measured):g} ms")
    return facts


def passed(stages):
    return (REQUIRED_STAGES <= stages.keys()
            and not {"failed", "cleanup_error"}.intersection(stages)
            and stages.get("fault_orders_reconciled", {}).get("missing_or_duplicate") == 0
            and bool(stages.get("pilot_observations", {}).get("windows")))


def repeat_summary(results, mechanisms, campaign=None):
    for fault in mechanisms:
        closed = set()
        baselines = set()
        injected = set()
        confirmed = set()
        for _, _, stages in results.get(fault, []):
            lease = stages["pilot_lease_acquired"]
            repeat = lease.get("repeat")
            if not repeat or lease.get("campaign") != campaign:
                continue
            if "baseline" in stages:
                baselines.add(repeat)
            if "inject" in stages:
                injected.add(repeat)
            if "pilot_lease_released" in stages and "cleanup" in stages:
                closed.add(repeat)
            if passed(stages):
                confirmed.add(repeat)
        yield (f"- {fault} 已清理 {len(closed)}/3 個編號輪次，基線通過 {len(baselines)} 輪，"
               f"實際注入 {len(injected)} 輪，完整通過 {len(confirmed)} 輪。")


def markdown(events, cloud_budget=None):
    results = summarize(events)
    catalog = load_catalog()
    yield "# K656 真實 lane 無 agent pilot 報告"
    yield ""
    yield "基線要求四項 SLO 連續健康 600 秒。資格驗證要求目錄中的機制訊號和指定 SLO breach 同時出現在同一個已完成的觀測窗。還原後要求 300 秒健康窗及訂單逐筆核對。完整通過也要求釋放 lane 租約並保存觀測窗。"
    yield ""
    yield "新版 reset 檢查 Deployment、服務連線、合成交易世代、空 Kafka topic 和 offset、空 Valkey keyspace、付款 fixture 與私有 workspace。各輪的 `dns_tls` 記錄代表該次以 lane 內觀測 Pod 驗證私有 Gateway 網域、CA 與 `/api/products` 回應。"
    if cloud_budget and cloud_budget.get("source") == "gcp_resource_inventory_estimate":
        inventory = cloud_budget["inventory"]
        yield ""
        yield (f"GCP 費用採資源清單及單價估算。{utc(cloud_budget['sampled_at'])} 樣本已發生金額約 "
               f"USD {cloud_budget['accrued'] / 1_000_000:.2f}，預留金額約 USD {cloud_budget['reserved'] / 1_000_000:.2f}。"
               f"盤點共 {inventory['node_count']} 個節點、{inventory['visible_disks']} 個磁碟、"
               f"{inventory['registry_gib']:.3f} GiB Registry 映像及 {inventory['build_minutes']} 個 Cloud Build 分鐘。"
               "估算方法見 [lane 契約](contracts.md)。")
    if any(stages["pilot_lease_acquired"].get("repeat") for fault in BASELINE_RETESTS
           for _, _, stages in results.get(fault, [])):
        yield ""
        yield "## 健康基線重跑"
        yield ""
        yield "舊版 R06 的 `checkout-peak` 基線有 11 個超標窗，每窗均有未回傳有效訂單的 Checkout，當時沒有 Catalog 限流訊號。I35 舊版首輪的 49 個超標窗均為配送 p95 超過 250 ms，當時沒有集中過期訊號。兩條 lane 均查無 HPA，付款 fixture 曾因 OOM 重啟。舊版發布器每窗讀取付款歷史，新版使用當窗 trace ID 唯讀查詢，並獨立排程探測流量。R10 舊版記錄中，清空控制 ConfigMap 後仍有 4 個配送拒絕連線觀測窗。"
        yield ""
        yield "每輪使用正式流量確認 75 秒暖機後，另開 600 秒健康基線。代理需讀到空設定，Catalog 需完成 rollout，才開始確認 30 秒穩定窗，再另開 300 秒恢復窗。四項 SLO、最低樣本數及所需機制發作次數沿用原值。"
        yield ""
        yield from repeat_summary(results, BASELINE_RETESTS)
    yield ""
    yield "## Infra 接線後三輪驗收"
    yield ""
    if any(stages["pilot_lease_acquired"].get("campaign") == "post-maintenance"
           for fault in ("K30", "K31") for _, _, stages in results.get(fault, [])):
        yield "此處保留初次排程的結果。K30 和 K31 的後續三輪驗收列在維護後補跑。"
        yield ""
    yield from repeat_summary(results, INFRA_RETESTS)
    if any(stages["pilot_lease_acquired"].get("campaign") == "post-maintenance"
           for fault in POST_MAINTENANCE_RETESTS for _, _, stages in results.get(fault, [])):
        yield ""
        yield "## 維護後補跑"
        yield ""
        yield "每個機制補跑三輪。逐輪檢查新部署的 `pg_hba` 規則，驗收沿用上述基線、同窗故障與 SLO、恢復及清理條件。"
        yield ""
        yield from repeat_summary(results, POST_MAINTENANCE_RETESTS, "post-maintenance")
    complete = sum(any(passed(stages) for _, _, stages in attempts) for attempts in results.values())
    total = sum(definition["pilot"] for definition in catalog.values())
    yield ""
    yield f"完整通過 {complete}/{total} 個機制。下表時間為 UTC。注入欄是開始套用故障的時間。— 表示當時沒有這個階段的驗收紀錄。"
    yield ""
    yield "| 機制 | Lane | Run | 基線 | 注入 | 機制與 SLO breach | 還原 | 恢復驗收 | 清理 |"
    yield "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"
    for fault, definition in catalog.items():
        if not definition["pilot"]:
            continue
        if fault not in results:
            yield f"| {fault} | — | 未執行 | — | — | — | — | — | — |"
        attempts_by_round = defaultdict(int)
        for run, lane, stages in results.get(fault, []):
            lease = stages["pilot_lease_acquired"]
            repeat = lease.get("repeat")
            campaign = lease.get("campaign")
            label = f"`{run}`"
            if repeat:
                attempts_by_round[campaign, repeat] += 1
                attempt = attempts_by_round[campaign, repeat]
                round_label = f"{'維護後' if campaign == 'post-maintenance' else '重跑'} {repeat}"
                if attempt > 1:
                    round_label += f" · 補跑 {attempt - 1}"
                label = f"{round_label} · {label}"
            cells = [fault, lane, label]
            for name in ("baseline", "inject", "qualified", "restore", "recovery", "cleanup"):
                if stage := stages.get(name):
                    stamp = stage.get("started", stage["stamp"]) if name == "inject" else stage["stamp"]
                    cells.append(utc(stage.get("breach_start", stage.get("confirmed_at", stamp))))
                else:
                    failed_stage = stages.get("failed", {}).get("failed_stage")
                    if name == "baseline" and failed_stage == "warmup":
                        cells.append("暖機未通過")
                    elif failed_stage == name or (name == "qualified" and (
                        {"qualification_timeout", "qualification_error"} & stages.keys() or failed_stage == "qualify"
                    )):
                        cells.append("未通過")
                    else:
                        cells.append("—")
            yield "| " + " | ".join(cells) + " |"
    yield ""
    yield "## 驗證摘要"
    yield ""
    for fault, runs in results.items():
        for run, _, stages in runs:
            facts = []
            lease = stages["pilot_lease_acquired"]
            if "condition" in lease and "intensity" in lease:
                facts.append(f"條件 `{lease['condition']}`、強度 `{lease['intensity']}`")
            if images := lease.get("variant_images"):
                facts.append("基線使用映像 " + "、".join(f"`{image}`" for image in images.values()))
            if reset := stages.get("reset"):
                facts.append("reset 通過 " + "、".join(f"`{check}`" for check in reset["checks"]))
                if traffic := reset.get("traffic"):
                    facts.append(f"流量設定為 `{traffic}`")
            for phase, label in (("warmup", "暖機"), ("stabilized", "還原穩定")):
                if stage := stages.get(phase):
                    facts.append(f"{label}觀測通過於 {utc(stage['confirmed_at'])}")
            if healthy := stages.get("recovery_healthy"):
                facts.append(f"還原後連續健康 {healthy['seconds']} 秒，確認於 {utc(healthy['confirmed_at'])}")
            if effective := stages.get("restore_effective"):
                elapsed = effective["confirmed_at"] - stages["restore"]["stamp"]
                facts.append(f"從還原設定到確認工作負載已套用約 {max(0, round(elapsed))} 秒")
            spec = catalog[fault]["verifier"]
            signals = set(spec["signals"])
            slo = spec["slo"]
            observed = stages.get("pilot_observations", {}).get("windows", [])
            if "warmup_started" in stages and "baseline_started" in stages:
                warmup = [item for item in observed if stages["warmup_started"]["start"] <= item["start"]
                          and item["end"] <= stages["baseline_started"]["start"]]
                facts.extend(window_diagnostics(warmup, "暖機期間"))
                baseline_end = stages.get("inject", {}).get("started")
                if baseline_end is not None:
                    verified_end = stages["baseline"]["confirmed_at"]
                    baseline = [item for item in observed if stages["baseline_started"]["start"] <= item["start"]
                                and item["end"] <= verified_end]
                    facts.extend(window_diagnostics(baseline, "基線起算至驗收時間"))
                    before_inject = [item for item in observed if verified_end <= item["start"]
                                     and item["end"] <= baseline_end]
                    if any(item["breached"] or set(item["measured"]) != SLOS for item in before_inject):
                        facts.extend(window_diagnostics(before_inject, "基線驗收時間至注入前"))
                if elapsed := stages.get("restore_effective"):
                    propagating = [item for item in observed if stages["restore"]["stamp"] <= item["start"]
                                   and item["end"] <= elapsed["confirmed_at"]]
                    residual = sum(not signals.isdisjoint(item["signals"]) for item in propagating)
                    if residual:
                        facts.append(f"還原設定寫入後、生效前仍有 {residual} 個窗帶機制訊號")
                recovery = stages.get("recovery_healthy") or stages.get("recovery")
                if "recovery_started" in stages and recovery:
                    recovering = [item for item in observed if stages["recovery_started"]["start"] <= item["start"]
                                  and item["end"] <= recovery["confirmed_at"]]
                    facts.extend(window_diagnostics(recovering, "還原後"))
            if "pilot_observations" in stages and "inject" in stages:
                end = stages.get("restore", {}).get("stamp", float("inf"))
                windows = [item for item in observed
                           if stages["inject"]["started"] <= item["start"] and item["end"] <= end]
                mechanism_windows = sum(signals <= set(item["signals"]) for item in windows)
                breached_windows = sum(slo in item["breached"] for item in windows)
                both = sum(signals <= set(item["signals"]) and slo in item["breached"] for item in windows)
                facts.append(f"{len(windows)} 個完整注入窗中，{mechanism_windows} 個含機制訊號，"
                             f"{breached_windows} 個出現 `{slo}` breach，{both} 個同時出現兩者")
                timings = [window.get("counts", {}).get(f"{slo}_p95_ms") for window in windows]
                timings = [point for point in timings if point is not None]
                if timings:
                    facts.append(f"注入期間 `{slo}` p95 介於 {min(timings):g} 至 {max(timings):g} ms")
            if ledger := stages.get("fault_orders_reconciled"):
                facts.append(f"核對 {ledger['count']} 筆 Checkout 訂單，{ledger['missing_or_duplicate']} 筆缺失或重複")
                if ledger.get("checkout_source") == "follow":
                    facts.append("逐筆核對使用執行期間持續讀取的 Checkout 紀錄")
                elif ledger.get("checkout_source") == "follow_and_recent":
                    facts.append("逐筆核對合併執行期間與近期的 Checkout 紀錄")
            for key in ("fault_order_diagnosis", "pilot_diagnosis"):
                if diagnosis := stages.get(key):
                    facts.extend(finding.rstrip("。") for finding in diagnosis["findings"])
            if failure := stages.get("failed"):
                reason = failure["reason"]
                if "Reauthentication failed" in reason and "gke-gcloud-auth-plugin" in reason:
                    reason = "GCP authentication requires interactive reauthentication"
                if failure["failed_stage"] == "reset" and "timed out" in reason:
                    if "kafka-get-offsets.sh" in reason:
                        reason = "Kafka offset read timed out"
                    if "kafka-topics.sh" in reason and "--create" in reason:
                        reason = "Kafka topic creation timed out"
                if (fault == "K30" and failure["failed_stage"] == "inject"
                        and all(term in reason for term in ("kafka-configs.sh", "--describe", "timed out"))):
                    reason = "Kafka producer quota read timed out"
                facts.append(f"`{failure['failed_stage']}` 失敗，原因為 `{reason}`")
                bounds = {
                    "warmup": ("warmup_started", "暖機"),
                    "baseline": ("baseline_started" if "baseline_started" in stages else "reset", "基線"),
                    "stabilize": ("stabilize_started", "還原穩定期間"),
                    "recovery": ("recovery_started" if "recovery_started" in stages else "restore", "還原後"),
                }
                if failed_phase := bounds.get(failure["failed_stage"]):
                    begin, phase = failed_phase
                    if begin in stages:
                        period = [window for window in observed if stages[begin]["stamp"] <= window["start"]
                                  and window["end"] <= failure["stamp"]]
                        facts.extend(window_diagnostics(period, phase, signals))
            if cleanup_error := stages.get("cleanup_error"):
                reason = cleanup_error["reason"]
                if "exec deploy/kafka --" in reason and "exit code 137" in reason:
                    reason = "Kafka administration process exited with code 137"
                facts.append(f"清理期間回報 `{reason}`")
                cleanup = stages.get("cleanup", {})
                if cleanup.get("resumed") and "pilot_lease_released" in stages:
                    facts.append(f"後續確認清理完成並釋放租約（{utc(cleanup['stamp'])}）")
            if retired_topic := stages.get("kafka_test_topic_removed"):
                facts.append(f"已確認當輪 Kafka 測試 topic `{retired_topic['topic']}` 移除")
            for additional in stages.get("additional_failures", []):
                if not any(additional["reason"] in fact for fact in facts):
                    facts.append(f"另一次執行中止原因為 `{additional['reason']}`")
            if facts:
                yield f"- {fault} `{run}`。" + "。".join(facts) + "。"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    events = read(args.journal)
    if args.json:
        print(json.dumps(events, ensure_ascii=False, indent=2))
    else:
        print("\n".join(markdown(events, read_cloud_budget(args.journal))))


if __name__ == "__main__":
    main()
