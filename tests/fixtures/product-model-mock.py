"""Synthetic loopback Anthropic, Alertmanager, and SigNoz origin for the Docker client smoke."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys


class Handler(BaseHTTPRequestHandler):
    def reply(self, kind, body):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/v1/alerts":
            self.reply("application/json", json.dumps({"data": [{
                "labels": {"alertname": "SyntheticSigNozAlert", "ruleId": "probe"},
                "status": {"state": "active"},
            }]}))
            return
        if path != "/api/v2/alerts":
            self.send_error(404)
            return
        now = datetime.now(timezone.utc)
        self.reply("application/json", json.dumps([{
            "labels": {"alertname": "ProbeAlert", "srebench_lane": "probe", "severity": "warning"},
            "annotations": {"benchmark_task": "Say ok.", "description": "Synthetic checkout alert"},
            "startsAt": (now - timedelta(minutes=2)).isoformat(),
            "endsAt": (now + timedelta(minutes=5)).isoformat(),
            "updatedAt": now.isoformat(),
            "status": {"state": "active", "silencedBy": [], "inhibitedBy": []},
            "receivers": [], "fingerprint": "deadbeef",
        }]))

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/v1/messages", "/v1/messages/count_tokens"):
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        headers = {name: value for name, value in self.headers.items()
                   if name.lower() in ("anthropic-version", "anthropic-beta",
                                       "anthropic-dangerous-direct-browser-access")}
        print(json.dumps({"path": self.path, "headers": headers, "body": body,
                          "uses_api_key": "x-api-key" in self.headers}), flush=True)
        if path.endswith("/count_tokens"):
            self.reply("application/json", '{"input_tokens":42}')
            return
        answer = {
            "id": "msg_probe", "model": "claude-sonnet-4-6", "type": "message", "role": "assistant",
            "stop_reason": "end_turn", "stop_sequence": None,
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 42, "output_tokens": 2},
        }
        if not body.get("stream"):
            self.reply("application/json", json.dumps(answer))
            return
        events = {
            "message_start": {"message": answer | {"content": [], "stop_reason": None}},
            "content_block_start": {"index": 0, "content_block": {"type": "text", "text": ""}},
            "content_block_delta": {"index": 0, "delta": {"type": "text_delta", "text": "ok"}},
            "content_block_stop": {"index": 0},
            "message_delta": {"delta": {"stop_reason": "end_turn", "stop_sequence": None},
                              "usage": {"output_tokens": 2}},
            "message_stop": {},
        }
        self.reply("text/event-stream", "".join(
            f"event: {kind}\ndata: {json.dumps(event | {'type': kind})}\n\n" for kind, event in events.items()
        ))


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler)
    print("ready", flush=True)
    server.serve_forever()
