#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"

umask 077
mkdir -p "$cache"
exec 9>"$cache/budget.lock"
flock 9
receipt="$cache/k656-budget.id"
export CLOUDSDK_BILLING_QUOTA_PROJECT="$project"
gc services enable cloudbilling.googleapis.com billingbudgets.googleapis.com pubsub.googleapis.com
account=$(gc billing projects describe "$project" --format='value(billingAccountName)')
number=$(gc projects describe "$project" --format='value(projectNumber)')
: "${account:?No billing account associated with the project}" "${number:?Project number unavailable}"
topic="$prefix-budget"
subscription="$topic-guard"
topic_path="projects/$project/topics/$topic"
existing=$(lookup pubsub topics describe "$topic")
if [[ -z $existing ]]; then
    gc pubsub topics create "$topic" --labels="$labels"
else
    owned <<<"$existing"
fi
existing=$(lookup pubsub subscriptions describe "$subscription")
if [[ -z $existing ]]; then
    gc pubsub subscriptions create "$subscription" --topic="$topic" --labels="$labels" --expiration-period=never
else
    owned <<<"$existing"
    jq -e --arg topic "$topic_path" '.topic == $topic' <<<"$existing" >/dev/null
fi

id=${SRE_BENCH_BUDGET_ID:-}
if [[ -z $id && -s $receipt ]]; then
    id=$(<"$receipt")
fi
if [[ -z $id ]]; then
    id=$(gc billing budgets list --billing-account="${account#billingAccounts/}" --format=json |
        jq -r '[.[] | select(.displayName == "SRE Bench K656 (corvo-qa)") | .name] |
            if length > 1 then error("Multiple K656 budgets; set SRE_BENCH_BUDGET_ID") else .[0] // empty end')
fi
if [[ -z $id ]]; then
    id=$(gc billing budgets create --billing-account="${account#billingAccounts/}" \
        --display-name='SRE Bench K656 (corvo-qa)' --budget-amount=11548TWD \
        --filter-projects="projects/$number" --filter-labels=sre-bench=true --calendar-period=month \
        --credit-types-treatment=exclude-all-credits \
        --threshold-rule=percent=0.50,basis=current-spend --threshold-rule=percent=0.70,basis=current-spend \
        --threshold-rule=percent=0.85,basis=current-spend --threshold-rule=percent=1.00,basis=current-spend \
        --notifications-rule-pubsub-topic="$topic_path" --format='value(name)')
else
    gc billing budgets describe "$id" --format=json |
        jq -e --arg account "$account" --arg number "$number" '
            (.name | startswith($account + "/budgets/")) and .displayName == "SRE Bench K656 (corvo-qa)"
            and .budgetFilter.projects == [("projects/" + $number)]
            and .budgetFilter.labels["sre-bench"] == ["true"]' >/dev/null
    gc billing budgets update "$id" --notifications-rule-pubsub-topic="$topic_path" --format=none
fi
: "${id:?K656 budget ID missing}"
printf '%s\n' "$id" >"$receipt"
gc pubsub topics get-iam-policy "$topic" --format=json |
    jq -e 'any(.bindings[]; .role == "roles/pubsub.publisher" and
           (.members | index("serviceAccount:billing-budget-alert@system.gserviceaccount.com")))' >/dev/null
printf 'K656 budget notifications are connected to %s.\n' "$subscription"
