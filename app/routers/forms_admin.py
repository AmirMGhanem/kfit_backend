"""Form manager (admin panel).

Read: staff. Create / edit / restore / delete: admin.

  GET    /api/admin/forms/field-types
  GET    /api/admin/forms                         list
  POST   /api/admin/forms                         create
  GET    /api/admin/forms/{id}                    form + all fields (incl. archived)
  PUT    /api/admin/forms/{id}                    save (needs the revision you edited)
  DELETE /api/admin/forms/{id}                    only when it has no submissions
  POST   /api/admin/forms/{id}/duplicate          copy into a new form
  POST   /api/admin/forms/{id}/links              a shareable link (with token if needed)
  GET    /api/admin/forms/{id}/revisions          history
  GET    /api/admin/forms/{id}/revisions/{rev}    one snapshot
  POST   /api/admin/forms/{id}/revisions/{rev}/restore
  GET    /api/admin/form-submissions?form_id=&client_id=   labeled answers
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_session
from app.core.deps import require_admin, require_staff
from app.models.client import Client
from app.models.form import Form, FormField, FormFieldValue, FormKind, FormRevision
from app.models.submission import Submission
from app.models.user import User
from app.services.forms import service as forms
from app.services.forms import tokens

router = APIRouter(prefix="/api/admin", tags=["forms-admin"])


# ── Schemas ──────────────────────────────────────────────────────────────────


class FieldIn(BaseModel):
    id: uuid.UUID | None = None
    name: str
    type: str
    options: list[dict[str, Any]] | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    is_archived: bool = False


class FormIn(BaseModel):
    slug: str
    name: str
    description: str | None = None
    requires_token: bool = True
    token_ttl_hours: int = 48
    is_active: bool = True
    config: dict[str, Any]
    fields: list[FieldIn] = Field(default_factory=list)


class FormUpdateIn(FormIn):
    revision: int  # the revision the editor loaded — stale saves get 409


class DuplicateIn(BaseModel):
    slug: str
    name: str


def _payload(body: FormIn) -> dict[str, Any]:
    data = body.model_dump(exclude={"revision"})
    for f in data["fields"]:
        f["id"] = str(f["id"]) if f["id"] else None
    return data


def _url(slug: str) -> str:
    return f"{settings.LANDING_BASE_URL.rstrip('/')}/{slug}"


async def _get_form(session: AsyncSession, form_id: uuid.UUID) -> Form:
    form = await session.get(Form, form_id)
    if form is None:
        raise HTTPException(404, "form not found")
    return form


async def _detail(session: AsyncSession, form: Form) -> dict[str, Any]:
    fields = await forms.load_fields(session, form.id)
    counts = await session.execute(
        select(FormFieldValue.field_id, func.count())
        .where(FormFieldValue.field_id.in_([f.id for f in fields]))
        .group_by(FormFieldValue.field_id)
    )
    answered = dict(counts.all())
    subs = await session.scalar(
        select(func.count())
        .select_from(Submission)
        .where(Submission.form_id == form.id)
    )
    return {
        "id": str(form.id),
        **forms.form_dict(form),
        "revision": form.current_revision,
        "url": _url(form.slug),
        "submissions_count": subs or 0,
        "created_at": form.created_at.isoformat(),
        "updated_at": form.updated_at.isoformat(),
        "fields": [
            {**forms.field_dict(f), "answers_count": answered.get(f.id, 0)}
            for f in fields
        ],
    }


async def _save(
    session: AsyncSession,
    form: Form | None,
    data: dict[str, Any],
    user: User,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    try:
        saved = await forms.save_form(
            session, form, data, user_id=user.id, expected_revision=expected_revision
        )
    except forms.FormError as e:
        await session.rollback()
        raise HTTPException(e.status, {"errors": e.errors}) from None
    await session.commit()
    await session.refresh(saved)
    return await _detail(session, saved)


# ── Routes ───────────────────────────────────────────────────────────────────


@router.get("/forms/field-types", dependencies=[Depends(require_staff)])
async def field_types() -> list[dict[str, Any]]:
    return [{"type": t, **meta} for t, meta in forms.FIELD_TYPES.items()]


@router.get("/forms", dependencies=[Depends(require_staff)])
async def list_forms(
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    rows = (await session.scalars(select(Form).order_by(Form.created_at))).all()
    counts = await forms.submission_counts(session)
    field_counts = dict(
        (
            await session.execute(
                select(FormField.form_id, func.count())
                .where(FormField.is_archived.is_(False))
                .group_by(FormField.form_id)
            )
        ).all()
    )
    return [
        {
            "id": str(f.id),
            "slug": f.slug,
            "name": f.name,
            "description": f.description,
            "kind": f.kind,
            "is_active": f.is_active,
            "requires_token": f.requires_token,
            "token_ttl_hours": f.token_ttl_hours,
            "revision": f.current_revision,
            "url": _url(f.slug),
            "fields_count": field_counts.get(f.id, 0),
            "submissions_count": counts.get(f.id, 0),
            "updated_at": f.updated_at.isoformat(),
        }
        for f in rows
    ]


@router.post("/forms", status_code=201)
async def create_form(
    body: FormIn,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await _save(session, None, _payload(body), user)


@router.get("/forms/{form_id}", dependencies=[Depends(require_staff)])
async def get_form(
    form_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    return await _detail(session, await _get_form(session, form_id))


@router.put("/forms/{form_id}")
async def update_form(
    form_id: uuid.UUID,
    body: FormUpdateIn,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    form = await _get_form(session, form_id)
    return await _save(session, form, _payload(body), user, body.revision)


@router.delete(
    "/forms/{form_id}", status_code=204, dependencies=[Depends(require_admin)]
)
async def delete_form(
    form_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> None:
    form = await _get_form(session, form_id)
    if form.kind == FormKind.onboarding:
        raise HTTPException(409, "the onboarding form can't be deleted")
    subs = await session.scalar(
        select(func.count())
        .select_from(Submission)
        .where(Submission.form_id == form.id)
    )
    if subs:
        raise HTTPException(409, "this form has submissions — turn it off instead")
    for rev in (
        await session.scalars(
            select(FormRevision).where(FormRevision.form_id == form.id)
        )
    ).all():
        await session.delete(rev)
    for f in await forms.load_fields(session, form.id):
        await session.delete(f)
    await session.flush()
    await session.delete(form)
    await session.commit()


@router.post("/forms/{form_id}/duplicate", status_code=201)
async def duplicate_form(
    form_id: uuid.UUID,
    body: DuplicateIn,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    src = await _get_form(session, form_id)
    data = await forms.duplicate_payload(
        session, src, body.slug.strip().lower(), body.name
    )
    return await _save(session, None, data, user)


class LinkIn(BaseModel):
    ttl_hours: int | None = Field(default=None, ge=1, le=24 * 90)


@router.post("/forms/{form_id}/links", dependencies=[Depends(require_staff)])
async def create_link(
    form_id: uuid.UUID,
    body: LinkIn | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    form = await _get_form(session, form_id)
    if not form.requires_token:
        return {"url": _url(form.slug), "token": None, "expires_at": None}
    ttl = (body.ttl_hours if body and body.ttl_hours else None) or form.token_ttl_hours
    token, exp = tokens.issue(form.slug, ttl)
    return {"url": f"{_url(form.slug)}?t={token}", "token": token, "expires_at": exp}


@router.get("/forms/{form_id}/revisions", dependencies=[Depends(require_staff)])
async def list_revisions(
    form_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(FormRevision, User.name)
        .outerjoin(User, User.id == FormRevision.created_by)
        .where(FormRevision.form_id == form_id)
        .order_by(FormRevision.revision.desc())
    )
    return [
        {
            "revision": r.revision,
            "created_at": r.created_at.isoformat(),
            "created_by": name,
            "fields_count": sum(
                1 for f in r.snapshot.get("fields", []) if not f.get("is_archived")
            ),
        }
        for r, name in rows.all()
    ]


async def _revision(
    session: AsyncSession, form_id: uuid.UUID, rev: int
) -> FormRevision:
    row = await session.scalar(
        select(FormRevision).where(
            FormRevision.form_id == form_id, FormRevision.revision == rev
        )
    )
    if row is None:
        raise HTTPException(404, "revision not found")
    return row


@router.get("/forms/{form_id}/revisions/{rev}", dependencies=[Depends(require_staff)])
async def get_revision(
    form_id: uuid.UUID, rev: int, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    row = await _revision(session, form_id, rev)
    return {
        "revision": row.revision,
        "created_at": row.created_at.isoformat(),
        **row.snapshot,
    }


@router.post("/forms/{form_id}/revisions/{rev}/restore")
async def restore_revision(
    form_id: uuid.UUID,
    rev: int,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    form = await _get_form(session, form_id)
    row = await _revision(session, form_id, rev)
    return await _save(session, form, forms.restore_payload(form, row.snapshot), user)


@router.get("/form-submissions", dependencies=[Depends(require_staff)])
async def form_submissions(
    form_id: uuid.UUID | None = None,
    client_id: uuid.UUID | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Submissions with answers labeled as the client saw the questions."""
    q = select(Submission).where(Submission.form_id.is_not(None))
    if form_id:
        q = q.where(Submission.form_id == form_id)
    if client_id:
        q = q.where(Submission.client_id == client_id)
    total = await session.scalar(select(func.count()).select_from(q.subquery()))
    subs = (
        await session.scalars(
            q.order_by(Submission.submitted_at.desc()).limit(limit).offset(offset)
        )
    ).all()
    if not subs:
        return {"total": total or 0, "items": []}

    ids = [s.id for s in subs]
    vals: dict[uuid.UUID, dict[uuid.UUID, Any]] = {i: {} for i in ids}
    for v in (
        await session.scalars(
            select(FormFieldValue).where(FormFieldValue.submission_id.in_(ids))
        )
    ).all():
        vals[v.submission_id][v.field_id] = v.value

    rev_ids = {s.form_revision_id for s in subs if s.form_revision_id}
    revs = {
        r.id: r
        for r in (
            await session.scalars(
                select(FormRevision).where(FormRevision.id.in_(rev_ids))
            )
        ).all()
    }
    form_ids = {s.form_id for s in subs if s.form_id}
    form_rows = {
        f.id: f
        for f in (
            await session.scalars(select(Form).where(Form.id.in_(form_ids)))
        ).all()
    }
    fields_by_form = {fid: await forms.load_fields(session, fid) for fid in form_ids}
    client_ids = {s.client_id for s in subs if s.client_id}
    clients = {
        c.id: c
        for c in (
            await session.scalars(select(Client).where(Client.id.in_(client_ids)))
        ).all()
    }

    items = []
    for s in subs:
        rev = revs.get(s.form_revision_id) if s.form_revision_id else None
        form = form_rows.get(s.form_id) if s.form_id else None
        client = clients.get(s.client_id) if s.client_id else None
        items.append(
            {
                "id": str(s.id),
                "submitted_at": s.submitted_at.isoformat(),
                "type": s.type.value,
                "form_id": str(s.form_id) if s.form_id else None,
                "form_name": form.name if form else None,
                "form_slug": form.slug if form else None,
                "revision": rev.revision if rev else None,
                "client_id": str(s.client_id) if s.client_id else None,
                "client_name": client.full_name if client else None,
                "answers": forms.labeled_answers(
                    rev.snapshot if rev else None,
                    fields_by_form.get(s.form_id, []) if s.form_id else [],
                    vals[s.id],
                ),
            }
        )
    return {"total": total or 0, "items": items}
