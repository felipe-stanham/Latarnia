"""
Integration tests for the P-0008 auth flow (real Postgres, FastAPI TestClient).

Covers cap-009 (setup), cap-010 (login), cap-011 (session/logout),
cap-012 (verify + headers), cap-013 (encrypted secret), cap-024 (user mgmt),
P-0010 cap-006/007/008 (hard-delete, reactivate, re-issue setup).

T-0031: login limit and audit line (limiter clock injected, one app, one
`TestClient` per simulated client IP).

T-0035: the audit line is written whatever the root logger's level (the tests set
the real root level and read from a handler on the root logger).

Skipped automatically when Postgres is unreachable.
"""
import contextlib
import logging
import os
import time

import pyotp
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from latarnia.auth import AuthDB
from latarnia.auth.jwt_auth import JWTAuth
from latarnia.auth.login_limiter import LoginLimiter
from latarnia.auth.providers import TOTPAuthProvider
from latarnia.auth.roles import RoleStore
from latarnia.auth.routes import build_auth_router
from latarnia.auth.sessions import SessionStore
from latarnia.auth.tokens import MachineTokenStore
from latarnia.auth.users import UserStore, BOOTSTRAP_USERNAME
from latarnia.core.config import ConfigManager
from latarnia.core.pg_client import PgClient

COOKIE = "latarnia_session"
TEST_DB = "latarnia_platform_test_auth"


