"use strict";

const login = document.querySelector("#login");
const lookup = document.querySelector("#lookup");
const queries = document.querySelector("#queries");
const statusMessage = document.querySelector("#status");
const traces = document.querySelector("#traces");
const detail = document.querySelector("#trace-detail");
const orgId = document.querySelector('meta[name="signoz-org"]').content;
const traceId = /^[0-9a-f]{32}$/;
let session = "";

function signOut() {
    session = "";
    queries.hidden = true;
    login.hidden = false;
    login.reset();
    traces.replaceChildren();
    detail.hidden = true;
}

async function request(path, payload) {
    const headers = session ? { Authorization: `Bearer ${session}` } : {};
    if (payload) headers["Content-Type"] = "application/json";
    const response = await fetch(path, {
        headers,
        method: payload ? "POST" : "GET",
        body: payload ? JSON.stringify(payload) : undefined,
        redirect: "error",
    });
    if (response.status === 401 || response.status === 403) {
        signOut();
        throw new Error("請用受邀的 SigNoz 帳號登入。");
    }
    if (!response.ok) throw new Error("查詢暫時無法完成。");
    return response.json();
}

function showError(error) {
    statusMessage.textContent = error instanceof TypeError ? "連線中斷，請重新整理 Access 登入。" : error.message;
}

async function showTrace(id) {
    if (!traceId.test(id)) return;
    detail.hidden = true;
    try {
        const [trace] = await request(`/api/traces/${id}`);
        const rows = detail.tBodies[0];
        rows.replaceChildren();
        for (const event of trace?.events ?? []) {
            const byColumn = Object.fromEntries(trace.columns.map((key, i) => [key, event[i]]));
            const row = rows.insertRow();
            for (const value of [byColumn.ServiceName, byColumn.Name,
                (Number(byColumn.DurationNano) / 1e6).toFixed(2), byColumn.HasError ? "是" : "否"]) {
                row.insertCell().textContent = value;
            }
        }
        document.querySelector("#trace-title").textContent = id;
        detail.hidden = rows.rows.length === 0;
        statusMessage.textContent = detail.hidden ? "沒有符合的 trace。" : "";
    } catch (error) {
        showError(error);
    }
}

async function showRecent() {
    try {
        const response = await request("/api/traces/recent");
        const rows = response.data.data.results[0]?.rows ?? [];
        traces.replaceChildren();
        const seen = new Set();
        for (const { data } of rows) {
            const id = data.trace_id;
            if (!traceId.test(id) || seen.has(id)) continue;
            seen.add(id);
            const button = document.createElement("button");
            button.type = "button";
            button.textContent = `${data["service.name"] ?? ""} ${data.name ?? ""} ${id}`.trim();
            button.addEventListener("click", () => showTrace(id));
            const item = document.createElement("li");
            item.append(button);
            traces.append(item);
        }
        statusMessage.textContent = seen.size ? "" : "這段時間沒有 trace。也可以用 Trace ID 查詢。";
    } catch (error) {
        showError(error);
    }
}

login.addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = new FormData(login);
    try {
        const response = await request("/api/session", {
            email: form.get("email"), password: form.get("password"), orgId,
        });
        session = response.data.accessToken;
        login.reset();
        login.hidden = true;
        queries.hidden = false;
        await showRecent();
    } catch (error) {
        login.reset();
        showError(error);
    }
});
lookup.addEventListener("submit", (event) => {
    event.preventDefault();
    showTrace(new FormData(lookup).get("trace").toLowerCase());
});
document.querySelector("#recent").addEventListener("click", showRecent);
document.querySelector("#logout").addEventListener("click", () => {
    signOut();
    statusMessage.textContent = "";
});
