import sqlite3


def register_worker(conn: sqlite3.Connection, user_id: int, name: str) -> int:
    existing = conn.execute(
        "select id from workers where user_id = ? and name = ?",
        (user_id, name),
    ).fetchone()
    if existing:
        worker_id = int(existing["id"])
        conn.execute(
            """
            update workers
            set status = case when current_task_id is null then 'online' else 'busy' end,
                last_seen_at = current_timestamp
            where id = ?
            """,
            (worker_id,),
        )
        conn.commit()
        return worker_id

    cur = conn.execute(
        "insert into workers (user_id, name, status) values (?, ?, 'online')",
        (user_id, name),
    )
    conn.commit()
    return int(cur.lastrowid)


def heartbeat_worker(conn: sqlite3.Connection, worker_id: int) -> None:
    conn.execute(
        """
        update workers
        set last_seen_at = current_timestamp,
            status = case when current_task_id is null then 'online' else 'busy' end
        where id = ?
        """,
        (worker_id,),
    )
    conn.commit()
