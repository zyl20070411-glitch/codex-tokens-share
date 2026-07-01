import hashlib
import hmac
import secrets
import sqlite3


VALID_ROLES = {"admin", "requester", "worker", "both"}


def generate_token() -> str:
    return "qc_" + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token(token: str, digest: str) -> bool:
    return hmac.compare_digest(hash_token(token), digest)


def create_user(conn: sqlite3.Connection, name: str, role: str, token: str) -> int:
    if role not in VALID_ROLES:
        raise ValueError(f"invalid role: {role}")
    cur = conn.execute(
        "insert into users (name, role, token_hash) values (?, ?, ?)",
        (name, role, hash_token(token)),
    )
    conn.commit()
    return int(cur.lastrowid)


def authenticate_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    digest = hash_token(token)
    return conn.execute(
        "select * from users where token_hash = ? and disabled_at is null",
        (digest,),
    ).fetchone()


def require_role(user: sqlite3.Row, allowed: set[str]) -> None:
    role = user["role"]
    if role == "admin":
        return
    if role == "both" and allowed & {"requester", "worker"}:
        return
    if role not in allowed:
        raise PermissionError("insufficient role")
