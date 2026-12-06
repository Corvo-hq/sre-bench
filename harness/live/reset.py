"""Prepare a fresh generation of real lane state without clearing prior runs."""
import json
import re
import subprocess
import time

from .deploy import command, wait_ready
from .postgres_lock import psql
from .receipts import read_receipts
from .variant_rollout import READER

GENERATION = re.compile(r"[0-9a-f]{32}")
TOPIC = re.compile(r"k656-pilot-(?:b-|k30-)?[0-9a-f]{32}")
KAFKA_TOPIC = "KAFKA_TOPIC"
KAFKA_CLI_TIMEOUT = 60
WORKLOADS = ("accounting", "checkout")


def kafka_admin(client, lane, script, *args):
    # The administration JVM shares the broker's cgroup. Give it its own heap
    # and leave broker instrumentation on the broker process only.
    return command(client, lane, ["exec", "deploy/kafka", "--", "env", "-u", "KAFKA_OPTS",
                                  "KAFKA_HEAP_OPTS=-Xms32m -Xmx96m",
                                  "KAFKA_JVM_PERFORMANCE_OPTS=-XX:+UseSerialGC -XX:ActiveProcessorCount=2",
                                  f"/opt/kafka/bin/{script}", "--bootstrap-server", "kafka:9092", *args],
                   timeout=KAFKA_CLI_TIMEOUT)


def create_topic(client, lane, topic, partition_count):
    args = ("--create", "--if-not-exists", "--topic", topic, "--partitions", str(partition_count),
            "--replication-factor", "1", "--config", "retention.ms=7200000")
    # An exec can time out after the broker has created this generation's topic.
    try:
        kafka_admin(client, lane, "kafka-topics.sh", *args)
    except subprocess.TimeoutExpired:
        try:
            kafka_admin(client, lane, "kafka-topics.sh", *args)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError("Kafka topic creation timed out after two attempts") from error


def topic_offsets(client, lane, topic):
    args = ("--topic", topic, "--time", "latest")
    try:
        return kafka_admin(client, lane, "kafka-get-offsets.sh", *args)
    except subprocess.TimeoutExpired:
        try:
            return kafka_admin(client, lane, "kafka-get-offsets.sh", *args)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError("Kafka offset read timed out after two attempts") from error


def topic_env(client, lane, workload):
    path = ('jsonpath={.metadata.labels.sre-bench}{"|"}{.metadata.labels.sre-bench-card}{"|"}'
            '{.metadata.labels.sre-bench-lane}{"|"}{.metadata.resourceVersion}{"|"}'
            '{.spec.template.spec.containers[*].name}{"|"}'
            '{.spec.template.spec.containers[0].env[*].name}{"|"}'
            '{.spec.template.spec.containers[0].env[?(@.name=="KAFKA_TOPIC")].value}')
    owned, card, name, rv, containers, env, topic = command(
        client, lane, ["get", "deployment", workload, "-o", path]).split("|")
    if (owned, card, name) != ("true", "k656", lane.name) or containers.split() not in (
        [workload], [workload, READER],
    ):
        raise PermissionError("Unexpected topic consumer or producer")
    names = env.split()
    if not names or names.count(KAFKA_TOPIC) > 1 or (
        KAFKA_TOPIC in names and topic != "orders" and not TOPIC.fullmatch(topic)
    ):
        raise RuntimeError("A K656 topic rollout requires a known literal topic")
    return rv, names.index(KAFKA_TOPIC) if KAFKA_TOPIC in names else None, topic or None


def set_topic(client, lane, workload, before, after):
    version, index, current = topic_env(client, lane, workload)
    if current == after:
        return
    if current != before:
        raise RuntimeError("Another writer changed the Kafka topic")
    path = "/spec/template/spec/containers/0/env"
    patch = [{"op": "test", "path": "/metadata/resourceVersion", "value": version}]
    if index is None:
        patch.append({"op": "add", "path": f"{path}/-", "value": {"name": KAFKA_TOPIC, "value": after}})
    elif after:
        patch.append({"op": "replace", "path": f"{path}/{index}/value", "value": after})
    else:
        patch.append({"op": "remove", "path": f"{path}/{index}"})
    command(client, lane, ["patch", "deployment", workload, "--type=json", "-p", json.dumps(patch), "-o", "name"])


def require_generation(client, lane, topic):
    for workload in WORKLOADS:
        if topic_env(client, lane, workload)[2] != topic:
            raise RuntimeError(f"{workload} no longer uses the active pilot Kafka topic")


def prepare(client, lane, run_id, workspaces, before_rollout, *, quota_fixture=False):
    if GENERATION.fullmatch(run_id) is None or client.read(lane)[1] is not None:
        raise RuntimeError("A fresh K656 generation requires an idle lane")
    workspace = workspaces / lane.name / run_id
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    if workspace.is_symlink() or any(workspace.iterdir()):
        raise RuntimeError("The generation workspace must be private and empty")
    partition_count = 2 if quota_fixture else 1
    topic = f"k656-pilot-b-{run_id}" if quota_fixture else f"k656-pilot-{run_id}"
    before = {name: topic_env(client, lane, name)[2] for name in WORKLOADS}
    if len(set(before.values())) != 1 or any(value not in (None, "orders") for value in before.values()):
        raise RuntimeError("Producer and consumer must share the baseline topic")
    recorded = psql(client, lane, "SELECT count(*) FROM accounting.shipping "
                    f"WHERE street_address IN ('1 K656 Pilot Way {run_id}', '2 K656 Pilot Way {run_id}');")
    cart = command(client, lane, ["exec", "deploy/valkey-cart", "--", "valkey-cli", "--scan", "--pattern",
                                  f"k656-harness-{run_id}-*"])
    if recorded != "0" or cart.strip():
        raise RuntimeError("The synthetic SQL or Valkey generation already exists")
    if read_receipts(client, lane, generation=run_id):
        raise RuntimeError("The synthetic payment generation already exists")
    wait_ready(client, lane, "kafka")
    before_rollout(topic, before)
    create_topic(client, lane, topic, partition_count)
    offsets = topic_offsets(client, lane, topic)
    if set(offsets.splitlines()) != {f"{topic}:{partition}:0" for partition in range(partition_count)}:
        raise RuntimeError("The generation Kafka partition is not empty")
    try:
        for name in WORKLOADS:
            set_topic(client, lane, name, before[name], topic)
        for name in WORKLOADS:
            wait_ready(client, lane, name)
    except BaseException:
        restore(client, lane, topic, before)
        raise
    return topic, before, ["database", "kafka", "payment_namespace", "valkey", "workspace"]


def restore(client, lane, topic, previous):
    if not TOPIC.fullmatch(topic) or set(previous) != set(WORKLOADS) or any(
        value not in (None, "orders") for value in previous.values()
    ):
        raise ValueError("Unexpected generation rollback plan")
    for name in reversed(WORKLOADS):
        set_topic(client, lane, name, topic, previous[name])
    for name in WORKLOADS:
        wait_ready(client, lane, name)


def retire_topic(client, lane, topic):
    if not TOPIC.fullmatch(topic) or any(topic_env(client, lane, name)[2] == topic for name in WORKLOADS):
        raise RuntimeError("Only disconnected K656 test topics can be deleted")
    kafka_admin(client, lane, "kafka-topics.sh", "--delete", "--if-exists", "--topic", topic)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        existing = kafka_admin(client, lane, "kafka-topics.sh", "--list")
        if topic not in existing.splitlines():
            return
        time.sleep(2)
    raise TimeoutError("Kafka topic still exists after deletion")
