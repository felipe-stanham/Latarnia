"""
Unit tests for T-0030 — `MachineTokenStore.authorize` caps a token at its owner's
current role, and the MCP Gateway reads those capped claims. No Postgres: the DB,
UserStore and RoleStore are in-memory fakes; JWT signing is real.
"""
import copy
from datetime import datetime, timezone

from latarnia.auth.jwt_auth import JWTAuth
from latarnia.auth.tokens import MachineTokenStore
from latarnia.managers.mcp_gateway import MCPGateway

OWNER_ID = "11111111-1111-1111-1111-111111111111"


class FakeDB:
    """Only what `MachineTokenStore.is_active` needs: one `machine_tokens` lookup."""

    def __init__(self):
        self.revoked_at = None  # None -> active
        self.known = True       # False -> no row for the hash

    def query_one(self, sql, params=()):
        if not self.known:
            return None
        return {"revoked_at": self.revoked_at}


class FakeUsers:
    def __init__(self, user):
        self.user = user

    def get_user_by_id(self, user_id):
        return self.user


class FakeRoles:
    def __init__(self, roles):
        self.roles = roles
        self.queries = 0  # number of role queries made

    def get_all_roles(self, user_id):
        self.queries += 1
        return dict(self.roles)


def _owner(is_superuser=False, is_active=True):
    return {"id": OWNER_ID, "is_superuser": is_superuser, "is_active": is_active}


def _store(owner=None, roles=None, db=None):
    jwt_auth = JWTAuth(lambda: "unit-test-secret-0123456789-abcdefghij")
    store = MachineTokenStore(
        db or FakeDB(), jwt_auth,
        user_store=FakeUsers(owner), role_store=FakeRoles(roles or {}),
    )
    return store, jwt_auth


def _token(jwt_auth, apps, is_super=False):
    return jwt_auth.issue(OWNER_ID, apps, is_super)


def test_caps_each_app_at_owner_current_role():
    store, jwt_auth = _store(_owner(), {"a": "webUI-low", "b": "webUI-full", "c": "none"})
    raw = _token(jwt_auth, {"a": "webUI-med", "b": "webUI-med", "c": "webUI-low", "d": "webUI-low"})
    claims = store.authorize(raw)
    assert claims["apps"] == {"a": "webUI-low", "b": "webUI-med", "c": "none", "d": "none"}
    assert claims["super"] is False
    assert claims["sub"] == OWNER_ID


def test_one_role_query_per_request_regardless_of_app_count():
    store, jwt_auth = _store(_owner(), {"a": "webUI-med", "b": "webUI-low"})
    raw = _token(jwt_auth, {"a": "webUI-med", "b": "webUI-med", "c": "webUI-low", "d": "full"})
    assert store.authorize(raw)["apps"] == {
        "a": "webUI-med", "b": "webUI-low", "c": "none", "d": "none"}
    assert store.roles.queries == 1
    store.authorize(raw)
    assert store.roles.queries == 2  # one more per request, no caching


def test_superuser_owner_makes_no_role_query():
    store, jwt_auth = _store(_owner(is_superuser=True))
    store.authorize(_token(jwt_auth, {"a": "webUI-low", "b": "full"}))
    assert store.roles.queries == 0


def test_superuser_owner_keeps_token_scope_and_super():
    store, jwt_auth = _store(_owner(is_superuser=True))
    claims = store.authorize(_token(jwt_auth, {"a": "webUI-low"}, is_super=True))
    assert claims["super"] is True
    assert claims["apps"] == {"a": "webUI-low"}


def test_super_claim_dropped_when_owner_not_superuser():
    store, jwt_auth = _store(_owner(is_superuser=False), {"a": "webUI-med"})
    claims = store.authorize(_token(jwt_auth, {"a": "webUI-low"}, is_super=True))
    assert claims["super"] is False
    assert claims["apps"] == {"a": "webUI-low"}


def test_super_is_never_granted_to_a_non_super_token():
    store, jwt_auth = _store(_owner(is_superuser=True))
    assert store.authorize(_token(jwt_auth, {}, is_super=False))["super"] is False


def test_owner_missing_or_inactive_rejects():
    store, jwt_auth = _store(owner=None)
    assert store.authorize(_token(jwt_auth, {"a": "full"}, is_super=True)) is None
    store, jwt_auth = _store(_owner(is_active=False))
    assert store.authorize(_token(jwt_auth, {"a": "full"}, is_super=True)) is None


def test_invalid_expired_and_unrecorded_tokens_reject():
    store, jwt_auth = _store(_owner())
    assert store.authorize("not-a-jwt") is None
    assert store.authorize("") is None
    past = datetime(2020, 1, 1, tzinfo=timezone.utc)
    assert store.authorize(jwt_auth.issue(OWNER_ID, {}, False, past)) is None
    other, _ = _store(_owner())
    foreign = JWTAuth(lambda: "some-other-secret-0123456789-abcdefghij").issue(OWNER_ID, {}, False)
    assert other.authorize(foreign) is None
    store.db.known = False
    assert store.authorize(_token(jwt_auth, {})) is None


