#!/usr/bin/env bash
set -euo pipefail
umask 077
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"
pki="$cache/k656-pki"
mkdir -m 700 -p "$pki"
existing=$(lookup secrets describe "$ca_secret")
if [[ -n $existing ]]; then
    owned <<<"$existing"
    version=$(gc secrets versions list "$ca_secret" --filter='state:ENABLED' --sort-by='~createTime' --limit=1 --format='value(name)')
else
    version=
fi

check_pair() {
    local private_public certificate_public
    private_public=$(openssl pkey -in "$1" -pubout)
    certificate_public=$(openssl x509 -in "$2" -noout -pubkey)
    [[ $private_public == "$certificate_public" ]]
}
case "${1:-}" in
    backup)
        check_pair "$pki/ca.key" "$pki/ca.pem"
        if [[ -z $existing ]]; then
            gc secrets create "$ca_secret" --replication-policy=automatic --labels="$labels" --format=none
        fi
        if [[ -z $version ]]; then
            cat "$pki/ca.key" "$pki/ca.pem" | gc secrets versions add "$ca_secret" --data-file=- --format=none
        else
            # Compare the public certificate so a stale local trust root cannot replace the backup.
            remote=$(gc secrets versions access "${version##*/}" --secret="$ca_secret" | openssl x509 -noout -fingerprint -sha256)
            local_cert=$(openssl x509 -in "$pki/ca.pem" -noout -fingerprint -sha256)
            [[ $remote == "$local_cert" ]]
        fi
        ;;
    restore)
        : "${version:?No enabled K656 CA backup}"
        tmp=$(mktemp -d "$pki/restore.XXXXXX")
        trap 'rm -rf "$tmp"' EXIT
        gc secrets versions access "${version##*/}" --secret="$ca_secret" --out-file="$tmp/ca.bundle"
        openssl pkey -in "$tmp/ca.bundle" -out "$tmp/ca.key"
        openssl x509 -in "$tmp/ca.bundle" -out "$tmp/ca.pem"
        check_pair "$tmp/ca.key" "$tmp/ca.pem"
        if [[ -e $pki/ca.pem ]]; then
            cmp -s <(openssl x509 -in "$pki/ca.pem" -outform DER) <(openssl x509 -in "$tmp/ca.pem" -outform DER)
        fi
        install -m 600 "$tmp/ca.key" "$pki/ca.key"
        install -m 600 "$tmp/ca.pem" "$pki/ca.pem"
        ;;
    *) printf 'Usage: %s backup|restore\n' "$0" >&2; exit 2 ;;
esac
