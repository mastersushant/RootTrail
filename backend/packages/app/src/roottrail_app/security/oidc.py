"""OIDC relying party of the BFF: Authorization Code + PKCE (S256) with Authlib (research R14).

Authlib builds the authorization request and redeems the code (`AsyncOAuth2Client`); the ID token
is validated with joserfc (Authlib's JOSE successor) against the IdP's JWKS: signature (configured
asymmetric algorithms only), `iss` (exact), `aud` (and `azp` when there are several audiences),
`exp`, `iat`, `sub` and the `nonce` stored with the pending login. Provider metadata comes from
OIDC discovery; its `issuer` must equal the configured issuer.

Errors surface as `OidcError` with a fixed, content-free reason; IdP responses and tokens are never
logged or returned to the browser.
"""

import base64
import json
import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, cast

import httpx2
from authlib.integrations.httpx_client import AsyncOAuth2Client
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from roottrail_app.config.security_settings import OidcSettings

__all__ = [
    "AccessTokenClaims",
    "IdTokenClaims",
    "OidcClient",
    "OidcError",
    "ProviderMetadata",
    "TokenSet",
]

_DISCOVERY_PATH = "/.well-known/openid-configuration"
JWKS_REFRESH_INTERVAL_S: Final = 60.0
"""At most one JWKS fetch attempt per this many seconds (unknown `kid`, or a stale cache)."""
JWKS_STALE_GRACE_S: Final = 300.0
"""When refetching a JWKS older than `jwks_max_age` fails, its keys stay trusted for this long
past the max age (an IdP blip); after that validation fails closed until a refetch succeeds."""

_log = logging.getLogger(__name__)


def _header_kid(token: str) -> str | None:
    """The `kid` of a compact JWS header, unverified; `None` when absent or unreadable."""
    try:
        segment = token.split(".", 1)[0]
        header: object = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(header, dict):
        return None
    kid = cast("dict[str, object]", header).get("kid")
    return kid if isinstance(kid, str) else None


