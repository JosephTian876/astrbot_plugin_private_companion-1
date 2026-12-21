"""Small durable receipts shared by the phone's write operations.

Keys are scoped digests. The receipt table holds no session secrets, message text,
media or raw coordinates. A claim is committed before asynchronous side effects.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import RLock


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def scope_id(gateway, auth, *, device=False):
    fields = ["user_id", "snapshot_subject_ref", "snapshot_context_key", "snapshot_persona_id"]
    if device:
        fields.extend(("device_id", "pairing_id"))
    return fingerprint([gateway._mobile_gateway_id, *(auth.get(key) or "" for key in fields)])


def operation_id(namespace, request_id):
    return fingerprint([namespace, request_id])


class RequestConflict(Exception):
    """The same client operation ID was reused for different content."""


class MobileReceipts:
    def __init__(self, directory):
        self.path = Path(directory) / "mobile_receipts.sqlite3" if directory else None
        self._lock = RLock()
        self._local = None
        self._initialized = False

    @contextmanager
    def transaction(self):
        with self._lock:
            if self.path is None:
                if self._local is None:
                    self._local = sqlite3.connect(":memory:", check_same_thread=False)
                db = self._local
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                db = sqlite3.connect(self.path, timeout=3)
            try:
                with db:
                    if not self._initialized:
                        db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                            owner TEXT NOT NULL, operation TEXT NOT NULL, fingerprint TEXT NOT NULL,
                            result TEXT NOT NULL, PRIMARY KEY (owner, operation)) WITHOUT ROWID""")
                        db.execute("""CREATE TABLE IF NOT EXISTS sync_state (
                            owner TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                            PRIMARY KEY (owner, key)) WITHOUT ROWID""")
                        self._initialized = True
                    db.execute("BEGIN IMMEDIATE")
                    yield db
            finally:
                if self.path is not None:
                    db.close()

    @staticmethod
    def find(db, owner, operation, expected=None):
        row = db.execute("SELECT fingerprint,result FROM receipts WHERE owner=? AND operation=?",
                         (owner, operation)).fetchone()
        if row is None:
            return None
        if expected is not None and row[0] != expected:
            raise RequestConflict()
        return json.loads(row[1])

    def lookup(self, owner, operation):
        with self.transaction() as db:
            return self.find(db, owner, operation)

    def current(self, owner, key):
        if self.path is not None and not self.path.exists():
            return None
        with self.transaction() as db:
            return self.read(db, owner, key)

    @staticmethod
    def save(db, owner, operation, signature, result):
        db.execute("INSERT INTO receipts(owner,operation,fingerprint,result) VALUES(?,?,?,?)",
                   (owner, operation, signature, encode(result)))

    def claim(self, owner, operation, payload, initial):
        signature = fingerprint(payload)
        with self.transaction() as db:
            existing = self.find(db, owner, operation, signature)
            if existing is None:
                self.save(db, owner, operation, signature, initial)
            return existing

    def complete(self, owner, operation, receipt):
        with self.transaction() as db:
            changed = db.execute("UPDATE receipts SET result=? WHERE owner=? AND operation=?",
                                 (encode(receipt), owner, operation))
            if not changed.rowcount:
                raise RequestConflict()

    @staticmethod
    def read(db, owner, key, default=None):
        row = db.execute("SELECT value FROM sync_state WHERE owner=? AND key=?", (owner, key)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def write(db, owner, key, value):
        db.execute("INSERT INTO sync_state(owner,key,value) VALUES(?,?,?) "
                   "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
                   (owner, key, encode(value)))
