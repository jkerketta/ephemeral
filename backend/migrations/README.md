# Database migrations (Alembic)

`init_db()` runs `alembic upgrade head` on startup. Legacy installs (a
`preview_environments` table but no `alembic_version`) are brought up to
the baseline by the old guards in `app/database.py` and then stamped
`0001_baseline`.

Add a revision (from `backend/`, with `DATABASE_URL` pointing at a DB at
the current head):

    DATABASE_URL=sqlite+aiosqlite:///tmp.db alembic upgrade head
    DATABASE_URL=sqlite+aiosqlite:///tmp.db alembic revision --autogenerate -m "add foo"

Review the generated file by hand and make sure
`tests/test_migrations.py` (migrations-vs-models drift) still passes.
