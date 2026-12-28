"""Form manager logic: validate + save (with a revision snapshot), render the
public wizard config, store answers, and label answers for the admin.

The landing renders whatever `render_public` returns — the same shape the old
hard-coded `landing/src/config/forms/onboarding.ts` had.
"""

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.form import Form, FormField, FormFieldValue, FormKind, FormRevision

# ── Field types ──────────────────────────────────────────────────────────────

FIELD_TYPES: dict[str, dict[str, Any]] = {
    "text": {"options": False, "multi": False},
    "textarea": {"options": False, "multi": False},
    "email": {"options": False, "multi": False},
    "tel": {"options": False, "multi": False},
    "number": {"options": False, "multi": False},
    "date": {"options": False, "multi": False},
    "select": {"options": True, "multi": False},
    "pills": {"options": True, "multi": False},
    "pills-multi": {"options": True, "multi": True},
    "cards": {"options": True, "multi": False},
    "cards-multi": {"options": True, "multi": True},
    "scale": {"options": False, "multi": False},
    "image-upload": {"options": False, "multi": False},
}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
# Landing routes / paths a form slug must never shadow.
RESERVED_SLUGS = frozenset(
    {"api", "admin", "link-expired", "privacy", "terms", "forms", "static", "health"}
)


class FormError(ValueError):
    """A save/submit was rejected. `errors` is a list of human-readable reasons."""

    def __init__(self, errors: list[str], status: int = 422) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors
        self.status = status


# ── Snapshots ────────────────────────────────────────────────────────────────


def field_dict(f: FormField) -> dict[str, Any]:
    return {
        "id": str(f.id),
        "name": f.name,
        "type": f.type,
        "options": f.options,
        "config": f.config,
        "position": f.position,
        "is_system": f.is_system,
        "is_archived": f.is_archived,
    }


def form_dict(form: Form) -> dict[str, Any]:
    return {
        "slug": form.slug,
        "name": form.name,
        "description": form.description,
        "kind": form.kind,
        "requires_token": form.requires_token,
        "token_ttl_hours": form.token_ttl_hours,
        "is_active": form.is_active,
        "config": form.config,
    }


def snapshot(form: Form, fields: list[FormField]) -> dict[str, Any]:
    """Same shape as revision 1 written by migration 0020."""
    return {
        "form": form_dict(form),
        "fields": [field_dict(f) for f in sorted(fields, key=lambda x: x.position)],
    }


async def load_fields(session: AsyncSession, form_id: uuid.UUID) -> list[FormField]:
    rows = await session.scalars(
        select(FormField)
        .where(FormField.form_id == form_id)
        .order_by(FormField.position)
    )
    return list(rows)


async def current_revision_id(session: AsyncSession, form: Form) -> uuid.UUID | None:
    return await session.scalar(
        select(FormRevision.id).where(
            FormRevision.form_id == form.id,
            FormRevision.revision == form.current_revision,
        )
    )


# ── Public render ────────────────────────────────────────────────────────────


def _public_field(f: dict[str, Any]) -> dict[str, Any]:
    cfg = {k: v for k, v in (f.get("config") or {}).items() if k != "step"}
    out: dict[str, Any] = {**cfg, "id": f["name"], "type": f["type"]}
    if f.get("options"):
        out["options"] = f["options"]
    out.setdefault("label", f["name"])
    return out


def render_public(form: Form, fields: list[FormField]) -> dict[str, Any]:
    """The wizard config the landing renders (FormConfig shape)."""
    cfg = form.config or {}
    active = [field_dict(f) for f in fields if not f.is_archived]
    steps_out: list[dict[str, Any]] = []
    for step in cfg.get("steps", []):
        step_fields = [
            _public_field(f)
            for f in active
            if (f["config"] or {}).get("step") == step["id"]
        ]
        if step.get("type") != "review" and not step_fields:
            continue  # a step with no live questions would render an empty page
        steps_out.append({**step, "fields": step_fields})
    return {
        "id": form.slug,
        "slug": form.slug,
        "kind": form.kind,
        "revision": form.current_revision,
        "requires_token": form.requires_token,
        "meta": cfg.get("meta")
        or {"title": form.name, "description": form.description or ""},
        "welcome": cfg.get("welcome") or {},
        "success": cfg.get("success") or {},
        "steps": steps_out,
    }


# ── Save (create / update / restore) ─────────────────────────────────────────


