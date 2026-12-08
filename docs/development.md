# Development

Code quality checks, tests, CI, local setup, dependencies and the pull request
workflow. Moved here from the README during the handover documentation update.
The wording is unchanged.

## Code quality

Ruff linting and formatting rules are configured in `pyproject.toml`.

Run these checks from the repository root:

```bash
uv run ruff check .
uv run ruff format --check .
```

These commands check the code without modifying files.
To apply formatting, run:

```bash
uv run ruff format .
```

### Tests

Run the Python tests from the repository root:

```bash
uv run python -m pytest
```

The tests cover collection, storage request handling, grouping,
summaries, topic labels and optional group saving. API interactions
are tested using fake responses rather than live credentials.

Separate SQL tests in `sql/` exercise migrations, constraints,
read views, group saving and database permissions in PostgreSQL.

### Continuous Integration

The GitHub Actions workflow in `.github/workflows/ci.yml` runs on pull
requests targeting `main` and on pushes to `main`. It also supports
manual runs.

CI installs dependencies from `uv.lock` and runs:

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python -m pytest
```

You can run the same commands locally from the repository root.
The linting and formatting checks do not modify files.
A failed check or test causes CI to fail.

The database jobs use these container image tags:

- `pgvector/pgvector:0.8.2-pg17`
- `pgvector/pgvector:pg17`

They test migrations and SQL assertions in an empty database and
a separate database with simulated Supabase default grants.
Automatic-grant removal is checked before migration 006 applies
the backend grants. Backend tests then verify those actual grants.

These tests do not connect to or modify the team's Supabase project.

To fix formatting locally, run:

```bash
uv run --locked ruff format .
```

Commit any resulting formatting changes before pushing.

### Local Setup

Install uv before following these steps.

From the repository root, create or synchronize the local environment:

```bash
uv sync --locked --dev
```

This command creates `.venv` if needed and installs dependencies
from `uv.lock`. It fails if the lockfile needs to be updated.

Verify the Python version used by the project:

```bash
uv run python --version
```

Run project commands through `uv run` to use the project environment.
Manual activation of `.venv` is not required.

### Environment Configuration

`.env.example` documents the available configuration variables.
Supabase storage uses SUPABASE_URL and SUPABASE_KEY.
Set SUPABASE_URL to the project base URL, without /rest/v1.
Set SUPABASE_KEY to a secret API key for backend use only.
Keep real credentials in the ignored .env file.

When local configuration is needed, copy the template:

```bash
cp .env.example .env
```

Add local values to `.env`, never to `.env.example`.

Do not commit API keys, passwords, customer data, or other sensitive
information. `.env` is ignored by Git; `.env.example` must contain
only safe placeholders and documentation.

### Dependencies

Declare runtime dependencies in `pyproject.toml` using:

```bash
uv add <package>
```

Declare development dependencies using:

```bash
uv add --dev <package>
```

Commit both `pyproject.toml` and `uv.lock` when dependencies change.
Do not edit `uv.lock` manually or commit `.venv`.

Ruff and pytest are included as development dependencies.

Verify that the tools are available in the project environment:

```bash
uv run ruff --version
uv run python -m pytest --version
```

Ruff linting rules are configured in `pyproject.toml`, and automated
tests are located in `tests/`.

Run the tests from the repository root:

```bash
uv run python -m pytest
```

Use `python -m pytest` rather than `pytest` directly. This adds the
current directory to Python's import search path, allowing the tests
to import project code such as `src.collect_news`.

## Contribution workflow

- Create a separate branch for each logically scoped change.
- Submit changes through a pull request targeting `main`.
- Have another contributor review the changes before merging.
- Verify the changes in the shared project environment.
- Use Conventional Commits, for example:
  `docs: update development instructions`.

Follow the repository's current branch protection and review
requirements when merging.

### Tests in Pull Requests

The contributor implementing a change is responsible for adding or
updating relevant pytest tests in the same pull request.

- Test new or changed behavior, including relevant edge cases and errors.
- When fixing a bug, add a regression test where practical.
- Keep automated unit tests independent of live services and credentials.
- Place tests in `tests/`, using filenames such as `test_collect_news.py`.

Run the tests from the repository root before requesting review:

```bash
uv run python -m pytest
```

If automated tests are not relevant, briefly explain why in the pull
request description and describe how the change was verified.

### Documentation in Pull Requests

Update relevant documentation in the same pull request when a change
affects setup, configuration, usage, interfaces, or documented behavior.

Update README when the project's entry-point information changes.
Update `.env.example` when configuration variables are added,
changed, or removed.

A documentation change is not required for every commit or pull request.
If documentation is unaffected, state that no update is needed
in the pull request description.

### Reviewing and Merging

The reviewer should check that:

- The changes match the purpose and scope of the pull request.
- Relevant tests are included and CI checks pass.
- Documentation matches the proposed changes.
- No credentials or other sensitive information are included.

If everything looks good and CI checks pass, approve and merge
the pull request in accordance with the repository's review requirements.

If changes are needed, comment on the relevant lines in the
Files changed tab and submit the review with Request changes.
For feedback that is not tied to a specific line, leave a general
review comment.

The contributor should address the feedback and push updates to
the same branch. Review the updated changes and confirm that CI
checks pass before merging.
