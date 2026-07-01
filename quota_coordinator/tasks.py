import sqlite3


EXECUTION_SCOPES = {"self_only", "shared", "assigned"}


def create_task(
    conn: sqlite3.Connection,
    requester_id: int,
    title: str,
    prompt: str,
    priority: int = 0,
    max_attempts: int = 3,
    execution_scope: str = "shared",
    allowed_worker_user_ids: list[int] | None = None,
) -> int:
    title = title.strip()
    prompt = prompt.strip()
    if not title:
        raise ValueError("title cannot be empty")
    if not prompt:
        raise ValueError("prompt cannot be empty")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    if execution_scope not in EXECUTION_SCOPES:
        raise ValueError("invalid execution_scope")
    allowed_worker_user_ids = allowed_worker_user_ids or []
    if execution_scope == "assigned" and not allowed_worker_user_ids:
        raise ValueError("assigned tasks require allowed workers")

    cur = conn.execute(
        """
        insert into tasks (
            title,
            prompt,
            status,
            requester_id,
            execution_scope,
            priority,
            max_attempts
        )
        values (?, ?, 'pending', ?, ?, ?, ?)
        """,
        (title, prompt, requester_id, execution_scope, priority, max_attempts),
    )
    task_id = int(cur.lastrowid)
    for user_id in sorted(set(allowed_worker_user_ids)):
        conn.execute(
            """
            insert into task_allowed_worker_users (task_id, user_id)
            values (?, ?)
            """,
            (task_id, user_id),
        )
    conn.execute(
        "insert into events (task_id, actor_user_id, type, message) values (?, ?, ?, ?)",
        (task_id, requester_id, "task.created", "Task created"),
    )
    conn.commit()
    return task_id


def get_task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute("select * from tasks where id = ?", (task_id,)).fetchone()


def list_tasks(
    conn: sqlite3.Connection,
    status: str | None,
    requester_id: int | None,
) -> list[sqlite3.Row]:
    cleanup_stale_state(conn)
    query = """
        select tasks.*,
               token_totals.total_tokens,
               token_totals.token_source
        from tasks
        left join (
            select task_id,
                   sum(total_tokens) as total_tokens,
                   case
                       when sum(case when token_source = 'estimated' then 1 else 0 end) > 0
                           then 'estimated'
                       when sum(case when token_source = 'reported' then 1 else 0 end) > 0
                           then 'reported'
                       else 'unknown'
                   end as token_source
            from runs
            where total_tokens is not null
            group by task_id
        ) as token_totals on token_totals.task_id = tasks.id
        where 1 = 1
    """
    args: list[object] = []
    if status:
        query += " and tasks.status = ?"
        args.append(status)
    if requester_id is not None:
        query += " and tasks.requester_id = ?"
        args.append(requester_id)
    query += " order by tasks.priority desc, tasks.created_at asc, tasks.id asc"
    return list(conn.execute(query, args).fetchall())


