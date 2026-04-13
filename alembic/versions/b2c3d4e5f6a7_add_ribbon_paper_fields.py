"""add ribbon and paper fields

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-04-12 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b2c3d4e5f6a7'
down_revision: Union[str, Sequence[str], None] = 'a1b2c3d4e5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('selected_ribbon', sa.String(length=100), nullable=True))
    op.add_column('orders', sa.Column('selected_paper', sa.String(length=100), nullable=True))


def downgrade() -> None:
    op.drop_column('orders', 'selected_paper')
    op.drop_column('orders', 'selected_ribbon')
