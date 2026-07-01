from contextlib import contextmanager
import sqlite3
from typing import Iterator


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma foreign_keys = on")
    conn.execute("pragma busy_timeout = 5000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        create table if not exists users (
            id integer primary key,
            name text not null,
            token_hash text not null unique,
            role text not null check (role in ('admin', 'requester', 'worker', 'both')),
            disabled_at text,
            created_at text not null default current_timestamp
        );

        create table if not exists tasks (
            id integer primary key,
            title text not null,
            prompt text not null,
            status text not null check (status in ('pending', 'leased', 'running', 'completed', 'failed', 'cancelled')),
            requester_id integer not null references users(id),
            assigned_worker_id integer references workers(id),
            execution_scope text not null default 'shared' check (execution_scope in ('self_only', 'shared', 'assigned')),
            priority integer not null default 0,
            attempts integer not null default 0,
            max_attempts integer not null default 3,
            lease_expires_at text,
            created_at text not null default current_timestamp,
            updated_at text not null default current_timestamp
        );

        create table if not exists task_allowed_worker_users (
            task_id integer not null references tasks(id) on delete cascade,
            user_id integer not null references users(id),
            primary key (task_id, user_id)
        );

        create table if not exists workers (
            id integer primary key,
            user_id integer not null references users(id),
            name text not null,
            status text not null check (status in ('online', 'busy', 'offline')),
            last_seen_at text not null default current_timestamp,
            current_task_id integer references tasks(id),
            created_at text not null default current_timestamp,
            unique(user_id, name)
        );

        create table if not exists runs (
            id integer primary key,
            task_id integer not null references tasks(id),
            worker_id integer not null references workers(id),
            status text not null,
            started_at text not null default current_timestamp,
            finished_at text,
            exit_code integer,
            stdout text,
            stderr text,
            error_message text,
            input_tokens integer,
            output_tokens integer,
            total_tokens integer,
            token_source text check (token_source in ('reported', 'estimated', 'unknown'))
        );

        create table if not exists events (
            id integer primary key,
            task_id integer references tasks(id),
            actor_user_id integer references users(id),
            type text not null,
            message text not null,
            created_at text not null default current_timestamp
        );
        """
    )
    _ensure_column(
        conn,
        "tasks",
        "execution_scope",
        "text not null default 'shared' check (execution_scope in ('self_only', 'shared', 'assigned'))",
    )
    _ensure_column(conn, "runs", "input_tokens", "integer")
    _ensure_column(conn, "runs", "output_tokens", "integer")
    _ensure_column(conn, "runs", "total_tokens", "integer")
    _ensure_column(
        conn,
        "runs",
        "token_source",
        "text check (token_source in ('reported', 'estimated', 'unknown'))",
    )
    conn.commit()


def _ensure_column(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
    column_definition: str,
) -> None:
    columns = {
        row["name"]
        for row in conn.execute(f"pragma table_info({table_name})").fetchall()
    }
    if column_name not in columns:
        conn.execute(f"alter table {table_name} add column {column_name} {column_definition}")
