"""several email accounts: which one a campaign sends from, and which calendar a meeting is in

Revision ID: a7b8c9d1e2f3
Revises: f6a7b8c9d1e2
Create Date: 2026-12-29 14:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7b8c9d1e2f3'
down_revision: Union[str, Sequence[str], None] = 'f6a7b8c9d1e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('campaign', sa.Column('send_from', sa.String(), nullable=False, server_default=''))
    op.add_column('meeting', sa.Column('account', sa.String(), nullable=False, server_default=''))


def downgrade() -> None:
    op.drop_column('meeting', 'account')
    op.drop_column('campaign', 'send_from')
