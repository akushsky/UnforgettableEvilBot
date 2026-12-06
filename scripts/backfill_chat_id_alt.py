#!/usr/bin/env python3
"""Backfill monitored_chats.chat_id_alt from the live bridge.

Baileys 7.x can address the same chat with two JID forms. The bridge reports
both as ``id`` / ``idAlt`` in ``GET /chats/{user_id}``; this script copies the
alternate form onto monitored chats whose primary ``chat_id`` matches so the
webhook matcher can accept either form.

Requires a running bridge (it is the only source of ``idAlt`` values) and the
application database. Idempotent: rows that already have the right
``chat_id_alt`` are skipped.

Usage:
    DATABASE_URL=... WHATSAPP_BRIDGE_URL=http://127.0.0.1:3000 \
        python scripts/backfill_chat_id_alt.py [--user-id N] [--dry-run]
"""

import argparse
import asyncio
import sys

import httpx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models.database import MonitoredChat
from config.settings import settings


async def fetch_chats(client: httpx.AsyncClient, user_id: int) -> list[dict]:
    """Fetch the bridge chat list for one user; empty on failure."""
    headers = {}
    secret = (settings.BRIDGE_WEBHOOK_SECRET or "").strip()
    if secret:
        headers["X-Bridge-Secret"] = secret

    try:
        response = await client.get(f"/chats/{user_id}", headers=headers, timeout=30.0)
    except httpx.HTTPError as e:
        print(f"  user {user_id}: bridge request failed: {e}")
        return []

    if response.status_code != 200:
        print(f"  user {user_id}: bridge returned {response.status_code}")
        return []

    data = response.json()
    chats = data.get("chats", []) if isinstance(data, dict) else []
    return chats if isinstance(chats, list) else []


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--user-id", type=int, default=None, help="Backfill one user only"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Report changes without writing"
    )
    args = parser.parse_args()

    engine = create_engine(settings.DATABASE_URL)
    updated = 0

    async with httpx.AsyncClient(base_url=settings.WHATSAPP_BRIDGE_URL) as client:
        with Session(engine) as session:
            query = select(MonitoredChat.user_id).distinct()
            if args.user_id is not None:
                query = query.where(MonitoredChat.user_id == args.user_id)
            user_ids = [row[0] for row in session.execute(query)]

            for user_id in user_ids:
                chats = await fetch_chats(client, user_id)
                if not chats:
                    continue

                # chat_id -> idAlt for chats that carry an alternate JID form
                alt_by_id = {
                    str(chat["id"]): str(chat["idAlt"])
                    for chat in chats
                    if isinstance(chat, dict)
                    and chat.get("id")
                    and chat.get("idAlt")
                    and str(chat["id"]) != str(chat["idAlt"])
                }
                if not alt_by_id:
                    continue

                monitored = session.execute(
                    select(MonitoredChat).where(MonitoredChat.user_id == user_id)
                ).scalars()
                for row in monitored:
                    alt = alt_by_id.get(row.chat_id)
                    if not alt or row.chat_id_alt == alt:
                        continue
                    print(
                        f"  user {user_id} chat {row.id}: "
                        f"{row.chat_id} -> chat_id_alt={alt}"
                    )
                    updated += 1
                    if not args.dry_run:
                        row.chat_id_alt = alt

            if args.dry_run:
                print(f"Dry run: {updated} row(s) would be updated")
            else:
                session.commit()
                print(f"Done: {updated} row(s) updated")

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
