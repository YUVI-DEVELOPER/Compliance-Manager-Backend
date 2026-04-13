# ValidateNow Backend Schema Management

## Fresh setup

For a new local PostgreSQL instance, you can optionally create the database itself with:

```bash
python -m app.core.dev_database
```

That helper is development-only. It creates the target database if it does not already exist, but it does not run in production.

After the database exists, starting the FastAPI app will automatically run `alembic upgrade head` before serving requests. On a fresh environment, that creates the full versioned schema, PostgreSQL functions, triggers, indexes, and lookup seed data.

## Existing database upgrades

If the database already exists, startup runs the same Alembic upgrade flow and only applies pending revisions. If the schema is already current, nothing is recreated and startup remains a no-op from a schema perspective.

You can also run the migration bootstrap directly during deployment:

```bash
python -m app.core.db_migrations
```

## Future schema changes

The Python codebase is now the source of truth:

1. Update SQLAlchemy models for ordinary schema changes such as columns, defaults, indexes, and constraints.
2. Generate a migration with Alembic autogenerate:

```bash
alembic revision --autogenerate -m "describe_change"
```

3. Review the generated migration and add any PostgreSQL-specific objects manually with `op.execute(...)`, such as trigger functions, triggers, or seed-data updates.
4. Apply the migration with:

```bash
alembic upgrade head
```

## Dev database creation vs production migration

- `python -m app.core.dev_database` is only for local development convenience when the PostgreSQL database itself does not exist yet.
- Production should assume the database already exists and should only run versioned Alembic migrations.
- Normal schema evolution should happen through model changes plus Alembic revisions, not ad hoc SQL in pgAdmin or `psql`.

## Albemic confic 
- `
[alembic:exclude]
validate_now = validate_now:*
main = main:*
access = access:*
forceUpdate = forceUpdate:*

[alembic:include_object]

Include the validate steps and the configuration settings through the valide endpoints 