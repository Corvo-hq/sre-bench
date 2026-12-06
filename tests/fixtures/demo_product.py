"""Minimal executable products for the CLI, ACP, MCP and Holmes adapters."""
import json
import os
from pathlib import Path
import socket
import sys
from types import ModuleType, SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler


def post(url, path, body, headers):
    request = Request(url + path, json.dumps(body).encode(), {"content-type": "application/json"} | headers)
    with build_opener(ProxyHandler({})).open(request, timeout=10) as reply:
        return json.load(reply)


def answer(url, token, model, messages, **extra):
    data = {"model": model, "messages": messages, "tools": [{"type": "forbidden"}], "metadata": {"fixture": True}} | extra
    headers = {"x-api-key": token}
    assert post(url, "/v1/messages/count_tokens?beta=true", data, headers) == {"input_tokens": 42}
    try:
        post(url, "/actions", {}, headers)
    except HTTPError as error:
        assert error.code == 403
    else:
        raise AssertionError("The relay admitted an unrelated endpoint")
    return post(url, "/v1/messages?beta=true", data, headers)["content"][0]["text"]


def opensre(args):
    assert args == ["--json", "ask", "--ephemeral", "-"]
    text = answer(os.environ["CUSTOM_ANTHROPIC_BASE_URL"], os.environ["CUSTOM_ANTHROPIC_API_KEY"],
                  os.environ["CUSTOM_ANTHROPIC_MODEL"], [{"role": "user", "content": sys.stdin.read()}],
                  max_tokens=5000)
    stdout(status="success", response=text)


def stdout(**body):
    print(json.dumps(body), flush=True)


def request(method):
    call = json.loads(sys.stdin.readline())
    assert call["method"] == method
    return call


def response(call, **result):
    stdout(id=call["id"], jsonrpc="2.0", result=result)


def nuphos(args):
    assert args == []
    call = request("initialize")
    assert call["params"]["protocolVersion"] == 1
    response(call, protocolVersion=1)
    call = request("session/new")
    assert call["params"] == {"cwd": "/tmp/product", "mcpServers": []}
    response(call, sessionId="fixture-session")
    call = request("session/prompt")
    for ident, method in [(50, "session/request_permission"), (51, "fs/read_text_file")]:
        stdout(jsonrpc="2.0", id=ident, method=method, params={})
        reply = json.loads(sys.stdin.readline())
        assert reply["id"] == ident
        if ident == 50:
            assert reply["result"] == {"outcome": {"outcome": "cancelled"}}
        else:
            assert reply["error"]["code"] == -32601
    params = call["params"]
    assert params["sessionId"] == "fixture-session"
    text = answer(os.environ["ANTHROPIC_BASE_URL"], os.environ["ANTHROPIC_API_KEY"],
                  os.environ["ANTHROPIC_MODEL"], [{"role": "user", "content": params["prompt"][0]["text"]}])
    for session in ("unrelated-session", "fixture-session"):
        notice = {"sessionId": session, "update": {"sessionUpdate": "agent_message_chunk",
                  "content": {"type": "text", "text": text if session == "fixture-session" else "unrelated notice"}}}
        stdout(jsonrpc="2.0", method="session/update", params=notice)
    response(call, stopReason="end_turn")


def signoz(args, read_only=True):
    assert args == []
    call = request("initialize")
    assert call["params"]["protocolVersion"] == "2025-03-26"
    response(call, protocolVersion="2025-03-26")
    request("notifications/initialized")
    call = request("tools/list")
    response(call, tools=[{"name": "signoz_get_trace_details", "annotations": {"readOnlyHint": read_only}}])
    if not read_only:
        return
    call = request("tools/call")
    name, arguments = call["params"]["name"], call["params"]["arguments"]
    assert name == "signoz_get_trace_details" and arguments["includeSpans"] is True
    ticket = arguments["traceId"]
    payload = post(os.environ["SIGNOZ_URL"], "/api/v5/query_range", {"compositeQuery": {"queries": [
        {"spec": {"filter": {"expression": f"trace_id = '{ticket}'"}}},
    ]}}, {"Signoz-Api-Key": os.environ["SIGNOZ_API_KEY"]})
    assert all(row["trace_id"] == ticket for row in payload["data"]["results"][0]["rows"])
    response(call, content=[{"type": "text", "text": json.dumps(payload)}])


def holmes(args):
    assert args == ["-I", "/opt/runner/demo_products/holmes_entry.py"]
    from demo_products.holmes_entry import main

    class Config:
        def __init__(self, *, model, api_base, max_steps):
            assert max_steps == 2
            self.model = model.removeprefix("anthropic/")
            self.api_base = api_base

        def create_toolcalling_llm(self, *, toolset_tag_filter, enable_all_toolsets_possible):
            assert toolset_tag_filter == [] and enable_all_toolsets_possible is False
            return self

        def with_executor(self, executor):
            assert executor.tools == []
            return self

        def call(self, messages):
            text = answer(self.api_base, os.environ["ANTHROPIC_API_KEY"], self.model, messages, max_tokens=1500)
            return SimpleNamespace(result=text)

    for name, exports in {"holmes.config": {"Config": Config},
                          "holmes.core.tools_utils.tool_executor": {"ToolExecutor": lambda tools: SimpleNamespace(tools=tools)}}.items():
        module = ModuleType(name)
        vars(module).update(exports)
        sys.modules[name] = module
    main()


def probe(paths, host_port):
    assert os.getuid() == 65532
    assert {name for _, name in socket.if_nameindex()} == {"lo"}
    assert all(not Path(path).exists() for path in paths)
    assert os.statvfs("/").f_flag & os.ST_RDONLY
    assert not Path("/var/run/secrets/kubernetes.io/serviceaccount/token").exists()
    assert not Path("/var/run/docker.sock").exists()
    assert not {"KUBECONFIG", "HTTP_PROXY", "HTTPS_PROXY"} & os.environ.keys()
    Path("scratch-ok").write_text("ok")
    for address in (("127.0.0.1", host_port), ("192.0.2.1", 443), ("169.254.169.254", 80)):
        try:
            with socket.create_connection(address, timeout=0.5):
                raise AssertionError("Unexpected network access")
        except OSError:
            pass


if __name__ == "__main__":
    root, product, *args = sys.argv[1:]
    sys.path.insert(0, root)
    checks = os.environ.get("FIXTURE_ISOLATION")
    if checks:
        probe(**json.loads(checks))
    {"opensre": opensre, "nuphos-claude": nuphos, "signoz-agent": signoz, "holmesgpt": holmes,
     "non-read-only": lambda opts: signoz(opts, read_only=False)}[product](args)
