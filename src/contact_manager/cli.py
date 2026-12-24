"""CLI for the address book — LLM-optimized design.

All output is JSON by default (envelope structure). Use --human for human-readable.
All parameters are named (--key value). No interactive prompts.

Identity comes from a bearer token (``--token`` / ``CONTACT_TOKEN`` /
``CONTACT_TOKEN_FILE``).  The same credential a remote MCP client sends in the
``Authorization`` header is accepted here, so one token works on both surfaces.

**This CLI is a standalone-mode surface.**  It authenticates against this
service's own token table and its management commands provision that table,
which is why a console deployment (``CONTACT_IDENTITY_SYSTEM=agentplane``) is
served through the MCP endpoint only: it has no local account row to resolve a
token against, and no account of its own to create.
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
    get_token,
)
from .db import close_pool, connection, create_pool
from .errors import (
    AccountClosed,
    ConfigurationError,
    ContactManagerError,
    Unauthenticated,
    UsernameTaken,
)
from .identity import current_cli_token, current_user_id, set_cli_user
from .models import (
    POINT_KINDS,
    SCOPES,
    SORTABLE_FIELDS,
    ApiToken,
    Contact,
    ContactPoint,
    User,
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


# ── Commands ─────────────────────────────────────────────────────────────────


async def _init(args: argparse.Namespace) -> AsyncBackendPool | None:
    """Build the pool, configure logging, and read the token.

    Returns the pool rather than storing it, so closing it has exactly one
    owner: ``_run``.
    """
    try:
        pool = await create_pool()
        configure_logging()
    except DatabaseError as e:
        _err("CONFIG_ERROR", str(e), EXIT_GENERAL)
        return None

    if args.command in MANAGEMENT_COMMANDS:
        return pool

    try:
        token = getattr(args, "token", None) or get_token()
    except DatabaseError as e:
        _err("CONFIG_ERROR", str(e), EXIT_GENERAL)
        return None
    if not token:
        _err(
            "UNAUTHENTICATED",
            "no bearer token. Pass --token, or set CONTACT_TOKEN / "
            "CONTACT_TOKEN_FILE (see .env.example).",
            EXIT_UNAUTHENTICATED,
        )
        return None
    return pool


async def _authenticate(token: str) -> bool:
    """Bind the CLI identity, inside a connection scope.

    A query like any other, and the caller has already opened a scope for it.
    Calling ``User.authenticate`` before entering one is what forced the
    process-wide fallback backend that leaked a connection whenever the pool
    was replaced.
    """
    try:
        user = await User.authenticate(token)
    except Unauthenticated as e:
        _err("UNAUTHENTICATED", str(e), EXIT_UNAUTHENTICATED)
        return False
    except AccountClosed as e:
        _err("FORBIDDEN", str(e), EXIT_FORBIDDEN)
        return False
    set_cli_user(user.id, token)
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
    if getattr(_ARGS, "human", False):
        print(_human(data))
        sys.exit(EXIT_OK)
    _ok(data)


# ── Contact commands ─────────────────────────────────────────────────────────


async def _cmd_whoami(args: argparse.Namespace) -> None:
    user_id = current_user_id()
    user = await User.find_one(user_id)
    token = current_cli_token()
    granted: list = []
    if token:
        record = await User.resolve_token(token)
        granted = list(record.scope_list or ())
    data = {
        "user_id": user_id,
        "username": user.username if user is not None else None,
        "is_active": user.is_active if user is not None else None,
        "scopes": granted,
        "available_scopes": list(SCOPES),
    }
    if getattr(args, "human", False):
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


async def _cmd_user_open(args: argparse.Namespace) -> None:
    try:
        scopes = _split_scopes(args.scope) or list(SCOPES)
        user, token = await User.open_account(
            args.username, scopes=scopes, label=args.label
        )
    except (UsernameTaken, ValueError) as e:
        _err("VALIDATION_ERROR", str(e), EXIT_VALIDATION)
        return
    _emit({
        "user_id": user.id,
        "username": user.username,
        "scopes": scopes,
        "token": token,
        "token_notice": "shown once; only its SHA-256 digest is stored",
    })


async def _cmd_user_close(args: argparse.Namespace) -> None:
    user = await User.find_one(args.id)
    if user is None:
        _err("NOT_FOUND", f"User {args.id} not found", EXIT_NOT_FOUND)
        return
    await user.close_account()
    _emit({"closed": {"id": user.id, "username": user.username}})


async def _cmd_token_issue(args: argparse.Namespace) -> None:
    user = await User.find_one(args.id)
    if user is None:
        _err("NOT_FOUND", f"User {args.id} not found", EXIT_NOT_FOUND)
        return
    try:
        scopes = _split_scopes(args.scope) or list(SCOPES)
        token, token_id = await user.issue_token(scopes=scopes, label=args.label)
    except ValueError as e:
        _err("VALIDATION_ERROR", str(e), EXIT_VALIDATION)
        return
    _emit({"user_id": user.id, "token_id": token_id, "token": token, "scopes": scopes})


async def _cmd_token_revoke(args: argparse.Namespace) -> None:
    record = await ApiToken.find_one(args.token_id)
    if record is None:
        _err("NOT_FOUND", f"Token {args.token_id} not found", EXIT_NOT_FOUND)
        return
    user = await User.find_one(record.user_id)
    if user is None:
        _err("NOT_FOUND", f"User {record.user_id} not found", EXIT_NOT_FOUND)
        return
    await user.revoke_token(record.id)
    _emit({"revoked": {"token_id": record.id, "label": record.label}})


async def _cmd_token_list(args: argparse.Namespace) -> None:
    query = ApiToken.query()
    if args.id is not None:
        query = query.where(ApiToken.c.user_id == args.id)
    records = await query.order_by((ApiToken.c.id, "ASC")).all()
    items = [
        {
            "id": r.id,
            "user_id": r.user_id,
            "label": r.label,
            "token_hash_prefix": r.token_hash[:8],
            "revoked": r.revoked_at is not None,
            "expires_at": r.expires_at.isoformat() if r.expires_at else None,
        }
        for r in records
    ]
    _emit({"items": items, "total": len(items)})


def _split_scopes(raw: str | None) -> list | None:
    return [s.strip() for s in raw.split(",") if s.strip()] if raw else None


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


# ── Describe ─────────────────────────────────────────────────────────────────


def _describe() -> None:
    kinds = ", ".join(POINT_KINDS)
    schema = {
        "name": "contact-manager",
        "version": "0.1.0",
        "description": "Address book CLI for LLM tool calling",
        "output_format": "JSON envelope: {\"status\": \"ok\"|\"error\", \"data\": ..., \"error\": ...}",
        "authentication": {
            "how": "Business commands require a bearer token via --token, CONTACT_TOKEN, or "
                   "CONTACT_TOKEN_FILE. Remote MCP clients send the same token in the "
                   "Authorization header. Management commands ('user', 'token') are exempt: they "
                   "provision and revoke credentials, and are authorised by local access to the "
                   "database rather than by a token.",
            "scope": "Tokens resolve to exactly one user. Every command sees only that user's "
                     "contacts and contact points; another user's id reads as NOT_FOUND rather "
                     "than FORBIDDEN, so ids cannot be probed.",
            "whoami": "Run 'whoami' to see the current user.",
        },
        "exit_codes": {
            "0": "success",
            "1": "general error (including configuration problems)",
            "2": "argument error",
            "20": "resource not found (including another user's contact)",
            "40": "validation error",
            "41": "unauthenticated (missing, unknown, revoked, or expired token)",
            "42": "forbidden (deactivated account)",
        },
        "global_options": {
            "--token": "Bearer token. Defaults to $CONTACT_TOKEN, then $CONTACT_TOKEN_FILE.",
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
                    "contact-manager create --name '张三' --mobile 13800000000",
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
            "user open": {
                "description": "Management: create an account and issue its first token. Prints the plaintext token once.",
                "params": {
                    "username": {"type": "string", "required": True},
                    "scope": {"type": "string", "required": False, "description": f"Comma-separated; one of {', '.join(SCOPES)}"},
                    "label": {"type": "string", "required": False},
                },
                "examples": ["contact-manager user open --username alice"],
            },
            "user close": {
                "description": "Management: deactivate an account and revoke all of its tokens. Contacts are kept but become unreachable.",
                "params": {
                    "id": {
                        "type": "string",
                        "required": True,
                        "description": "User ID (UUID)",
                    }
                },
                "examples": ["contact-manager user close --id 3f2b9c1e-..."],
            },
            "token issue": {
                "description": "Management: mint an extra token for a user",
                "params": {
                    "id": {
                        "type": "string",
                        "required": True,
                        "description": "User ID (UUID)",
                    },
                    "scope": {"type": "string", "required": False},
                    "label": {"type": "string", "required": False},
                },
                "examples": ["contact-manager token issue --id 3f2b9c1e-... --label laptop"],
            },
            "token revoke": {
                "description": "Management: revoke a token by id",
                "params": {"token_id": {"type": "integer", "required": True}},
                "examples": ["contact-manager token revoke --token-id 3"],
            },
            "token list": {
                "description": "Management: list tokens. Shows only the first 8 hex characters of each digest, never a token.",
                "params": {
                    "id": {
                        "type": "string",
                        "required": False,
                        "description": "Restrict to one user (UUID)",
                    }
                },
                "examples": ["contact-manager token list --id 3f2b9c1e-..."],
            },
        },
    }
    print(json.dumps(schema, indent=2, ensure_ascii=False))
    sys.exit(EXIT_OK)


# ── CLI parser ───────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    dry_run_parent = argparse.ArgumentParser(add_help=False)
    dry_run_parent.add_argument("--dry-run", action="store_true", help="Preview action without executing")

    parser = argparse.ArgumentParser(
        prog="contact-manager",
        description="Address book CLI for LLM tool calling. Default output is JSON. Every command requires a bearer token.",
        epilog="Examples:\n"
               "  contact-manager whoami\n"
               "  contact-manager create --name '张三' --mobile 13800000000\n"
               "  contact-manager search --keyword zhangsan\n"
               "  contact-manager card --id 1\n"
               "  contact-manager --describe\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--human", action="store_true", help="Output human-readable text")
    parser.add_argument("--describe", action="store_true", help="Output machine-readable JSON schema and exit")
    parser.add_argument("--token", help="Bearer token. Falls back to $CONTACT_TOKEN then $CONTACT_TOKEN_FILE.")

    sub = parser.add_subparsers(dest="command")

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

    p_user = sub.add_parser("user", help="Management: account lifecycle")
    user_sub = p_user.add_subparsers(dest="user_command")

    p_uopen = user_sub.add_parser("open", help="Create an account and issue its first token")
    p_uopen.add_argument("--username", required=True)
    p_uopen.add_argument("--scope", help=f"Comma-separated; one of {', '.join(SCOPES)}")
    p_uopen.add_argument("--label")
    p_uopen.set_defaults(func=_cmd_user_open)

    p_uclose = user_sub.add_parser("close", help="Deactivate an account and revoke its tokens")
    p_uclose.add_argument(
        "--id", required=True, help="User ID (a UUID in this service's directory)"
    )
    p_uclose.set_defaults(func=_cmd_user_close)

    p_token = sub.add_parser("token", help="Management: token lifecycle")
    token_sub = p_token.add_subparsers(dest="token_command")

    p_tissue = token_sub.add_parser("issue", help="Mint an extra token")
    p_tissue.add_argument(
        "--id", required=True, help="User ID (a UUID in this service's directory)"
    )
    p_tissue.add_argument("--scope", help=f"Comma-separated; one of {', '.join(SCOPES)}")
    p_tissue.add_argument("--label")
    p_tissue.set_defaults(func=_cmd_token_issue)

    p_trevoke = token_sub.add_parser("revoke", help="Revoke a token")
    p_trevoke.add_argument("--token-id", type=int, required=True)
    p_trevoke.set_defaults(func=_cmd_token_revoke)

    p_tlist = token_sub.add_parser("list", help="List tokens (digests only)")
    p_tlist.add_argument("--id", help="Restrict to one user (UUID)")
    p_tlist.set_defaults(func=_cmd_token_list)

    return parser


# ── Main ─────────────────────────────────────────────────────────────────────


async def _run(args: argparse.Namespace) -> None:
    if not args.command:
        _err("MISSING_COMMAND", "No command specified. Use --help for usage.", EXIT_ARGS)

    # Every grouping command needs one of its own subcommands.  Checked before
    # anything else, and for all of them rather than only the management ones:
    # `contact-manager point` with no subcommand is an argument error, and
    # answering "unauthenticated" for it would send the caller looking for a
    # credential problem that does not exist.  The management commands get this
    # for free anyway — they never require a token.
    groups = {
        "user": "user_command",
        "token": "token_command",
        "point": "point_command",
        "vcard": "vcard_command",
    }
    if args.command in groups:
        attr = groups[args.command]
        if not getattr(args, attr, None):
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
        # Every command below resolves a token against `cm_api_tokens` and reads
        # the account row that owns it.  A console deployment has neither: its
        # callers are Keycloak subjects and its identity is the token's `sub`.
        _err(
            "STANDALONE_ONLY",
            "the contact-manager CLI is a standalone-mode surface: it authenticates "
            "against this service's own token table. This deployment selects "
            "CONTACT_IDENTITY_SYSTEM=agentplane, so use the MCP endpoint (with the "
            "session's bearer token) instead.",
            EXIT_GENERAL,
        )
        return
    pool = await _init(args)
    if pool is None:
        return
    try:
        # One connection for the whole command: every model resolves to it, and
        # the command's transactions all live inside this scope.
        async with connection(pool):
            if args.command not in MANAGEMENT_COMMANDS:
                try:
                    token = getattr(args, "token", None) or get_token()
                except DatabaseError as e:
                    _err("CONFIG_ERROR", str(e), EXIT_GENERAL)
                    return
                if not await _authenticate(token):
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
