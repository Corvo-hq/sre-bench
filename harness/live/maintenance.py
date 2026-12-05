"""Migrate one idle K656 lane while holding the shared benchmark Lease."""
import argparse
import json
from pathlib import Path
from uuid import uuid4

from harness.lanes import KubeLifecycle
from harness.storage import Journal
from injector.control import KubeConfigMaps, Lane

from . import cart_cache, deploy, postgres_lock, proxy
from .coordination import lease_for, local_locks, release_after_cleanup, released_after_cleanup, writer
from .observer import require_pg_hba_ready
from .reset import TOPIC, retire_topic
from .variant_rollout import BASE_IMAGES, matches, state

LEGACY_CONTROL = "sre-bench-fault-control"


def migrate(lane, client, lifecycle, plan):
    old = deploy.command(client, lane, ["get", "configmap", LEGACY_CONTROL, "--ignore-not-found", "-o", "name"])
    if old and json.loads(client._get(lane, LEGACY_CONTROL)["data"]["profile.json"]) is not None:
        raise RuntimeError("Restore the legacy profile before migration")
    if lifecycle.active_generation(lane) is not None:
        raise RuntimeError("Close the prior lifecycle generation before migration")
    for workload, digest in BASE_IMAGES.items():
        if state(client, lane, workload)[1] != digest:
            raise RuntimeError("Migration requires all pinned baseline digests")

    deploy.install(client, lane, plan["api_networks"], observer=True)
    if client.read(lane)[1] is not None:
        raise RuntimeError("The runtime profile must be empty")
    postgres_lock.remove_legacy(client, lane)
    for topic in plan["topics"]:
        retire_topic(client, lane, topic)
    cart_cache.install(client, lane)
    for route in proxy.ROUTES.values():
        image = None if route.script else plan["payment_image"]
        proxy.install(client, lane, route, image)
        deploy.wait_ready(client, lane, route.proxy)
        proxy.switch(client, lane, route, route.proxy_selector, from_legacy=True)
        if proxy.service(client, lane, route)["spec"]["selector"] != route.proxy_selector:
            raise RuntimeError("Migration did not finish switching the dependency")
    for kind, name in (("deployment", f"{proxy.LEGACY_PAYMENT}-proxy"),
                       ("service", f"{proxy.LEGACY_PAYMENT}-proxy"),
                       ("service", f"{proxy.LEGACY_PAYMENT}-origin"),
                       ("deployment", "sre-bench-cart-version-a"),
                       ("deployment", "sre-bench-cart-version-b"),
                       ("service", "sre-bench-cart-version-a"),
                       ("service", "sre-bench-cart-version-b"),
                       ("configmap", LEGACY_CONTROL)):
        remove_legacy_object(client, lane, kind, name)
    for workload in ("sre-bench-lifecycle", "sre-bench-publisher", *BASE_IMAGES):
        deploy.wait_ready(client, lane, workload)
    require_pg_hba_ready(client, lane)
    if client.read(lane)[1] is not None or lifecycle.active_generation(lane) is not None:
        raise RuntimeError("Migration left a profile or lifecycle generation active")


def remove_legacy_object(client, lane, kind, name):
    current = deploy.command(client, lane, ["get", kind, name, "--ignore-not-found", "-o", "json"])
    if current:
        labels = json.loads(current)["metadata"]["labels"]
        if any(labels.get(key) != value for key, value in deploy.labels(lane).items()):
            raise PermissionError(f"Unexpected legacy {kind} ownership")
        deploy.command(client, lane, ["delete", kind, name, "--wait=true"])


def maintenance(args):
    journal = Journal(args.journal.resolve())
    lease = lease_for(args)
    lane = args.lane
    run = args.resume or uuid4().hex
    if args.resume:
        if not args.previous_writer_stopped:
            raise ValueError("Confirm the previous maintenance process and children stopped")
        saved = next((row["payload"] for row in journal.events(run) if row["kind"] == "lane_migration_plan"), None)
        if saved is None or saved["lane"] != lane.name:
            raise ValueError("The maintenance run does not match this lane")
        if released_after_cleanup(lease, journal, run):
            return
        plan = saved["plan"]
    else:
        if not args.api_address or not args.payment_image or not matches(args.payment_image, "payment-hop"):
            raise ValueError("Provide the private API network and pinned runtime/c4 digest")
        if any(TOPIC.fullmatch(topic) is None for topic in args.retire_topic):
            raise ValueError("Supply exact names of disconnected K656 topics")
        plan = {"api_networks": [str(net) for net in args.api_address], "payment_image": args.payment_image,
                "topics": args.retire_topic}
        journal.append(run, "lane_migration_plan", lane=lane.name, plan=plan)

    client = KubeConfigMaps(args.kubeconfig, args.context, writable=True)
    lifecycle = KubeLifecycle(args.kubeconfig, args.context, writable=True)
    with writer(lease, journal, run, "formal", recovery=bool(args.resume)) as fence:
        with local_locks(fence, journal.path.parent / f"k656-queue-{lane.name}.lock",
                         journal.path.parent / f"{lane.name}.lock"):
            with journal.transaction() as db:
                if db.execute("SELECT 1 FROM leases WHERE lane=?", (lane.name,)).fetchone():
                    raise RuntimeError("Local journal still contains a live or unclean run")
            print(f"Lane migration run {run}", flush=True)
            migrate(lane, client, lifecycle, plan)
            journal.append(run, "lane_migration_verified", lane=lane.name)
            release_after_cleanup(fence, journal, run, lane=lane.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("lane", type=Lane)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("--lease-uid", required=True)
    parser.add_argument("--api-address", type=deploy.ip_network, action="append")
    parser.add_argument("--payment-image")
    parser.add_argument("--retire-topic", action="append", default=[])
    parser.add_argument("--resume")
    parser.add_argument("--previous-writer-stopped", action="store_true")
    maintenance(parser.parse_args())


if __name__ == "__main__":
    main()
