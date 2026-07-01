import pytest

from quota_coordinator.auth import create_user, generate_token
from quota_coordinator.db import connect, init_db
from quota_coordinator.tasks import claim_task, create_task, finish_task, get_task, start_task
from quota_coordinator.workers import heartbeat_worker, register_worker


def create_requester(conn):
    return create_user(conn, "requester", "requester", generate_token())


def create_worker(conn, name="laptop"):
    worker_user_id = create_user(conn, f"worker-{name}", "worker", generate_token())
    return register_worker(conn, worker_user_id, name)


def create_api_user(app_client, name, role):
    token = generate_token()
    conn = app_db(app_client)
    try:
        user_id = create_user(conn, name, role, token)
    finally:
        conn.close()
    return user_id, token


def app_db(app_client):
    return connect(app_client.app.state.database_path)


def auth_header(token):
    return {"Authorization": f"Bearer {token}"}


def test_health_api(app_client):
    response = app_client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_protected_api_requires_token(app_client):
    response = app_client.get("/api/tasks")

    assert response.status_code == 401


def test_requester_can_create_task_and_list_own_task(app_client):
    _, token = create_api_user(app_client, "requester", "requester")

    response = app_client.post(
        "/api/tasks",
        headers=auth_header(token),
        json={"title": "Explain code", "prompt": "Explain this function", "priority": 2},
    )

    assert response.status_code == 200
    task = response.json()["task"]
    assert task["title"] == "Explain code"
    assert task["prompt"] == "Explain this function"
    assert task["status"] == "pending"

    response = app_client.get("/api/tasks", headers=auth_header(token))
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["tasks"]] == [task["id"]]


def test_requester_can_create_self_only_task_through_api(app_client):
    _, token = create_api_user(app_client, "requester", "requester")

    response = app_client.post(
        "/api/tasks",
        headers=auth_header(token),
        json={
            "title": "Private",
            "prompt": "Sensitive prompt",
            "execution_scope": "self_only",
        },
    )

    assert response.status_code == 200
    assert response.json()["task"]["execution_scope"] == "self_only"


def test_requester_cannot_read_another_requesters_task(app_client):
    requester_id, _ = create_api_user(app_client, "requester-a", "requester")
    _, other_token = create_api_user(app_client, "requester-b", "requester")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Private", "Keep scoped")
    finally:
        conn.close()

    response = app_client.get(f"/api/tasks/{task_id}", headers=auth_header(other_token))

    assert response.status_code == 404


