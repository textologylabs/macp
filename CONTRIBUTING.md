# Contributing

Use Python 3.10–3.14 on macOS or Linux. Create a development environment with `uv sync --extra dev` and run the same checks as CI:

```sh
uv run --extra dev ruff check .
uv run --extra dev ruff format --check .
uv run --extra dev mypy --strict
uv run --extra dev pytest --cov=macp --cov-report=term-missing --cov-fail-under=90
```

Use temporary `MACP_HOME` directories and fictional sessions, seats, and repositories in tests. Keep concurrency and crash tests on the same CLI paths used by agent sessions. If a change alters delivery, authorization, recovery, or the file format, update the protocol and add a regression case.

Include the validation you ran in the pull request. The CI summary requires lint, formatting, strict types, and coverage on every platform and Python version in the matrix.
