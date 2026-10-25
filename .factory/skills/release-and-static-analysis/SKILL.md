---
name: release-and-static-analysis
description: Run the full Smart Locker static analysis suite (lint_repo, ruff, mypy, vulture, deptry) and prepare or validate a vX.Y.Z release tag. Use when adding architectural rules, fixing lint findings, or cutting a new release.
---

# Smart Locker Static Analysis & Release Workflow

Follow this playbook when modifying repository invariants (`scripts/lint_repo.py`) or preparing a `vX.Y.Z` release.

## 1. Static Analysis Gate ("The Gardener")

Run all five static analysis checks in order before running the full test suite:

```bash
# 1. Cross-stack repository analyzer (8 layers, SQL select ban, headers, DOM IDs, CSS vars,
#    OpenAPI/SSE contracts, OSK inputmode, deploy LF & .env parity, version/tags, doc/ADR links,
#    frontend data-* actions, update-zip exclusions, security invariants, AST duplicate code)
python -m scripts.lint_repo

# 2. Ruff linter + security (S) + bugbear (B) + refurb (FURB) + complexity (C901 <= 15)
ruff check .

# 3. Strict mypy static type checking across all 70 files
mypy --config-file mypy.ini smart_locker config scripts

# 4. Dead code detection (Vulture)
vulture smart_locker config scripts --min-confidence 100 --ignore-names sig,frame,observable

# 5. Unused dependency detection (Deptry)
deptry . --known-first-party smart_locker --known-first-party config --known-first-party scripts --ignore DEP002,DEP003,DEP004
```

### Adding a New Static Analysis Rule (`pstack` `/correct` Standard)
Whenever a bug or review finding recurs:
1. Encode the constraint in `scripts/lint_repo.py` rather than only adding prose to `AGENTS.md`.
2. Ensure the error message names the exact file, function, or command to use instead.
3. Add a unit test in `tests/test_architecture.py` (`TestRepositoryStaticAnalyzer`) proving the check fails on a synthetic offender.
4. Register the check in the `AGENTS.md` **Rule Enforcement Map**.

## 2. Cutting a `vX.Y.Z` Release

### Version Source of Truth
- `smart_locker/__init__.py` (`__version__ = "X.Y.Z"`) is the canonical release version in code.
- `smart_locker/api/server.py` passes `__version__` to `FastAPI(..., version=__version__)`, which populates `info.version` in `docs/openapi.json`.
- `CHANGELOG.md` top release heading (`## [X.Y.Z] — YYYY-MM-DD`), `README.md` (`## Status`: ``tagged `vX.Y.Z` ``), and the highest Git tag (`vX.Y.Z`, or the immediate prior release tag while preparing `chore/release-vX.Y.Z` before tagging `main`) must all match `smart_locker.__version__`. Strict `GITHUB_REF_NAME == v{__version__}` and `git describe --exact-match` equality is enforced in `.github/workflows/release.yml`.
- Never use hyphen pre-release tags (`v0.3.0-rc.1`), because GNU `sort -V` in `deploy/install/update.sh` sorts `v0.3.0` *before* `v0.3.0-rc.1` and would refuse the final release zip on a Pi running the RC.

### Release Checklist
1. On a `chore/release-vX.Y.Z` branch off `main`:
   - Set `__version__ = "X.Y.Z"` in `smart_locker/__init__.py`.
   - Move `## [Unreleased]` items in `CHANGELOG.md` under `## [X.Y.Z] — YYYY-MM-DD`.
   - Update `README.md` `## Status` to ``tagged `vX.Y.Z` (YYYY-MM-DD)``.
   - Run `python -m scripts.export_openapi` to update `docs/openapi.json` (`info.version`).
   - Run `python -m scripts.lint_repo` and `python -m pytest tests/ -v`.
2. Merge `chore/release-vX.Y.Z` into `main` via Pull Request.
3. Place an annotated tag on the `main` merge commit and push it (which triggers `.github/workflows/release.yml` to build and attach `smart_locker_update.zip`):
   ```bash
   git checkout main && git pull origin main
   git tag -a vX.Y.Z -m "Release vX.Y.Z"
   git push origin vX.Y.Z
   ```
4. Rebase any open feature branches onto `main` after pushing a new `vX.Y.Z` tag so their `smart_locker.__version__` does not lag behind the highest local Git tag when running `python -m scripts.lint_repo` after `git fetch --tags`.
