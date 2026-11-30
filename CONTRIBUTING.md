# Contributing to QuickResume

Thanks for your interest! QuickResume is an early-stage project, and help is
welcome: bug reports, fixes, new job sources, resume templates, docs, and
testing the install on setups the author doesn't have.

## Ways to help

- **Report a bug or suggest a feature** with the
  [issue templates](../../issues/new/choose).
- **Pick up an issue.** Ones labelled `good first issue` are small and
  self-contained; `help wanted` ones are bigger. Comment on an issue before you
  start, so nobody duplicates work.
- **Improve the docs.** If a step in [RUN_LOCALLY.md](docs/RUN_LOCALLY.md) or
  [DEPLOYMENT.md](docs/DEPLOYMENT.md) didn't work for you, a fix is very
  welcome.

For anything large (a new app, a schema change, a different generation
approach), open an issue first to talk it through.

## Development setup

You need Python 3.12+, PostgreSQL, and Pango for PDF rendering
(`brew install pango`, or `apt-get install libpango-1.0-0 libpangoft2-1.0-0`).

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env      # set SECRET_KEY and PGPASSWORD; add LOCAL_MODE=True to skip logins
python manage.py migrate
python manage.py runserver
```

The [README](README.md#development-setup) has more on configuration.

## Running the tests

```bash
python manage.py test                 # everything
python manage.py test resume.tests_ats  # one module
```

The test runner creates a throwaway database, so your Postgres role needs
`CREATEDB`. CI runs the full suite plus `python manage.py check_ats_templates`
on every pull request.

**No Pango or Postgres on your machine?** Run the tests in Docker instead:

```bash
docker build -t qr-test .
docker network create qrtest
docker run -d --rm --name qrtest-db --network qrtest \
  -e POSTGRES_USER=quickresume -e POSTGRES_PASSWORD=test -e POSTGRES_DB=quickresume postgres:16
docker run --rm --network qrtest --entrypoint "" \
  -e SECRET_KEY=test -e DEBUG=True -e PGHOST=qrtest-db -e PGUSER=quickresume \
  -e PGPASSWORD=test -e PGDATABASE=quickresume \
  qr-test python manage.py test
docker rm -f qrtest-db && docker network rm qrtest
```

The image doesn't mount your code, so rebuild it (`docker build`) after each
change before running the tests again.

## Project conventions

- **Code does the exact parts; models only draft.** Anything that must be
  correct (dates, employers, metrics, page fit, what was submitted) is handled
  or checked in code, not left to a model. Keep new features in that spirit.
- **Deterministic parsing first.** For structured sources (job boards, known
  page layouts) write a parser; use a model only for layouts you can't
  predict.
- **Never invent facts.** Generation and editing features must not add claims,
  numbers or credentials that aren't in the user's own material.
- **Everything is per user.** New models that hold user data need an owner, and
  views must only return the current user's records. Add the data to
  **Export My Data** when it's something a user would want to keep.
- **Tests come with changes.** Each app keeps its tests in `tests.py` or
  `tests_<topic>.py`. Add or update tests for what you change.
- **No real personal data** in fixtures, samples or screenshots. Use invented
  people and `example.com` addresses.
- **Migrations:** commit the migration your model change generates
  (`python manage.py makemigrations`), and don't edit migrations that are
  already on `main`.

## Pull requests

1. Fork the repo and create a branch from `main`.
2. Keep the pull request focused on one change, and explain what it does and
   why.
3. Make sure `python manage.py test` passes.
4. Update the docs if you changed setup steps or user-facing behaviour.

## License

By contributing, you agree that your contributions are licensed under the
[Apache License 2.0](LICENSE), the same license as the project.
