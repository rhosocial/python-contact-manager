# tests/test_configuration_shape.py
"""Deployment values are configuration by SHAPE, not by value.

Three structural invariants (see deploy/CONFIGURATION-POLICY.md):

1. One reader: `os.environ` / `os.getenv` appears only in the modules that own
   configuration (settings / config / serve).
2. No default outside settings: a parameter that carries a deployment value
   (cookie, issuer, audience, resource, login/public URL, domain, bind
   host/port, schema, secret, certificate path) may not have a default unless
   it is declared in a settings module.
3. Names are owned by the platform: every variable a settings module hands to
   `os.environ` / `getenv` is `<BRAND>_CONTACT_<FIELD>`. `<BRAND>` is the
   `APP_BRAND` value (default `RHOSOCIAL`), read in that module and nowhere
   else, so a deployer running under their own brand reads their own names
   without patching code. A composed name therefore has to be built from the
   brand and the application segment; the pre-brand alias `CONTACT_<FIELD>` is
   only readable inside the accessor that tries the branded name first.

All are independent of the literal, so a future hardcoded value fails the
guard wherever it appears, whatever it says.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from contact_manager import config
from contact_manager.config import (
    DEFAULT_BRAND,
    EnvironmentNames,
    IdentityConfig,
    IdentitySystem,
)

SRC = Path(__file__).resolve().parents[1] / "src"

#: Modules allowed to read the environment (rule 1).
ENV_READERS = ("config", "settings", "serve", "cli")

#: Parameter names that carry a deployment value (rule 2).
VALUE_NAME_PARTS = (
    "cookie",
    "issuer",
    "audience",
    "resource",
    "jwks",
    "login_url",
    "public_url",
    "domain",
    "bind_host",
    "bind_port",
    "schema",
    "secret",
    "cert",
    "samesite",
)

#: The one bootstrap variable (rule 3), and the segment it precedes.
BOOTSTRAP = "APP_BRAND"
APP_SEGMENT = "CONTACT"

#: The identifiers a composed name interpolates the brand and the app segment
#: from. `APP_FIELD_CODE` is the single spelling of the application segment.
BRAND_IDENTIFIERS = ("brand", "BRAND")
APP_SEGMENT_IDENTIFIERS = ("APP_FIELD_CODE",)


class EnvironmentName:
    """One expression this module hands to `os.environ` / `getenv` as a name."""

    def __init__(self, expression: ast.expr, line: int, accessor: ast.AST | None) -> None:
        self.expression = expression
        self.line = line
        self.accessor = accessor

    @property
    def literal(self) -> str | None:
        if isinstance(self.expression, ast.Constant) and isinstance(
            self.expression.value, str
        ):
            return self.expression.value
        return None

    @property
    def is_bootstrap(self) -> bool:
        """`APP_BRAND` is the one name no brand can prefix."""
        return self.literal == BOOTSTRAP

    def _mentions(self, identifiers: tuple[str, ...]) -> bool:
        for node in ast.walk(self.expression):
            if isinstance(node, ast.Name) and node.id in identifiers:
                return True
            if isinstance(node, ast.Attribute) and node.attr in identifiers:
                return True
        return False

    @property
    def is_branded(self) -> bool:
        """Built from the brand *and* the application segment."""
        return self._mentions(BRAND_IDENTIFIERS) and self._mentions(
            APP_SEGMENT_IDENTIFIERS
        )

    @property
    def is_alias(self) -> bool:
        """The pre-brand spelling: the application segment without the brand."""
        return self._mentions(APP_SEGMENT_IDENTIFIERS) and not self._mentions(
            BRAND_IDENTIFIERS
        )


class Module:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.text = path.read_text(encoding="utf-8-sig")
        self.tree = ast.parse(self.text)

    @property
    def is_env_reader(self) -> bool:
        return self.path.stem.startswith(ENV_READERS)

    def environment_reads(self) -> list[int]:
        accesses: list[int] = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv"):
                if isinstance(node.value, ast.Name) and node.value.id == "os":
                    accesses.append(node.lineno)
            elif isinstance(node, ast.Name) and node.id == "environ":
                accesses.append(node.lineno)
        return accesses

    def environment_names(self) -> list[EnvironmentName]:
        """Names passed to `os.environ.get(...)` / `os.environ[...]` / `getenv`."""
        parents = self._parents()
        found: list[EnvironmentName] = []
        for node in ast.walk(self.tree):
            expression = self._name_expression(node)
            if expression is None:
                continue
            accessor = self._accessor(node, parents)
            found.append(EnvironmentName(expression, node.lineno, accessor))
        return found

    @staticmethod
    def _is_environ(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            return (
                node.attr == "environ"
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
            )
        return isinstance(node, ast.Name) and node.id == "environ"

    def _name_expression(self, node: ast.AST) -> ast.expr | None:
        if isinstance(node, ast.Subscript) and self._is_environ(node.value):
            return node.slice
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            function = node.func
            if function.attr not in ("get", "setdefault", "getenv"):
                return None
            environ_get = function.attr != "getenv" and self._is_environ(function.value)
            module_getenv = (
                function.attr == "getenv"
                and isinstance(function.value, ast.Name)
                and function.value.id == "os"
            )
            if not (environ_get or module_getenv):
                return None
            return node.args[0] if node.args else None
        return None

    def _parents(self) -> dict[ast.AST, ast.AST]:
        parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        return parents

    @staticmethod
    def _accessor(
        node: ast.AST, parents: dict[ast.AST, ast.AST]
    ) -> ast.AST | None:
        current = parents.get(node)
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return current
            current = parents.get(current)
        return None

    def defaulted_deployment_parameters(self) -> list[tuple[str, int]]:
        found: list[tuple[str, int]] = []
        for node in ast.walk(self.tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            arguments = node.args
            positional = list(arguments.posonlyargs) + list(arguments.args)
            defaults = [None] * (len(positional) - len(arguments.defaults))
            defaults += list(arguments.defaults)
            for parameter, default in zip(positional, defaults):
                if self._carries_a_value(default) and self._is_deployment_value(parameter.arg):
                    found.append((parameter.arg, parameter.lineno))
            for parameter, default in zip(
                arguments.kwonlyargs, arguments.kw_defaults
            ):
                if self._carries_a_value(default) and self._is_deployment_value(parameter.arg):
                    found.append((parameter.arg, parameter.lineno))
        return found

    @staticmethod
    def _carries_a_value(default) -> bool:
        """A default counts when it is a real value, not "unset"."""
        if isinstance(default, ast.Constant):
            return default.value not in (None, "", Ellipsis)
        return default is not None

    @staticmethod
    def _is_deployment_value(name: str) -> bool:
        return any(part in name for part in VALUE_NAME_PARTS)


class SourceScan:
    def __init__(self, path: Path = SRC) -> None:
        self._path = path

    def modules(self) -> list[Module]:
        return [
            Module(item)
            for item in self._path.rglob("*.py")
            if "__pycache__" not in item.parts
        ]


class TestConfigurationShape:
    def test_only_a_settings_module_reads_the_environment(self) -> None:
        offenders = [
            (module.path, module.environment_reads())
            for module in SourceScan().modules()
            if not module.is_env_reader and module.environment_reads()
        ]

        assert offenders == [], f"environment read outside a settings module: {offenders}"

    def test_no_deployment_parameter_has_a_default_outside_settings(self) -> None:
        offenders = [
            (module.path, name, line)
            for module in SourceScan().modules()
            if not module.is_env_reader
            for name, line in module.defaulted_deployment_parameters()
        ]

        assert offenders == [], f"defaulted deployment parameter: {offenders}"


class TestBrandedEnvironmentNames:
    """Rule 3: every name travels under the deployment's brand."""

    def test_every_environment_name_travels_under_the_brand(self) -> None:
        offenders: list[tuple[Path, int, str]] = []
        for module in SourceScan().modules():
            if not module.is_env_reader:
                continue
            names = module.environment_names()
            # Accessors that already read the branded name: only they may fall
            # back to the one-release alias.
            accessors_with_a_branded_name = {
                id(name.accessor) for name in names if name.is_branded
            }
            for name in names:
                if name.is_bootstrap:
                    continue
                if name.is_branded:
                    continue
                if name.literal is not None:
                    if not name.literal.startswith(f"{DEFAULT_BRAND}_"):
                        offenders.append((module.path, name.line, name.literal))
                    continue
                if name.is_alias and id(name.accessor) in accessors_with_a_branded_name:
                    continue
                offenders.append(
                    (module.path, name.line, "not composed from the brand")
                )

        assert offenders == [], f"environment name outside the brand: {offenders}"

    def test_the_brand_and_the_application_segment_are_constants(self) -> None:
        """A name is `f"{brand}_CONTACT_<field>"`, so both halves are values.

        The guard above recognises the composition by these identifiers; a
        rename here has to come with the rename of the guard, which is the
        point -- neither half may be inlined per read.
        """
        config = next(
            module for module in SourceScan().modules() if module.path.stem == "config"
        )
        constants = {
            target.id: node.value.value
            for node in ast.walk(config.tree)
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        assert constants["APP_FIELD_CODE"] == APP_SEGMENT
        assert constants["DEFAULT_BRAND"] == DEFAULT_BRAND


class TestBrandFromAppBrand:
    """Rule 3 behaviour: `APP_BRAND` selects the name that is read."""

    #: The fields a console identity read touches, in both spellings.
    FIELDS = (
        "IDENTITY_SYSTEM",
        "IDENTITY_OAUTH_ISSUER",
        "IDENTITY_OAUTH_AUDIENCE",
        "IDENTITY_OAUTH_JWKS_URI",
        "IDENTITY_RESOURCE",
        "PUBLIC_URL",
    )

    @pytest.fixture
    def clean_names(self, monkeypatch):
        """Start from a process that names no brand and no identity coordinate."""
        for field in self.FIELDS:
            for prefix in ("CONTACT", f"{DEFAULT_BRAND}_CONTACT", "ACME_CONTACT"):
                monkeypatch.delenv(f"{prefix}_{field}", raising=False)
        monkeypatch.delenv(BOOTSTRAP, raising=False)
        # The alias report is once per process, so a test that asserts it must
        # start with nothing reported yet.
        config._report_legacy.cache_clear()
        return monkeypatch

    def test_a_brand_composes_every_name_it_reads(self, clean_names):
        """`APP_BRAND=ACME` means `ACME_CONTACT_…` is what the process reads."""
        clean_names.setenv(BOOTSTRAP, "ACME")
        clean_names.setenv("ACME_CONTACT_IDENTITY_SYSTEM", "agentplane")
        clean_names.setenv(
            "ACME_CONTACT_IDENTITY_OAUTH_ISSUER", "https://id.example.com/realms/acme"
        )
        clean_names.setenv("ACME_CONTACT_PUBLIC_URL", "https://contact.example.com")

        identity = IdentityConfig.from_environment()
        assert identity.system is IdentitySystem.AGENTPLANE
        assert identity.issuer == "https://id.example.com/realms/acme"
        assert identity.resource == "https://contact.example.com/mcp"

    def test_the_brand_is_a_composition_and_not_a_constant(self):
        """The same code produces either prefix; nothing is patched per brand."""
        assert (
            EnvironmentNames(brand="ACME").branded("IDENTITY_OAUTH_ISSUER")
            == "ACME_CONTACT_IDENTITY_OAUTH_ISSUER"
        )
        assert (
            EnvironmentNames().branded("IDENTITY_SYSTEM")
            == f"{DEFAULT_BRAND}_CONTACT_IDENTITY_SYSTEM"
        )

    def test_the_alias_answers_alone_and_is_reported(self, clean_names, caplog):
        """An existing deployment's `CONTACT_…` keeps working for one release."""
        clean_names.setenv("CONTACT_IDENTITY_SYSTEM", "agentplane")
        clean_names.setenv(
            "CONTACT_IDENTITY_OAUTH_ISSUER", "https://id.example.com/realms/legacy"
        )
        clean_names.setenv("CONTACT_PUBLIC_URL", "https://contact.example.com")

        with caplog.at_level("WARNING"):
            identity = IdentityConfig.from_environment()

        assert identity.system is IdentitySystem.AGENTPLANE
        assert identity.issuer == "https://id.example.com/realms/legacy"
        assert any(
            "CONTACT_IDENTITY_OAUTH_ISSUER is deprecated" in record.getMessage()
            for record in caplog.records
        )

    def test_the_branded_name_wins_over_the_alias(self, clean_names):
        """The new name wins; the alias is only a fallback."""
        clean_names.setenv(BOOTSTRAP, "ACME")
        clean_names.setenv("ACME_CONTACT_IDENTITY_SYSTEM", "agentplane")
        clean_names.setenv(
            "ACME_CONTACT_IDENTITY_OAUTH_ISSUER", "https://id.example.com/realms/acme"
        )
        clean_names.setenv("ACME_CONTACT_PUBLIC_URL", "https://contact.example.com")
        clean_names.setenv(
            "CONTACT_IDENTITY_OAUTH_ISSUER", "https://id.example.com/realms/legacy"
        )

        identity = IdentityConfig.from_environment()
        assert identity.issuer == "https://id.example.com/realms/acme"
