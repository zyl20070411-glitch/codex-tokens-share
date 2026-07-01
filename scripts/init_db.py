from quota_coordinator.auth import create_user, generate_token
from quota_coordinator.config import Settings
from quota_coordinator.db import connect, init_db


def main() -> None:
    settings = Settings()
    conn = connect(settings.database_path)
    try:
        init_db(conn)
        existing_admin = conn.execute(
            """
            select id from users
            where role = 'admin'
              and disabled_at is null
            limit 1
            """
        ).fetchone()
        if existing_admin is not None:
            print("管理员已存在，未创建新 token。")
            return

        token = generate_token()
        create_user(conn, "admin", "admin", token)
        print("管理员 token:")
        print(token)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
