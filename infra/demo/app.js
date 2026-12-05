"use strict";

const element = (id) => document.getElementById(id);
const datasets = { public: "公開機制", formal: "Holdout", replacement: "替補" };
const tools = { opensre: "OpenSRE", "nuphos-claude": "Nuphos", "signoz-agent": "SigNoz Agent", holmesgpt: "HolmesGPT" };

function node(tag, text, className) {
    const value = document.createElement(tag);
    value.textContent = text;
    if (className) value.className = className;
    return value;
}

async function request(path, options) {
    const response = await fetch(path, options);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "請求失敗");
    return data;
}

function setLinks(links, active) {
    for (const [key, url] of Object.entries(links)) {
        if (key === active) continue;
        const title = { demo: "控制台", signoz: "SigNoz", prometheus: "Prometheus", shop_1: "商店 1", shop_2: "商店 2" }[key];
        const link = node("a", title || key);
        link.href = url;
        if (title) element("links").append(link);
        else element("directory").append(link);
    }
    if (links.demo) element("heading").href = links.demo;
}

async function consolePage(config) {
    element("console").hidden = false;
    if (config.links.signoz) element("traces").href = new URL("/traces-explorer", config.links.signoz);
    for (const product of config.products) {
        const row = node("li", "");
        row.append(node("span", tools[product]), node("span", "待接線", "tag"));
        element("products").append(row);
    }
    let cases = [];
    let selected;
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
    async function updateSlo() {
        const lane = element("run-lane").value;
        if (config.links.prometheus) {
            const query = new URL("/api/v1/query", config.links.prometheus);
            query.searchParams.set("query", `sum(increase(srebench_checkout_requests_total{srebench_lane="${lane}"}[5m]))`);
            element("metrics").href = query;
        }
        try {
            const snapshot = await request(`/api/slo?lane=${lane}`);
            if (element("run-lane").value !== lane) return;
            element("slo-at").textContent = new Date(snapshot.time).toLocaleTimeString("zh-TW");
            element("slo").replaceChildren();
            for (const [title, value, unit, target] of [
                ["結帳成功率", snapshot.success, "%", "≥ 99%"],
                ["結帳 p95", snapshot.checkout, " ms", "≤ 750 ms"],
                ["入帳 p95", snapshot.ledger, " s", "≤ 30 s"],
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
    element("run-lane").addEventListener("change", updateSlo);
    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) updateSlo();
    });
    updateSlo();
    setInterval(() => {
        if (!document.hidden) updateSlo();
    }, 15000);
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
    setLinks(config.links, config.service);
    return config.service === "demo" ? consolePage(config) : apiPage(config);
}).catch((error) => {
    element("notice").textContent = error.message;
});
