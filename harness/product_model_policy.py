"""Provider-facing request policy for v2 product model capabilities."""
from dataclasses import dataclass
import re


MESSAGE_FIELDS = {
    "model", "messages", "max_tokens", "system", "tools", "tool_choice", "thinking", "temperature",
    "top_p", "top_k", "stop_sequences", "stream", "output_config", "cache_control",
}
MAX_OUTPUT_TOKENS = 12_000
OPENSRE_REQUEST_OUTPUT = 4_096
CLAUDE_CLIENTS = {"nuphos-claude", "signoz-agent"}
CLAUDE_BETAS = {
    "claude-code-20250219",
    "interleaved-thinking-2025-05-14",
    "context-management-2025-06-27",
    "thinking-token-count-2026-05-13",
    "effort-2025-11-24",
}
CLAUDE_CONTEXT = {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}
# The pinned OpenSRE CLI advertises these built-ins even with an empty workspace.
# Known built-ins outside the grant can be removed. Unknown declarations still fail closed.
OPENSRE_BUILTINS = frozenset("""
    analyze_github_ci_reliability analyze_local_repositories apply_patch ask_hosted_gateway
    ask_user_choice cancel_hosted_gateway_prompt check_hosted_gateway cli_exec code_implement
    count_files edit_scheduled_loop execute_python_code get_sre_guidance list_files list_scheduled_loops
    memory_forget memory_recall memory_remember propose_scheduled_delivery read_file
    read_structured_file repository_preferences resolve_merge_conflicts run_scheduled_loop
    scan_github_ci_health scan_local_git_workspace schedule_prompt_loop search_files
    session_goal_complete session_goal_set shell_run skill_view start_hosted_gateway
    stop_hosted_gateway stop_scheduled_loop tool_search update_plan work_task_add
    work_task_complete work_task_list work_task_prioritize work_task_schedule_checkin work_task_update
    alertmanager_silences kubernetes_list_configmaps kubernetes_list_ingresses kubernetes_list_nodes
    query_grafana_alert_rules query_grafana_annotations
""".split())
MODEL_ROUTES = {
    "/v1/messages": "/v1/messages",
    "/v1/messages/count_tokens": "/v1/messages/count_tokens",
    "/v1/messages?beta=true": "/v1/messages",
    "/v1/messages/count_tokens?beta=true": "/v1/messages/count_tokens",
}
CLIENT_TOOL_FIELDS = {"type", "name", "description", "input_schema", "cache_control", "strict"}
BLOCK_FIELDS = {
    "text": {"type", "text", "cache_control"},
    "tool_use": {"type", "id", "name", "input", "cache_control"},
    "tool_result": {"type", "tool_use_id", "content", "is_error", "cache_control"},
    "thinking": {"type", "thinking", "signature"},
    "redacted_thinking": {"type", "data"},
}
TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")


class ProviderToolDisallowed(ValueError):
    def __init__(self, rule):
        super().__init__("Provider tool or request option is disabled")
        self.rule = rule


def fields(value, keys):
    return isinstance(value, dict) and value.keys() <= keys


def cache_control(value):
    return (fields(value, {"type", "ttl"}) and value.get("type") == "ephemeral"
            and value.get("ttl", "5m") in ("5m", "1h"))


def local_schema(schema):
    if not isinstance(schema, dict):
        return False
    pending = [schema]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if value.keys() & {"$schema", "$id", "$vocabulary"}:
                return False
            for key, item in value.items():
                if key in {"$ref", "$dynamicRef", "$recursiveRef"} and (
                    not isinstance(item, str) or not item.startswith("#")
                ):
                    return False
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return True


def text_block(block):
    return (fields(block, BLOCK_FIELDS["text"]) and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            and ("cache_control" not in block or cache_control(block["cache_control"])))


