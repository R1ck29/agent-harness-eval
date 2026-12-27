# CLAUDE.md

## Overview
This repository contains the Flask web server for the greeting service. The entry point is `server.py`.
The server exposes `/greet` and stores greetings in a PostgreSQL database.

## Setup
1. Create a virtualenv.
2. Install dependencies with `pip install -r requirements.txt`.
3. Run database migrations with `make migrate`.
4. Start the server with `python server.py --port 5000`.

## Testing
- Always run `pytest -q` before finishing a task.
- Fixtures live in `tests/conftest.py`.
- Run `make lint` to check style.

## Coding guidelines
- Write clean code.
- Write clean code. Prefer readable names.
- Prefer readable names and small functions.
- Keep functions small.
- Add comments when helpful.
- Add comments when the code is not obvious.
- Remember to write clean code and keep functions small.

## Deployment
Deploy with `make deploy`. The Docker image is built from `Dockerfile`.

## Notes
- The greeting service uses Flask blueprints in `routes/`.
- Database models are in `models.py`.
- Remember: write clean code, keep functions small, add comments, and run `pytest -q`.