def _validate_config(config: dict[str, Any], errors: list[str]) -> set[str]:
    steps = config.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("the form needs at least one step")
        return set()
    ids: set[str] = set()
    for s in steps:
        sid = s.get("id") if isinstance(s, dict) else None
        if not sid or not isinstance(sid, str):
            errors.append("every step needs an id")
            continue
        if sid in ids:
            errors.append(f"duplicate step id '{sid}'")
        ids.add(sid)
        if not s.get("title"):
            errors.append(f"step '{sid}' needs a title")
    for key in ("welcome", "success"):
        if not isinstance(config.get(key), dict):
            errors.append(f"'{key}' screen is missing")
    return {s["id"] for s in steps if isinstance(s, dict) and s.get("type") != "review"}


def _validate_field(f: dict[str, Any], step_ids: set[str], errors: list[str]) -> None:
    name = f.get("name") or ""
    where = f"question '{name or '?'}'"
    if not NAME_RE.match(name):
        errors.append(f"{where}: name must be letters/digits/_ and start with a letter")
    ftype = f.get("type")
    if ftype not in FIELD_TYPES:
        errors.append(f"{where}: unknown type '{ftype}'")
        return
    cfg = f.get("config") or {}
    if not isinstance(cfg, dict):
        errors.append(f"{where}: config must be an object")
        return
    if not str(cfg.get("label") or "").strip():
        errors.append(f"{where}: label is required")
    if not f.get("is_archived") and cfg.get("step") not in step_ids:
        errors.append(f"{where}: pick a step for it")
    opts = f.get("options")
    if FIELD_TYPES[ftype]["options"]:
        if not isinstance(opts, list) or not opts:
            errors.append(f"{where}: add at least one answer")
        else:
            values = [str(o.get("value") or "") for o in opts if isinstance(o, dict)]
            if len(values) != len(opts) or any(not v for v in values):
                errors.append(f"{where}: every answer needs a value")
            if len(set(values)) != len(values):
                errors.append(f"{where}: answer values must be unique")
            if any(not str(o.get("label") or "").strip() for o in opts):
                errors.append(f"{where}: every answer needs a label")


