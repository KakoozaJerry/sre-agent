"""Azure Monitor "Secure Webhook": the Microsoft Entra ID sign-in.

An Azure action group with a Secure Webhook action signs in to
Microsoft Entra ID as Azure Monitor's own app and sends the access
token it gets as ``Authorization: Bearer``. These tests make their
own RSA keys and tokens and hand the public key to the verifier in
place of the tenant's published key list, so nothing here talks to
Azure. Pinned:

- a good token (v1 or v2 issuer, either cloud) is accepted, and a
  token that is expired, for another audience, issuer or tenant,
  without the app role, from another app, badly signed, signed by an
  unknown key, or not RS256 is refused;
- the webhook answers 401 for a refused token and 503 when the keys
  cannot be fetched (Azure retries a 503), and never stores the alert;
- with Entra ID settings, a request with no credential is refused
  even on a server with no API token, and the API token header still
  works;
- the settings come from the environment, and half a setting stops
  the app from being built;
- the signing keys are cached, and refetched for a new key ID no more
  often than the refresh limit.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

jwt = pytest.importorskip("jwt")
rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")

from fastapi.testclient import TestClient

from sre_agent.azure_auth import (
    AZURE_MONITOR_WEBHOOK_APP_ID,
    DEFAULT_APP_ROLE,
    EntraConfig,
    EntraKeysUnavailable,
    EntraTokenError,
    EntraTokenVerifier,
    SigningKeys,
    _fetch_jwks,
    bearer_token,
    entra_config_from_env,
)
from sre_agent.ingestion import IncidentStore
from sre_agent.server import TOKEN_HEADER, create_app

URL = "/webhooks/azure-monitor"
TENANT = "11111111-2222-3333-4444-555555555555"
OTHER_TENANT = "99999999-8888-7777-6666-555555555555"
AUDIENCE = "api://sre-agent-webhook"
CLIENT_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
KID = "test-key-1"

ALERT = {
    "schemaId": "azureMonitorCommonAlertSchema",
    "data": {
        "essentials": {
            "alertId": "/subscriptions/0/providers/Microsoft.AlertsManagement/alerts/1",
            "alertRule": "HighCPU",
            "severity": "Sev2",
            "signalType": "Metric",
            "monitorCondition": "Fired",
            "monitoringService": "Platform",
            "alertTargetIDs": [
                (
                    "/subscriptions/0/resourcegroups/shop/providers/"
                    "microsoft.compute/virtualmachines/checkout-vm"
                )
            ],
            "firedDateTime": "2026-12-13T08:00:00Z",
        }
    },
}


def _new_key() -> Any:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _new_key()
OTHER_KEY = _new_key()


def _jwks(*keys: tuple[str, Any]) -> dict[str, Any]:
    entries = []
    for kid, private in keys:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
        jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
        entries.append(jwk)
    return {"keys": entries}


def _claims(**changes: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "aud": AUDIENCE,
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "tid": TENANT,
        "iat": now,
        "nbf": now,
        "exp": now + 3600,
        "azp": AZURE_MONITOR_WEBHOOK_APP_ID,
        "roles": [DEFAULT_APP_ROLE],
        "sub": "service-principal-object-id",
    }
    for name, value in changes.items():
        if value is None:
            claims.pop(name, None)
        else:
            claims[name] = value
    return claims


def _token(key: Any = SIGNING_KEY, kid: str | None = KID, **changes: Any) -> str:
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(_claims(**changes), key, algorithm="RS256", headers=headers)


def _config(**changes: Any) -> EntraConfig:
    settings: dict[str, Any] = {"tenant_id": TENANT, "audiences": (AUDIENCE, CLIENT_ID)}
    settings.update(changes)
    return EntraConfig(**settings)


def _verifier(config: EntraConfig | None = None, source: Any = None) -> EntraTokenVerifier:
    return EntraTokenVerifier(
        config or _config(),
        jwks_source=source or (lambda: _jwks((KID, SIGNING_KEY))),
    )


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- The token checks ------------------------------------------------


def test_a_good_v2_token_is_accepted():
    claims = _verifier().verify(_token())
    assert claims["tid"] == TENANT


def test_a_good_v1_token_is_accepted():
    token = _token(
        iss=f"https://sts.windows.net/{TENANT}/",
        azp=None,
        appid=AZURE_MONITOR_WEBHOOK_APP_ID,
    )
    assert _verifier().verify(token)["appid"] == AZURE_MONITOR_WEBHOOK_APP_ID


def test_the_client_id_is_also_a_good_audience():
    assert _verifier().verify(_token(aud=CLIENT_ID))


def test_azure_government_uses_its_own_issuer():
    gov = _verifier(_config(cloud="usgovernment"))
    gov_token = _token(iss=f"https://login.microsoftonline.us/{TENANT}/v2.0")
    assert gov.verify(gov_token)
    with pytest.raises(EntraTokenError, match="issuer"):
        gov.verify(_token())  # a commercial-cloud issuer
    with pytest.raises(EntraTokenError, match="issuer"):
        _verifier().verify(gov_token)


def test_the_jwks_address_follows_the_cloud():
    assert _config().jwks_url == (
        f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys"
    )
    assert _config(cloud="usgovernment").jwks_url == (
        f"https://login.microsoftonline.us/{TENANT}/discovery/v2.0/keys"
    )


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        pytest.param(
            lambda: _token(exp=int(time.time()) - 600, iat=int(time.time()) - 4000,
                           nbf=int(time.time()) - 4000),
            "expired",
            id="expired",
        ),
        pytest.param(lambda: _token(aud="api://someone-else"), "audience", id="wrong-audience"),
        pytest.param(
            lambda: _token(iss=f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0"),
            "issuer",
            id="wrong-issuer",
        ),
        pytest.param(
            lambda: _token(iss="https://evil.example/v2.0"), "issuer", id="foreign-issuer"
        ),
        pytest.param(lambda: _token(tid=OTHER_TENANT), "tenant", id="wrong-tenant"),
        pytest.param(lambda: _token(tid=None), "refused", id="no-tenant-claim"),
        pytest.param(lambda: _token(roles=None), "app role", id="no-roles"),
        pytest.param(lambda: _token(roles=["Reader"]), "app role", id="missing-role"),
        pytest.param(
            lambda: _token(azp="00000000-0000-0000-0000-000000000000"),
            "Azure Monitor",
            id="wrong-caller-app",
        ),
        pytest.param(lambda: _token(azp=None), "Azure Monitor", id="no-caller-app"),
        pytest.param(lambda: _token(key=OTHER_KEY), "signature", id="bad-signature"),
        pytest.param(lambda: _token(kid="unknown-key"), "signing key", id="unknown-key"),
        pytest.param(lambda: _token(kid=None), "signing key", id="no-key-id"),
        pytest.param(lambda: _token(exp=None), "refused", id="no-expiry"),
        pytest.param(lambda: "not.a.jwt", "well-formed", id="not-a-jwt"),
        pytest.param(lambda: "", "empty", id="empty"),
        pytest.param(lambda: "a" * 20000, "too long", id="too-long"),
    ],
)
def test_a_bad_token_is_refused(token, reason):
    with pytest.raises(EntraTokenError, match=reason):
        _verifier().verify(token())


def test_a_token_signed_with_hs256_is_refused():
    # The classic confusion: an HMAC token keyed with the public key.
    token = jwt.encode(_claims(), "a-shared-secret-of-at-least-32-bytes!!", algorithm="HS256", headers={"kid": KID})
    with pytest.raises(EntraTokenError, match="RS256"):
        _verifier().verify(token)


def test_an_unsigned_token_is_refused():
    token = jwt.encode(_claims(), None, algorithm="none", headers={"kid": KID})
    with pytest.raises(EntraTokenError, match="RS256"):
        _verifier().verify(token)


def test_a_custom_role_and_caller_can_be_required():
    config = _config(app_role="AlertSender", caller_app_id=CLIENT_ID.upper())
    verifier = _verifier(config)
    assert verifier.verify(_token(roles=["AlertSender"], azp=CLIENT_ID))
    with pytest.raises(EntraTokenError, match="app role"):
        verifier.verify(_token(azp=CLIENT_ID))


# --- The signing keys ---------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_keys_are_cached_and_refetched_when_stale():
    calls = []

    def source():
        calls.append(1)
        return _jwks((KID, SIGNING_KEY))

    clock = _Clock()
    keys = SigningKeys(source, cache_seconds=3600, refresh_min_seconds=300, clock=clock)
    assert keys.get(KID) is not None
    assert keys.get(KID) is not None
    assert len(calls) == 1
    clock.now += 3600
    assert keys.get(KID) is not None
    assert len(calls) == 2


def test_an_unknown_key_id_refetches_at_most_every_few_minutes():
    calls = []
    published = [_jwks((KID, SIGNING_KEY))]

    def source():
        calls.append(1)
        return published[0]

    clock = _Clock()
    keys = SigningKeys(source, cache_seconds=3600, refresh_min_seconds=300, clock=clock)
    assert keys.get(KID) is not None
    assert keys.get("rolled-key") is None
    assert len(calls) == 1  # too soon to look again
    clock.now += 300
    published[0] = _jwks((KID, SIGNING_KEY), ("rolled-key", OTHER_KEY))
    assert keys.get("rolled-key") is not None
    assert len(calls) == 2


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param({"keys": []}, id="no-keys"),
        pytest.param({"nothing": 1}, id="no-key-list"),
        pytest.param([], id="not-an-object"),
        pytest.param({"keys": [{"kty": "EC", "kid": "x"}]}, id="no-rsa-keys"),
    ],
)
def test_an_unusable_key_list_fails_closed(reply):
    with pytest.raises(EntraKeysUnavailable):
        _verifier(source=lambda: reply).verify(_token())


def test_a_failed_key_fetch_fails_closed():
    def source():
        raise OSError("network down")

    with pytest.raises(EntraKeysUnavailable):
        _verifier(source=source).verify(_token())


def test_a_failed_fetch_is_not_retried_at_once():
    calls = []
    up = [False]

    def source():
        calls.append(1)
        if not up[0]:
            raise OSError("network down")
        return _jwks((KID, SIGNING_KEY))

    clock = _Clock()
    keys = SigningKeys(source, retry_after_failure_seconds=10, clock=clock)
    for _ in range(3):
        with pytest.raises(EntraKeysUnavailable):
            keys.get(KID)
    assert len(calls) == 1
    up[0] = True
    clock.now += 10
    assert keys.get(KID) is not None
    assert len(calls) == 2


def test_keys_marked_for_encryption_are_not_used_to_check_signatures():
    reply = _jwks((KID, SIGNING_KEY))
    reply["keys"].append({**reply["keys"][0], "kid": "enc", "use": "enc"})
    keys = SigningKeys(lambda: reply)
    assert keys.get("enc") is None


def test_the_key_fetch_keeps_to_the_clouds_sign_in_host(monkeypatch):
    fetched = []
    monkeypatch.setattr(
        "sre_agent.azure_auth.fetch_json",
        lambda url, **kwargs: fetched.append((url, kwargs)) or {"keys": []},
    )
    _fetch_jwks(_config().jwks_url)()
    assert fetched[0][0] == _config().jwks_url
    assert fetched[0][1]["max_bytes"] > 0
    for bad in (
        f"http://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys",
        "https://user:pw@login.microsoftonline.com/keys",
        "https://login.microsoftonline.com/keys?x=1",
        "https://evil.example/discovery/v2.0/keys",
    ):
        with pytest.raises(ValueError):
            _fetch_jwks(bad)


# --- Settings -------------------------------------------------------------


def test_settings_come_from_the_environment():
    assert entra_config_from_env({}) is None
    config = entra_config_from_env(
        {
            "SRE_AGENT_AZURE_TENANT_ID": TENANT.upper(),
            "SRE_AGENT_AZURE_AUDIENCES": f" {AUDIENCE} , {CLIENT_ID} ",
            "SRE_AGENT_AZURE_CLOUD": "USGovernment",
        }
    )
    assert config is not None
    assert config.tenant_id == TENANT
    assert config.audiences == (AUDIENCE, CLIENT_ID)
    assert config.cloud == "usgovernment"
    assert config.app_role == DEFAULT_APP_ROLE
    assert config.caller_app_id == AZURE_MONITOR_WEBHOOK_APP_ID


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({"SRE_AGENT_AZURE_TENANT_ID": TENANT}, id="tenant-only"),
        pytest.param({"SRE_AGENT_AZURE_AUDIENCES": AUDIENCE}, id="audience-only"),
        pytest.param(
            {"SRE_AGENT_AZURE_TENANT_ID": "contoso", "SRE_AGENT_AZURE_AUDIENCES": AUDIENCE},
            id="tenant-not-a-guid",
        ),
        pytest.param(
            {
                "SRE_AGENT_AZURE_TENANT_ID": TENANT,
                "SRE_AGENT_AZURE_AUDIENCES": AUDIENCE,
                "SRE_AGENT_AZURE_CLOUD": "china",
            },
            id="unknown-cloud",
        ),
    ],
)
def test_half_a_setting_stops_the_app(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        create_app(IncidentStore())


def test_bearer_token_reads_only_the_bearer_scheme():
    assert bearer_token("Bearer abc") == "abc"
    assert bearer_token("bearer  abc ") == "abc"
    assert bearer_token("Basic abc") is None
    assert bearer_token("Bearer ") is None
    assert bearer_token(None) is None


# --- The webhook ---------------------------------------------------------


def _client(auth_token: str | None = None, source: Any = None) -> TestClient:
    return TestClient(
        create_app(IncidentStore(), auth_token=auth_token, azure_entra=_verifier(source=source))
    )


def _incidents(client: TestClient, token: str | None = None) -> list:
    headers = {TOKEN_HEADER: token} if token else {}
    return client.get("/incidents", headers=headers).json()


def test_webhook_takes_a_good_entra_token():
    client = _client(auth_token="api-token")
    response = client.post(URL, json=ALERT, headers=_bearer(_token()))
    assert response.status_code == 200
    assert len(_incidents(client, "api-token")) == 1


def test_webhook_settings_can_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("SRE_AGENT_AZURE_TENANT_ID", TENANT)
    monkeypatch.setenv("SRE_AGENT_AZURE_AUDIENCES", AUDIENCE)
    monkeypatch.setattr(
        "sre_agent.azure_auth._fetch_jwks", lambda url: lambda: _jwks((KID, SIGNING_KEY))
    )
    client = TestClient(create_app(IncidentStore()))
    assert client.post(URL, json=ALERT).status_code == 401
    assert client.post(URL, json=ALERT, headers=_bearer(_token())).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="nothing"),
        pytest.param(lambda: _bearer(_token(roles=["Reader"])), id="missing-role"),
        pytest.param(lambda: _bearer(_token(key=OTHER_KEY)), id="bad-signature"),
        pytest.param(lambda: _bearer(_token(aud="api://other")), id="wrong-audience"),
        pytest.param({"Authorization": "Basic YXp1cmU6YXBpLXRva2Vu"}, id="basic"),
        pytest.param({TOKEN_HEADER: "wrong"}, id="wrong-api-token"),
    ],
)
def test_webhook_refuses_without_a_good_credential(headers):
    client = _client(auth_token="api-token")
    sent = headers() if callable(headers) else headers
    response = client.post(URL, json=ALERT, headers=sent)
    assert response.status_code == 401
    assert "Bearer" not in response.text
    assert _incidents(client, "api-token") == []


def test_webhook_refuses_with_no_credential_even_without_an_api_token():
    client = _client(auth_token=None)
    assert client.post(URL, json=ALERT).status_code == 401
    assert client.post(URL, json=ALERT, headers={TOKEN_HEADER: "x"}).status_code == 401
    assert client.post(URL, json=ALERT, headers=_bearer(_token())).status_code == 200


def test_webhook_still_takes_the_api_token_header():
    client = _client(auth_token="api-token")
    response = client.post(URL, json=ALERT, headers={TOKEN_HEADER: "api-token"})
    assert response.status_code == 200


def test_webhook_answers_503_when_the_keys_cannot_be_fetched():
    def source():
        raise OSError("network down")

    client = _client(auth_token="api-token", source=source)
    response = client.post(URL, json=ALERT, headers=_bearer(_token()))
    assert response.status_code == 503
    assert _incidents(client, "api-token") == []


def test_other_routes_do_not_take_an_entra_token():
    client = _client(auth_token="api-token")
    good = _bearer(_token())
    assert client.get("/incidents", headers=good).status_code == 401
    generic = {"alert_name": "HighErrorRate", "service": "checkout"}
    assert client.post("/webhooks/generic", json=generic, headers=good).status_code == 401


def test_a_refused_token_is_not_logged(caplog):
    client = _client(auth_token="api-token")
    token = _token(roles=["Reader"])
    with caplog.at_level("WARNING"):
        client.post(URL, json=ALERT, headers=_bearer(token))
    assert "app role" in caplog.text
    assert token not in caplog.text
