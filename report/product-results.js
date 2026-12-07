"use strict";

(() => {
  const products = { P01: "OpenSRE", P02: "Nuphos", P03: "Claude Code ＋ SigNoz MCP", P04: "HolmesGPT" };
  const states = {
    completed: "已完成", trigger_failed: "觸發失敗", rca_timeout: "診斷逾時",
    pr_timeout: "提案逾時", validation_failed: "驗證未通過", stopped: "中止",
    missing: "未收到", rejected: "已拒絕", verified: "獨立驗證通過", ineffective: "未達修正判準",
    inconclusive: "無法判定", delivered: "已收到", not_applicable: "不適用",
  };
  const triggers = {
    "alertmanager-webhook": "Alertmanager webhook", "signoz-webhook": "SigNoz webhook",
    "alertmanager-pull": "Alertmanager 原生查詢",
  };
  const unknown = "未知";
  const view = document.querySelector("[data-product-results]");
  if (!view) return;

  function append(parent, tag, text) {
    const item = document.createElement(tag);
    item.textContent = text ?? unknown;
    parent.append(item);
    return item;
  }

  function row(list, label, value) {
    append(list, "dt", label);
    return append(list, "dd", value);
  }

  function seconds(ms) {
    return ms === null ? unknown : `${(ms / 1000).toFixed(1)} 秒`;
  }

  function display(run) {
    const section = append(view, "article", "");
    section.id = `product-run-${run.run_id}`;
    const fallback = run.product === "P02" && run.versions.signoz_mcp ? " ＋ SigNoz MCP（僅 traces）" : "";
    append(section, "h3", `${run.case} · ${products[run.product]}${fallback}`);
    append(section, "p", `${states[run.status]} · ${run.lane} · ${run.completed_at}`);
    const info = append(section, "dl", "");
    row(info, "輪次", run.run_id);
    row(info, "觸發入口", triggers[run.trigger]);
    row(info, "根因評分", run.score === null ? "未評分" : `${run.score}/2`);
    row(info, "元件／機制", [run.component, run.mechanism].filter(Boolean).join(" · ") || unknown);
    row(info, "參考 firing 至診斷／PR／通知",
      [run.timing.rca_ms, run.timing.pr_ms, run.timing.notification_ms].map(seconds).join(" / "));
    row(info, "原生送達／產品啟動", [run.timing.native_delivery_ms, run.timing.startup_ms].map(seconds).join(" / "));
    row(info, "Tokens（input／output／cache write／cache read）",
      [run.usage.input_tokens, run.usage.output_tokens, run.usage.cache_write_tokens, run.usage.cache_read_tokens]
        .map((value) => value ?? unknown).join(" / "));
    row(info, "首次 input tokens／工具步數", `${run.usage.first_input_tokens ?? unknown} / ${run.usage.tool_steps ?? unknown}`);
    row(info, "模型費用", run.usage.usd_micros === null ? unknown :
      `USD ${(run.usage.usd_micros / 1000000).toFixed(6)} · 單價日期 ${run.pricing_at}`);
    if (run.usage_note) row(info, "用量說明", run.usage_note);
    if (run.limit_reason) row(info, "截止原因", run.limit_reason);
    const change = row(info, "候選 PR", [states[run.pr.status], run.pr.reason].filter(Boolean).join(" · "));
    if (/^https:\/\/github\.com\/Corvo-hq\/sre-bench-sandbox\/pull\/[1-9][0-9]*$/.test(run.pr.url)) {
      const link = append(change, "a", " 檢視私有 PR");
      link.href = run.pr.url;
    }
    row(info, "產品通知", [states[run.notification.status], run.notification.channel,
      run.notification.score === null ? "" : `${run.notification.score}/2`].filter(Boolean).join(" · "));
    row(info, "版本", [run.versions.product, run.versions.model,
      run.versions.signoz_mcp && `SigNoz MCP ${run.versions.signoz_mcp}`,
      run.versions.signoz && `SigNoz ${run.versions.signoz}`].filter(Boolean).join(" · "));
    for (const [key, label] of Object.entries({tools: "工具", sources: "資料來源", gaps: "缺項", fallback: "替代整合"})) {
      if (run.coverage[key]) row(info, label, run.coverage[key]);
    }
    if (run.diagnosis) {
      const detail = append(section, "details", "");
      append(detail, "summary", "診斷原文");
      append(detail, "pre", run.diagnosis);
    }
    if (run.notification.text) {
      const detail = append(section, "details", "");
      append(detail, "summary", "通知原文");
      append(detail, "pre", run.notification.text);
    }
  }

  return (async () => {
    try {
      const response = await fetch(view.dataset.productResults, { cache: "no-store" });
      if (!response.ok) throw new Error("Unavailable");
      const result = await response.json();
      if (result.version !== 1 || !Array.isArray(result.runs)) throw new Error("Unsupported report");
      view.replaceChildren();
      if (result.runs.length === 0) {
        append(view, "p", "尚無已發布的正式產品輪次。");
        return;
      }
      append(view, "p", `審查截點 ${result.reviewed_at}`);
      const shown = new Set();
      for (const run of result.runs) {
        if (view.dataset.latest === "true" && shown.has(run.product)) continue;
        display(run);
        shown.add(run.product);
      }
    } catch {
      view.replaceChildren();
      append(view, "p", "暫時無法讀取正式產品結果。");
    }
  })();
})();