class _Clock:
    """The limiter's injected clock. TOTP codes keep using real time."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setenv("ENV", "dev")  # relaxes Secure cookie for http TestClient
    cfg = ConfigManager()
    cfg.load_config()
    pg = PgClient(cfg)
    if not pg.check_connectivity():
        pytest.skip("Postgres not reachable")

    db = AuthDB(cfg, pg)
    db.db_name = TEST_DB
    if pg.database_exists(TEST_DB):
        pg.drop_database(TEST_DB)
    assert db.initialize()

    totp_key = os.urandom(32)
    jwt_secret = os.urandom(32).hex()
    users = UserStore(db)
    sessions = SessionStore(db, cfg)
    totp = TOTPAuthProvider(db, lambda: totp_key, issuer="Test")
    jwt_auth = JWTAuth(lambda: jwt_secret)
    roles = RoleStore(db, users)
    token_store = MachineTokenStore(db, jwt_auth, user_store=users, role_store=roles)
    clock = _Clock()
    limiter = LoginLimiter.from_config(cfg.config.auth, clock=clock)
    app = FastAPI()
    app.include_router(
        build_auth_router(db, users, sessions, totp, cfg, role_store=roles,
                         jwt_auth=jwt_auth, token_store=token_store,
                         login_limiter=limiter)
    )
    client = TestClient(app, follow_redirects=False)

    yield {
        "client": client, "db": db, "users": users, "totp": totp,
        "token_store": token_store, "pg": pg, "sessions": sessions, "roles": roles,
        "app": app, "cfg": cfg, "limiter": limiter, "clock": clock,
    }

    pg.drop_database(TEST_DB)


def _code_for(secret, offset_windows=0):
    return pyotp.TOTP(secret).at(int(time.time()) + offset_windows * 30)


def _complete_first_setup(ctx):
    client, users, totp = ctx["client"], ctx["users"], ctx["totp"]
    # GET renders the QR setup page for the bootstrap superuser.
    r = client.get("/auth/setup")
    assert r.status_code == 200
    assert "Confirm Setup" in r.text
    user = users.get_user_by_username(BOOTSTRAP_USERNAME)
    secret = totp.get_existing_secret(user["id"])
    # POST a valid code -> activated superuser + session cookie.
    r = client.post("/auth/setup", data={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 303
    assert r.headers["location"] == "/dashboard"
    assert COOKIE in r.cookies
    return user, secret, r.cookies[COOKIE]


# ---------------------------------------------------------------- cap-008/013

def test_tables_created_and_secret_encrypted(ctx):
    user, secret, _ = _complete_first_setup(ctx)
    row = ctx["db"].query_one(
        "SELECT auth_method, credential_data FROM user_credentials WHERE user_id=%s",
        (user["id"],),
    )
    assert row["auth_method"] == "totp"
    enc = row["credential_data"]["totp_secret_enc"]
    assert enc and enc != secret  # ciphertext, not the base32 secret


# -------------------------------------------------------------------- cap-009

def test_first_setup_creates_superuser(ctx):
    user, _, _ = _complete_first_setup(ctx)
    fresh = ctx["users"].get_user_by_username(BOOTSTRAP_USERNAME)
    assert fresh["is_superuser"] and fresh["is_active"]


def test_setup_invalid_code_stays_on_page(ctx):
    ctx["client"].get("/auth/setup")
    r = ctx["client"].post("/auth/setup", data={"code": "000000"})
    assert r.status_code == 400
    assert "Invalid code" in r.text


def test_setup_after_users_exist_redirects_to_login(ctx):
    _complete_first_setup(ctx)
    ctx["client"].cookies.clear()
    r = ctx["client"].get("/auth/setup")
    assert r.status_code == 303 and r.headers["location"] == "/auth/login"


# -------------------------------------------------------------------- cap-010

def test_login_with_valid_code(ctx):
    _user, secret, _ = _complete_first_setup(ctx)
    ctx["client"].cookies.clear()
    # Next-window code so it isn't a replay of the setup window.
    r = ctx["client"].post("/auth/login",
                           data={"username": BOOTSTRAP_USERNAME,
                                 "code": _code_for(secret, 1)})
    assert r.status_code == 303
    assert COOKIE in r.cookies


def test_login_unknown_user_rejected(ctx):
    _complete_first_setup(ctx)
    ctx["client"].cookies.clear()
    r = ctx["client"].post("/auth/login",
                           data={"username": "nobody", "code": "123456"})
    assert r.status_code == 401
    assert COOKIE not in r.cookies


# ---------------------------------------------------------------- cap-011/012

def test_verify_with_and_without_session(ctx):
    _user, _secret, token = _complete_first_setup(ctx)
    # Valid session for an App (named by Caddy) -> 200 with headers.
    r = ctx["client"].get("/auth/verify",
                          headers={"X-Latarnia-App": "my_app"},
                          cookies={COOKIE: token})
    assert r.status_code == 200
    assert r.headers["X-Latarnia-Is-Super"] == "true"
    assert r.headers["X-Latarnia-App-Role"] == "full"  # superuser
    assert r.headers["X-Latarnia-User"]
    # No cookie -> 401.
    ctx["client"].cookies.clear()
    assert ctx["client"].get("/auth/verify").status_code == 401


def _member_session(ctx, username="carol"):
    """An active non-superuser with a live session cookie."""
    user, _ = ctx["users"].create_user(username)
    ctx["users"].activate_user(user["id"])
    return user, ctx["sessions"].create_session(user["id"])


def _verify(ctx, token, app=None, extra=None):
    """GET /auth/verify as Caddy does: `X-Latarnia-App` names the App (or is absent)."""
    headers = dict(extra or {})
    if app is not None:
        headers["X-Latarnia-App"] = app
    ctx["client"].cookies.clear()
    return ctx["client"].get("/auth/verify", headers=headers, cookies={COOKIE: token})


def test_verify_rejects_role_none_on_app(ctx):
    # t23-001: role `none` on the App -> 403, plain body, no identity headers.
    _user, token = _member_session(ctx)
    r = _verify(ctx, token, "my_app")
    assert r.status_code == 403
    assert r.text == "No access to this app"
    assert not [h for h in r.headers if h.lower().startswith("x-latarnia-")]


def test_verify_allows_granted_role_on_app(ctx):
    # t23-002: same user once granted `webUI-low` -> 200 with the role header.
    user, token = _member_session(ctx)
    assert _verify(ctx, token, "my_app").status_code == 403
    ctx["roles"].set_role(user["id"], "my_app", "webUI-low", granted_by=user["id"])
    r = _verify(ctx, token, "my_app")
    assert r.status_code == 200
    assert r.headers["X-Latarnia-App-Role"] == "webUI-low"
    assert r.headers["X-Latarnia-Is-Super"] == "false"
    # A role on another App does not open this one.
    assert _verify(ctx, token, "other_app").status_code == 403


def test_verify_superuser_gets_full_on_app(ctx):
    # t23-003
    _user, _secret, token = _complete_first_setup(ctx)
    r = _verify(ctx, token, "my_app")
    assert r.status_code == 200
    assert r.headers["X-Latarnia-App-Role"] == "full"
    assert r.headers["X-Latarnia-Is-Super"] == "true"


def test_verify_without_app_header_unaffected_by_role_none(ctx):
    # t23-004: no X-Latarnia-App (dashboard, /docs, ...) -> 200 for a user with no roles.
    _user, token = _member_session(ctx)
    r = _verify(ctx, token)
    assert r.status_code == 200
    assert r.headers["X-Latarnia-App-Role"] == "none"
    assert r.headers["X-Latarnia-Is-Super"] == "false"
    # An empty header is the same as no header.
    assert _verify(ctx, token, "").status_code == 200


def test_verify_does_not_read_the_uri(ctx):
    # t23-004: an App path in X-Forwarded-Uri without X-Latarnia-App is not an
    # App check — verify reads the App only from X-Latarnia-App.
    _user, token = _member_session(ctx)
    r = _verify(ctx, token, extra={"X-Forwarded-Uri": "/apps/my_app/page"})
    assert r.status_code == 200
    assert r.headers["X-Latarnia-App-Role"] == "none"
    # ...and a non-App URI does not lift the check when Caddy names the App.
    r = _verify(ctx, token, "my_app", extra={"X-Forwarded-Uri": "/dashboard"})
    assert r.status_code == 403


def test_verify_without_cookie_is_401_for_app(ctx):
    # t23-005
    ctx["client"].cookies.clear()
    r = ctx["client"].get("/auth/verify", headers={"X-Latarnia-App": "my_app"})
    assert r.status_code == 401


def test_logout_invalidates_session(ctx):
    _user, _secret, token = _complete_first_setup(ctx)
    assert ctx["client"].get("/auth/verify", cookies={COOKIE: token}).status_code == 200
    ctx["client"].request("DELETE", "/auth/session", cookies={COOKIE: token})
    ctx["client"].cookies.clear()
    assert ctx["client"].get("/auth/verify", cookies={COOKIE: token}).status_code == 401


# -------------------------------------------------------------------- cap-024

def test_user_management_lifecycle(ctx):
    client, users, totp = ctx["client"], ctx["users"], ctx["totp"]
    admin, _secret, admin_token = _complete_first_setup(ctx)

    # Superuser invites a new user -> setup_url with token.
    client.cookies.clear()
    r = client.post("/api/auth/users", json={"username": "bob"},
                    cookies={COOKIE: admin_token})
    assert r.status_code == 200
    setup_url = r.json()["setup_url"]
    token = setup_url.split("token=")[1]

    # List shows both users (superuser only).
    client.cookies.clear()
    r = client.get("/api/auth/users", cookies={COOKIE: admin_token})
    assert r.status_code == 200
    names = {u["username"] for u in r.json()["users"]}
    assert {"admin", "bob"} <= names

    # Bob completes enrollment via the setup token.
    client.cookies.clear()
    r = client.get(f"/auth/setup?token={token}")
    assert r.status_code == 200 and "Confirm Setup" in r.text
    bob = users.get_user_by_username("bob")
    bob_secret = totp.get_existing_secret(bob["id"])
    r = client.post(f"/auth/setup?token={token}",
                    data={"code": pyotp.TOTP(bob_secret).now()})
    assert r.status_code == 303
    bob_token = r.cookies[COOKIE]

    # Setup token is single-use.
    client.cookies.clear()
    assert client.get(f"/auth/setup?token={token}").status_code == 400

    # Non-superuser (bob) cannot manage users.
    client.cookies.clear()
    r = client.post("/api/auth/users", json={"username": "carol"},
                    cookies={COOKIE: bob_token})
    assert r.status_code == 403

    # Hard-delete self is refused (409) — deactivate_moved_route guard.
    client.cookies.clear()
    r = client.request("DELETE", f"/api/auth/users/{admin['id']}",
                       cookies={COOKIE: admin_token})
    assert r.status_code == 409

    # Superuser deactivates bob via the new /deactivate route.
    client.cookies.clear()
    r = client.post(f"/api/auth/users/{bob['id']}/deactivate",
                    cookies={COOKIE: admin_token})
    assert r.status_code == 200
    # Bob's session is now invalid.
    client.cookies.clear()
    assert client.get("/auth/verify", cookies={COOKIE: bob_token}).status_code == 401


# -------------------------------------------------------- P-0010 cap-006/007/008

def _enroll_user(ctx, username, admin_token):
    """Helper: create and fully enroll a new user. Returns (user_row, secret, session_token)."""
    client, users, totp = ctx["client"], ctx["users"], ctx["totp"]
    client.cookies.clear()
    r = client.post("/api/auth/users", json={"username": username},
                    cookies={COOKIE: admin_token})
    assert r.status_code == 200
    setup_token = r.json()["setup_url"].split("token=")[1]
    client.cookies.clear()
    # The TOTP secret is provisioned lazily when the QR setup page renders, so
    # the GET is required before the secret can be read (same as cap-024 above).
    assert client.get(f"/auth/setup?token={setup_token}").status_code == 200
    user = users.get_user_by_username(username)
    secret = totp.get_existing_secret(user["id"])
    r = client.post(f"/auth/setup?token={setup_token}",
                    data={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 303
    return users.get_user_by_username(username), secret, r.cookies[COOKIE]


def test_hard_delete_removes_user(ctx):
    client = ctx["client"]
    admin, _, admin_token = _complete_first_setup(ctx)
    bob, _, bob_token = _enroll_user(ctx, "bob", admin_token)

    # Hard-delete bob.
    client.cookies.clear()
    r = client.request("DELETE", f"/api/auth/users/{bob['id']}",
                       cookies={COOKIE: admin_token})
    assert r.status_code == 200

    # Bob's row is gone.
    assert ctx["users"].get_user_by_username("bob") is None

    # Bob's session is now invalid (CASCADE removed sessions).
    client.cookies.clear()
    assert client.get("/auth/verify", cookies={COOKIE: bob_token}).status_code == 401


def test_hard_delete_self_forbidden(ctx):
    client = ctx["client"]
    admin, _, admin_token = _complete_first_setup(ctx)
    client.cookies.clear()
    r = client.request("DELETE", f"/api/auth/users/{admin['id']}",
                       cookies={COOKIE: admin_token})
    assert r.status_code == 409
    assert ctx["users"].get_user_by_username("admin") is not None


def test_reactivate_user(ctx):
    client = ctx["client"]
    admin, _, admin_token = _complete_first_setup(ctx)
    bob, bob_secret, bob_token = _enroll_user(ctx, "bob", admin_token)

    # Deactivate bob.
    client.cookies.clear()
    client.post(f"/api/auth/users/{bob['id']}/deactivate",
                cookies={COOKIE: admin_token})

    # Re-activate bob.
    client.cookies.clear()
    r = client.post(f"/api/auth/users/{bob['id']}/activate",
                    cookies={COOKIE: admin_token})
    assert r.status_code == 200
    fresh = ctx["users"].get_user_by_username("bob")
    assert fresh["is_active"] is True


def test_reactivate_without_credential_rejected(ctx):
    client, users = ctx["client"], ctx["users"]
    admin, _, admin_token = _complete_first_setup(ctx)

    # Create a user but do NOT complete enrollment (no TOTP credential).
    client.cookies.clear()
    r = client.post("/api/auth/users", json={"username": "ghost"},
                    cookies={COOKIE: admin_token})
    ghost = users.get_user_by_username("ghost")

    # Attempt to activate a user with no credential.
    client.cookies.clear()
    r = client.post(f"/api/auth/users/{ghost['id']}/activate",
                    cookies={COOKIE: admin_token})
    assert r.status_code == 409


def test_reissue_setup_token(ctx):
    client = ctx["client"]
    admin, _, admin_token = _complete_first_setup(ctx)
    bob, old_secret, _ = _enroll_user(ctx, "bob", admin_token)

    # Re-issue setup for bob.
    client.cookies.clear()
    r = client.post(f"/api/auth/users/{bob['id']}/setup-token",
                    cookies={COOKIE: admin_token})
    assert r.status_code == 200
    new_setup_url = r.json()["setup_url"]
    assert "token=" in new_setup_url

    # Bob is now inactive.
    fresh = ctx["users"].get_user_by_username("bob")
    assert fresh["is_active"] is False

    # Old TOTP credential is gone.
    assert ctx["totp"].get_existing_secret(bob["id"]) is None

    # Complete re-enrollment with the new setup token.
    new_token = new_setup_url.split("token=")[1]
    client.cookies.clear()
    r = client.get(f"/auth/setup?token={new_token}")
    assert r.status_code == 200
    # The new secret must differ from the old one.
    new_secret = ctx["totp"].get_existing_secret(bob["id"])
    assert new_secret is not None
    assert new_secret != old_secret

    client.cookies.clear()
    r = client.post(f"/auth/setup?token={new_token}",
                    data={"code": pyotp.TOTP(new_secret).now()})
    assert r.status_code == 303
    # Bob is now active again.
    assert ctx["users"].get_user_by_username("bob")["is_active"] is True


# ------------------------------------------------------- T-0031 login limit

IP_A, IP_B, IP_C = "203.0.113.1", "203.0.113.2", "203.0.113.3"
IP_WINDOW = 15 * 60  # login_ip_window_minutes default, in seconds
AUDIT = "latarnia.auth.audit"
BLOCKED_MSG = "Too many attempts. Try again later."


def _at(ctx, ip):
    """A client that reaches the app from `ip`."""
    return TestClient(ctx["app"], follow_redirects=False, client=(ip, 50000))


def _login(client, username, code, **params):
    path = "/auth/login"
    if params:
        path += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    return client.post(path, data={"username": username, "code": code})


def _wrong_code(secret, preferred="000000"):
    """A code that is valid in none of the windows the provider accepts."""
    valid = {_code_for(secret, o) for o in (-1, 0, 1)}
    return next(c for c in (preferred, "111111", "222222") if c not in valid)


def _good_code(ctx, user, secret):
    """A valid, unused code. Rewinds the replay marker first, so the same user
    can log in more than once in one test (the clock for TOTP is real time)."""
    ctx["db"].execute(
        "UPDATE user_credentials SET credential_data = "
        "jsonb_set(credential_data, '{last_totp_window}', '0'::jsonb) "
        "WHERE user_id = %s AND auth_method = 'totp'", (user["id"],))
    return _code_for(secret)


def _last_window(ctx, user):
    row = ctx["db"].query_one(
        "SELECT credential_data FROM user_credentials "
        "WHERE user_id = %s AND auth_method = 'totp'", (user["id"],))
    return row["credential_data"]["last_totp_window"]


def _fail(ctx, ip, secret, n, username="admin"):
    """`n` wrong codes for `username` from `ip`; every one must be a plain 401."""
    client = _at(ctx, ip)
    for _ in range(n):
        assert _login(client, username, _wrong_code(secret)).status_code == 401


def _audit_lines(caplog):
    """The audit lines caplog holds. T-0035: the audit logger is always at INFO, so
    caplog holds the lines of the whole test, not only those of the `at_level`
    block: a test that asserts the exact lines calls `caplog.clear()` where its
    window starts."""
    return [r.getMessage() for r in caplog.records if r.name == AUDIT]


def test_ip_blocked_after_five_failures(ctx):
    user, secret, _ = _complete_first_setup(ctx)
    _fail(ctx, IP_A, secret, 5)
    r = _login(_at(ctx, IP_A), "admin", _good_code(ctx, user, secret))
    assert r.status_code == 429
    assert BLOCKED_MSG in r.text
    assert r.headers["Retry-After"] == str(IP_WINDOW)
    assert COOKIE not in r.cookies


def test_ip_unblocked_after_window(ctx):
    user, secret, _ = _complete_first_setup(ctx)
    _fail(ctx, IP_A, secret, 5)
    ctx["clock"].advance(IP_WINDOW + 1)
    r = _login(_at(ctx, IP_A), "admin", _good_code(ctx, user, secret))
    assert r.status_code == 303
    assert COOKIE in r.cookies


def test_other_ip_not_affected(ctx):
    user, secret, _ = _complete_first_setup(ctx)
    _fail(ctx, IP_A, secret, 5)
    r = _login(_at(ctx, IP_B), "admin", _good_code(ctx, user, secret))
    assert r.status_code == 303


def test_user_blocked_across_ips(ctx, caplog):
    user, secret, _ = _complete_first_setup(ctx)
    for n in range(5):
        _fail(ctx, f"198.51.100.{n}", secret, 4)
    with caplog.at_level(logging.INFO, logger=AUDIT):
        r = _login(_at(ctx, IP_C), "admin", _good_code(ctx, user, secret))
    assert r.status_code == 429
    assert COOKIE not in r.cookies
    assert _audit_lines(caplog)[-1].startswith(
        f"auth_event=login result=blocked reason=user user=admin ip={IP_C} "
        f"retry_after=")


def test_single_ip_cannot_lock_out_known_ip(ctx):
    user, secret, _ = _complete_first_setup(ctx)
    assert _login(_at(ctx, IP_B), "admin", _good_code(ctx, user, secret)).status_code == 303
    for _ in range(4):
        _fail(ctx, IP_A, secret, 5)
        ctx["clock"].advance(IP_WINDOW + 1)
    assert _login(_at(ctx, IP_B), "admin", _good_code(ctx, user, secret)).status_code == 303
    assert _login(_at(ctx, IP_C), "admin", _good_code(ctx, user, secret)).status_code == 429


def test_known_ip_is_per_username(ctx):
    admin, admin_secret, admin_token = _complete_first_setup(ctx)
    carol, carol_secret, _ = _enroll_user(ctx, "carol", admin_token)
    assert _login(_at(ctx, IP_B), "carol",
                  _good_code(ctx, carol, carol_secret)).status_code == 303
    for n in range(5):
        _fail(ctx, f"198.51.100.{n}", admin_secret, 4)
    r = _login(_at(ctx, IP_B), "admin", _good_code(ctx, admin, admin_secret))
    assert r.status_code == 429


def test_known_ip_still_has_ip_limit(ctx, caplog):
    user, secret, _ = _complete_first_setup(ctx)
    assert _login(_at(ctx, IP_B), "admin", _good_code(ctx, user, secret)).status_code == 303
    _fail(ctx, IP_B, secret, 5)
    with caplog.at_level(logging.INFO, logger=AUDIT):
        r = _login(_at(ctx, IP_B), "admin", _good_code(ctx, user, secret))
    assert r.status_code == 429
    assert _audit_lines(caplog)[-1] == (
        f"auth_event=login result=blocked reason=ip user=admin ip={IP_B} "
        f"retry_after={IP_WINDOW}")


def test_setup_marks_ip_known(ctx):
    _admin, _secret, admin_token = _complete_first_setup(ctx)
    client = ctx["client"]
    client.cookies.clear()
    r = client.post("/api/auth/users", json={"username": "carol"},
                    cookies={COOKIE: admin_token})
    setup_token = r.json()["setup_url"].split("token=")[1]
    # Carol completes setup from IP B.
    at_b = _at(ctx, IP_B)
    assert at_b.get(f"/auth/setup?token={setup_token}").status_code == 200
    carol = ctx["users"].get_user_by_username("carol")
    secret = ctx["totp"].get_existing_secret(carol["id"])
    r = at_b.post(f"/auth/setup?token={setup_token}",
                  data={"code": _code_for(secret)})
    assert r.status_code == 303
    for n in range(5):
        _fail(ctx, f"198.51.100.{n}", secret, 4, username="carol")
    assert _login(_at(ctx, IP_C), "carol",
                  _good_code(ctx, carol, secret)).status_code == 429
    assert _login(at_b, "carol", _good_code(ctx, carol, secret)).status_code == 303


def test_username_variants_share_counter(ctx):
    _user, secret, _ = _complete_first_setup(ctx)
    client = _at(ctx, IP_A)
    for variant in ("Admin", "ADMIN", " admin "):
        assert _login(client, variant, _wrong_code(secret)).status_code == 401
    assert list(ctx["limiter"]._user_failures) == ["admin"]
    assert len(ctx["limiter"]._user_failures["admin"]) == 3


def test_unknown_user_same_response(ctx):
    _user, secret, _ = _complete_first_setup(ctx)

    def six(ip, username):
        client = _at(ctx, ip)
        return [_login(client, username, _wrong_code(secret)) for _ in range(6)]

    unknown, existing = six(IP_A, "nobody"), six(IP_B, "admin")
    assert [r.status_code for r in unknown] == [401] * 5 + [429]
    assert [r.status_code for r in existing] == [r.status_code for r in unknown]
    assert [r.text for r in existing] == [r.text for r in unknown]
    assert "Invalid username or code." in unknown[0].text
    assert BLOCKED_MSG in unknown[5].text


def test_blocked_attempt_not_counted(ctx):
    _user, secret, _ = _complete_first_setup(ctx)
    _fail(ctx, IP_A, secret, 5)
    client = _at(ctx, IP_A)
    waits = []
    for _ in range(3):
        for _ in range(6):  # more than the maximum: counted, they would reset the wait
            r = _login(client, "admin", _wrong_code(secret))
            assert r.status_code == 429
            waits.append(int(r.headers["Retry-After"]))
        ctx["clock"].advance(100)
    assert waits == [900] * 6 + [800] * 6 + [700] * 6
    assert len(ctx["limiter"]._user_failures["admin"]) == 5


def test_blocked_attempt_keeps_code_usable(ctx):
    user, secret, _ = _complete_first_setup(ctx)
    _fail(ctx, IP_A, secret, 5)
    code = _good_code(ctx, user, secret)
    before = _last_window(ctx, user)
    assert _login(_at(ctx, IP_A), "admin", code).status_code == 429
    assert _last_window(ctx, user) == before
    # Once the block ends, the very same code still logs in.
    ctx["clock"].advance(IP_WINDOW + 1)
    assert _login(_at(ctx, IP_A), "admin", code).status_code == 303


def test_existing_session_survives_block(ctx):
    _user, secret, token = _complete_first_setup(ctx)
    for n in range(5):
        _fail(ctx, f"198.51.100.{n}", secret, 4)
    assert _login(_at(ctx, IP_C), "admin", _wrong_code(secret)).status_code == 429
    r = _at(ctx, IP_C).get("/auth/verify", cookies={COOKIE: token})
    assert r.status_code == 200


def test_invalid_usernames_share_key(ctx):
    _user, secret, _ = _complete_first_setup(ctx)
    client = _at(ctx, IP_A)
    for filler in ("a", "b"):
        r = _login(client, filler * 100_000, _wrong_code(secret))
        assert r.status_code == 401
    assert list(ctx["limiter"]._user_failures) == ["<invalid>"]
    assert len(ctx["limiter"]._user_failures["<invalid>"]) == 2


def _login_surrogate(client, code):
    """Log in as a lone surrogate. A urlencoded form cannot carry one; a
    multipart form that names its own charset can."""
    body = "".join(
        f'--b\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'
        for field, value in (("username", r"\ud800"), ("code", code))) + "--b--\r\n"
    return client.post("/auth/login", content=body.encode("ascii"), headers={
        "Content-Type": "multipart/form-data; boundary=b; charset=unicode_escape"})


@pytest.mark.parametrize("attempt", [
    pytest.param(lambda client, code: _login(client, "x\x00", code), id="nul"),
    pytest.param(_login_surrogate, id="lone_surrogate"),
])
def test_username_postgres_rejects_is_a_normal_failure(ctx, caplog, attempt):
    _user, secret, _ = _complete_first_setup(ctx)
    code = _wrong_code(secret)
    normal = _login(_at(ctx, IP_B), "nobody", code)
    client = _at(ctx, IP_A)
    with caplog.at_level(logging.INFO, logger=AUDIT):
        caplog.clear()
        responses = [attempt(client, code) for _ in range(6)]
    assert [r.status_code for r in responses] == [401] * 5 + [429]
    assert {r.text for r in responses[:5]} == {normal.text}
    assert BLOCKED_MSG in responses[5].text
    assert _audit_lines(caplog) == [
        f"auth_event=login result=failed reason=unknown_user user=<invalid> ip={IP_A}"
    ] * 5 + [
        f"auth_event=login result=blocked reason=ip user=<invalid> ip={IP_A} "
        f"retry_after={IP_WINDOW}"]
    assert len(ctx["limiter"]._ip_failures[IP_A]) == 5
    assert len(ctx["limiter"]._user_failures["<invalid>"]) == 5


def test_default_limiter_built_from_config(ctx):
    # No `login_limiter`: the router builds one from `config.auth`.
    user, secret, _ = _complete_first_setup(ctx)
    ctx["cfg"].config.auth.login_ip_max_failures = 2
    app = FastAPI()
    app.include_router(build_auth_router(
        ctx["db"], ctx["users"], ctx["sessions"], ctx["totp"], ctx["cfg"]))
    client = TestClient(app, follow_redirects=False, client=(IP_A, 50000))
    statuses = [_login(client, "admin", _wrong_code(secret)).status_code
                for _ in range(3)]
    assert statuses == [401, 401, 429]


# ------------------------------------------------------------- T-0031 audit

def test_audit_ok(ctx, caplog):
    user, secret, _ = _complete_first_setup(ctx)
    with caplog.at_level(logging.INFO, logger=AUDIT):
        caplog.clear()
        r = _login(_at(ctx, "203.0.113.7"), "Admin ", _good_code(ctx, user, secret))
    assert r.status_code == 303
    assert _audit_lines(caplog) == [
        f"auth_event=login result=ok user=admin user_id={user['id']} ip=203.0.113.7"]


def test_audit_failed_reasons(ctx, caplog):
    _user, secret, admin_token = _complete_first_setup(ctx)
    # `ghost` is invited but has not completed setup: inactive.
    ctx["client"].post("/api/auth/users", json={"username": "ghost"},
                       cookies={COOKIE: admin_token})
    client = _at(ctx, "203.0.113.7")
    code = _wrong_code(secret)
    with caplog.at_level(logging.INFO, logger=AUDIT):
        caplog.clear()
        responses = [_login(client, name, code)
                     for name in ("nobody", "ghost", "admin")]
    assert _audit_lines(caplog) == [
        "auth_event=login result=failed reason=unknown_user user=nobody ip=203.0.113.7",
        "auth_event=login result=failed reason=inactive_user user=ghost ip=203.0.113.7",
        "auth_event=login result=failed reason=bad_code user=admin ip=203.0.113.7",
    ]
    assert {r.status_code for r in responses} == {401}
    assert len({r.text for r in responses}) == 1
    assert "reason" not in responses[0].text and "bad_code" not in responses[0].text


def test_audit_setup(ctx, caplog):
    _admin, _secret, admin_token = _complete_first_setup(ctx)
    client = ctx["client"]
    client.cookies.clear()
    r = client.post("/api/auth/users", json={"username": "carol"},
                    cookies={COOKIE: admin_token})
    setup_token = r.json()["setup_url"].split("token=")[1]
    at = _at(ctx, "203.0.113.7")
    assert at.get(f"/auth/setup?token={setup_token}").status_code == 200
    carol = ctx["users"].get_user_by_username("carol")
    secret = ctx["totp"].get_existing_secret(carol["id"])
    with caplog.at_level(logging.INFO, logger=AUDIT):
        caplog.clear()
        bad = at.post(f"/auth/setup?token={setup_token}",
                      data={"code": _wrong_code(secret)})
        ok = at.post(f"/auth/setup?token={setup_token}",
                     data={"code": _code_for(secret)})
        unknown = at.post("/auth/setup?token=not-a-real-token",
                          data={"code": "123456"})
    assert (bad.status_code, ok.status_code, unknown.status_code) == (400, 303, 400)
    assert _audit_lines(caplog) == [
        "auth_event=setup result=failed reason=bad_code user=carol ip=203.0.113.7",
        f"auth_event=setup result=ok user=carol user_id={carol['id']} ip=203.0.113.7",
        "auth_event=setup result=failed reason=invalid_token user=- ip=203.0.113.7",
    ]
    for line in _audit_lines(caplog):
        assert setup_token not in line and "not-a-real-token" not in line


def test_setup_token_with_nul_is_invalid(ctx, caplog):
    _complete_first_setup(ctx)
    client = _at(ctx, IP_A)
    with caplog.at_level(logging.INFO, logger=AUDIT):
        caplog.clear()
        shown = client.get("/auth/setup?token=a%00b")
        posted = client.post("/auth/setup?token=a%00b", data={"code": "123456"})
    for r in (shown, posted):
        assert r.status_code == 400
        assert "Invalid or expired setup link." in r.text
    # Only the POST is an attempt.
    assert _audit_lines(caplog) == [
        f"auth_event=setup result=failed reason=invalid_token user=- ip={IP_A}"]


def test_audit_setup_without_token_after_setup_writes_no_line(ctx, caplog):
    _complete_first_setup(ctx)
    with caplog.at_level(logging.INFO, logger=AUDIT):
        caplog.clear()
        r = _at(ctx, IP_A).post("/auth/setup", data={"code": "123456"})
    assert r.status_code == 303 and r.headers["location"] == "/auth/login"
    assert _audit_lines(caplog) == []


def test_audit_no_injection(ctx, caplog):
    _user, secret, _ = _complete_first_setup(ctx)
    with caplog.at_level(logging.INFO, logger=AUDIT):
        caplog.clear()
        r = _login(_at(ctx, "203.0.113.7"), "x\nauth_event=login result=ok",
                   _wrong_code(secret))
    assert r.status_code == 401
    lines = _audit_lines(caplog)
    assert lines == [
        "auth_event=login result=failed reason=unknown_user user=<invalid> "
        "ip=203.0.113.7"]
    assert "\n" not in lines[0]


def test_audit_never_logs_code(ctx, caplog):
    _user, secret, _ = _complete_first_setup(ctx)
    code = _wrong_code(secret, preferred="482913")
    with caplog.at_level(logging.DEBUG):
        assert _login(_at(ctx, IP_A), "admin", code).status_code == 401
    assert _audit_lines(caplog)
    assert all(code not in r.getMessage() for r in caplog.records)


# ------------------------------------------------------ T-0035 audit line level
#
# These tests set the real level of the root logger (what `logging.level` does in
# `setup_logging()`) and read from a handler on the root logger, as the console
# and `latarnia-main.log` handlers do. They never touch the audit logger: a
# handler on it, or a level set on it, would pass without the fix.

class _RootRecords(logging.Handler):
    """A handler on the root logger with no level of its own."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


