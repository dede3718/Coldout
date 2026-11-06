"""campaign example fidelity (1 rigid .. 5 flexible)

Revision ID: a1b2c3d4e5f6
Revises: ef56ab78cd90
Create Date: 2026-11-06 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, Sequence[str], None] = 'ef56ab78cd90'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing campaigns get 4: exactly how example emails were used before this setting existed.
    with op.batch_alter_table('campaign', schema=None) as batch_op:
        batch_op.add_column(sa.Column('example_fidelity', sa.Integer(), nullable=False, server_default='4'))


def downgrade() -> None:
    with op.batch_alter_table('campaign', schema=None) as batch_op:
        batch_op.drop_column('example_fidelity')
