"""Keep AI verdicts honest and readable.

* A verdict/score is only returned when the request carries sourced price
  data (a real price history or a merchant/moderator verdict). Otherwise
  verdict, verdictLabel and score are null; the AI text summary stays.
* Raw enum keys (watch_price, ...) get a human label in es/en/fr/ar.
* Trust/discount claims are dropped when nothing backs them.
"""

from __future__ import annotations

import re
from typing import Any

SUPPORTED = ("es", "en", "fr", "ar")

VERDICT_LABELS: dict[str, dict[str, str]] = {
    "buy_now": {"es": "Buen momento para comprar", "en": "Good time to buy", "fr": "Bon moment pour acheter", "ar": "وقت مناسب للشراء"},
    "wait": {"es": "Mejor esperar", "en": "Better to wait", "fr": "Mieux vaut attendre", "ar": "الأفضل الانتظار"},
    "avoid": {"es": "No recomendado", "en": "Not recommended", "fr": "Déconseillé", "ar": "غير موصى به"},
    "fake_discount": {"es": "Descuento dudoso", "en": "Doubtful discount", "fr": "Remise douteuse", "ar": "خصم مشكوك فيه"},
    "better_alternative": {"es": "Hay mejores opciones", "en": "Better options exist", "fr": "De meilleures options existent", "ar": "توجد خيارات أفضل"},
    "watch_price": {"es": "Vigila el precio", "en": "Watch the price", "fr": "Surveillez le prix", "ar": "راقب السعر"},
    "hidden_gem": {"es": "Joya escondida", "en": "Hidden gem", "fr": "Pépite cachée", "ar": "جوهرة مخفية"},
}

NO_DATA_NOTE: dict[str, str] = {
    "es": "Sin historial de precios suficiente para dar un veredicto.",
    "en": "Not enough price history to give a verdict.",
    "fr": "Pas assez d'historique de prix pour donner un avis.",
    "ar": "لا يوجد سجل أسعار كافٍ لإصدار حكم.",
}

_TRUST_CLAIM = re.compile(
    r"trust|trusted|reliable|reputa|fiab|confian|confiance|garant|verified|verificad|vérifi|موثوق|ثقة",
    re.IGNORECASE,
)


def pick_language(value: Any) -> str:
    text = str(value or "").strip().lower().replace("_", "-")
    base = text.split("-", 1)[0]
    return base if base in SUPPORTED else "es"


def verdict_label(verdict: str | None, language: str) -> str | None:
    if not verdict:
        return None
    labels = VERDICT_LABELS.get(verdict)
    if not labels:
        return None
    return labels.get(pick_language(language)) or labels["en"]


def _product(payload: dict[str, Any]) -> dict[str, Any]:
    product = payload.get("product")
    return product if isinstance(product, dict) else payload


def has_sourced_price_data(payload: dict[str, Any]) -> bool:
    product = _product(payload)
    history = product.get("priceHistory") or payload.get("priceHistory")
    if isinstance(history, list) and len(history) >= 2:
        return True
    for key in ("verdict", "merchantVerdict", "moderatorVerdict"):
        if str(product.get(key) or "").strip():
            if product.get("verdictSource") or key != "verdict":
                return True
    return False


def product_cache_key(mode: str, payload: dict[str, Any], language: str) -> str | None:
    product = _product(payload)
    product_id = str(
        product.get("id") or product.get("productId") or payload.get("productId") or payload.get("id") or ""
    ).strip()
    if not product_id:
        return None
    price = product.get("newPrice") or product.get("price") or payload.get("price") or ""
    return f"ai:{mode}:{product_id}:{price}:{pick_language(language)}"


def apply_policy(result: dict[str, Any], payload: dict[str, Any], mode: str) -> dict[str, Any]:
    if not isinstance(result, dict) or result.get("success") is False:
        return result
    language = pick_language(result.get("language"))
    if mode in {"card_verdict", "product_analysis"} and not has_sourced_price_data(payload):
        result["verdict"] = None
        result["score"] = None
        result["verdictLabel"] = None
        result["verdictNote"] = NO_DATA_NOTE[language]
        dna = dict(result.get("dealDNA") or {})
        dna["trust"] = "unknown"
        dna["discount"] = "unknown"
        dna["price"] = "unknown"
        result["dealDNA"] = dna
        result["reasons"] = [r for r in result.get("reasons") or [] if not _TRUST_CLAIM.search(str(r))]
        advice = dict(result.get("priceAdvice") or {})
        advice["isGoodPrice"] = False
        advice["estimatedFairPrice"] = None
        advice["youSave"] = None
        result["priceAdvice"] = advice
    else:
        result["verdictLabel"] = verdict_label(result.get("verdict"), language)
    return result
