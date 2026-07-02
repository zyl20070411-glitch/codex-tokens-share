import argparse

from quota_coordinator.auth import VALID_ROLES, create_user, generate_token
from quota_coordinator.config import Settings
from quota_coordinator.db import connect, init_db


def main() -> None:
    parser = argparse.ArgumentParser(description="创建 Codex 额度协调器用户")
    parser.add_argument("--name", required=True, help="用户名称")
    parser.add_argument(
        "--role",
        required=True,
        choices=sorted(VALID_ROLES),
        help="用户角色：admin、requester、worker 或 both",
    )
    args = parser.parse_args()

    settings = Settings()
    conn = connect(settings.database_path)
    try:
        init_db(conn)
        token = generate_token()
        user_id = create_user(conn, args.name, args.role, token)
    finally:
        conn.close()

    print(f"用户 ID: {user_id}")
    print(f"名称: {args.name}")
    print(f"角色: {args.role}")
    print("token:")
    print(token)


if __name__ == "__main__":
    main()
