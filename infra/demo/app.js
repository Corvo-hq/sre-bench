"use strict";

const element = (id) => document.getElementById(id);
const datasets = { public: "公開機制", formal: "Holdout", replacement: "替補" };
const tools = { opensre: "OpenSRE", "nuphos-claude": "Nuphos", "signoz-agent": "Claude Code ＋ SigNoz MCP", holmesgpt: "HolmesGPT" };
const phases = {
    idle: "可用", busy: "benchmark 使用中", preflight: "前置檢查", preparing: "準備工作負載",
    warmup: "健康暖機", baseline: "驗證 600 秒基線", qualifying: "等待故障訊號", active: "注入已生效",
    restore_requested: "已要求還原", restoring: "還原故障設定", recovering: "驗證恢復健康",
    cleaning: "清理測試資源", healthy: "健康，已清理", failed: "演練中止，已清理",
    recovery_required: "待維護人員確認還原，lane 保留", unavailable: "無法確認 lane 租約",
};

function node(tag, text, className) {
    const value = document.createElement(tag);
    value.textContent = text;
    if (className) value.className = className;
    return value;
}

async function request(path, options, showRunState = false) {
    const response = await fetch(path, options);
    const data = await response.json();
    if (!response.ok && !(showRunState && [409, 503].includes(response.status) && phases[data.phase])) {
        throw new Error(data.error || "請求失敗");
    }
    return data;
}

function setLinks(links) {
    for (const [key, url] of Object.entries(links)) {
        if (new URL(url).hostname === window.location.hostname) continue;
        const title = { demo: "案例目錄", "demo-control": "員工操作（PIN）", cases: "報告", signoz: "SigNoz", prometheus: "Prometheus", shop_1: "商店 1", shop_2: "商店 2" }[key];
        const link = node("a", title || key);
        link.href = url;
        if (title) element("links").append(link);
        else element("directory").append(link);
    }
    if (links.demo) element("heading").href = links.demo;
}

async function showProductResults(config) {
    const list = element("products");
    function row(product, status, summary) {
        const item = node("li", "");
        const result = node("div", "");
        result.append(node("strong", tools[product]));
        if (summary) result.append(node("p", summary));
        item.append(result, node("span", status, "tag"));
        list.append(item);
    }
    try {
        const results = config.links["demo-control"] ? (await request("/api/product-results")).results : [];
        for (const product of config.products) {
            const published = results.filter((value) => value.product_id === product);
            if (!published.length) row(product, "尚無公開結果");
            for (const value of published) row(product, value.status === "completed" ? "完成" : "失敗", value.summary);
        }
    } catch (error) {
        list.append(node("li", error.message));
    }
}

async function showFormalResults() {
    const content = element("formal-results-content");
    element("formal-results-card").hidden = false;
    try {
        // Both public hosts route this page to the same report origin.
        const response = await fetch("/formal-results", {cache: "no-store", redirect: "error"});
        if (!response.ok) throw new Error("Formal results unavailable");
        const report = new DOMParser().parseFromString(await response.text(), "text/html");
        const results = report.querySelector("[data-public-formal-results]");
        if (!results) throw new Error("Formal results unavailable");
        content.replaceChildren(...results.childNodes);
    } catch {
        content.replaceChildren(node("p", "暫時無法讀取正式結果", "muted"));
    }
}

