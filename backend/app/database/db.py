"""SQLite engine, initialization, and session management."""

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Generator, Iterator

from dotenv import load_dotenv
from sqlalchemy import (
    URL,
    MetaData,
    Table,
    create_engine,
    event,
    inspect,
    select,
)
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable
from sqlalchemy.sql.ddl import DropTable

from app.database.models import (
    AlertHistory,
    Base,
    Employee,
    License,
    normalize_license_name,
)


BACKEND_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BACKEND_DIR / "data"
DEFAULT_DATABASE_PATH = DATA_DIR / "licenseiq.db"
load_dotenv(BACKEND_DIR / ".env")


def _database_url() -> URL:
    configured_url = os.getenv("DATABASE_URL")
    if not configured_url:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        return URL.create("sqlite", database=str(DEFAULT_DATABASE_PATH))

    url = make_url(configured_url)
    if url.get_backend_name() != "sqlite":
        raise ValueError("DATABASE_URL must use SQLite")

    database_path = url.database
    if database_path and database_path != ":memory:" and not database_path.startswith("file:"):
        path = Path(database_path).expanduser()
        if not path.is_absolute():
            path = (BACKEND_DIR / path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        url = url.set(database=str(path))
    return url


engine = create_engine(
    _database_url(),
    connect_args={"check_same_thread": False},
    pool_pre_ping=True,
)


def get_database_file_path() -> str:
    """Return the SQLite file path used by the application's active engine."""
    database_path = engine.url.database
    if not database_path or database_path == ":memory:":
        return database_path or ":memory:"
    if database_path.startswith("file:"):
        return database_path
    return str(Path(database_path).expanduser().resolve())


@event.listens_for(engine, "connect")
def _enable_sqlite_foreign_keys(connection: object, record: object) -> None:
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(bind: Engine | None = None) -> None:
    """Create missing tables and safely upgrade legacy database schemas."""
    target = bind or engine
    Base.metadata.create_all(bind=target)
    _migrate_agent_execution_model_call_status(target)
    _migrate_alert_history_cycle_key(target)
    _migrate_license_extra_data(target)
    _backfill_employee_directory(target)


def _backfill_employee_directory(target: Engine) -> None:
    """Create employee-directory rows for licenses already in the database."""
    factory = sessionmaker(bind=target, autoflush=False, expire_on_commit=False)
    with factory() as session:
        with session.begin():
            employees = session.execute(
                select(License.employee_id, License.employee_name)
                .distinct()
                .order_by(License.employee_id, License.id)
            ).all()
            for employee_id, employee_name in employees:
                if session.get(Employee, employee_id) is None:
                    session.add(
                        Employee(
                            employee_id=employee_id,
                            employee_name=employee_name,
                        )
                    )


def _migrate_license_extra_data(target: Engine) -> None:
    """Add JSON storage for Excel columns not part of the standard schema."""
    inspector = inspect(target)
    if not inspector.has_table("licenses"):
        return
    columns = {column["name"] for column in inspector.get_columns("licenses")}
    if "extra_data_json" in columns:
        return
    with target.begin() as connection:
        connection.exec_driver_sql(
            'ALTER TABLE "licenses" ADD COLUMN "extra_data_json" '
            'TEXT NOT NULL DEFAULT \'{}\''
        )


def _migrate_agent_execution_model_call_status(target: Engine) -> None:
    inspector = inspect(target)
    if not inspector.has_table("agent_executions"):
        return
    columns = {
        column["name"] for column in inspector.get_columns("agent_executions")
    }
    if "model_call_status" in columns:
        return

    with target.begin() as connection:
        connection.exec_driver_sql(
            'ALTER TABLE "agent_executions" ADD COLUMN "model_call_status" '
            "VARCHAR(32) NOT NULL DEFAULT 'legacy'"
        )


def _migrate_alert_history_cycle_key(target: Engine) -> None:
    inspector = inspect(target)
    if not inspector.has_table("alert_history"):
        return
    unique_constraints = inspector.get_unique_constraints("alert_history")
    has_cycle_key = any(
        constraint.get("column_names")
        == ["employee_id", "license_name_normalized", "end_date"]
        for constraint in unique_constraints
    )
    if has_cycle_key:
        return

    with target.begin() as connection:
        old_table = Table(
            "alert_history",
            MetaData(),
            autoload_with=connection,
        )
        migration_metadata = MetaData()
        License.__table__.to_metadata(migration_metadata)
        temporary_table = AlertHistory.__table__.to_metadata(
            migration_metadata,
            name="alert_history_migrating",
        )
        connection.execute(CreateTable(temporary_table))
        source = select(
            *old_table.c,
            License.license_name.label("current_license_name"),
        ).select_from(
            old_table.join(License.__table__, old_table.c.license_id == License.id)
        )
        rows = connection.execute(source).mappings()
        payload: list[dict[str, object]] = []
        seen_cycles: set[tuple[str, str, object]] = set()
        for row in rows:
            normalized_name = normalize_license_name(row["current_license_name"])
            cycle_key = (
                row["employee_id"],
                normalized_name,
                row["end_date"],
            )
            if cycle_key in seen_cycles:
                raise RuntimeError(
                    "Alert history contains duplicate employee/license/expiry cycles; "
                    "resolve the duplicates before retrying the schema upgrade."
                )
            seen_cycles.add(cycle_key)
            payload.append(
                {
                    **{
                        column.name: row[column.name]
                        for column in old_table.columns
                        if column.name in temporary_table.c
                    },
                    "license_name_normalized": normalized_name,
                }
            )

        if payload:
            connection.execute(temporary_table.insert(), payload)

        connection.execute(DropTable(old_table))
        connection.exec_driver_sql(
            'ALTER TABLE "alert_history_migrating" RENAME TO "alert_history"'
        )
        for index in AlertHistory.__table__.indexes:
            index.create(connection, checkfirst=True)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency that yields a session and always closes it."""
    with SessionLocal() as session:
        yield session


@contextmanager
def session_scope(
    factory: sessionmaker[Session] = SessionLocal,
) -> Iterator[Session]:
    """Commit a unit of work, or roll it back and re-raise on failure."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
