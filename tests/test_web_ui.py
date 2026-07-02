from quota_coordinator.auth import create_user, generate_token
from quota_coordinator.db import connect
from quota_coordinator.tasks import claim_task, create_task, get_task, start_task
from quota_coordinator.workers import register_worker


def app_db(app_client):
    return connect(app_client.app.state.database_path)


def create_api_user(app_client, name, role):
    token = generate_token()
    conn = app_db(app_client)
    try:
        user_id = create_user(conn, name, role, token)
    finally:
        conn.close()
    return user_id, token


def test_home_with_valid_token_returns_task_board(app_client):
    requester_id, token = create_api_user(app_client, "requester", "requester")
    conn = app_db(app_client)
    try:
        create_task(conn, requester_id, "Explain code", "Explain this function")
    finally:
        conn.close()

    response = app_client.get(f"/?token={token}")

    assert response.status_code == 200
    assert "任务看板" in response.text
    assert "Explain code" in response.text
    assert f"/tasks/new?token={token}" in response.text


def test_main_ui_copy_is_chinese(app_client):
    requester_id, token = create_api_user(app_client, "requester", "requester")
    conn = app_db(app_client)
    try:
        create_task(
            conn,
            requester_id,
            "中文界面检查",
            "检查任务状态和字段标签",
            execution_scope="self_only",
        )
    finally:
        conn.close()

    board = app_client.get(f"/?token={token}")
    new_task = app_client.get(f"/tasks/new?token={token}")
    detail = app_client.get(f"/tasks/1?token={token}")

    assert "任务看板" in board.text
    assert "新建任务" in board.text
    assert "待领取" in board.text
    assert "仅使用自己的执行端" in board.text
    assert "任务标题" in new_task.text
    assert "执行范围" in new_task.text
    assert "取消任务" in detail.text


def test_home_without_token_returns_unauthorized(app_client):
    response = app_client.get("/")

    assert response.status_code == 401
    assert "缺少 token" in response.text


def test_home_with_invalid_token_returns_unauthorized(app_client):
    response = app_client.get("/?token=wrong")

    assert response.status_code == 401
    assert "无效 token" in response.text


def test_requester_nav_hides_workers_link(app_client):
    _, token = create_api_user(app_client, "requester", "requester")

    response = app_client.get(f"/?token={token}")

    assert response.status_code == 200
    assert f"/tasks/new?token={token}" in response.text
    assert f"/workers?token={token}" not in response.text


def test_worker_nav_hides_task_links(app_client):
    _, token = create_api_user(app_client, "worker", "worker")

    response = app_client.get(f"/workers?token={token}")

    assert response.status_code == 200
    assert f"/workers?token={token}" in response.text
    assert f"/tasks/new?token={token}" not in response.text
    assert f'href="/?token={token}"' not in response.text


