#!/usr/bin/env bash
set -euo pipefail
umask 077
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/gcp.env.sh"
context="gke_${project}_${zone}_${cluster}"
pki="$cache/k656-pki"
obs_host=sre-bench-cpu.sre-bench-observability.svc
kube() { kubectl --context="$context" "$@"; }
apply_labelled() {
    kubectl label --local --filename=- --output=yaml \
        sre-bench=true sre-bench-card=k656 "$@" |
        kube apply --server-side --field-manager=k656-observer -f -
}

openssl req -new -newkey rsa:2048 -nodes -subj "/CN=$obs_host" \
    -keyout "$pki/observer.key" -out "$pki/observer.csr" 2>/dev/null
openssl x509 -req -in "$pki/observer.csr" -CA "$pki/ca.pem" -CAkey "$pki/ca.key" \
    -CAcreateserial -days 90 -sha256 -extfile /dev/stdin -out "$pki/observer.pem" 2>/dev/null <<EXT
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:$obs_host,DNS:$obs_host.cluster.local
EXT
kube -n sre-bench-observability create secret tls sre-bench-observer-tls \
    --cert="$pki/observer.pem" --key="$pki/observer.key" --dry-run=client -o yaml | apply_labelled

dsn_path=$(mktemp "$pki/observer-dsn.XXXXXX")
trap 'rm -f "$dsn_path"' EXIT
for lane in lane-01 lane-02; do
    namespace="sre-bench-$lane"
    password_path="$pki/$lane-observer-password"
    if [[ ! -s $password_path ]]; then
        openssl rand -hex 32 > "$password_path"
    fi
    # Feed the password on stdin to psql; neither Terraform state nor args contain it.
    {
        printf '\\set observer_password %s\n' "$(<"$password_path")"
        cat "$(dirname "${BASH_SOURCE[0]}")/observer.sql"
    } | kube -n "$namespace" exec -i deploy/astronomy-db -- \
        psql -Xq -v ON_ERROR_STOP=1 -U postgres -d astronomy_db >/dev/null
    printf 'postgresql://sre_bench_observer:%s@astronomy-db:5432/astronomy_db?connect_timeout=5\n' \
        "$(<"$password_path")" > "$dsn_path"
    kube -n "$namespace" create secret generic sre-bench-observer-db \
        --from-file=dsn="$dsn_path" --dry-run=client -o yaml | apply_labelled "sre-bench-lane=$lane"
done
