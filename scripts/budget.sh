#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"

umask 077
mkdir -p "$cache"
exec 9>"$cache/budget.lock"
flock 9
receipt="$cache/k656-budget.id"
if [[ -s $receipt ]]; then
    printf 'K656 budget already recorded in %s\n' "$receipt"
    exit
fi
export CLOUDSDK_BILLING_QUOTA_PROJECT="$project"
gc services enable cloudbilling.googleapis.com billingbudgets.googleapis.com
account=$(gc billing projects describe "$project" --format='value(billingAccountName)')
number=$(gc projects describe "$project" --format='value(projectNumber)')
: "${account:?No billing account associated with the project}" "${number:?Project number unavailable}"
# Save the new ID without listing other budgets on the shared billing account.
id=$(gc billing budgets create --billing-account="${account#billingAccounts/}" \
    --display-name='SRE Bench K656 (corvo-qa)' --budget-amount=11548TWD \
    --filter-projects="projects/$number" --filter-labels=sre-bench=true --calendar-period=month \
    --credit-types-treatment=exclude-all-credits \
    --threshold-rule=percent=0.50,basis=current-spend --threshold-rule=percent=0.70,basis=current-spend \
    --threshold-rule=percent=0.85,basis=current-spend --threshold-rule=percent=1.00,basis=current-spend --format='value(name)')
test -n "$id"
printf '%s\n' "$id" >"$receipt"
printf 'Recorded K656 budget receipt.\n'
