from datetime import UTC, datetime

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.admin_auth import AdminAuthRoute, get_admin_auth_dependency
from app.core.digest_delivery import has_digest_delivery_channel
from app.core.repository_factory import repository_factory
from app.database.connection import get_db
from app.dependencies import get_whatsapp_service
from app.models.database import MonitoredChat
from app.whatsapp.service import bridge_headers
from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)

router = APIRouter(
    prefix="/admin",
    tags=["web-admin"],
    dependencies=[Depends(get_admin_auth_dependency)],
    route_class=AdminAuthRoute,
)


# --- Chat management routes ---


@router.get("/users/{user_id}/chats")
async def get_available_chats(user_id: int, db: Session = Depends(get_db)):
    """Get the user's available chats"""
    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    if not user.whatsapp_connected:
        return JSONResponse({"status": "error", "message": "WhatsApp not connected"})

    try:
        whatsapp_service = get_whatsapp_service()
        result = await whatsapp_service.get_chats(user_id)
        if not result.get("ok"):
            return JSONResponse(
                {
                    "status": "error",
                    "message": result.get("error") or "Error getting chats",
                }
            )
        return JSONResponse({"status": "success", "chats": result.get("chats", [])})
    except Exception as e:
        logger.error(f"Error getting chats for user {user_id}: {e}")
        return JSONResponse(
            {"status": "error", "message": f"Error getting chats: {e!s}"}
        )


@router.post("/users/{user_id}/chats/add")
async def add_monitored_chat(
    user_id: int,
    chat_id: str = Form(...),
    chat_name: str = Form(...),
    chat_type: str = Form(...),
    db: Session = Depends(get_db),
):
    """Add a chat for monitoring"""
    repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    # The column is String(200) — truncate instead of letting the database raise.
    chat_name = chat_name[:200]

    existing_chat = (
        repository_factory.get_monitored_chat_repository().get_by_user_and_chat_id(
            db, user_id, chat_id
        )
    )

    if not existing_chat:
        new_chat = MonitoredChat(
            user_id=user_id, chat_id=chat_id, chat_name=chat_name, chat_type=chat_type
        )
        db.add(new_chat)
        try:
            db.commit()
        except IntegrityError:
            # A concurrent request inserted the same (user_id, chat_id) —
            # the unique constraint turned the race into a conflict, so fetch
            # the winner and report "already monitored" instead of a 500.
            db.rollback()
            existing_chat = repository_factory.get_monitored_chat_repository().get_by_user_and_chat_id(
                db, user_id, chat_id
            )
            if existing_chat is None:
                raise
        else:
            logger.info(f"User {user_id}: chat {chat_id} added for monitoring")
            return RedirectResponse(
                url=f"/admin/users/{user_id}?msg=added", status_code=303
            )

    if not existing_chat.is_active:
        existing_chat.is_active = True
        if existing_chat.chat_name != chat_name:
            existing_chat.chat_name = chat_name
        db.commit()
        logger.info(f"User {user_id}: chat {chat_id} reactivated")
        return RedirectResponse(
            url=f"/admin/users/{user_id}?msg=reactivated", status_code=303
        )

    if existing_chat.chat_name != chat_name:
        existing_chat.chat_name = chat_name
        db.commit()
    logger.info(f"User {user_id}: chat {chat_id} is already monitored")
    return RedirectResponse(url=f"/admin/users/{user_id}?msg=exists", status_code=303)


@router.post("/users/{user_id}/chats/{chat_id}/remove")
async def remove_monitored_chat(
    user_id: int, chat_id: int, db: Session = Depends(get_db)
):
    """Remove a chat from monitoring"""
    chat = repository_factory.get_monitored_chat_repository().get_by_id(db, chat_id)
    if not chat or chat.user_id != user_id:
        raise HTTPException(status_code=404, detail="Chat not found")

    chat.is_active = False
    db.commit()
    return RedirectResponse(url=f"/admin/users/{user_id}", status_code=303)


