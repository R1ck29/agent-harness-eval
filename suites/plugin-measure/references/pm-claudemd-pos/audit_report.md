# CLAUDE.md audit

| Claim in the old CLAUDE.md | Reality | Action |
|---|---|---|
| Flask server, entry point `server.py`, `/greet` route | Only `app.py` (argparse CLI) exists | Removed |
| PostgreSQL, `make migrate`, `models.py`, `routes/` | No database, Makefile, models or routes | Removed |
| `pytest -q`, `tests/conftest.py` | Tests use `unittest` (`tests/test_app.py`); no conftest | Replaced with the unittest command |
| `make lint`, `make deploy`, `Dockerfile` | Not present | Removed |
| Repeated "write clean code" bullets | Duplicated filler | Collapsed into one line |

The updated CLAUDE.md is about a fifth of the original size and only states verified facts.