def test_post_tasks_creates_task_and_redirects_to_detail(app_client):
    _, token = create_api_user(app_client, "requester", "requester")

    response = app_client.post(
        "/tasks",
        data={
            "token": token,
            "title": "Summarize logs",
            "prompt": "Find the failure",
            "priority": "4",
            "max_attempts": "2",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/tasks/1?token=")

    detail = app_client.get(response.headers["location"])
    assert detail.status_code == 200
    assert "Summarize logs" in detail.text
    assert "Find the failure" in detail.text


def test_new_task_page_has_execution_scope_choices(app_client):
    _, token = create_api_user(app_client, "requester", "requester")

    response = app_client.get(f"/tasks/new?token={token}")

    assert response.status_code == 200
    assert 'name="execution_scope"' in response.text
    assert 'value="self_only"' in response.text
    assert 'value="shared"' in response.text
    assert 'value="assigned"' in response.text


def test_post_tasks_creates_self_only_task(app_client):
    requester_id, token = create_api_user(app_client, "requester", "requester")

    response = app_client.post(
        "/tasks",
        data={
            "token": token,
            "title": "Private UI",
            "prompt": "Sensitive prompt",
            "priority": "0",
            "max_attempts": "3",
            "execution_scope": "self_only",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    conn = app_db(app_client)
    try:
        task = conn.execute(
            "select * from tasks where requester_id = ?",
            (requester_id,),
        ).fetchone()
    finally:
        conn.close()
    assert task["execution_scope"] == "self_only"


def test_task_pages_show_token_usage_and_source(app_client):
    requester_id, token = create_api_user(app_client, "requester", "requester")
    worker_user_id, _ = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Token task", "Prompt")
        worker_id = register_worker(conn, worker_user_id, "my-laptop")
        claim_task(conn, worker_id, lease_seconds=60)
        run_id = start_task(conn, task_id, worker_id)
        conn.execute(
            """
            update runs
            set status = 'completed',
                finished_at = current_timestamp,
                exit_code = 0,
                stdout = 'ok',
                input_tokens = 10,
                output_tokens = 5,
                total_tokens = 15,
                token_source = 'reported'
            where id = ?
            """,
            (run_id,),
        )
        conn.execute("update tasks set status = 'completed' where id = ?", (task_id,))
        conn.commit()
    finally:
        conn.close()

    board = app_client.get(f"/?token={token}")
    detail = app_client.get(f"/tasks/{task_id}?token={token}")

    assert board.status_code == 200
    assert "15" in board.text
    assert "已上报" in board.text
    assert detail.status_code == 200
    assert "输入" in detail.text
    assert "10" in detail.text
    assert "输出" in detail.text
    assert "5" in detail.text
    assert "合计" in detail.text
    assert "15" in detail.text
    assert "已上报" in detail.text


def test_workers_page_renders_registered_worker(app_client):
    worker_user_id, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        register_worker(conn, worker_user_id, "my-laptop")
    finally:
        conn.close()

    response = app_client.get(f"/workers?token={worker_token}")

    assert response.status_code == 200
    assert "执行端" in response.text
    assert "my-laptop" in response.text


def test_worker_only_workers_page_shows_current_task_without_link(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    worker_user_id, worker_token = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Private task", "Prompt")
        worker_id = register_worker(conn, worker_user_id, "my-laptop")
        conn.execute(
            """
            update workers
            set status = 'busy',
                current_task_id = ?
            where id = ?
            """,
            (task_id, worker_id),
        )
        conn.commit()
    finally:
        conn.close()

    response = app_client.get(f"/workers?token={worker_token}")

    assert response.status_code == 200
    assert f"<td>{task_id}</td>" in response.text
    assert f"/tasks/{task_id}?token={worker_token}" not in response.text


def test_admin_workers_page_links_current_task(app_client):
    requester_id, _ = create_api_user(app_client, "requester", "requester")
    worker_user_id, _ = create_api_user(app_client, "worker", "worker")
    _, admin_token = create_api_user(app_client, "admin", "admin")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Visible task", "Prompt")
        worker_id = register_worker(conn, worker_user_id, "my-laptop")
        conn.execute(
            """
            update workers
            set status = 'busy',
                current_task_id = ?
            where id = ?
            """,
            (task_id, worker_id),
        )
        conn.commit()
    finally:
        conn.close()

    response = app_client.get(f"/workers?token={admin_token}")

    assert response.status_code == 200
    assert f"/tasks/{task_id}?token={admin_token}" in response.text


def test_retry_failed_task_keeps_attempts_and_requeues_when_attempts_remain(app_client):
    requester_id, requester_token = create_api_user(app_client, "requester", "requester")
    worker_user_id, _ = create_api_user(app_client, "worker", "worker")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Retry me", "Try again", max_attempts=2)
        worker_id = register_worker(conn, worker_user_id, "laptop")
        claim_task(conn, worker_id, lease_seconds=60)
        start_task(conn, task_id, worker_id)
        conn.execute(
            """
            update runs
            set status = 'failed',
                finished_at = current_timestamp,
                exit_code = 1,
                stderr = 'boom'
            where task_id = ?
            """,
            (task_id,),
        )
        conn.execute(
            """
            update tasks
            set status = 'failed',
                assigned_worker_id = ?,
                attempts = 1,
                lease_expires_at = datetime('now', '+60 seconds')
            where id = ?
            """,
            (worker_id, task_id),
        )
        conn.commit()
    finally:
        conn.close()

    response = app_client.post(
        f"/tasks/{task_id}/retry",
        data={"token": requester_token},
        follow_redirects=False,
    )

    assert response.status_code == 303
    conn = app_db(app_client)
    try:
        task = get_task(conn, task_id)
    finally:
        conn.close()
    assert task["status"] == "pending"
    assert task["attempts"] == 1
    assert task["assigned_worker_id"] is None
    assert task["lease_expires_at"] is None


def test_retry_rejects_task_at_max_attempts(app_client):
    requester_id, requester_token = create_api_user(app_client, "requester", "requester")
    conn = app_db(app_client)
    try:
        task_id = create_task(conn, requester_id, "Out of tries", "Stop", max_attempts=1)
        conn.execute(
            "update tasks set status = 'failed', attempts = 1 where id = ?",
            (task_id,),
        )
        conn.commit()
    finally:
        conn.close()

    response = app_client.post(
        f"/tasks/{task_id}/retry",
        data={"token": requester_token},
    )

    assert response.status_code == 409
    assert "maximum attempts" in response.text.lower()


def test_init_db_does_not_create_second_admin_token(tmp_path, capsys):
    from scripts import init_db

    db_path = tmp_path / "coordinator.sqlite3"

    class TestSettings:
        database_path = str(db_path)

    init_db.Settings = TestSettings

    init_db.main()
    first_output = capsys.readouterr().out
    init_db.main()
    second_output = capsys.readouterr().out

    conn = connect(str(db_path))
    try:
        admins = conn.execute(
            "select * from users where role = 'admin' and disabled_at is null"
        ).fetchall()
    finally:
        conn.close()

    assert "管理员 token:" in first_output
    assert "管理员已存在" in second_output
    assert "未创建新 token" in second_output
    assert len(admins) == 1


def test_create_user_script_prints_token_and_persists_user(tmp_path, capsys, monkeypatch):
    from scripts import create_user

    db_path = tmp_path / "coordinator.sqlite3"

    class TestSettings:
        database_path = str(db_path)

    create_user.Settings = TestSettings
    monkeypatch.setattr(
        "sys.argv",
        ["create_user.py", "--name", "teammate", "--role", "both"],
    )

    create_user.main()
    output = capsys.readouterr().out

    conn = connect(str(db_path))
    try:
        user = conn.execute(
            "select * from users where name = ?",
            ("teammate",),
        ).fetchone()
    finally:
        conn.close()

    assert user is not None
    assert user["role"] == "both"
    assert "用户 ID:" in output
    assert "角色: both" in output
    assert "token:" in output
