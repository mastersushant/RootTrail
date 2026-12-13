"""T049: OIDC BFF login, callback, logout, session cookie, CSRF and `/api/v1/me` (research R14)."""

import time
from http.cookies import SimpleCookie
from typing import Any

import httpx
import pytest

from roottrail_app.api.auth import safe_return_to
from roottrail_app.config import Profile
from roottrail_app.security.sessions import (
    HOST_COOKIES,
    PLAIN_COOKIES,
    cookie_names_for,
    token_hash,
)
from roottrail_app.testing.bff import Harness, bff_harness, query_of
from roottrail_app.testing.oidc_stub import (
    CLIENT_ID,
    ISSUER,
    REDIRECT_URI,
    OidcStub,
    new_rsa_key,
)

# The harness serves https and uses the non-local (`__Host-`) cookie names.
SESSION_COOKIE = HOST_COOKIES.session
CSRF_COOKIE = HOST_COOKIES.csrf
LOGIN_COOKIE = HOST_COOKIES.login


def set_cookies(response: httpx.Response) -> dict[str, Any]:
    cookies: dict[str, Any] = {}
    for header in response.headers.get_list("set-cookie"):
        parsed: SimpleCookie = SimpleCookie()
        parsed.load(header)
        cookies.update(parsed.items())
    return cookies


async def test_login_redirects_to_the_idp_with_pkce_state_and_nonce(harness: Harness) -> None:
    response = await harness.start_login("/investigations")
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{ISSUER}/protocol/openid-connect/auth?")
    query = query_of(location)
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == REDIRECT_URI
    assert query["code_challenge_method"] == "S256"
    assert len(query["code_challenge"]) >= 43
    assert query["state"]
    assert query["nonce"]
    assert "openid" in query["scope"].split()
    assert response.headers["cache-control"] == "no-store"
    cookies = set_cookies(response)
    assert SESSION_COOKIE not in cookies  # an existing session cookie is left alone
    cookie = cookies[LOGIN_COOKIE]
    assert cookie["httponly"]
    assert cookie["secure"]
    assert cookie["samesite"].lower() == "lax"
    assert cookie["path"] == "/"
    # The pending login is stored server-side, keyed by the hash of the cookie value only.
    assert token_hash(cookie.value) in harness.store.pending
    assert harness.store.pending[token_hash(cookie.value)].login.return_to == "/investigations"


async def test_full_login_rotates_the_session_id_and_sets_csrf_cookie(harness: Harness) -> None:
    started = await harness.start_login("/queue")
    pending_id = set_cookies(started)[LOGIN_COOKIE].value
    code, state = harness.stub.authorize(
        started.headers["location"], subject="alice", name="Alice", groups=["team-a", "ops"]
    )
    done = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    assert done.status_code == 302
    assert done.headers["location"] == "/queue"
    cookies = set_cookies(done)
    session_id = cookies[SESSION_COOKIE].value
    assert session_id != pending_id  # session-fixation protection
    assert cookies[SESSION_COOKIE]["httponly"]
    assert cookies[SESSION_COOKIE]["secure"]
    assert cookies[SESSION_COOKIE]["samesite"].lower() == "lax"
    csrf = cookies[CSRF_COOKIE]
    assert not csrf["httponly"]
    assert csrf["secure"]
    assert csrf["samesite"].lower() == "strict"
    assert cookies[LOGIN_COOKIE]["max-age"] == "0"
    assert not harness.store.pending  # consumed
    stored = harness.store.sessions[token_hash(session_id)]
    assert stored.identity.subject == "alice"
    assert stored.csrf_token_hash == token_hash(csrf.value)
    # No token reaches the browser.
    for header in done.headers.get_list("set-cookie"):
        assert "eyJ" not in header

    me = await harness.client.get("/api/v1/me")
    assert me.status_code == 200
    assert me.json() == {
        "subject": "alice",
        "displayName": "Alice",
        "roles": ["VIEWER", "OPERATOR"],
        "services": ["checkout", "payments"],
        "waiverApprover": False,
        "platformOperator": False,
    }


async def test_user_without_mapped_group_has_no_role_and_no_service(harness: Harness) -> None:
    await harness.login(["unrelated"])
    me = (await harness.client.get("/api/v1/me")).json()
    assert me["roles"] == []
    assert me["services"] == []


async def test_auditor_sees_every_service(harness: Harness) -> None:
    await harness.login(["security"])
    me = (await harness.client.get("/api/v1/me")).json()
    assert me["roles"] == ["AUDITOR"]
    assert me["services"] == ["checkout", "payments"]


async def test_me_reports_waiver_approvers(harness: Harness) -> None:
    """`waiverApprover`: a member of a `roottrail.benchmark.waiver.approver-groups` group."""
    await harness.login(["product-lead"])
    assert (await harness.client.get("/api/v1/me")).json()["waiverApprover"] is True
    await harness.login(["ops", "platform"])
    assert (await harness.client.get("/api/v1/me")).json()["waiverApprover"] is False


