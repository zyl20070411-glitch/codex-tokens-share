import pytest

from quota_coordinator.auth import create_user, generate_token
from quota_coordinator.db import init_db
from quota_coordinator.tasks import create_task, get_task, list_tasks


def test_init_db_creates_core_tables(db_conn):
    init_db(db_conn)

    rows = db_conn.execute(
        "select name from sqlite_master where type = 'table' order by name"
    ).fetchall()

    assert [row["name"] for row in rows] == [
        "events",
        "runs",
        "task_allowed_worker_users",
        "tasks",
        "users",
        "workers",
    ]

def test_create_and_list_task(db_conn):
    init_db(db_conn)
    requester_id = create_user(db_conn, "requester", "requester", generate_token())

    task_id = create_task(db_conn, requester_id, "Explain code", "Explain this function", 2)

    task = get_task(db_conn, task_id)
    assert task["status"] == "pending"
    assert task["title"] == "Explain code"
    assert task["priority"] == 2
    assert task["execution_scope"] == "shared"
    assert [row["id"] for row in list_tasks(db_conn, None, requester_id)] == [task_id]

    event = db_conn.execute(
        "select * from events where task_id = ?",
        (task_id,),
    ).fetchone()
    assert event["actor_user_id"] == requester_id
    assert event["type"] == "task.created"
    assert event["message"] == "Task created"


def test_create_task_rejects_whitespace_only_title(db_conn):
    init_db(db_conn)
    requester_id = create_user(db_conn, "requester", "requester", generate_token())

    with pytest.raises(ValueError):
        create_task(db_conn, requester_id, "   ", "Explain this function")


def test_create_task_rejects_whitespace_only_prompt(db_conn):
    init_db(db_conn)
    requester_id = create_user(db_conn, "requester", "requester", generate_token())

    with pytest.raises(ValueError):
        create_task(db_conn, requester_id, "Explain code", "   ")
