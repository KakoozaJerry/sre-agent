"""Check the Microsoft Entra ID token an Azure "Secure Webhook" sends.

An Azure action group's **Secure Webhook** action signs in to
Microsoft Entra ID as Microsoft's own "AzNS AAD Webhook" app and
sends the access token it gets in the ``Authorization: Bearer``
header. Nothing secret is put in the webhook address. This module
decides whether such a token is good enough to let the alert in.

A token passes only if every one of these holds:

- **Signature.** It is signed with RS256 by a key in the tenant's
  published signing-key set, fetched from Microsoft Entra ID over
  https (``backend_url`` rules apply: https only, no redirects, a
  size cap). Keys are cached; an unknown key ID refetches the set,
  at most once every few minutes, so a flood of made-up key IDs
  cannot make the server hammer Microsoft.
- **Issuer.** Microsoft Entra ID for the configured tenant, in the
  configured cloud: commercial Azure (``login.microsoftonline.com``)
  or Azure Government (``login.microsoftonline.us``). Both token
  versions are accepted: v1 tokens are issued by
  ``https://sts.windows.net/<tenant>/`` in both clouds, v2 tokens
  by ``<authority>/<tenant>/v2.0``.
- **Tenant.** Its ``tid`` claim is the configured tenant.
- **Audience.** Its ``aud`` claim is one the operator configured:
  the app registration's client ID (v2 tokens) or its Application
  ID URI (v1 tokens).
- **Time.** It has not expired and is already valid (one minute of
  clock leeway).
- **Role.** Its ``roles`` claim holds the app role the operator
  gave the action group (``ActionGroupsSecureWebhook`` by default,
  the name Microsoft's setup script uses).
- **Caller.** It was issued to Azure Monitor's action group app
  (``azp`` in v2 tokens, ``appid`` in v1), by default the app ID
  Microsoft documents for "AzNS AAD Webhook".

Anything else is refused. When the signing keys cannot be fetched,
the alert is refused too (the server answers 503, which Azure
retries); a token is never accepted unchecked.

The token check needs PyJWT with its crypto extra. It is an
optional install: ``pip install "sre-agent-cli[azure]"``. A server
configured for Entra ID without it refuses to start, rather than
starting without the check.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from .backend_url import fetch_json, validate_backend_url
from .logging_config import get_logger

log = get_logger(__name__)

# Microsoft Entra ID sign-in hosts, per cloud.
CLOUD_AUTHORITIES: dict[str, str] = {
    "public": "https://login.microsoftonline.com",
    "usgovernment": "https://login.microsoftonline.us",
}
# v1 access tokens name this issuer in commercial Azure and in
# Azure Government alike.
V1_ISSUER_HOST = "https://sts.windows.net"
# The app ID Microsoft documents for the "AzNS AAD Webhook" app that
# Azure Monitor action groups sign in as.
AZURE_MONITOR_WEBHOOK_APP_ID = "461e8683-5575-4561-ac7f-899cc907d62a"
# The app role name Microsoft's setup script creates and assigns.
DEFAULT_APP_ROLE = "ActionGroupsSecureWebhook"

# A bearer token longer than this is not one Entra ID issued.
MAX_TOKEN_LENGTH = 16 * 1024
# The most a signing-key set reply may be.
MAX_JWKS_BYTES = 512 * 1024
CLOCK_LEEWAY_SECONDS = 60
KEY_CACHE_SECONDS = 60 * 60
# An unknown key ID refetches the key set at most this often.
KEY_REFRESH_MIN_SECONDS = 5 * 60
# After a failed fetch, wait this long before trying again, so a run
# of requests while Entra ID is unreachable does not become a run of
# fetches. Requests in the meantime get a 503, which Azure retries.
KEY_RETRY_AFTER_FAILURE_SECONDS = 10
FETCH_TIMEOUT_SECONDS = 5.0

ENV_TENANT_ID = "SRE_AGENT_AZURE_TENANT_ID"
ENV_AUDIENCES = "SRE_AGENT_AZURE_AUDIENCES"
ENV_CLOUD = "SRE_AGENT_AZURE_CLOUD"
ENV_APP_ROLE = "SRE_AGENT_AZURE_APP_ROLE"
ENV_CALLER_APP_ID = "SRE_AGENT_AZURE_CALLER_APP_ID"

_GUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class EntraTokenError(Exception):
    """The bearer token was refused. The message says why, without the token."""


class EntraKeysUnavailable(Exception):
    """The tenant's signing keys could not be fetched, so nothing can be checked."""