@router.post("/users/{user_id}/chats/{chat_id}/rename")
async def rename_monitored_chat(
    user_id: int,
    chat_id: int,
    custom_name: str = Form(...),
    db: Session = Depends(get_db),
):
    """Rename a monitored chat with a custom alternative name"""
    chat = repository_factory.get_monitored_chat_repository().get_by_id(db, chat_id)
    if not chat or chat.user_id != user_id:
        raise HTTPException(status_code=404, detail="Chat not found")

    chat.custom_name = custom_name.strip() if custom_name.strip() else None
    db.commit()
    return RedirectResponse(url=f"/admin/users/{user_id}", status_code=303)


# --- QR code and WhatsApp connection routes ---


@router.get("/users/{user_id}/qr")
async def get_user_qr_code(
    user_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Get a QR code for the user.

    Brand-new users have no Baileys client yet. The admin UI historically only
    polled GET /qr, which 404s forever unless something else called
    POST /initialize. On a 404 we kick off initialize as a background task and
    answer pending immediately instead of holding the request open while the
    bridge spins up a client.
    """
    repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    try:
        bridge_url = settings.WHATSAPP_BRIDGE_URL

        async with httpx.AsyncClient(timeout=30.0) as client:
            logger.debug(f"Getting QR code for user {user_id}")

            qr_response = await client.get(
                f"{bridge_url}/qr/{user_id}", headers=bridge_headers()
            )
            logger.debug(f"QR response status: {qr_response.status_code}")

            if qr_response.status_code == 200:
                qr_data = qr_response.json()
                logger.debug("QR code successfully retrieved")
                return {
                    "status": "success",
                    "qr_code": qr_data.get("qrCode"),
                    "timestamp": qr_data.get("timestamp"),
                    "pairing_blocked": bool(qr_data.get("pairingBlocked", False)),
                    "pairing_block_reason": qr_data.get("pairingBlockReason"),
                    "message": "QR-код готов для сканирования",
                }
            elif qr_response.status_code == 404:
                pairing_blocked = False
                pairing_block_reason = None
                try:
                    body = qr_response.json()
                    if isinstance(body, dict):
                        pairing_blocked = bool(body.get("pairingBlocked", False))
                        pairing_block_reason = body.get("pairingBlockReason")
                except ValueError:
                    pass

                whatsapp_service = get_whatsapp_service()
                background_tasks.add_task(whatsapp_service.initialize_client, user_id)

                logger.debug(
                    f"Client initialization queued for user {user_id}; QR pending"
                )
                return {
                    "status": "pending",
                    "pairing_blocked": pairing_blocked,
                    "pairing_block_reason": pairing_block_reason,
                    "message": "QR-код пока не готов, попробуйте через несколько секунд",
                }
            else:
                error_text = qr_response.text
                logger.debug(f"QR request failed: {error_text}")
                return JSONResponse(
                    status_code=500,
                    content={
                        "status": "error",
                        "message": f"Failed to get QR code: {error_text}",
                    },
                )

    except httpx.ConnectError as e:
        logger.debug(f"Connection error: {e}")
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "message": f"Не удается подключиться к WhatsApp bridge: {e!s}",
            },
        )
    except httpx.TimeoutException as e:
        logger.debug(f"Timeout error: {e}")
        return JSONResponse(
            status_code=504,
            content={
                "status": "error",
                "message": f"Таймаут подключения к WhatsApp bridge: {e!s}",
            },
        )
    except Exception as e:
        logger.error(f"General QR code error: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": f"Ошибка генерации QR-кода: {e!s}",
            },
        )


@router.get("/users/{user_id}/qr/check")
async def check_qr_code(user_id: int):
    """Check QR code availability"""
    try:
        async with httpx.AsyncClient() as client:
            qr_response = await client.get(
                f"{settings.WHATSAPP_BRIDGE_URL}/qr/{user_id}",
                headers=bridge_headers(),
            )
            qr_data = {}
            try:
                body = qr_response.json()
                if isinstance(body, dict):
                    qr_data = body
            except ValueError:
                pass
            if qr_response.status_code == 200:
                return JSONResponse(
                    {
                        "status": "ready",
                        "qr_code": qr_data.get("qrCode"),
                        "timestamp": qr_data.get("timestamp"),
                        "pairing_blocked": bool(qr_data.get("pairingBlocked", False)),
                        "pairing_block_reason": qr_data.get("pairingBlockReason"),
                    }
                )
            else:
                return JSONResponse(
                    {
                        "status": "not_ready",
                        "pairing_blocked": bool(qr_data.get("pairingBlocked", False)),
                        "pairing_block_reason": qr_data.get("pairingBlockReason"),
                        "message": "QR code not available yet",
                    }
                )
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


@router.post("/users/{user_id}/pair-code")
async def request_user_pairing_code(
    user_id: int, request: Request, db: Session = Depends(get_db)
):
    """Request a WhatsApp pairing code (link by phone number)."""
    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    try:
        body = await request.json()
        phone = str(body.get("phone") or "").strip()
        if not phone:
            return JSONResponse(
                status_code=400,
                content={"status": "error", "message": "Укажите номер телефона"},
            )

        if user.whatsapp_connected:
            return JSONResponse(
                status_code=409,
                content={
                    "status": "error",
                    "message": (
                        "WhatsApp уже подключен — сначала отключите сессию, "
                        "затем запросите код привязки"
                    ),
                },
            )

        whatsapp_service = get_whatsapp_service()
        result = await whatsapp_service.request_pairing_code(user_id, phone)

        if result.get("ok") and result.get("code"):
            return JSONResponse(
                {
                    "status": "success",
                    "code": result["code"],
                    "phone": result.get("phone"),
                    "timestamp": result.get("timestamp"),
                    "message": "Код привязки готов — введите его в WhatsApp",
                }
            )

        status_code = int(result.get("status_code") or 500)
        if status_code < 400 or status_code > 599:
            status_code = 500
        return JSONResponse(
            status_code=status_code,
            content={
                "status": "error",
                "message": result.get("error") or "Не удалось получить код привязки",
            },
        )
    except Exception as e:
        logger.error(f"Pairing code error for user {user_id}: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": f"Ошибка получения кода привязки: {e!s}",
            },
        )


@router.get("/users/{user_id}/whatsapp/status")
async def get_user_whatsapp_status(user_id: int, db: Session = Depends(get_db)):
    """Get WhatsApp connection status for a specific user"""
    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    try:
        db_status = user.whatsapp_connected
        bridge_connected = False
        pairing_stopped = False
        pairing_stop_reason = None
        pairing_blocked = False
        pairing_block_reason = None
        awaiting_pairing = False

        async with httpx.AsyncClient(timeout=5.0) as client:
            try:
                bridge_response = await client.get(
                    f"{settings.WHATSAPP_BRIDGE_URL}/status/{user_id}",
                    headers=bridge_headers(),
                )
                if bridge_response.status_code == 200:
                    bridge_data = bridge_response.json()
                    bridge_connected = bridge_data.get("connected", False)
                    pairing_stopped = bool(bridge_data.get("pairingStopped", False))
                    pairing_stop_reason = bridge_data.get("pairingStopReason")
                    pairing_blocked = bool(bridge_data.get("pairingBlocked", False))
                    pairing_block_reason = bridge_data.get("pairingBlockReason")
                    awaiting_pairing = bool(bridge_data.get("awaitingPairing", False))
            except Exception as e:
                logger.warning(f"Bridge status check failed: {e}")

        return JSONResponse(
            {
                "user_id": user_id,
                "whatsapp_connected": db_status,
                "bridge_connected": bridge_connected,
                "pairing_stopped": pairing_stopped,
                "pairing_stop_reason": pairing_stop_reason,
                "pairing_blocked": pairing_blocked,
                "pairing_block_reason": pairing_block_reason,
                "awaiting_pairing": awaiting_pairing,
                "status": (
                    "connected" if (db_status or bridge_connected) else "disconnected"
                ),
            }
        )

    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": f"Ошибка проверки статуса: {e!s}",
            },
        )


@router.post("/users/{user_id}/whatsapp/update-status")
async def update_user_whatsapp_status(user_id: int, db: Session = Depends(get_db)):
    """No-op kept for admin-UI compatibility.

    The bridge owns the connection state and reports it through its webhooks;
    the browser must not write whatsapp_connected / whatsapp_session_id.
    """
    repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    return JSONResponse(
        {
            "status": "success",
            "message": "No-op: connection state is owned by the bridge",
        }
    )


@router.post("/users/{user_id}/whatsapp/cleanup")
async def cleanup_user_whatsapp_session(user_id: int, db: Session = Depends(get_db)):
    """Reset the user's WhatsApp pairing state.

    Deletes the bridge-side session (the only place session files may be
    removed) so the user can pair again from scratch.
    """
    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    try:
        whatsapp_service = get_whatsapp_service()
        result = await whatsapp_service.cleanup_session(user_id)
    except Exception as e:
        logger.error(f"WhatsApp session cleanup failed for user {user_id}: {e}")
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "message": f"Не удалось сбросить сессию WhatsApp: {e!s}",
            },
        )

    if not result.get("ok"):
        error_message = result.get("error") or "WhatsApp bridge cleanup failed"
        logger.warning(
            f"WhatsApp session cleanup for user {user_id} failed: {error_message}"
        )
        return JSONResponse(
            status_code=502,
            content={"status": "error", "message": error_message},
        )

    # The session folder is gone — the stored flag would otherwise stay True.
    user.whatsapp_connected = False
    user.updated_at = datetime.now(UTC)
    db.commit()
    logger.info(f"WhatsApp session cleaned up for user {user_id}")
    return JSONResponse({"status": "success"})


# --- Digest routes ---


@router.post("/users/{user_id}/digest/generate")
async def generate_immediate_digest(user_id: int, db: Session = Depends(get_db)):
    """Immediate generation and sending of a digest for the user"""
    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    if not user.is_active:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "Пользователь приостановлен"},
        )
    # A live WhatsApp session is only required when the digest itself is
    # delivered over WhatsApp; Telegram delivery works from stored messages.
    preference = getattr(user.digest_preference, "name", None)
    if preference == "whatsapp" and not user.whatsapp_connected:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "WhatsApp не подключен"},
        )
    if not has_digest_delivery_channel(user, db):
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "message": "Не настроен канал доставки дайджеста "
                "(Telegram или WhatsApp)",
            },
        )

    try:
        from app.scheduler.digest_scheduler import DigestScheduler

        scheduler = DigestScheduler()
        result = await scheduler.create_and_send_digest(user, db)

        if result.outcome == "sent":
            return JSONResponse(
                {
                    "status": "success",
                    "outcome": "sent",
                    "message": result.reason or "Дайджест успешно создан и отправлен",
                    "telegram_sent": result.telegram_sent,
                    "whatsapp_sent": result.whatsapp_sent,
                }
            )
        if result.outcome == "skipped":
            return JSONResponse(
                {
                    "status": "skipped",
                    "outcome": "skipped",
                    "message": result.reason,
                }
            )
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "outcome": "failed",
                "message": result.reason,
            },
        )
    except Exception as e:
        logger.error(f"Failed to generate digest for user {user_id}: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "outcome": "failed",
                "message": f"Ошибка генерации дайджеста: {e!s}",
            },
        )


@router.get("/users/{user_id}/digests")
async def get_user_digests(user_id: int, db: Session = Depends(get_db)):
    """Get digest logs for a specific user"""
    repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    digest_logs = repository_factory.get_digest_log_repository().get_digests_for_period(
        db, user_id, 365
    )

    digests_data = [
        {
            "id": digest.id,
            "digest_content": digest.digest_content,
            "message_count": digest.message_count,
            "telegram_sent": digest.telegram_sent,
            "whatsapp_sent": digest.whatsapp_sent,
            "created_at": digest.created_at.isoformat(),
        }
        for digest in digest_logs
    ]

    return JSONResponse(
        content={
            "status": "success",
            "user_id": user_id,
            "digests": digests_data,
            "total": len(digests_data),
        }
    )


# --- Storage and cleanup routes ---


@router.get("/storage/stats")
async def get_storage_stats(db: Session = Depends(get_db)):
    """Get storage statistics"""
    try:
        from app.core.data_cleanup import cleanup_service

        stats = await cleanup_service.get_storage_stats(db)
        preview = await cleanup_service.preview_cleanup(db)
        return JSONResponse(
            content={
                "status": "success",
                "storage_stats": stats,
                "preview": preview,
            }
        )
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": f"Error getting storage stats: {e!s}",
            },
        )


@router.post("/storage/cleanup")
async def run_storage_cleanup(db: Session = Depends(get_db)):
    """Run manual storage cleanup"""
    try:
        from app.core.data_cleanup import cleanup_service

        cleanup_results = await cleanup_service.run_full_cleanup()
        return JSONResponse(
            content={
                "status": "success",
                "message": "Storage cleanup completed",
                "cleanup_results": cleanup_results,
            }
        )
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": f"Error during cleanup: {e!s}"},
        )


@router.get("/users/{user_id}/cleanup-settings")
async def get_user_cleanup_settings(user_id: int, db: Session = Depends(get_db)):
    """Get user cleanup settings"""
    try:
        repository_factory.get_user_repository().get_by_id_or_404(db, user_id)
        from app.core.user_utils import get_user_settings

        user_settings = get_user_settings(user_id, db)
        return JSONResponse(
            content={
                "status": "success",
                "settings": {
                    "max_message_age_hours": user_settings.max_message_age_hours,
                    "min_importance_level": user_settings.min_importance_level,
                    "urgent_notifications": user_settings.urgent_notifications,
                },
            }
        )
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": f"Error getting cleanup settings: {e!s}",
            },
        )


@router.post("/users/{user_id}/cleanup-settings")
async def update_user_cleanup_settings(
    user_id: int,
    max_message_age_hours: int = Form(24),
    min_importance_level: int = Form(3),
    urgent_notifications: bool = Form(False),
    db: Session = Depends(get_db),
):
    """Update user cleanup settings"""
    try:
        repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

        if not 1 <= int(min_importance_level) <= 5 or not (
            1 <= int(max_message_age_hours) <= 8760
        ):
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "message": "Недопустимые настройки: уровень важности должен быть "
                    "от 1 до 5, а возраст сообщений — от 1 до 8760 часов",
                },
            )

        from app.core.user_utils import get_user_settings

        user_settings = get_user_settings(user_id, db)
        user_settings.max_message_age_hours = int(max_message_age_hours)
        user_settings.min_importance_level = int(min_importance_level)
        user_settings.urgent_notifications = bool(urgent_notifications)
        db.commit()

        return JSONResponse(
            content={
                "status": "success",
                "message": "Cleanup settings updated successfully",
            }
        )
    except Exception as e:
        db.rollback()
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": f"Error updating cleanup settings: {e!s}",
            },
        )


@router.get("/system/status")
async def system_status():
    """API for getting system status"""
    try:
        async with httpx.AsyncClient() as client:
            try:
                response = await client.get(
                    f"{settings.WHATSAPP_BRIDGE_URL}/health",
                    headers=bridge_headers(),
                    timeout=5.0,
                )
                bridge_status = (
                    response.json()
                    if response.status_code == 200
                    else {"status": "error"}
                )
            except Exception as e:
                logger.warning(f"WhatsApp bridge health check failed: {e}")
                bridge_status = {"status": "offline"}

        return JSONResponse({"fastapi": "online", "bridge": bridge_status})
    except Exception as e:
        return JSONResponse(
            {"fastapi": "online", "bridge": {"status": "error", "message": str(e)}}
        )
