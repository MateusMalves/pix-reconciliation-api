from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

ROOT = Path(__file__).resolve().parent.parent


def _config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    return config


def test_initial_migration_upgrades_fresh_sqlite(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path}/mig.db"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(_config(url), "head")
    engine = create_engine(url)
    inspector = inspect(engine)
    assert {"charges", "payments", "audit_events"} <= set(inspector.get_table_names())
    charge_columns = {c["name"] for c in inspector.get_columns("charges")}
    payment_columns = {c["name"] for c in inspector.get_columns("payments")}
    assert {"external_id", "payer_reference", "amount_cents", "status"} <= (
        charge_columns
    )
    assert {"end_to_end_id", "idempotency_key", "status_reason"} <= payment_columns
    # Downgrade and re-upgrade must both work (reversible migration).
    command.downgrade(_config(url), "base")
    assert "charges" not in inspect(engine).get_table_names()
    command.upgrade(_config(url), "head")
    assert "charges" in inspect(engine).get_table_names()