async function consolePage(config) {
    element("console").hidden = false;
    if (config.links.signoz) element("traces").href = new URL("/traces-explorer", config.links.signoz);
    if (config.links.demo && config.links["demo-control"]) {
        const resultsLink = element("formal-results-link");
        resultsLink.href = new URL("/formal-results", config.links.demo);
        resultsLink.hidden = false;
    }
    showProductResults(config);
    if (config.publicBrowse) showFormalResults();
    let cases = [];
    let selected;
    let run;
    let submitting = false;
    let statusSequence = 0;
    function buttons() {
        element("inject").disabled = submitting || !run?.supported.includes(selected?.id);
        element("restore").disabled = submitting || !run?.run_id || run.supported.length > 0
            || ["restore_requested", "restoring", "recovering", "cleaning"].includes(run.phase);
    }
    function showRun(value) {
        run = value;
        element("action-state").textContent = value ? phases[value.phase] || value.phase : "等待 harness worker";
        element("run-detail").textContent = value?.run_id ? `${value.case_id} · ${value.run_id}` : "";
        buttons();
    }
    async function updateRun() {
        const lane = element("run-lane").value;
        const sequence = ++statusSequence;
        try {
            const value = await request(`/api/run/state?lane=${lane}`, undefined, true);
            if (statusSequence === sequence) showRun(value);
        } catch (error) {
            if (statusSequence === sequence) {
                showRun(null);
                element("run-detail").textContent = error.message;
            }
        }
    }
    async function command(action) {
        const lane = element("run-lane").value;
        const args = action === "inject" ? {case_id: selected?.id} : {run_id: run?.run_id};
        const sequence = ++statusSequence;
        submitting = true;
        buttons();
        try {
            const value = await request(`/api/run/${action}`, {
                method: "POST", headers: {"Content-Type": "application/json"},
                body: JSON.stringify({lane, ...args}),
            });
            if (statusSequence === sequence) showRun(value);
        } catch (error) {
            if (statusSequence === sequence) element("run-detail").textContent = error.message;
        } finally {
            submitting = false;
            buttons();
        }
    }
    function select(item) {
        selected = item;
        const detail = element("case-detail");
        detail.replaceChildren(node("h3", item.title), node("p", item.description));
        const facts = node("dl", "");
        for (const [title, text] of [["注入內容", item.injection], ["預期訊號", item.signals.join("、") || "依案例健康檢查"], ["驗證狀態", item.qualification]]) {
            facts.append(node("dt", title), node("dd", text));
        }
        detail.append(facts);
        render();
        buttons();
    }
    function render() {
        const query = element("search").value.trim().toLowerCase();
        const dataset = element("dataset").value;
        const results = cases.filter((item) => (
            (!dataset || item.dataset === dataset)
            && (!query || [item.id, item.title, item.description, item.injection, ...item.signals].join(" ").toLowerCase().includes(query))
        ));
        element("case-count").textContent = `${results.length} / ${cases.length}`;
        const list = element("cases");
        list.replaceChildren();
        for (const item of results) {
            const row = node("button", "", "case");
            row.type = "button";
            row.setAttribute("aria-pressed", String(item === selected));
            row.append(node("strong", item.title), node("small", `${item.id} · ${datasets[item.dataset]}`));
            row.addEventListener("click", () => {
                select(item);
                list.querySelector('[aria-pressed="true"]')?.focus({preventScroll: true});
            });
            list.append(row);
        }
        if (!results.length) list.append(node("p", "無符合的案例", "muted"));
    }
    function setMetricsLink() {
        const lane = element("run-lane").value;
        if (config.links.prometheus) {
            const query = new URL("/api/v1/query", config.links.prometheus);
            query.searchParams.set("query", `histogram_quantile(0.95, sum by (le) (rate(rpc_server_call_duration_seconds_bucket{srebench_lane="${lane}",service_name="product-catalog"}[5m])))`);
            element("metrics").href = query;
        }
    }
    async function updateSlo() {
        const lane = element("run-lane").value;
        setMetricsLink();
        try {
            const snapshot = await request(`/api/slo?lane=${lane}`);
            if (element("run-lane").value !== lane) return;
            element("slo-at").textContent = snapshot.time ? new Date(snapshot.time).toLocaleTimeString("zh-TW") : "";
            element("slo").replaceChildren();
            for (const [title, value, unit, target] of [
                ["結帳成功率", snapshot.success, "%", "≥ 99%"],
                ["結帳 p95", snapshot.checkout, " ms", "≤ 750 ms"],
                ["30 秒內入帳率", snapshot.ledger, "%", "≥ 95%"],
            ]) {
                const metric = node("div", "", "metric");
                metric.append(node("span", title), node("strong", value === null ? "無樣本" : `${value.toFixed(1)}${unit}`), node("small", target));
                element("slo").append(metric);
            }
        } catch (error) {
            if (element("run-lane").value === lane) {
                element("slo").replaceChildren(node("p", error.message, "muted"));
                element("slo-at").textContent = "";
            }
        }
    }
    element("search").addEventListener("input", render);
    element("dataset").addEventListener("change", render);
    if (config.publicBrowse) {
        element("intro-description").textContent = "瀏覽案例與預期訊號。公司員工可登入操作演練。";
        element("run-title").textContent = "案例詳情";
        for (const id of ["action-state", "run-controls", "actions", "slo-card"]) element(id).hidden = true;
    } else if (config.catalogueOnly) {
        buttons();
        element("action-state").textContent = "目前僅開放案例瀏覽";
        element("run-detail").textContent = "注入與還原等待共用演練排程接線。";
        element("run-lane").addEventListener("change", setMetricsLink);
        setMetricsLink();
    } else {
        element("run-lane").addEventListener("change", () => {
            showRun(null);
            updateRun();
            updateSlo();
        });
        element("inject").addEventListener("click", () => command("inject"));
        element("restore").addEventListener("click", () => command("restore"));
        document.addEventListener("visibilitychange", () => {
            if (!document.hidden) {
                updateSlo();
                if (!submitting) updateRun();
            }
        });
        updateRun();
        updateSlo();
        setInterval(() => {
            if (!document.hidden && !submitting) updateRun();
        }, 5000);
        setInterval(() => {
            if (!document.hidden) updateSlo();
        }, 15000);
    }
    try {
        cases = (await request("/api/catalogue")).cases;
        render();
    } catch (error) {
        element("cases").replaceChildren(node("p", error.message, "muted"));
    }
}

function apiPage(config) {
    const operation = config.operation;
    document.title = `${operation.title} · SRE Bench Demo`;
    element("api").hidden = false;
    element("api-title").textContent = operation.title;
    element("api-operation").textContent = operation.method || `${operation.http || "GET"} ${operation.path}`;
    element("api-input").value = JSON.stringify(operation.input || {}, null, 2);
    if (operation.requiresLease) {
        element("api-response").textContent = "此操作會改變 lane 狀態，等待 harness 租約接線。";
        element("send").disabled = true;
        element("api-input").disabled = true;
    }
    element("api-form").addEventListener("submit", async (event) => {
        event.preventDefault();
        element("send").disabled = true;
        element("api-result").textContent = "執行中";
        try {
            const input = JSON.parse(element("api-input").value);
            const data = await request("/api/operate", {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({lane: element("api-lane").value, input}),
            });
            element("api-response").textContent = JSON.stringify(data, null, 2);
            element("api-result").textContent = "完成";
        } catch (error) {
            element("api-response").textContent = error.message;
            element("api-result").textContent = "失敗";
        } finally {
            element("send").disabled = Boolean(operation.requiresLease);
        }
    });
}

request("/api/config").then((config) => {
    element("notice").hidden = true;
    setLinks(config.links);
    return config.service === "demo" ? consolePage(config) : apiPage(config);
}).catch((error) => {
    element("notice").textContent = error.message;
});
