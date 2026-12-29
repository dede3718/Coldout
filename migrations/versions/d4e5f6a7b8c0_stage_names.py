"""rename two built-in stages: "Needs reply" and "Awaiting reply"

Only the names change: a contact points to a stage by its id. Stages you renamed yourself are left alone, and so
is a campaign that already has a stage with the new name. Downgrading puts the old names back.

Revision ID: d4e5f6a7b8c0
Revises: c3d4e5f6a7b9
Create Date: 2026-12-29 12:10:00

"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd4e5f6a7b8c0'
down_revision: Union[str, Sequence[str], None] = 'c3d4e5f6a7b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAMES = [("your_turn", "Get back to them", "Needs reply"), ("their_turn", "Waiting on them", "Awaiting reply")]


def _rename(role: str, old: str, new: str) -> None:
    db = op.get_bind()
    db.execute(sa.text(
        "UPDATE stage SET name = :new WHERE system_role = :role AND name = :old AND NOT EXISTS "
        "(SELECT 1 FROM stage AS other WHERE other.campaign_id = stage.campaign_id AND other.archived_at IS NULL "
        "AND lower(other.name) = lower(:new))"), {"new": new, "old": old, "role": role})
    for id_, stages in db.execute(sa.text("SELECT id, stages FROM pipelinetemplate")).all():
        stages = json.loads(stages)
        if any(s["name"].lower() == new.lower() for s in stages):
            continue
        for s in stages:
            if s.get("role") == role and s["name"] == old:
                s["name"] = new
        db.execute(sa.text("UPDATE pipelinetemplate SET stages = :stages WHERE id = :id"),
                   {"stages": json.dumps(stages), "id": id_})


def upgrade() -> None:
    for role, old, new in NAMES:
        _rename(role, old, new)


def downgrade() -> None:
    for role, old, new in NAMES:
        _rename(role, new, old)
