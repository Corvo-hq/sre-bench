"""Render the real-lane pilot record from the append-only journal."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from catalog.loader import load_catalog
from injector.verifier import SLOS

REQUIRED_STAGES = {"baseline", "inject", "qualified", "restore", "recovery", "cleanup", "pilot_lease_released"}
CURRENT_STAGES = {"warmup", "restore_effective", "stabilized", "recovery_healthy", "qualify_pg_hba"}
CURRENT_RESET = {"dns_tls", "payment_namespace", "pg_hba"}
REVIEW_HEAD = "8d031386820a2fe1bc4af1c04931113a9d3b12bc"
REVIEW_LAST_ATTEMPT = "d6554465"

# Classify from machine-recorded events only. Historical free text is never public evidence.
INFRA_ERRORS = {
    "Cloud budget update is missing or stale": "cloud_budget_stale",
    "Kafka offset read timed out after two attempts": "kafka_offset_timeout",
    "Kafka producer quota read timed out after two attempts": "kafka_admin_timeout",
    "Lane observer sql query failed": "observer_sql_unavailable",
    "Lane ConfigMap operation failed": "kubernetes_api_failure",
    "Lease request failed": "kubernetes_lease_unavailable",
    "Lease renewal interrupted this run": "kubernetes_lease_renewal_failed",
}
MANUAL_EVENTS = {"fault_order_diagnosis", "pilot_diagnosis", "pilot_operator_note"}


def failure_code(event):
    reason = event.get("reason", "")
    if reason in INFRA_ERRORS:
        return INFRA_ERRORS[reason]
    if "gke-gcloud-auth-plugin" in reason and "Reauthentication failed" in reason:
        return "gcp_authentication"
    if reason.startswith("Command '['kubectl'") and "timed out" in reason:
        return "kubernetes_command_timeout"
    return None


def workflow(stages):
    lease = stages["pilot_lease_acquired"]
    if lease.get("workflow") == "observed-v3":
        return "observed-v3"
    if "warmup_started" in stages or CURRENT_RESET <= set(stages.get("reset", {}).get("checks", ())):
        return "observed-v2"
    if "reset" in stages or "inject" in stages:
        return "legacy"
    return "unknown"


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
        stage = row["payload"] | {"stamp": row["stamp"], "seq": row["seq"]}
        if kind in {"failed", "cleanup_error"} and kind in run:
            run.setdefault("additional_failures", []).append(stage)
        else:
            run[kind] = stage
    by_mechanism = defaultdict(list)
    for run_id, stages in runs.items():
        if not (lease := stages.get("pilot_lease_acquired")):
            continue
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
    version = workflow(stages) if "pilot_lease_acquired" in stages else "unknown"
    if version == "observed-v3" and (
        not CURRENT_STAGES <= stages.keys() or not CURRENT_RESET <= set(stages.get("reset", {}).get("checks", ()))
        or any(stages.get(key, {}).get("source") != "pilot-runner"
               for key in ("cleanup", "post_cleanup_health", "pilot_observations", "pilot_lease_released"))
    ):
        return False
    return (REQUIRED_STAGES <= stages.keys()
            and not {"failed", "cleanup_error", "pilot_recovered"}.intersection(stages)
            and stages.get("fault_orders_reconciled", {}).get("missing_or_duplicate") == 0
            and bool(stages.get("pilot_observations", {}).get("windows")))


def outcome(stages):
    if "pilot_lease_released" not in stages:
        return "unfinished"
    if passed(stages):
        return "passed"
    if "qualification_timeout" in stages:
        return "verification"
    failures = [stages[key] for key in ("failed", "cleanup_error") if key in stages]
    if failures:
        first = min(failures, key=lambda event: (event.get("seq", 0), event.get("stamp", 0)))
        return "harness" if failure_code(first) else "verification"
    if "pilot_recovered" in stages:
        return "harness"
    return "verification"


def counts(attempts):
    stages = [row[2] for row in attempts]
    return {
        "attempted": len(stages),
        "injected": sum("inject" in stage for stage in stages),
        "qualified": sum("qualified" in stage for stage in stages),
        "passed": sum(passed(stage) for stage in stages),
        **{label: sum(outcome(stage) == label for stage in stages)
           for label in ("harness", "verification", "unfinished")},
    }


def reviewed_counts(events):
    last = next((row["seq"] for row in events if row["kind"] == "pilot_lease_acquired"
                 and row["run_id"].startswith(REVIEW_LAST_ATTEMPT)), None)
    if last is None:
        return None
    # The reviewed snapshot includes C01's cleanup after its last acquisition.
    run_ids = {row["run_id"] for row in events if row["kind"] == "pilot_lease_acquired" and row["seq"] <= last}
    if len(run_ids) != 82:
        return None
    rows = summarize(row for row in events if row["run_id"] in run_ids)
    return counts([row for group in rows.values() for row in group])


def campaign_label(campaign):
    return campaign or "未標記 cohort"


def cohorts(runs):
    grouped = defaultdict(list)
    for row in runs:
        stages = row[2]
        lease = stages["pilot_lease_acquired"]
        if lease.get("repeat") in (1, 2, 3):
            grouped[workflow(stages), lease.get("campaign")].append(row)
    return grouped


def repeat_summary(results):
    for fault, runs in sorted(results.items()):
        for (version, campaign), rows in cohorts(runs).items():
            rounds = defaultdict(list)
            for row in rows:
                rounds[row[2]["pilot_lease_acquired"]["repeat"]].append(row)
            for repeat, attempts in sorted(rounds.items()):
                summary = counts(attempts)
                yield (f"- {fault} · {version} · {campaign_label(campaign)} · 第 {repeat} 輪共有 "
                       f"{summary['attempted']} 筆嘗試，實際注入 {summary['injected']} 筆，"
                       f"完整通過 {summary['passed']} 筆。")


def cohort_qualification(results, catalog):
    for fault, definition in sorted(catalog.items()):
        if not definition["pilot"]:
            continue
        entries = cohorts(results.get(fault, []))
        if not entries:
            yield {"mechanism": fault, "workflow": None, "campaign": None, "rounds": 0,
                   "passed": 0, "qualified": False}
        for (version, campaign), rows in entries.items():
            leases = [row[2]["pilot_lease_acquired"] for row in rows]
            order = [lease["repeat"] for lease in leases]
            fields = ("condition", "intensity", "variant_images", "traffic")
            same_plan = all(lane == rows[0][1] and all(lease.get(key) == leases[0].get(key) for key in fields)
                            for (_, lane, _), lease in zip(rows, leases))
            full_passes = sum(passed(row[2]) for row in rows)
            yield {"mechanism": fault, "workflow": version, "campaign": campaign, "rounds": len(set(order)),
                   "passed": full_passes, "qualified": bool(campaign and order == [1, 2, 3] and same_plan
                       and all(outcome(row[2]) != "unfinished" for row in rows) and full_passes >= 2)}


def cooccurring(stages, spec):
    if "inject" not in stages or "pilot_observations" not in stages:
        return None
    started = stages["inject"]["started"]
    end = stages.get("restore", {}).get("stamp", float("inf"))
    signals = set(spec["signals"])
    observed = [row for row in stages["pilot_observations"]["windows"]
                if started <= row["start"] and row["end"] <= end]
    pairs = sum(signals <= set(row["signals"]) and spec["slo"] in row["breached"] for row in observed)
    return {"matched": pairs, "windows": len(observed)}


def site_snapshot(events, cloud_budget):
    catalog = load_catalog()
    runs = []
    results = summarize(events)
    for fault, attempts in results.items():
        for _, lane, stages in attempts:
            lease = stages["pilot_lease_acquired"]
            times = {name: utc(stage.get("started", stage.get("breach_start", stage.get("confirmed_at", stage["stamp"]))))
                     for name in ("baseline", "inject", "qualified", "restore", "recovery", "cleanup")
                     if (stage := stages.get(name))}
            runs.append({"mechanism": fault, "lane": lane, "times": times, "last": utc(lease["stamp"]),
                         "passed": passed(stages), "outcome": outcome(stages), "workflow": workflow(stages),
                         "cooccurring": cooccurring(stages, catalog[fault]["verifier"]),
                         "round": lease.get("repeat"), "campaign": lease.get("campaign")})
    cost = None
    if cloud_budget and cloud_budget.get("source") == "gcp_resource_inventory_estimate":
        cost = {"as_of": utc(cloud_budget["sampled_at"]), "accrued_cents": round(cloud_budget["accrued"] / 10_000),
                "reserved_cents": round(cloud_budget["reserved"] / 10_000)}
    return {"runs": sorted(runs, key=lambda run: run["last"]), "cost": cost, "reviewed": reviewed_counts(events),
            "qualification": list(cohort_qualification(results, catalog))}


def markdown(events, cloud_budget=None):
    results = summarize(events)
    catalog = load_catalog()
    yield "# K656 真實 lane 無 agent pilot 報告"
    yield ""
    yield "基線要求四項 SLO 連續健康 600 秒。資格驗證以目錄中的機制訊號和指定 SLO breach 共現為準。observed-v2 每個 episode 至少一個 15 秒窗，observed-v3 每個 episode 至少兩個連續 15 秒窗。還原後要求 300 秒健康窗及訂單逐筆核對。observed-v3 在資源還原後再驗 300 秒，通過才關閉世代、釋放 lane。"
    yield ""
    yield "新版 reset 檢查 Deployment 就緒、服務連線、合成 SQL／付款／Valkey 世代尚未使用、Kafka 測試 topic 的起始 offset，以及該輪的空白私有 workspace。各輪的 `dns_tls` 記錄代表該次以 lane 內觀測 Pod 驗證私有 Gateway 網域、CA 與 `/api/products` 回應。"
    if cloud_budget and cloud_budget.get("source") == "gcp_resource_inventory_estimate":
        inventory = cloud_budget["inventory"]
        yield ""
        yield (f"GCP 費用採資源清單及單價估算。{utc(cloud_budget['sampled_at'])} 樣本已發生金額約 "
               f"USD {cloud_budget['accrued'] / 1_000_000:.2f}，預留金額約 USD {cloud_budget['reserved'] / 1_000_000:.2f}。"
               f"盤點共 {inventory['node_count']} 個節點、{inventory['visible_disks']} 個磁碟、"
               f"{inventory['registry_gib']:.3f} GiB Registry 映像及 {inventory['build_minutes']} 個 Cloud Build 分鐘。"
               "估算方法見 [lane 契約](contracts.md)。")
    yield ""
    yield "## 逐次總計"
    yield ""
    attempts = [row for runs in results.values() for row in runs]
    overall = counts(attempts)
    total = overall["attempted"]
    rate = 100 * overall["passed"] / total if total else 0
    covered = sum(any(passed(stages) for _, _, stages in runs) for runs in results.values())
    planned = sum(definition["pilot"] for definition in catalog.values())
    yield (f"**完整通過 {overall['passed']}/{total} 次（{rate:.1f}%）**。實際注入 {overall['injected']} 次，"
           f"資格通過 {overall['qualified']} 次。{covered}/{planned} 個機制曾至少一次完整通過。")
    yield ""
    yield "每次取得 pilot 租約計一次，包括未注入和補跑。下表另列各流程的分母。舊流程與未確認流程的紀錄保留供稽核。"
    if reviewed := reviewed_counts(events):
        rate = 100 * reviewed["passed"] / reviewed["attempted"]
        yield ""
        yield (f"Opus 受審版 `{REVIEW_HEAD[:7]}` 完整通過 "
               f"**{reviewed['passed']}/{reviewed['attempted']} 次（{rate:.1f}%）**，"
               f"實際注入 {reviewed['injected']} 次，資格通過 {reviewed['qualified']} 次。")
    yield ""
    yield "| 範圍 | 嘗試 | 實際注入 | 資格通過 | 完整通過 | 識別為 harness 中斷 | 機制或判定未通過 | 尚未結束 |"
    yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    fields = ("attempted", "injected", "qualified", "passed", "harness", "verification", "unfinished")
    groups = [("全部", attempts)]
    groups.extend((version, [row for row in attempts if workflow(row[2]) == version])
                  for version in ("legacy", "unknown", "observed-v2", "observed-v3"))
    groups.extend((fault, results.get(fault, [])) for fault in sorted(catalog) if catalog[fault]["pilot"])
    for label, rows in groups:
        totals = counts(rows)
        yield "| " + " | ".join([label, *(str(totals[field]) for field in fields)]) + " |"
    yield ""
    yield "## 依協定判定合格"
    yield ""
    yield "同機制、同流程、同一具名 cohort 按排程完成第 1–3 輪，至少兩輪完整通過。重複輪次須有外部證據供審核，報告保留所有嘗試。"
    yield ""
    yield "| 機制 | 流程 | Cohort | 已記錄輪次 | 完整通過次數 | 判定 |"
    yield "| --- | --- | --- | ---: | ---: | --- |"
    for item in cohort_qualification(results, catalog):
        result = "已合格" if item["qualified"] else "未合格"
        yield (f"| {item['mechanism']} | {item['workflow'] or '—'} | {campaign_label(item['campaign'])} | "
               f"{item['rounds']} | {item['passed']} | {result} |")
    yield ""
    yield "## 編號輪次"
    yield ""
    yield from repeat_summary(results)
    yield ""
    yield "## 逐次紀錄"
    yield ""
    yield "時間為 UTC。— 表示沒有該階段驗收紀錄。方法及重跑事前規則見 [pilot 協定](pilot-protocol.md)。"
    yield ""
    yield "| 機制 | Lane | Run | 基線 | 注入 | 機制與 SLO breach | 還原 | 恢復驗收 | 清理 | 流程 | 同窗／注入窗 | 結果 |"
    yield "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | ---: | --- |"
    for fault, definition in catalog.items():
        if not definition["pilot"]:
            continue
        for run, lane, stages in results.get(fault, []):
            lease = stages["pilot_lease_acquired"]
            repeat = lease.get("repeat")
            campaign = lease.get("campaign")
            label = f"`{run}`"
            if repeat:
                label = f"{campaign_label(campaign)} · 第 {repeat} 輪 · {label}"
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
            pair = cooccurring(stages, definition["verifier"])
            cells += [workflow(stages), f"{pair['matched']}/{pair['windows']}" if pair else "—",
                      {"passed": "完整通過", "harness": "harness 中斷", "verification": "機制或判定未通過",
                       "unfinished": "尚未結束"}[outcome(stages)]]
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
                facts.append(f"基線驗證 {len(images)} 個變體映像 digest")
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
                if baseline_end is not None and "baseline" in stages:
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
            if any(key in stages for key in MANUAL_EVENTS):
                facts.append("另有人工作業註記，原文存於受限 journal，未用於判定")
            if failure := stages.get("failed"):
                code = failure_code(failure) or "required_stage_failed"
                facts.append(f"`{failure['failed_stage']}` 失敗，分類 `{code}`")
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
                code = failure_code(cleanup_error) or "cleanup_verification_failed"
                facts.append(f"清理期間回報 `{code}`")
                cleanup = stages.get("cleanup", {})
                if cleanup.get("resumed") and "pilot_lease_released" in stages:
                    facts.append(f"後續確認清理完成並釋放租約（{utc(cleanup['stamp'])}）")
            if retired_topic := stages.get("kafka_test_topic_removed"):
                facts.append(f"已確認當輪 Kafka 測試 topic `{retired_topic['topic']}` 移除")
            if stages.get("additional_failures"):
                facts.append(f"另有 {len(stages['additional_failures'])} 筆失敗事件")
            if facts:
                yield f"- {fault} `{run}`。" + "。".join(facts) + "。"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Private raw pilot events")
    output.add_argument("--site-snapshot", action="store_true", help="Normalized public report data")
    args = parser.parse_args()
    events = read(args.journal)
    if args.json:
        print(json.dumps(events, ensure_ascii=False, indent=2))
    elif args.site_snapshot:
        print(json.dumps(site_snapshot(events, read_cloud_budget(args.journal)), ensure_ascii=False, indent=2))
    else:
        print("\n".join(markdown(events, read_cloud_budget(args.journal))))


if __name__ == "__main__":
    main()
