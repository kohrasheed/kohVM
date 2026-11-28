from __future__ import annotations


class HardStop(Exception):
    """Validation failure that stops the whole run: nothing is sent."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class LockBusy(Exception):
    """Another run holds the lock."""


# Hard-stop codes
UNREADABLE = "unreadable"
MISSING_COLUMNS = "missing_columns"
DUPLICATE_FILE = "duplicate_file"
ANOMALY = "anomaly"
TOO_MANY_HELD = "too_many_held"
EMPTY = "empty"
