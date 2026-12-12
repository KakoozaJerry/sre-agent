#!/usr/bin/env bash
# Drive the sre-agent AWS lab from the instance (run with sudo).
#
#   lab.sh status                     what is running, and whether fixes are on
#   lab.sh fault <name>               inject one fault (names below)
#   lab.sh reset                      undo every fault and start checkout fresh
#   lab.sh incidents                  the agent's incidents
#   lab.sh show <incident-id>         one incident, with its diagnosis and evidence
#   lab.sh propose <incident-id> <runbook-id> [replicas]
#                                     ask the agent for a fix (restart-workload or
#                                     scale-replicas); it waits for approval
#   lab.sh approvals <incident-id>    fixes waiting for a human
#   lab.sh approve <incident-id> <pending-id>
#   lab.sh reject <incident-id> <pending-id>
#   lab.sh enable-fixes | disable-fixes
#                                     bind or unbind the agent's write role and
#                                     restart the agent with fixes on or off
#
# Faults:
#   dependency-timeout  checkout's dependency times out: errors climb, health fails
#   bad-config          a rollout sets PORT=not-a-port: the new pod crash-loops
#   memory-limit        a rollout sets a 6Mi memory limit: the new pod is OOM-killed
#   liveness            the liveness probe points at a path that 404s: restarts
#   cpu                 burns CPU in checkout for 5 minutes and sends a CheckoutSlow
#                       alert by hand (no CPU metric reaches the agent)
set -euo pipefail

export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
LAB_DIR="${LAB_DIR:-/opt/sre-agent}"
LAB="$LAB_DIR/lab/aws"
CONF=/etc/sre-agent-lab
AGENT=http://127.0.0.1:8080
CLI="$LAB_DIR/.venv/bin/sre-agent"

die() { echo "lab.sh: $*" >&2; exit 2; }

fixes_state() {
  if grep -q '^SRE_AGENT_LAB_ALLOW_FIXES=1' "$CONF/agent.env"; then echo on; else echo off; fi
}

set_fixes() {
  sed -i "s/^SRE_AGENT_LAB_ALLOW_FIXES=.*/SRE_AGENT_LAB_ALLOW_FIXES=$1/" "$CONF/agent.env"
  systemctl restart sre-agent.service
  for _ in $(seq 1 20); do
    curl -fsS "$AGENT/health" >/dev/null 2>&1 && return 0
    sleep 1
  done
  die "the agent did not come back; see: journalctl -u sre-agent -n 50"
}

post() {  # post <path> [json]
  local body="${2:-}"
  [[ -n "$body" ]] || body='{}'
  curl -sS -X POST "$AGENT$1" -H 'Content-Type: application/json' -d "$body"
  echo
}

checkout_python() {  # run a short Python snippet inside the checkout container
  kubectl -n shop exec deploy/checkout -c app -- python -c "$1"
}

cmd="${1:-status}"
shift || true

case "$cmd" in
  status)
    kubectl get pods -n shop -o wide
    kubectl get pods -n monitoring
    for unit in sre-agent sre-lab-kube-proxy sre-lab-logs-forward; do
      printf '%-22s %s\n' "$unit" "$(systemctl is-active "$unit.service")"
    done
    printf 'agent health           %s\n' "$(curl -fsS "$AGENT/health" 2>/dev/null || echo unreachable)"
    printf 'fixes                  %s\n' "$(fixes_state)"
    if [[ -f /run/systemd/shutdown/scheduled ]]; then
      printf 'auto-stop              scheduled (cancel with: sudo shutdown -c)\n'
    fi
    ;;

  fault)
    name="${1:-}"
    case "$name" in
      dependency-timeout)
        checkout_python 'import urllib.request as u; print(u.urlopen(u.Request("http://127.0.0.1:8000/chaos/on", method="POST")).read().decode())'
        echo "Errors start climbing as the load generator calls /work. HighErrorRate fires in about 15 seconds."
        ;;
      bad-config)
        kubectl -n shop set env deployment/checkout -c app PORT=not-a-port
        echo "A new checkout pod starts and crashes; the old one keeps serving. CheckoutDown fires in about 30 seconds."
        ;;
      memory-limit)
        kubectl -n shop set resources deployment/checkout -c app --requests=memory=6Mi --limits=memory=6Mi
        echo "A new checkout pod is OOM-killed as it starts; the old one keeps serving. CheckoutDown fires in about 30 seconds."
        ;;
      liveness)
        kubectl -n shop patch deployment checkout --type=json \
          -p '[{"op":"replace","path":"/spec/template/spec/containers/0/livenessProbe/httpGet/path","value":"/no-such-path"}]'
        echo "The new pod's liveness check fails every time, so the kubelet restarts it about every 30 seconds. CheckoutRestarting fires after the first restart."
        ;;
      cpu)
        nohup kubectl -n shop exec deploy/checkout -c app -- timeout 300 python -c 'while True: pass' >/dev/null 2>&1 &
        sleep 5
        post /webhooks/generic '{"alert_name":"CheckoutSlow","service":"checkout","namespace":"shop","environment":"lab","severity":"warning","summary":"Checkout feels slow (sent by hand during the cpu fault)"}'
        echo "CPU is pinned at checkout's 200m limit for 5 minutes. The agent cannot see CPU, so expect it to say it does not know."
        ;;
      *) die "unknown fault '${name}'; choose dependency-timeout, bad-config, memory-limit, liveness or cpu" ;;
    esac
    ;;

  reset)
    # Re-applying the manifest puts back PORT, the memory limit and
    # the probe path; the restart clears the chaos switch.
    kubectl apply -f "$LAB/k8s/checkout.yaml"
    kubectl -n shop rollout restart deployment/checkout
    kubectl -n shop rollout status deployment/checkout --timeout=180s
    echo "checkout is back to normal. Firing alerts resolve within a minute or so."
    ;;

  incidents)
    "$CLI" incidents
    ;;
  show)
    [[ -n "${1:-}" ]] || die "usage: lab.sh show <incident-id>"
    "$CLI" show "$1"
    ;;
  propose)
    [[ -n "${1:-}" && -n "${2:-}" ]] || die "usage: lab.sh propose <incident-id> <runbook-id> [replicas]"
    if [[ -n "${3:-}" ]]; then
      post "/incidents/$1/actions" "{\"runbook_id\":\"$2\",\"parameters\":{\"replicas\":$3}}"
    else
      post "/incidents/$1/actions" "{\"runbook_id\":\"$2\"}"
    fi
    ;;
  approvals)
    [[ -n "${1:-}" ]] || die "usage: lab.sh approvals <incident-id>"
    curl -sS "$AGENT/incidents/$1/approvals"
    echo
    ;;
  approve|reject)
    [[ -n "${1:-}" && -n "${2:-}" ]] || die "usage: lab.sh $cmd <incident-id> <pending-id>"
    curl -sS -X POST "$AGENT/incidents/$1/approvals/$2/$cmd" \
      -H "X-SRE-Agent-Approver-Token: $(cat "$CONF/approver-token")"
    echo
    ;;

  enable-fixes)
    kubectl apply -f "$LAB/k8s/agent-fix-binding.yaml"
    set_fixes 1
    echo "Fixes are on: the agent may restart or scale checkout, and only after a named human approves. Incidents from before the restart are gone."
    ;;
  disable-fixes)
    kubectl delete -f "$LAB/k8s/agent-fix-binding.yaml" --ignore-not-found
    set_fixes 0
    echo "Fixes are off: the agent diagnoses only."
    ;;

  *) die "unknown command '${cmd}'; see the top of this script" ;;
esac
