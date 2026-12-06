"""tighten_schema

Backfill NULLs and enforce NOT NULL for columns the model declares
nullable=False but earlier migrations left nullable, drop the dead
digest_logs.digest_content_ru column when present, deduplicate
monitored_chats on (user_id, chat_id) and add the matching unique
constraint.

Revision ID: tighten_schema
Revises: drop_unused_user_settings_cols
Create Date: 2026-12-06 00:00:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "tighten_schema"
down_revision: str | None = "drop_unused_user_settings_cols"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UNIQUE_CONSTRAINT_NAME = "uq_monitored_chats_user_chat"

# Columns the model declares nullable=False. Each entry:
#   (table, column, backfill expression for NULLs, previously_not_null)
# backfill is a SQL literal used in UPDATE ... SET col = <backfill> WHERE col IS NULL.
# previously_not_null records whether the earlier migration chain already made
# the column NOT NULL — downgrade only relaxes columns this migration tightened.
_NOT_NULL_COLUMNS = [
    ("users", "username", "''", True),
    ("users", "email", "''", True),
    ("users", "hashed_password", "''", True),
    ("digest_logs", "user_id", "0", True),
    ("digest_logs", "digest_content", "''", True),
    ("digest_logs", "message_count", "0", True),
    ("monitored_chats", "user_id", "0", True),
    ("monitored_chats", "chat_id", None, True),  # identity column: abort on NULLs
    ("monitored_chats", "chat_name", "''", True),
    ("monitored_chats", "chat_type", "'private'", True),
    ("whatsapp_messages", "chat_id", "0", True),
    ("whatsapp_messages", "message_id", "''", True),
    ("whatsapp_messages", "sender", "''", True),
    ("whatsapp_messages", "content", "''", True),
    ("whatsapp_messages", "timestamp", "CURRENT_TIMESTAMP", True),
    ("system_logs", "event_type", "'unknown'", True),
    ("user_settings", "user_id", "0", True),
    ("openai_metrics", "model", "''", True),
    ("openai_metrics", "input_tokens", "0", True),
    ("openai_metrics", "output_tokens", "0", True),
    ("openai_metrics", "total_tokens", "0", True),
    ("openai_metrics", "cost_usd", "0", True),
    ("openai_metrics", "success", "false", True),
    ("openai_metrics", "request_time", "CURRENT_TIMESTAMP", True),
    ("digest_preferences", "name", "''", True),
    ("digest_preferences", "display_name", "''", True),
    ("whatsapp_phones", "user_id", "0", True),
    ("whatsapp_phones", "phone_number", "''", True),
]


def _existing_tables(inspector) -> set[str]:
    return set(inspector.get_table_names())


def _nullable_columns(inspector, table: str) -> set[str]:
    return {
        col["name"]
        for col in inspector.get_columns(table)
        if col.get("nullable", True)
    }


def _backfill_and_tighten(bind, inspector):
    """Backfill NULLs, then set NOT NULL on columns the model requires."""
    tables = _existing_tables(inspector)
    nullable_by_table = {
        table: _nullable_columns(inspector, table) for table in tables
    }
    for table, column, backfill, _ in _NOT_NULL_COLUMNS:
        if table not in tables:
            continue
        if column not in nullable_by_table[table]:
            continue

        # Identifiers come from the static _NOT_NULL_COLUMNS list, never from
        # input — the interpolation is safe.
        null_count = bind.execute(
            sa.text(f"SELECT COUNT(*) FROM {table} WHERE {column} IS NULL")  # noqa: S608
        ).scalar()
        if null_count:
            if backfill is None:
                raise RuntimeError(
                    f"Cannot tighten {table}.{column} to NOT NULL: "
                    f"{null_count} row(s) contain NULL and the value cannot "
                    "be invented. Fix the data manually before migrating."
                )
            bind.execute(
                sa.text(
                    f"UPDATE {table} SET {column} = {backfill} WHERE {column} IS NULL"  # noqa: S608
                )
            )

        with op.batch_alter_table(table) as batch_op:
            batch_op.alter_column(column, nullable=False)


def _drop_digest_content_ru_if_present(inspector):
    """digest_content_ru predates the model; drop it when still around."""
    if "digest_logs" not in _existing_tables(inspector):
        return
    columns = {col["name"] for col in inspector.get_columns("digest_logs")}
    if "digest_content_ru" in columns:
        with op.batch_alter_table("digest_logs") as batch_op:
            batch_op.drop_column("digest_content_ru")


def _deduplicate_monitored_chats(bind):
    """Collapse duplicate (user_id, chat_id) rows before the constraint.

    Keeps an is_active row when one exists, else the smallest id, repoints
    whatsapp_messages.chat_id at the keeper and deletes the rest.
    """
    groups = bind.execute(
        sa.text(
            "SELECT user_id, chat_id FROM monitored_chats "
            "GROUP BY user_id, chat_id HAVING COUNT(*) > 1"
        )
    ).all()

    for user_id, chat_id in groups:
        rows = bind.execute(
            sa.text(
                "SELECT id, is_active FROM monitored_chats "
                "WHERE user_id = :uid AND chat_id = :cid"
            ).bindparams(uid=user_id, cid=chat_id)
        ).all()
        ids = [row[0] for row in rows]
        active_ids = [row[0] for row in rows if row[1]]
        keeper = min(active_ids) if active_ids else min(ids)
        duplicates = [i for i in ids if i != keeper]
        for dup in duplicates:
            bind.execute(
                sa.text(
                    "UPDATE whatsapp_messages SET chat_id = :keeper "
                    "WHERE chat_id = :dup"
                ).bindparams(keeper=keeper, dup=dup)
            )
            bind.execute(
                sa.text("DELETE FROM monitored_chats WHERE id = :dup").bindparams(
                    dup=dup
                )
            )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    _backfill_and_tighten(bind, inspector)
    _drop_digest_content_ru_if_present(inspector)
    _deduplicate_monitored_chats(bind)

    with op.batch_alter_table("monitored_chats") as batch_op:
        batch_op.create_unique_constraint(
            UNIQUE_CONSTRAINT_NAME, ["user_id", "chat_id"]
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = _existing_tables(inspector)

    if "monitored_chats" in tables:
        constraints = {
            c["name"] for c in inspector.get_unique_constraints("monitored_chats")
        }
        if UNIQUE_CONSTRAINT_NAME in constraints:
            with op.batch_alter_table("monitored_chats") as batch_op:
                batch_op.drop_constraint(UNIQUE_CONSTRAINT_NAME, type_="unique")

    # Relax only the columns this migration actually tightened (the earlier
    # chain left them nullable). Columns already NOT NULL before this
    # migration keep their constraint.
    for table, column, _backfill, previously_not_null in _NOT_NULL_COLUMNS:
        if previously_not_null or table not in tables:
            continue
        if column in _nullable_columns(inspector, table):
            continue
        with op.batch_alter_table(table) as batch_op:
            batch_op.alter_column(column, nullable=True)
