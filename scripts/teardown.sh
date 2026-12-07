#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/gcp.env.sh
source scripts/project-effects.sh

if [[ ${1:-} != --confirm-k656 || ( ${2:-} != '' && ${2:-} != --delete-registry ) || $# -gt 2 ]]; then
    printf 'Usage: %s --confirm-k656 [--delete-registry]\n' "$0" >&2
    exit 2
fi

delete_gateway() {
    local namespace=$1 gateway
    gateway=$(kubectl --context="$SRE_BENCH_CONTEXT" -n "$namespace" \
        get gateway sre-bench --ignore-not-found -o json)
    if [[ -n $gateway ]]; then
        jq '{labels: .metadata.labels}' <<<"$gateway" | owned
        kubectl --context="$SRE_BENCH_CONTEXT" -n "$namespace" \
            delete gateway sre-bench --ignore-not-found --timeout=15m
    fi
}

wait_for_gateways() {
    local rules
    for ((attempt = 0; attempt < 60; attempt++)); do
        rules=$(gc compute forwarding-rules list --regions="$region" --format='json(name,network)')
        if jq -e --arg network "/networks/$network" '
            all(.[]; (((.network // "") | endswith($network)) and (.name | startswith("gkegw"))) | not)' \
            <<<"$rules" >/dev/null; then
            return 0
        fi
        sleep 10
    done
    printf 'K656 Gateway forwarding rules still exist. Keep the controller online and retry.\n' >&2
    return 1
}

remove_project_binding() {
    local account=$1 role=$2 existing policy
    existing=$(lookup iam service-accounts describe "$account")
    [[ -z $existing ]] || marked <<<"$existing"
    policy=$(gc projects get-iam-policy "$project" --format=json)
    if jq -e --arg role "$role" --arg member "serviceAccount:$account" '
        any(.bindings[]; .role == $role and .condition == null and (.members | index($member)))' \
        <<<"$policy" >/dev/null; then
        [[ -n $existing ]] || { printf 'Cannot verify ownership of %s\n' "$account" >&2; return 1; }
        gc projects remove-iam-policy-binding "$project" --role="$role" \
            --member="serviceAccount:$account" --condition=None --format=none
    fi
}

cluster_info=$(lookup container clusters describe "$cluster" --zone="$zone")
state_info=$(lookup storage buckets describe "gs://$state_bucket")
state=
if [[ -n $state_info ]]; then
    owned <<<"$state_info"
    public_prefix="gs://$state_bucket/k656/public"
    public_lock=$(lookup storage objects describe "$public_prefix/default.tflock" --raw)
    if [[ -n $public_lock ]]; then
        printf 'The K656 public Terraform state is locked. Finish that operation before teardown.\n' >&2
        exit 1
    fi
    public_state="$public_prefix/default.tfstate"
    public_state_info=$(lookup storage objects describe "$public_state" --raw)
    if [[ -n $public_state_info ]] &&
        ! gc storage cat "$public_state" | jq -e '.version == 4 and .resources == []' >/dev/null; then
        printf 'Recover the K656 public entrance first. See docs/public-access.md (回收).\n' >&2
        exit 1
    fi
    state=$(lookup storage objects describe "gs://$state_bucket/pilot/default.tfstate" --raw)
    if [[ -n $state ]]; then
        scripts/terraform.sh init -reconfigure
        state=$(scripts/terraform.sh state list)
    fi
fi

if [[ -n $cluster_info ]]; then
    owned <<<"$cluster_info"
    umask 077
    gc container clusters get-credentials "$cluster" --zone="$zone" --dns-endpoint
    public_namespace=$(kubectl --context="$SRE_BENCH_CONTEXT" get namespace sre-bench-public --ignore-not-found -o name)
    if [[ -n $public_namespace ]]; then
        printf 'The K656 public namespace still exists. Reconcile public Terraform before teardown.\n' >&2
        exit 1
    fi
    for lane in lane-01 lane-02; do
        lease=$(kubectl --context="$SRE_BENCH_CONTEXT" -n "sre-bench-$lane" \
            get lease sre-bench-run-lock --ignore-not-found -o json)
        if [[ -n $lease ]]; then
            jq '{labels: .metadata.labels}' <<<"$lease" | owned
            if ! jq -e --arg lane "$lane" '
                .metadata.labels["sre-bench-lane"] == $lane and ((.spec.holderIdentity // "") == "")
            ' <<<"$lease" >/dev/null; then
                printf 'The K656 run lock for %s is occupied or has unexpected ownership. Finish recovery before teardown.\n' "$lane" >&2
                exit 1
            fi
        fi
    done
    gateway_crd=$(kubectl --context="$SRE_BENCH_CONTEXT" get crd gateways.gateway.networking.k8s.io --ignore-not-found -o name)
    if [[ -n $gateway_crd ]]; then
        if [[ $state != *kubernetes_manifest.gateway* ]]; then
            found=$(kubectl --context="$SRE_BENCH_CONTEXT" -n sre-bench-https get gateway sre-bench --ignore-not-found -o name)
            [[ -z $found ]] || { printf 'Restore the K656 Terraform state before deleting the HTTPS Gateway.\n' >&2; exit 1; }
        fi
        delete_gateway sre-bench-https
        delete_gateway sre-bench-edge
    fi
elif [[ $state == *kubernetes_* ]]; then
    printf 'K656 Terraform state still requires the GKE Kubernetes API. Recover the control plane or reconcile state before retrying.\n' >&2
    exit 1
fi
wait_for_gateways

remove_legacy_builder
remove_project_binding "$prefix-build@$project.iam.gserviceaccount.com" roles/logging.logWriter
remove_project_binding "$prefix-submit@$project.iam.gserviceaccount.com" "projects/$project/roles/sreBenchK656Submit"
registry_info=$(lookup artifacts repositories describe "$registry" --location="$region")
if [[ -n $registry_info ]]; then
    owned <<<"$registry_info"
    policy=$(gc artifacts repositories get-iam-policy "$registry" --location="$region" --format=json)
    for entry in "$prefix-build@$project.iam.gserviceaccount.com:roles/artifactregistry.writer" \
                 "$node_account:roles/artifactregistry.reader"; do
        account=${entry%%:*}
        role=${entry#*:}
        if jq -e --arg member "serviceAccount:$account" --arg role "$role" '
            any(.bindings[]?; .role == $role and .condition == null and (.members | index($member)))' <<<"$policy" >/dev/null; then
            gc artifacts repositories remove-iam-policy-binding "$registry" --location="$region" \
                --member="serviceAccount:$account" --role="$role" --format=none
        fi
    done
fi
if [[ -n $state ]]; then
    scripts/terraform.sh destroy -input=false -auto-approve
fi
if [[ -n $cluster_info ]]; then
    # Preserve the maintenance policy while Gateway and Terraform cleanup run.
    # Deleting the owned cluster also removes its node pools and exclusions.
    printf 'Delete K656 GKE, its node pools, maintenance window, and pilot and official exclusions.\n'
    gc container clusters delete "$cluster" --zone="$zone"
fi

disks=$(gc compute disks list --filter="zone:($zone) AND labels.sre-bench=true AND labels.sre-bench-card=k656" \
    --format=json)
leftovers=$(jq -r '.[] | select(.name | startswith("pvc-")) | .name' <<<"$disks")
while IFS= read -r disk; do
    [[ -n $disk ]] || continue
    existing=$(lookup compute disks describe "$disk" --zone="$zone")
    [[ -n $existing ]] || continue
    owned <<<"$existing"
    jq -e '(.users // []) | length == 0' <<<"$existing" >/dev/null
    gc compute disks delete "$disk" --zone="$zone"
done <<<"$leftovers"

if [[ -n $registry_info && ${2:-} == --delete-registry ]]; then
    gc artifacts repositories delete "$registry" --location="$region"
fi
remove_project_binding "$node_account" roles/container.defaultNodeServiceAccount
for account in "$node_account" "$prefix-build@$project.iam.gserviceaccount.com" "$prefix-submit@$project.iam.gserviceaccount.com"; do
    existing=$(lookup iam service-accounts describe "$account")
    if [[ -n $existing ]]; then
        marked <<<"$existing"
        gc iam service-accounts delete "$account"
    fi
done
for role in sreBenchK656Submit sreBenchK656SourceGet; do
    existing=$(lookup iam roles describe "$role" --project="$project")
    if [[ -n $existing ]]; then
        marked <<<"$existing"
        if ! jq -e '.deleted == true' <<<"$existing" >/dev/null; then
            gc iam roles delete "$role" --project="$project"
        fi
    fi
done

existing=$(lookup compute routers describe "$router" --region="$region")
if [[ -n $existing ]]; then
    marked <<<"$existing"
    jq -e --arg nat "$nat" --arg subnet "/subnetworks/$subnet" '
        all(.nats[]?; .name == $nat and .sourceSubnetworkIpRangesToNat == "LIST_OF_SUBNETWORKS"
            and (.subnetworks | length == 1) and (.subnetworks[0].name | endswith($subnet)))' \
        <<<"$existing" >/dev/null
    if jq -e '(.nats // []) | length > 0' <<<"$existing" >/dev/null; then
        gc compute routers nats delete "$nat" --router="$router" --region="$region"
    fi
    gc compute routers delete "$router" --region="$region"
fi
for name in "$proxy_subnet" "$subnet"; do
    existing=$(lookup compute networks subnets describe "$name" --region="$region")
    if [[ -n $existing ]]; then
        marked <<<"$existing"
        gc compute networks subnets delete "$name" --region="$region"
    fi
done
existing=$(lookup compute networks describe "$network")
if [[ -n $existing ]]; then
    marked <<<"$existing"
    rules=$(gc compute firewall-rules list --filter="network:$network" --format='json(name,network)')
    leftovers=$(jq -r --arg project "$project" --arg network "$network" --arg cluster "$cluster" '
        .[] | select((.network // "") | endswith("/projects/\($project)/global/networks/\($network)"))
        | .name | select(startswith("gke-\($cluster)-") or
            (startswith("gkegw1-") and contains("-\($network)-")))
    ' <<<"$rules")
    while IFS= read -r name; do
        [[ -z $name ]] || gc compute firewall-rules delete "$name" --format=none
    done <<<"$leftovers"
    gc compute networks delete "$network"
fi

printf 'Retained the K656 budget, Pub/Sub, versioned state and CA backup. See docs/decisions.md for the closeout deadline.\n'
