#!/usr/bin/env bash
# Set up the sre-agent AWS lab on a fresh Ubuntu 24.04 instance.
#
# The instance's user data clones this repository to /opt/sre-agent
# and runs this script once, as root. It:
#   1. installs k3s (single node, no ingress or load balancer),
#   2. starts the checkout workload, the load generator, Prometheus
#      and Alertmanager,
#   3. creates the agent's read-only Kubernetes identity,
#   4. installs the agent in a virtualenv and starts it on
#      127.0.0.1:8080, diagnose-only (fixes off),
#   5. arms the auto-stop cost guard.
# The log is /var/log/sre-agent-lab-setup.log. Re-running it is safe.
set -euo pipefail

LAB_DIR="${LAB_DIR:-/opt/sre-agent}"
LAB="$LAB_DIR/lab/aws"
CONF=/etc/sre-agent-lab
AUTO_STOP_HOURS="${AUTO_STOP_HOURS:-4}"
K3S_VERSION="${K3S_VERSION:-}"
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml

echo "== packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends python3-venv python3-pip curl jq git ca-certificates

echo "== k3s"
if ! command -v k3s >/dev/null 2>&1; then
  if [[ -n "$K3S_VERSION" ]]; then
    export INSTALL_K3S_VERSION="$K3S_VERSION"
  else
    export INSTALL_K3S_CHANNEL=stable
  fi
  curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="--disable traefik --disable servicelb --disable metrics-server --write-kubeconfig-mode 600" sh -
fi
for _ in $(seq 1 60); do
  if kubectl get nodes 2>/dev/null | grep -q " Ready"; then break; fi
  sleep 5
done
kubectl get nodes

echo "== workload and monitoring"
kubectl apply -f "$LAB/k8s/checkout.yaml"
kubectl -n shop create configmap checkout-app \
  --from-file=app.py="$LAB_DIR/demo/sample_service/app.py" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f "$LAB/k8s/agent-rbac.yaml"
kubectl apply -f "$LAB/k8s/monitoring.yaml"
# Fixes stay off at boot: agent-fix-binding.yaml is applied only by
# `lab.sh enable-fixes`.
kubectl -n shop rollout status deployment/checkout --timeout=300s
kubectl -n monitoring rollout status deployment/prometheus --timeout=300s
kubectl -n monitoring rollout status deployment/alertmanager --timeout=300s

echo "== the agent's read-only kubeconfig"
install -d -m 700 "$CONF"
for _ in $(seq 1 30); do
  token="$(kubectl -n shop get secret sre-agent-token -o jsonpath='{.data.token}' 2>/dev/null | base64 -d || true)"
  [[ -n "$token" ]] && break
  sleep 2
done
server="$(kubectl config view --raw -o jsonpath='{.clusters[0].cluster.server}')"
ca="$(kubectl config view --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')"
umask 077
cat > "$CONF/agent.kubeconfig" <<KUBE
apiVersion: v1
kind: Config
clusters:
  - name: lab
    cluster:
      server: $server
      certificate-authority-data: $ca
users:
  - name: sre-agent
    user:
      token: $token
contexts:
  - name: sre-agent@lab
    context:
      cluster: lab
      user: sre-agent
      namespace: shop
current-context: sre-agent@lab
KUBE
umask 022

echo "== the agent"
id sreagent >/dev/null 2>&1 || useradd --system --home /var/lib/sre-agent --shell /usr/sbin/nologin sreagent
install -d -o sreagent -g sreagent -m 750 /var/lib/sre-agent
if [[ ! -x "$LAB_DIR/.venv/bin/uvicorn" ]]; then
  python3 -m venv "$LAB_DIR/.venv"
  "$LAB_DIR/.venv/bin/pip" install --quiet --upgrade pip
  "$LAB_DIR/.venv/bin/pip" install --quiet -e "$LAB_DIR[server]"
fi
if [[ ! -f "$CONF/approver-token" ]]; then
  ( umask 077; head -c 24 /dev/urandom | base64 | tr -d '/+=' > "$CONF/approver-token" )
fi
approver="$(cat "$CONF/approver-token")"
if [[ ! -f "$CONF/agent.env" ]]; then
  cat > "$CONF/agent.env" <<ENV
# Read by sre-agent.service. Fixes are off until \`lab.sh enable-fixes\`.
SRE_AGENT_APPROVER_TOKENS='{"$approver":"lab-approver"}'
SRE_AGENT_LAB_ALLOW_FIXES=0
SRE_AGENT_LAB_ENVIRONMENT=lab
ENV
fi
chgrp sreagent "$CONF" "$CONF/agent.env"
chmod 750 "$CONF"
chmod 640 "$CONF/agent.env"
chmod 600 "$CONF/agent.kubeconfig" "$CONF/approver-token"
echo "AUTO_STOP_HOURS=$AUTO_STOP_HOURS" > "$CONF/autostop.env"
chmod 644 "$CONF/autostop.env"

echo "== services"
install -m 644 "$LAB"/systemd/*.service /etc/systemd/system/
install -m 755 "$LAB/scripts/lab.sh" /usr/local/bin/lab.sh
systemctl daemon-reload
systemctl enable --now sre-lab-kube-proxy.service sre-lab-logs-forward.service sre-agent.service
systemctl enable sre-lab-autostop.service
systemctl start sre-lab-autostop.service

for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8080/health >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS http://127.0.0.1:8080/health
echo
echo "== sre-agent lab is ready. Connect with SSM and run: sudo lab.sh status"