@contextlib.contextmanager
def _root_at(level):
    """The root logger at `level`, with a handler on it. State restored on exit."""
    root = logging.getLogger()
    handler = _RootRecords()
    saved = root.level
    root.addHandler(handler)
    root.setLevel(level)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(saved)


def _audit_records(handler):
    return [r for r in handler.records if r.name == AUDIT]


def _login_attempts(ctx, user, secret):
    """A failed, a successful and a blocked login (the blocked one after five
    failures from IP_C). Returns the audit lines they must write, in order."""
    failed = _login(_at(ctx, IP_A), "admin", _wrong_code(secret))
    ok = _login(_at(ctx, IP_B), "admin", _good_code(ctx, user, secret))
    _fail(ctx, IP_C, secret, 5)
    blocked = _login(_at(ctx, IP_C), "admin", _good_code(ctx, user, secret))
    assert (failed.status_code, ok.status_code, blocked.status_code) == (401, 303, 429)
    return [
        f"auth_event=login result=failed reason=bad_code user=admin ip={IP_A}",
        f"auth_event=login result=ok user=admin user_id={user['id']} ip={IP_B}",
        *[f"auth_event=login result=failed reason=bad_code user=admin ip={IP_C}"] * 5,
        f"auth_event=login result=blocked reason=ip user=admin ip={IP_C} "
        f"retry_after={IP_WINDOW}",
    ]


