# AGENTS.md

Instructions for AI coding agents working **in this repository**. It is short on purpose: it
links to the document that owns each topic instead of repeating it.

- **Using** the library in another project? Read [llms.txt](llms.txt) instead, or run
  `help(snapadmin)` for the module map.
- Contributor workflow, testing rules and releases: [CONTRIBUTING.md](CONTRIBUTING.md).
- Security model and API-stability policy: [SECURITY.md](SECURITY.md).

## Layout

- `snapadmin/`: the published package. Its docstring in `snapadmin/__init__.py` maps every module.
- `demo/`: a runnable project (`demo/core/` settings, `demo/apps/shop/` models). Not in the wheel.
- `tests/`: the suite. Browser tests are in `tests/e2e/`.
- `docs/index.html`: the documentation site. `docs/releases/`: release notes, one file per version.

## Setup and checks

```bash
pip install -r demo/requirements.txt
pytest --no-cov tests/test_checks.py     # one file, while working
SNAPADMIN_TEST_ADMIN_THEME=stock pytest  # the suite on Django's stock admin
ruff check snapadmin && ruff format --check snapadmin
PYTHONPATH=. mypy
python scripts/gates.py                  # everything CI runs, before a push
```

A gate reported as "not run" has not passed. Say so in your summary.

## Rules

- Everything in the repository is in English. Translations live only in the `.po` catalogs
  (terms: `docs/i18n/glossary.json`; native review: `docs/i18n/REVIEWING.md`).
- Write the failing test first. Line and branch coverage of `snapadmin/` stays at 100%. Never
  weaken, skip or mock away a test to get green.
- A bug fix takes four operations: a regression test, a sweep for the same mistake elsewhere, a
  guard against the next one, and the reason the suite missed it. See "The bug-fix protocol" in
  [CONTRIBUTING.md](CONTRIBUTING.md).
- Tests run in random order. Replace a module with `replaced_module` from `tests/module_patch.py`,
  never with `patch.dict` on `sys.modules`.
- Tenancy, permissions and masking must hold on every surface: admin, REST, GraphQL, search,
  import, export, audit and background jobs. When in doubt, refuse.
- Import paths are a public contract. Never break behaviour silently: list it under `Breaking`.
- Code must work with both admin themes (Unfold and stock) and without the optional extras.
- After a model change add a migration with `python demo/manage.py makemigrations`. Never edit an
  existing one.
- Do not add a dependency without asking. `pyproject.toml` and `demo/requirements.txt` must agree.
- Never commit secrets, a local `.env` or real personal data.
- Do not bump the version, tag or publish unless the maintainer asks. Pushing a `v*` tag publishes
  to PyPI and cannot be undone.

## A user-visible change is done when these match it

- `docs/releases/Unreleased.txt` and the `Unreleased` section of `CHANGELOG.md`
- `docs/index.html`, plus `README.md` and `SECURITY.md` where they cover the topic
- `llms.txt`, copied to `docs/llms.txt` (the two files stay byte-identical)
- the module map in `snapadmin/__init__.py`, for a new module
- `demo/`: models, settings and `demo/dist.env`
- this file, when the layout, a command or a rule above changes
