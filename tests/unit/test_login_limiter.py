"""Unit tests for the failed-login limiter (T-0031): the rules, with an
injected clock and no FastAPI or database."""
import pytest

from latarnia.auth.login_limiter import MAX_KEYS, Block, LoginLimiter
from latarnia.core.config import AuthConfig

IP_WINDOW = 15 * 60
USER_WINDOW = 24 * 3600


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def limiter(clock):
    return LoginLimiter.from_config(AuthConfig(), clock=clock)


def _fail(limiter, ip, username, n=1):
    for _ in range(n):
        limiter.record_failure(ip, username)


# ------------------------------------------------------------------ config

def test_from_config_uses_the_four_limits_in_seconds(clock):
    cfg = AuthConfig(login_ip_max_failures=2, login_ip_window_minutes=3,
                     login_user_max_failures=4, login_user_window_hours=5)
    limiter = LoginLimiter.from_config(cfg, clock=clock)
    _fail(limiter, "1.1.1.1", "a", 2)
    assert limiter.check("1.1.1.1", "b") == Block("ip", 180)
    assert limiter.check("3.3.3.3", "a") is None
    _fail(limiter, "2.2.2.2", "a", 2)
    assert limiter.check("3.3.3.3", "a") == Block("user", 5 * 3600)


def test_defaults_are_the_documented_limits():
    cfg = AuthConfig()
    assert (cfg.login_ip_max_failures, cfg.login_ip_window_minutes,
            cfg.login_user_max_failures, cfg.login_user_window_hours) == (5, 15, 20, 24)


@pytest.mark.parametrize("field", [
    "login_ip_max_failures", "login_ip_window_minutes",
    "login_user_max_failures", "login_user_window_hours"])
def test_config_rejects_zero(field):
    with pytest.raises(ValueError):
        AuthConfig(**{field: 0})


# ---------------------------------------------------------------- IP limit

def test_allowed_below_the_maximum(limiter):
    _fail(limiter, "1.1.1.1", "admin", 4)
    assert limiter.check("1.1.1.1", "admin") is None


def test_ip_blocked_at_the_maximum(limiter):
    _fail(limiter, "1.1.1.1", "admin", 5)
    block = limiter.check("1.1.1.1", "other")
    assert block == Block("ip", IP_WINDOW)
    assert limiter.check("2.2.2.2", "other") is None


def test_ip_unblocked_after_the_window(limiter, clock):
    _fail(limiter, "1.1.1.1", "admin", 5)
    clock.advance(IP_WINDOW - 1)
    assert limiter.check("1.1.1.1", "x") == Block("ip", 1)
    clock.advance(1)
    assert limiter.check("1.1.1.1", "x") is None


def test_window_slides(limiter, clock):
    """The wait ends when the oldest of the counted failures leaves the window."""
    _fail(limiter, "1.1.1.1", "x", 3)
    clock.advance(300)
    _fail(limiter, "1.1.1.1", "x", 2)
    assert limiter.check("1.1.1.1", "x") == Block("ip", IP_WINDOW - 300)
    clock.advance(IP_WINDOW - 300)  # the first three leave, two remain
    assert limiter.check("1.1.1.1", "x") is None
    _fail(limiter, "1.1.1.1", "x", 3)
    assert limiter.check("1.1.1.1", "x") == Block("ip", 300)


def test_retry_after_is_whole_seconds_and_at_least_one(limiter, clock):
    _fail(limiter, "1.1.1.1", "x", 5)
    clock.advance(0.2)
    block = limiter.check("1.1.1.1", "x")
    assert isinstance(block.retry_after, int) and block.retry_after == IP_WINDOW
    clock.advance(IP_WINDOW - 0.2 - 0.0001)
    assert limiter.check("1.1.1.1", "x").retry_after == 1


def test_only_the_last_maximum_failures_are_kept(limiter, clock):
    for _ in range(50):
        limiter.record_failure("1.1.1.1", "x")
        clock.advance(1)
    assert len(limiter._ip_failures["1.1.1.1"]) == 5
    assert len(limiter._user_failures["x"]) == 20
    # The wait follows the oldest counted failure: the fifth from last, 5 s ago.
    assert limiter.check("1.1.1.1", "other") == Block("ip", IP_WINDOW - 5)


# ------------------------------------------------------------- user limit

def test_user_blocked_across_ips(limiter):
    for n in range(5):
        _fail(limiter, f"10.0.0.{n}", "admin", 4)
    assert limiter.check("10.0.0.99", "admin") == Block("user", USER_WINDOW)
    assert limiter.check("10.0.0.99", "carol") is None


def test_known_ip_skips_the_user_limit(limiter):
    limiter.record_success("9.9.9.9", "admin")
    for n in range(5):
        _fail(limiter, f"10.0.0.{n}", "admin", 4)
    assert limiter.check("9.9.9.9", "admin") is None
    assert limiter.check("8.8.8.8", "admin") == Block("user", USER_WINDOW)