def test_worker_can_register_and_claim_pending_task(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    _, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
    finally:
        conn.close()

    response = app_client.post(
        "/api/workers/register",
        headers=auth_header(worker_token),
        json={"name": "laptop"},
    )
    assert response.status_code == 200
    worker_id = response.json()["worker_id"]

    response = app_client.post(
        "/api/workers/claim",
        headers=auth_header(worker_token),
        json={"worker_id": worker_id, "lease_seconds": 60},
    )

    assert response.status_code == 200
    assert response.json()["task"]["id"] == task_id
    assert response.json()["task"]["status"] == "leased"


def test_self_only_task_can_only_be_claimed_by_requesters_worker(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    requester_worker_id = register_worker(db_conn, requester_id, "own-laptop")
    other_worker_id = create_worker(db_conn, "other-laptop")
    task_id = create_task(
        db_conn,
        requester_id,
        "Private",
        "Prompt",
        execution_scope="self_only",
    )

    assert claim_task(db_conn, other_worker_id, lease_seconds=60) is None

    claimed = claim_task(db_conn, requester_worker_id, lease_seconds=60)
    assert claimed["id"] == task_id
    assert claimed["execution_scope"] == "self_only"


def test_shared_task_can_be_claimed_by_other_worker(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    other_worker_id = create_worker(db_conn, "other-laptop")
    task_id = create_task(
        db_conn,
        requester_id,
        "Shared",
        "Prompt",
        execution_scope="shared",
    )

    claimed = claim_task(db_conn, other_worker_id, lease_seconds=60)

    assert claimed["id"] == task_id
    assert claimed["execution_scope"] == "shared"


def test_assigned_task_can_only_be_claimed_by_allowed_worker_user(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    allowed_user_id = create_user(db_conn, "allowed-worker", "worker", generate_token())
    denied_user_id = create_user(db_conn, "denied-worker", "worker", generate_token())
    allowed_worker_id = register_worker(db_conn, allowed_user_id, "allowed-laptop")
    denied_worker_id = register_worker(db_conn, denied_user_id, "denied-laptop")
    task_id = create_task(
        db_conn,
        requester_id,
        "Assigned",
        "Prompt",
        execution_scope="assigned",
        allowed_worker_user_ids=[allowed_user_id],
    )

    assert claim_task(db_conn, denied_worker_id, lease_seconds=60) is None

    claimed = claim_task(db_conn, allowed_worker_id, lease_seconds=60)
    assert claimed["id"] == task_id
    assert claimed["execution_scope"] == "assigned"


def test_worker_claim_returns_null_when_no_pending_task(app_client):
    worker_user_id, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        worker_id = register_worker(conn, worker_user_id, "laptop")
    finally:
        conn.close()

    response = app_client.post(
        "/api/workers/claim",
        headers=auth_header(worker_token),
        json={"worker_id": worker_id, "lease_seconds": 60},
    )

    assert response.status_code == 200
    assert response.json() == {"task": None}


def test_worker_heartbeat_updates_registered_worker(app_client):
    worker_user_id, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        worker_id = register_worker(conn, worker_user_id, "laptop")
    finally:
        conn.close()

    response = app_client.post(
        "/api/workers/heartbeat",
        headers=auth_header(worker_token),
        json={"worker_id": worker_id},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_worker_can_start_and_finish_claimed_task_through_api(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    worker_user_id, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        worker_id = register_worker(conn, worker_user_id, "laptop")
        claim_task(conn, worker_id, lease_seconds=60)
    finally:
        conn.close()

    response = app_client.post(
        f"/api/workers/tasks/{task_id}/start",
        headers=auth_header(worker_token),
        json={"worker_id": worker_id},
    )
    assert response.status_code == 200
    assert response.json()["run_id"] > 0

    response = app_client.post(
        f"/api/workers/tasks/{task_id}/finish",
        headers=auth_header(worker_token),
        json={
            "worker_id": worker_id,
            "exit_code": 0,
            "stdout": "ok",
            "stderr": "",
            "input_tokens": 11,
            "output_tokens": 7,
            "total_tokens": 18,
            "token_source": "reported",
        },
    )

    assert response.status_code == 200
    conn = app_db(app_client)
    try:
        assert get_task(conn, task_id)["status"] == "completed"
        run = conn.execute("select * from runs where task_id = ?", (task_id,)).fetchone()
        assert run["input_tokens"] == 11
        assert run["output_tokens"] == 7
        assert run["total_tokens"] == 18
        assert run["token_source"] == "reported"
    finally:
        conn.close()


def test_worker_fail_route_marks_task_failed(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    worker_user_id, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        worker_id = register_worker(conn, worker_user_id, "laptop")
        claim_task(conn, worker_id, lease_seconds=60)
        start_task(conn, task_id, worker_id)
    finally:
        conn.close()

    response = app_client.post(
        f"/api/workers/tasks/{task_id}/fail",
        headers=auth_header(worker_token),
        json={"worker_id": worker_id, "error_message": "boom"},
    )

    assert response.status_code == 200
    conn = app_db(app_client)
    try:
        assert get_task(conn, task_id)["status"] == "failed"
    finally:
        conn.close()


def test_worker_fail_route_marks_leased_task_failed_before_start(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    worker_user_id, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        worker_id = register_worker(conn, worker_user_id, "laptop")
        claim_task(conn, worker_id, lease_seconds=60)
    finally:
        conn.close()

    response = app_client.post(
        f"/api/workers/tasks/{task_id}/fail",
        headers=auth_header(worker_token),
        json={"worker_id": worker_id, "error_message": "boom"},
    )

    conn = app_db(app_client)
    try:
        task = get_task(conn, task_id)
        worker = conn.execute("select * from workers where id = ?", (worker_id,)).fetchone()
    finally:
        conn.close()
    assert response.status_code == 200
    assert task["status"] == "failed"
    assert worker["status"] == "online"
    assert worker["current_task_id"] is None


def test_wrong_role_cannot_create_or_claim(app_client):
    _, requester_token = create_api_user(app_client, "requester", "requester")
    _, worker_token = create_api_user(app_client, "worker", "worker")

    create_response = app_client.post(
        "/api/tasks",
        headers=auth_header(worker_token),
        json={"title": "Nope", "prompt": "Nope"},
    )
    claim_response = app_client.post(
        "/api/workers/claim",
        headers=auth_header(requester_token),
        json={"worker_id": 1},
    )

    assert create_response.status_code == 403
    assert claim_response.status_code == 403


def test_admin_cannot_register_worker(app_client):
    _, admin_token = create_api_user(app_client, "admin", "admin")

    response = app_client.post(
        "/api/workers/register",
        headers=auth_header(admin_token),
        json={"name": "admin-laptop"},
    )

    assert response.status_code == 403


def test_admin_can_list_and_read_all_tasks(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    _, admin_token = create_api_user(app_client, "admin", "admin")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
    finally:
        conn.close()

    list_response = app_client.get("/api/tasks", headers=auth_header(admin_token))
    read_response = app_client.get(
        f"/api/tasks/{task_id}",
        headers=auth_header(admin_token),
    )

    assert list_response.status_code == 200
    assert [task["id"] for task in list_response.json()["tasks"]] == [task_id]
    assert read_response.status_code == 200
    assert read_response.json()["task"]["id"] == task_id


def test_requester_can_cancel_own_pending_task(app_client):
    requester_id, requester_token = create_api_user(app_client, "requester", "requester")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
    finally:
        conn.close()

    response = app_client.post(
        f"/api/tasks/{task_id}/cancel",
        headers=auth_header(requester_token),
    )

    assert response.status_code == 200
    assert response.json()["task"]["status"] == "cancelled"
    conn = app_db(app_client)
    try:
        assert get_task(conn, task_id)["status"] == "cancelled"
    finally:
        conn.close()


def test_requester_can_retry_failed_task_through_api(app_client):
    requester_id, requester_token = create_api_user(app_client, "requester", "requester")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        conn.execute("update tasks set status = 'failed', attempts = 1 where id = ?", (task_id,))
        conn.commit()
    finally:
        conn.close()

    response = app_client.post(
        f"/api/tasks/{task_id}/retry",
        headers=auth_header(requester_token),
    )

    assert response.status_code == 200
    assert response.json()["task"]["status"] == "pending"
    assert response.json()["task"]["attempts"] == 1


def test_admin_can_retry_any_failed_task_through_api(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    _, admin_token = create_api_user(app_client, "admin", "admin")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        conn.execute("update tasks set status = 'failed', attempts = 1 where id = ?", (task_id,))
        conn.commit()
    finally:
        conn.close()

    response = app_client.post(
        f"/api/tasks/{task_id}/retry",
        headers=auth_header(admin_token),
    )

    assert response.status_code == 200
    assert response.json()["task"]["status"] == "pending"


def test_requester_cannot_retry_another_requesters_task(app_client):
    requester_id, _ = create_api_user(app_client, "requester-a", "requester")
    _, other_token = create_api_user(app_client, "requester-b", "requester")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        conn.execute("update tasks set status = 'failed', attempts = 1 where id = ?", (task_id,))
        conn.commit()
    finally:
        conn.close()

    response = app_client.post(
        f"/api/tasks/{task_id}/retry",
        headers=auth_header(other_token),
    )

    assert response.status_code == 404


def test_retry_task_at_max_attempts_returns_conflict(app_client):
    requester_id, requester_token = create_api_user(app_client, "requester", "requester")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt", max_attempts=1)
        conn.execute("update tasks set status = 'failed', attempts = max_attempts where id = ?", (task_id,))
        conn.commit()
    finally:
        conn.close()

    response = app_client.post(
        f"/api/tasks/{task_id}/retry",
        headers=auth_header(requester_token),
    )

    assert response.status_code == 409


def test_cancel_leased_task_frees_worker(app_client):
    requester_id, requester_token = create_api_user(app_client, "requester", "requester")
    worker_user_id, _ = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        worker_id = register_worker(conn, worker_user_id, "laptop")
        claim_task(conn, worker_id, lease_seconds=60)
    finally:
        conn.close()

    response = app_client.post(
        f"/api/tasks/{task_id}/cancel",
        headers=auth_header(requester_token),
    )

    conn = app_db(app_client)
    try:
        task = get_task(conn, task_id)
        worker = conn.execute("select * from workers where id = ?", (worker_id,)).fetchone()
    finally:
        conn.close()
    assert response.status_code == 200
    assert task["status"] == "cancelled"
    assert task["assigned_worker_id"] is None
    assert task["lease_expires_at"] is None
    assert worker["status"] == "online"
    assert worker["current_task_id"] is None


def test_cancel_running_task_closes_run_and_preserves_offline_worker_status(app_client):
    requester_id, requester_token = create_api_user(app_client, "requester", "requester")
    worker_user_id, _ = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        worker_id = register_worker(conn, worker_user_id, "laptop")
        claim_task(conn, worker_id, lease_seconds=60)
        run_id = start_task(conn, task_id, worker_id)
        conn.execute("update workers set status = 'offline' where id = ?", (worker_id,))
        conn.commit()
    finally:
        conn.close()

    response = app_client.post(
        f"/api/tasks/{task_id}/cancel",
        headers=auth_header(requester_token),
    )

    conn = app_db(app_client)
    try:
        task = get_task(conn, task_id)
        worker = conn.execute("select * from workers where id = ?", (worker_id,)).fetchone()
        run = conn.execute("select * from runs where id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    assert response.status_code == 200
    assert task["status"] == "cancelled"
    assert worker["status"] == "offline"
    assert worker["current_task_id"] is None
    assert run["status"] == "failed"
    assert run["finished_at"] is not None
    assert run["error_message"] == "Task cancelled"


def test_create_task_validation_errors_are_http_errors(app_client):
    _, requester_token = create_api_user(app_client, "requester", "requester")

    blank_title = app_client.post(
        "/api/tasks",
        headers=auth_header(requester_token),
        json={"title": "   ", "prompt": "Prompt"},
    )
    blank_prompt = app_client.post(
        "/api/tasks",
        headers=auth_header(requester_token),
        json={"title": "Title", "prompt": "   "},
    )
    invalid_attempts = app_client.post(
        "/api/tasks",
        headers=auth_header(requester_token),
        json={"title": "Title", "prompt": "Prompt", "max_attempts": 0},
    )

    assert blank_title.status_code in {400, 422}
    assert blank_prompt.status_code in {400, 422}
    assert invalid_attempts.status_code in {400, 422}


def test_invalid_lease_seconds_returns_http_error(app_client):
    worker_user_id, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        worker_id = register_worker(conn, worker_user_id, "laptop")
    finally:
        conn.close()

    response = app_client.post(
        "/api/workers/claim",
        headers=auth_header(worker_token),
        json={"worker_id": worker_id, "lease_seconds": 0},
    )

    assert response.status_code in {400, 422}


def test_worker_cannot_use_another_workers_worker_id(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    worker_a_user_id, worker_a_token = create_api_user(app_client, "worker-a", "worker")
    worker_b_user_id, worker_b_token = create_api_user(app_client, "worker-b", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Title", "Prompt")
        worker_a_id = register_worker(conn, worker_a_user_id, "laptop-a")
        worker_b_id = register_worker(conn, worker_b_user_id, "laptop-b")
        claim_task(conn, worker_a_id, lease_seconds=60)
        run_id = start_task(conn, task_id, worker_a_id)
    finally:
        conn.close()

    heartbeat_response = app_client.post(
        "/api/workers/heartbeat",
        headers=auth_header(worker_b_token),
        json={"worker_id": worker_a_id},
    )
    claim_response = app_client.post(
        "/api/workers/claim",
        headers=auth_header(worker_b_token),
        json={"worker_id": worker_a_id},
    )
    start_response = app_client.post(
        f"/api/workers/tasks/{task_id}/start",
        headers=auth_header(worker_b_token),
        json={"worker_id": worker_a_id},
    )
    finish_response = app_client.post(
        f"/api/workers/tasks/{task_id}/finish",
        headers=auth_header(worker_b_token),
        json={"worker_id": worker_a_id, "exit_code": 0, "stdout": "", "stderr": ""},
    )

    assert heartbeat_response.status_code == 404
    assert claim_response.status_code == 404
    assert start_response.status_code == 404
    assert finish_response.status_code == 404

    conn = app_db(app_client)
    try:
        run = conn.execute("select * from runs where id = ?", (run_id,)).fetchone()
        worker_b = conn.execute("select * from workers where id = ?", (worker_b_id,)).fetchone()
    finally:
        conn.close()
    assert run["status"] == "running"
    assert worker_b["status"] == "online"


def test_worker_claims_and_finishes_task(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn)
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")

    claimed = claim_task(db_conn, worker_id, lease_seconds=60)
    assert claimed["id"] == task_id
    assert get_task(db_conn, task_id)["status"] == "leased"

    start_task(db_conn, task_id, worker_id)
    finish_task(db_conn, task_id, worker_id, 0, "ok", "")
    task = get_task(db_conn, task_id)
    assert task["status"] == "completed"


def test_heartbeat_marks_worker_online(db_conn):
    init_db(db_conn)
    worker_id = create_worker(db_conn)

    heartbeat_worker(db_conn, worker_id)

    row = db_conn.execute("select * from workers where id = ?", (worker_id,)).fetchone()
    assert row["status"] == "online"


def test_pending_task_at_max_attempts_is_not_claimed(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn)
    task_id = create_task(db_conn, requester_id, "Title", "Prompt", max_attempts=1)
    db_conn.execute("update tasks set attempts = max_attempts where id = ?", (task_id,))
    db_conn.commit()

    assert claim_task(db_conn, worker_id, lease_seconds=60) is None
    assert get_task(db_conn, task_id)["status"] == "pending"


def test_expired_max_attempt_task_is_failed_and_worker_released_on_claim(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_a_id = create_worker(db_conn, "laptop")
    worker_b_id = create_worker(db_conn, "desktop")
    task_id = create_task(db_conn, requester_id, "Title", "Prompt", max_attempts=1)
    assert claim_task(db_conn, worker_a_id, lease_seconds=60)["id"] == task_id
    db_conn.execute(
        "update tasks set lease_expires_at = datetime('now', '-1 second') where id = ?",
        (task_id,),
    )
    db_conn.commit()

    assert claim_task(db_conn, worker_b_id, lease_seconds=60) is None

    task = get_task(db_conn, task_id)
    worker_a = db_conn.execute("select * from workers where id = ?", (worker_a_id,)).fetchone()
    assert task["status"] == "failed"
    assert task["assigned_worker_id"] is None
    assert task["lease_expires_at"] is None
    assert worker_a["status"] == "online"
    assert worker_a["current_task_id"] is None


def test_busy_worker_cannot_claim_second_task(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn)
    first_task_id = create_task(db_conn, requester_id, "First", "Prompt")
    second_task_id = create_task(db_conn, requester_id, "Second", "Prompt")

    assert claim_task(db_conn, worker_id, lease_seconds=60)["id"] == first_task_id

    assert claim_task(db_conn, worker_id, lease_seconds=60) is None
    assert get_task(db_conn, second_task_id)["status"] == "pending"


def test_busy_worker_with_no_current_task_cannot_claim(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn)
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    db_conn.execute(
        "update workers set status = 'busy', current_task_id = null where id = ?",
        (worker_id,),
    )
    db_conn.commit()

    assert claim_task(db_conn, worker_id, lease_seconds=60) is None
    assert get_task(db_conn, task_id)["status"] == "pending"


def test_reclaiming_expired_task_clears_prior_worker(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_a_id = create_worker(db_conn, "laptop")
    worker_b_id = create_worker(db_conn, "desktop")
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    assert claim_task(db_conn, worker_a_id, lease_seconds=60)["id"] == task_id
    db_conn.execute(
        "update tasks set lease_expires_at = datetime('now', '-1 second') where id = ?",
        (task_id,),
    )
    db_conn.commit()

    claimed = claim_task(db_conn, worker_b_id, lease_seconds=60)

    worker_a = db_conn.execute(
        "select * from workers where id = ?",
        (worker_a_id,),
    ).fetchone()
    assert claimed["id"] == task_id
    assert claimed["assigned_worker_id"] == worker_b_id
    assert worker_a["status"] == "online"
    assert worker_a["current_task_id"] is None


def test_reclaiming_expired_task_does_not_mark_prior_offline_worker_online(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_a_id = create_worker(db_conn, "laptop")
    worker_b_id = create_worker(db_conn, "desktop")
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    assert claim_task(db_conn, worker_a_id, lease_seconds=60)["id"] == task_id
    db_conn.execute(
        """
        update workers
        set status = 'offline'
        where id = ?
        """,
        (worker_a_id,),
    )
    db_conn.execute(
        "update tasks set lease_expires_at = datetime('now', '-1 second') where id = ?",
        (task_id,),
    )
    db_conn.commit()

    claimed = claim_task(db_conn, worker_b_id, lease_seconds=60)

    worker_a = db_conn.execute(
        "select * from workers where id = ?",
        (worker_a_id,),
    ).fetchone()
    assert claimed["id"] == task_id
    assert worker_a["status"] == "offline"
    assert worker_a["current_task_id"] is None


def test_start_task_by_wrong_worker_raises_value_error(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn, "laptop")
    other_worker_id = create_worker(db_conn, "desktop")
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    claim_task(db_conn, worker_id, lease_seconds=60)

    with pytest.raises(ValueError):
        start_task(db_conn, task_id, other_worker_id)


def test_start_task_after_lease_expiry_raises_value_error(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn)
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    claim_task(db_conn, worker_id, lease_seconds=60)
    db_conn.execute(
        "update tasks set lease_expires_at = datetime('now', '-1 second') where id = ?",
        (task_id,),
    )
    db_conn.commit()

    with pytest.raises(ValueError):
        start_task(db_conn, task_id, worker_id)


def test_finish_task_by_wrong_worker_raises_value_error(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn, "laptop")
    other_worker_id = create_worker(db_conn, "desktop")
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    claim_task(db_conn, worker_id, lease_seconds=60)
    start_task(db_conn, task_id, worker_id)

    with pytest.raises(ValueError):
        finish_task(db_conn, task_id, other_worker_id, 0, "ok", "")


def test_finish_task_updates_existing_running_run(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn)
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    claim_task(db_conn, worker_id, lease_seconds=60)
    run_id = start_task(db_conn, task_id, worker_id)

    finish_task(db_conn, task_id, worker_id, 0, "ok", "")

    rows = db_conn.execute("select * from runs where task_id = ?", (task_id,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["id"] == run_id
    assert rows[0]["status"] == "completed"
    assert rows[0]["stdout"] == "ok"


def test_failed_exit_code_marks_task_and_run_failed(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_id = create_worker(db_conn)
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    claim_task(db_conn, worker_id, lease_seconds=60)
    run_id = start_task(db_conn, task_id, worker_id)

    finish_task(db_conn, task_id, worker_id, 1, "", "boom")

    task = get_task(db_conn, task_id)
    run = db_conn.execute("select * from runs where id = ?", (run_id,)).fetchone()
    assert task["status"] == "failed"
    assert run["status"] == "failed"
    assert run["exit_code"] == 1
    assert run["stderr"] == "boom"


def test_reclaiming_expired_running_task_closes_prior_run(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_a_id = create_worker(db_conn, "laptop")
    worker_b_id = create_worker(db_conn, "desktop")
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    claim_task(db_conn, worker_a_id, lease_seconds=60)
    worker_a_run_id = start_task(db_conn, task_id, worker_a_id)
    db_conn.execute(
        "update tasks set lease_expires_at = datetime('now', '-1 second') where id = ?",
        (task_id,),
    )
    db_conn.commit()

    claimed = claim_task(db_conn, worker_b_id, lease_seconds=60)
    worker_b_run_id = start_task(db_conn, task_id, worker_b_id)

    worker_a_run = db_conn.execute(
        "select * from runs where id = ?",
        (worker_a_run_id,),
    ).fetchone()
    active_runs = db_conn.execute(
        """
        select * from runs
        where task_id = ?
          and status = 'running'
          and finished_at is null
        """,
        (task_id,),
    ).fetchall()
    assert claimed["id"] == task_id
    assert claimed["assigned_worker_id"] == worker_b_id
    assert worker_a_run["status"] == "failed"
    assert worker_a_run["finished_at"] is not None
    assert worker_a_run["exit_code"] == -1
    assert "Lease expired" in worker_a_run["error_message"]
    assert [run["id"] for run in active_runs] == [worker_b_run_id]
    assert active_runs[0]["worker_id"] == worker_b_id


def test_reregistering_busy_worker_remains_busy(db_conn):
    init_db(db_conn)
    requester_id = create_requester(db_conn)
    worker_user_id = create_user(db_conn, "worker", "worker", generate_token())
    worker_id = register_worker(db_conn, worker_user_id, "laptop")
    task_id = create_task(db_conn, requester_id, "Title", "Prompt")
    claim_task(db_conn, worker_id, lease_seconds=60)

    assert register_worker(db_conn, worker_user_id, "laptop") == worker_id

    row = db_conn.execute("select * from workers where id = ?", (worker_id,)).fetchone()
    assert row["status"] == "busy"
    assert row["current_task_id"] == task_id