@dataclass(frozen=True)
class ProductModelPolicy:
    product_id: str
    tool_names: frozenset[str]

    def __post_init__(self):
        names = frozenset(self.tool_names)
        if not self.product_id or any(not isinstance(name, str) or not TOOL_NAME.fullmatch(name) for name in names):
            raise ValueError("Invalid product tool policy")
        object.__setattr__(self, "tool_names", names)

    def route(self, path, headers):
        if path not in MODEL_ROUTES:
            raise ProviderToolDisallowed("route")
        if headers is not None:
            beta = headers.get_all("anthropic-beta", [])
            if beta:
                names = [name.strip() for name in beta[0].split(",")]
                if (self.product_id not in CLAUDE_CLIENTS or len(beta) != 1
                        or len(names) != len(set(names)) or not set(names) <= CLAUDE_BETAS):
                    raise ProviderToolDisallowed("beta_header")
            version = headers.get_all("anthropic-version", [])
            if version not in ([], ["2023-06-01"]) and not (
                self.product_id == "opensre" and version == ["2026-10-21"]
            ):
                raise ProviderToolDisallowed("version_header")
        return MODEL_ROUTES[path]

    def prepare(self, payload):
        fields_allowed = MESSAGE_FIELDS
        if self.product_id in CLAUDE_CLIENTS:
            fields_allowed = MESSAGE_FIELDS | {"metadata", "context_management"}
        if not fields(payload, fields_allowed):
            raise ProviderToolDisallowed("request_fields")
        if "metadata" in payload:
            metadata = payload["metadata"]
            if (not fields(metadata, {"user_id"}) or not isinstance(metadata.get("user_id"), str)
                    or not 0 < len(metadata["user_id"]) <= 1024):
                raise ProviderToolDisallowed("request_options")
        if "context_management" in payload and payload["context_management"] != CLAUDE_CONTEXT:
            raise ProviderToolDisallowed("request_options")
        clean = {key: value for key, value in payload.items() if key in MESSAGE_FIELDS}
        if (self.product_id == "opensre" and type(clean.get("max_tokens")) is int
                and clean["max_tokens"] == 25_000):
            # The pinned SDK hardcodes this value. Budget for multiple tool turns
            # within the shared cumulative output allowance.
            clean["max_tokens"] = OPENSRE_REQUEST_OUTPUT
        tools = clean.get("tools", [])
        if not isinstance(tools, list):
            raise ProviderToolDisallowed("tool_declaration")
        declarations = {}
        deferred = set()
        for tool in tools:
            loads_on_search = (
                self.product_id == "opensre" and isinstance(tool, dict) and tool.get("defer_loading") is True
            )
            tool = self._declaration(tool)
            name = tool["name"]
            if name in declarations:
                raise ProviderToolDisallowed("tool_declaration")
            declarations[name] = tool
            if loads_on_search and name in self.tool_names:
                deferred.add(name)
        system = payload.get("system", "")
        if not isinstance(system, str) and not (isinstance(system, list) and all(map(text_block, system))):
            raise ProviderToolDisallowed("system_content")
        self._options(clean)
        clean["messages"], revealed = self._messages(payload.get("messages"), deferred)
        names = (self.tool_names & declarations.keys()) - (deferred - revealed)
        if "tools" in clean:
            clean["tools"] = [tool for name, tool in declarations.items() if name in names]
        if "tool_choice" in clean:
            self._choice(clean["tool_choice"], names)
        return clean

    def _messages(self, messages, deferred):
        if not isinstance(messages, list) or not messages:
            raise ProviderToolDisallowed("message_shape")
        search_calls = set()
        revealed = set()
        cleaned = []
        for message in messages:
            if not fields(message, {"role", "content"}) or message.get("role") not in ("user", "assistant"):
                raise ProviderToolDisallowed("message_shape")
            role = message["role"]
            content = message.get("content")
            if isinstance(content, str):
                cleaned.append(message)
                continue
            if not isinstance(content, list):
                raise ProviderToolDisallowed("message_content")
            blocks = []
            for block in content:
                if role == "user" and search_calls and isinstance(block, dict) and block.get("type") == "tool_result":
                    block = self._reveal(block, search_calls, deferred, revealed)
                self._block(block, role)
                if (deferred and block["type"] == "tool_use" and block["name"] == "tool_search"):
                    search_calls.add(block["id"])
                blocks.append(block)
            cleaned.append({"role": role, "content": blocks})
        return cleaned, revealed

    @staticmethod
    def _reveal(block, search_calls, deferred, revealed):
        """Load searched local schemas without forwarding provider feature flags."""
        call = block.get("tool_use_id")
        content = block.get("content")
        if (not isinstance(call, str) or call not in search_calls or block.get("is_error", False)
                or not isinstance(content, list)):
            return block
        search_calls.remove(call)
        text = []
        for item in content:
            if text_block(item):
                text.append(item)
                continue
            if (not fields(item, {"type", "tool_name"}) or item.get("type") != "tool_reference"
                    or not isinstance(item.get("tool_name"), str) or item["tool_name"] not in deferred
                    or item["tool_name"] in revealed):
                raise ProviderToolDisallowed("tool_history")
            revealed.add(item["tool_name"])
        if len(text) != len(content):
            if not text:
                raise ProviderToolDisallowed("tool_history")
            return block | {"content": text}
        return block

    def _declaration(self, tool):
        if self.product_id == "opensre" and isinstance(tool, dict) and "defer_loading" in tool:
            if tool["defer_loading"] is not True:
                raise ProviderToolDisallowed("tool_declaration")
            tool = {key: value for key, value in tool.items() if key != "defer_loading"}
        if not fields(tool, CLIENT_TOOL_FIELDS) or tool.get("type", "custom") != "custom":
            raise ProviderToolDisallowed("tool_declaration")
        name = tool.get("name")
        schema = tool.get("input_schema")
        if (self.product_id == "nuphos-claude" and name in ("Bash", "Skill") and isinstance(schema, dict)
                and schema.get("$schema") == "https://json-schema.org/draft/2020-12/schema"):
            schema = {key: value for key, value in schema.items() if key != "$schema"}
            tool = tool | {"input_schema": schema}
        known = self.tool_names | OPENSRE_BUILTINS if self.product_id == "opensre" else self.tool_names
        if (not isinstance(name, str) or name not in known
                or not local_schema(schema) or schema.get("type") != "object"):
            raise ProviderToolDisallowed("tool_declaration")
        if ("cache_control" in tool and not cache_control(tool["cache_control"])
                or "strict" in tool and type(tool["strict"]) is not bool
                or "description" in tool and not isinstance(tool["description"], str)):
            raise ProviderToolDisallowed("tool_declaration")
        return tool

    @staticmethod
    def _choice(choice, names):
        if not fields(choice, {"type", "name", "disable_parallel_tool_use"}):
            raise ProviderToolDisallowed("tool_choice")
        kind = choice.get("type")
        name = choice.get("name")
        if (kind not in ("auto", "any", "none", "tool")
                or kind == "tool" and (not isinstance(name, str) or name not in names)
                or kind != "tool" and "name" in choice
                or "disable_parallel_tool_use" in choice
                and (kind == "none" or type(choice["disable_parallel_tool_use"]) is not bool)):
            raise ProviderToolDisallowed("tool_choice")

    @staticmethod
    def _options(payload):
        for name in ("temperature", "top_p"):
            value = payload.get(name, 0)
            if type(value) not in (float, int) or not 0 <= value <= 1:
                raise ProviderToolDisallowed("request_options")
        top_k = payload.get("top_k", 0)
        stops = payload.get("stop_sequences", [])
        if (type(top_k) is not int or top_k < 0 or not isinstance(stops, list)
                or any(not isinstance(stop, str) for stop in stops)):
            raise ProviderToolDisallowed("request_options")
        if "cache_control" in payload and not cache_control(payload["cache_control"]):
            raise ProviderToolDisallowed("request_options")
        if "thinking" in payload:
            thinking = payload["thinking"]
            if (not fields(thinking, {"type", "budget_tokens", "display"})
                    or thinking.get("type") not in ("enabled", "disabled", "adaptive")
                    or "display" in thinking and thinking["display"] not in ("summarized", "omitted")):
                raise ProviderToolDisallowed("request_options")
            if thinking["type"] == "enabled":
                budget = thinking.get("budget_tokens")
                limit = payload.get("max_tokens", MAX_OUTPUT_TOKENS)
                if (type(budget) is not int or type(limit) is not int
                        or not 1024 <= budget < min(limit, MAX_OUTPUT_TOKENS)):
                    raise ProviderToolDisallowed("request_options")
            elif "budget_tokens" in thinking:
                raise ProviderToolDisallowed("request_options")
        if "output_config" in payload:
            config = payload["output_config"]
            if (not fields(config, {"effort", "format"})
                    or config.get("effort") not in (None, "low", "medium", "high", "xhigh", "max")):
                raise ProviderToolDisallowed("request_options")
            if "format" in config and config["format"] is not None:
                output_format = config["format"]
                if (not fields(output_format, {"type", "schema"}) or output_format.get("type") != "json_schema"
                        or not local_schema(output_format.get("schema"))):
                    raise ProviderToolDisallowed("request_options")

    def _block(self, block, role):
        kind = block.get("type") if isinstance(block, dict) else None
        if not isinstance(kind, str) or kind not in BLOCK_FIELDS or not fields(block, BLOCK_FIELDS[kind]):
            raise ProviderToolDisallowed("message_content")
        if "cache_control" in block and not cache_control(block["cache_control"]):
            raise ProviderToolDisallowed("message_content")
        if kind == "text" and not text_block(block):
            raise ProviderToolDisallowed("message_content")
        if kind == "tool_use":
            name = block.get("name")
            if (role != "assistant" or not isinstance(name, str) or name not in self.tool_names
                    or not isinstance(block.get("id"), str) or not isinstance(block.get("input"), dict)):
                raise ProviderToolDisallowed("tool_history")
        if kind == "tool_result":
            content = block.get("content", "")
            if (role != "user" or not isinstance(block.get("tool_use_id"), str)
                    or type(block.get("is_error", False)) is not bool
                    or not isinstance(content, str)
                    and not (isinstance(content, list) and all(map(text_block, content)))):
                raise ProviderToolDisallowed("tool_history")
        if kind == "thinking" and (role != "assistant" or not isinstance(block.get("thinking"), str)
                                   or not isinstance(block.get("signature"), str)):
            raise ProviderToolDisallowed("message_content")
        if kind == "redacted_thinking" and (role != "assistant" or not isinstance(block.get("data"), str)):
            raise ProviderToolDisallowed("message_content")
