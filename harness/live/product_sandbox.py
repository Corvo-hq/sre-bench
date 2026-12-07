"""MCP tools backed by the single-run R06 checkout and private proposal store."""
from pathlib import PurePosixPath
import json
import subprocess
from threading import Lock

from .product_candidate import MANIFEST, MAX_PENDING_PATCH, PendingPatch, retain_pending_patch


TOOLS = {
    "list_files": ("List files in this investigation's checkout.", {}, True),
    "read_file": ("Read a file from this investigation's checkout.", {"path": "string"}, True),
    "propose_patch": ("Submit a git unified diff applicable to the checkout.", {"diff": "string"}, False),
}
MAX_FILE_BYTES = 256 * 1024


class ProductSandbox:
    def __init__(self, checkout, journal, pending, run, check, *, app_installed=False):
        self.checkout = checkout.resolve(strict=True)
        self.journal = journal
        self.pending = pending
        self.run = run
        self.check = check
        self.app_installed = app_installed
        self.base = self.git("rev-parse", "--verify", "HEAD").strip().decode()
        if self.git("status", "--porcelain", "--untracked-files=all"):
            raise ValueError("The product checkout must start clean")
        self.files = frozenset(self.git("ls-files", "-z").decode().rstrip("\0").split("\0"))
        if MANIFEST not in self.files:
            raise ValueError("Missing Catalog manifest in the checked-out baseline")
        self.lock = Lock()

    def git(self, *args, patch=None):
        result = subprocess.run(["git", "-C", str(self.checkout), *args], input=patch,
                                capture_output=True, timeout=10)
        if result.returncode:
            raise ValueError("Git rejected the proposed operation")
        return result.stdout

    def call(self, name, arguments):
        self.check()
        if not isinstance(name, str) or name not in TOOLS or not isinstance(arguments, dict):
            raise ValueError("Unsupported sandbox tool")
        fields = TOOLS[name][1]
        if arguments.keys() != fields.keys() or any(not isinstance(value, str) for value in arguments.values()):
            raise ValueError("Malformed sandbox arguments")
        if name == "list_files":
            return {"files": sorted(self.files), "base": self.base}
        if name == "read_file":
            path = arguments["path"]
            if path not in self.files or any(part in {".git", ".."} for part in PurePosixPath(path).parts):
                raise ValueError("Path is outside the single-run checkout")
            target = self.checkout / path
            if (not target.is_file() or target.resolve(strict=True) != target
                    or target.stat().st_size > MAX_FILE_BYTES):
                raise ValueError("Unsupported checkout file")
            return {"path": path, "content": target.read_text(encoding="utf-8")}

        patch = arguments["diff"].encode()
        if not 0 < len(patch) <= MAX_PENDING_PATCH or not patch.startswith(b"diff --git "):
            raise ValueError("Expected a bounded git unified diff")
        with self.lock:
            if self.git("rev-parse", "--verify", "HEAD").strip().decode() != self.base:
                raise ValueError("The checkout base changed")
            numstat = self.git("apply", "--numstat", "-z", patch=patch).split(b"\0")
            if (len(numstat) != 2 or not numstat[0].endswith(b"\t" + MANIFEST.encode())
                    or not all(field.isdigit() for field in numstat[0].split(b"\t")[:2])):
                raise ValueError("The diff must edit only the Catalog manifest")
            self.git("apply", "--check", "--index", patch=patch)
            if any(event["kind"] in {"product_candidate_pending_app", "product_candidate_pending_review"}
                   for event in self.journal.events(self.run)):
                raise ValueError("This investigation already submitted a candidate")
            self.check()
            return retain_pending_patch(self.journal, self.pending, self.run, PendingPatch(self.base, patch),
                                        app_installed=self.app_installed)

    def dispatch(self, request):
        """Handle MCP JSON-RPC for the trusted single-run transport."""
        self.check()
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            raise ValueError("Invalid MCP request")
        ident = request.get("id")
        method = request.get("method")
        params = request.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("Invalid MCP parameters")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in ("2024-11-05", "2025-03-26", "2025-06-18") else "2025-03-26"
            result = {"protocolVersion": version, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "sandbox", "version": "1"}}
        elif method == "notifications/initialized":
            return None
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "description": description,
                                 "inputSchema": {"type": "object", "additionalProperties": False,
                                                 "properties": {key: {"type": kind} for key, kind in fields.items()},
                                                 "required": list(fields)},
                                 "annotations": {"readOnlyHint": readonly}}
                                for name, (description, fields, readonly) in TOOLS.items()]}
        elif method == "tools/call":
            try:
                data = self.call(params.get("name"), params.get("arguments", {}))
                result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}
            except ValueError as error:
                result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Unknown method"}}
        return {"jsonrpc": "2.0", "id": ident, "result": result}
