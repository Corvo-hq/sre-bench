#!/usr/bin/env python3
"""Build the static K656 report from a reviewed snapshot or updated local inputs."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import escape
import json
import math
from pathlib import Path
import re
from shutil import copyfile
from string import Template

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "report"
TAIPEI = timezone(timedelta(hours=8))
STAGES = ("baseline", "inject", "qualified", "restore", "recovery", "cleanup")
PRODUCTS = ("OpenSRE", "Nuphos", "SigNoz", "HolmesGPT")
PRODUCT_LABELS = dict(zip(("opensre", "nuphos-claude", "signoz-agent", "holmesgpt"), PRODUCTS))
RUN_ID = re.compile(r"[a-f0-9]{32}")
COST = re.compile(r"([\dT:+-]+) 樣本已發生金額約 USD ([\d.]+)，預留金額約 USD ([\d.]+)")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value, *, indent=None):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")


def journal_runs(events):
    by_run = defaultdict(dict)
    for event in sorted(events, key=lambda event: event["seq"]):
        by_run[event["run_id"]][event["kind"]] = event["payload"] | {"stamp": event["stamp"]}
    runs = {}
    for run_id, stages in by_run.items():
        lease = stages.get("pilot_lease_acquired")
        if lease is None:
            continue
        times = {}
        for stage in STAGES:
            if stage in stages:
                event = stages[stage]
                times[stage] = utc(event.get("started", event.get("confirmed_at", event.get("breach_start", event["stamp"]))))
        passed = (set(STAGES) <= stages.keys() and "pilot_lease_released" in stages
                  and not {"failed", "cleanup_error"} & stages.keys()
                  and stages.get("fault_orders_reconciled", {}).get("missing_or_duplicate") == 0
                  and bool(stages.get("pilot_observations", {}).get("windows")))
        runs[run_id] = {"mechanism": lease["mechanism"], "lane": lease["lane"], "times": times,
                        "last": utc(max(stage["stamp"] for stage in stages.values())), "passed": passed}
    return runs


def markdown_runs(markdown):
    """Read the published report table and its per-run reconciliation evidence."""
    runs = {}
    for line in markdown.splitlines():
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if line.startswith("| ") and len(cells) == 9 and re.fullmatch(r"lane-\d{2}", cells[1]):
            mechanism, lane, label, *values = cells
            run_id = RUN_ID.search(label)
            times = {stage: value for stage, value in zip(STAGES, values)
                     if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", value)}
            if run_id and times:
                runs[run_id[0]] = {"mechanism": mechanism, "lane": lane, "times": times,
                                   "last": max(times.values()), "passed": False}
                round_label, delimiter, _ = label.partition(" · ")
                if delimiter:
                    runs[run_id[0]]["round_label"] = round_label
        elif match := re.match(r"^- [A-Z]\d{2} `([a-f0-9]{32})`。", line):
            run = runs.get(match[1])
            if run:
                run["passed"] = (set(STAGES) <= run["times"].keys()
                                 and bool(re.search(r"核對 \d+ 筆 Checkout 訂單，0 筆缺失或重複", line))
                                 and bool(re.search(r"\d+ 個完整注入窗中", line))
                                 and not re.search(r"失敗，原因為|清理期間回報|另一次執行中止", line))
    expected = re.search(r"^完整通過 (\d+)/(\d+) 個機制。", markdown, re.MULTILINE)
    if not runs or (expected and len({run["mechanism"] for run in runs.values() if run["passed"]}) != int(expected[1])):
        raise ValueError("The pilot Markdown table and its confirmed mechanism total do not agree")
    return runs


def pilot_snapshot(events, markdown):
    runs = journal_runs(events)
    if markdown:
        for run_id, run in markdown_runs(markdown).items():
            previous = runs.get(run_id)
            # The journal has exact acceptance checks. Prefer it when it records the same stages.
            if previous is None or run["times"].keys() - previous["times"].keys() or run["last"] > previous["last"]:
                runs[run_id] = run
            elif "round_label" in run:
                previous["round_label"] = run["round_label"]
    cost = None
    if match := COST.search(markdown):
        as_of, accrued, reserved = match.groups()
        cost = {"as_of": as_of, "accrued_cents": int(Decimal(accrued) * 100),
                "reserved_cents": int(Decimal(reserved) * 100)}
    return {"runs": sorted(runs.values(), key=lambda run: run["last"]), "cost": cost}


def formal_cases(path, mechanisms):
    if not path:
        return []
    suite = read_json(path)
    cases = []
    for key in ("formal", "formal_healthy"):
        if key not in suite:
            raise ValueError(f"{path.name} is missing the {key!r} field")
        for raw in suite[key]:
            if not re.fullmatch(r"case_[a-f0-9]{32}", raw["id"]):
                raise ValueError("Invalid formal case identifier")
            fault = raw["fault_id"]
            if (key == "formal" and fault not in mechanisms) or (key == "formal_healthy" and fault is not None):
                raise ValueError("A formal case does not match the mechanism catalog")
            # The report needs the candidate identity and configuration only.
            cases.append({field: raw[field] for field in
                          ("id", "fault_id", "difficulty", "traffic", "phase", "condition", "intensity") if field in raw})
    return sorted(cases, key=lambda case: (case["fault_id"] or "ZZZ", case["id"]))


def local_date(value):
    return datetime.fromisoformat(value).astimezone(TAIPEI).strftime("%Y/%m/%d %H:%M")


def stage_counts(runs):
    return (sum("baseline" in run["times"] for run in runs),
            sum("inject" in run["times"] for run in runs),
            sum(run["passed"] for run in runs))


def bars(rows, maximum):
    return "".join(
        f'<li><span>{escape(label)}</span><meter min="0" max="{maximum}" value="{value}" '
        f'aria-label="{escape(label)}"></meter><b>{escape(display)}</b></li>'
        for label, value, display in rows
    )


def card(mechanism, runs, categories):
    code = escape(mechanism["id"])
    title = escape(mechanism["title_zh"])
    source_title = escape(mechanism["title"])
    signal_ids = escape(" ".join(mechanism["verifier"]["signals"]))
    category = escape(mechanism["category"])
    label = escape(categories[mechanism["category"]])
    if mechanism["pilot"]:
        state = "passed" if any(run["passed"] for run in runs) else "pending"
        status = f"完整通過 {sum(run['passed'] for run in runs)}/{len(runs)}" if runs else "尚無試跑"
        baseline, injected, passed = stage_counts(runs)
        result = f'''<dl class="card-counts"><div><dt>基線通過</dt><dd>{baseline}</dd></div>
          <div><dt>已注入</dt><dd>{injected}</dd></div><div><dt>完整通過</dt><dd>{passed}</dd></div></dl>
          <a class="run-link" href="pilot-report.html#{code}">看 {len(runs)} 筆試跑紀錄</a>'''
    else:
        state, status, result = "planned", "未排入本階段試跑", ""
    return f'''<article id="case-{code}" class="case-card" data-category="{category}" data-state="{state}" data-signals="{signal_ids}">
      <div class="case-top"><span class="case-id">{code}</span><span>{label}</span><span class="case-status {state}">{status}</span></div>
      <h3>{title}</h3><p class="case-en">{source_title}</p>
      <dl class="case-description"><div><dt>怎麼注入</dt><dd>{escape(mechanism['injection'])}</dd></div>
        <div><dt>預期訊號</dt><dd>{escape(mechanism['signals'])}</dd></div></dl>
      {result}</article>'''


def run_details(by_mechanism, mechanisms, qualifications):
    sections = []
    for code, mechanism in mechanisms.items():
        if not mechanism["pilot"]:
            continue
        rows = []
        for number, run in enumerate(by_mechanism[code], 1):
            times = run["times"]
            cells = "".join(f"<td>{local_date(times[stage]) if stage in times else '—'}</td>" for stage in STAGES)
            state = {"passed": "完整通過", "harness": "harness 中斷", "verification": "機制或判定未通過",
                     "unfinished": "尚未結束"}.get(run.get("outcome"), "完整通過" if run["passed"] else "未完整通過")
            workflow = escape(run.get("workflow", "未標記"))
            pair = run.get("cooccurring")
            overlap = f"{pair['matched']}/{pair['windows']}" if pair else "—"
            label = run.get("round_label", "")
            if repeat := run.get("round"):
                label = f"{run.get('campaign') or '未標記 cohort'} · 第 {repeat} 輪"
            round_name = f"第 {number} 筆 · {escape(label)}" if label else f"第 {number} 筆"
            rows.append(f'<tr><th scope="row">{round_name}</th><td>{escape(run["lane"])}</td>{cells}<td>{workflow}</td><td>{overlap}</td><td>{state}</td></tr>')
        contents = "".join(rows) or '<tr><td colspan="11">尚未有試跑紀錄</td></tr>'
        statuses = []
        for item in qualifications.get(code, []):
            name = escape(item["campaign"] or "未標記 cohort")
            version = escape(item["workflow"] or "未標記流程")
            result = "已合格" if item["qualified"] else "未合格"
            statuses.append(f"<li>{version} · {name} · {result}（{item['rounds']}/3 輪有紀錄）</li>")
        qualification = "<ul>" + "".join(statuses) + "</ul>" if statuses else ""
        sections.append(f'''<section class="run-section" id="{escape(code)}"><h2>{escape(code)} · {escape(mechanism['title_zh'])}</h2>
          {qualification}
          <div class="table-scroll" tabindex="0" role="region" aria-label="{escape(code)} 試跑紀錄"><table>
          <thead><tr><th scope="col">輪次</th><th scope="col">Lane</th><th scope="col">基線通過</th><th scope="col">注入開始</th>
          <th scope="col">同窗超標</th><th scope="col">還原</th><th scope="col">恢復通過</th><th scope="col">清理</th>
          <th scope="col">流程</th><th scope="col">同窗／注入窗</th><th scope="col">結果</th></tr></thead><tbody>{contents}</tbody></table></div></section>''')
    return "".join(sections)


def timeline(by_mechanism):
    first_passes = sorted(min(run["last"] for run in runs if run["passed"])
                          for runs in by_mechanism.values() if any(run["passed"] for run in runs))
    marks = []
    for number, stamp in enumerate(first_passes, 1):
        marks.append(f'<li data-stamp="{escape(stamp)}"><time datetime="{escape(stamp)}">'
                     f'{local_date(stamp)}</time><b>{number} 題</b></li>')
    return "".join(marks)


def read_product_results(path):
    if path is None:
        return None
    source = read_json(path)
    lane, run_id = source["lane"], source["run_id"]
    if source["case_id"] != "R06" or lane not in {"lane-01", "lane-02"} or not RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid R06 product incident")
    products = {}
    for row in source["products"]:
        product, status = row["product_id"], row["status"]
        summary, hit, elapsed = row["summary"], row["root_cause_hit"], row["elapsed_seconds"]
        tokens = row["input_tokens"], row["output_tokens"]
        valid_verdict = type(hit) is bool if status == "completed" else hit is None
        if (product not in PRODUCT_LABELS or product in products or status not in {"completed", "failed"}
                or not isinstance(summary, str) or not 0 < len(summary) <= 1200
                or not valid_verdict
                or type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0
                or any(value is not None and (type(value) is not int or value < 0) for value in tokens)):
            raise ValueError("Invalid R06 product result")
        products[product] = dict(product_id=product, status=status, summary=summary, root_cause_hit=hit,
                                 elapsed_seconds=round(elapsed, 1), input_tokens=tokens[0], output_tokens=tokens[1])
    if products.keys() != PRODUCT_LABELS.keys():
        raise ValueError("Expected one result per R06 product")
    return dict(case_id="R06", lane=lane, run_id=run_id, products=[products[key] for key in PRODUCT_LABELS])


def product_section(incident):
    if incident is None:
        return '<p>尚無產品接線實測結果。</p>'

    def count(value):
        return f"{value:,}" if value is not None else "未記錄"

    rows = []
    for row in incident["products"]:
        verdict = {True: "命中", False: "未命中", None: "未完成"}[row["root_cause_hit"]]
        rows.append(f'<tr><th scope="row">{PRODUCT_LABELS[row["product_id"]]}</th>'
                    f'<td>{escape(row["summary"])}</td><td>{verdict}</td><td>{row["elapsed_seconds"]:.1f} 秒</td>'
                    f'<td>{count(row["input_tokens"])}</td><td>{count(row["output_tokens"])}</td></tr>')
    return (f'<p>R06 · {incident["lane"]} · <code>{incident["run_id"]}</code></p>'
            '<p>四款產品各分析同一輪 R06。根因命中指指出商品目錄服務受到 CPU 配額或限制而節流。'
            '耗時從啟動分析到記錄結果，token 使用量取自模型 gateway。'
            '這次演練用於驗證接線，各產品的觀測與輸出上限不同。</p>'
            '<div class="panel table-scroll" tabindex="0" role="region" aria-label="R06 產品診斷結果">'
            '<table class="comparison-table"><thead><tr><th scope="col">產品</th><th scope="col">診斷回應</th>'
            '<th scope="col">根因</th><th scope="col">耗時</th><th scope="col">輸入 token</th>'
            '<th scope="col">輸出 token</th></tr></thead><tbody>'
            + "".join(rows) + "</tbody></table></div>")


def build(output, catalog, snapshot, holdout_path, incident=None):
    zh = read_json(SITE / "data" / "zh-Hant.json")
    categories = zh["categories"]
    mechanisms = {}
    for raw in catalog["mechanisms"]:
        title, injection, signals = zh["mechanisms"].get(raw["id"], (
            raw["title"], " ".join(raw["inject"]["steps"]), ", ".join(raw["verifier"]["signals"]),
        ))
        mechanisms[raw["id"]] = {**raw, "title_zh": title, "injection": injection, "signals": signals}
    cases = formal_cases(holdout_path, mechanisms)
    runs = snapshot["runs"]
    by_mechanism = defaultdict(list)
    for run in runs:
        if not re.fullmatch(r"lane-\d{2}", run["lane"]) or run["mechanism"] not in mechanisms or not mechanisms[run["mechanism"]]["pilot"]:
            raise ValueError("A pilot run does not match the mechanism catalog or lane contract")
        by_mechanism[run["mechanism"]].append(run)
    total = sum(item["pilot"] for item in mechanisms.values())
    covered = sum(any(run["passed"] for run in group) for group in by_mechanism.values())
    passed = sum(run["passed"] for run in runs)
    lanes = len({run["lane"] for run in runs})
    pct = f"{100 * passed / max(len(runs), 1):.1f}"
    category_counts = Counter(item["category"] for item in mechanisms.values())
    distribution = [(categories[key], count, str(count)) for key, count in category_counts.items()]
    baseline, injected, _ = stage_counts(runs)
    qualified = sum("qualified" in run["times"] for run in runs)
    stage_rows = [(label, count, f"{count}/{len(runs)}") for label, count in
                  (("基線通過", baseline), ("實際注入", injected), ("資格通過", qualified), ("完整通過", passed))]
    if cost := snapshot["cost"]:
        accrued, reserved = cost["accrued_cents"], cost["reserved_cents"]
        cost_rows = [("已發生", accrued, f"US${accrued / 100:,.2f}"), ("後續預留", reserved, f"US${reserved / 100:,.2f}")]
        cost_chart = f'''<p>{local_date(cost["as_of"])} 盤點</p>
          <ul class="bars cost-bars">{bars(cost_rows, max(accrued, reserved, 1))}</ul>
          <p class="cost-note">後續預留是在已發生費用之外另外估列的金額。兩筆金額均供規劃，帳務以實際帳單為準。</p>'''
    else:
        cost_chart = '<p class="muted">此快照沒有費用樣本。</p>'
    options = "".join(f'<option value="{escape(key)}">{escape(label)}</option>' for key, label in categories.items())
    link = '<a href="#catalog" data-show-formal>瀏覽正式候選</a>' if cases else ''
    formal_summary = ""
    if cases:
        candidate_count = sum(case["fault_id"] is not None for case in cases)
        formal_summary = (f'<p class="formal-summary">正式題庫有 {candidate_count} 題候選，'
                          f'另有 {len(cases) - candidate_count} 題健康對照。</p>')
    coverage = local_date(runs[-1]["last"]) if runs else "尚無試跑紀錄"
    cohorts = ("legacy", "unknown", "observed-v2", "observed-v3")
    cohort_parts = []
    for cohort in cohorts:
        cohort_runs = [run for run in runs if run.get("workflow") == cohort]
        if cohort_runs:
            successes = sum(run["passed"] for run in cohort_runs)
            cohort_parts.append(f"{cohort} {successes}/{len(cohort_runs)}")
    cohort_summary = "，".join(cohort_parts)
    review_summary = ""
    if review := snapshot.get("reviewed"):
        rate = 100 * review["passed"] / review["attempted"]
        review_summary = (f"Opus 受審版 8d03138 完整通過 {review['passed']}/{review['attempted']} 次（{rate:.1f}%），"
                          f"實際注入 {review['injected']} 次，資格通過 {review['qualified']} 次。")
    values = dict(total=total, covered=covered, passed=passed, pct=pct, lanes=lanes, count=len(mechanisms), attempts=len(runs),
                  products=len(PRODUCTS), names=" · ".join(PRODUCTS), as_of=coverage,
                  date_iso=escape(runs[-1]["last"]) if runs else "",
                  distribution=bars(distribution, max(category_counts.values(), default=1)),
                  stage_bars=bars(stage_rows, max(len(runs), 1)), cost_chart=cost_chart,
                  cohort_summary=escape(cohort_summary), review_summary=escape(review_summary),
                  timeline=timeline(by_mechanism), category_options=options,
                  cards="".join(card(m, by_mechanism[m["id"]], categories) for m in mechanisms.values()),
                  formal_link=link, formal_count=len(cases), formal_summary=formal_summary,
                  product_section=product_section(incident))
    output.mkdir(parents=True, exist_ok=True)
    qualifications = defaultdict(list)
    for item in snapshot.get("qualification", []):
        qualifications[item["mechanism"]].append(item)
    detail = dict(values, runs=run_details(by_mechanism, mechanisms, qualifications))
    for filename, fields in (("index.html", values), ("pilot-report.html", detail)):
        rendered = Template((SITE / filename).read_text(encoding="utf-8")).substitute(fields)
        (output / filename).write_text(rendered, encoding="utf-8")
    for filename in ("report.css", "report.js"):
        copyfile(SITE / filename, output / filename)
    write_json(output / "product-results.json", incident)
    write_json(output / "mechanisms.json", catalog)
    write_json(output / "formal-cases.json", {"cases": cases, "categories": categories,
        "labels": zh["candidate_labels"],
        "mechanisms": {code: {"intensity_unit": m.get("variants", {}).get("intensity_unit"),
                             **{key: m[key] for key in ("title_zh", "category", "injection", "signals")}}
                       for code, m in mechanisms.items()} if cases else {}})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--catalog", type=Path, default=SITE / "data" / "mechanisms.json")
    parser.add_argument("--pilot-snapshot", type=Path, help="Normalized output of harness.live.report --site-snapshot")
    parser.add_argument("--pilot-json", type=Path)
    parser.add_argument("--pilot-markdown", type=Path)
    parser.add_argument("--holdout", type=Path, help="Optional local suite.json for the Access-protected site")
    parser.add_argument("--product-results", type=Path, help="Reviewed R06 product results for the Access-protected sites")
    parser.add_argument("--write-pilot-snapshot", type=Path, help="Save the normalized pilot-only JSON for review")
    args = parser.parse_args()
    try:
        catalog = read_json(args.catalog)
        if args.pilot_snapshot:
            if args.pilot_json or args.pilot_markdown:
                parser.error("--pilot-snapshot cannot be combined with the legacy inputs")
            snapshot = read_json(args.pilot_snapshot)
        elif args.pilot_json or args.pilot_markdown:
            events = read_json(args.pilot_json) if args.pilot_json else []
            markdown = args.pilot_markdown.read_text(encoding="utf-8") if args.pilot_markdown else ""
            snapshot = pilot_snapshot(events, markdown)
        else:
            snapshot = read_json(SITE / "data" / "pilot.json")
        build(args.output, catalog, snapshot, args.holdout, read_product_results(args.product_results))
        if args.write_pilot_snapshot:
            write_json(args.write_pilot_snapshot, snapshot, indent=2)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Cannot build the report: {error}\n")


if __name__ == "__main__":
    main()
