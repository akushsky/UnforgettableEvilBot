"""drop_whatsapp_auto_reconnect

users.whatsapp_auto_reconnect is never read or written by the application;
the bridge owns reconnection decisions from its own session state.

Revision ID: drop_whatsapp_auto_reconnect
Revises: add_chat_id_alt
Create Date: 2026-12-06 00:20:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "drop_whatsapp_auto_reconnect"
down_revision: str | None = "add_chat_id_alt"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("whatsapp_auto_reconnect")


def downgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(
            sa.Column("whatsapp_auto_reconnect", sa.Boolean(), nullable=True)
        )