def test_known_ip_is_per_username(limiter):
    limiter.record_success("9.9.9.9", "carol")
    for n in range(5):
        _fail(limiter, f"10.0.0.{n}", "admin", 4)
    assert limiter.check("9.9.9.9", "admin") == Block("user", USER_WINDOW)


def test_known_ip_still_has_the_ip_limit(limiter):
    limiter.record_success("9.9.9.9", "admin")
    _fail(limiter, "9.9.9.9", "admin", 5)
    assert limiter.check("9.9.9.9", "admin") == Block("ip", IP_WINDOW)


def test_failure_from_known_ip_counts_for_the_user(limiter):
    limiter.record_success("9.9.9.9", "admin")
    _fail(limiter, "9.9.9.9", "admin", 3)
    assert len(limiter._user_failures["admin"]) == 3


def test_success_resets_no_counter(limiter):
    _fail(limiter, "1.1.1.1", "admin", 5)
    limiter.record_success("1.1.1.1", "admin")
    assert limiter.check("1.1.1.1", "admin") == Block("ip", IP_WINDOW)
    assert len(limiter._user_failures["admin"]) == 5


def test_longer_block_wins(clock):
    # IP window longer than the user window: the IP block is the longer one.
    limiter = LoginLimiter(ip_max_failures=2, ip_window_seconds=1000,
                           user_max_failures=2, user_window_seconds=100,
                           clock=clock)
    _fail(limiter, "1.1.1.1", "admin", 2)
    assert limiter.check("1.1.1.1", "admin") == Block("ip", 1000)
    # IP window shorter: now the username block is.
    limiter = LoginLimiter(ip_max_failures=2, ip_window_seconds=100,
                           user_max_failures=2, user_window_seconds=1000,
                           clock=clock)
    _fail(limiter, "1.1.1.1", "admin", 2)
    assert limiter.check("1.1.1.1", "admin") == Block("user", 1000)
    # Same wait: the IP one is reported.
    limiter = LoginLimiter(ip_max_failures=2, ip_window_seconds=500,
                           user_max_failures=2, user_window_seconds=500,
                           clock=clock)
    _fail(limiter, "1.1.1.1", "admin", 2)
    assert limiter.check("1.1.1.1", "admin") == Block("ip", 500)


def test_longer_block_wins_with_default_limits(limiter, clock):
    """Both at their limit at once: the 24 h username wait beats the 15 min IP wait."""
    _fail(limiter, "1.1.1.1", "admin", 5)
    for n in range(3):
        _fail(limiter, f"10.0.0.{n}", "admin", 5)
    block = limiter.check("1.1.1.1", "admin")
    assert block == Block("user", USER_WINDOW)


# ------------------------------------------------------------------ memory

def test_limiter_memory_capped(limiter):
    for n in range(MAX_KEYS + 1):
        limiter.record_failure(f"ip{n}", f"user{n}")
        limiter.record_success(f"ip{n}", f"user{n}")
    assert MAX_KEYS == 10_000
    assert len(limiter._user_failures) == MAX_KEYS
    assert len(limiter._ip_failures) == MAX_KEYS
    assert len(limiter._known) == MAX_KEYS
    # Oldest out first.
    assert "user0" not in limiter._user_failures
    assert "user1" in limiter._user_failures and f"user{MAX_KEYS}" in limiter._user_failures
    assert "ip0" not in limiter._ip_failures
    assert ("user0", "ip0") not in limiter._known
    assert ("user1", "ip1") in limiter._known


def test_a_fresh_failure_keeps_its_key_from_eviction(limiter):
    limiter.record_failure("ip0", "user0")
    for n in range(1, MAX_KEYS):
        limiter.record_failure(f"ip{n}", f"user{n}")
    limiter.record_failure("ip0", "user0")  # newest again
    limiter.record_failure("ipX", "userX")  # evicts the oldest, now user1
    assert "user0" in limiter._user_failures
    assert "user1" not in limiter._user_failures


def test_expired_keys_are_dropped(limiter, clock):
    _fail(limiter, "1.1.1.1", "old", 2)
    clock.advance(IP_WINDOW + 1)
    limiter.record_failure("2.2.2.2", "new")
    assert list(limiter._ip_failures) == ["2.2.2.2"]
    assert list(limiter._user_failures) == ["old", "new"]  # 24 h window: still counted
    clock.advance(USER_WINDOW)
    limiter.record_failure("3.3.3.3", "newer")
    assert list(limiter._user_failures) == ["newer"]


def test_check_drops_an_expired_key(limiter, clock):
    _fail(limiter, "1.1.1.1", "old", 1)
    clock.advance(IP_WINDOW + 1)
    assert limiter.check("1.1.1.1", "x") is None
    assert "1.1.1.1" not in limiter._ip_failures