class EntraConfig(BaseModel):
    """What a good token must say. Set by the operator, never by a request."""

    model_config = {"frozen": True}

    tenant_id: str
    audiences: tuple[str, ...] = Field(min_length=1)
    cloud: Literal["public", "usgovernment"] = "public"
    app_role: str = Field(default=DEFAULT_APP_ROLE, min_length=1)
    caller_app_id: str = AZURE_MONITOR_WEBHOOK_APP_ID

    @field_validator("tenant_id", "caller_app_id")
    @classmethod
    def _is_guid(cls, v: str) -> str:
        if not _GUID.match(v):
            raise ValueError("must be a GUID (the directory or app ID)")
        return v.lower()

    @field_validator("audiences")
    @classmethod
    def _audiences_are_named(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(a.strip() for a in v if a.strip())
        if not cleaned:
            raise ValueError("name at least one audience")
        return cleaned

    @property
    def authority(self) -> str:
        return CLOUD_AUTHORITIES[self.cloud]

    @property
    def issuers(self) -> tuple[str, str]:
        return (
            f"{V1_ISSUER_HOST}/{self.tenant_id}/",
            f"{self.authority}/{self.tenant_id}/v2.0",
        )

    @property
    def jwks_url(self) -> str:
        return f"{self.authority}/{self.tenant_id}/discovery/v2.0/keys"


def entra_config_from_env(env: Mapping[str, str] | None = None) -> EntraConfig | None:
    """Build the Entra ID settings from the environment, or None if unset.

    Setting the tenant without an audience (or the other way round)
    is a mistake, and it stops the server from starting rather than
    leaving the webhook in a state nobody chose.
    """
    env = os.environ if env is None else env
    tenant = env.get(ENV_TENANT_ID, "").strip()
    audiences = tuple(
        a.strip() for a in env.get(ENV_AUDIENCES, "").split(",") if a.strip()
    )
    if not tenant and not audiences:
        return None
    if not tenant or not audiences:
        raise ValueError(
            f"set both {ENV_TENANT_ID} and {ENV_AUDIENCES} to check Azure "
            "Secure Webhook tokens, or neither"
        )
    settings: dict[str, Any] = {"tenant_id": tenant, "audiences": audiences}
    if env.get(ENV_CLOUD, "").strip():
        settings["cloud"] = env[ENV_CLOUD].strip().lower()
    if env.get(ENV_APP_ROLE, "").strip():
        settings["app_role"] = env[ENV_APP_ROLE].strip()
    if env.get(ENV_CALLER_APP_ID, "").strip():
        settings["caller_app_id"] = env[ENV_CALLER_APP_ID].strip()
    return EntraConfig(**settings)


JwksSource = Callable[[], object]


class SigningKeys:
    """The tenant's signing keys, fetched over https and cached."""

    def __init__(
        self,
        source: JwksSource,
        *,
        cache_seconds: float = KEY_CACHE_SECONDS,
        refresh_min_seconds: float = KEY_REFRESH_MIN_SECONDS,
        retry_after_failure_seconds: float = KEY_RETRY_AFTER_FAILURE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._retry_after_failure_seconds = retry_after_failure_seconds
        self._failed_at: float | None = None
        self._cache_seconds = cache_seconds
        self._refresh_min_seconds = refresh_min_seconds
        self._clock = clock
        self._keys: dict[str, dict[str, Any]] = {}
        self._fetched_at: float | None = None
        self._lock = threading.Lock()

    def _load(self) -> None:
        now = self._clock()
        if (
            self._failed_at is not None
            and now - self._failed_at < self._retry_after_failure_seconds
        ):
            raise EntraKeysUnavailable("the signing keys could not be fetched just now")
        try:
            self._fetch()
        except EntraKeysUnavailable:
            self._failed_at = now
            raise
        self._failed_at = None

    def _fetch(self) -> None:
        try:
            payload = self._source()
        except Exception as exc:  # any fetch failure: nothing can be checked
            raise EntraKeysUnavailable(
                f"could not fetch the signing keys ({type(exc).__name__})"
            ) from exc
        entries = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            raise EntraKeysUnavailable("the signing-key reply has no key list")
        keys: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if (
                isinstance(entry, dict)
                and entry.get("kty") == "RSA"
                and isinstance(entry.get("kid"), str)
                and entry.get("use", "sig") == "sig"
            ):
                keys[entry["kid"]] = entry
        if not keys:
            raise EntraKeysUnavailable("the signing-key reply has no RSA signing keys")
        self._keys = keys
        self._fetched_at = self._clock()

    def get(self, kid: str) -> dict[str, Any] | None:
        with self._lock:
            now = self._clock()
            stale = (
                self._fetched_at is None
                or now - self._fetched_at >= self._cache_seconds
            )
            if stale:
                self._load()
            elif kid not in self._keys and (
                now - (self._fetched_at or 0) >= self._refresh_min_seconds
            ):
                # Keys roll over: an unseen key ID may be a new key.
                self._load()
            return self._keys.get(kid)


def _fetch_jwks(url: str) -> JwksSource:
    # https only, no user or query in it, and only the chosen cloud's
    # sign-in host; fetch_json then refuses redirects and big replies.
    checked = validate_backend_url(
        url,
        allowed_hosts=[urllib.parse.urlparse(a).hostname or "" for a in CLOUD_AUTHORITIES.values()],
        what="Microsoft Entra ID signing-key address",
    )
    if not checked.startswith("https://"):
        raise ValueError("the Microsoft Entra ID signing-key address must use https")

    def fetch() -> object:
        return fetch_json(checked, timeout=FETCH_TIMEOUT_SECONDS, max_bytes=MAX_JWKS_BYTES)

    return fetch


def _require_pyjwt() -> Any:
    try:
        import jwt  # optional dependency, imported on use
        from jwt.algorithms import RSAAlgorithm  # noqa: F401
    except ImportError as exc:  # pragma: no cover - exercised without the extra
        raise RuntimeError(
            "checking Azure Secure Webhook tokens needs PyJWT with crypto: "
            'pip install "sre-agent-cli[azure]"'
        ) from exc
    return jwt


class EntraTokenVerifier:
    """Decide whether one bearer token from an Azure action group is good."""

    def __init__(
        self,
        config: EntraConfig,
        *,
        jwks_source: JwksSource | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._jwt = _require_pyjwt()
        self.config = config
        self._keys = SigningKeys(
            jwks_source if jwks_source is not None else _fetch_jwks(config.jwks_url),
            clock=clock,
        )

    def verify(self, token: str) -> dict[str, Any]:
        """Return the token's claims if it passes every check; raise otherwise."""
        jwt = self._jwt
        if not token or len(token) > MAX_TOKEN_LENGTH:
            raise EntraTokenError("the token is empty or too long")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise EntraTokenError("the token is not a well-formed JWT") from exc
        if header.get("alg") != "RS256":
            raise EntraTokenError("the token is not signed with RS256")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise EntraTokenError("the token names no signing key")
        jwk = self._keys.get(kid)
        if jwk is None:
            raise EntraTokenError("the token's signing key is not the tenant's")
        try:
            key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                audience=list(self.config.audiences),
                issuer=list(self.config.issuers),
                leeway=CLOCK_LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "tid"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise EntraTokenError("the token has expired") from exc
        except jwt.InvalidAudienceError as exc:
            raise EntraTokenError("the token is for another audience") from exc
        except jwt.InvalidIssuerError as exc:
            raise EntraTokenError("the token comes from another issuer") from exc
        except jwt.InvalidSignatureError as exc:
            raise EntraTokenError("the token's signature does not match") from exc
        except jwt.PyJWTError as exc:
            raise EntraTokenError(f"the token was refused ({type(exc).__name__})") from exc
        if str(claims.get("tid", "")).lower() != self.config.tenant_id:
            raise EntraTokenError("the token is for another tenant")
        roles = claims.get("roles")
        if not isinstance(roles, list) or self.config.app_role not in roles:
            raise EntraTokenError("the token does not carry the required app role")
        caller = claims.get("azp") or claims.get("appid")
        if not isinstance(caller, str) or caller.lower() != self.config.caller_app_id:
            raise EntraTokenError("the token was not issued to Azure Monitor's webhook app")
        return claims


def bearer_token(authorization: str | None) -> str | None:
    """The token from an ``Authorization: Bearer`` header, or None."""
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    value = value.strip()
    return value or None
