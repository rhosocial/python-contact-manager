# src/contact_manager/setup_db.py
"""Database schema setup.  Run as: ``contact-manager-setup-db``.

The schema is the named queries in
:mod:`contact_manager.models.impl.postgres.schema`, applied as a plan by
:mod:`contact_manager.models.impl.postgres.migration`; this script supplies the
connection and hands the work to the PostgreSQL backend CLI.  It does not render
or execute DDL itself, so the deploy step and an operator running the CLI by hand
do exactly the same thing.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

from .config import (
    configure_logging,
    get_db_config,
    get_deploy_environment,
    get_identity_config,
)


class SchemaDeploy:
    """Apply this service's named migrations through the backend CLI."""

    #: The backend whose dialect the named queries are written for.
    BACKEND = "rhosocial.activerecord.backend.impl.postgres"

    #: The named migration that applies ``CREATE_STATEMENTS`` in order.
    MIGRATION = "contact_manager.models.impl.postgres.migration.CreateSchema"

    @staticmethod
    def environment(config: Any) -> dict[str, str]:
        """The CLI's connection variables, from this service's configuration.

        Passed through the environment rather than ``--password``: an argument
        is visible in the process list and in shell history, and the CLI already
        reads these names.
        """
        return {
            "POSTGRES_HOST": config.host,
            "POSTGRES_PORT": str(config.port),
            "POSTGRES_DATABASE": config.database,
            "POSTGRES_USER": config.username,
            "POSTGRES_PASSWORD": config.password,
        }

    def run(self, direction: str = "up") -> None:
        """Invoke ``named-migration`` for this service's provisioning step."""
        config = get_db_config()
        argv = [
            sys.executable,
            "-m",
            self.BACKEND,
            "named-migration",
            self.MIGRATION,
            "--direction",
            direction,
        ]
        subprocess.run(
            argv,
            env=get_deploy_environment(self.environment(config)),
            check=True,
        )


def main() -> None:
    configure_logging()
    try:
        SchemaDeploy().run()
        print("Schema ensured.  See the CLI output above for the applied steps.")
        if get_identity_config().is_console:
            # No local account to open: callers are subjects at the shared
            # issuer, and this service keys their rows by that `sub`.
            print(
                "Next: users sign in at the shared issuer; this deployment keeps "
                "no local account table on the request path."
            )
        else:
            print(
                "Next: contact-manager user create --username <name> --password <secret>\n"
                "      contact-manager token issue --user <id> --scope "
                "contact.contacts:read,contact.contacts:write   (prints a token once)"
            )
    except subprocess.CalledProcessError as exc:
        print(
            f"contact-manager-setup-db failed: the backend CLI exited {exc.returncode}",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
