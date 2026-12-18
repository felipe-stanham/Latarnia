"""Log filters for the auth module (T-0031)."""
from __future__ import annotations

import logging
import re

ACCESS_LOGGER = "uvicorn.access"

# The value of a `token` query parameter: after `?` or `&`, up to the next `&`.
_TOKEN_PARAM = re.compile(r"(?<=[?&])(token=)[^&#\s]*")


class SetupTokenFilter(logging.Filter):
    """Keeps setup tokens out of the uvicorn access log.

    uvicorn writes `GET /auth/setup?token=<token>` in full, and an unused setup
    token lets whoever reads it take over the invited account. This replaces the
    value of the `token` query parameter with `***` in the request path, the
    third item of a `uvicorn.access` record's `args`. It never drops a record,
    and records from any other logger pass through untouched.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (record.name == ACCESS_LOGGER and isinstance(args, tuple)
                and len(args) >= 3 and isinstance(args[2], str)):
            path = _TOKEN_PARAM.sub(r"\1***", args[2])
            record.args = args[:2] + (path,) + args[3:]
        return True
