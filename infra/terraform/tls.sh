#!/usr/bin/env bash
set -euo pipefail
umask 077
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/gcp.env.sh"
context=$SRE_BENCH_CONTEXT
pki="$cache/k656-pki"
mkdir -m 700 -p "$pki"
kube() { kubectl --context="$context" "$@"; }
apply_labelled() {
    kubectl label --local --filename=- --output=yaml \
        sre-bench=true sre-bench-card=k656 | kube apply --server-side --field-manager=k656-tls -f -
}

if [[ ! -f $pki/ca.pem ]]; then
    for namespace in sre-bench-https sre-bench-lane-01 sre-bench-lane-02; do
        existing=$(kube -n "$namespace" get configmap sre-bench-gateway-ca --ignore-not-found -o name)
        if [[ -n $existing ]]; then
            printf 'K656 trust root is already deployed. Restore it with scripts/ca.sh restore before issuing certificates.\n' >&2
            exit 1
        fi
    done
    existing=$(lookup secrets describe "$ca_secret")
    if [[ -n $existing || -f $pki/ca.key ]]; then
        printf 'K656 CA recovery required. Run scripts/ca.sh restore before issuing certificates.\n' >&2
        exit 1
    fi
    openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 1095 \
        -subj '/CN=K656 private benchmark root' \
        -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
        -addext 'keyUsage=critical,keyCertSign,cRLSign' \
        -addext 'nameConstraints=critical,permitted;DNS:.sre-bench.test,permitted;DNS:.svc,permitted;DNS:.cluster.local' \
        -keyout "$pki/ca.key" -out "$pki/ca.pem" 2>/dev/null
fi
bash "$(dirname "${BASH_SOURCE[0]}")/../../scripts/ca.sh" backup
openssl req -new -newkey rsa:2048 -nodes -subj '/CN=lane-01.sre-bench.test' \
    -keyout "$pki/gateway.key" -out "$pki/gateway.csr" 2>/dev/null
openssl x509 -req -in "$pki/gateway.csr" -CA "$pki/ca.pem" -CAkey "$pki/ca.key" \
    -CAcreateserial -days 90 -sha256 -extfile /dev/stdin -out "$pki/gateway.pem" 2>/dev/null <<'EXT'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:lane-01.sre-bench.test,DNS:lane-02.sre-bench.test
EXT
openssl verify -CAfile "$pki/ca.pem" "$pki/gateway.pem" >/dev/null
kube -n sre-bench-https create secret tls sre-bench-lanes-tls \
    --cert="$pki/gateway.pem" --key="$pki/gateway.key" --dry-run=client -o yaml | apply_labelled
for namespace in sre-bench-https sre-bench-lane-01 sre-bench-lane-02; do
    kube -n "$namespace" create configmap sre-bench-gateway-ca \
        --from-file=ca.pem="$pki/ca.pem" --dry-run=client -o yaml | apply_labelled
done
