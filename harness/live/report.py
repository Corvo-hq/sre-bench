"""Render the real-lane pilot record from the append-only journal."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from catalog.loader import load_catalog


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def read(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT seq, stamp, run_id, kind, payload FROM events
            WHERE run_id IN (SELECT run_id FROM events WHERE kind='pilot_lease_acquired')
            ORDER BY seq""").fetchall()
    return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]


def summarize(events):
    runs = defaultdict(dict)
    for row in events:
        runs[row["run_id"]][row["kind"]] = row["payload"] | {"stamp": row["stamp"]}
    by_mechanism = defaultdict(list)
    for run_id, stages in runs.items():
        lease = stages["pilot_lease_acquired"]
        by_mechanism[lease["mechanism"]].append((run_id, lease["lane"], stages))
    return by_mechanism


def markdown(events):
    results = summarize(events)
    catalog = load_catalog()
    yield "# K656 真實 lane 無 agent pilot 報告"
    yield ""
    yield "基線要求四項 SLO 連續健康 600 秒。資格驗證要求目錄中的機制訊號和指定 SLO breach 同時出現在同一個已完成的觀測窗。還原後要求 300 秒健康窗及相關業務一致性檢查。每個實際 run 都保留 SQLite 事件與觀測窗。"
    yield ""
    yield "本次 reset 檢查 Deployment 就緒及服務連線，並為合成使用者建立新世代。完整資料分代和 workspace reset 仍待補齊。"
    yield ""
    yield "| 機制 | Lane | Run | 基線 | 注入 | 機制與 SLO breach | 還原 | 迴復驗收 | 清理 |"
    yield "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"
    for fault, definition in catalog.items():
        if not definition["pilot"]:
            continue
        if fault not in results:
            yield f"| {fault} | — | 未執行 | — | — | — | — | — | — |"
        for run, lane, stages in results[fault]:
            cells = [fault, lane, f"`{run}`"]
            for name in ("baseline", "inject", "qualified", "restore", "recovery", "cleanup"):
                if stage := stages.get(name):
                    cells.append(utc(stage.get("breach_start", stage.get("confirmed_at", stage["stamp"]))))
                else:
                    cells.append("未通過" if name == "qualified" and (
                        "qualification_timeout" in stages or stages.get("failed", {}).get("failed_stage") == "qualify"
                    ) else "—")
            yield "| " + " | ".join(cells) + " |"
    yield ""
    yield "## 驗證摘要"
    yield ""
    for fault, runs in results.items():
        for run, _, stages in runs:
            if "pilot_observations" not in stages or "inject" not in stages:
                continue
            spec = catalog[fault]["verifier"]
            signals = set(spec["signals"])
            slo = spec["slo"]
            end = stages.get("restore", {}).get("stamp", float("inf"))
            windows = [item for item in stages.get("pilot_observations", {}).get("windows", [])
                       if stages["inject"]["started"] <= item["start"] < end]
            mechanism_windows = sum(signals <= set(item["signals"]) for item in windows)
            breached_windows = sum(slo in item["breached"] for item in windows)
            yield f"- {fault} `{run}` 的注入期間存有 {len(windows)} 個觀測窗，{mechanism_windows} 個含所需機制訊號，{breached_windows} 個出現 `{slo}` breach。"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    events = read(args.journal)
    if args.json:
        print(json.dumps(events, ensure_ascii=False, indent=2))
    else:
        print("\n".join(markdown(events)))


if __name__ == "__main__":
    main()