def claim_task(
    conn: sqlite3.Connection,
    worker_id: int,
    lease_seconds: int,
) -> sqlite3.Row | None:
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be at least 1")
    cleanup_stale_state(conn)
    try:
        conn.execute("begin immediate")
        worker = conn.execute(
            "select user_id, status, current_task_id from workers where id = ?",
            (worker_id,),
        ).fetchone()
        if (
            worker is None
            or worker["status"] != "online"
            or worker["current_task_id"] is not None
        ):
            conn.rollback()
            return None

        task = conn.execute(
            """
            select * from tasks
            where attempts < max_attempts
              and (
                  status = 'pending'
                  or (
                      status in ('leased', 'running')
                      and lease_expires_at < datetime('now')
                  )
              )
              and (
                  execution_scope = 'shared'
                  or (
                      execution_scope = 'self_only'
                      and requester_id = ?
                  )
                  or (
                      execution_scope = 'assigned'
                      and exists (
                          select 1
                          from task_allowed_worker_users
                          where task_allowed_worker_users.task_id = tasks.id
                            and task_allowed_worker_users.user_id = ?
                      )
                  )
              )
            order by priority desc, created_at asc, id asc
            limit 1
            """,
            (worker["user_id"], worker["user_id"]),
        ).fetchone()
        if task is None:
            conn.rollback()
            return None

        previous_worker_id = task["assigned_worker_id"]
        if task["status"] == "running" and previous_worker_id is not None:
            conn.execute(
                """
                update runs
                set status = 'failed',
                    finished_at = current_timestamp,
                    exit_code = -1,
                    error_message = 'Lease expired before worker finished'
                where task_id = ?
                  and worker_id = ?
                  and status = 'running'
                  and finished_at is null
                """,
                (task["id"], previous_worker_id),
            )

        if previous_worker_id is not None and previous_worker_id != worker_id:
            conn.execute(
                """
                update workers
                set status = case when status = 'busy' then 'online' else status end,
                    current_task_id = null
                where id = ?
                  and current_task_id = ?
                """,
                (previous_worker_id, task["id"]),
            )

        cur = conn.execute(
            """
            update tasks
            set status = 'leased',
                assigned_worker_id = ?,
                attempts = attempts + 1,
                lease_expires_at = datetime('now', ?),
                updated_at = current_timestamp
            where id = ?
              and attempts < max_attempts
              and (
                  status = 'pending'
                  or (
                      status in ('leased', 'running')
                      and lease_expires_at < datetime('now')
                  )
              )
            """,
            (worker_id, f"+{lease_seconds} seconds", task["id"]),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return None

        cur = conn.execute(
            """
            update workers
            set status = 'busy',
                current_task_id = ?
            where id = ?
              and current_task_id is null
              and status = 'online'
            """,
            (task["id"], worker_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return None

        conn.commit()
        return get_task(conn, int(task["id"]))
    except Exception:
        conn.rollback()
        raise


def start_task(conn: sqlite3.Connection, task_id: int, worker_id: int) -> int:
    try:
        conn.execute("begin immediate")
        cur = conn.execute(
            """
            update tasks
            set status = 'running',
                updated_at = current_timestamp
            where id = ?
              and assigned_worker_id = ?
              and status = 'leased'
              and lease_expires_at > datetime('now')
            """,
            (task_id, worker_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise ValueError("task is not leased to this worker with a valid lease")

        cur = conn.execute(
            "insert into runs (task_id, worker_id, status) values (?, ?, 'running')",
            (task_id, worker_id),
        )
        conn.commit()
        return int(cur.lastrowid)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def cleanup_stale_state(conn: sqlite3.Connection, worker_stale_seconds: int = 30) -> None:
    try:
        conn.execute("begin immediate")
        conn.execute(
            """
            update workers
            set status = 'offline'
            where status = 'online'
              and current_task_id is null
              and last_seen_at < datetime('now', ?)
            """,
            (f"-{worker_stale_seconds} seconds",),
        )

        expired_tasks = conn.execute(
            """
            select * from tasks
            where status in ('leased', 'running')
              and lease_expires_at < datetime('now')
            """
        ).fetchall()
        for task in expired_tasks:
            task_id = int(task["id"])
            worker_id = task["assigned_worker_id"]
            if task["status"] == "running" and worker_id is not None:
                conn.execute(
                    """
                    update runs
                    set status = 'failed',
                        finished_at = current_timestamp,
                        exit_code = -1,
                        error_message = 'Lease expired before worker finished'
                    where task_id = ?
                      and worker_id = ?
                      and status = 'running'
                      and finished_at is null
                    """,
                    (task_id, worker_id),
                )

            if worker_id is not None:
                _release_worker(conn, int(worker_id), task_id)

            if task["attempts"] >= task["max_attempts"]:
                status = "failed"
                event_type = "task.failed"
                message = "Task failed after maximum attempts"
            else:
                status = "pending"
                event_type = "task.requeued"
                message = "Task returned to queue after lease expiry"

            conn.execute(
                """
                update tasks
                set status = ?,
                    assigned_worker_id = null,
                    lease_expires_at = null,
                    updated_at = current_timestamp
                where id = ?
                """,
                (status, task_id),
            )
            conn.execute(
                "insert into events (task_id, actor_user_id, type, message) values (?, ?, ?, ?)",
                (task_id, None, event_type, message),
            )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def cancel_task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    try:
        conn.execute("begin immediate")
        task = conn.execute("select * from tasks where id = ?", (task_id,)).fetchone()
        if task is None:
            conn.rollback()
            raise ValueError("task not found")
        if task["status"] in {"completed", "failed"}:
            conn.rollback()
            raise ValueError("task cannot be cancelled")

        worker_id = task["assigned_worker_id"]
        if task["status"] == "running" and worker_id is not None:
            conn.execute(
                """
                update runs
                set status = 'failed',
                    finished_at = current_timestamp,
                    exit_code = -1,
                    error_message = 'Task cancelled'
                where task_id = ?
                  and worker_id = ?
                  and status = 'running'
                  and finished_at is null
                """,
                (task_id, worker_id),
            )

        if worker_id is not None:
            _release_worker(conn, worker_id, task_id)

        conn.execute(
            """
            update tasks
            set status = 'cancelled',
                assigned_worker_id = null,
                lease_expires_at = null,
                updated_at = current_timestamp
            where id = ?
            """,
            (task_id,),
        )
        conn.commit()
        return get_task(conn, task_id)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def fail_task(
    conn: sqlite3.Connection,
    task_id: int,
    worker_id: int,
    error_message: str,
) -> None:
    try:
        conn.execute("begin immediate")
        task = conn.execute(
            """
            select * from tasks
            where id = ?
              and assigned_worker_id = ?
              and status in ('leased', 'running')
            """,
            (task_id, worker_id),
        ).fetchone()
        if task is None:
            conn.rollback()
            raise ValueError("task is not leased or running for this worker")

        if task["status"] == "running":
            cur = conn.execute(
                """
                update runs
                set status = 'failed',
                    finished_at = current_timestamp,
                    exit_code = 1,
                    stderr = ?,
                    error_message = ?
                where task_id = ?
                  and worker_id = ?
                  and status = 'running'
                  and finished_at is null
                """,
                (error_message, error_message, task_id, worker_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                raise ValueError("no active run exists for this task and worker")

        conn.execute(
            """
            update tasks
            set status = 'failed',
                assigned_worker_id = null,
                lease_expires_at = null,
                updated_at = current_timestamp
            where id = ?
            """,
            (task_id,),
        )
        _release_worker(conn, worker_id, task_id)
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _release_worker(conn: sqlite3.Connection, worker_id: int, task_id: int) -> None:
    conn.execute(
        """
        update workers
        set status = case when status = 'busy' then 'online' else status end,
            current_task_id = null
        where id = ?
          and current_task_id = ?
        """,
        (worker_id, task_id),
    )


def finish_task(
    conn: sqlite3.Connection,
    task_id: int,
    worker_id: int,
    exit_code: int,
    stdout: str,
    stderr: str,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    total_tokens: int | None = None,
    token_source: str | None = None,
) -> None:
    status = "completed" if exit_code == 0 else "failed"
    try:
        conn.execute("begin immediate")
        task = conn.execute(
            """
            select id from tasks
            where id = ?
              and assigned_worker_id = ?
              and status = 'running'
            """,
            (task_id, worker_id),
        ).fetchone()
        if task is None:
            conn.rollback()
            raise ValueError("task is not running for this worker")

        cur = conn.execute(
            """
            update runs
            set status = ?,
                finished_at = current_timestamp,
                exit_code = ?,
                stdout = ?,
                stderr = ?,
                input_tokens = ?,
                output_tokens = ?,
                total_tokens = ?,
                token_source = ?
            where task_id = ?
              and worker_id = ?
              and status = 'running'
              and finished_at is null
            """,
            (
                status,
                exit_code,
                stdout,
                stderr,
                input_tokens,
                output_tokens,
                total_tokens,
                token_source,
                task_id,
                worker_id,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise ValueError("no active run exists for this task and worker")

        conn.execute(
            "update tasks set status = ?, updated_at = current_timestamp where id = ?",
            (status, task_id),
        )
        conn.execute(
            """
            update workers
            set status = 'online',
                current_task_id = null
            where id = ?
              and current_task_id = ?
            """,
            (worker_id, task_id),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