async def test_me_reports_platform_operators(harness: Harness) -> None:
    """`platformOperator`: OPERATOR plus the platform-operator group (same check as the
    global kill switch and `POST /api/v1/admin/imports`)."""
    await harness.login(["ops", "platform"])
    assert (await harness.client.get("/api/v1/me")).json()["platformOperator"] is True
    await harness.login(["ops"])
    assert (await harness.client.get("/api/v1/me")).json()["platformOperator"] is False
    await harness.login(["team-a", "platform"])  # the group without the OPERATOR role
    assert (await harness.client.get("/api/v1/me")).json()["platformOperator"] is False


async def test_me_without_session_is_401_problem(harness: Harness) -> None:
    response = await harness.client.get("/api/v1/me")
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["status"] == 401


async def test_unknown_session_cookie_is_401(harness: Harness) -> None:
    harness.client.cookies.set(SESSION_COOKIE, "forged", domain="roottrail.test")
    assert (await harness.client.get("/api/v1/me")).status_code == 401


async def test_callback_with_wrong_state_fails_and_consumes_the_login(harness: Harness) -> None:
    started = await harness.start_login()
    code, _ = harness.stub.authorize(started.headers["location"])
    bad = await harness.client.get("/auth/callback", params={"code": code, "state": "other"})
    assert bad.status_code == 400
    assert bad.headers["content-type"] == "application/problem+json"
    assert not harness.store.sessions
    assert not harness.store.pending
    assert (await harness.client.get("/api/v1/me")).status_code == 401


async def test_callback_cannot_be_replayed(harness: Harness) -> None:
    started = await harness.start_login()
    pending_id = set_cookies(started)[LOGIN_COOKIE].value
    code, state = harness.stub.authorize(started.headers["location"])
    first = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    assert first.status_code == 302
    harness.client.cookies.set(LOGIN_COOKIE, pending_id, domain="roottrail.test")
    replay = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    assert replay.status_code == 400


async def test_callback_without_the_login_cookie_fails(harness: Harness) -> None:
    started = await harness.start_login()
    code, state = harness.stub.authorize(started.headers["location"])
    harness.client.cookies.clear()
    response = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    assert response.status_code == 400
    assert not harness.store.sessions


async def test_callback_missing_code_is_400_problem(harness: Harness) -> None:
    response = await harness.client.get("/auth/callback", params={"state": "x"})
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize(
    "overrides",
    [
        {"nonce": "another-nonce"},
        {"aud": "another-client"},
        {"iss": "https://evil.test/realms/roottrail"},
        {"exp": int(time.time()) - 3600},
        {"aud": [CLIENT_ID, "other"], "azp": "other"},
    ],
    ids=["nonce", "audience", "issuer", "expired", "azp"],
)
async def test_invalid_id_tokens_are_rejected(harness: Harness, overrides: dict[str, Any]) -> None:
    harness.stub.id_token_overrides = overrides
    started = await harness.start_login()
    code, state = harness.stub.authorize(started.headers["location"])
    response = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    assert response.status_code == 400
    assert not harness.store.sessions


async def test_id_token_signed_by_an_unknown_key_is_rejected(harness: Harness) -> None:
    harness.stub.sign_with = new_rsa_key("attacker")
    started = await harness.start_login()
    code, state = harness.stub.authorize(started.headers["location"])
    response = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    assert response.status_code == 400
    assert not harness.store.sessions


async def test_pkce_verifier_is_sent_and_checked(harness: Harness) -> None:
    started = await harness.start_login()
    code, state = harness.stub.authorize(started.headers["location"])
    # Tamper with the stored challenge: the token endpoint must refuse the verifier.
    harness.stub.grants[code].code_challenge = "A" * 43
    response = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    assert response.status_code == 400


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "/"),
        ("/investigations/1?tab=trace", "/investigations/1?tab=trace"),
        ("https://evil.test/", "/"),
        ("//evil.test/x", "/"),
        ("/\\evil.test", "/"),
        ("javascript:alert(1)", "/"),
        ("/auth/logout", "/"),
        ("/a\nb", "/"),
        ("relative", "/"),
    ],
)
def test_return_to_is_same_origin_only(value: str | None, expected: str) -> None:
    assert safe_return_to(value) == expected


async def test_foreign_return_to_is_ignored(harness: Harness) -> None:
    started = await harness.start_login("https://evil.test/")
    code, state = harness.stub.authorize(started.headers["location"])
    done = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    assert done.headers["location"] == "/"


async def test_logout_requires_the_csrf_header(harness: Harness) -> None:
    await harness.login(["team-a"])
    response = await harness.client.post("/auth/logout")
    assert response.status_code == 403
    assert response.headers["content-type"] == "application/problem+json"
    assert harness.store.sessions  # still signed in


