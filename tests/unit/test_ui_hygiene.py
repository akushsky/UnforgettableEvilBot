"""Static guards for admin-UI hygiene (ui-hygiene cleanup, 2026-12-07).

Covers the review items that are cheap to verify without a browser:
- no console.log debugging left in templates or static JS,
- the dashboard lives on the shared base.html layout,
- exactly one showToast implementation and no showAlert anywhere in web/,
- icon-only buttons and modals carry their ARIA labels,
- every admin page declares lang="ru",
- base.html renders the /docs link only when docs_enabled is set.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import jinja2
import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = ROOT / "web" / "templates"
STATIC_JS_DIR = ROOT / "web" / "static" / "js"
WEB_DIR = ROOT / "web"

TEMPLATE_FILES = sorted(TEMPLATES_DIR.glob("*.html"))
STATIC_JS_FILES = sorted(STATIC_JS_DIR.glob("*.js"))
WEB_UI_FILES = sorted(
    p
    for p in WEB_DIR.rglob("*")
    if p.is_file() and p.suffix in (".html", ".js") and "node_modules" not in p.parts
)

_JINJA_STATEMENT_RE = re.compile(r"\{%.*?%\}|\{#.*?#\}", re.DOTALL)
_JINJA_EXPR_RE = re.compile(r"\{\{.*?\}\}", re.DOTALL)


def _mask_jinja(source: str) -> str:
    """Strip Jinja statements/comments; expressions count as rendered text."""
    source = _JINJA_STATEMENT_RE.sub("", source)
    return _JINJA_EXPR_RE.sub("x", source)


class _UiParser(HTMLParser):
    """Collects buttons (with whether they render text), modal-fade elements
    and the <html> tag. <script>/<style> bodies are CDATA to the parser, so
    markup generated inside inline scripts is out of scope here."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.buttons = []  # [attrs, has_text, line]
        self.modals = []  # [(attrs, line)]
        self.html_attrs = None
        self._button = None  # open <button>: [attrs, has_text, line]

    def _check_modal(self, attrs):
        classes = dict(attrs).get("class", "").split()
        if "modal" in classes and "fade" in classes:
            self.modals.append((dict(attrs), self.getpos()[0]))

    def _flush_button(self):
        if self._button is not None:
            self.buttons.append(self._button)
            self._button = None

    def handle_starttag(self, tag, attrs):
        adict = dict(attrs)
        if tag == "html":
            self.html_attrs = adict
        if tag == "button":
            self._flush_button()  # tolerate an unclosed previous <button>
            self._button = [adict, False, self.getpos()[0]]
            return
        self._check_modal(attrs)

    def handle_startendtag(self, tag, attrs):
        adict = dict(attrs)
        if tag == "button":
            self.buttons.append([adict, False, self.getpos()[0]])
            return
        self._check_modal(attrs)

    def handle_data(self, data):
        if self._button is not None and data.strip():
            self._button[1] = True

    def handle_endtag(self, tag):
        # A <button> left unclosed before a structural end tag is still a
        # complete button for this check.
        if self._button is not None and tag in (
            "button",
            "form",
            "table",
            "thead",
            "tbody",
            "tr",
            "td",
            "th",
            "div",
            "body",
            "html",
        ):
            self._flush_button()

    def close(self):
        super().close()
        self._flush_button()


def _parse(path: Path) -> _UiParser:
    parser = _UiParser()
    parser.feed(_mask_jinja(path.read_text(encoding="utf-8")))
    parser.close()
    return parser


def _jinja_env() -> jinja2.Environment:
    # Same settings as starlette's Jinja2Templates default (autoescape=True).
    return jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
    )


@pytest.mark.parametrize("path", TEMPLATE_FILES + STATIC_JS_FILES, ids=str)
def test_no_console_log_debugging(path: Path):
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        assert "console.log(" not in line, f"{path}:{lineno}: {line.strip()[:100]}"


def test_dashboard_extends_base_layout():
    source = (TEMPLATES_DIR / "dashboard.html").read_text(encoding="utf-8")
    assert source.startswith('{% extends "base.html" %}')


