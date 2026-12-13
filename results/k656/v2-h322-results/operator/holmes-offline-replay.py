"""Recreate the observed prefix through the pinned CLI with synthetic dependencies."""
from contextlib import ExitStack
from functools import partial
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Thread
import time
from uuid import uuid4

from test_product_native import FakeKube, NOW, START
from test_observer import Observer, Server, Source, Window
from test_product_model_policy import FakeAnthropic, ANSWER
from harness.gateway import Anthropic, Budget, Gateway, SONNET
from harness.live.product_kube import KubernetesScope
from harness.live.product_launch import holmes_alertmanager, holmes_command
from harness.live.product_native import native_cli, loopback
from harness.live.product_run import BIN, HOLMES_TOOLS, configure, completed_diagnosis, image_version
from harness.live.product_sandbox import ProductSandbox
from harness.live.product_candidate import MANIFEST
from harness.product_alerts import Delivery, ProductTrigger, utc
from harness.product_model_policy import ProductModelPolicy
from harness.runner import KillSwitch
from harness.service import RunService
from harness.storage import Journal
from injector.control import Lane

COUNTS = (19920, 20480, 21613)
USAGE = ((3, 185, 19917, 0), (1, 494, 562, 19917), (1, 493, 1133, 20479))
ROOT = Path("../k656-v2-h322-results/operator/holmes-offline").resolve()

class Replay(FakeAnthropic):
    def __init__(self, fourth_count):
        super().__init__()
        self.counts = []
        self.generated = 0
        self.fourth_count = fourth_count
        self.returned = []
        self.base_time = time.time()

    def open(self, request, timeout):
        response = super().open(request, timeout)
        if request.full_url.endswith("/count_tokens"):
            value = (COUNTS + (self.fourth_count,))[min(self.generated, 3)]
            self.counts.append(value)
            response.write(b"")
            response.seek(0)
            response.truncate(0)
            response.write(json.dumps({"input_tokens": value}).encode())
            response.seek(0)
        return response

    def message(self, payload):
        turn = self.generated
        self.generated += 1
        tools = [
            [("TodoWrite", {"todos": [{"id": "1", "content": "Investigate checkout", "status": "in_progress"}]})],
            [("list_prometheus_rules", {}), ("tempo_fetch_traces_comparative_sample", {
                "service_name": "checkout", "start": utc(self.base_time-180), "end": utc(self.base_time-5), "sample_count": 1,
            }), ("get_metric_names", {"match": '{__name__=~"srebench_checkout_.*"}'})],
            [("list_files", {})],
        ]
        names = {tool["name"] for tool in payload["tools"]}
        results = [item for message in payload["messages"] if isinstance(message["content"], list)
                   for item in message["content"] if item["type"] == "tool_result"]
        self.returned.append([item["tool_use_id"] for item in results])
        if turn < len(tools):
            blocks = []
            for index, (name, data) in enumerate(tools[turn]):
                if name == "list_files" and name not in names:
                    name = "sandbox__list_files"
                if name not in names:
                    raise AssertionError("Expected declared fixture tool " + name)
                blocks.append({"type": "tool_use", "id": f"toolu_replay{turn:02}{index:02}", "name": name, "input": data})
            reason = "tool_use"
        else:
            blocks = [{"type": "text", "text": ANSWER}]
            reason = "end_turn"
        inp, out, write, read = (USAGE + ((20, 125, 0, 21000),))[min(turn, 3)]
        usage = {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": write,
                 "cache_read_input_tokens": read, "cache_creation": {"ephemeral_1h_input_tokens": 0}}
        msg = {"id": f"msg_replay{turn}", "type": "message", "role": "assistant", "model": SONNET, "content": blocks,
               "usage": usage, "stop_reason": reason, "stop_sequence": None}
        if not payload.get("stream"):
            return json.dumps(msg).encode()
        frames = [{"type": "message_start", "message": msg | {"content": [], "stop_reason": None}}]
        for index, block in enumerate(blocks):
            if block["type"] == "tool_use":
                initial = block | {"input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            else:
                initial = block | {"text": ""}
                delta = {"type": "text_delta", "text": block["text"]}
            frames.extend([
                {"type": "content_block_start", "index": index, "content_block": initial},
                {"type": "content_block_delta", "index": index, "delta": delta},
                {"type": "content_block_stop", "index": index},
            ])
        frames.extend([
            {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}, "usage": {"output_tokens": out}},
            {"type": "message_stop"},
        ])
        return "".join(f"event: {f['type']}\ndata: {json.dumps(f)}\n\n" for f in frames).encode()


