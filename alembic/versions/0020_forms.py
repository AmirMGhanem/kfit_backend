"""forms, form_fields, form_revisions, form_field_values + submissions.form_id

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-28

Moves the onboarding form out of the landing code into the database:
  1. create the four form tables;
  2. seed the onboarding form exactly as it was in landing/src/config/forms/
     onboarding.ts (0020_onboarding_form.json), plus the archived
     preferredMealsCount question that older submissions answered;
  3. revision 1 = a snapshot of that form;
  4. link every existing onboarding submission to the form + revision 1 and
     copy its answers into form_field_values. Any answer key that has no field
     gets an archived text field first, so nothing is dropped.
  5. verify: every (submission, key) pair in submissions.payload has exactly
     one form_field_values row with the same value — otherwise the migration
     raises and the whole transaction rolls back.

submissions.payload is not modified.
"""

import json
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEED = Path(__file__).with_name("0020_onboarding_form.json")

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB


def _uuid_pk() -> sa.Column:
    return sa.Column(
        "id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")
    )


def _ts(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    # Generic (non-onboarding) form submissions. Not used in this transaction.
    op.execute("ALTER TYPE submissiontype ADD VALUE IF NOT EXISTS 'generic'")

    op.create_table(
        "forms",
        _uuid_pk(),
        sa.Column("slug", sa.Text(), nullable=False, unique=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False, server_default="generic"),
        sa.Column(
            "requires_token", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column("token_ttl_hours", sa.Integer(), nullable=False, server_default="48"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("config", JSONB, nullable=False, server_default="{}"),
        sa.Column("current_revision", sa.Integer(), nullable=False, server_default="1"),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint("kind IN ('onboarding', 'generic')", name="ck_forms_kind"),
        sa.CheckConstraint("token_ttl_hours > 0", name="ck_forms_token_ttl"),
    )
    op.create_table(
        "form_fields",
        _uuid_pk(),
        sa.Column(
            "form_id", UUID, sa.ForeignKey("forms.id"), nullable=False, index=True
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("options", JSONB, nullable=True),
        sa.Column("config", JSONB, nullable=False, server_default="{}"),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "is_archived", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        _ts("created_at"),
        _ts("updated_at"),
        sa.UniqueConstraint("form_id", "name"),
    )
    op.create_table(
        "form_revisions",
        _uuid_pk(),
        sa.Column(
            "form_id", UUID, sa.ForeignKey("forms.id"), nullable=False, index=True
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("snapshot", JSONB, nullable=False),
        sa.Column("created_by", UUID, sa.ForeignKey("users.id"), nullable=True),
        _ts("created_at"),
        sa.UniqueConstraint("form_id", "revision"),
    )
    op.create_table(
        "form_field_values",
        _uuid_pk(),
        sa.Column(
            "submission_id",
            UUID,
            sa.ForeignKey("submissions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "field_id",
            UUID,
            sa.ForeignKey("form_fields.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("value", JSONB, nullable=False),
        _ts("created_at"),
        sa.UniqueConstraint("submission_id", "field_id"),
    )
    op.add_column(
        "submissions",
        sa.Column("form_id", UUID, sa.ForeignKey("forms.id"), nullable=True),
    )
    op.add_column(
        "submissions",
        sa.Column(
            "form_revision_id", UUID, sa.ForeignKey("form_revisions.id"), nullable=True
        ),
    )
    op.create_index("ix_submissions_form_id", "submissions", ["form_id"])

    _seed_and_backfill()


def _seed_and_backfill() -> None:
    conn = op.get_bind()
    seed = json.loads(SEED.read_text(encoding="utf-8"))
    f = seed["form"]

    form_id = conn.execute(
        sa.text(
            "INSERT INTO forms (slug, name, description, kind, requires_token,"
            " token_ttl_hours, is_active, config, current_revision)"
            " VALUES (:slug, :name, :description, :kind, :requires_token,"
            " :token_ttl_hours, :is_active, CAST(:config AS jsonb), 1) RETURNING id"
        ),
        {**f, "config": json.dumps(f["config"], ensure_ascii=False)},
    ).scalar_one()

    insert_field = sa.text(
        "INSERT INTO form_fields (form_id, name, type, options, config, position,"
        " is_system, is_archived) VALUES (:form_id, :name, :type,"
        " CAST(:options AS jsonb), CAST(:config AS jsonb), :position, :is_system,"
        " :is_archived)"
    )
    for fld in seed["fields"]:
        conn.execute(
            insert_field,
            {
                **fld,
                "form_id": form_id,
                "options": None
                if fld["options"] is None
                else json.dumps(fld["options"], ensure_ascii=False),
                "config": json.dumps(fld["config"], ensure_ascii=False),
            },
        )

    # Any answer key in existing submissions that the seed doesn't know about
    # becomes an archived text field, so its answers are carried over too.
    stray = (
        conn.execute(
            sa.text(
                "SELECT DISTINCT k FROM submissions, jsonb_object_keys(payload) k"
                " WHERE type = 'onboarding' AND k NOT IN"
                " (SELECT name FROM form_fields WHERE form_id = :fid) ORDER BY k"
            ),
            {"fid": form_id},
        )
        .scalars()
        .all()
    )
    next_pos = len(seed["fields"])
    for i, key in enumerate(stray):
        conn.execute(
            insert_field,
            {
                "form_id": form_id,
                "name": key,
                "type": "text",
                "options": None,
                "config": json.dumps({"label": key, "step": "review"}),
                "position": next_pos + i,
                "is_system": False,
                "is_archived": True,
            },
        )

    # Revision 1 — same snapshot shape as app/services/forms/service.py.
    rev_id = conn.execute(
        sa.text(
            "INSERT INTO form_revisions (form_id, revision, snapshot)"
            " SELECT f.id, 1, jsonb_build_object("
            "   'form', jsonb_build_object('slug', f.slug, 'name', f.name,"
            "     'description', f.description, 'kind', f.kind,"
            "     'requires_token', f.requires_token,"
            "     'token_ttl_hours', f.token_ttl_hours, 'is_active', f.is_active,"
            "     'config', f.config),"
            "   'fields', (SELECT jsonb_agg(jsonb_build_object('id', ff.id,"
            "     'name', ff.name, 'type', ff.type, 'options', ff.options,"
            "     'config', ff.config, 'position', ff.position,"
            "     'is_system', ff.is_system, 'is_archived', ff.is_archived)"
            "     ORDER BY ff.position) FROM form_fields ff WHERE ff.form_id = f.id))"
            " FROM forms f WHERE f.id = :fid RETURNING id"
        ),
        {"fid": form_id},
    ).scalar_one()

    conn.execute(
        sa.text(
            "UPDATE submissions SET form_id = :fid, form_revision_id = :rid"
            " WHERE type = 'onboarding'"
        ),
        {"fid": form_id, "rid": rev_id},
    )
    conn.execute(
        sa.text(
            "INSERT INTO form_field_values (submission_id, field_id, value, created_at)"
            " SELECT s.id, ff.id, e.value, s.submitted_at"
            " FROM submissions s"
            " CROSS JOIN LATERAL jsonb_each(s.payload) e(key, value)"
            " JOIN form_fields ff ON ff.form_id = :fid AND ff.name = e.key"
            " WHERE s.type = 'onboarding'"
        ),
        {"fid": form_id},
    )

    # Verify nothing was lost: every payload pair has its exact value row.
    missing = conn.execute(
        sa.text(
            "SELECT count(*) FROM submissions s"
            " CROSS JOIN LATERAL jsonb_each(s.payload) e(key, value)"
            " WHERE s.type = 'onboarding' AND NOT EXISTS ("
            "   SELECT 1 FROM form_field_values v"
            "   JOIN form_fields ff ON ff.id = v.field_id"
            "   WHERE v.submission_id = s.id AND ff.name = e.key AND v.value = e.value)"
        )
    ).scalar_one()
    unlinked = conn.execute(
        sa.text("SELECT count(*) FROM submissions WHERE form_id IS NULL")
    ).scalar_one()
    if missing or unlinked:
        raise RuntimeError(
            f"forms backfill check failed: {missing} answers not copied,"
            f" {unlinked} submissions not linked — rolling back"
        )


def downgrade() -> None:
    # submissions.payload was never changed, so dropping the copies loses nothing.
    op.drop_index("ix_submissions_form_id", table_name="submissions")
    op.drop_column("submissions", "form_revision_id")
    op.drop_column("submissions", "form_id")
    op.drop_table("form_field_values")
    op.drop_table("form_revisions")
    op.drop_table("form_fields")
    op.drop_table("forms")
    # The 'generic' submissiontype value stays (Postgres can't drop enum values).
