"""Opt-in offline smoke for the Docker builds and native Anthropic request shapes."""
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler
from socketserver import UnixStreamServer
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest

from demo_products.process import RPC
from harness.gateway import SONNET
from harness.live.product_container import cli_container
import test_product_model_policy as policy_tests


FIXTURES = Path(__file__).resolve().parent / "fixtures"
URL = "http://127.0.0.1:18765"
PROMPT = "Say ok.\n"
MANIFEST = os.environ.get("SREBENCH_PRODUCTS_V2_SMOKE_MANIFEST")
CONTAINER_OPTIONS = ["--pull", "never", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, text=True, timeout=60, **kwargs)


def invocation(product, root):
    env = {
        "HOME": "/tmp", "ANTHROPIC_API_KEY": "sk-probe-dummy", "ANTHROPIC_BASE_URL": URL,
        "ANTHROPIC_MODEL": SONNET, "ANTHROPIC_SMALL_FAST_MODEL": SONNET,
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "4096", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false", "DISABLE_TELEMETRY": "1",
    }
    env.update({f"ANTHROPIC_DEFAULT_{size}_MODEL": SONNET for size in ("HAIKU", "SONNET", "OPUS")})
    if product == "opensre":
        env.update(LLM_PROVIDER="custom-anthropic", CUSTOM_ANTHROPIC_BASE_URL=URL,
                   CUSTOM_ANTHROPIC_API_KEY="sk-probe-dummy", CUSTOM_ANTHROPIC_MODEL=SONNET,
                   OPENSRE_PROMPT_LOG_DISABLED="1", LLM_MAX_TOKENS="4096")
        return env, "/opt/product/venv/bin/opensre", ["--json", "ask", "--ephemeral", "-"]
    if product == "signoz-agent":
        config = {"mcpServers": {"signoz": {"command": "node", "args": ["/probe/mock-mcp.cjs"]}}}
        return env, "claude", [
            "-p", "--output-format", "json", "--permission-mode", "default", "--strict-mcp-config",
            "--mcp-config", json.dumps(config), "--disallowedTools", "WebSearch WebFetch Bash Edit Write NotebookEdit",
            "--allowedTools", "mcp__signoz__signoz_query_metrics", "--tools", "",
        ]
    if product == "holmesgpt":
        model = "anthropic/" + SONNET
        (root / "holmes.json").write_text(json.dumps({"model": model, "toolsets": {
            name: {"enabled": False} for name in ("internet", "bash", "connectivity_check")
        }}))
        (root / "models.json").write_text(json.dumps({
            model: {"model": model, "api_base": URL, "max_tokens": 4096},
        }))
        env.update(LITELLM_LOCAL_MODEL_COST_MAP="True", SENTRY_DSN="", MODEL_LIST_FILE_LOCATION="/probe/models.json")
        return env, "/opt/product/venv/bin/holmes", [
            "investigate", "alertmanager", "--alertmanager-url", URL, "--alertmanager-alertname", "ProbeAlert",
            "--alertmanager-label", "srebench_lane=probe", "-n", "1", "--config", "/probe/holmes.json",
        ]
    env.update(CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS="1", ENABLE_TOOL_SEARCH="false")
    return env, "/opt/nuphos-claude-agent-acp/node_modules/.bin/claude-agent-acp", []


