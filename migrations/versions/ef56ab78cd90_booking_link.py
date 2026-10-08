"""campaign booking link

Revision ID: ef56ab78cd90
Revises: cd34ef56ab78
Create Date: 2026-10-09 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'ef56ab78cd90'
down_revision: Union[str, Sequence[str], None] = 'cd34ef56ab78'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('campaign', schema=None) as batch_op:
        batch_op.add_column(sa.Column('booking_link', sa.String(), nullable=False, server_default=''))


def downgrade() -> None:
    with op.batch_alter_table('campaign', schema=None) as batch_op:
        batch_op.drop_column('booking_link')
