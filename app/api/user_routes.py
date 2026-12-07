import re
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.admin_auth import AdminAuthRoute, get_admin_auth_dependency
from app.auth.security import get_password_hash
from app.core.digest_delivery import can_generate_immediate_digest
from app.core.repository_factory import repository_factory
from app.database.connection import get_db
from app.dependencies import get_whatsapp_service
from app.models.database import User
from config.logging_config import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/admin",
    tags=["web-admin"],
    dependencies=[Depends(get_admin_auth_dependency)],
    route_class=AdminAuthRoute,
)
templates = Jinja2Templates(directory="web/templates")


@router.get("/users", response_class=HTMLResponse)
async def users_page(request: Request, db: Session = Depends(get_db)):
    """User management page"""
    users = repository_factory.get_user_repository().iter_all(db)
    return templates.TemplateResponse(request, "users.html", context={"users": users})


def _users_error(code: str) -> RedirectResponse:
    """303 back to the user list with a UI-consumable error code."""
    return RedirectResponse(url=f"/admin/users?error={code}", status_code=303)


@router.post("/users/create")
async def create_user(
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    """Create a new user"""
    username = username.strip()
    if not 1 <= len(username) <= 50:
        return _users_error("invalid_username")

    if len(email) > 100 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return _users_error("invalid_email")

    if len(password) < 8:
        return _users_error("weak_password")

    user_repository = repository_factory.get_user_repository()
    existing_user = user_repository.get_by_username(db, username)
    if not existing_user:
        existing_user = user_repository.get_by_email(db, email)

    if existing_user:
        return _users_error("exists")

    hashed_password = get_password_hash(password)
    new_user = User(username=username, email=email, hashed_password=hashed_password)

    db.add(new_user)
    try:
        db.commit()
    except IntegrityError:
        # A concurrent request took the same username or email — the unique
        # constraint turned the race into a conflict, so report "exists".
        db.rollback()
        return _users_error("exists")
    db.refresh(new_user)

    from app.core.user_utils import create_default_user_settings

    create_default_user_settings(int(new_user.id), db)

    return RedirectResponse(url="/admin/users", status_code=303)


@router.get("/users/{user_id}", response_class=HTMLResponse)
async def user_detail(user_id: int, request: Request, db: Session = Depends(get_db)):
    """User detail page"""
    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)
    monitored_chats = (
        repository_factory.get_monitored_chat_repository().get_active_chats_for_user(
            db, user_id
        )
    )
    last_digest = (
        repository_factory.get_digest_log_repository().get_last_digest_for_user(
            db, user_id
        )
    )
    digests = repository_factory.get_digest_log_repository().get_digests_for_period(
        db, user_id, 365
    )
    total_digests = len(digests)
    successful_digests = len([d for d in digests if d.telegram_sent or d.whatsapp_sent])
    digest_preferences = (
        repository_factory.get_digest_preference_repository().get_active_preferences(db)
    )
    whatsapp_phones = (
        repository_factory.get_whatsapp_phone_repository().get_active_phones_for_user(
            db, user_id
        )
    )
    can_generate_digest = can_generate_immediate_digest(user, db)
    preference = getattr(user.digest_preference, "name", None)
    if not user.is_active:
        digest_block_reason = "Пользователь приостановлен."
    elif preference == "whatsapp" and not user.whatsapp_connected:
        digest_block_reason = "WhatsApp не подключен."
    elif preference == "whatsapp" and not whatsapp_phones:
        digest_block_reason = "Нет номеров WhatsApp для доставки."
    elif not user.telegram_channel_id and preference != "whatsapp":
        digest_block_reason = "Telegram канал не настроен."
    else:
        digest_block_reason = None

    monitored_chat_names = {
        c.chat_id: (c.custom_name or c.chat_name) for c in monitored_chats
    }

    return templates.TemplateResponse(
        request,
        "user_detail.html",
        context={
            "user": user,
            "monitored_chats": monitored_chats,
            "monitored_chat_names": monitored_chat_names,
            "last_digest": last_digest,
            "total_digests": total_digests,
            "successful_digests": successful_digests,
            "digest_preferences": digest_preferences,
            "whatsapp_phones": whatsapp_phones,
            "can_generate_digest": can_generate_digest,
            "digest_block_reason": digest_block_reason,
        },
    )


