"""CLI for the address book — LLM-optimized design.

All output is JSON by default (envelope structure). Use --human for human-readable.
All parameters are named (--key value). No interactive prompts.

Identity comes from an opaque local token (``--token`` /
``RHOSOCIAL_CONTACT_TOKEN`` / ``…_TOKEN_FILE``) and is verified by
``rhosocial.user``'s local-token verifier — the same credential a remote MCP
client sends in the ``Authorization`` header, so one token works on both
surfaces.

**This CLI is a standalone-mode surface.**  It authenticates against
``local_tokens``, which only a ``local`` deployment keeps, and its management
commands provision that same account store.  A console deployment
(``…_IDENTITY_SYSTEM=agentplane``) is served through the MCP endpoint only: it
has no local accounts and no local token table, and the CLI refuses rather than
reads a directory the deployment does not keep.

Management commands delegate to the identity library rather than reimplementing
it: ``user create`` is ``create_user_async`` plus ``set_password_async``,
``token issue`` is ``AsyncLocalTokenIssuer.issue``.  Withdrawal ("user open")
created an account and minted its first token in one step against tables this
service owned; both tables now belong to ``rhosocial.user``, so the two verbs are
separate and each is the library's own operation.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from rhosocial.activerecord.backend.errors import DatabaseError
from rhosocial.activerecord.connection.pool import AsyncBackendPool

from .config import (
    apply_cli_defaults,
    configure_logging,
    get_identity_config,
    get_server_config,
    get_token,
)
from .db import close_pool, connection, create_pool
from .errors import ConfigurationError, ContactManagerError
from .identity import current_cli_token, current_user_id, set_cli_user
from .models import (
    POINT_KINDS,
    SCOPES,
    SORTABLE_FIELDS,
    AsyncLocalToken,
    AsyncUser,
    AsyncUserInfo,
    Contact,
    ContactPoint,
    ScopeVocabulary,
)
from .vcard import VCardError, VCardService

# ── Exit codes ───────────────────────────────────────────────────────────────

EXIT_OK = 0
EXIT_GENERAL = 1
EXIT_ARGS = 2
EXIT_NOT_FOUND = 20
EXIT_VALIDATION = 40
EXIT_UNAUTHENTICATED = 41
EXIT_FORBIDDEN = 42


# ── Output helpers ───────────────────────────────────────────────────────────

def _ok(data: Any) -> None:
    print(json.dumps({"status": "ok", "data": data}, ensure_ascii=False, default=str))
    sys.exit(EXIT_OK)


def _err(code: str, message: str, exit_code: int = EXIT_GENERAL) -> None:
    print(json.dumps({"status": "error", "error": {"code": code, "message": message}}, ensure_ascii=False))
    sys.exit(exit_code)


def _human(data: dict) -> str:
    lines = []
    for k, v in data.items():
        if isinstance(v, list):
            v = ", ".join(str(x) for x in v) if v else "(empty)"
        elif isinstance(v, bool):
            v = "yes" if v else "no"
        elif v is None:
            v = "-"
        lines.append(f"  {k}: {v}")
    return "\n".join(lines)


# ── Init ─────────────────────────────────────────────────────────────────────

#: Parsed arguments the helpers need before ``_run`` threads them through.  A
#: mutable container rather than a rebinding module global: `global` exists for
#: rebinding a name, and this only ever has its attributes set.
_ARGS = argparse.Namespace(human=False)

#: Management commands provision and revoke credentials, so they cannot require
#: one — that is circular.  They are authorised by local access instead: whoever
#: can run this process already holds the database credentials in the
#: environment.  Never expose them over the network.
MANAGEMENT_COMMANDS = frozenset({"user", "token"})


def _standalone_identity(pool: AsyncBackendPool | None = None):
    """The same local identity stack the MCP server builds, over this pool.

    Constructed here rather than duplicated: the CLI verifies the exact
    credential object the HTTP path does, so a token the server accepts is
    accepted here too — and a token it refuses is refused here for the same
    reason (revoked, expired, account disabled).
    """
    from .db import request_scope
    from .standalone import StandaloneIdentity

    return StandaloneIdentity(
        resource=get_identity_config().resource_url(get_server_config().public_url),
        pool=lambda: pool,
        connection=request_scope,
    )


async def _init(args: argparse.Namespace) -> AsyncBackendPool | None:
    """Build the pool and configure logging.

    Returns the pool rather than storing it, so closing it has exactly one
    owner: ``_run``.  A business command has already read its token before this
    runs, so a missing credential is reported without opening a connection.
    """
    try:
        pool = await create_pool()
        configure_logging()
    except DatabaseError as e:
        _err("CONFIG_ERROR", str(e), EXIT_GENERAL)
        return None
    return pool


async def _authenticate(pool: AsyncBackendPool, token: str) -> bool:
    """Bind the CLI identity, inside the caller's connection scope.

    The verifier re-reads the token row and the account state, so revocation,
    expiry and a disabled account are all refused here — not remembered from an
    earlier invocation.
    """
    try:
        principal = await _standalone_identity(pool).tokens.verify(token)
    except ContactManagerError as e:
        _err("UNAUTHENTICATED", str(e), EXIT_UNAUTHENTICATED)
        return False
    except Exception as e:  # noqa: BLE001 - a failure to verify is not a 500
        _err("UNAUTHENTICATED", f"cannot verify the bearer token: {e}", EXIT_UNAUTHENTICATED)
        return False
    if principal is None:
        _err(
            "UNAUTHENTICATED",
            "the bearer token is unknown, revoked, expired, or belongs to an "
            "account that is not active",
            EXIT_UNAUTHENTICATED,
        )
        return False
    set_cli_user(principal.subject, token)
    return True


# ── Helpers ──────────────────────────────────────────────────────────────────


def _parse_date(s: str | None) -> date | None:
    if s is None:
        return None
    try:
        return date.fromisoformat(s)
    except (ValueError, TypeError) as e:
        _err("INVALID_INPUT", f"Invalid date '{s}': {e}", EXIT_ARGS)


def _parse_tags(raw: str | None) -> list | None:
    if raw is None:
        return None
    return [t.strip() for t in raw.split(",") if t.strip()]


async def _find_contact(contact_id: int) -> Contact | None:
    """Load one of the caller's contacts, or ``None``.

    ``Contact.find_one`` is user-scoped, so another user's id reads as
    not-found — which the callers turn into ``NOT_FOUND`` rather than
    ``FORBIDDEN``, so ids cannot be probed for existence.
    """
    return await Contact.find_one(contact_id)


def _emit(data: dict) -> None:
    if _ARGS.human:
        print(_human(data))
        sys.exit(EXIT_OK)
    _ok(data)


# ── Contact commands ─────────────────────────────────────────────────────────


async def _cmd_whoami(args: argparse.Namespace) -> None:
    user_id = current_user_id()
    username = None
    status = None
    try:
        local_id = int(user_id)
    except (TypeError, ValueError):
        local_id = None
    if local_id is not None:
        rows = (
            await AsyncUserInfo.query()
            .where(AsyncUserInfo.c.user_id == local_id)
            .all()
        )
        if rows:
            username = rows[0].username
            status = rows[0].status
    token = current_cli_token()
    granted: list = []
    if token:
        principal = await _standalone_identity().tokens.verify(token)
        granted = sorted(principal.scopes) if principal is not None else []
    data = {
        "user_id": user_id,
        "username": username,
        "status": status,
        "scopes": granted,
        "available_scopes": list(SCOPES),
    }
    if args.human:
        print(_human(data))
        sys.exit(EXIT_OK)
    _ok(data)


async def _cmd_create(args: argparse.Namespace) -> None:
    if args.dry_run:
        _ok({
            "dry_run": True,
            "would_create": {
                "name": args.name,
                "company": args.company,
                "title": args.title,
                "tags": _parse_tags(args.tags) or [],
            },
        })
        return
    try:
        contact = Contact(
            name=args.name,
            company=args.company,
            title=args.title,
            department=args.department,
            note=args.note,
            is_favorite=bool(args.favorite),
            tags=_parse_tags(args.tags) or [],
        )
        if args.birthday:
            contact.birthday = _parse_date(args.birthday)
    except ValidationError as e:
        _err("VALIDATION_ERROR", str(e), EXIT_VALIDATION)
        return
    try:
        await contact.save()
    except ValidationError as e:
        _err("VALIDATION_ERROR", str(e), EXIT_VALIDATION)
        return

    added = []
    for kind, value in (
        ("mobile", args.mobile),
        ("email", args.email),
        ("im", args.wechat),
        ("address", args.address),
    ):
        if value:
            point = ContactPoint(contact_id=contact.id, kind=kind, value=value)
            await point.save()
            added.append(_point_to_dict(point))

    data = _contact_dict(contact)
    if added:
        data["points"] = _group_points(added)
    duplicates = await Contact.find_same_name(args.name, exclude_id=contact.id)
    if duplicates:
        data["possible_duplicates"] = [
            {"id": d.id, "name": d.name, "company": d.company} for d in duplicates
        ]
    _emit(data)


async def _cmd_get(args: argparse.Namespace) -> None:
    contact = await _find_contact(args.id)
    if contact is None:
        _err("NOT_FOUND", f"Contact {args.id} not found", EXIT_NOT_FOUND)
        return
    _emit(_contact_dict(contact))


async def _cmd_card(args: argparse.Namespace) -> None:
    contact, error = await _resolve_contact_card(args.id)
    if error is not None:
        _err("NOT_FOUND", error["error"], EXIT_NOT_FOUND)
        return
    _emit(contact)


async def _cmd_update(args: argparse.Namespace) -> None:
    contact = await _find_contact(args.id)
    if contact is None:
        _err("NOT_FOUND", f"Contact {args.id} not found", EXIT_NOT_FOUND)
        return
    if args.name is not None:
        contact.name = args.name
    if args.company is not None:
        contact.company = args.company
    if args.title is not None:
        contact.title = args.title
    if args.department is not None:
        contact.department = args.department
    if args.birthday is not None:
        contact.birthday = _parse_date(args.birthday)
    if args.note is not None:
        contact.note = args.note
    if args.tags is not None:
        contact.tags = _parse_tags(args.tags)
    if args.favorite is not None:
        contact.is_favorite = args.favorite
    if args.dry_run:
        _ok({"dry_run": True, "would_update": _contact_dict(contact)})
        return
    try:
        await contact.save()
    except ValidationError as e:
        _err("VALIDATION_ERROR", str(e), EXIT_VALIDATION)
        return
    _emit(_contact_dict(contact))


async def _cmd_delete(args: argparse.Namespace) -> None:
    contact = await _find_contact(args.id)
    if contact is None:
        _err("NOT_FOUND", f"Contact {args.id} not found", EXIT_NOT_FOUND)
        return
    if args.dry_run:
        _ok({"dry_run": True, "would_delete": {"id": contact.id, "name": contact.name}})
        return
    await contact.delete()
    _ok({"deleted": {"id": args.id}})


async def _cmd_list(args: argparse.Namespace) -> None:
    items, total, page, page_size = await Contact.list_page(
        page=args.page,
        page_size=args.page_size,
        company=args.company,
        tag=args.tag,
        favorite=_tri_state(args.favorite),
        keyword=args.keyword,
        sort_by=args.sort_by,
        sort_order=args.sort_order,
    )
    _emit({
        "items": [_contact_dict(c) for c in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size if page_size > 0 else 0,
    })


async def _cmd_search(args: argparse.Namespace) -> None:
    items, has_more = await Contact.search(
        args.keyword, page=args.page, page_size=args.page_size
    )
    _emit({
        "items": [_contact_dict(c) for c in items],
        "has_more": has_more,
        "page": args.page,
        "page_size": args.page_size,
    })


def _tri_state(raw: str | None) -> bool | None:
    """``--favorite``/``--non-favorite`` to ``True``/``False``/``None``.

    A plain ``store_true`` cannot express "only favourites" *and* "only
    non-favourites" *and* "no filter", and guessing which one was meant would
    silently return the wrong set.
    """
    if raw is None:
        return None
    return raw == "yes"


# ── Contact point commands ───────────────────────────────────────────────────


async def _cmd_point_add(args: argparse.Namespace) -> None:
    # Resolve the contact first: the point's contact_id is assigned from the
    # resolved contact, never taken from the caller.  Writing a caller-supplied
    # contact_id straight through would create a row owned by the caller but
    # attached to somebody else's contact.
    contact = await _find_contact(args.contact_id)
    if contact is None:
        _err("NOT_FOUND", f"Contact {args.contact_id} not found", EXIT_NOT_FOUND)
        return
    try:
        point = ContactPoint(
            contact_id=contact.id, kind=args.kind, value=args.value, label=args.label
        )
        await point.save()
        if args.primary:
            await point.make_primary()
    except ValidationError as e:
        _err("VALIDATION_ERROR", str(e), EXIT_VALIDATION)
        return
    _emit(_point_to_dict(point))


async def _cmd_point_list(args: argparse.Namespace) -> None:
    contact = await _find_contact(args.contact_id)
    if contact is None:
        _err("NOT_FOUND", f"Contact {args.contact_id} not found", EXIT_NOT_FOUND)
        return
    points = await ContactPoint.for_contact(contact.id, kind=args.kind)
    _emit({
        "contact_id": contact.id,
        "items": [_point_to_dict(p) for p in points],
        "total": len(points),
    })


async def _cmd_point_update(args: argparse.Namespace) -> None:
    point = await ContactPoint.find_one(args.id)
    if point is None:
        _err("NOT_FOUND", f"Contact point {args.id} not found", EXIT_NOT_FOUND)
        return
    if args.value is not None:
        point.value = args.value
    if args.label is not None:
        point.label = args.label
    if args.kind is not None:
        point.kind = args.kind
    try:
        await point.save()
        if _tri_state(args.primary) is True:
            await point.make_primary()
        elif _tri_state(args.primary) is False and point.is_primary:
            point.is_primary = False
            await point.save()
    except ValidationError as e:
        _err("VALIDATION_ERROR", str(e), EXIT_VALIDATION)
        return
    _emit(_point_to_dict(point))


async def _cmd_point_delete(args: argparse.Namespace) -> None:
    point = await ContactPoint.find_one(args.id)
    if point is None:
        _err("NOT_FOUND", f"Contact point {args.id} not found", EXIT_NOT_FOUND)
        return
    if args.dry_run:
        _ok({"dry_run": True, "would_delete": _point_to_dict(point)})
        return
    await point.delete()
    _ok({"deleted": {"id": args.id}})


# ── vCard commands ───────────────────────────────────────────────────────────


class _VCardFile:
    """Short blocking file IO, moved off the event loop by the commands.

    The command handlers are async, so reading or writing a file inline would
    block the loop.  Harmless in a one-shot CLI, but the same handlers are
    driven from tests, and the blocking call does not belong on the loop.
    """

    @staticmethod
    def read(path: str) -> str:
        return Path(path).read_text(encoding="utf-8")

    @staticmethod
    def write(path: str, text: str) -> None:
        # newline="" keeps Python from turning the vCard's CRLF into CRCRLF on
        # Windows; the CRLF is the wire format, not a local line ending.
        with Path(path).open("w", encoding="utf-8", newline="") as handle:
            handle.write(text)


def _exit_for(code: str) -> int:
    return EXIT_NOT_FOUND if code == VCardError.NOT_FOUND else EXIT_VALIDATION


async def _cmd_vcard_import(args: argparse.Namespace) -> None:
    if args.file:
        try:
            text = await asyncio.to_thread(_VCardFile.read, args.file)
        except OSError as exc:
            _err("INVALID_INPUT", f"cannot read {args.file}: {exc}", EXIT_ARGS)
            return
    else:
        text = args.text
    try:
        results = await VCardService.import_cards(text)
    except VCardError as exc:
        _err(exc.code, str(exc), _exit_for(exc.code))
        return
    _emit(
        {
            "imported": [result.model_dump(mode="json") for result in results],
            "total": len(results),
        }
    )


async def _cmd_vcard_export(args: argparse.Namespace) -> None:
    try:
        result = await VCardService.export_card(args.id)
    except VCardError as exc:
        _err(exc.code, str(exc), _exit_for(exc.code))
        return
    if args.out:
        try:
            await asyncio.to_thread(_VCardFile.write, args.out, result.vcard)
        except OSError as exc:
            _err("INVALID_INPUT", f"cannot write {args.out}: {exc}", EXIT_ARGS)
            return
        _emit(
            {
                "contact_id": result.contact_id,
                "uid": result.uid,
                "path": str(args.out),
            }
        )
        return
    _emit(result.model_dump(mode="json"))


# ── Management commands ──────────────────────────────────────────────────────
#
# These delegate to ``rhosocial.user`` rather than reimplementing it: the
# accounts, the password credentials and the token digests all live in the
# library's tables, so every operation here is one library call.


async def _cmd_user_create(args: argparse.Namespace) -> None:
    from rhosocial.user.models.identity.password import set_password_async
    from rhosocial.user.models.identity.profile import create_user_async

    email = args.email or f"{args.username}@users.local"
    try:
        user = await create_user_async(
            args.username,
            email,
            display_name=args.display_name,
            status=args.status,
        )
    except Exception as exc:  # noqa: BLE001 - a uniqueness violation is input
        _err("VALIDATION_ERROR", f"cannot create user: {exc}", EXIT_VALIDATION)
        return
    if args.password:
        await set_password_async(user, args.password)
    _emit({
        "user_id": user.id,
        "username": args.username,
        "email": email,
        "status": args.status,
        "password_set": bool(args.password),
    })


async def _cmd_user_list(args: argparse.Namespace) -> None:
    rows = await AsyncUserInfo.query().order_by((AsyncUserInfo.c.user_id, "ASC")).all()
    items = [
        {
            "user_id": row.user_id,
            "username": row.username,
            "email": row.email,
            "display_name": row.display_name,
            "status": row.status,
        }
        for row in rows
    ]
    _emit({"items": items, "total": len(items)})


async def _cmd_user_show(args: argparse.Namespace) -> None:
    user = await AsyncUser.find_one(args.id)
    if user is None:
        _err("NOT_FOUND", f"User {args.id} not found", EXIT_NOT_FOUND)
        return
    rows = (
        await AsyncUserInfo.query()
        .where(AsyncUserInfo.c.user_id == args.id)
        .all()
    )
    profile = rows[0] if rows else None
    _emit({
        "user_id": user.id,
        "session_epoch": user.session_epoch,
        "username": profile.username if profile else None,
        "email": profile.email if profile else None,
        "display_name": profile.display_name if profile else None,
        "status": profile.status if profile else None,
    })


async def _cmd_user_set_status(args: argparse.Namespace) -> None:
    """Set the profile status, and move the session epoch with it.

    Presence of the status column is what every verifier re-reads, so a
    disable takes effect on the next request.  The epoch is bumped as well:
    without it, re-enabling an account would make cookies issued *before* the
    disable valid again until they expire.
    """
    from rhosocial.user.models.identity.profile import update_identity_async
    from rhosocial.user.identity.session import AsyncSessionEpoch

    user = await AsyncUser.find_one(args.id)
    if user is None:
        _err("NOT_FOUND", f"User {args.id} not found", EXIT_NOT_FOUND)
        return
    try:
        profile = await update_identity_async(user, status=args.status)
    except ValueError as exc:
        _err("VALIDATION_ERROR", str(exc), EXIT_VALIDATION)
        return
    await AsyncSessionEpoch.bump(user)
    _emit({"user_id": user.id, "username": profile.username, "status": profile.status})


async def _cmd_user_set_password(args: argparse.Namespace) -> None:
    from rhosocial.user.models.identity.password import set_password_async

    user = await AsyncUser.find_one(args.id)
    if user is None:
        _err("NOT_FOUND", f"User {args.id} not found", EXIT_NOT_FOUND)
        return
    credential = await set_password_async(user, args.password)
    _emit({"user_id": user.id, "credential_id": credential.id})


async def _cmd_token_issue(args: argparse.Namespace) -> None:
    from rhosocial.user.models.identity.profile import AsyncUserInfo as _Profile
    from rhosocial.user.identity.session import ACTIVE_STATUS, AsyncUserAccountSource
    from rhosocial.user.models.identity.token import (
        AsyncLocalTokenIssuer,
        LocalTokenExpiry,
    )

    user = await AsyncUser.find_one(args.user)
    if user is None:
        _err("NOT_FOUND", f"User {args.user} not found", EXIT_NOT_FOUND)
        return
    state = await AsyncUserAccountSource(status_model=_Profile).load(str(user.id))
    if state is None or state.status != ACTIVE_STATUS:
        _err(
            "VALIDATION_ERROR",
            f"user {user.id} is not an active account (status="
            f"{state.status if state else 'missing'}); a token minted now would "
            "never verify",
            EXIT_VALIDATION,
        )
        return
    try:
        scopes = ScopeVocabulary.validate(args.scope.replace(",", " ").split())
        expires_at = LocalTokenExpiry.parse(args.expires)
    except ValueError as exc:
        _err("VALIDATION_ERROR", str(exc), EXIT_VALIDATION)
        return
    issued = await AsyncLocalTokenIssuer.issue(user.id, scopes, expires_at=expires_at)
    _emit({
        "user_id": user.id,
        "token_id": issued.token_id,
        "token": issued.token,
        "scopes": sorted(issued.scopes),
        "expires_at": issued.expires_at.isoformat() if issued.expires_at else None,
        "token_notice": "shown once; only its SHA-256 digest is stored",
    })


async def _cmd_token_revoke(args: argparse.Namespace) -> None:
    from rhosocial.user.models.identity.token import AsyncLocalTokenIssuer

    revoked = await AsyncLocalTokenIssuer.revoke(args.id, token=args.token or None)
    if not revoked:
        _err("NOT_FOUND", "no matching token", EXIT_NOT_FOUND)
        return
    _emit({"revoked": revoked})


async def _cmd_token_list(args: argparse.Namespace) -> None:
    query = AsyncLocalToken.query()
    if args.user is not None:
        query = query.where(AsyncLocalToken.c.user_id == args.user)
    records = await query.order_by((AsyncLocalToken.c.id, "ASC")).all()
    items = [
        {
            "id": row.id,
            "user_id": row.user_id,
            "scopes": sorted(set(str(row.scopes or "").split())),
            "token_hash_prefix": row.token_hash[:8],
            "revoked": row.revoked_at is not None,
            "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        }
        for row in records
    ]
    _emit({"items": items, "total": len(items)})


# ── Serialisation ────────────────────────────────────────────────────────────
#
# Deliberately mirrors the MCP layer's helpers rather than importing them:
# ``mcp_server`` pulls in the whole SDK, and a CLI invocation should not pay for
# that to format a dictionary.  The two must stay in step — the CLI's output is
# the same contract the tools return.


def _point_to_dict(p: ContactPoint) -> dict:
    return {
        "id": p.id,
        "kind": p.kind,
        "value": p.value,
        "label": p.label,
        "is_primary": p.is_primary,
    }


def _group_points(points) -> dict:
    grouped: dict = {}
    for entry in points or ():
        grouped.setdefault(entry["kind"], []).append(entry)
    return grouped


def _contact_dict(contact: Contact, points=None) -> dict:
    data = {
        "id": contact.id,
        "name": contact.name,
        "company": contact.company,
        "title": contact.title,
        "department": contact.department,
        "birthday": contact.birthday.isoformat() if contact.birthday else None,
        "age": contact.age,
        "note": contact.note,
        "is_favorite": contact.is_favorite,
        "tags": contact.tags or [],
        "created_at": contact.created_at.isoformat() if contact.created_at else None,
        "updated_at": contact.updated_at.isoformat() if contact.updated_at else None,
    }
    if points is not None:
        data["points"] = _group_points(points)
    return data


async def _resolve_contact_card(contact_id: int) -> tuple[dict, dict | None]:
    """Contact plus its points, grouped by kind, in one payload."""
    card = await Contact.find_one(contact_id, derived=True)
    if card is None:
        return {}, {"error": f"Contact {contact_id} not found"}
    return _contact_dict(card, card.point_list or []), None

# 鈹€鈹€ Describe 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€


def _describe() -> None:
    kinds = ", ".join(POINT_KINDS)
    schema = {
        "name": "contact-manager",
        "version": "0.1.0",
        "description": "Address book CLI for LLM tool calling",
        "output_format": "JSON envelope: {\"status\": \"ok\"|\"error\", \"data\": ..., \"error\": ...}",
        "authentication": {
            "how": "Business commands require an opaque local token via --token, "
                   "RHOSOCIAL_CONTACT_TOKEN, or RHOSOCIAL_CONTACT_TOKEN_FILE. Remote MCP "
                   "clients send the same token in the Authorization header; the verify "
                   "path is rhosocial.user's local-token verifier, so one credential works "
                   "on both surfaces. Management commands ('user', 'token') are exempt: they "
                   "provision and revoke credentials, and are authorised by local access to "
                   "the database rather than by a token.",
            "scope": "A token resolves to exactly one local user. Every command sees only "
                     "that user's contacts and contact points; another user's id reads as "
                     "NOT_FOUND rather than FORBIDDEN, so ids cannot be probed.",
            "whoami": "Run 'whoami' to see the current user.",
            "standalone_only": "The CLI refuses to run in a console (agentplane) deployment: "
                               "its accounts and tokens live at the shared issuer, not here.",
        },
        "exit_codes": {
            "0": "success",
            "1": "general error (including configuration problems)",
            "2": "argument error",
            "20": "resource not found (including another user's contact)",
            "40": "validation error",
            "41": "unauthenticated (missing, unknown, revoked, expired, or disabled)",
            "42": "forbidden",
        },
        "global_options": {
            "--token": "Opaque local token. Defaults to $RHOSOCIAL_CONTACT_TOKEN, then "
                       "$RHOSOCIAL_CONTACT_TOKEN_FILE.",
            "--human": "Output human-readable text instead of JSON",
            "--describe": "Show this schema",
            "--help": "Show help",
        },
        "concepts": {
            "contact": "One person. Identity attributes only: name, company, title, department, "
                       "birthday, note, tags, favourite flag.",
            "contact_point": "One way to reach a contact: a kind and a value. Several per contact. "
                             f"kinds: {kinds}.",
            "duplicate_names": "Allowed. 'create' reports possible_duplicates instead of blocking. "
                               "Merge them by hand if they are the same person.",
            "search": "Matches name, pinyin, pinyin initials, company, note, and contact point "
                      "values, so a phone number is a valid search term.",
        },
        "commands": {
            "whoami": {
                "description": "Show the authenticated user and the token's scopes",
                "params": {},
                "examples": ["contact-manager whoami"],
            },
            "create": {
                "description": "Create a contact, optionally with its first few contact points",
                "params": {
                    "name": {"type": "string", "required": True, "description": "Contact name (non-empty)"},
                    "company": {"type": "string", "required": False},
                    "title": {"type": "string", "required": False, "description": "Job title"},
                    "department": {"type": "string", "required": False},
                    "birthday": {"type": "string", "required": False, "format": "iso8601", "description": "YYYY-MM-DD"},
                    "note": {"type": "string", "required": False},
                    "favorite": {"type": "boolean", "required": False, "default": False},
                    "tags": {"type": "string", "required": False, "description": "Comma-separated"},
                    "mobile": {"type": "string", "required": False, "description": "Added as a 'mobile' point"},
                    "email": {"type": "string", "required": False, "description": "Added as an 'email' point"},
                    "wechat": {"type": "string", "required": False, "description": "Added as an 'im' point"},
                    "address": {"type": "string", "required": False, "description": "Added as an 'address' point"},
                },
                "examples": [
                    "contact-manager create --name '寮犱笁' --mobile 13800000000",
                    "contact-manager create --name 'Alice Wang' --company Acme --email alice@acme.test",
                ],
            },
            "get": {
                "description": "Get one of the caller's contacts by ID",
                "params": {"id": {"type": "integer", "required": True, "description": "Contact ID"}},
                "examples": ["contact-manager get --id 1"],
            },
            "card": {
                "description": "Get a contact together with all of its contact points, grouped by kind",
                "params": {"id": {"type": "integer", "required": True, "description": "Contact ID"}},
                "examples": ["contact-manager card --id 1"],
            },
            "update": {
                "description": "Update a contact (only provided fields change)",
                "params": {
                    "id": {"type": "integer", "required": True, "description": "Contact ID"},
                    "name": {"type": "string", "required": False, "description": "Recomputes pinyin and the normalised name"},
                    "company": {"type": "string", "required": False},
                    "title": {"type": "string", "required": False},
                    "department": {"type": "string", "required": False},
                    "birthday": {"type": "string", "required": False, "format": "iso8601"},
                    "note": {"type": "string", "required": False},
                    "tags": {"type": "string", "required": False, "description": "Comma-separated"},
                    "favorite": {"type": "string", "required": False, "enum": ["yes", "no"], "description": "Omit for no change"},
                },
                "examples": [
                    "contact-manager update --id 1 --company 'New Corp'",
                    "contact-manager update --id 1 --favorite yes",
                ],
            },
            "delete": {
                "description": "Soft-delete a contact. Its contact points become unreachable with it.",
                "params": {"id": {"type": "integer", "required": True}},
                "examples": ["contact-manager delete --id 1"],
            },
            "list": {
                "description": "List contacts with pagination, filtering and sorting",
                "params": {
                    "page": {"type": "integer", "required": False, "default": 1, "min": 1},
                    "page_size": {"type": "integer", "required": False, "default": 20, "min": 1, "max": 100},
                    "company": {"type": "string", "required": False, "description": "Exact company match"},
                    "tag": {"type": "string", "required": False},
                    "favorite": {"type": "string", "required": False, "enum": ["yes", "no"], "description": "Omit for no filter"},
                    "keyword": {"type": "string", "required": False, "description": "Matches name, pinyin, company"},
                    "sort_by": {"type": "string", "required": False, "default": "name_normalized", "enum": list(SORTABLE_FIELDS)},
                    "sort_order": {"type": "string", "required": False, "default": "asc", "enum": ["asc", "desc"]},
                },
                "examples": [
                    "contact-manager list",
                    "contact-manager list --company Acme --sort-by created_at --sort-order desc",
                    "contact-manager list --tag friend --page 2 --page-size 10",
                ],
            },
            "search": {
                "description": "Search contacts by keyword across name, pinyin, company, note and contact point values",
                "params": {
                    "keyword": {"type": "string", "required": True, "description": "A name, a pinyin fragment, a phone number, an email..."},
                    "page": {"type": "integer", "required": False, "default": 1, "min": 1},
                    "page_size": {"type": "integer", "required": False, "default": 20, "min": 1, "max": 100},
                },
                "examples": [
                    "contact-manager search --keyword zhangsan",
                    "contact-manager search --keyword 13800000000",
                ],
            },
            "point add": {
                "description": f"Add a contact point. kind is one of: {kinds}",
                "params": {
                    "contact_id": {"type": "integer", "required": True, "description": "Contact ID"},
                    "kind": {"type": "string", "required": True, "enum": list(POINT_KINDS)},
                    "value": {"type": "string", "required": True},
                    "label": {"type": "string", "required": False, "description": "e.g. work, home"},
                    "primary": {"type": "boolean", "required": False, "default": False, "description": "Demotes the previous primary of the same kind"},
                },
                "examples": [
                    "contact-manager point add --contact-id 1 --kind mobile --value 13800000000 --primary",
                ],
            },
            "point list": {
                "description": "List a contact's points, primary first",
                "params": {
                    "contact_id": {"type": "integer", "required": True},
                    "kind": {"type": "string", "required": False, "enum": list(POINT_KINDS)},
                },
                "examples": ["contact-manager point list --contact-id 1"],
            },
            "point update": {
                "description": "Update a contact point (only provided fields change)",
                "params": {
                    "id": {"type": "integer", "required": True, "description": "Contact point ID"},
                    "value": {"type": "string", "required": False},
                    "label": {"type": "string", "required": False},
                    "kind": {"type": "string", "required": False, "enum": list(POINT_KINDS)},
                    "primary": {"type": "string", "required": False, "enum": ["yes", "no"], "description": "Omit for no change"},
                },
                "examples": ["contact-manager point update --id 5 --value 13900000000"],
            },
            "point delete": {
                "description": "Delete a contact point. This is a hard delete; the row is gone.",
                "params": {"id": {"type": "integer", "required": True, "description": "Contact point ID"}},
                "examples": ["contact-manager point delete --id 5"],
            },
            "vcard import": {
                "description": (
                    "Import RFC 6350 vCard 4.0 cards. Each card becomes one contact "
                    "with its TEL/EMAIL/IMPP/URL/ADR as points, CATEGORIES as tags, "
                    "and ORG/TITLE/BDAY/NOTE mapped. The batch is one transaction."
                ),
                "params": {
                    "file": {
                        "type": "string",
                        "required": False,
                        "description": "Read a .vcf file (UTF-8); exactly one of file/text",
                    },
                    "text": {
                        "type": "string",
                        "required": False,
                        "description": "The vCard text itself",
                    },
                },
                "examples": [
                    "contact-manager vcard import --file alice.vcf",
                    "contact-manager vcard import --text \"BEGIN:VCARD...END:VCARD\"",
                ],
            },
            "vcard export": {
                "description": "Export one contact as vCard 4.0 text (CRLF, folded at 75 octets)",
                "params": {
                    "id": {"type": "integer", "required": True, "description": "Contact ID"},
                    "out": {
                        "type": "string",
                        "required": False,
                        "description": "Write the vCard to this file instead of returning it",
                    },
                },
                "examples": ["contact-manager vcard export --id 1 --out alice.vcf"],
            },
            "user create": {
                "description": "Management: create an account and its profile row (library helper)",
                "params": {
                    "username": {"type": "string", "required": True},
                    "email": {"type": "string", "required": False, "description": "Unique; defaults to <username>@users.local"},
                    "display-name": {"type": "string", "required": False},
                    "status": {"type": "string", "required": False, "enum": ["active", "disabled"], "default": "active"},
                    "password": {"type": "string", "required": False, "description": "If given, provisions a password credential"},
                },
                "examples": ["contact-manager user create --username alice --password 'correct horse'"],
            },
            "user list": {
                "description": "Management: list accounts and their profile status",
                "params": {},
                "examples": ["contact-manager user list"],
            },
            "user show": {
                "description": "Management: show one account",
                "params": {"id": {"type": "integer", "required": True, "description": "Local user id"}},
                "examples": ["contact-manager user show --id 7"],
            },
            "user activate": {
                "description": "Management: set the profile status to active (bumps the session epoch)",
                "params": {"id": {"type": "integer", "required": True}},
                "examples": ["contact-manager user activate --id 7"],
            },
            "user deactivate": {
                "description": "Management: set the profile status to disabled (bumps the session epoch)",
                "params": {"id": {"type": "integer", "required": True}},
                "examples": ["contact-manager user deactivate --id 7"],
            },
            "user set-password": {
                "description": "Management: rotate a password credential (bumps the session epoch)",
                "params": {
                    "id": {"type": "integer", "required": True},
                    "password": {"type": "string", "required": True},
                },
                "examples": ["contact-manager user set-password --id 7 --password 'new secret'"],
            },
            "token issue": {
                "description": "Management: mint an opaque MCP token for a local user (prints it once)",
                "params": {
                    "user": {"type": "integer", "required": True, "description": "Local user id"},
                    "scope": {"type": "string", "required": True, "description": f"Comma-separated; one of {', '.join(SCOPES)}"},
                    "expires": {"type": "string", "required": False, "description": "Duration (30m, 12h, 7d) or ISO-8601 instant"},
                },
                "examples": ["contact-manager token issue --user 7 --scope contact.contacts:read,contact.contacts:write"],
            },
            "token revoke": {
                "description": "Management: revoke a token by row id or by the raw value",
                "params": {
                    "id": {"type": "integer", "required": False},
                    "token": {"type": "string", "required": False},
                },
                "examples": ["contact-manager token revoke --id 3"],
            },
            "token list": {
                "description": "Management: list tokens. Shows only the first 8 hex characters of each digest, never a token.",
                "params": {"user": {"type": "integer", "required": False, "description": "Restrict to one local user"}},
                "examples": ["contact-manager token list --user 7"],
            },
        },
    }
    print(json.dumps(schema, indent=2, ensure_ascii=False))
    sys.exit(EXIT_OK)


# 鈹€鈹€ CLI parser 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€


def _build_parser() -> argparse.ArgumentParser:
    dry_run_parent = argparse.ArgumentParser(add_help=False)
    dry_run_parent.add_argument("--dry-run", action="store_true", help="Preview action without executing")

    parser = argparse.ArgumentParser(
        prog="contact-manager",
        description="Address book CLI for LLM tool calling. Default output is JSON. Every business command requires an opaque local token.",
        epilog="Examples:\n"
               "  contact-manager whoami\n"
               "  contact-manager create --name '寮犱笁' --mobile 13800000000\n"
               "  contact-manager search --keyword zhangsan\n"
               "  contact-manager card --id 1\n"
               "  contact-manager --describe\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--human", action="store_true", help="Output human-readable text")
    parser.add_argument("--describe", action="store_true", help="Output machine-readable JSON schema and exit")
    parser.add_argument("--token", help="Opaque local token. Falls back to $RHOSOCIAL_CONTACT_TOKEN then $RHOSOCIAL_CONTACT_TOKEN_FILE.")

    sub = parser.add_subparsers(dest="command")
    # Declared up front so every grouped command answers a typed attribute
    # (``args.point_command is None`` for a bare ``point``) instead of being
    # probed for with ``getattr``.
    parser.set_defaults(
        user_command=None,
        token_command=None,
        point_command=None,
        vcard_command=None,
    )

    p_who = sub.add_parser("whoami", help="Show the authenticated user")
    p_who.set_defaults(func=_cmd_whoami)

    p_create = sub.add_parser("create", parents=[dry_run_parent], help="Create a contact")
    p_create.add_argument("--name", required=True, help="Contact name (non-empty)")
    p_create.add_argument("--company", help="Company or organisation")
    p_create.add_argument("--title", help="Job title")
    p_create.add_argument("--department", help="Department")
    p_create.add_argument("--birthday", help="Date of birth, YYYY-MM-DD")
    p_create.add_argument("--note", help="Free-form notes")
    p_create.add_argument("--favorite", action="store_true", help="Mark as a favourite")
    p_create.add_argument("--tags", help="Comma-separated tags")
    p_create.add_argument("--mobile", help="Mobile number, added as a 'mobile' point")
    p_create.add_argument("--email", help="Email address, added as an 'email' point")
    p_create.add_argument("--wechat", help="WeChat or IM id, added as an 'im' point")
    p_create.add_argument("--address", help="Postal address, added as an 'address' point")
    p_create.set_defaults(func=_cmd_create)

    p_get = sub.add_parser("get", help="Get a contact by ID")
    p_get.add_argument("--id", type=int, required=True, help="Contact ID")
    p_get.set_defaults(func=_cmd_get)

    p_card = sub.add_parser("card", help="Get a contact with all of its contact points")
    p_card.add_argument("--id", type=int, required=True, help="Contact ID")
    p_card.set_defaults(func=_cmd_card)

    p_update = sub.add_parser("update", parents=[dry_run_parent], help="Update a contact (only provided fields change)")
    p_update.add_argument("--id", type=int, required=True, help="Contact ID")
    p_update.add_argument("--name", help="New name (recomputes the stored pinyin)")
    p_update.add_argument("--company", help="New company")
    p_update.add_argument("--title", help="New job title")
    p_update.add_argument("--department", help="New department")
    p_update.add_argument("--birthday", help="New date of birth, YYYY-MM-DD")
    p_update.add_argument("--note", help="New notes")
    p_update.add_argument("--tags", help="New comma-separated tags")
    p_update.add_argument("--favorite", choices=["yes", "no"], help="Set or clear the favourite flag")
    p_update.set_defaults(func=_cmd_update)

    p_delete = sub.add_parser("delete", parents=[dry_run_parent], help="Soft-delete a contact")
    p_delete.add_argument("--id", type=int, required=True, help="Contact ID")
    p_delete.set_defaults(func=_cmd_delete)

    p_list = sub.add_parser("list", help="List contacts with pagination, filtering, sorting")
    p_list.add_argument("--page", type=int, default=1, help="Page number (default: 1)")
    p_list.add_argument("--page-size", type=int, default=20, help="Items per page (default: 20, max 100)")
    p_list.add_argument("--company", help="Filter by exact company name")
    p_list.add_argument("--tag", help="Filter to contacts carrying this tag")
    p_list.add_argument("--favorite", choices=["yes", "no"], help="Filter to favourites or non-favourites")
    p_list.add_argument("--keyword", "-k", help="Match name, pinyin or company")
    p_list.add_argument("--sort-by", default="name_normalized", choices=list(SORTABLE_FIELDS))
    p_list.add_argument("--sort-order", default="asc", choices=["asc", "desc"])
    p_list.set_defaults(func=_cmd_list)

    p_search = sub.add_parser("search", help="Search contacts across name, pinyin, company, note and contact point values")
    p_search.add_argument("--keyword", "-k", required=True, help="A name, pinyin fragment, phone number or email")
    p_search.add_argument("--page", type=int, default=1, help="Page number (1-based)")
    p_search.add_argument("--page-size", type=int, default=20, help="Items per page (max 100)")
    p_search.set_defaults(func=_cmd_search)

    p_point = sub.add_parser("point", help="Contact point commands")
    point_sub = p_point.add_subparsers(dest="point_command")

    p_padd = point_sub.add_parser("add", help="Add a contact point")
    p_padd.add_argument("--contact-id", type=int, required=True, help="Contact ID")
    p_padd.add_argument("--kind", required=True, choices=list(POINT_KINDS), help="What sort of value this is")
    p_padd.add_argument("--value", required=True, help="The value itself")
    p_padd.add_argument("--label", help="e.g. work, home")
    p_padd.add_argument("--primary", action="store_true", help="Make this the primary of its kind")
    p_padd.set_defaults(func=_cmd_point_add)

    p_plist = point_sub.add_parser("list", help="List a contact's points")
    p_plist.add_argument("--contact-id", type=int, required=True, help="Contact ID")
    p_plist.add_argument("--kind", choices=list(POINT_KINDS), help="Filter to one kind")
    p_plist.set_defaults(func=_cmd_point_list)

    p_pupd = point_sub.add_parser("update", help="Update a contact point")
    p_pupd.add_argument("--id", type=int, required=True, help="Contact point ID")
    p_pupd.add_argument("--value", help="New value")
    p_pupd.add_argument("--label", help="New label")
    p_pupd.add_argument("--kind", choices=list(POINT_KINDS), help="New kind")
    p_pupd.add_argument("--primary", choices=["yes", "no"], help="Set or clear primary")
    p_pupd.set_defaults(func=_cmd_point_update)

    p_pdel = point_sub.add_parser("delete", parents=[dry_run_parent], help="Delete a contact point")
    p_pdel.add_argument("--id", type=int, required=True, help="Contact point ID")
    p_pdel.set_defaults(func=_cmd_point_delete)

    p_vcard = sub.add_parser("vcard", help="vCard 4.0 import and export")
    vcard_sub = p_vcard.add_subparsers(dest="vcard_command")

    p_vimport = vcard_sub.add_parser("import", help="Import one or more vCard cards")
    source = p_vimport.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", help="Read a .vcf file (UTF-8)")
    source.add_argument("--text", help="The vCard text itself")
    p_vimport.set_defaults(func=_cmd_vcard_import)

    p_vexport = vcard_sub.add_parser("export", help="Export one contact as vCard 4.0")
    p_vexport.add_argument("--id", type=int, required=True, help="Contact ID")
    p_vexport.add_argument("--out", help="Write the vCard to this file instead of returning it")
    p_vexport.set_defaults(func=_cmd_vcard_export)

    p_user = sub.add_parser("user", help="Management: account lifecycle (library helpers)")
    user_sub = p_user.add_subparsers(dest="user_command")

    p_ucreate = user_sub.add_parser("create", help="Create an account and its profile row")
    p_ucreate.add_argument("--username", required=True)
    p_ucreate.add_argument("--email", help="Unique; defaults to <username>@users.local")
    p_ucreate.add_argument("--display-name")
    p_ucreate.add_argument("--status", default="active", choices=["active", "disabled"])
    p_ucreate.add_argument("--password", help="If given, provisions a password credential")
    p_ucreate.set_defaults(func=_cmd_user_create)

    p_ulist = user_sub.add_parser("list", help="List accounts")
    p_ulist.set_defaults(func=_cmd_user_list)

    p_ushow = user_sub.add_parser("show", help="Show one account")
    p_ushow.add_argument("--id", type=int, required=True)
    p_ushow.set_defaults(func=_cmd_user_show)

    p_uact = user_sub.add_parser("activate", help="Set profile status to active")
    p_uact.add_argument("--id", type=int, required=True)
    p_uact.set_defaults(func=_cmd_user_set_status, status="active")

    p_udeact = user_sub.add_parser("deactivate", help="Set profile status to disabled")
    p_udeact.add_argument("--id", type=int, required=True)
    p_udeact.set_defaults(func=_cmd_user_set_status, status="disabled")

    p_upw = user_sub.add_parser("set-password", help="Rotate a password credential")
    p_upw.add_argument("--id", type=int, required=True)
    p_upw.add_argument("--password", required=True)
    p_upw.set_defaults(func=_cmd_user_set_password)

    p_token = sub.add_parser("token", help="Management: opaque local token lifecycle")
    token_sub = p_token.add_subparsers(dest="token_command")

    p_tissue = token_sub.add_parser("issue", help="Mint a token (prints it once)")
    p_tissue.add_argument("--user", type=int, required=True, help="Local user id the token belongs to")
    p_tissue.add_argument("--scope", required=True, help=f"Comma-separated; one of {', '.join(SCOPES)}")
    p_tissue.add_argument("--expires", default=None, help="Duration (30m, 12h, 7d) or ISO-8601 instant")
    p_tissue.set_defaults(func=_cmd_token_issue)

    p_trevoke = token_sub.add_parser("revoke", help="Revoke an issued token")
    p_trevoke.add_argument("--id", type=int, default=None, help="Row id to revoke")
    p_trevoke.add_argument("--token", default=None, help="Raw token (looked up by its digest)")
    p_trevoke.set_defaults(func=_cmd_token_revoke)

    p_tlist = token_sub.add_parser("list", help="List issued tokens (digests only)")
    p_tlist.add_argument("--user", type=int, default=None)
    p_tlist.set_defaults(func=_cmd_token_list)

    return parser


# 鈹€鈹€ Main 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€


async def _run(args: argparse.Namespace) -> None:
    if not args.command:
        _err("MISSING_COMMAND", "No command specified. Use --help for usage.", EXIT_ARGS)

    # Every grouping command needs one of its own subcommands.  Checked before
    # anything else, and for all of them rather than only the management ones:
    # `contact-manager point` with no subcommand is an argument error, and
    # answering "unauthenticated" for it would send the caller looking for a
    # credential problem that does not exist.
    groups = {
        "user": args.user_command,
        "token": args.token_command,
        "point": args.point_command,
        "vcard": args.vcard_command,
    }
    if args.command in groups and not groups[args.command]:
        _err(
            "MISSING_COMMAND",
            f"'{args.command}' needs a subcommand. Use --help.",
            EXIT_ARGS,
        )

    _ARGS.__dict__.update(vars(args))
    try:
        identity = get_identity_config()
    except ConfigurationError as exc:
        _err("CONFIG_ERROR", str(exc), EXIT_GENERAL)
        return
    if identity.is_console:
        # Every command below resolves a token against `local_tokens` and reads
        # the account row that owns it.  A console deployment has neither: its
        # callers are subjects at the shared issuer.
        _err(
            "STANDALONE_ONLY",
            "the contact-manager CLI is a standalone-mode surface: it authenticates "
            "against this deployment's local token table. This deployment selects "
            "IDENTITY_SYSTEM=agentplane, so use the MCP endpoint (with the session's "
            "bearer token) instead.",
            EXIT_GENERAL,
        )
        return

    # Read the credential before touching the database: a caller with no token
    # is refused without paying for a connection, and an unreachable database
    # is reported as a configuration problem only when one is actually needed.
    token: str | None = None
    if args.command not in MANAGEMENT_COMMANDS:
        try:
            token = args.token or get_token()
        except DatabaseError as e:
            _err("CONFIG_ERROR", str(e), EXIT_GENERAL)
            return
        if not token:
            _err(
                "UNAUTHENTICATED",
                "no bearer token. Pass --token, or set RHOSOCIAL_CONTACT_TOKEN / "
                "RHOSOCIAL_CONTACT_TOKEN_FILE (see .env.example).",
                EXIT_UNAUTHENTICATED,
            )
            return

    pool = await _init(args)
    if pool is None:
        return
    try:
        # One connection for the whole command: every model resolves to it, and
        # the command's transactions all live inside this scope.
        async with connection(pool):
            if token is not None and not await _authenticate(pool, token):
                return
            await args.func(args)
    finally:
        await close_pool(pool)


def main() -> None:
    # A CLI process is short-lived and uses one connection, so pool warmup
    # would only cost an extra connect.
    apply_cli_defaults()
    # Before anything else: the ORM logs every statement at DEBUG, and those
    # lines would land on the same stream as the JSON envelope.
    configure_logging()
    parser = _build_parser()
    args = parser.parse_args()
    try:
        if args.describe:
            _describe()
            return
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        sys.exit(EXIT_GENERAL)
    except SystemExit:
        raise
    except ConfigurationError as exc:
        _err("CONFIG_ERROR", str(exc), EXIT_GENERAL)
    except ContactManagerError as exc:
        _err("CONTACT_MANAGER_ERROR", str(exc), EXIT_GENERAL)
    except DatabaseError as exc:
        _err("CONFIG_ERROR", str(exc), EXIT_GENERAL)
    except Exception as exc:  # noqa: BLE001 - the envelope is the contract here
        # A traceback on stdout would break every caller that parses JSON.
        print(f"unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        _err("INTERNAL_ERROR", f"{type(exc).__name__}: {exc}", EXIT_GENERAL)


if __name__ == "__main__":
    main()
