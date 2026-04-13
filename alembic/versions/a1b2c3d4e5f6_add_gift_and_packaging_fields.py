"""add gift and packaging fields

Revision ID: a1b2c3d4e5f6
Revises: b5f0346522ee
Create Date: 2026-04-12 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, Sequence[str], None] = 'b5f0346522ee'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('orders', sa.Column('gift_name', sa.String(length=500), nullable=True))
    op.add_column('orders', sa.Column('gift_shape', sa.String(length=20), nullable=True))
    op.add_column('orders', sa.Column('packaging_option', sa.String(length=50), nullable=True))
    op.add_column('orders', sa.Column('box_design', sa.String(length=100), nullable=True))
    op.add_column('orders', sa.Column('warehouse', sa.String(length=50), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('orders', 'warehouse')
    op.drop_column('orders', 'box_design')
    op.drop_column('orders', 'packaging_option')
    op.drop_column('orders', 'gift_shape')
    op.drop_column('orders', 'gift_name')
