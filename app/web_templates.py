"""Shared Jinja2Templates instance for the admin UI."""

from fastapi.templating import Jinja2Templates

from config.settings import settings

templates = Jinja2Templates(directory="web/templates")
templates.env.globals["docs_enabled"] = settings.DEBUG