def test_revoked_token_rejects():
    db = FakeDB()
    store, jwt_auth = _store(_owner(), db=db)
    raw = _token(jwt_auth, {"a": "webUI-low"})
    assert store.authorize(raw) is not None
    db.revoked_at = datetime.now(timezone.utc)
    assert store.authorize(raw) is None


def test_token_without_subject_rejects():
    store, jwt_auth = _store(_owner())
    store.jwt.validate = lambda token: {"apps": {"a": "full"}, "super": True}
    assert store.authorize("anything") is None


def test_unrecognised_or_malformed_claims_fail_closed():
    store, jwt_auth = _store(_owner(is_superuser=True))
    # Unknown role in the token counts as `none`, even for a superuser owner.
    store.jwt.validate = lambda token: {"sub": OWNER_ID, "apps": {"a": "root", "b": ["full"]},
                                         "super": False}
    assert store.authorize("anything")["apps"] == {"a": "none", "b": "none"}
    # `apps` that is not an object grants nothing.
    store.jwt.validate = lambda token: {"sub": OWNER_ID, "apps": ["a"], "super": False}
    assert store.authorize("anything")["apps"] == {}
    store.jwt.validate = lambda token: {"sub": OWNER_ID, "super": False}
    assert store.authorize("anything")["apps"] == {}


def test_decoded_claims_are_not_mutated():
    store, jwt_auth = _store(_owner(is_superuser=False), {"a": "webUI-low"})
    decoded = {"sub": OWNER_ID, "apps": {"a": "webUI-full"}, "super": True, "jti": "x"}
    snapshot = copy.deepcopy(decoded)
    store.jwt.validate = lambda token: decoded
    result = store.authorize("anything")
    assert decoded == snapshot
    assert result is not decoded and result["apps"] is not decoded["apps"]
    assert result["apps"] == {"a": "webUI-low"} and result["super"] is False


# ---------------------------------------------------------------------------
# t30-006: MCPGateway._authorize_scope
# ---------------------------------------------------------------------------

def _scope(raw):
    return {"headers": [(b"authorization", f"Bearer {raw}".encode())]}


def test_gateway_scope_uses_owner_capped_claims():
    roles = {"app_a": "webUI-med"}
    store, jwt_auth = _store(_owner(), roles)
    gateway = MCPGateway(None, None, jwt_auth=jwt_auth, token_store=store)
    scope = _scope(_token(jwt_auth, {"app_a": "webUI-med"}))
    claims = gateway._authorize_scope(scope)
    assert MCPGateway._in_scope(claims, "app_a") is True
    roles["app_a"] = "none"  # the owner loses the role after the token was minted
    claims = gateway._authorize_scope(scope)
    assert MCPGateway._in_scope(claims, "app_a") is False
    assert MCPGateway._role_for_app(claims, "app_a") == "none"


def test_gateway_scope_revoked_token_and_inactive_owner_are_rejected():
    db = FakeDB()
    owner = _owner()
    store, jwt_auth = _store(owner, {"app_a": "webUI-med"}, db=db)
    gateway = MCPGateway(None, None, jwt_auth=jwt_auth, token_store=store)
    scope = _scope(_token(jwt_auth, {"app_a": "webUI-med"}))
    assert gateway._authorize_scope(scope) is not None
    owner["is_active"] = False
    assert gateway._authorize_scope(scope) is None
    owner["is_active"] = True
    db.revoked_at = datetime.now(timezone.utc)
    assert gateway._authorize_scope(scope) is None


def test_gateway_scope_rejects_missing_or_non_bearer_header():
    store, jwt_auth = _store(_owner())
    gateway = MCPGateway(None, None, jwt_auth=jwt_auth, token_store=store)
    assert gateway._authorize_scope({"headers": []}) is None
    assert gateway._authorize_scope({"headers": [(b"authorization", b"Basic abc")]}) is None
    assert gateway._authorize_scope(_scope("garbage")) is None


def test_gateway_scope_without_token_store_keeps_plain_jwt_behaviour():
    jwt_auth = JWTAuth(lambda: "unit-test-secret-0123456789-abcdefghij")
    gateway = MCPGateway(None, None, jwt_auth=jwt_auth, token_store=None)
    raw = _token(jwt_auth, {"app_a": "webUI-low"})
    claims = gateway._authorize_scope(_scope(raw))
    assert claims["apps"] == {"app_a": "webUI-low"}
    assert gateway._authorize_scope(_scope("garbage")) is None
