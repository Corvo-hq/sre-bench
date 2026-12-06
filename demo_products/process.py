"""Bounded child-process I/O for the CLI, ACP and MCP adapters."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ, EVENT_WRITE
import signal
import subprocess
import time

MAX_OUTPUT = 256_000


def write_input(process, data, deadline):
    descriptor = process.stdin.fileno()
    os.set_blocking(descriptor, False)
    remaining = memoryview(data)
    with DefaultSelector() as ready:
        ready.register(descriptor, EVENT_WRITE)
        while remaining:
            if not ready.select(max(0, deadline - time.monotonic())):
                raise TimeoutError("Product input timed out")
            try:
                remaining = remaining[os.write(descriptor, remaining):]
            except BlockingIOError:
                continue


def environment(workdir, search_path):
    return {"HOME": str(workdir), "XDG_CONFIG_HOME": str(workdir / "config"),
            "XDG_CACHE_HOME": str(workdir / "cache"), "PATH": search_path,
            "LANG": "C.UTF-8", "DO_NOT_TRACK": "1", "AWS_EC2_METADATA_DISABLED": "true"}


@contextmanager
def child(command, workdir, env):
    process = subprocess.Popen(command, cwd=workdir, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        yield process
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        process.stdin.close()
        process.stdout.close()


class Output:
    def __init__(self, process, deadline, max_output=MAX_OUTPUT):
        self.stream = process.stdout
        self.pending = b""
        self.deadline = deadline
        self.total_read = 0
        self.max_output = max_output

    def chunk(self):
        with DefaultSelector() as ready:
            ready.register(self.stream, EVENT_READ)
            if not ready.select(max(0, self.deadline - time.monotonic())):
                raise TimeoutError("Product timed out")
        chunk = os.read(self.stream.fileno(), 4096)
        self.total_read += len(chunk)
        if self.total_read > self.max_output:
            raise ValueError("Product output was too large")
        return chunk

    def line(self):
        while b"\n" not in self.pending:
            chunk = self.chunk()
            if not chunk:
                raise EOFError("Product closed its response stream")
            self.pending += chunk
        line, self.pending = self.pending.split(b"\n", 1)
        return line


def invoke(command, workdir, env, deadline, prompt=None):
    with child(command, workdir, env) as process:
        if prompt is not None:
            write_input(process, prompt.encode(), deadline)
        process.stdin.close()
        output = Output(process, deadline)
        chunks = []
        while chunk := output.chunk():
            chunks.append(chunk)
        if process.wait(timeout=max(0, deadline - time.monotonic())):
            raise RuntimeError("Product command failed")
    return b"".join(chunks)


class RPC:
    def __init__(self, process, deadline, *, on_notice=None, max_output=MAX_OUTPUT):
        self.process = process
        self.output = Output(process, deadline, max_output)
        self.on_notice = on_notice
        self.ident = 0

    def send(self, **message):
        data = json.dumps({"jsonrpc": "2.0"} | message).encode() + b"\n"
        write_input(self.process, data, self.output.deadline)

    def call(self, method, **params):
        self.ident += 1
        self.send(id=self.ident, method=method, params=params)
        while True:
            message = json.loads(self.output.line())
            if "method" in message:
                if "id" in message:
                    # Only an explicit denial is supported for ACP tool approvals.
                    if message["method"] == "session/request_permission":
                        self.send(id=message["id"], result={"outcome": {"outcome": "cancelled"}})
                    else:
                        self.send(id=message["id"], error={"code": -32601, "message": "Unavailable"})
                elif self.on_notice:
                    self.on_notice(message)
                continue
            if message.get("id") != self.ident:
                continue
            if "error" in message:
                raise RuntimeError("Product RPC failed")
            return message["result"]


def executable(path):
    path = Path(path)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("Product executables must be absolute executable paths")
    return str(path)