def _setup_link(ctx, admin_token, username):
    """Invite `username`. Returns (setup token, TOTP secret) once the setup page
    has been shown, which is what provisions the secret."""
    r = ctx["client"].post("/api/auth/users", json={"username": username},
                           cookies={COOKIE: admin_token})
    setup_token = r.json()["setup_url"].split("token=")[1]
    ctx["client"].cookies.clear()
    assert _at(ctx, IP_A).get(f"/auth/setup?token={setup_token}").status_code == 200
    user = ctx["users"].get_user_by_username(username)
    return setup_token, ctx["totp"].get_existing_secret(user["id"])


@pytest.mark.parametrize("level", [logging.WARNING, logging.ERROR],
                         ids=["root-warning", "root-error"])
def test_audit_login_lines_whatever_the_root_level(ctx, level):  # t35-001, t35-002
    user, secret, _ = _complete_first_setup(ctx)
    with _root_at(level) as handler:
        want = _login_attempts(ctx, user, secret)
    records = _audit_records(handler)
    assert [r.getMessage() for r in records] == want
    assert {r.levelno for r in records} == {logging.INFO}


def test_audit_setup_lines_at_root_warning(ctx):  # t35-003
    _admin, _secret, admin_token = _complete_first_setup(ctx)
    setup_token, secret = _setup_link(ctx, admin_token, "carol")
    carol = ctx["users"].get_user_by_username("carol")
    at = _at(ctx, IP_A)
    with _root_at(logging.WARNING) as handler:
        invalid = at.post("/auth/setup?token=not-a-real-token", data={"code": "123456"})
        valid = at.post(f"/auth/setup?token={setup_token}",
                        data={"code": _code_for(secret)})
    assert (invalid.status_code, valid.status_code) == (400, 303)
    records = _audit_records(handler)
    assert [r.getMessage() for r in records] == [
        f"auth_event=setup result=failed reason=invalid_token user=- ip={IP_A}",
        f"auth_event=setup result=ok user=carol user_id={carol['id']} ip={IP_A}",
    ]
    assert {r.levelno for r in records} == {logging.INFO}


