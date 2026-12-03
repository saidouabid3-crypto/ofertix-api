"""Reply language follows the latest user message, not the shopping market."""

from __future__ import annotations

from core.locale_context import LocaleState, reset_locale, set_locale
from services.ai_deal_brain_pro_service import ai_deal_brain_pro_service
from services.locale_prompt_engine import locale_prompt_engine
from services.reply_language import detect_message_language, resolve_reply_language


def test_arabic_greeting_overrides_spanish_app_locale():
    state = LocaleState(language="es", country="ES", currency="EUR", raw_language="es")
    token = set_locale(state)
    try:
        payload = {
            "message": "مرحبا",
            "language": "es",
            "country": "ES",
            "currency": "EUR",
        }
        context = ai_deal_brain_pro_service._context(payload)
        prompt = ai_deal_brain_pro_service._system_prompt("chat", "Answer.", context)
    finally:
        reset_locale(token)

    assert context["language"] == "ar"
    assert context["country"] == "ES"
    assert context["currency"] == "EUR"
    assert "REPLY LANGUAGE (NON-NEGOTIABLE)" in prompt
    assert "Arabic" in prompt
    assert "[code: ar]" in prompt
    assert "Never tell the user that you only operate in one country" in prompt
    assert "buy_now" in prompt
    assert "ES" in prompt
    assert "EUR" in prompt


def test_spanish_english_and_french_messages_are_detected():
    assert detect_message_language("¿Cuánto cuesta este teléfono?") == "es"
    assert detect_message_language("How much does this phone cost?") == "en"
    assert detect_message_language("Combien coûte ce téléphone ?") == "fr"
    assert detect_message_language("salam labas khoya") == "ar"


def test_spanish_question_is_named_in_the_search_prompt():
    state = LocaleState(language="es", raw_language="", country="ES", currency="EUR")
    token = set_locale(state)
    try:
        code = resolve_reply_language(
            {"message": "¿Cuánto cuesta este teléfono?", "language": "auto"},
            state,
        )
        prompt = locale_prompt_engine.build_ai_search_system_prompt(state, reply_language=code)
    finally:
        reset_locale(token)

    assert code == "es"
    assert "REPLY LANGUAGE (NON-NEGOTIABLE)" in prompt
    assert "Spanish" in prompt
    assert "[code: es]" in prompt
    assert '"intent"' in prompt


def test_url_and_product_name_fall_back_to_app_locale_then_default():
    french = LocaleState(language="fr", raw_language="fr", country="ES", currency="EUR")
    assert (
        resolve_reply_language({"message": "https://www.amazon.es/dp/B0TEST"}, french)
        == "fr"
    )
    assert (
        resolve_reply_language(
            {"query": "iPhone 15 Pro", "language": "de"},
            LocaleState(),
        )
        == "de"
    )
    assert resolve_reply_language({"message": "Samsung Galaxy S24"}, LocaleState()) == "es"


def test_latest_message_wins_over_older_history():
    payload = {
        "message": "How much does this phone cost?",
        "history": [{"role": "user", "content": "مرحبا"}],
        "language": "es",
    }
    assert resolve_reply_language(payload, LocaleState(language="es", raw_language="es")) == "en"
