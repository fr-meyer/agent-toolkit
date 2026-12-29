"""Single-use local repair reservations. An independent checkpoint is mandatory.

No network, publishing, retry, refund or production authority. The trusted host
provides a durable compare-and-advance service outside this file's rollback domain.
"""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading


class ReservationError(RuntimeError):
    """Stop and reconcile independently. A failed call can already be spent."""


def _require(ok):
    if not ok:
        raise ReservationError("reservation_unconfirmed")


@contextmanager
def _redacted():
    try:
        yield
    except Exception:
        raise ReservationError("reservation_unconfirmed") from None


def _valid_digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _private(path, *, directory=False):
    info = path.lstat()
    _require(path.is_absolute() and path.resolve(strict=True) == path
             and info.st_uid == os.geteuid() and not info.st_mode & 0o077
             and (stat.S_ISDIR(info.st_mode) if directory else
                  stat.S_ISREG(info.st_mode) and info.st_nlink == 1))


@contextmanager
def _open(path, *, write=False):
    _private(path.parent, directory=True)
    _private(path)
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=5)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        _require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",))
        if write:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA fullfsync=ON")
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db


def _state(db):
    ((nonce,),) = db.execute("SELECT nonce FROM origin LIMIT 2").fetchall()
    rows = db.execute("SELECT attempt, approval FROM consumed ORDER BY attempt LIMIT 10001").fetchall()
    _require(_valid_digest(nonce) and len(rows) <= 10000
             and all(_valid_digest(a) and _valid_digest(b) for a, b in rows) and len(dict(rows)) == len(rows))
    raw = json.dumps(["repair-reservations.v1", nonce, rows], separators=(",", ":"))
    return hashlib.sha256(raw.encode("ascii")).hexdigest(), dict(rows)


def initialize(path: Path) -> str:
    """Provision exclusively once. Pin the empty checkpoint outside this ledger."""
    with _redacted():
        _private(path.parent, directory=True)
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with _open(path, write=True) as db:
            db.execute("CREATE TABLE origin (nonce TEXT NOT NULL)")
            db.execute("INSERT INTO origin VALUES (?)", (os.urandom(32).hex(),))
            db.execute("CREATE TABLE consumed (attempt TEXT PRIMARY KEY NOT NULL, approval TEXT NOT NULL)")
            checkpoint, _ = _state(db)
        return checkpoint


def inspect(path: Path, attempt_id: str) -> dict:
    """Local observation only, including when independent storage is unavailable."""
    with _redacted(), _open(path) as db:
        _require(_valid_digest(attempt_id))
        _, rows = _state(db)
        return dict(attempt_id=attempt_id, approval_digest=rows.get(attempt_id),
                    retry_allowed=False, publication_authorized=False)


class Reservation:
    """Use one instance per publish invocation on one thread. Never resume it."""

    def __init__(self, path: Path, *, current, advance):
        self.path, self.current, self.advance = path, current, advance
        self._owner = None
        self._binding = None
        self._called = False
        self._issued = False

    def __enter__(self):
        _require(self._owner is None and not self._called)
        self._owner = (os.getpid(), threading.get_ident())
        return self

    def __exit__(self, *_):
        self._owner, self._called, self._issued = None, True, False

    def _validate(self, attempt_id, approval_digest):
        _require(self._owner == (os.getpid(), threading.get_ident())
                 and _valid_digest(attempt_id) and _valid_digest(approval_digest))
        _require(self._binding in (None, (attempt_id, approval_digest)))
        self._binding = (attempt_id, approval_digest)

    def _confirmed(self):
        with _open(self.path) as db:
            checkpoint, rows = _state(db)
        expected = self.current()
        _require(_valid_digest(expected) and expected == checkpoint)
        return rows

    def check(self, attempt_id, approval_digest):
        """Call on each fresh receipt. Only the original invocation can proceed."""
        with _redacted():
            self._validate(attempt_id, approval_digest)
            rows = self._confirmed()
            if self._called:
                _require(self._issued and rows.get(attempt_id) == approval_digest)
            else:
                _require(attempt_id not in rows)

    def reserve(self, attempt_id, approval_digest):
        """The publisher's reserve callback. No external call runs inside SQLite."""
        with _redacted():
            self._validate(attempt_id, approval_digest)
            _require(not self._called)
            self._called = True
            expected = self.current()
            with _open(self.path, write=True) as db:
                prior, rows = _state(db)
                _require(_valid_digest(expected) and prior == expected and attempt_id not in rows)
                db.execute("INSERT INTO consumed VALUES (?, ?)", (attempt_id, approval_digest))
                following, _ = _state(db)
            # A crash or lost response here must stop publication. Never roll back
            # the local hold, recreate an acknowledgement or guess the remote state.
            _require(self.advance(prior, following) is True)
            _require(self._confirmed().get(attempt_id) == approval_digest)
            self._issued = True
            return dict(attempt_id=attempt_id, approval_digest=approval_digest, state="consumed")
