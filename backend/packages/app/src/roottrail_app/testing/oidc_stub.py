"""A test OIDC identity provider served through `httpx2.MockTransport` (tests only).

Implements discovery, JWKS, the token endpoint (client authentication, `redirect_uri`, single-use
codes and PKCE S256 verification) and end-session, with an RSA signing key. `authorize()` plays the
browser + IdP login step: it reads the authorization URL the BFF redirected to and returns the
code the IdP would send back. Knobs (`id_token_overrides`, `sign_with`) produce invalid ID tokens
for negative tests.
"""

import base64
import hashlib
import json
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

import httpx2
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

ISSUER: Final = "https://idp.test/realms/roottrail"
CLIENT_ID: Final = "roottrail-test"
CLIENT_SECRET: Final = "test-only-client-secret"  # noqa: S105 - throwaway test IdP
REDIRECT_URI: Final = "https://roottrail.test/auth/callback"


@dataclass(slots=True)
class _Grant:
    nonce: str
    code_challenge: str
    redirect_uri: str
    claims: dict[str, Any]


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def new_rsa_key(kid: str) -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": kid, "use": "sig", "alg": "RS256"})


@dataclass(slots=True)
class OidcStub:
    issuer: str = ISSUER
    client_id: str = CLIENT_ID
    client_secret: str = CLIENT_SECRET
    key: RSAKey = field(default_factory=lambda: new_rsa_key("stub-1"))
    with_end_session: bool = True
    id_token_overrides: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())
    """Claims to override in the next ID tokens (e.g. a wrong `aud` or `nonce`)."""
    sign_with: RSAKey | None = None
    """Sign ID tokens with another key (not in the JWKS)."""
    grants: dict[str, _Grant] = field(default_factory=lambda: dict[str, _Grant]())
    requests: list[httpx2.Request] = field(default_factory=lambda: list[httpx2.Request]())

    @property
    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    def discovery(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/protocol/openid-connect/auth",
            "token_endpoint": f"{self.issuer}/protocol/openid-connect/token",
            "jwks_uri": f"{self.issuer}/protocol/openid-connect/certs",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
            "id_token_signing_alg_values_supported": ["RS256"],
        }
        if self.with_end_session:
            document["end_session_endpoint"] = f"{self.issuer}/protocol/openid-connect/logout"
        return document

    def authorize(
        self,
        authorization_url: str,
        *,
        subject: str = "user-1",
        name: str = "Test User",
        groups: list[str] | None = None,
    ) -> tuple[str, str]:
        """Accept a login: returns `(code, state)` as the IdP would redirect them back."""
        url = urlsplit(authorization_url)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        expected = f"{self.issuer}/protocol/openid-connect/auth"
        if f"{url.scheme}://{url.netloc}{url.path}" != expected:
            msg = "not this IdP's authorization endpoint"
            raise AssertionError(msg)
        if query.get("response_type") != "code" or query.get("client_id") != self.client_id:
            msg = f"bad authorization request: {query}"
            raise AssertionError(msg)
        if query.get("code_challenge_method") != "S256" or "code_challenge" not in query:
            msg = "PKCE S256 is required"
            raise AssertionError(msg)
        if "openid" not in query.get("scope", "").split():
            msg = "scope openid is required"
            raise AssertionError(msg)
        code = secrets.token_urlsafe(16)
        self.grants[code] = _Grant(
            nonce=query["nonce"],
            code_challenge=query["code_challenge"],
            redirect_uri=query["redirect_uri"],
            claims={"sub": subject, "name": name, "groups": groups or []},
        )
        return code, query["state"]

    def id_token(self, claims: Mapping[str, Any]) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": self.issuer,
            "aud": self.client_id,
            "iat": now,
            "exp": now + 300,
            **claims,
            **self.id_token_overrides,
        }
        key = self.sign_with or self.key
        return jwt.encode({"alg": "RS256", "kid": key.kid or "stub-1"}, payload, key)

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        base = urlsplit(self.issuer).path
        if request.method == "GET" and path == f"{base}/.well-known/openid-configuration":
            return httpx2.Response(200, json=self.discovery())
        if request.method == "GET" and path == f"{base}/protocol/openid-connect/certs":
            return httpx2.Response(200, json=KeySet([self.key]).as_dict(private=False))
        if request.method == "POST" and path == f"{base}/protocol/openid-connect/token":
            return self._token(request)
        return httpx2.Response(404, json={"error": "not_found"})

    def _token(self, request: httpx2.Request) -> httpx2.Response:
        expected_auth = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        if request.headers.get("authorization") != f"Basic {expected_auth}":
            return httpx2.Response(401, json={"error": "invalid_client"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        grant = self.grants.pop(form.get("code", ""), None)
        if form.get("grant_type") != "authorization_code" or grant is None:
            return httpx2.Response(400, json={"error": "invalid_grant"})
        if form.get("redirect_uri") != grant.redirect_uri:
            return httpx2.Response(400, json={"error": "invalid_grant"})
        if _s256(form.get("code_verifier", "")) != grant.code_challenge:
            return httpx2.Response(400, json={"error": "invalid_grant"})
        id_token = self.id_token({**grant.claims, "nonce": grant.nonce})
        body = {
            "access_token": secrets.token_urlsafe(16),
            "token_type": "Bearer",
            "expires_in": 300,
            "id_token": id_token,
        }
        return httpx2.Response(
            200, content=json.dumps(body), headers={"content-type": "application/json"}
        )
