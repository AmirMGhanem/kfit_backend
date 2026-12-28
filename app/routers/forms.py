"""Public form endpoints used by the landing wizard.

GET  /api/forms/{slug}                 the wizard config (rendered dynamically)
GET  /api/forms/{slug}/tokens/{token}  check a link token before showing the form
POST /api/forms/{slug}/submissions     submit answers
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session
from app.models.form import Form, FormKind
from app.routers.submissions import _REQUIRED_IDENTITY_GROUPS
from app.services.forms import service as forms
from app.services.forms import tokens
from app.services.submission_analyzer import run_analysis
from app.services.submissions import create_form_submission
from app.services.webhooks import notify_new_submission

router = APIRouter(prefix="/api/forms", tags=["forms"])

# A client who opened a valid link can finish the form even if it expires
# while they fill it in.
SUBMIT_GRACE_SECONDS = 24 * 3600


async def _active_form(session: AsyncSession, slug: str) -> Form:
    form = await session.scalar(select(Form).where(Form.slug == slug))
    if form is None or not form.is_active:
        raise HTTPException(404, "form not found")
    return form


def _check_token(form: Form, token: str | None, grace: int = 0) -> int | None:
    if not form.requires_token:
        return None
    if not token:
        raise HTTPException(401, "this form needs a link token")
    try:
        return tokens.verify(
            token,
            form.slug,
            accept_legacy=form.kind == FormKind.onboarding,
            grace_seconds=grace,
        )
    except tokens.TokenError as e:
        raise HTTPException(e.status, str(e)) from None


@router.get("/{slug}")
async def get_form(
    slug: str, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    form = await _active_form(session, slug)
    return forms.render_public(form, await forms.load_fields(session, form.id))


class TokenOut(BaseModel):
    valid: bool
    expires_at: int | None


@router.get("/{slug}/tokens/{token}", response_model=TokenOut)
async def check_token(
    slug: str, token: str, session: AsyncSession = Depends(get_session)
) -> TokenOut:
    form = await _active_form(session, slug)
    return TokenOut(valid=True, expires_at=_check_token(form, token))


class SubmissionIn(BaseModel):
    token: str | None = None
    revision: int | None = Field(default=None, ge=1)
    client_submitted_at: datetime | None = None
    answers: dict[str, str | list[str]]


class SubmissionOut(BaseModel):
    submission_id: uuid.UUID
    client_id: uuid.UUID | None
    calculation_id: uuid.UUID | None = None


@router.post("/{slug}/submissions", response_model=SubmissionOut, status_code=201)
async def submit(
    slug: str,
    body: SubmissionIn,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> SubmissionOut:
    form = await _active_form(session, slug)
    _check_token(form, body.token, grace=SUBMIT_GRACE_SECONDS)
    fields, _ = await forms.fields_as_seen(session, form, body.revision)
    try:
        forms.validate_answers(fields, body.answers)
    except forms.FormError as e:
        raise HTTPException(422, {"errors": e.errors}) from None
    if form.kind == FormKind.onboarding:
        missing = [
            g[0]
            for g in _REQUIRED_IDENTITY_GROUPS
            if not any(body.answers.get(k) for k in g)
        ]
        if missing:
            raise HTTPException(422, {"errors": [f"missing {m}" for m in missing]})

    submission_id, client_id, calculation_id = await create_form_submission(
        session, form, body.answers, body.revision
    )
    if form.kind == FormKind.onboarding:
        background_tasks.add_task(run_analysis, submission_id)
        background_tasks.add_task(
            notify_new_submission, str(body.answers.get("phone") or "")
        )
    return SubmissionOut(
        submission_id=submission_id, client_id=client_id, calculation_id=calculation_id
    )
