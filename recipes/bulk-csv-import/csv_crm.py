"""Local CRM mock with transactional idempotency and monotonic revisions."""

from __future__ import annotations

import hmac
import json
import re
import sqlite3
from pathlib import Path

from csv_runtime import ImportProblem, connect, digest, encoded, identifier


class CRM:
    def __init__(self, path: Path, token: str):
        self.path, self.token = path, token
        with connect(path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS contacts (external_id TEXT PRIMARY KEY, revision INTEGER, "
                "payload BLOB NOT NULL, confirmation TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS writes (key TEXT PRIMARY KEY, digest TEXT NOT NULL, "
                "response BLOB NOT NULL)"
            )

    def write(self, authorization: str, key: str, payload: bytes) -> tuple[int, dict]:
        if not hmac.compare_digest(authorization.encode(), ("Bearer " + self.token).encode()):
            return 401, {"error": "authentication_required"}
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ImportProblem("invalid_write_key")
        try:
            data = json.loads(payload)
            external_id = identifier(data["external_id"])
            revision = data["revision"]
            if (
                set(data) != {"external_id", "revision", "name", "email"}
                or not isinstance(revision, str)
                or not re.fullmatch(r"[1-9][0-9]{0,14}", revision)
                or not isinstance(data["name"], str)
                or not data["name"]
                or not isinstance(data["email"], str)
                or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", data["email"])
            ):
                raise ImportProblem("invalid_contact", 422)
        except (ValueError, KeyError, TypeError):
            raise ImportProblem("invalid_contact", 422) from None
        checksum = digest(payload)
        with connect(self.path) as conn:
            prior = conn.execute("SELECT * FROM writes WHERE key=?", (key,)).fetchone()
            if prior:
                if prior["digest"] != checksum:
                    return 409, {"error": "write_key_conflict"}
                return 200, json.loads(prior["response"])
            contact = conn.execute("SELECT * FROM contacts WHERE external_id=?", (external_id,)).fetchone()
            if contact and (
                contact["revision"] > int(revision)
                or (contact["revision"] == int(revision) and contact["payload"] != payload)
            ):
                return 409, {"error": "revision_conflict"}
            response = {"id": digest(external_id.encode())}
            conn.execute(
                "INSERT INTO contacts VALUES (?, ?, ?, ?) ON CONFLICT(external_id) DO UPDATE SET "
                "revision=excluded.revision, payload=excluded.payload, confirmation=excluded.confirmation",
                (external_id, int(revision), payload, response["id"]),
            )
            conn.execute("INSERT INTO writes VALUES (?, ?, ?)", (key, checksum, encoded(response)))
        return 200, response

    def count(self) -> int:
        with sqlite3.connect(self.path) as conn:
            return conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
