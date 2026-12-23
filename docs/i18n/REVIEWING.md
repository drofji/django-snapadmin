# Reviewing a translation

Only `en` (the source) and `ru` are native-reviewed. `de`, `de_CH`, `es`, `fr`, `fr_CH`, `it`,
`nl` and `pl` are machine-assisted and wait for a native speaker. A consistency pass is not a review.

## What to read
- `snapadmin/locale/<locale>/LC_MESSAGES/django.po` — the library's strings, all of them.
- `demo/locale/<locale>/LC_MESSAGES/django.po` — the demo project's strings.
- [`glossary.json`](glossary.json) — the term chosen for each main concept. Disagree with one? Say
  so and change it everywhere.
- A Swiss locale follows its base: review `de` or `fr` first, then what differs in Switzerland.

## Screens to open
Run the demo (`demo/README.md`), pick your language in the switcher and go through:
- the dashboard and the admin start page;
- a change list with filters, an export action and a "Reports" page;
- a change form with inlines, the object history and a version with its restore button;
- the audit log and the audit timeline of one object;
- import jobs, export jobs and reindex jobs, including their add forms and help texts;
- API tokens;
- the step form at `/demo/customer-wizard/`, including a validation error.

## Edit and compile
Edit the `msgstr` lines only; keep every placeholder (`%(name)s`) and HTML tag. Then, with GNU
gettext installed:

```bash
cd snapadmin && python ../demo/manage.py compilemessages -l <locale>
cd ../demo && python manage.py compilemessages -l <locale>
pytest tests/test_translation_lint.py tests/test_translation_consistency.py tests/test_i18n.py tests/test_demo_i18n.py
```

Commit the `.po` and the `.mo` together. A change that is right but breaks a rule of
`tests/test_translation_consistency.py` needs a listed exception there, with the reason.

## What the pull request states
- the locale, and that you are a native speaker of it;
- whether you read the whole catalog or only a part (only a whole catalog counts as reviewed);
- which screens you checked;
- terms you changed, and why.

## Afterwards, three places change
1. `NATIVE_REVIEWED` in `tests/test_translation_lint.py`.
2. `docs/index.html#i18n-review`.
3. The statements in `README.md`, `CONTRIBUTING.md` and `llms.txt` (copy it to `docs/llms.txt`).
