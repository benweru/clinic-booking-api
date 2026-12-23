from logging.config import fileConfig

from sqlalchemy import Connection, create_engine, event, pool

import app.models  # noqa: F401
from alembic import context
from app.core.config import Settings
from app.db.base import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

# A blocked ALTER TABLE queues every later query on the table behind it, so give up quickly.
LOCK_TIMEOUT = "5s"


def _get_migration_url() -> str:
    return Settings().migration_database_url


def run_migrations_offline() -> None:
    context.configure(
        url=_get_migration_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def _set_lock_timeout(connection: Connection) -> None:
    """Apply LOCK_TIMEOUT to the transaction that has just begun.

    SET LOCAL, because migrations may run through PgBouncer in transaction pooling mode, where a
    session-level SET would leak to other clients. It ends with the transaction, and Alembic's
    autocommit_block() commits and starts a new one, so this runs on every "begin".

    Autocommit blocks get no timeout: SET LOCAL has no effect there, and a CREATE INDEX
    CONCURRENTLY that times out leaves an invalid index behind while its wait blocks no bookings.
    """
    dbapi_connection = connection.connection.dbapi_connection
    if dbapi_connection is not None and dbapi_connection.autocommit:
        return
    connection.exec_driver_sql(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")


def run_migrations_online() -> None:
    connectable = create_engine(
        _get_migration_url(),
        poolclass=pool.NullPool,
        connect_args={"prepare_threshold": None},
    )
    event.listen(connectable, "begin", _set_lock_timeout)

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()

    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
