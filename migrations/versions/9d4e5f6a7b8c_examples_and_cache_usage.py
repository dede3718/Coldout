"""campaign example emails + prompt cache usage

Revision ID: 9d4e5f6a7b8c
Revises: 7c1d2e3f4a5b
Create Date: 2026-10-08 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '9d4e5f6a7b8c'
down_revision: Union[str, Sequence[str], None] = '7c1d2e3f4a5b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('campaign', schema=None) as batch_op:
        batch_op.add_column(sa.Column('example_emails', sa.String(), nullable=False, server_default=''))
    with op.batch_alter_table('aicall', schema=None) as batch_op:
        batch_op.add_column(sa.Column('cache_write_tokens', sa.Integer(), nullable=False, server_default='0'))
        batch_op.add_column(sa.Column('cache_read_tokens', sa.Integer(), nullable=False, server_default='0'))


def downgrade() -> None:
    with op.batch_alter_table('aicall', schema=None) as batch_op:
        batch_op.drop_column('cache_read_tokens')
        batch_op.drop_column('cache_write_tokens')
    with op.batch_alter_table('campaign', schema=None) as batch_op:
        batch_op.drop_column('example_emails')
