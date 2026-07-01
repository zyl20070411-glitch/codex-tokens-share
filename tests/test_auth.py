import pytest

from quota_coordinator.auth import (
    authenticate_token,
    create_user,
    generate_token,
    hash_token,
    require_role,
    verify_token,
)
from quota_coordinator.db import init_db


def test_hash_token_verifies_matching_token(db_conn):
    token = generate_token()
    digest = hash_token(token)

    assert verify_token(token, digest)
    assert not verify_token("wrong", digest)


def test_create_user_persists_only_hash(db_conn):
    init_db(db_conn)
    token = generate_token()

    user_id = create_user(db_conn, "lei", "both", token)
    row = db_conn.execute("select * from users where id = ?", (user_id,)).fetchone()

    assert row["name"] == "lei"
    assert row["role"] == "both"
    assert row["token_hash"] != token


def test_valid_token_authenticates_to_created_user(db_conn):
    init_db(db_conn)
    token = generate_token()
    user_id = create_user(db_conn, "lei", "requester", token)

    user = authenticate_token(db_conn, token)

    assert user is not None
    assert user["id"] == user_id
    assert user["name"] == "lei"


def test_wrong_token_returns_none(db_conn):
    init_db(db_conn)
    token = generate_token()
    create_user(db_conn, "lei", "requester", token)

    assert authenticate_token(db_conn, "wrong") is None


def test_disabled_user_cannot_authenticate(db_conn):
    init_db(db_conn)
    token = generate_token()
    user_id = create_user(db_conn, "lei", "requester", token)
    db_conn.execute(
        "update users set disabled_at = current_timestamp where id = ?",
        (user_id,),
    )
    db_conn.commit()

    assert authenticate_token(db_conn, token) is None


def test_create_user_rejects_invalid_role(db_conn):
    init_db(db_conn)

    with pytest.raises(ValueError, match="invalid role: invalid"):
        create_user(db_conn, "lei", "invalid", generate_token())


def test_admin_passes_any_allowed_set(db_conn):
    init_db(db_conn)
    token = generate_token()
    create_user(db_conn, "lei", "admin", token)
    user = authenticate_token(db_conn, token)

    require_role(user, {"requester"})
    require_role(user, {"worker"})
    require_role(user, set())


def test_both_passes_requester_and_worker_permissions(db_conn):
    init_db(db_conn)
    token = generate_token()
    create_user(db_conn, "lei", "both", token)
    user = authenticate_token(db_conn, token)

    require_role(user, {"requester"})
    require_role(user, {"worker"})


def test_requester_is_denied_worker_permission(db_conn):
    init_db(db_conn)
    token = generate_token()
    create_user(db_conn, "lei", "requester", token)
    user = authenticate_token(db_conn, token)

    with pytest.raises(PermissionError, match="insufficient role"):
        require_role(user, {"worker"})


def test_worker_is_denied_requester_permission(db_conn):
    init_db(db_conn)
    token = generate_token()
    create_user(db_conn, "lei", "worker", token)
    user = authenticate_token(db_conn, token)

    with pytest.raises(PermissionError, match="insufficient role"):
        require_role(user, {"requester"})


def test_both_is_denied_non_requester_worker_permission(db_conn):
    init_db(db_conn)
    token = generate_token()
    create_user(db_conn, "lei", "both", token)
    user = authenticate_token(db_conn, token)

    with pytest.raises(PermissionError, match="insufficient role"):
        require_role(user, {"admin"})


def test_both_is_denied_empty_allowed_set(db_conn):
    init_db(db_conn)
    token = generate_token()
    create_user(db_conn, "lei", "both", token)
    user = authenticate_token(db_conn, token)

    with pytest.raises(PermissionError, match="insufficient role"):
        require_role(user, set())
