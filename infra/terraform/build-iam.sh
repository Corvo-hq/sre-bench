#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/gcp.env.sh"

source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/project-effects.sh"
remove_legacy_builder

gc artifacts repositories describe "$registry" --location "$region" --format=json | owned

gc artifacts repositories add-iam-policy-binding "$registry" --location "$region" \
    --role roles/artifactregistry.writer --member "serviceAccount:$BUILD_ACCOUNT" --format=none
gc artifacts repositories add-iam-policy-binding "$registry" --location "$region" \
    --role roles/artifactregistry.reader --member "serviceAccount:$node_account" --format=none
gc storage buckets add-iam-policy-binding "gs://$SOURCE_BUCKET" \
    --role "$SOURCE_GET_ROLE" --member "serviceAccount:$BUILD_ACCOUNT" --format=none
gc storage buckets add-iam-policy-binding "gs://$SOURCE_BUCKET" \
    --role roles/storage.objectCreator --member "serviceAccount:$SUBMIT_ACCOUNT" --format=none
gc projects add-iam-policy-binding "$project" \
    --role roles/logging.logWriter --member "serviceAccount:$BUILD_ACCOUNT" --condition=None --format=none
gc projects add-iam-policy-binding "$project" \
    --role "$SUBMIT_ROLE" --member "serviceAccount:$SUBMIT_ACCOUNT" --condition=None --format=none
gc iam service-accounts add-iam-policy-binding "$BUILD_ACCOUNT" \
    --role roles/iam.serviceAccountUser --member "serviceAccount:$SUBMIT_ACCOUNT" --format=none
gc iam service-accounts add-iam-policy-binding "$SUBMIT_ACCOUNT" \
    --role roles/iam.workloadIdentityUser --member "serviceAccount:$project.svc.id.goog[sre-bench-build/submit]" --format=none