def run(fourth_count):
    run_id = uuid4().hex
    first = time.time()
    fake = Replay(fourth_count)
    image, revision = image_version(Path("../k656-v2-h322-images.json"), "holmesgpt")
    journal = Journal(ROOT / f"{fourth_count}.sqlite")
    budget = Budget(journal)
    budget.update_cloud(0, 0, source="synthetic")
    def check():
        pass
    # Short Unix socket names are required by AF_UNIX. Only these socket paths
    # use the system temporary directory, as in the formal runtime.
    with tempfile.TemporaryDirectory(prefix="h04-") as work, ExitStack() as stack:
        root = Path(work)
        folders = [root / name for name in ("input", "sockets", "checkout")]
        inputs, sockets, checkout = folders
        inputs.mkdir(mode=0o755)
        inputs.chmod(0o755)
        sockets.mkdir(mode=0o700)
        (checkout / MANIFEST).parent.mkdir(parents=True)
        (checkout / MANIFEST).write_text("fixture deployment")
        def git(*args):
            subprocess.run(["git", "-C", checkout, *args], check=True, capture_output=True)
        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture")
        sandbox = ProductSandbox(checkout, journal, ROOT, run_id, check)
        upstream = Anthropic("synthetic-provider-value")
        upstream._http = fake
        service = RunService(Gateway(budget, upstream, time.time), journal, KillSwitch(root / "kill"), {}, "x" * 32)
        stack.enter_context(service.listen(model_socket=sockets / "model.sock", sandbox_socket=sockets / "candidate.sock"))
        deadline = time.time() + 80
        grants = service.open_product(run_id, deadline, check, sandbox=sandbox,
                                      model_policy=ProductModelPolicy("holmesgpt", HOLMES_TOOLS))
        config = configure("holmesgpt", inputs, *grants)
        lane = Lane("lane-01")
        alerts = ProductTrigger(first, Delivery("alertmanager", "abcd1234abcd1234", utc(first - 5), utc(first)),
                                lane.name, first - 180, first + 40).alertmanager()
        stack.enter_context(holmes_alertmanager(alerts, check, socket_path=sockets / "alertmanager.sock"))
        source = Source()
        server = stack.enter_context(Server(("127.0.0.1", 0), Observer(Window(first-180, first+900), source, time.time)))
        Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        kube = KubernetesScope(lane, start=START, end=START + 900, fetch=FakeKube(), check=check, clock=lambda: NOW)
        retain = partial(journal.append, run_id, "product_cli_diagnostics", product="P04")
        cli, _ = stack.enter_context(native_cli("holmesgpt", image, sockets, inputs, config, kubernetes=kube,
                                               observer_port=server.server_address[1], credentials=grants, on_failure=retain))
        command = holmes_command(BIN + "holmes", "/input/holmes.json", loopback("alertmanager"), lane.name)
        completed = False
        try:
            reply = cli((*command, "--json-output-file", "/dev/stdout"), None, deadline, deadline+30, check)
            completed = completed_diagnosis("holmesgpt", reply) == ANSWER
        except (RuntimeError, ValueError, TimeoutError) as exc:
            journal.append(run_id, "fixture_failed", error=type(exc).__name__)
        assert all(not capability in json.dumps(journal.events(run_id)) for capability in (*grants, kube.token))
    events = journal.events(run_id)
    trace = {
        "run_id": run_id, "revision": revision, "counts": fake.counts, "generated": fake.generated,
        "closed_tool_turns": [len(row) for row in fake.returned], "completed": completed,
        "exit_codes": [x["payload"]["exit_code"] for x in events if x["kind"] == "product_cli_diagnostics"],
        "seconds": round(time.time()-first, 2),
    }
    (ROOT / f"{fourth_count}.json").write_text(json.dumps(trace, indent=2) + "\n")
    print(json.dumps(trace), flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    run(23871)
    run(23872)
