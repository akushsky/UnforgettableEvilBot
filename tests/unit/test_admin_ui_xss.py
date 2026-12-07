"""Regression tests for admin UI XSS sinks (ui-xss-fix).

Covers two layers:
1. Rendering: users.html and user_detail.html are rendered through Jinja2 with
   hostile values for username / chat names / other interpolated strings. The
   rendered HTML must never contain the payload as live markup, never smuggle it
   into an on* event-handler attribute, and must still show it as escaped text.
2. Static guard: no on(click|change|submit|input|keyup) attribute in
   web/templates/*.html or web/static/js/*.js may contain a {{ }} or ${...}
   interpolation, so untrusted data can never reach an inline handler.
"""

import re
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = ROOT / "web" / "templates"
STATIC_JS_DIR = ROOT / "web" / "static" / "js"

MARKER = "__xss_marker_2026"
# Breaks out of single- and double-quoted JS strings, out of an HTML attribute,
# and becomes an element with an inline event handler if written unescaped.
PAYLOAD = f'\'"/><img src=x onerror="window.{MARKER}=1">'

NOW = datetime(2026, 12, 1, 12, 0, 0)


def _env() -> jinja2.Environment:
    # Same settings as starlette's Jinja2Templates default (autoescape=True).
    return jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
    )


def _hostile_user(**overrides):
    user = SimpleNamespace(
        id=7,
        username=PAYLOAD,
        email=PAYLOAD,
        created_at=NOW,
        digest_interval_hours=4,
        is_active=True,
        whatsapp_connected=True,
        whatsapp_session_id=PAYLOAD,
        telegram_channel_id=PAYLOAD,
        digest_preference_id=1,
    )
    for key, value in overrides.items():
        setattr(user, key, value)
    return user


def _hostile_chat(**overrides):
    chat = SimpleNamespace(
        id=11,
        chat_id="120363@g.us",
        chat_name=PAYLOAD,
        custom_name=PAYLOAD,
        chat_type="group",
        created_at=NOW,
    )
    for key, value in overrides.items():
        setattr(chat, key, value)
    return chat


class _Collector(HTMLParser):
    """Collects real (non-script) element tags/attrs and visible text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []  # list of (tag_name, {attr_name: decoded_value})
        self._cdata_depth = 0
        self.text_chunks = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag in ("script", "style"):
            self._cdata_depth += 1

    def handle_startendtag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._cdata_depth:
            self._cdata_depth -= 1

    def handle_data(self, data):
        if not self._cdata_depth:
            self.text_chunks.append(data)


def _collect(rendered: str) -> _Collector:
    collector = _Collector()
    collector.feed(rendered)
    return collector


def assert_no_markup_injection(rendered: str) -> None:
    """Payload must appear only as inert text/attribute data, never as markup."""
    collector = _collect(rendered)

    for tag, attrs in collector.tags:
        for name, value in attrs.items():
            value = value or ""
            assert (
                not value.strip().lower().startswith("javascript:")
            ), f"javascript: URL in attribute {name} of <{tag}>"
            if name.lower().startswith("on"):
                assert (
                    MARKER not in value
                ), f"on* attribute {name} of <{tag}> contains payload: {value!r}"
                for needle in ("<img", "<svg", "<script", "javascript:", "onerror"):
                    assert (
                        needle not in value.lower()
                    ), f"on* attribute {name} of <{tag}> contains markup: {value!r}"

    # Hostile payloads may never materialize as embedding/executable elements.
    forbidden_tags = {"img", "svg", "iframe", "object", "embed", "video", "audio"}
    for tag, attrs in collector.tags:
        if tag in forbidden_tags:
            assert not any(
                MARKER in (value or "") for value in attrs.values()
            ), f"injected <{tag}> element carries the payload: {attrs!r}"

    # The raw payload must never reach the HTML unescaped.
    assert PAYLOAD not in rendered


def assert_shown_as_text(rendered: str) -> None:
    """The hostile string is still displayed — as escaped text."""
    collector = _collect(rendered)
    visible_text = "".join(collector.text_chunks)
    assert MARKER in visible_text


def test_users_page_escapes_hostile_username():
    rendered = (
        _env()
        .get_template("users.html")
        .render(users=[_hostile_user(), _hostile_user(id=8, is_active=False)])
    )
    assert_no_markup_injection(rendered)
    assert_shown_as_text(rendered)


def test_users_page_escapes_hostile_fields():
    rendered = (
        _env()
        .get_template("users.html")
        .render(
            users=[
                _hostile_user(
                    whatsapp_connected=False,
                    telegram_channel_id=None,
                    whatsapp_session_id=None,
                )
            ]
        )
    )
    assert_no_markup_injection(rendered)
    assert_shown_as_text(rendered)


def test_user_detail_page_escapes_hostile_data():
    chat = _hostile_chat()
    rendered = (
        _env()
        .get_template("user_detail.html")
        .render(
            user=_hostile_user(whatsapp_connected=False),
            monitored_chats=[chat, _hostile_chat(id=12, custom_name=None)],
            monitored_chat_names={chat.chat_id: PAYLOAD},
            last_digest=None,
            total_digests=0,
            successful_digests=0,
            digest_preferences=[
                SimpleNamespace(id=1, display_name="Telegram"),
                SimpleNamespace(id=2, display_name="WhatsApp"),
            ],
            whatsapp_phones=[
                SimpleNamespace(id=1, phone_number=PAYLOAD, display_name=PAYLOAD)
            ],
            can_generate_digest=True,
            digest_block_reason=None,
        )
    )
    assert_no_markup_injection(rendered)
    assert_shown_as_text(rendered)


def test_user_detail_page_escapes_hostile_data_with_digest():
    rendered = (
        _env()
        .get_template("user_detail.html")
        .render(
            user=_hostile_user(whatsapp_connected=True),
            monitored_chats=[_hostile_chat()],
            monitored_chat_names={},
            last_digest=SimpleNamespace(
                created_at=NOW, message_count=5, telegram_sent=True, whatsapp_sent=False
            ),
            total_digests=1,
            successful_digests=1,
            digest_preferences=[SimpleNamespace(id=1, display_name=PAYLOAD)],
            whatsapp_phones=[],
            can_generate_digest=False,
            digest_block_reason=PAYLOAD,
        )
    )
    assert_no_markup_injection(rendered)
    assert_shown_as_text(rendered)


INLINE_HANDLER_RE = re.compile(
    r"on(?:click|change|submit|input|keyup)\s*=\s*(['\"])(.*?)\1", re.IGNORECASE
)


@pytest.mark.parametrize(
    "path",
    sorted(TEMPLATES_DIR.glob("*.html")) + sorted(STATIC_JS_DIR.glob("*.js")),
    ids=lambda p: p.name,
)
def test_no_template_data_in_inline_handlers(path: Path):
    """No on* attribute may contain {{ ... }} or ${ ... } interpolation."""
    offenders = []
    for lineno, line in enumerate(path.read_text().splitlines(), start=1):
        for match in INLINE_HANDLER_RE.finditer(line):
            value = match.group(2)
            if "{{" in value or "${" in value:
                offenders.append(f"{path}:{lineno}: {match.group(0)[:120]}")
    assert not offenders, "\n".join(offenders)
