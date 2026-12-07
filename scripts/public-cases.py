#!/usr/bin/env python3
"""Build the static K656 report from a reviewed snapshot or updated local inputs."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re
from shutil import copyfile
from string import Template
import sys
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from infra.demo.public_results import DEMO_RESULTS_LIMIT, PRODUCTS, utc_timestamp, validate_demo_results
from infra.telemetry_redaction import COMPILED

SITE = ROOT / "report"
TAIPEI = timezone(timedelta(hours=8))
STAGES = ("baseline", "inject", "qualified", "restore", "recovery", "cleanup")
DIAGNOSES = {"correct": "正確", "incorrect": "錯誤", "not_scored": "未評分"}
REPAIRS = {"verified": "驗證通過", "failed": "驗證失敗", "not_attempted": "未嘗試", "not_scored": "未評分"}
PUBLIC_REPAIR_PR = re.compile(r"https://github[.]com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*")
FORMAL_RESULTS_LIMIT = 384 * 1024
FORMAL_FIELDS = {"product_id", "case_id", "diagnosis", "repair", "rca", "pr_url"}
FORMAL_ROUND_OPTIONAL = {"rca", "budget_exhausted_at"}
FORMAL_ROUND_FIELDS = (FORMAL_FIELDS - FORMAL_ROUND_OPTIONAL) | {
    "round", "outcome", "completed_at", "timing", "usage", "pricing_at", "missing_reasons",
}
FORMAL_OUTCOMES = {
    "submitted": "已提交 RCA",
    "no_rca": "未產出 RCA",
    "rca_timeout": "診斷逾時",
    "trigger_failed": "告警觸發失敗",
    "budget_exhausted": "額度截止",
}
FORMAL_OUTCOME_REASONS = {"rca_timeout", "trigger_failed", "budget_exhausted"}
FORMAL_MISSING_REASONS = {
    "timing": {
        "no_reference_alert": "無共同參考告警",
        "no_rca": "未產出 RCA",
        "rca_timeout": "診斷逾時",
        "trigger_failed": "告警觸發失敗",
        "budget_exhausted": "額度截止",
    },
    "usage": {
        "receipt_missing": "缺少 gateway 用量回執",
        "upstream_interrupted": "上游中斷，未取得用量回執",
        "rca_timeout": "診斷逾時",
        "trigger_failed": "告警觸發失敗",
        "budget_exhausted": "額度截止",
    },
}
FORMAL_MEASUREMENT_LIMITS = {
    "timing": {"rca_ms": 86_400_000},
    "usage": dict.fromkeys(("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens", "usd_micros"),
                          1_000_000_000),
}
HOLDOUT_ID = r"case_[a-f0-9]{32}"
DASH_TRANSLATION = str.maketrans(dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"))
PUBLIC_TEXT_RULES = (
    ("lane identifier", r"\b(?:sre-bench-lane-[0-9]{2}|sre[_-]?bench[_.-]lane|lane-0[12])\b"),
    ("cluster DNS", r"\bcluster\.local\b|\.(?:svc|internal)(?![a-z0-9_-]|\.[a-z0-9_])"),
    ("private IPv4 address", r"(?<![0-9])10(?:\.[0-9]{1,3}){3}(?![0-9])"),
    ("case identifier or label", rf"(?<![A-Za-z0-9])(?:{HOLDOUT_ID}|(?:case|fault)[_.-](?:id|label)|gold[_.-]label)\b"),
    ("injection label or name", r"(?<![A-Za-z0-9])(?:(?:fault|inject(?:ion)?)[_.-](?:name|profile|control(?:ler)?)|"
     r"lifecycle-control|flagd-config|feature_flag[.]key)\b"),
    ("internal resource name", r"(?<![a-z0-9])sre[-_.]?bench[-_.][a-z0-9]"),
)
PUBLIC_TEXT_CHECKS = tuple((label, re.compile(pattern, re.IGNORECASE | re.ASCII))
                           for label, pattern in PUBLIC_TEXT_RULES)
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


def approved_results(path, size_limit, export_name, versions=(1,)):
    with path.open("rb") as source:
        raw = source.read(size_limit + 1)
    if len(raw) > size_limit:
        raise ValueError(f"The {export_name} export exceeds {size_limit // 1024} KiB")
    try:
        snapshot = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError(f"Invalid {export_name} JSON") from None
    if (not isinstance(snapshot, dict)
            or snapshot.keys() != {"schema_version", "status", "published_at", "results"}
            or type(snapshot["schema_version"]) is not int or snapshot["schema_version"] not in versions
            or snapshot["status"] != "approved"):
        raise ValueError(f"{export_name} requires an approved public export with a supported schema_version")
    published = utc_timestamp(snapshot["published_at"])
    if not isinstance(snapshot["results"], list) or not snapshot["results"]:
        raise ValueError(f"The approved {export_name} export must contain results")
    return published, snapshot["results"], snapshot["schema_version"]


def check_public_text(value, location, injection_names):
    value = unicodedata.normalize("NFKC", value).translate(DASH_TRANSLATION)
    for label, pattern in PUBLIC_TEXT_CHECKS:
        if pattern.search(value):
            raise ValueError(f"Unsafe {location}: {label}")
    if injection_names.search(value):
        raise ValueError(f"Unsafe {location}: injection name")
    if any(pattern.search(value) for pattern, _ in COMPILED):
        raise ValueError(f"Unsafe {location}: telemetry redaction rule")


def validate_formal_round(row, index, published):
    location = f"formal result row {index}"
    if type(row["round"]) is not int or not 1 <= row["round"] <= 1_000_000:
        raise ValueError(f"Invalid {location} round")
    outcome = row["outcome"]
    if not isinstance(outcome, str) or outcome not in FORMAL_OUTCOMES:
        raise ValueError(f"Invalid {location} outcome")
    rca = row.get("rca")
    reasons = row["missing_reasons"]
    if not isinstance(reasons, dict):
        raise ValueError(f"Invalid {location} missing_reasons")
    missing = set()
    for group, limits in FORMAL_MEASUREMENT_LIMITS.items():
        values = row[group]
        if not isinstance(values, dict) or values.keys() != limits.keys():
            raise ValueError(f"Invalid {location} {group} fields")
        for key, maximum in limits.items():
            value = values[key]
            field = f"{group}.{key}"
            if value is None:
                missing.add(field)
                reason = reasons.get(field)
                if (not isinstance(reason, str) or reason not in FORMAL_MISSING_REASONS[group]
                        or (reason in FORMAL_OUTCOME_REASONS and reason != outcome)
                        or (reason == "no_rca" and rca is not None)):
                    raise ValueError(f"Invalid {location} missing_reasons.{field}")
            elif type(value) is not int or not 0 <= value <= maximum:
                raise ValueError(f"Invalid {location} {field}")
    if reasons.keys() != missing:
        raise ValueError(f"Invalid {location} missing_reasons")

    rca_ms = row["timing"]["rca_ms"]
    if rca is None and (outcome == "submitted" or row["diagnosis"] != "not_scored" or rca_ms is not None):
        raise ValueError(f"Invalid {location} rca")
    if rca is not None and (outcome in ("no_rca", "trigger_failed") or (outcome == "rca_timeout" and rca_ms is None)):
        raise ValueError(f"Invalid {location} rca")

    def check_time(key, latest):
        try:
            timestamp = utc_timestamp(row[key])
        except (KeyError, ValueError):
            raise ValueError(f"Invalid {location} {key}") from None
        if timestamp > latest:
            raise ValueError(f"Invalid {location} {key}")
        return timestamp

    completed = check_time("completed_at", published)
    if row["pricing_at"] is not None or row["usage"]["usd_micros"] is not None:
        check_time("pricing_at", completed)
    if outcome == "budget_exhausted":
        check_time("budget_exhausted_at", completed)
    elif "budget_exhausted_at" in row:
        raise ValueError(f"Invalid {location} budget_exhausted_at")


def formal_measurements(row):
    usage = row.get("usage", {})
    timings = row.get("timing", {})
    reasons = row.get("missing_reasons", {})

    def display(group, key, value, scale=0, unit=""):
        if value is not None:
            if scale:
                return f"{Decimal(value).scaleb(-scale):.{scale}f} {unit}"
            return f"{value:,}"
        reason = reasons.get(f"{group}.{key}")
        return f"未知（{FORMAL_MISSING_REASONS[group][reason]}）" if reason else "未知"

    fields = [("告警至診斷", display("timing", "rca_ms", timings.get("rca_ms"), 3, "秒"))]
    fields.extend(
        (label, display("usage", key, usage.get(key))) for key, label in (
            ("input_tokens", "輸入 tokens"),
            ("output_tokens", "輸出 tokens"),
            ("cache_write_tokens", "快取寫入 tokens"),
            ("cache_read_tokens", "快取讀取 tokens"),
        )
    )
    fields.append(("模型費用", display("usage", "usd_micros", usage.get("usd_micros"), 6, "USD")))
    if pricing := row.get("pricing_at"):
        fields.append(("費率日期（UTC）", utc_timestamp(pricing).date().isoformat()))
    return '<dl class="result-metrics">' + "".join(
        f'<div><dt>{label}</dt><dd>{value}</dd></div>'
        for label, value in fields
    ) + "</dl>"


def formal_results(path, mechanisms, injection_names):
    template = Template((SITE / "formal-results.html").read_text(encoding="utf-8"))
    if path is None:
        return template.substitute(results='<p class="intro">正式結果尚未發布。盲評與去敏完成後更新。</p>')

    published, records, version = approved_results(path, FORMAL_RESULTS_LIMIT, "formal results", versions=(1, 2))
    row_fields = FORMAL_ROUND_FIELDS if version == 2 else FORMAL_FIELDS
    optional = FORMAL_ROUND_OPTIONAL if version == 2 else set()
    published_local = local_date(published.isoformat())
    rows = defaultdict(dict)
    for index, row in enumerate(records, 1):
        if (not isinstance(row, dict)
                or row.keys() - optional != row_fields
                or any(not isinstance(row[key], str) for key in ("product_id", "case_id", "diagnosis", "repair"))):
            raise ValueError("Invalid public formal-result fields")
        rca = row.get("rca")
        if rca is not None or version == 1:
            if not isinstance(rca, str) or not rca.strip() or len(rca) > 8_000:
                raise ValueError(f"Invalid formal result row {index} rca")
        if version == 2:
            validate_formal_round(row, index, published)
        product, case = row["product_id"], row["case_id"]
        identity = (case, row.get("round", 0))
        if (product not in PRODUCTS or (case not in mechanisms and not re.fullmatch(HOLDOUT_ID, case))
                or identity in rows[product] or row["diagnosis"] not in DIAGNOSES or row["repair"] not in REPAIRS):
            raise ValueError("Invalid or duplicate public formal-result record")
        pr = row["pr_url"]
        if pr is not None and (not isinstance(pr, str) or not PUBLIC_REPAIR_PR.fullmatch(pr)):
            raise ValueError("A repair link must be a canonical GitHub pull request URL")
        if rca is not None:
            check_public_text(rca, f"formal result row {index} rca", injection_names)
        if pr is not None:
            check_public_text(pr, f"formal result row {index} pr_url", injection_names)
        rows[product][identity] = row

    sections = []
    for product, name in PRODUCTS.items():
        if product not in rows:
            continue
        cards = []
        for (case, number), row in sorted(rows[product].items()):
            title = f"{case} · 第 {number} 輪" if number else case
            completed = ""
            outcome = ""
            if version == 2:
                stamp = utc_timestamp(row["completed_at"]).isoformat()
                completed = f'<p>輪次結束於 <time datetime="{stamp}">{local_date(stamp)}（台北）</time></p>'
                outcome = f'<p class="result-outcome">輪次狀態 <strong>{FORMAL_OUTCOMES[row["outcome"]]}</strong>'
                if row["outcome"] == "budget_exhausted":
                    cutoff = utc_timestamp(row["budget_exhausted_at"]).isoformat().replace("+00:00", "Z")
                    outcome += f' <time datetime="{cutoff}">{cutoff}</time>。用量與費用涵蓋截止前已受理的請求。'
                outcome += "</p>"
            rca = "<p>無 RCA</p>"
            if row.get("rca") is not None:
                rca = ('<details><summary>查看根因分析（RCA）</summary>'
                       f'<p class="result-rca">{escape(row["rca"])}</p></details>')
            pr_link = f'<a href="{escape(row["pr_url"])}" rel="noreferrer">修復 PR</a>' if row["pr_url"] else "無公開 PR"
            cards.append(f'''<article class="panel result-card">
  <h3>{escape(title)}</h3>
  {completed}
  {outcome}
  <p>診斷 {DIAGNOSES[row["diagnosis"]]} · 修復 {REPAIRS[row["repair"]]}</p>
  {formal_measurements(row)}
  {rca}
  <p>{pr_link}</p>
</article>''')
        sections.append(f'<section class="section"><h2>{name}</h2><div class="card-grid">{"".join(cards)}</div></section>')
    results = f'<p class="intro">發布於 <time datetime="{published.isoformat()}">{published_local}（台北）</time></p>{"".join(sections)}'
    page = template.substitute(results=results)
    if len(page.encode("utf-8")) > FORMAL_RESULTS_LIMIT:
        raise ValueError("The rendered formal results exceed 384 KiB")
    return page


def demo_results(path, injection_names):
    if path is None:
        return "[]\n"
    _, records, _ = approved_results(path, DEMO_RESULTS_LIMIT, "demo results")
    for index, row in enumerate(validate_demo_results(records), 1):
        check_public_text(row["summary"], f"demo result row {index} summary", injection_names)
    document = json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "\n"
    if len(document.encode("utf-8")) > DEMO_RESULTS_LIMIT:
        raise ValueError("The rendered demo results exceed 128 KiB")
    return document


def build(output, catalog, snapshot, holdout_path, results_path=None, demo_results_path=None):
    zh = read_json(SITE / "data" / "zh-Hant.json")
    categories = zh["categories"]
    mechanisms = {}
    for raw in catalog["mechanisms"]:
        title, injection, signals = zh["mechanisms"].get(raw["id"], (
            raw["title"], " ".join(raw["inject"]["steps"]), ", ".join(raw["verifier"]["signals"]),
        ))
        mechanisms[raw["id"]] = {**raw, "title_zh": title, "injection": injection, "signals": signals}
    cases = formal_cases(holdout_path, mechanisms)
    profiles = [
        r"[-_]".join(map(re.escape, re.split("[-_]", m["inject"]["profile"])))
        for m in mechanisms.values()
    ]
    injection_names = re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(profiles) + r")(?![A-Za-z0-9])",
                                 re.IGNORECASE) if profiles else re.compile(r"(?!)")
    results_page = formal_results(results_path, mechanisms, injection_names)
    product_results = demo_results(demo_results_path, injection_names)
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
                  products=len(PRODUCTS), names=" · ".join(PRODUCTS.values()), as_of=coverage,
                  date_iso=escape(runs[-1]["last"]) if runs else "",
                  distribution=bars(distribution, max(category_counts.values(), default=1)),
                  stage_bars=bars(stage_rows, max(len(runs), 1)), cost_chart=cost_chart,
                  cohort_summary=escape(cohort_summary), review_summary=escape(review_summary),
                  timeline=timeline(by_mechanism), category_options=options,
                  cards="".join(card(m, by_mechanism[m["id"]], categories) for m in mechanisms.values()),
                  formal_link=link, formal_count=len(cases), formal_summary=formal_summary)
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
    write_json(output / "mechanisms.json", catalog)
    write_json(output / "formal-cases.json", {"cases": cases, "categories": categories,
        "labels": zh["candidate_labels"],
        "mechanisms": {code: {"intensity_unit": m.get("variants", {}).get("intensity_unit"),
                             **{key: m[key] for key in ("title_zh", "category", "injection", "signals")}}
                       for code, m in mechanisms.items()} if cases else {}})

    result_assets = {"formal-results.html": results_page, "product-results.json": product_results}
    checksums = {}
    for name, content in result_assets.items():
        data = content.encode("utf-8")
        (output / name).write_bytes(data)
        checksums[name] = sha256(data).hexdigest()
    write_json(output / "result-checksums.json", checksums)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--catalog", type=Path, default=SITE / "data" / "mechanisms.json")
    parser.add_argument("--pilot-snapshot", type=Path, help="Normalized output of harness.live.report --site-snapshot")
    parser.add_argument("--pilot-json", type=Path)
    parser.add_argument("--pilot-markdown", type=Path)
    parser.add_argument("--holdout", type=Path, help="Optional local suite.json for the candidate display")
    parser.add_argument("--formal-results", type=Path, help="Optional approved, redacted public results export")
    parser.add_argument("--demo-results", type=Path, help="Optional approved, redacted public demo result export")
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
        build(args.output, catalog, snapshot, args.holdout, args.formal_results, args.demo_results)
        if args.write_pilot_snapshot:
            write_json(args.write_pilot_snapshot, snapshot, indent=2)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Cannot build the report: {error}\n")


if __name__ == "__main__":
    main()
