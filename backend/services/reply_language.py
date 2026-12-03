"""Choose the language of AI text the user will read.

The shopping market (country, currency, stores) stays whatever the client sent.
The reply language follows the user's latest message. A product name or a URL
has no language, so the reply then uses the app locale (``X-App-Locale``, then
a concrete body ``language`` / ``lang`` / ``locale``) and finally
``DEFAULT_LOCALE``.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from core.locale_context import (
    AUTO_LANGUAGE,
    DEFAULT_LANGUAGE,
    LocaleState,
    get_locale,
    language_display_name,
    normalize_language,
)

_ARABIC_RE = re.compile(
    r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?", re.UNICODE)

# One of these tokens is enough. Moroccan Darija is answered in Arabic.
_DARIJA = frozenset(
    {
        "salam",
        "labas",
        "chno",
        "wach",
        "wash",
        "bghit",
        "bzaf",
        "khoya",
        "khouya",
        "zwina",
        "zwin",
        "safi",
        "wakha",
        "kifach",
        "kidayr",
        "chhal",
        "ch7al",
        "3lach",
        "hamdullah",
        "nchri",
        "bghiti",
        "smiti",
    }
)

# Distinctive words. Short overlapping words are intentionally absent.
_STRONG_WORDS: dict[str, frozenset[str]] = {
    "es": frozenset(
        {
            "hola",
            "gracias",
            "quiero",
            "cuanto",
            "cuesta",
            "telefono",
            "comprar",
            "busco",
            "oferta",
            "barato",
            "donde",
            "favor",
            "buenos",
            "dias",
            "puedes",
            "ayuda",
        }
    ),
    "fr": frozenset(
        {
            "bonjour",
            "salut",
            "merci",
            "combien",
            "coute",
            "acheter",
            "cherche",
            "telephone",
            "bonjour",
            "prix",
            "voudrais",
        }
    ),
    "en": frozenset(
        {
            "hello",
            "hi",
            "hey",
            "thanks",
            "please",
            "how",
            "much",
            "does",
            "cost",
            "buy",
            "looking",
            "cheap",
            "where",
            "what",
        }
    ),
    "de": frozenset(
        {
            "hallo",
            "danke",
            "bitte",
            "kaufen",
            "preis",
            "kostet",
            "telefon",
            "suche",
            "wo",
        }
    ),
    "it": frozenset(
        {
            "ciao",
            "grazie",
            "quanto",
            "costa",
            "comprare",
            "telefono",
            "cerco",
            "prezzo",
        }
    ),
    "pt": frozenset(
        {
            "ola",
            "obrigado",
            "obrigada",
            "quanto",
            "custa",
            "comprar",
            "telefone",
            "procuro",
            "preco",
        }
    ),
    "nl": frozenset(
        {
            "hoi",
            "dankjewel",
            "alsjeblieft",
            "kopen",
            "prijs",
            "kost",
            "telefoon",
            "zoek",
        }
    ),
    "tr": frozenset(
        {
            "merhaba",
            "tesekkurler",
            "lutfen",
            "fiyat",
            "satin",
            "telefon",
            "ariyorum",
        }
    ),
}

_DIRECT_TEXT_KEYS = (
    "message",
    "text",
    "query",
    "question",
    "prompt",
    "content",
    "userMessage",
    "user_message",
    "q",
)
_BODY_LANGUAGE_KEYS = ("language", "lang", "locale", "appLanguage", "uiLanguage")


def language_instruction(code: str) -> str:
    """Prompt block: reply language, English JSON contract, market is not a language."""
    name = language_display_name(code)
    rtl = " Write Arabic right-to-left." if code == "ar" else ""
    return (
        f"REPLY LANGUAGE (NON-NEGOTIABLE): {name} [code: {code}]. "
        "The user's latest message is in this language. "
        f"Write every user-facing string in {name}: summary, brutalTruth, reasons, "
        "risks, recommendations, tips, alternatives, price advice, budget advice, "
        f"and daily-hunt text.{rtl} "
        "Moroccan Darija input is answered in Arabic. "
        "JSON keys and enum values stay in English exactly as specified. "
        "Shopping country and currency choose the market for prices and stores. "
        "Never tell the user that you only operate in one country or that you only speak one language."
    )


def latest_user_text(payload: dict[str, Any] | None) -> str:
    """The newest thing the user wrote, not product metadata or chat history."""
    if not isinstance(payload, dict):
        return ""
    for key in _DIRECT_TEXT_KEYS:
        found = _as_text(payload.get(key))
        if found:
            return found
    for key in ("messages", "history", "chat"):
        found = _last_user_message(payload.get(key))
        if found:
            return found
    for key in ("product", "input"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            found = latest_user_text(nested)
            if found:
                return found
    return ""


def detect_message_language(text: str) -> str | None:
    """Return a supported language code, or None when the text has no language."""
    raw = _URL_RE.sub(" ", text or "").strip()
    if not raw:
        return None
    if _ARABIC_RE.search(raw):
        return "ar"

    tokens = [_fold(token) for token in _TOKEN_RE.findall(raw.lower())]
    if not tokens:
        return None
    if any(token in _DARIJA for token in tokens):
        return "ar"

    scores = {code: 0 for code in _STRONG_WORDS}
    for token in tokens:
        for code, words in _STRONG_WORDS.items():
            if token in words:
                scores[code] += 3
    best = max(scores, key=scores.get)
    best_score = scores[best]
    if best_score < 3:
        return None
    runner_up = max(score for code, score in scores.items() if code != best)
    if best_score == runner_up:
        return None
    return best


def app_locale_language(payload: dict[str, Any] | None, locale: LocaleState | None = None) -> str:
    """Locale the Flutter client sent, then ``DEFAULT_LOCALE``.

    ``X-App-Locale`` (also ``Accept-Language`` and ``?lang=``) is stored on the
    request locale. A concrete body ``language`` / ``lang`` / ``locale`` is used
    when the client did not send a locale header.
    """
    state = locale if locale is not None else get_locale()
    if state.raw_language.strip():
        code = normalize_language(state.language, allow_auto=True)
        if code != AUTO_LANGUAGE:
            return code
    if isinstance(payload, dict):
        for key in _BODY_LANGUAGE_KEYS:
            raw = payload.get(key)
            if isinstance(raw, str) and raw.strip():
                code = normalize_language(raw, allow_auto=True)
                if code != AUTO_LANGUAGE:
                    return code
    return DEFAULT_LANGUAGE


def resolve_reply_language(
    payload: dict[str, Any] | None,
    locale: LocaleState | None = None,
) -> str:
    """Language for user-facing AI strings."""
    detected = detect_message_language(latest_user_text(payload))
    if detected:
        return detected
    return app_locale_language(payload, locale)


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def _last_user_message(value: Any) -> str:
    if not isinstance(value, list):
        return ""
    last = ""
    for item in value:
        if isinstance(item, str) and item.strip():
            last = item.strip()
            continue
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or item.get("sender") or "user").lower()
        if role not in {"user", "human"}:
            continue
        content = _as_text(item.get("content") or item.get("text") or item.get("message"))
        if content:
            last = content
    return last


def _fold(token: str) -> str:
    normalized = unicodedata.normalize("NFD", token)
    return "".join(char for char in normalized if unicodedata.category(char) != "Mn")
