"""OIDC relying party of the BFF: Authorization Code + PKCE (S256) with Authlib (research R14).

Authlib builds the authorization request and redeems the code (`AsyncOAuth2Client`); the ID token
is validated with joserfc (Authlib's JOSE successor) against the IdP's JWKS: signature (configured
asymmetric algorithms only), `iss` (exact), `aud` (and `azp` when there are several audiences),
`exp`, `iat`, `sub` and the `nonce` stored with the pending login. Provider metadata comes from
OIDC discovery; its `issuer` must equal the configured issuer.

Errors surface as `OidcError` with a fixed, content-free reason; IdP responses and tokens are never
logged or returned to the browser.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

import httpx2
from authlib.integrations.httpx_client import AsyncOAuth2Client
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from roottrail_app.config.security_settings import OidcSettings

__all__ = [
    "IdTokenClaims",
    "OidcClient",
    "OidcError",
    "ProviderMetadata",
    "TokenSet",
]

_DISCOVERY_PATH = "/.well-known/openid-configuration"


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

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- discovery ---------------------------------------------------------------------------

    async def metadata(self) -> ProviderMetadata:
        ttl = self._settings.metadata_ttl.total_seconds()
        if self._metadata is not None and self._clock() - self._metadata_at < ttl:
            return self._metadata
        document = await self._get_json(self._issuer + _DISCOVERY_PATH)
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
        if self._jwks is None or refresh:
            metadata = await self.metadata()
            document = await self._get_json(metadata.jwks_uri)
            try:
                self._jwks = KeySet.import_key_set(cast("Any", document))
            except (JoseError, ValueError, TypeError, KeyError) as exc:
                raise OidcError("jwks_invalid") from exc
        return self._jwks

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

    async def _decode(self, id_token: str) -> jwt.Token:
        algorithms = list(self._settings.allowed_algorithms)
        key_set = await self._key_set()
        try:
            return jwt.decode(id_token, key_set, algorithms=algorithms)
        except JoseError:
            # The IdP may have rotated its keys: refresh once and retry.
            key_set = await self._key_set(refresh=True)
            return jwt.decode(id_token, key_set, algorithms=algorithms)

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
