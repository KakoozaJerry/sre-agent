"""Runbooks against a real Kubernetes cluster (ROADMAP M4.4).

In plain words: until now every runbook ran against
``DemoWorkloadBackend``, an in-memory stand-in. This module is
the first backend that changes a real cluster. It does two
things and only two things, both through the Kubernetes API with
the standard library:

- **restart-workload**: the same rollout restart ``kubectl
  rollout restart`` does — it stamps the pod template with a
  ``kubectl.kubernetes.io/restartedAt`` time, so Kubernetes
  replaces the pods one by one. A ``sre-agent/restarts``
  annotation on the deployment keeps the count the runbooks see.
- **scale-replicas**: a merge patch on the deployment's ``scale``
  subresource, with the count the runbook was approved for.

**rollback-deployment is refused.** A safe rollback needs the
deployment's revision history and a decision about which
revision is "previous"; that is not built, so this backend
reports no previous versions and refuses a version change
outright rather than guess.

**Tier 2 only.** Every action through this backend must be
approved by a named human. ``create_app`` refuses to start with
this backend and a policy that pre-approves anything (a Tier 3
grant) or in ``tier3_only`` mode; the backend says so with
``tier2_only = True``.

The same address rules as every live backend apply
(``backend_url.py``): https, or plain http only to this machine
(``kubectl proxy`` on 127.0.0.1 is the tested case), no
credentials in the address, redirects refused, replies size
capped. The bearer token, when the cluster needs one, is only
ever put in the request header. The workload name and namespace
come from the incident's target, which the policy engine has
already checked and pinned; they are quoted into the path, never
pasted.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from .backend_url import fetch_json, validate_backend_url
from .logging_config import get_logger
from .models import Target
from .runbooks import RunbookError, WorkloadState

log = get_logger(__name__)

RESTARTED_AT_ANNOTATION = "kubectl.kubernetes.io/restartedAt"
RESTARTS_ANNOTATION = "sre-agent/restarts"
MERGE_PATCH = "application/merge-patch+json"


def _image_tag(image: str) -> str:
    """The tag of a container image, or ``latest`` when it has none."""
    name = image.rsplit("/", 1)[-1]
    if "@" in name:
        return name.split("@", 1)[1]
    if ":" in name:
        return name.split(":", 1)[1]
    return "latest"


def parse_deployment(payload: object, target: Target) -> WorkloadState | None:
    """Read one ``apps/v1`` Deployment into the runbooks' view of it.

    Returns ``None`` when the payload is not a deployment. The
    version is the first container's image tag; ``failing`` is
    true when fewer replicas are ready than wanted; the restart
    count is this agent's own annotation (0 when absent).
    """
    if not isinstance(payload, dict) or payload.get("kind") not in (None, "Deployment"):
        return None
    metadata = payload.get("metadata") or {}
    spec = payload.get("spec") or {}
    status = payload.get("status") or {}
    if not isinstance(metadata, dict) or not isinstance(spec, dict):
        return None
    if not isinstance(status, dict):
        status = {}
    replicas = spec.get("replicas", 1)
    if isinstance(replicas, bool) or not isinstance(replicas, int) or replicas < 0:
        return None
    ready = status.get("readyReplicas", 0)
    if isinstance(ready, bool) or not isinstance(ready, int):
        ready = 0
    annotations = metadata.get("annotations") or {}
    restarts = 0
    if isinstance(annotations, dict):
        raw = annotations.get(RESTARTS_ANNOTATION, "0")
        if isinstance(raw, str) and raw.isdigit():
            restarts = int(raw)
    version = "unknown"
    template = spec.get("template") or {}
    pod_spec = template.get("spec") if isinstance(template, dict) else None
    containers = pod_spec.get("containers") if isinstance(pod_spec, dict) else None
    if isinstance(containers, list) and containers and isinstance(containers[0], dict):
        image = containers[0].get("image")
        if isinstance(image, str) and image:
            version = _image_tag(image)
    return WorkloadState(
        target=target,
        replicas=replicas,
        version=version,
        previous_versions=[],
        failing=ready < replicas,
        restarts=restarts,
    )


class KubernetesWorkloadBackend:
    """A workload backend that reads and changes real Deployments.

    One backend serves one cluster, named by ``environment``: a
    target in any other environment is not found here. Workloads
    are Deployments named after the target's service.
    """

    # Read by create_app: actions through this backend always need
    # a named human's approval (ROADMAP M4.4).
    tier2_only = True

    def __init__(
        self,
        base_url: str,
        environment: str,
        token: str | None = None,
        timeout_seconds: float = 10.0,
        allowed_hosts: list[str] | None = None,
    ) -> None:
        self._base_url = validate_backend_url(
            base_url, allowed_hosts=allowed_hosts, what="Kubernetes API address"
        )
        self._environment = environment
        self._token = token
        self._timeout = timeout_seconds

    def _path(self, target: Target, suffix: str = "") -> str:
        namespace = urllib.parse.quote(target.namespace, safe="")
        name = urllib.parse.quote(target.service, safe="")
        return (
            f"{self._base_url}/apis/apps/v1/namespaces/{namespace}"
            f"/deployments/{name}{suffix}"
        )

    def _request(
        self, url: str, method: str = "GET", body: dict[str, object] | None = None
    ) -> object:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            url, data=data, method=method, headers={"Accept": "application/json"}
        )
        if data is not None:
            request.add_header("Content-Type", MERGE_PATCH)
        if self._token:
            request.add_header("Authorization", f"Bearer {self._token}")
        return fetch_json(request, timeout=self._timeout)

    def get(self, target: Target) -> WorkloadState | None:
        if target.environment != self._environment:
            return None
        try:
            payload = self._request(self._path(target))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise RunbookError(
                f"the Kubernetes API answered {exc.code} reading "
                f"{target.service} in {target.namespace}"
            ) from exc
        except (OSError, ValueError) as exc:
            raise RunbookError(
                f"could not read {target.service} in {target.namespace} "
                f"from the Kubernetes API: {type(exc).__name__}"
            ) from exc
        return parse_deployment(payload, target)

    def save(self, state: WorkloadState) -> None:
        """Make the cluster match *state*, by the two changes allowed.

        The deployment is read again first and compared: a new
        replica count is a scale patch; a higher restart count is a
        rollout restart. A different version is refused (no
        rollback here). Nothing else is sent.
        """
        current = self.get(state.target)
        if current is None:
            raise RunbookError(
                f"no deployment named {state.target.service} in "
                f"{state.target.namespace} ({state.target.environment})"
            )
        if state.version != current.version:
            raise RunbookError(
                "the Kubernetes backend does not roll deployments back; "
                "nothing was changed"
            )
        try:
            if state.replicas != current.replicas:
                self._request(
                    self._path(state.target, "/scale"),
                    method="PATCH",
                    body={"spec": {"replicas": state.replicas}},
                )
            if state.restarts > current.restarts:
                stamp = datetime.now(UTC).isoformat(timespec="seconds")
                self._request(
                    self._path(state.target),
                    method="PATCH",
                    body={
                        "metadata": {
                            "annotations": {RESTARTS_ANNOTATION: str(state.restarts)}
                        },
                        "spec": {
                            "template": {
                                "metadata": {
                                    "annotations": {RESTARTED_AT_ANNOTATION: stamp}
                                }
                            }
                        },
                    },
                )
        except urllib.error.HTTPError as exc:
            raise RunbookError(
                f"the Kubernetes API answered {exc.code} changing "
                f"{state.target.service} in {state.target.namespace}"
            ) from exc
        except (OSError, ValueError) as exc:
            raise RunbookError(
                f"could not change {state.target.service} in "
                f"{state.target.namespace}: {type(exc).__name__}"
            ) from exc
        log.info(
            "kubernetes workload saved: %s/%s replicas=%d restarts=%d",
            state.target.namespace,
            state.target.service,
            state.replicas,
            state.restarts,
        )
