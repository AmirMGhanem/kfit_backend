"""Admin-managed forms.

forms            — one row per form; its slug is the public URL (k-fit.co.il/<slug>).
form_fields      — the questions, rendered dynamically by the landing wizard.
form_revisions   — a snapshot of the form + fields taken on every save, so each
                   submission keeps the exact questions it answered.
form_field_values — one row per answered question of a submission.
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedAtMixin, UpdatedAtMixin, UUIDPKMixin


class FormKind(enum.StrEnum):
    # onboarding: creates the client + runs the calorie calculator and the
    # welcome-call analysis. generic: links the submission to the client only.
    onboarding = "onboarding"
    generic = "generic"


class Form(Base, UUIDPKMixin, CreatedAtMixin, UpdatedAtMixin):
    __tablename__ = "forms"

    slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False, default=FormKind.generic)
    requires_token: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    token_ttl_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=48)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # meta, welcome, success, steps[{id, title, subtitle, nextStepName, note, type}]
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    fields: Mapped[list["FormField"]] = relationship(
        back_populates="form", order_by="FormField.position", cascade="all"
    )


class FormField(Base, UUIDPKMixin, CreatedAtMixin, UpdatedAtMixin):
    __tablename__ = "form_fields"
    __table_args__ = (UniqueConstraint("form_id", "name"),)

    form_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("forms.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)  # the answer key
    type: Mapped[str] = mapped_column(Text, nullable=False)
    options: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    # label, step, required, placeholder, hint, validation, showIf, accept, ...
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Read by backend code (client record, calculator, meal planner): wording is
    # editable, but it can't be removed and its name/type/option values are fixed.
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    form: Mapped[Form] = relationship(back_populates="fields")


class FormRevision(Base, UUIDPKMixin, CreatedAtMixin):
    __tablename__ = "form_revisions"
    __table_args__ = (UniqueConstraint("form_id", "revision"),)

    form_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("forms.id"), nullable=False, index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )


class FormFieldValue(Base, UUIDPKMixin):
    __tablename__ = "form_field_values"
    __table_args__ = (UniqueConstraint("submission_id", "field_id"),)

    submission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("submissions.id"), nullable=False, index=True
    )
    field_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("form_fields.id"), nullable=False, index=True
    )
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
