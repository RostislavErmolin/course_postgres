"""worker_deliveries_view_and_perms

Revision ID: 92dc7bfcf368
Revises: dfdd63fcf8c1
Create Date: 2026-07-09 21:48:16.155301

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '92dc7bfcf368'
down_revision: Union[str, None] = 'dfdd63fcf8c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with open(f"alembic/sql/{revision}/up.sql", encoding="utf-8") as file:
        op.execute(file.read())


def downgrade() -> None:
    with open(f"alembic/sql/{revision}/down.sql", encoding="utf-8") as file:
        op.execute(file.read())