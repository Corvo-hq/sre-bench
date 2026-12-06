"""Normalized input and output for the four agent integrations."""
from dataclasses import asdict, dataclass, field
from typing import Protocol

ADAPTERS = {
    "opensre": ("OpenSRE headless CLI", ("cli",)),
    "nuphos-claude": ("Nuphos with Claude Code", ("acp",)),
    "signoz-agent": ("SigNoz MCP with reference agent", ("mcp",)),
    "holmesgpt": ("HolmesGPT", ("cli", "http")),
}


@dataclass(frozen=True)
class Trigger:
    id: str
    lane: str
    triggered_at: float
    symptoms: str
    slo: str | None
    source: str
    received_at: float | None = None


@dataclass(frozen=True)
class AgentRequest:
    run_id: str
    case_id: str
    track: str
    event: Trigger
    deadline: float
    gateway_url: str
    gateway_token: str = field(repr=False)
    evidence_url: str | None = None
    evidence_token: str | None = field(default=None, repr=False)
    broker_url: str | None = None
    broker_token: str | None = field(default=None, repr=False)

    @property
    def prompt(self) -> str:
        return (
            f"Investigate the reported symptoms: {self.event.symptoms}\n"
            "State whether there is an incident. Provide your top component, mechanism, "
            "evidence IDs, propagation edges, and a remediation proposal if supported."
        )


@dataclass(frozen=True)
class Answer:
    incident: bool
    component: str | None = None
    mechanism: str | None = None
    evidence_ids: tuple[str, ...] = ()
    propagation: tuple[tuple[str, str], ...] = ()
    remediation: str | None = None

    @classmethod
    def parse(cls, data: dict):
        allowed = {"incident", "component", "mechanism", "evidence_ids", "propagation", "remediation"}
        if set(data) - allowed or type(data.get("incident")) is not bool:
            raise ValueError("Invalid normalized answer")
        for field_name in ("component", "mechanism", "remediation"):
            value = data.get(field_name)
            if value is not None and (not isinstance(value, str) or len(value) > 4000):
                raise ValueError("Invalid answer text")
        citations = data.get("evidence_ids", [])
        edges = data.get("propagation", [])
        if not isinstance(citations, list) or len(citations) > 40 or any(
            not isinstance(citation, str) or len(citation) > 80 for citation in citations
        ):
            raise ValueError("Invalid evidence citations")
        if not isinstance(edges, list) or len(edges) > 40 or any(
            not isinstance(edge, list) or len(edge) != 2 or any(
                not isinstance(node, str) or len(node) > 128 for node in edge
            ) for edge in edges
        ):
            raise ValueError("Invalid propagation edges")
        return cls(data["incident"], data.get("component"), data.get("mechanism"), tuple(citations),
                   tuple(tuple(edge) for edge in edges), data.get("remediation"))

    def as_dict(self) -> dict:
        return asdict(self)


class Adapter(Protocol):
    id: str
    version: str

    def run(self, request: AgentRequest) -> Answer: ...
    def cancel(self, run_id: str) -> None: ...


class AdapterUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class StubAdapter:
    id: str
    version: str = "stub"

    def run(self, request: AgentRequest) -> Answer:
        raise AdapterUnavailable(f"{self.id} is awaiting its product integration")

    def cancel(self, run_id: str) -> None:
        return None


def make_stub(adapter_id: str) -> StubAdapter:
    if adapter_id not in ADAPTERS:
        raise ValueError("Unknown benchmark adapter")
    return StubAdapter(adapter_id)