def test_audit_is_the_only_info_line_at_root_warning(ctx):  # t35-004
    user, secret, _ = _complete_first_setup(ctx)

    def other_info(handler):
        return [r for r in handler.records if r.name.startswith("latarnia.")
                and r.name != AUDIT and r.levelno < logging.WARNING]

    with _root_at(logging.WARNING) as handler:
        r = _login(_at(ctx, IP_A), "admin", _good_code(ctx, user, secret))
    assert r.status_code == 303
    assert len(_audit_records(handler)) == 1
    assert other_info(handler) == []
    # Control: at INFO the same login does write another INFO line
    # ("Created session for user ..."), so the assertion above can fail.
    with _root_at(logging.INFO) as handler:
        _login(_at(ctx, IP_A), "admin", _good_code(ctx, user, secret))
    assert any("Created session for user" in r.getMessage() for r in other_info(handler))


def test_audit_lines_written_once_at_root_info(ctx):  # t35-005
    user, secret, admin_token = _complete_first_setup(ctx)
    setup_token, carol_secret = _setup_link(ctx, admin_token, "carol")
    carol = ctx["users"].get_user_by_username("carol")
    with _root_at(logging.INFO) as handler:
        want = _login_attempts(ctx, user, secret)
        at = _at(ctx, IP_A)
        at.post("/auth/setup?token=not-a-real-token", data={"code": "123456"})
        at.post(f"/auth/setup?token={setup_token}",
                data={"code": _code_for(carol_secret)})
    want += [
        f"auth_event=setup result=failed reason=invalid_token user=- ip={IP_A}",
        f"auth_event=setup result=ok user=carol user_id={carol['id']} ip={IP_A}",
    ]
    assert [r.getMessage() for r in _audit_records(handler)] == want