class OidcError(Exception):
    """A failed login step; `reason` is a fixed code safe to log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ProviderMetadata:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str | None


@dataclass(frozen=True, slots=True)
class TokenSet:
    id_token: str


@dataclass(frozen=True, slots=True)
class IdTokenClaims:
    subject: str
    display_name: str
    groups_claim: object
    """Raw value of the configured group claim; normalised by `role_mapper.groups_from_claim`."""


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    """A validated bearer access token (`/mcp`): subject and the raw group claim."""

    subject: str
    groups_claim: object


def _str(document: Mapping[str, object], key: str) -> str:
    value = document.get(key)
    if not isinstance(value, str) or not value:
        raise OidcError("discovery_incomplete")
    return value


def _check_endpoint(url: str, *, allow_http: bool) -> str:
    scheme = httpx2.URL(url).scheme
    if scheme != "https" and not (allow_http and scheme == "http"):
        raise OidcError("insecure_endpoint")
    return url


class OidcClient:
    """Talks to the IdP; one instance per API process (metadata and JWKS are cached)."""

    def __init__(
        self,
        settings: OidcSettings,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        issuer, client_id = settings.issuer, settings.client_id
        client_secret, redirect_uri = settings.resolve_client_secret(), settings.redirect_uri
        if issuer is None or client_id is None or client_secret is None or redirect_uri is None:
            msg = "roottrail.security.oidc is not configured"
            raise ValueError(msg)
        self._settings = settings
        self._issuer = str(issuer).rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = str(redirect_uri)
        self._allow_http = httpx2.URL(self._issuer).scheme == "http"
        self._transport = transport
        self._clock = clock
        self._http = httpx2.AsyncClient(
            transport=transport, timeout=settings.http_timeout.total_seconds()
        )
        self._metadata: ProviderMetadata | None = None
        self._metadata_at = 0.0
        self._jwks: KeySet | None = None
        self._jwks_fetched_at = -math.inf
        self._jwks_attempted_at = -math.inf

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- discovery ---------------------------------------------------------------------------

    async def metadata(self) -> ProviderMetadata:
        ttl = self._settings.metadata_ttl.total_seconds()
        if self._metadata is not None and self._clock() - self._metadata_at < ttl:
            return self._metadata
        try:
            document = await self._get_json(self._issuer + _DISCOVERY_PATH)
        except OidcError as exc:
            if self._metadata is None:
                raise
            # An IdP blip: keep the cached endpoints (the issuer is configured, keys are
            # governed by the JWKS max age) and retry in JWKS_REFRESH_INTERVAL_S.
            _log.warning(
                "OIDC discovery refetch failed; keeping the cached metadata",
                extra={"reason": exc.reason},
            )
            self._metadata_at = self._clock() - ttl + JWKS_REFRESH_INTERVAL_S
            return self._metadata
        issuer = _str(document, "issuer")
        if issuer.rstrip("/") != self._issuer:
            raise OidcError("issuer_mismatch")
        end_session = document.get("end_session_endpoint")
        metadata = ProviderMetadata(
            issuer=issuer,
            authorization_endpoint=_check_endpoint(
                _str(document, "authorization_endpoint"), allow_http=self._allow_http
            ),
            token_endpoint=_check_endpoint(
                _str(document, "token_endpoint"), allow_http=self._allow_http
            ),
            jwks_uri=_check_endpoint(_str(document, "jwks_uri"), allow_http=self._allow_http),
            end_session_endpoint=_check_endpoint(end_session, allow_http=self._allow_http)
            if isinstance(end_session, str) and end_session
            else None,
        )
        if metadata.jwks_uri != (self._metadata.jwks_uri if self._metadata else None):
            self._jwks = None
        self._metadata, self._metadata_at = metadata, self._clock()
        return metadata

    async def _get_json(self, url: str) -> Mapping[str, object]:
        try:
            response = await self._http.get(url, headers={"Accept": "application/json"})
            response.raise_for_status()
            document: object = response.json()
        except (httpx2.HTTPError, ValueError) as exc:
            raise OidcError("idp_unavailable") from exc
        if not isinstance(document, dict):
            raise OidcError("idp_bad_response")
        return cast("Mapping[str, object]", document)

    async def _key_set(self, *, refresh: bool = False) -> KeySet:
        """The JWKS: fetched when absent, on `refresh` (an unknown `kid`, throttled by the
        caller) or once older than `jwks_max_age` (throttled to one attempt per
        `JWKS_REFRESH_INTERVAL_S`). A failed refetch keeps the cached keys only up to
        `JWKS_STALE_GRACE_S` past the max age; then it fails closed."""
        now = self._clock()
        age = now - self._jwks_fetched_at
        max_age = self._settings.jwks_max_age.total_seconds()
        stale = self._jwks is not None and age >= max_age
        due = stale and now - self._jwks_attempted_at >= JWKS_REFRESH_INTERVAL_S
        if self._jwks is None or refresh or due:
            self._jwks_attempted_at = now
            try:
                self._jwks = await self._fetch_key_set()
                self._jwks_fetched_at = self._clock()
                return self._jwks
            except OidcError as exc:
                if self._jwks is None:
                    raise
                _log.warning(
                    "JWKS refetch failed; keeping the cached keys",
                    extra={"reason": exc.reason, "age_s": int(age)},
                )
        if age >= max_age + JWKS_STALE_GRACE_S:
            raise OidcError("jwks_unavailable")  # never trust revoked-maybe keys indefinitely
        return self._jwks

    async def _fetch_key_set(self) -> KeySet:
        metadata = await self.metadata()
        document = await self._get_json(metadata.jwks_uri)
        try:
            return KeySet.import_key_set(cast("Any", document))
        except (JoseError, ValueError, TypeError, KeyError) as exc:
            raise OidcError("jwks_invalid") from exc

    # -- authorization code flow -------------------------------------------------------------

    def _oauth_client(self) -> AsyncOAuth2Client:
        return AsyncOAuth2Client(
            client_id=self._client_id,
            client_secret=self._client_secret.get_secret_value(),
            token_endpoint_auth_method="client_secret_basic",  # noqa: S106 - a method name
            scope=" ".join(self._settings.scopes),
            redirect_uri=self._redirect_uri,
            code_challenge_method="S256",
            transport=self._transport,
            timeout=self._settings.http_timeout.total_seconds(),
        )

    async def authorization_url(self, *, state: str, nonce: str, code_verifier: str) -> str:
        """The IdP authorization URL for a login with the given state, nonce and PKCE verifier."""
        metadata = await self.metadata()
        client = self._oauth_client()
        try:
            url, _ = cast(
                "tuple[str, str]",
                client.create_authorization_url(  # pyright: ignore[reportUnknownMemberType]
                    metadata.authorization_endpoint,
                    state=state,
                    code_verifier=code_verifier,
                    nonce=nonce,
                ),
            )
        finally:
            await cast("httpx2.AsyncClient", client).aclose()
        return url

    async def exchange_code(self, *, code: str, code_verifier: str) -> TokenSet:
        """Redeem the authorization code (with the PKCE verifier) at the token endpoint."""
        metadata = await self.metadata()
        client = self._oauth_client()
        try:
            token = cast(
                "Mapping[str, object]",
                await client.fetch_token(  # pyright: ignore[reportUnknownMemberType]
                    metadata.token_endpoint,
                    grant_type="authorization_code",
                    code=code,
                    code_verifier=code_verifier,
                ),
            )
        except Exception as exc:
            raise OidcError("token_exchange_failed") from exc
        finally:
            await cast("httpx2.AsyncClient", client).aclose()
        id_token = token.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise OidcError("id_token_missing")
        return TokenSet(id_token=id_token)

    async def validate_id_token(self, id_token: str, *, nonce: str) -> IdTokenClaims:
        """Verify the ID token's signature and claims; raise `OidcError` otherwise."""
        metadata = await self.metadata()
        try:
            decoded = await self._decode(id_token)
        except JoseError as exc:
            raise OidcError("id_token_invalid") from exc
        claims: dict[str, Any] = decoded.claims
        now = int(self._clock())
        registry = jwt.JWTClaimsRegistry(
            now=now,
            leeway=int(self._settings.clock_skew.total_seconds()),
            iss={"essential": True, "value": metadata.issuer},
            aud={"essential": True, "value": self._client_id},
            sub={"essential": True},
            exp={"essential": True},
            iat={"essential": True},
            nonce={"essential": True, "value": nonce},
        )
        try:
            registry.validate(claims)
        except JoseError as exc:
            raise OidcError("id_token_claims_invalid") from exc
        audience = claims.get("aud")
        several_audiences = isinstance(audience, list) and len(cast("list[object]", audience)) > 1
        if several_audiences and claims.get("azp") != self._client_id:
            raise OidcError("id_token_claims_invalid")
        subject = cast("str", claims["sub"])
        display_name = next(
            (
                value
                for key in ("name", "preferred_username", "email")
                if isinstance(value := claims.get(key), str) and value
            ),
            subject,
        )
        return IdTokenClaims(
            subject=subject,
            display_name=display_name,
            groups_claim=claims.get(self._settings.groups_claim),
        )

    async def validate_access_token(
        self, access_token: str, *, audiences: frozenset[str]
    ) -> AccessTokenClaims:
        """Verify a bearer access token (a JWT signed with an IdP JWKS key; `/mcp`, T181).

        Signature (configured algorithms only), `iss` (exact), `aud` (one of `audiences`; the
        client id when empty), `exp` and `sub`; ID tokens (`typ` claim `ID`, or a `nonce`) are
        refused. Raises `OidcError("access_token_invalid")`.
        """
        metadata = await self.metadata()
        try:
            decoded = await self._decode(access_token)
        except (JoseError, ValueError) as exc:
            raise OidcError("access_token_invalid") from exc
        claims: dict[str, Any] = decoded.claims
        wanted = sorted(audiences or {self._client_id})
        registry = jwt.JWTClaimsRegistry(
            now=int(self._clock()),
            leeway=int(self._settings.clock_skew.total_seconds()),
            iss={"essential": True, "value": metadata.issuer},
            aud={"essential": True, "values": wanted},
            sub={"essential": True},
            exp={"essential": True},
        )
        try:
            registry.validate(claims)
        except JoseError as exc:
            raise OidcError("access_token_invalid") from exc
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject:
            raise OidcError("access_token_invalid")
        # An ID token is not a bearer credential: Keycloak marks it `typ: ID`, and only an ID
        # token carries the login `nonce`.
        typ = claims.get("typ")
        if (isinstance(typ, str) and typ.lower() == "id") or "nonce" in claims:
            raise OidcError("access_token_invalid")
        return AccessTokenClaims(
            subject=subject, groups_claim=claims.get(self._settings.groups_claim)
        )

    async def _decode(self, token: str) -> jwt.Token:
        """Verify against the cached JWKS. The JWKS is refetched only for a `kid` it does not
        hold (the IdP rotated its keys), at most once per `JWKS_REFRESH_INTERVAL_S`: a forged
        token with a known `kid`, or a flood of unknown ones, cannot make us hammer the IdP."""
        algorithms = list(self._settings.allowed_algorithms)
        key_set = await self._key_set()
        kid = _header_kid(token)
        if (
            kid is not None
            and not any(key.kid == kid for key in key_set)
            and self._clock() - self._jwks_attempted_at >= JWKS_REFRESH_INTERVAL_S
        ):
            key_set = await self._key_set(refresh=True)
        return jwt.decode(token, key_set, algorithms=algorithms)

    async def end_session_url(self, *, id_token_hint: str | None) -> str | None:
        """RP-initiated logout URL, or None when the IdP has no end-session endpoint."""
        metadata = await self.metadata()
        if metadata.end_session_endpoint is None:
            return None
        params: dict[str, str] = {"client_id": self._client_id}
        if id_token_hint:
            params["id_token_hint"] = id_token_hint
        if self._settings.post_logout_redirect_uri is not None:
            params["post_logout_redirect_uri"] = str(self._settings.post_logout_redirect_uri)
        return str(httpx2.URL(metadata.end_session_endpoint).copy_merge_params(params))
