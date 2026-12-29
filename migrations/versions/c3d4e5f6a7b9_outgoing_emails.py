"""emails approved for sending

Revision ID: c3d4e5f6a7b9
Revises: b2c3d4e5f6a7
Create Date: 2026-12-29 01:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


revision: str = 'c3d4e5f6a7b9'
down_revision: Union[str, Sequence[str], None] = 'b2c3d4e5f6a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    text = sqlmodel.sql.sqltypes.AutoString
    when = sqlmodel.sql.sqltypes.UTCDateTime
    op.create_table('outgoing',
    sa.Column('created_at', when(), nullable=False),
    sa.Column('updated_at', when(), nullable=False),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('message_id', sa.Integer(), nullable=False),
    sa.Column('enrollment_id', sa.Integer(), nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=False),
    sa.Column('recipient', text(), nullable=False),
    sa.Column('sender', text(), nullable=False),
    sa.Column('status', text(), nullable=False),
    sa.Column('batch', text(), nullable=False),
    sa.Column('send_after', when(), nullable=True),
    sa.Column('sent_at', when(), nullable=True),
    sa.Column('error', text(), nullable=False),
    sa.CheckConstraint("status IN ('approved', 'scheduled', 'sending', 'sent', 'held', 'unsure')",
                       name=op.f('ck_outgoing_status')),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaign.id'], name=op.f('fk_outgoing_campaign_id_campaign')),
    sa.ForeignKeyConstraint(['enrollment_id'], ['enrollment.id'], name=op.f('fk_outgoing_enrollment_id_enrollment')),
    sa.ForeignKeyConstraint(['message_id'], ['message.id'], name=op.f('fk_outgoing_message_id_message')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_outgoing')),
    sa.UniqueConstraint('message_id', name=op.f('uq_outgoing_message_id'))
    )
    with op.batch_alter_table('outgoing', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_outgoing_campaign_id'), ['campaign_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_outgoing_enrollment_id'), ['enrollment_id'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('outgoing', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_outgoing_enrollment_id'))
        batch_op.drop_index(batch_op.f('ix_outgoing_campaign_id'))
    op.drop_table('outgoing')