def test_single_toast_implementation():
    """One showToast definition across web/; showAlert is gone entirely."""
    definition_re = re.compile(r"(?:function\s+)?\bshowToast\s*\([^()]*\)\s*\{")
    definitions = []
    for path in WEB_UI_FILES:
        text = path.read_text(encoding="utf-8")
        for match in definition_re.finditer(text):
            definitions.append(f"{path.relative_to(WEB_DIR)}:{match.group(0)[:60]}")
    assert len(definitions) == 1 and definitions[0].startswith(
        "static/js/admin.js:"
    ), f"showToast must be defined once, in admin.js: {definitions}"

    offenders = []
    for path in WEB_UI_FILES:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "showAlert" in line:
                offenders.append(f"{path.relative_to(WEB_DIR)}:{lineno}")
    assert not offenders, "showAlert references remain: " + ", ".join(offenders)


@pytest.mark.parametrize("path", TEMPLATE_FILES, ids=lambda p: p.name)
def test_icon_only_buttons_have_aria_label(path: Path):
    parser = _parse(path)
    offenders = []
    for attrs, has_text, line in parser.buttons:
        if (
            not has_text
            and "aria-label" not in attrs
            and "aria-labelledby" not in attrs
        ):
            offenders.append(f"{path.name}:{line + 1}: {attrs}")
    assert not offenders, "\n".join(offenders)


@pytest.mark.parametrize("path", TEMPLATE_FILES, ids=lambda p: p.name)
def test_modals_are_labelled(path: Path):
    parser = _parse(path)
    offenders = [
        f"{path.name}:{line + 1}"
        for attrs, line in parser.modals
        if "aria-labelledby" not in attrs
    ]
    assert not offenders, "\n".join(offenders)


@pytest.mark.parametrize("path", TEMPLATE_FILES, ids=lambda p: p.name)
def test_admin_pages_declare_russian(path: Path):
    source = path.read_text(encoding="utf-8")
    if "<html" not in source:
        pytest.skip(f"{path.name} is a fragment/child template without <html>")
    parser = _parse(path)
    assert parser.html_attrs is not None
    assert parser.html_attrs.get("lang") == "ru"


def test_base_shows_docs_link_only_when_enabled():
    template = _jinja_env().get_template("base.html")
    rendered_on = template.render(docs_enabled=True)
    rendered_off = template.render(docs_enabled=False)
    assert 'href="/docs"' in rendered_on
    assert 'href="/docs"' not in rendered_off


# --- strict-CSP guards (ui-csp-strict) ---------------------------------------

_SCRIPT_TAG_RE = re.compile(r"<script\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_INLINE_HANDLER_RE = re.compile(r"\son[a-zA-Z]+\s*=")


@pytest.mark.parametrize("path", TEMPLATE_FILES, ids=lambda p: p.name)
def test_no_inline_scripts_except_json(path: Path):
    """Every <script> needs a src; only type="application/json" may be inline."""
    source = path.read_text(encoding="utf-8")
    offenders = []
    for match in _SCRIPT_TAG_RE.finditer(source):
        attrs = match.group(1)
        has_src = re.search(r"\bsrc\s*=", attrs)
        is_json = re.search(
            r'type\s*=\s*["\']application/json["\']', attrs, re.IGNORECASE
        )
        if not (has_src or is_json):
            offenders.append(match.group(0)[:120])
    assert not offenders, f"{path.name}: {offenders}"


@pytest.mark.parametrize("path", TEMPLATE_FILES + STATIC_JS_FILES, ids=lambda p: p.name)
def test_no_inline_event_handlers(path: Path):
    """No on*= attributes anywhere — in markup or JS-generated HTML strings."""
    offenders = _INLINE_HANDLER_RE.findall(path.read_text(encoding="utf-8"))
    assert not offenders, f"{path.name}: {offenders}"


def test_script_src_has_no_unsafe_directives():
    """main.py CSP: script-src must not allow unsafe-inline/unsafe-eval."""
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    match = re.search(r'script-src[^;"]*', source)
    assert match, "script-src directive not found in main.py"
    assert "unsafe-inline" not in match.group(0)
    assert "unsafe-eval" not in match.group(0)
