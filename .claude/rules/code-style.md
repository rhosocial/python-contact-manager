# Code Style

## Python

- Python 3.12+ required
- Use `from __future__ import annotations` for forward references
- Type hints on all public functions
- f-strings for string formatting
- No comments unless explicitly asked
- Follow existing code patterns in the project

## Linting

- `ruff` for linting and formatting
- `black` for code formatting
- `isort` for import sorting
- Run `ruff check src/` before committing

## Naming

- `snake_case` for functions, methods, variables
- `PascalCase` for classes
- `UPPER_SNAKE_CASE` for constants
- Descriptive names; avoid single-letter variables except in loops

## Docstrings

Module and public function docstrings explain **why**, not what. The reason a
non-obvious line exists is the part a future reader cannot recover from the code;
restating the signature is noise.

The scaffolding copied from `schedule-manager` carries its reasoning inline and
that style is deliberate — those comments record decisions whose failure modes
are silent. Keep them when the file is copied; do not strip them.
