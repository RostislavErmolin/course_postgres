from dataclasses import dataclass

from psycopg.rows import class_row

from db import get_conn


@dataclass
class User:
    id: int
    username: str
    role: str
    warehouse_id: int | None = None


def find_user_by_login_and_pass(username: str, password: str) -> User | None:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(User)) as cur:
        cur.execute(
            """SELECT id, username, role, warehouse_id FROM auth.users
            WHERE username = %s AND password = crypt(%s, password)""",
            (username, password),
        )
        return cur.fetchone()


def get_user(id_: int) -> User:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(User)) as cur:
        cur.execute(
            "SELECT id, username, role, warehouse_id FROM auth.users WHERE id = %s",
            (id_,),
        )
        user = cur.fetchone()
        if user is None:
            raise RuntimeError(f"User with id {id_} not found")
        return user
