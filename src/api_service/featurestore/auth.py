"""Bearer tokens: random, shown once at creation, stored only as a SHA-256 hash. Scopes: read, write:facts, admin."""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

SCOPES = ("read", "write:facts", "admin")


@dataclass(frozen=True)
class Caller:
    name: str
    producer: str | None
    scopes: tuple[str, ...]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return "fs_" + secrets.token_urlsafe(32)


def create_token(conn, name: str, scopes: list[str], producer: str | None) -> str:
    bad = [s for s in scopes if s not in SCOPES]
    if bad:
        raise ValueError(f"unbekannte(r) Bereich(e) {bad}; möglich sind {', '.join(SCOPES)}")
    if "write:facts" in scopes and not producer:
        raise ValueError("ein Token mit write:facts braucht einen Produzenten (z. B. bild oder text)")
    token = new_token()
    conn.execute("INSERT INTO api_tokens(name, token_hash, producer, scopes) VALUES (%s, %s, %s, %s)",
                 (name, hash_token(token), producer, scopes))
    return token


def lookup(conn, token: str) -> Caller | None:
    r = conn.execute("SELECT name, producer, scopes FROM api_tokens WHERE token_hash=%s AND revoked_at IS NULL",
                     (hash_token(token),)).fetchone()
    return Caller(r["name"], r["producer"], tuple(r["scopes"])) if r else None
