"""mail event reply text

Revision ID: 7c1d2e3f4a5b
Revises: 0598c0619908
Create Date: 2026-10-08 14:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '7c1d2e3f4a5b'
down_revision: Union[str, Sequence[str], None] = '0598c0619908'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('mailevent', schema=None) as batch_op:
        batch_op.add_column(sa.Column('body', sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('mailevent', schema=None) as batch_op:
        batch_op.drop_column('body')
