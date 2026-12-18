"""Unit tests for the setup-token log filter (T-0031)."""
import logging

import pytest

import latarnia.main as main
from latarnia.auth.log_filters import SetupTokenFilter

ACCESS_FORMAT = '%s - "%s %s HTTP/%s" %d'


def _access_record(path, name="uvicorn.access"):
    """A record shaped like the ones uvicorn writes."""
    return logging.LogRecord(
        name, logging.INFO, __file__, 1, ACCESS_FORMAT,
        ("203.0.113.7:51000", "GET", path, "1.1", 200), None)


def _output(record):
    assert SetupTokenFilter().filter(record) is True
    return record.getMessage()


def test_setup_token_redacted():
    out = _output(_access_record("/auth/setup?token=abc123"))
    assert "token=***" in out
    assert "abc123" not in out
    assert out == '203.0.113.7:51000 - "GET /auth/setup?token=*** HTTP/1.1" 200'


@pytest.mark.parametrize("path, expected", [
    ("/auth/setup?token=abc123&x=1", "/auth/setup?token=***&x=1"),
    ("/auth/setup?x=1&token=abc123", "/auth/setup?x=1&token=***"),
    ("/auth/setup?token=a%2Db_c", "/auth/setup?token=***"),
    ("/auth/setup?token=", "/auth/setup?token=***"),
    ("/auth/setup?token=a&token=b", "/auth/setup?token=***&token=***"),
])
def test_token_parameter_variants_redacted(path, expected):
    assert _access_record(path).args[2] == path
    record = _access_record(path)
    SetupTokenFilter().filter(record)
    assert record.args[2] == expected


def test_only_the_path_changes():
    record = _access_record("/auth/setup?token=abc123")
    SetupTokenFilter().filter(record)
    assert record.args == ("203.0.113.7:51000", "GET", "/auth/setup?token=***", "1.1", 200)


def test_other_access_lines_untouched():
    record = _access_record("/api/apps?status=pending")
    before = record.getMessage()
    assert SetupTokenFilter().filter(record) is True
    assert record.getMessage() == before
    assert record.args[2] == "/api/apps?status=pending"


@pytest.mark.parametrize("path", [
    "/auth/setup",
    "/api/apps?mytoken=abc&token_type=x",
    "/api/apps?x=token=abc",
])
def test_similar_looking_paths_untouched(path):
    assert _output(_access_record(path)) == f'203.0.113.7:51000 - "GET {path} HTTP/1.1" 200'


def test_record_from_another_logger_untouched():
    record = _access_record("/auth/setup?token=abc123", name="latarnia.something")
    assert "abc123" in _output(record)


@pytest.mark.parametrize("args", [None, (), ("only",), ("a", "b"), ("a", "b", 3),
                                  {"token": "x"}])
def test_unexpected_args_pass_through(args):
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                               "plain message", None, None)
    record.args = args
    assert SetupTokenFilter().filter(record) is True
    assert record.args == args


# ------------------------------------------------------------ setup_logging

@pytest.fixture
def access_logger(monkeypatch, tmp_path):
    """`setup_logging()` with the root logger and the log file kept out of it,
    and `uvicorn.access` restored afterwards."""
    stub = type("Stub", (), {})()
    stub.config = type("Cfg", (), {})()
    stub.config.logging = type("Log", (), {"level": "INFO", "format": "%(message)s"})()
    stub.get_logs_dir = lambda: tmp_path
    monkeypatch.setattr(main, "config_manager", stub)
    monkeypatch.setattr(main.logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setattr(main.logging, "FileHandler", lambda *a, **k: logging.NullHandler())

    logger = logging.getLogger("uvicorn.access")
    saved_filters, saved_level = list(logger.filters), logger.level
    logger.filters[:] = []
    logger.setLevel(logging.INFO)
    yield logger
    logger.filters[:] = saved_filters
    logger.setLevel(saved_level)


def test_filter_attached_once(access_logger):
    main.setup_logging()
    main.setup_logging()
    assert [type(f) for f in access_logger.filters] == [SetupTokenFilter]


def test_filter_on_the_logger_redacts_what_reaches_the_handler(access_logger):
    main.setup_logging()
    seen = []

    class Collect(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    access_logger.addHandler(Collect())
    try:
        access_logger.info(ACCESS_FORMAT, "203.0.113.7:51000", "GET",
                           "/auth/setup?token=abc123", "1.1", 200)
    finally:
        access_logger.handlers[:] = [h for h in access_logger.handlers
                                     if not isinstance(h, Collect)]
    assert seen == ['203.0.113.7:51000 - "GET /auth/setup?token=*** HTTP/1.1" 200']