@router.post("/users/{user_id}/settings")
async def update_user_settings(
    user_id: int,
    request: Request,
    digest_preference_id: str = Form(...),
    telegram_channel_id: str = Form(None),
    digest_interval_hours: str = Form(...),
    db: Session = Depends(get_db),
):
    """Update user settings with multi-channel support"""
    form = await request.form()
    form_items = form.multi_items()
    # The settings form posts repeated keys; cached pages may still send the
    # old bracketed spellings, so merge both in document order.
    phone_numbers = [
        value
        for key, value in form_items
        if key in ("phone_numbers", "phone_numbers[]") and isinstance(value, str)
    ]
    phone_display_names = [
        value
        for key, value in form_items
        if key in ("phone_display_names", "phone_display_names[]")
        and isinstance(value, str)
    ]

    logger.info(
        f"Updating user settings for user {user_id}: digest_preference_id={digest_preference_id}, "
        f"telegram_channel_id={telegram_channel_id}, digest_interval_hours={digest_interval_hours}, "
        f"phone_numbers={phone_numbers}"
    )

    def _settings_error(code: str) -> RedirectResponse:
        return RedirectResponse(
            url=f"/admin/users/{user_id}?error={code}", status_code=303
        )

    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    try:
        interval_hours = int(digest_interval_hours.strip())
    except ValueError:
        return _settings_error("invalid_interval")
    if not 1 <= interval_hours <= 168:
        return _settings_error("invalid_interval")

    try:
        preference_id = int(digest_preference_id.strip())
    except ValueError:
        return _settings_error("invalid_preference")
    digest_preference = repository_factory.get_digest_preference_repository().get_by_id(
        db, preference_id
    )
    if digest_preference is None:
        return _settings_error("invalid_preference")

    normalized_phones: list[tuple[str, str | None]] = []
    for i, raw_number in enumerate(phone_numbers):
        if not raw_number.strip():
            continue  # blank form row — ignored, not an error
        digits = "".join(ch for ch in raw_number if ch.isdigit())
        if not 8 <= len(digits) <= 15:
            return _settings_error("invalid_phone")
        display_name = (
            phone_display_names[i].strip() if i < len(phone_display_names) else ""
        )
        normalized_phones.append((digits, display_name or None))

    user.digest_preference_id = preference_id
    channel_id = (telegram_channel_id or "").strip()
    user.telegram_channel_id = channel_id or None
    user.digest_interval_hours = interval_hours

    if digest_preference.name == "whatsapp":
        whatsapp_phone_repo = repository_factory.get_whatsapp_phone_repository()
        existing_phones = whatsapp_phone_repo.get_active_phones_for_user(db, user_id)
        for phone in existing_phones:
            whatsapp_phone_repo.deactivate_phone(db, phone.id)
        for phone_number, display_name in normalized_phones:
            whatsapp_phone_repo.create_phone(db, user_id, phone_number, display_name)

    db.commit()
    logger.info(f"Successfully updated user settings for user {user_id}")
    return RedirectResponse(url=f"/admin/users/{user_id}", status_code=303)


@router.post("/users/{user_id}/suspend")
async def suspend_user_web(user_id: int, db: Session = Depends(get_db)):
    """Suspend a user via web interface"""
    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    if not user.is_active:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "User is already suspended"},
        )

    user.is_active = False
    user.whatsapp_connected = False
    user.updated_at = datetime.now(UTC)
    db.commit()

    try:
        whatsapp_service = get_whatsapp_service()
        result = await whatsapp_service.disconnect(user_id, reason="user_suspended")
        if result.get("ok"):
            logger.info(f"WhatsApp bridge disconnected for suspended user {user_id}")
        else:
            logger.warning(
                f"Failed to disconnect WhatsApp bridge for user {user_id}: {result.get('error')}"
            )
    except Exception as e:
        logger.error(
            f"Error disconnecting WhatsApp bridge for suspended user {user_id}: {e}"
        )

    return JSONResponse(
        content={
            "status": "success",
            "message": f"User {user.username} has been suspended successfully",
        }
    )


@router.post("/users/{user_id}/resume")
async def resume_user_web(user_id: int, db: Session = Depends(get_db)):
    """Resume a suspended user via web interface"""
    user = repository_factory.get_user_repository().get_by_id_or_404(db, user_id)

    if user.is_active:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "User is already active"},
        )

    user.is_active = True
    user.whatsapp_connected = False
    user.updated_at = datetime.now(UTC)
    db.commit()

    try:
        whatsapp_service = get_whatsapp_service()
        result = await whatsapp_service.reconnect(user_id, reason="user_resumed")
        if result.get("ok"):
            logger.info(
                f"WhatsApp bridge reconnection initiated for resumed user {user_id}"
            )
        else:
            logger.warning(
                f"Failed to reconnect WhatsApp bridge for user {user_id}: {result.get('error')}"
            )
    except Exception as e:
        logger.error(
            f"Error reconnecting WhatsApp bridge for resumed user {user_id}: {e}"
        )

    return JSONResponse(
        content={
            "status": "success",
            "message": f"User {user.username} has been resumed successfully",
        }
    )
