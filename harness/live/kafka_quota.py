"""Apply a bounded producer client quota on the isolated lane broker."""
import re
import subprocess

from .deploy import command
from .reset import GENERATION, KAFKA_CLI_TIMEOUT

CLIENT_QUOTA = re.compile(r"(?:\bproducer_byte_rate)=(\d+)")
HEALTHY_BYTES_PER_SECOND = 4096
CONDITIONS = {"partition-a": "a", "partition-b": "b"}


class KafkaQuotaFault:
    def __init__(self, client):
        self.client = client

    def _settings(self, lane, run_id):
        path = ('jsonpath={.metadata.labels.sre-bench}{"|"}{.metadata.labels.sre-bench-card}{"|"}'
                '{.metadata.labels.sre-bench-lane}')
        if command(self.client, lane, ["get", "deployment", "kafka", "-o", path]) != f"true|k656|{lane.name}":
            raise PermissionError("Kafka is outside the owned lane")
        _, profile = self.client.read(lane)
        if not GENERATION.fullmatch(run_id) or not profile or profile.get("run_id") != run_id or (
            profile.get("profile") != "kafka-producer-cap" or profile.get("condition") not in CONDITIONS
            or profile.get("intensity") not in {20, 40, 60}
        ):
            raise ValueError("Unexpected synthetic producer quota profile")
        name = f"k656-{run_id}-{CONDITIONS[profile['condition']]}"
        return name, HEALTHY_BYTES_PER_SECOND * profile["intensity"] // 100

    def _config(self, lane, name, *args):
        return command(self.client, lane, ["exec", "deploy/kafka", "--", "/opt/kafka/bin/kafka-configs.sh",
                       "--bootstrap-server", "kafka:9092", "--entity-type", "clients",
                       "--entity-name", name, *args], timeout=KAFKA_CLI_TIMEOUT)

    def _rate(self, lane, name):
        try:
            reply = self._config(lane, name, "--describe")
        except subprocess.TimeoutExpired:
            try:
                reply = self._config(lane, name, "--describe")
            except subprocess.TimeoutExpired as error:
                raise TimeoutError("Kafka producer quota read timed out after two attempts") from error
        match = CLIENT_QUOTA.search(reply)
        return int(match[1]) if match else None

    def inject(self, lane, run_id, intensity):
        name, target = self._settings(lane, run_id)
        actual = self._rate(lane, name)
        if actual is None:
            self._config(lane, name, "--alter", "--add-config", f"producer_byte_rate={target}")
        if self._rate(lane, name) != target:
            raise RuntimeError("Producer quota is owned by another writer")

    def restore(self, lane, run_id):
        name, target = self._settings(lane, run_id)
        actual = self._rate(lane, name)
        if actual is None:
            return
        if actual != target:
            raise RuntimeError("The producer quota changed outside this run")
        self._config(lane, name, "--alter", "--delete-config", "producer_byte_rate")
        if self._rate(lane, name) is not None:
            raise RuntimeError("Producer quota did not clear")