async def _field_ids_with_values(
    session: AsyncSession, field_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    if not field_ids:
        return set()
    rows = await session.scalars(
        select(FormFieldValue.field_id)
        .where(FormFieldValue.field_id.in_(field_ids))
        .distinct()
    )
    return set(rows)


async def save_form(
    session: AsyncSession,
    form: Form | None,
    data: dict[str, Any],
    *,
    user_id: uuid.UUID | None,
    expected_revision: int | None = None,
) -> Form:
    """Create (form=None) or fully replace a form + its fields, then snapshot.

    Rules that keep existing data safe:
      • system fields can't be removed/archived, and keep name, type, option values;
      • any other field can change freely — each save is a new revision and old
        submissions keep the version they answered; a field with answers that is
        left out of the save is archived, never deleted;
      • a stale editor (expected_revision != current) gets 409, not a silent overwrite.
    """
    errors: list[str] = []

    if form is not None and expected_revision is not None:
        if expected_revision != form.current_revision:
            raise FormError(
                ["this form was changed by someone else — reload it before saving"],
                status=409,
            )

    slug = str(data.get("slug") or "").strip().lower()
    if not SLUG_RE.match(slug) or slug in RESERVED_SLUGS:
        errors.append("link name: 2-63 lowercase letters, digits or '-'")
    if form is not None and form.kind == FormKind.onboarding and slug != form.slug:
        errors.append("the onboarding form's link can't change (sent links use it)")
    clash_q = select(Form.id).where(Form.slug == slug)
    if form is not None:
        clash_q = clash_q.where(Form.id != form.id)
    clash = await session.scalar(clash_q)
    if clash:
        errors.append(f"link name '{slug}' is already used by another form")
    name = str(data.get("name") or "").strip()
    if not name:
        errors.append("form name is required")
    ttl = data.get("token_ttl_hours", 48)
    if not isinstance(ttl, int) or not 1 <= ttl <= 24 * 90:
        errors.append("link validity must be 1 to 2160 hours")

    config = data.get("config") or {}
    step_ids = _validate_config(config, errors)

    incoming: list[dict[str, Any]] = list(data.get("fields") or [])
    names = [f.get("name") for f in incoming]
    for dup in {n for n in names if names.count(n) > 1}:
        errors.append(f"question name '{dup}' is used twice")
    for f in incoming:
        _validate_field(f, step_ids, errors)
    all_names = set(names)
    for f in incoming:
        show_if = (f.get("config") or {}).get("showIf")
        if show_if and show_if.get("field") not in all_names:
            errors.append(
                f"question '{f.get('name')}': 'show only if' points to a missing question"
            )

    existing = await load_fields(session, form.id) if form else []
    by_id = {str(f.id): f for f in existing}
    used = await _field_ids_with_values(session, [f.id for f in existing])
    kept_ids: set[str] = set()

    for f in incoming:
        fid = f.get("id")
        if not fid:
            continue
        cur = by_id.get(str(fid))
        if cur is None:
            f["id"] = None  # a field from another form / deleted — create it fresh
            continue
        kept_ids.add(str(fid))
        label = f"question '{cur.name}'"
        if cur.is_system:
            if f.get("name") != cur.name or f.get("type") != cur.type:
                errors.append(
                    f"{label} is used by the system — its name and type are fixed"
                )
            if f.get("is_archived"):
                errors.append(f"{label} is used by the system — it can't be hidden")
            if FIELD_TYPES.get(cur.type, {}).get("options"):
                old_vals = sorted(str(o.get("value")) for o in cur.options or [])
                new_vals = sorted(
                    str(o.get("value"))
                    for o in f.get("options") or []
                    if isinstance(o, dict)
                )
                if old_vals != new_vals:
                    errors.append(
                        f"{label} is used by the system — its answer values are fixed"
                        " (labels can change)"
                    )

    left_out = [cur for cur in existing if str(cur.id) not in kept_ids]
    for cur in left_out:
        if cur.is_system:
            errors.append(
                f"question '{cur.name}' is used by the system — it can't be removed"
            )
        elif cur.id in used and cur.name in all_names:
            errors.append(
                f"question name '{cur.name}' belongs to a removed question that has"
                " answers — pick another name"
            )

    if errors:
        raise FormError(errors)

    if form is None:
        form = Form(kind=FormKind.generic, current_revision=0)
        session.add(form)
    form.slug = slug
    form.name = name
    form.description = (data.get("description") or None) and str(data["description"])
    form.requires_token = bool(data.get("requires_token", True))
    form.token_ttl_hours = ttl
    form.is_active = bool(data.get("is_active", True))
    form.config = config
    await session.flush()

    # Removed questions first (so a new question may reuse a freed name):
    # answered → archived and kept, never answered → deleted.
    kept_archived: list[FormField] = []
    for cur in left_out:
        if cur.id in used:
            cur.is_archived = True
            kept_archived.append(cur)
        else:
            await session.delete(cur)
    await session.flush()

    renamed = [
        by_id[str(f["id"])]
        for f in incoming
        if f.get("id") and by_id[str(f["id"])].name != f["name"]
    ]
    for cur in renamed:
        cur.name = f"__renaming_{cur.id}"
    if renamed:
        await session.flush()

    final: list[FormField] = []
    for f in incoming:
        cur = by_id.get(str(f.get("id"))) if f.get("id") else None
        if cur is None:
            cur = FormField(form_id=form.id, is_system=False)  # never from the client
            session.add(cur)
        cur.name = f["name"]
        cur.type = f["type"]
        cur.options = f.get("options") if FIELD_TYPES[f["type"]]["options"] else None
        cur.config = f.get("config") or {}
        cur.is_archived = bool(f.get("is_archived")) and not cur.is_system
        final.append(cur)
    final.extend(kept_archived)
    for pos, cur in enumerate(final):
        cur.position = pos
    await session.flush()

    form.current_revision += 1
    session.add(
        FormRevision(
            form_id=form.id,
            revision=form.current_revision,
            snapshot=snapshot(form, final),
            created_by=user_id,
        )
    )
    await session.flush()
    return form


def restore_payload(form: Form, snap: dict[str, Any]) -> dict[str, Any]:
    """Turn a revision snapshot into a save_form() payload for the same form."""
    f = snap.get("form") or {}
    return {
        **f,
        "slug": form.slug
        if form.kind == FormKind.onboarding
        else f.get("slug", form.slug),
        "fields": [dict(x) for x in snap.get("fields") or []],
    }


async def duplicate_payload(
    session: AsyncSession, form: Form, slug: str, name: str
) -> dict[str, Any]:
    fields = await load_fields(session, form.id)
    return {
        **form_dict(form),
        "slug": slug,
        "name": name,
        "fields": [
            {**field_dict(x), "id": None, "is_system": False}
            for x in fields
            if not x.is_archived
        ],
    }


# ── Submissions ──────────────────────────────────────────────────────────────


def _shown(cfg: dict[str, Any], answers: dict[str, Any]) -> bool:
    cond = cfg.get("showIf")
    if not cond:
        return True
    dep = answers.get(cond.get("field"))
    target = cond.get("value")
    return dep in target if isinstance(target, list) else dep == target


async def fields_as_seen(
    session: AsyncSession, form: Form, revision: int | None
) -> tuple[list[Any], uuid.UUID | None]:
    """The questions the client was shown: the revision they loaded (so a form
    edited while they were filling it in doesn't reject or misfile their answers),
    else the current ones. Returns (fields, revision_id)."""
    if revision and revision != form.current_revision:
        row = await session.scalar(
            select(FormRevision).where(
                FormRevision.form_id == form.id, FormRevision.revision == revision
            )
        )
        if row is not None:
            fields = [
                SimpleNamespace(**{**f, "id": uuid.UUID(f["id"])})
                for f in row.snapshot.get("fields") or []
            ]
            return fields, row.id
    return await load_fields(session, form.id), await current_revision_id(session, form)


def validate_answers(fields: list[Any], answers: dict[str, Any]) -> None:
    """Server-side mirror of the wizard's required + answer-choice checks."""
    errors: list[str] = []
    for f in fields:
        if f.is_archived:
            continue
        cfg = f.config or {}
        if not _shown(cfg, answers):
            continue
        val = answers.get(f.name)
        empty = val is None or val == "" or val == []
        if cfg.get("required") and empty and f.type != "image-upload":
            errors.append(f"'{cfg.get('label') or f.name}' is required")
            continue
        if empty or not FIELD_TYPES.get(f.type, {}).get("options"):
            continue
        allowed = {str(o.get("value")) for o in f.options or []}
        picked = val if isinstance(val, list) else [val]
        if any(str(p) not in allowed for p in picked):
            errors.append(f"'{cfg.get('label') or f.name}' has an unknown answer")
    if errors:
        raise FormError(errors)


async def store_values(
    session: AsyncSession,
    submission_id: uuid.UUID,
    fields: list[Any],
    answers: dict[str, Any],
) -> int:
    """One form_field_values row per answer whose key is a field of the form.
    (The full answers dict is also kept in submissions.payload.)"""
    live = set(
        await session.scalars(
            select(FormField.id).where(FormField.id.in_([f.id for f in fields]))
        )
    )
    by_name = {f.name: f for f in fields if f.id in live}
    n = 0
    for key, value in answers.items():
        f = by_name.get(key)
        if f is None:
            continue
        session.add(
            FormFieldValue(submission_id=submission_id, field_id=f.id, value=value)
        )
        n += 1
    return n


def _display(field: dict[str, Any], value: Any) -> str:
    opts = {str(o.get("value")): o.get("label") for o in field.get("options") or []}
    vals = value if isinstance(value, list) else [value]
    return "، ".join(str(opts.get(str(v), v)) for v in vals if v not in (None, ""))


def labeled_answers(
    snap: dict[str, Any] | None,
    current_fields: list[FormField],
    values: dict[uuid.UUID, Any],
) -> list[dict[str, Any]]:
    """Answers labeled with the questions as they were when the client answered
    (the submission's revision), falling back to the current field."""
    snap_fields = {x["id"]: x for x in (snap or {}).get("fields") or []}
    steps = {
        s["id"]: s.get("title")
        for s in ((snap or {}).get("form") or {}).get("config", {}).get("steps", [])
    }
    current = {f.id: field_dict(f) for f in current_fields}
    out: list[dict[str, Any]] = []
    for fid, value in values.items():
        fd = snap_fields.get(str(fid)) or current.get(fid)
        if fd is None:
            continue
        cfg = fd.get("config") or {}
        out.append(
            {
                "field_id": str(fid),
                "name": fd["name"],
                "label": cfg.get("label") or fd["name"],
                "type": fd["type"],
                "step": cfg.get("step"),
                "step_title": steps.get(cfg.get("step")),
                "position": fd.get("position", 0),
                "is_archived": bool(fd.get("is_archived")),
                "value": value,
                "display": _display(fd, value),
            }
        )
    out.sort(key=lambda a: a["position"])
    return out


async def submission_counts(session: AsyncSession) -> dict[uuid.UUID, int]:
    from app.models.submission import Submission

    rows = await session.execute(
        select(Submission.form_id, func.count()).group_by(Submission.form_id)
    )
    return {fid: n for fid, n in rows.all() if fid is not None}
