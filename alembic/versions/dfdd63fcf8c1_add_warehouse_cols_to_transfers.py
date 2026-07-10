"""add_warehouse_cols_to_transfers

Revision ID: dfdd63fcf8c1
Revises: e68831ee3854
Create Date: 2026-07-09 20:27:36.925376

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'dfdd63fcf8c1'
down_revision: Union[str, None] = 'e68831ee3854'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with open(f"alembic/sql/{revision}/up.sql", encoding="utf-8") as file:
        op.execute(file.read())


def downgrade() -> None:
    with open(f"alembic/sql/{revision}/down.sql", encoding="utf-8") as file:
        op.execute(file.read())