"""the stage "Follow-up due" becomes "Follow-up sent"

A follow-up being due is now worked out, not a stage. Contacts in it who never got a follow-up go back to
"Contacted", where they show as due; the others got one, so they stay. A stage you renamed keeps its name.

Revision ID: f6a7b8c9d1e2
Revises: e5f6a7b8c9d1
Create Date: 2026-12-29 13:00:00

"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f6a7b8c9d1e2'
down_revision: Union[str, Sequence[str], None] = 'e5f6a7b8c9d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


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
    _rename("follow_up", "Follow-up due", "Follow-up sent")
    # stage_entered_at stays: they have been waiting since then.
    op.get_bind().execute(sa.text(
        "UPDATE enrollment SET stage_id = (SELECT c.id FROM stage AS c WHERE c.campaign_id = enrollment.campaign_id "
        "AND c.system_role = 'contacted') WHERE follow_up_count = 0 "
        "AND stage_id IN (SELECT id FROM stage WHERE system_role = 'follow_up') "
        "AND EXISTS (SELECT 1 FROM stage AS c WHERE c.campaign_id = enrollment.campaign_id "
        "AND c.system_role = 'contacted')"))


def downgrade() -> None:
    _rename("follow_up", "Follow-up sent", "Follow-up due")
