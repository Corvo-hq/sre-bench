"""Expose the pinned SigNoz MCP's five diagnostic tools over stdio."""
import json
import os
import subprocess
import sys


TOOLS = frozenset({
    "signoz_query_metrics", "signoz_search_logs", "signoz_search_traces",
    "signoz_get_trace_details", "signoz_list_alerts",
})
SERVER = "/opt/product/bin/signoz-mcp-server"
MAX_FRAME = 1_048_576


def read(stream):
    line = stream.readline(MAX_FRAME + 1)
    if not line:
        return None
    if len(line) > MAX_FRAME or not line.endswith(b"\n"):
        raise ValueError("Invalid SigNoz MCP frame length")
    message = json.loads(line)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise ValueError("Expected a SigNoz JSON-RPC object")
    return message


def send(stream, message):
    stream.write(json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n")
    stream.flush()


def filter_message(request, upstream_in, upstream_out):
    method = request.get("method")
    if "id" not in request:
        if method == "notifications/initialized":
            send(upstream_in, {"jsonrpc": "2.0", "method": method})
        return None

    correlation = {"jsonrpc": "2.0", "id": request["id"]}
    if method == "tools/call":
        params = request.get("params")
        if (not isinstance(params, dict) or not isinstance(params.get("name"), str)
                or params["name"] not in TOOLS or not isinstance(params.get("arguments", {}), dict)):
            return correlation | {"error": {"code": -32602, "message": "Tool is outside the SigNoz read grant"}}
        params = {"name": params["name"], "arguments": params.get("arguments", {})}
    elif method in ("initialize", "ping", "tools/list"):
        params = request.get("params", {}) if method == "initialize" else {}
    else:
        return correlation | {"error": {"code": -32601, "message": "Method is outside the SigNoz read grant"}}

    send(upstream_in, correlation | {"method": method, "params": params})
    response = read(upstream_out)
    while response is not None and "id" not in response:
        response = read(upstream_out)
    if response is None or response["id"] != request["id"]:
        raise ValueError("Unexpected SigNoz MCP response")
    if "error" in response or method in ("ping", "tools/call"):
        return response

    result = response["result"]
    if method == "initialize":
        result = {"protocolVersion": result["protocolVersion"], "serverInfo": result["serverInfo"],
                  "capabilities": {"tools": {}}}
    else:
        tools = [tool for tool in result["tools"] if tool["name"] in TOOLS]
        if result.get("nextCursor") or len(tools) != len(TOOLS) or {tool["name"] for tool in tools} != TOOLS:
            raise ValueError("Pinned SigNoz tool catalog changed")
        result = {"tools": tools}
    return correlation | {"result": result}


def main():
    env = {
        "SIGNOZ_URL": os.environ["SIGNOZ_URL"],
        "SIGNOZ_API_KEY": os.environ["SIGNOZ_API_KEY"],
        "TRANSPORT_MODE": "stdio",
        "ANALYTICS_ENABLED": "false",
        "FEEDBACK_ENABLED": "false",
        "SIGNOZ_DOCS_REFRESH_INTERVAL": "off",
        "SIGNOZ_DOCS_FULL_REFRESH_INTERVAL": "off",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_TRACES_EXPORTER": "none",
    }
    with subprocess.Popen([SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env) as upstream:
        try:
            while request := read(sys.stdin.buffer):
                response = filter_message(request, upstream.stdin, upstream.stdout)
                if response is not None:
                    send(sys.stdout.buffer, response)
        finally:
            upstream.kill()


if __name__ == "__main__":
    main()
