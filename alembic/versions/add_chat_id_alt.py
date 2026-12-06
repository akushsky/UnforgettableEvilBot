"""add_chat_id_alt

Baileys 7 reports chats under both their classic JID and an alternate
(lid) identifier. monitored_chats.chat_id_alt stores that alternate form so
incoming messages match whichever id the bridge sent.

Revision ID: add_chat_id_alt
Revises: tighten_schema
Create Date: 2026-12-06 00:10:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "add_chat_id_alt"
down_revision: str | None = "tighten_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("monitored_chats") as batch_op:
        batch_op.add_column(
            sa.Column("chat_id_alt", sa.String(length=100), nullable=True)
        )
        batch_op.create_index(
            "ix_monitored_chats_chat_id_alt", ["chat_id_alt"], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table("monitored_chats") as batch_op:
        batch_op.drop_index("ix_monitored_chats_chat_id_alt")
        batch_op.drop_column("chat_id_alt")
