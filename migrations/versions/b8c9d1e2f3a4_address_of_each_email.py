"""which of your addresses each email was sent from or arrived at

Revision ID: b8c9d1e2f3a4
Revises: a7b8c9d1e2f3
Create Date: 2026-12-29 14:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8c9d1e2f3a4'
down_revision: Union[str, Sequence[str], None] = 'a7b8c9d1e2f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('mailevent', sa.Column('account', sa.String(), nullable=False, server_default=''))


def downgrade() -> None:
    op.drop_column('mailevent', 'account')
