"""Checks for obsolete terms in visible template text and user-facing Python text."""
import ast
import re
from html.parser import HTMLParser

TERMS = (
    "طرف‌حساب", "فروشنده", "خزانه", "کدینگ", "افتتاحیه", "شمارش انبار",
    "تطبیق حساب‌های کنترلی", "ممیزی", "داشبورد", "شاخص‌ها", "ایمپورت",
    "ورود امن داده‌ها", "خروجی قابل حمل کامل", "امنیت نشست‌ها", "تخصیص",
    "پیش‌بررسی", "قطعی‌سازی", "مسدود", "مجاز با هشدار",
)
LATIN = re.compile(r"\b(?:Unallocated|Advances|Preflight|KPI|Staged|Portable|ZIP|CSV/XLSX|allow_with_warning)\b|\(block\)")
RULE_CODES = re.compile(r"\b(?:P|D|Inv)-\d+\b")
EMOJI = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
BACKUP = re.compile(r"(?<!\w)پشتیبان(?!‌گیری|ی|\w)")
TAG = re.compile(r"{%.*?%}|{{.*?}}|{#.*?#}", re.DOTALL)
INCLUDE_TEXT = re.compile(r'''\b(?:title|subtitle|label|action_label|text)\s*=\s*(["'])(.*?)\1''')
CALLS = {"ValidationError", "ValueError", "PermissionDenied"}
EXEMPT_RULES = {"templates/ledger/entry_detail.html", "templates/core/audit_list.html"}


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if not self.hidden:
            self.parts.extend(value for name, value in attrs if name in {"aria-label", "placeholder", "title", "alt"} and value)

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _template_text(source):
    parser = VisibleText()
    parser.feed(TAG.sub("", source))
    for token in TAG.findall(source):
        if token.startswith(("{% include ", "{% trans ")):
            parser.parts.extend(match[2] for match in INCLUDE_TEXT.finditer(token))
        elif token.startswith("{{"):
            parser.parts.extend(re.findall(r'''\|default(?:_if_none)?:["']([^"']+)["']''', token))
    return "\n".join(parser.parts)


def _strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.lineno, node.value
    elif isinstance(node, ast.JoinedStr):
        for value in node.values:
            if isinstance(value, ast.Constant):
                yield from _strings(value)
    elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        for child in node.elts:
            yield from _strings(child)
    elif isinstance(node, ast.Dict):
        for child in node.values:
            yield from _strings(child)
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"_", "gettext_lazy"}:
        for child in node.args:
            yield from _strings(child)


def _python_text(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in CALLS:
                for arg in node.args[:1]:
                    yield from _strings(arg)
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "messages":
                offset = 2 if func.attr == "add_message" else 1
                for arg in node.args[offset:offset + 1]:
                    yield from _strings(arg)
                for kw in node.keywords:
                    if kw.arg == "message":
                        yield from _strings(kw.value)
            for kw in node.keywords:
                if kw.arg in {"verbose_name", "verbose_name_plural", "help_text", "choices"}:
                    yield from _strings(kw.value)
        elif isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in {"verbose_name", "verbose_name_plural", "help_text", "choices"} for target in node.targets):
            yield from _strings(node.value)


def _violations(location, text, *, allow_rule_codes=False):
    if location.startswith("templates/commerce/invoice_print.html"):
        text = text.replace("مشخصات فروشنده", "")
    # The full accounting labels, unlike the old P-18 menu label, remain valid.
    text = text.replace("سند افتتاحیه", "").replace("سند اختتامیه", "")
    for term in TERMS:
        if term in text:
            yield f"{location}: {term!r}"
    for pattern in (LATIN, EMOJI, BACKUP, *(() if allow_rule_codes else (RULE_CODES,))):
        for match in sorted(set(pattern.findall(text))):
            yield f"{location}: {match!r}"


def find_violations(root):
    for path in sorted((root / "templates").rglob("*.html")):
        rel = path.relative_to(root).as_posix()
        yield from _violations(rel, _template_text(path.read_text(encoding="utf-8")), allow_rule_codes=rel in EXEMPT_RULES)
    for path in sorted((root / "apps").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if "migrations" in path.relative_to(root).parts:
            continue
        for line, text in _python_text(path.read_text(encoding="utf-8")):
            yield from _violations(f"{rel}:{line}", text)