def native_requests(product, image_id, mock_image_id):
    with TemporaryDirectory(prefix="product-model-") as directory:
        root = Path(directory)
        root.chmod(0o755)
        mock = root.name + "-mock"
        client = root.name + "-client"
        (root / "mock-mcp.cjs").write_bytes((FIXTURES / "product-model-mock-mcp.cjs").read_bytes())
        env, entry, args = invocation(product, root)
        try:
            docker("run", "-d", *CONTAINER_OPTIONS, "--name", mock, "--network", "none",
                   "-v", f"{FIXTURES / 'product-model-mock.py'}:/mock.py:ro", "--entrypoint", "python3",
                   mock_image_id, "-u", "/mock.py", "18765", stdout=subprocess.DEVNULL)
            for _ in range(30):
                if "ready" in docker("logs", mock, capture_output=True).stdout.splitlines():
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("Synthetic loopback server did not start")
            command = ["run", "-i", *CONTAINER_OPTIONS, "--name", client, "--network", f"container:{mock}",
                       "--workdir", "/tmp", "-v", f"{root}:/probe:ro"]
            for name, value in env.items():
                command.extend(["-e", f"{name}={value}"])
            command.extend(["--entrypoint", entry, image_id, *args])
            if product == "nuphos-claude":
                with subprocess.Popen(["docker", *command], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                    try:
                        rpc = RPC(proc, time.monotonic() + 45)
                        rpc.call("initialize", protocolVersion=1, clientCapabilities={})
                        session = rpc.call("session/new", cwd="/tmp", mcpServers=[{
                            "name": "kube", "command": "node", "args": ["/probe/mock-mcp.cjs", "kube_get"], "env": [],
                        }], _meta={"claudeCode": {"options": {"tools": ["Bash", "Skill"], "strictMcpConfig": True}}})
                        result = rpc.call("session/prompt", sessionId=session["sessionId"],
                                          prompt=[{"type": "text", "text": PROMPT.strip()}])
                        if result.get("stopReason") != "end_turn":
                            raise AssertionError("Native ACP prompt did not complete")
                    finally:
                        proc.stdin.close()
                        if proc.poll() is None:
                            proc.terminate()
            else:
                result = docker(*command, input=PROMPT, capture_output=True)
                if product == "signoz-agent":
                    answer = json.loads(result.stdout)
                    if answer.get("is_error") or answer.get("result") != "ok":
                        raise AssertionError("Claude Code did not answer the stdin prompt")
            return [json.loads(line) for line in docker("logs", mock, capture_output=True).stdout.splitlines()
                    if line != "ready"]
        finally:
            subprocess.run(["docker", "rm", "-f", client, mock], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15, check=False)


@unittest.skipUnless(MANIFEST, "set SREBENCH_PRODUCTS_V2_SMOKE_MANIFEST to the built images manifest")
class ProductModelClientTests(unittest.TestCase):
    def test_cli_relay_only_reaches_explicit_run_sockets(self):
        images = json.loads(Path(MANIFEST).read_text())["products"]

        class ModelStub(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"scope probe")

        program = """
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

assert not Path('/run/benchmark/model.sock').exists()
assert not Path('/var/run/docker.sock').exists()
base = 'http://127.0.0.1:8081'
assert urlopen(Request(base + '/v1/messages?beta=true', data=b'{}')).read() == b'scope probe'
try:
    urlopen(Request(base + '/v1/files', data=b'{}'))
except HTTPError as error:
    assert error.code == 403
else:
    raise AssertionError('Relay passed an out-of-contract path')
print('isolated')
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sockets, inputs = root / "sockets", root / "inputs"
            sockets.mkdir(mode=0o700)
            inputs.mkdir(mode=0o755)
            with UnixStreamServer(str(sockets / "model.sock"), ModelStub) as server:
                serving = Thread(target=server.serve_forever, daemon=True)
                serving.start()
                try:
                    for product in ("opensre", "holmesgpt"):
                        with self.subTest(product=product), cli_container(
                            images[product]["image_id"], sockets, inputs, {},
                        ) as (launch, origins):
                            self.assertEqual({"model": "http://127.0.0.1:8081"}, origins)
                            self.assertEqual("isolated\n", launch(
                                ("python3", "-c", program), None, time.time() + 10, time.time() + 20, lambda: None,
                            ))
                finally:
                    server.shutdown()
                    serving.join()

    def test_native_clients_complete_and_gateway_accepts_their_requests(self):
        images = json.loads(Path(MANIFEST).read_text())["products"]
        for product, names in policy_tests.CAPTURED_GRANTS.items():
            with self.subTest(product=product):
                image = images[product]
                if product == "nuphos-claude":
                    image = image["runtime"]
                requests = native_requests(product, image["image_id"], images["opensre"]["image_id"])
                self.assertTrue(any(not request["path"].startswith("/v1/messages/count_tokens")
                                    for request in requests))
                gateway = policy_tests.ProductModelPolicyTests()
                self.addCleanup(gateway.doCleanups)
                gateway.setUp()
                grant = gateway.open_grant("native-capture", product, names)
                for request in requests:
                    status, response = gateway.post(request["body"], request["path"], request["headers"], grant,
                                                    api_key=request["uses_api_key"])
                    self.assertEqual(status, 200, response if status != 200 else None)
                self.assertTrue(any(event["kind"] == "model_receipt" and event["payload"]["status"] == "ok"
                                    for event in gateway.journal.events("native-capture")))
