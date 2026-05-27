"""add abandonment tracking fields

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-05-26 21:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c3d4e5f6a7b8'
down_revision: Union[str, Sequence[str], None] = 'b2c3d4e5f6a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('last_step', sa.String(length=50), nullable=True))
    op.add_column('orders', sa.Column('last_activity_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        'orders',
        sa.Column('notified_abandoned', sa.Boolean(), nullable=False, server_default=sa.text('false')),
    )
    op.add_column('orders', sa.Column('abandon_reason', sa.String(length=20), nullable=True))
    # Индекс для быстрого сканирования отвалившихся
    op.create_index(
        'ix_orders_abandonment_scan',
        'orders',
        ['status', 'notified_abandoned', 'last_activity_at'],
    )


def downgrade() -> None:
    op.drop_index('ix_orders_abandonment_scan', table_name='orders')
    op.drop_column('orders', 'abandon_reason')
    op.drop_column('orders', 'notified_abandoned')
    op.drop_column('orders', 'last_activity_at')
    op.drop_column('orders', 'last_step')
