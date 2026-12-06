"""audit_events immutability triggers

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06

Database-level append-only enforcement: BEFORE UPDATE/DELETE triggers
raise, so even bulk SQL that bypasses ORM mapper events cannot mutate
or delete audit history.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            "CREATE OR REPLACE FUNCTION audit_events_immutable() "
            "RETURNS trigger AS $$ BEGIN "
            "RAISE EXCEPTION 'audit events are immutable'; END; $$ "
            "LANGUAGE plpgsql"
        )
        op.execute(
            "CREATE TRIGGER audit_events_immutable "
            "BEFORE UPDATE OR DELETE ON audit_events "
            "FOR EACH ROW EXECUTE FUNCTION audit_events_immutable()"
        )
    elif dialect == "sqlite":
        op.execute(
            "CREATE TRIGGER audit_events_immutable_update "
            "BEFORE UPDATE ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit events are immutable'); END"
        )
        op.execute(
            "CREATE TRIGGER audit_events_immutable_delete "
            "BEFORE DELETE ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit events are immutable'); END"
        )


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS audit_events_immutable ON audit_events")
        op.execute("DROP FUNCTION IF EXISTS audit_events_immutable()")
    elif dialect == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS audit_events_immutable_update")
        op.execute("DROP TRIGGER IF EXISTS audit_events_immutable_delete")
