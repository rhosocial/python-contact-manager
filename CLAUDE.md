# Contact Manager

This file is a pointer, not a second copy of the rules.

The authoritative project description — architecture, identity modes, hard rules
and domain decisions — is [`AGENTS.md`](AGENTS.md).  Detailed conventions live in
`.claude/rules/`:

- `project-overview.md` — architecture and purpose
- `code-style.md` — Python coding conventions
- `database-conventions.md` — model and DDL patterns, JSONB, derived fields
- `logging.md` — why the ORM's log silencing needs four separate workarounds
- `testing.md` — test framework and patterns

The identity model is **`rhosocial.user`'s**: `users`, `user_infos`,
`password_auths` and `local_tokens` are the library's tables and verifiers, and
this service provisions them with its deployment schema.  The address book
(`cm_contacts` / `cm_contact_points`) is what this project owns.
