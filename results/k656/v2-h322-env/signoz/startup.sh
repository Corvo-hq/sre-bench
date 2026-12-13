#!/bin/bash
set -euo pipefail
umask 077
state=/var/lib/sre-bench-signoz-setup
install -d -m700 "$state"
exec >"$state/startup.log" 2>&1
trap 'echo failed >"$state/status"' ERR
echo installing >"$state/status"
cd "$state"
fetch() {
    curl --retry 5 --retry-all-errors --max-time 180 -fsSL "$1" -o "$2"
    printf '%s  %s\n' "$3" "$2" | sha256sum --check --status
}
fetch 'https://github.com/k3s-io/k3s/releases/download/v1.35.11%2Bk3s1/k3s' k3s d8f79c8c5773ba5ac5709f20e2ad79019f2e61c9674a3a5d60b366f597cb5e97
fetch https://get.helm.sh/helm-v3.19.0-linux-amd64.tar.gz helm.tar.gz a7f81ce08007091b86d8bd696eb4d86b8d0f2e1b9f6c714be62f82f96a594496
fetch https://github.com/SigNoz/charts/releases/download/signoz-1.0.1/signoz-1.0.1.tgz signoz.tgz caaf58a55b3ce56e93ce5558d9ec2d8b111b643325f3cf8b7de35575ba7af699
install -m755 k3s /usr/local/bin/k3s
tar -xzf helm.tar.gz linux-amd64/helm
install -m755 linux-amd64/helm /usr/local/bin/helm
cat >/etc/systemd/system/sre-bench-k3s.service <<'UNIT'
[Unit]
Description=K656 ephemeral SigNoz cluster
After=network-online.target
Wants=network-online.target
[Service]
Type=notify
ExecStart=/usr/local/bin/k3s server --disable=traefik --disable=servicelb --disable=metrics-server --write-kubeconfig-mode=600
Restart=on-failure
Delegate=yes
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now sre-bench-k3s.service
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
k3s kubectl wait node --all --for=condition=Ready --timeout=180s
namespace=sre-bench-signoz
k3s kubectl create namespace "$namespace" --dry-run=client -o yaml | k3s kubectl apply -f -
k3s kubectl label namespace "$namespace" sre-bench=true --overwrite
if ! k3s kubectl -n "$namespace" get secret store-auth -o name >/dev/null 2>&1; then
    openssl rand -hex 32 | tr -d '\n' | k3s kubectl -n "$namespace" create secret generic store-auth --from-file=password=/dev/stdin
fi
helm upgrade --install signoz signoz.tgz -n "$namespace" --wait --wait-for-jobs --timeout 12m \
    --set global.storageClass=local-path --set global.clusterName=product-query \
    --set clickhouse.existingSecret=store-auth --set clickhouse.persistence.size=10Gi --set zookeeper.persistence.size=2Gi \
    --set-string signoz.env.TELEMETRY_ENABLED=false
cat >/etc/systemd/system/sre-bench-signoz-ui.service <<'UNIT'
[Unit]
Description=K656 private loopback SigNoz endpoint
Requires=sre-bench-k3s.service
After=sre-bench-k3s.service
[Service]
ExecStart=/usr/local/bin/k3s kubectl --kubeconfig=/etc/rancher/k3s/k3s.yaml -n sre-bench-signoz port-forward --address=127.0.0.1 service/signoz 8080:8080
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now sre-bench-signoz-ui.service
curl -fsS --retry 10 --retry-connrefused --retry-delay 2 http://127.0.0.1:8080/api/v1/health -o /dev/null
echo ready >"$state/status"
