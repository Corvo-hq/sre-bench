#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/gcp.env.sh
mkdir -m 700 -p "$cache"
export TF_DATA_DIR="$cache/terraform-data"
GOOGLE_OAUTH_ACCESS_TOKEN=$(gc auth print-access-token)
export GOOGLE_OAUTH_ACCESS_TOKEN
tf() { "${SRE_BENCH_TERRAFORM:-terraform}" -chdir=infra/terraform "$@"; }

case "${1:-}" in
    init)
        existing=$(lookup storage buckets describe "gs://$state_bucket")
        if [[ -z $existing ]]; then
            gc storage buckets create "gs://$state_bucket" --location="$region" \
                --uniform-bucket-level-access --public-access-prevention --labels="$labels"
        else
            owned <<<"$existing"
        fi
        gc storage buckets update "gs://$state_bucket" --versioning
        tf init -input=false -backend-config="bucket=$state_bucket" -backend-config="prefix=pilot" "${@:2}"
        ;;
    *)
        tf "$@"
        ;;
esac