async def test_logout_rejects_a_csrf_token_of_another_session(harness: Harness) -> None:
    await harness.login(["team-a"])
    forged = "forged-token"
    harness.client.cookies.set(CSRF_COOKIE, forged, domain="roottrail.test")
    response = await harness.client.post("/auth/logout", headers={"X-CSRF-Token": forged})
    assert response.status_code == 403
    assert harness.store.sessions


async def test_logout_deletes_the_session_and_redirects_to_end_session(harness: Harness) -> None:
    csrf = await harness.login(["team-a"])
    session_id = harness.session_cookie
    assert session_id
    id_token = harness.store.sessions[token_hash(session_id)].id_token
    response = await harness.client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{ISSUER}/protocol/openid-connect/logout?")
    query = query_of(location)
    assert query["id_token_hint"] == id_token
    assert query["post_logout_redirect_uri"] == "https://roottrail.test/"
    assert not harness.store.sessions
    cleared = set_cookies(response)
    assert cleared[SESSION_COOKIE]["max-age"] == "0"
    assert cleared[CSRF_COOKIE]["max-age"] == "0"
    harness.client.cookies.set(SESSION_COOKIE, session_id, domain="roottrail.test")
    assert (await harness.client.get("/api/v1/me")).status_code == 401


async def test_logout_without_session_just_clears_cookies(harness: Harness) -> None:
    response = await harness.client.post("/auth/logout")
    assert response.status_code == 302
    assert response.headers["location"] == "/"


async def test_starting_a_login_keeps_the_existing_session(harness: Harness) -> None:
    # A cross-site link to /auth/login must not sign the user out.
    await harness.login(["team-a"])
    session_id = harness.session_cookie
    assert len(harness.store.sessions) == 1
    started = await harness.start_login()
    assert started.status_code == 302
    assert SESSION_COOKIE not in set_cookies(started)
    assert harness.session_cookie == session_id
    assert len(harness.store.sessions) == 1
    assert (await harness.client.get("/api/v1/me")).status_code == 200


async def test_restarting_a_login_drops_only_the_previous_pending_login(harness: Harness) -> None:
    await harness.login(["team-a"])
    first = set_cookies(await harness.start_login())[LOGIN_COOKIE].value
    second = set_cookies(await harness.start_login())[LOGIN_COOKIE].value
    assert set(harness.store.pending) == {token_hash(second)}
    assert token_hash(first) not in harness.store.pending
    assert len(harness.store.sessions) == 1


async def test_completed_login_replaces_the_previous_session(harness: Harness) -> None:
    await harness.login(["team-a"])
    old = harness.session_cookie
    assert old
    await harness.login(["ops"])
    assert harness.session_cookie != old
    assert set(harness.store.sessions) == {token_hash(harness.session_cookie or "")}


async def test_non_local_cookies_use_the_host_prefix(harness: Harness) -> None:
    started = await harness.start_login()
    code, state = harness.stub.authorize(started.headers["location"])
    done = await harness.client.get("/auth/callback", params={"code": code, "state": state})
    headers = [*started.headers.get_list("set-cookie"), *done.headers.get_list("set-cookie")]
    assert headers
    for header in headers:
        assert header.startswith("__Host-roottrail_")
        lowered = header.lower()
        assert "; secure" in lowered
        assert "; path=/" in lowered
        assert "domain=" not in lowered


async def test_plain_cookie_names_are_not_accepted_outside_local(harness: Harness) -> None:
    await harness.login(["team-a"])
    session_id = harness.session_cookie
    assert session_id
    harness.client.cookies.clear()
    harness.client.cookies.set(PLAIN_COOKIES.session, session_id, domain="roottrail.test")
    assert (await harness.client.get("/api/v1/me")).status_code == 401


async def test_local_profile_uses_the_plain_cookie_names(stub: OidcStub) -> None:
    async with bff_harness(stub, cookies=PLAIN_COOKIES) as local:
        csrf = await local.login(["team-a"])
        assert local.client.cookies.get("roottrail_session")
        assert local.client.cookies.get("roottrail_csrf") == csrf
        assert (await local.client.get("/api/v1/me")).status_code == 200
        response = await local.client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
        assert response.status_code == 302
        assert not local.store.sessions


@pytest.mark.parametrize(
    ("profile", "expected"),
    [(Profile.LOCAL, PLAIN_COOKIES), (Profile.TEST, PLAIN_COOKIES), (Profile.PILOT, HOST_COOKIES)],
)
def test_cookie_names_follow_the_profile(profile: Profile, expected: object) -> None:
    assert cookie_names_for(profile) == expected
    assert HOST_COOKIES.session == "__Host-roottrail_session"
    assert HOST_COOKIES.csrf == "__Host-roottrail_csrf"
