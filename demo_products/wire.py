"""Private stdio framing used between the coordinator and a product container."""
from base64 import b64decode, b64encode
import json
from threading import Lock
from urllib.parse import urlsplit

BODY_LIMIT = 1_000_000
REPLY_LIMIT = 2_000_000
FRAME_LIMIT = 3_000_000
MODEL_PATHS = {"/v1/messages", "/v1/messages?beta=true",
               "/v1/messages/count_tokens", "/v1/messages/count_tokens?beta=true"}
PATHS = {"model": MODEL_PATHS, "trace": {"/api/v5/query_range"}}
HEADERS = {"authorization", "x-api-key", "signoz-api-key", "content-type", "anthropic-version"}


def pack(data):
    return b64encode(data).decode("ascii")


def unpack(data, limit):
    body = b64decode(data, validate=True)
    if len(body) > limit:
        raise ValueError("Product frame body exceeds its limit")
    return body


def loopback_port(url):
    target = urlsplit(url)
    if (target.scheme != "http" or target.hostname != "127.0.0.1" or not target.port
            or target.path or target.query or target.fragment or target.username or target.password):
        raise ValueError("Expected an explicit loopback product endpoint")
    return target.port


class Wire:
    def __init__(self, source, sink):
        self.source = source
        self.sink = sink
        self.lock = Lock()

    def read(self):
        data = self.source.readline(FRAME_LIMIT + 1)
        if not data:
            raise EOFError("Product transport closed")
        if len(data) > FRAME_LIMIT or not data.endswith(b"\n"):
            raise ValueError("Product frame exceeds its limit")
        return json.loads(data)

    def send(self, **message):
        data = json.dumps(message, separators=(",", ":")).encode() + b"\n"
        if len(data) > FRAME_LIMIT:
            raise ValueError("Product frame exceeds its limit")
        with self.lock:
            remaining = memoryview(data)
            while remaining:
                written = self.sink.write(remaining)
                if not written:
                    raise BrokenPipeError("Product transport is not writable")
                remaining = remaining[written:]
            self.sink.flush()
