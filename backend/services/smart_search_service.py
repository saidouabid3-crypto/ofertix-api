"""
Ofertix Smart Search Service — Batch 14B

Pure ranking/scoring engine. Does not touch Firestore.
The route layer fetches candidates; this module scores, sorts, and enriches them.

Architecture: adapter-style. The scoring pipeline can be swapped for a real
search backend (Algolia, Typesense, Meilisearch) by replacing rank_search_results
while keeping the same input/output contract.
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

# ─── Synonym groups ───────────────────────────────────────────────────────────

# Each entry: canonical_group_name → frozenset of aliases (all lowercase, accent-free)
SYNONYM_GROUPS: dict[str, frozenset[str]] = {
    'phones': frozenset({
        'telefono', 'movil', 'celular', 'smartphone', 'phone', 'mobile',
        'iphone', 'android', 'samsung', 'xiaomi', 'huawei', 'oppo', 'realme',
        # arabic
        'هاتف', 'جوال', 'موبايل',
        # french
        'telephone', 'portable',
    }),
    'computers': frozenset({
        'laptop', 'portatil', 'ordenador', 'computer', 'pc', 'macbook',
        'notebook', 'chromebook', 'computadora', 'computador',
        # french
        'ordinateur',
    }),
    'tablets': frozenset({
        'tablet', 'tableta', 'ipad', 'tablette',
        # arabic
        'لوحي',
    }),
    'fashion': frozenset({
        'ropa', 'clothing', 'clothes', 'moda', 'fashion', 'vestido', 'dress',
        'camiseta', 'shirt', 'tshirt', 't-shirt', 'pantalon', 'pants', 'jeans',
        'chaqueta', 'jacket', 'abrigo', 'coat', 'sudadera', 'hoodie', 'sweatshirt',
        'falda', 'skirt', 'blusa', 'blouse',
        # french
        'vetement', 'chemise', 'pantalon', 'veste',
        # arabic
        'ملابس', 'قميص',
    }),
    'shoes': frozenset({
        'zapatos', 'zapatillas', 'shoes', 'sneakers', 'botas', 'boots',
        'sandalias', 'sandals', 'tenis', 'nike', 'adidas', 'calzado',
        # french
        'chaussures', 'baskets',
        # arabic
        'حذاء', 'احذية',
    }),
    'bags': frozenset({
        'bolso', 'bolsa', 'handbag', 'bag', 'mochila', 'backpack',
        'cartera', 'wallet', 'maleta', 'suitcase', 'purse',
        # french
        'sac', 'sacoche',
        # arabic
        'حقيبة',
    }),
    'watches': frozenset({
        'reloj', 'watch', 'smartwatch', 'montre', 'relojes',
        # arabic
        'ساعة',
    }),
    'jewelry': frozenset({
        'jewelry', 'joyas', 'joyeria', 'collar', 'necklace', 'pulsera',
        'bracelet', 'anillo', 'ring', 'pendientes', 'earrings',
        # french
        'bijoux', 'collier', 'bracelet',
        # arabic
        'مجوهرات', 'خاتم',
    }),
    'home': frozenset({
        'casa', 'hogar', 'home', 'decor', 'decoracion', 'deco', 'furniture',
        'muebles', 'cocina', 'kitchen', 'baño', 'bathroom', 'living',
        'sofa', 'mesa', 'table', 'silla', 'chair', 'cama', 'bed', 'lampara',
        'lamp', 'alfombra', 'rug', 'cortinas', 'curtains',
        'jardin', 'jardineria', 'garden', 'birdhouse', 'casa y jardin',
        # french
        'maison', 'cuisine', 'meuble',
        # arabic
        'منزل', 'ديكور', 'مطبخ',
    }),
    'sports': frozenset({
        'sport', 'sports', 'deporte', 'deportes', 'fitness', 'gym',
        'entrenamiento', 'running', 'cycling', 'ciclismo', 'futbol',
        'football', 'basketball', 'tennis', 'tenis', 'yoga', 'hiking',
        # french
        'sport', 'sportif',
        # arabic
        'رياضة',
    }),
    'electronics': frozenset({
        'electronica', 'electronics', 'tech', 'gadget', 'gadgets', 'tecnologia',
        'auriculares', 'headphones', 'earbuds', 'airpods', 'altavoz', 'speaker',
        'camara', 'camera', 'tv', 'television', 'smart tv', 'monitor',
        'cargador', 'charger', 'bateria', 'battery', 'cable',
        # french
        'electronique', 'ecouteurs',
        # arabic
        'الكترونيات',
    }),
    'beauty': frozenset({
        'beauty', 'belleza', 'makeup', 'maquillaje', 'perfume', 'parfum',
        'skincare', 'crema', 'cream', 'serum', 'mascarilla', 'mask',
        'shampoo', 'champu', 'desodorante', 'deodorant',
        # french
        'beaute', 'cosmetique', 'soin',
        # arabic
        'جمال', 'عطر', 'مكياج',
    }),
    'kids': frozenset({
        'kids', 'baby', 'bebe', 'ninos', 'children', 'juguetes', 'toys',
        'infantil', 'puericultura', 'cuna', 'crib', 'carrito', 'stroller',
        # french
        'enfant', 'bebe', 'jouet',
        # arabic
        'اطفال', 'لعب',
    }),
    'automotive': frozenset({
        'car', 'cars', 'coche', 'coches', 'carro', 'automotive', 'automocion',
        'vehiculo', 'vehiculos', 'vehicle', 'moto', 'motorcycle',
        'automovil', 'tires', 'neumaticos', 'frenos', 'brakes',
        # french
        'voiture', 'automobile',
        # arabic
        'سيارة', 'دراجة',
    }),
    'gaming': frozenset({
        'gaming', 'gamer', 'playstation', 'ps4', 'ps5', 'xbox', 'nintendo',
        'switch', 'game', 'juego', 'videojuego', 'controller', 'mando',
        'pc gaming', 'steam',
        # arabic
        'العاب',
    }),
    'food': frozenset({
        'food', 'comida', 'supermercado', 'supermarket', 'grocery', 'alimentacion',
        'nutricion', 'snack', 'bebida', 'drink', 'cafe', 'coffee', 'te', 'tea',
        # french
        'nourriture', 'alimentation',
        # arabic
        'طعام', 'غذاء',
    }),
}

# Reverse index: alias → group_name
_ALIAS_TO_GROUP: dict[str, str] = {}
for _group, _aliases in SYNONYM_GROUPS.items():
    for _alias in _aliases:
        _ALIAS_TO_GROUP[_alias] = _group

# ─── Text normalisation ───────────────────────────────────────────────────────

_STOP_WORDS = frozenset({
    'el', 'la', 'los', 'las', 'un', 'una', 'de', 'del', 'en', 'para', 'con',
    'the', 'a', 'an', 'of', 'for', 'with', 'in', 'on', 'at', 'by',
    'le', 'la', 'les', 'un', 'une', 'des', 'du',
})

# Words that carry shopping intent — never strip
_SHOPPING_WORDS = frozenset({
    'barato', 'cheap', 'oferta', 'deal', 'descuento', 'discount',
    'nuevo', 'new', 'mejor', 'best', 'top', 'bueno', 'good',
    'calidad', 'quality', 'rapido', 'fast', 'original',
    'bon', 'moins', 'cher', 'promo', 'remise',
})


_SEARCH_DIGITS = str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', '01234567890123456789')
_ARABIC_VOWEL_MARK = re.compile(r'[\u0640\u064b-\u0652\u0670]')


def normalize_query(q: str) -> str:
    """
    Lowercase → accent removal → strip punctuation → collapse whitespace.
    Keeps Arabic/CJK letters and normalizes common Arabic keyboard variants.
    """
    if not q:
        return ''
    # Accent removal (NFC → NFD → strip combining marks for Latin)
    nfd = unicodedata.normalize('NFD', q.lower().strip())
    no_accents = ''.join(
        c for c in nfd
        if unicodedata.category(c) != 'Mn' or unicodedata.name(c, '').startswith('ARABIC')
    )
    # Recompose Arabic letters such as أ before removing vowel marks, so
    # stripping a mark cannot split a word or turn it into another letter.
    canonical = unicodedata.normalize('NFC', no_accents).translate(_SEARCH_DIGITS)
    canonical = _ARABIC_VOWEL_MARK.sub('', canonical)
    cleaned = re.sub(r'[^\w\s]', ' ', canonical, flags=re.UNICODE)
    return re.sub(r'\s+', ' ', cleaned).strip()


def tokenize(q: str) -> list[str]:
    """Normalize → split → drop empty stop words, keep shopping words."""
    norm = normalize_query(q)
    tokens = [t for t in norm.split() if len(t) >= 2]
    # Remove stop words unless they are shopping words
    return [t for t in tokens if t not in _STOP_WORDS or t in _SHOPPING_WORDS]


def expand_tokens(tokens: list[str]) -> list[str]:
    """Add synonym group aliases for recognized tokens."""
    expanded = list(tokens)
    seen_groups: set[str] = set()
    for token in tokens:
        group = _ALIAS_TO_GROUP.get(token)
        if group and group not in seen_groups:
            seen_groups.add(group)
            for alias in SYNONYM_GROUPS[group]:
                if alias not in expanded:
                    expanded.append(alias)
    return expanded


def detect_intent(tokens: list[str]) -> dict[str, Any]:
    """
    Find the best-matching synonym group from the query tokens.
    Returns: {group, tokens, expandedTokens, confidence}
    """
    group_hits: dict[str, int] = {}
    for token in tokens:
        group = _ALIAS_TO_GROUP.get(token)
        if group:
            group_hits[group] = group_hits.get(group, 0) + 1

    best_group = max(group_hits, key=lambda g: group_hits[g]) if group_hits else None
    confidence = group_hits.get(best_group, 0) / max(len(tokens), 1) if best_group else 0.0

    expanded = expand_tokens(tokens)

    return {
        'category': best_group,
        'tokens': tokens,
        'expandedTokens': expanded,
        'confidence': round(confidence, 2),
    }


# ─── Fuzzy matching ───────────────────────────────────────────────────────────

def _fuzzy_ratio(a: str, b: str) -> float:
    """SequenceMatcher ratio between two strings. Returns 0–1."""
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _best_fuzzy(query_token: str, product_tokens: list[str], threshold: float = 0.72) -> float:
    """Best fuzzy match score for query_token against any product token."""
    best = 0.0
    for pt in product_tokens:
        r = _fuzzy_ratio(query_token, pt)
        if r > best:
            best = r
    return best if best >= threshold else 0.0


# ─── Match scoring ────────────────────────────────────────────────────────────

def _item_text_tokens(item: dict[str, Any]) -> list[str]:
    """Build a flat normalized token list from the product's searchable fields."""
    raw = ' '.join([
        str(item.get('name') or ''),
        str(item.get('title') or ''),
        str(item.get('fullTitle') or ''),
        str(item.get('description') or ''),
        str(item.get('category') or ''),
        str(item.get('normalizedCategory') or ''),
        str(item.get('categoryGroup') or ''),
        str(item.get('categoryName') or ''),
        str(item.get('categoryPath') or ''),
        str(item.get('store') or ''),
        str(item.get('source') or ''),
    ])
    return tokenize(raw)


def compute_match_score(
    item: dict[str, Any],
    query_tokens: list[str],
    expanded_tokens: list[str],
    intent: dict[str, Any],
) -> float:
    """
    Compute text-relevance score 0–100 for a product against the parsed query.
    Returns 50 (neutral) when query is empty so all products are treated equally.
    """
    if not query_tokens:
        return 50.0

    item_tokens = _item_text_tokens(item)
    item_text_full = normalize_query(' '.join([
        str(item.get('name') or ''),
        str(item.get('title') or ''),
        str(item.get('fullTitle') or ''),
        str(item.get('description') or ''),
        str(item.get('category') or ''),
        str(item.get('normalizedCategory') or ''),
        str(item.get('categoryGroup') or ''),
        str(item.get('categoryName') or ''),
        str(item.get('categoryPath') or ''),
        str(item.get('store') or ''),
    ]))
    item_name_text = normalize_query(' '.join([
        str(item.get('name') or ''),
        str(item.get('title') or ''),
        str(item.get('fullTitle') or ''),
    ]))

    score = 0.0
    matched_tokens = 0

    for qt in query_tokens:
        # +40 exact token match in title/name
        if qt in item_name_text.split():
            score += 40
            matched_tokens += 1
            continue

        # +30 when this query token names a category and the product
        # actually belongs to it (home/garden for "casa", and so on).
        intent_cat = str(intent.get('category') or '')
        intent_terms = SYNONYM_GROUPS.get(intent_cat, frozenset())
        if intent_cat and (qt == intent_cat or qt in intent_terms):
            # Title or the product's own category: strong. A loose mention
            # in the description only counts as a weak match below.
            if (
                _contains_intent_term(item_name_text, intent_cat)
                or _contains_intent_term(_normalized_fields(item, _CATEGORY_FIELDS), intent_cat)
            ):
                score += 30
                matched_tokens += 1
                continue

        # +20 fuzzy match in name/title
        fuzzy = _best_fuzzy(qt, item_tokens[:30])
        if fuzzy >= 0.72:
            score += 20 * fuzzy
            matched_tokens += 1
            continue

        # +10 whole-word description match (no substrings: 'coche' must not
        # match 'sacoche')
        if qt in item_text_full.split():
            score += 10
            matched_tokens += 1
            continue

        # +10 prefix match
        if any(t.startswith(qt) for t in item_tokens):
            score += 10
            matched_tokens += 1

    # Scale by token coverage
    coverage = matched_tokens / len(query_tokens)
    score *= coverage

    return round(min(100.0, score), 2)


# ─── Intent relevance ─────────────────────────────────────────────────────────

_CATEGORY_FIELDS = (
    'category',
    'normalizedCategory',
    'categoryGroup',
    'categoryName',
    'categoryPath',
    'sourceCategory',
    'storeCategory',
)

_PRIMARY_CATEGORY_FIELDS = ('category', 'normalizedCategory', 'categoryGroup')
_TITLE_FIELDS = ('name', 'title', 'fullTitle', 'productName')


def _normalized_fields(item: dict[str, Any], fields: tuple[str, ...]) -> str:
    return normalize_query(' '.join(str(item.get(field) or '') for field in fields))


# Product-type aliases are deliberately narrower than merchandising categories.
# "auriculares" should not match all electronics, nor "cafetera" all coffee items.
_PRODUCT_TYPES = (
    frozenset({'cafetera', 'cafeteras', 'coffee maker', 'coffee machine', 'espresso machine',
               'machine a cafe', 'cafetiere', 'الة قهوة', 'ماكينة قهوة'}),
    frozenset({'auricular', 'auriculares', 'headphone', 'headphones', 'earbud', 'earbuds',
               'ecouteur', 'ecouteurs', 'casque audio', 'سماعات'}),
)
# Only explicitly broad requests may use a broad inferred category as evidence.
_BROAD_TERMS = frozenset({
    'casa', 'hogar', 'home', 'maison', 'منزل', 'electronica', 'electronics',
    'electronique', 'الكترونيات', 'deporte', 'deportes', 'sports', 'رياضة',
    'ropa', 'fashion', 'moda', 'clothing', 'ملابس', 'belleza', 'beauty', 'جمال',
    'juguetes', 'toys', 'jouets', 'vehiculo', 'vehiculos', 'coche', 'coches', 'voiture',
    'calzado', 'zapatos', 'zapatillas', 'shoes', 'sneakers', 'chaussures',
    'telefono', 'movil', 'smartphone', 'phone', 'telephone', 'هاتف',
    'ordenador', 'computadora', 'computer', 'portatil', 'laptop', 'ordinateur',
})
_SEARCH_MODIFIERS = frozenset({
    'barato', 'barata', 'baratos', 'baratas', 'cheap', 'oferta', 'ofertas', 'deal',
    'descuento', 'discount', 'mejor', 'best', 'top', 'cher', 'chere', 'promo',
})
_ACCESSORY = re.compile(
    r'^(?:(?:set|pack|kit)(?: de| of)? )?(?:funda|carcasa|protector|cargador|repuesto|'
    r'case|cover|charger|replacement|coque|chargeur|etui)\b'
)
_ACCESSORY_QUERY = frozenset({
    'funda', 'carcasa', 'protector', 'cargador', 'repuesto', 'case', 'cover',
    'charger', 'replacement', 'coque', 'chargeur', 'etui', 'cable', 'accesorio',
})


_UNIT_PAIR = re.compile(r'\b(\d{1,4})\s+(gb|tb|w)\b')

def _compact_units(text: str) -> str:
    return _UNIT_PAIR.sub(r'\1\2', text)

def _query_constraints(query: str) -> tuple[frozenset[str], tuple[frozenset[str], ...]]:
    words = _compact_units(normalize_query(query)).split()
    if not any(w not in _STOP_WORDS and w not in _SEARCH_MODIFIERS for w in words):
        return frozenset(), ()
    canonical = f" {' '.join(words)} "
    types = tuple(group for group in _PRODUCT_TYPES if any(f' {term} ' in canonical for term in group))
    for group in types:
        for term in sorted(group, key=len, reverse=True):
            canonical = canonical.replace(f' {term} ', ' ')
    # Keep model/storage/condition tokens, including one-digit model numbers.
    return frozenset(
        word for word in canonical.split()
        if word not in _STOP_WORDS and word not in _SEARCH_MODIFIERS
    ), types


def _matches_catalog_query(
    item: dict[str, Any],
    required: frozenset[str],
    product_types: tuple[frozenset[str], ...],
) -> bool:
    # Title/brand/model are identity evidence. Merchant, full description and
    # generic ranking/fuzzy signals can affect rank, never eligibility.
    title = _normalized_fields(item, _TITLE_FIELDS)
    if _ACCESSORY.search(title) and not required & _ACCESSORY_QUERY:
        return False
    identity = set(_compact_units(title).split()) | set(
        _compact_units(_normalized_fields(item, ('brand', 'model', 'mpn', 'gtin', 'ean'))).split()
    )
    leaf = ' '.join(
        normalize_query(re.split(r'\s*[>›|/]\s*', str(item.get(field) or ''))[-1])
        for field in ('categoryName', 'categoryPath')
    ).strip()
    evidence = f' {title} {leaf} '
    for group in product_types:
        # AirPods can answer a generic headphones search, but a search for
        # AirPods must still match that product line explicitly.
        if group is _PRODUCT_TYPES[1] and ' airpods ' in evidence:
            continue
        if not any(f' {term} ' in evidence for term in group):
            return False
    if not required:
        return bool(product_types)
    missing = required - identity
    if not missing:
        return True
    if missing <= _BROAD_TERMS:
        category = _normalized_fields(item, _CATEGORY_FIELDS)
        for word in missing:
            group = _ALIAS_TO_GROUP.get(word)
            if not group or not (
                _contains_intent_term(title, group) or _contains_intent_term(category, group)
            ):
                return False
        return True
    return False


def _contains_intent_term(text: str, intent_group: str) -> bool:
    if not text or intent_group not in SYNONYM_GROUPS:
        return False
    tokens = set(text.split())
    for term in SYNONYM_GROUPS[intent_group] | {intent_group}:
        normalized_term = normalize_query(term)
        if not normalized_term:
            continue
        if ' ' in normalized_term:
            if normalized_term in text:
                return True
        elif normalized_term in tokens:
            return True
    return False


def _category_groups_in_text(text: str) -> set[str]:
    return {
        group
        for group in SYNONYM_GROUPS
        if _contains_intent_term(text, group)
    }


def compute_intent_relevance(
    item: dict[str, Any],
    intent: dict[str, Any],
) -> tuple[float, bool, bool]:
    """
    Return (boost, is_relevant, has_clear_category_mismatch).

    Category authority is intentionally separate from generic match/public rank
    so a strong catalog score cannot hide an obvious intent mismatch.
    """
    intent_group = str(intent.get('category') or '')
    if not intent_group or intent_group not in SYNONYM_GROUPS:
        return 0.0, False, False

    primary_category = _normalized_fields(item, _PRIMARY_CATEGORY_FIELDS)
    category_text = _normalized_fields(item, _CATEGORY_FIELDS)
    title_text = _normalized_fields(item, _TITLE_FIELDS)
    description_text = normalize_query(str(item.get('description') or ''))

    primary_match = _contains_intent_term(primary_category, intent_group)
    category_match = _contains_intent_term(category_text, intent_group)
    title_match = _contains_intent_term(title_text, intent_group)
    description_match = _contains_intent_term(description_text, intent_group)

    # Fashion is only relevant to shoes when the product itself or its path
    # explicitly says it is footwear.
    category_groups = _category_groups_in_text(category_text)
    if intent_group == 'shoes' and 'fashion' in category_groups:
        category_match = category_match and (
            _contains_intent_term(title_text, intent_group)
            or _contains_intent_term(
                _normalized_fields(item, ('categoryName', 'categoryPath')),
                intent_group,
            )
        )
        if not category_match:
            primary_match = False
            description_match = False

    boost = 0.0
    if primary_match:
        boost += 35.0
    if category_match:
        boost += 20.0
    if title_match:
        boost += 15.0
    elif description_match:
        boost += 10.0

    is_relevant = primary_match or category_match or title_match or description_match
    clear_mismatch = bool(category_groups - {intent_group}) and not is_relevant
    return boost, is_relevant, clear_mismatch


# ─── Smart ranking score ──────────────────────────────────────────────────────

def _number(val: Any, default: float = 0.0) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if val is None:
        return default
    try:
        return float(str(val).strip())
    except (ValueError, TypeError):
        return default


_QUARANTINED = frozenset({'quarantined', 'blocked', 'rejected', 'hidden'})


def compute_smart_rank(item: dict[str, Any], match_score: float) -> float:
    """
    Combine match_score with catalog quality signals into a final 0–100 rank.
    """
    public_rank = _number(item.get('publicRankScore') or item.get('catalogRankScore'), 50)
    quality = _number(item.get('qualityScore'), 50)
    discount = _number(item.get('discount'))
    trust = str(item.get('trustStatus') or '').lower()
    flags = {str(f).lower() for f in (item.get('qualityFlags') or [])}
    link = str(item.get('affiliateUrl') or item.get('productUrl') or '').strip()
    images = item.get('images') or []

    discount_score = min(discount, 90)

    score = (
        match_score * 0.45
        + public_rank * 0.20
        + quality * 0.10
        + discount_score * 0.10
    )

    # Bonuses
    if trust in ('trusted', 'ok'):
        score += 10
    if link.startswith('http'):
        score += 8
    if discount >= 50:
        score += 6
    if item.get('isHot'):
        score += 5
    if item.get('featured'):
        score += 4

    # Penalties
    if flags & {'missing_link', 'invalid_link'}:
        score -= 25
    if flags & {'missing_price', 'suspicious_price', 'missing_currency'}:
        score -= 20
    if isinstance(images, list) and len(images) <= 1:
        score -= 15
    if 'duplicate_candidate' in flags:
        score -= 15
    if trust in _QUARANTINED:
        score -= 30
    if not (item.get('categoryGroup') or item.get('category')):
        score -= 10

    return round(max(0.0, min(100.0, score)), 2)


# ─── Filters ─────────────────────────────────────────────────────────────────

def category_matches(wanted: str, item_category: str) -> bool:
    """Compare on canonical keys so 'coches' finds 'automotive' and back."""
    from core.elite_categories import normalize_category_key

    want = normalize_category_key(wanted)
    return bool(want) and want == normalize_category_key(item_category)


def apply_filters(
    items: list[dict[str, Any]],
    *,
    category: str = '',
    store: str = '',
    min_price: float | None = None,
    max_price: float | None = None,
    min_discount: int | None = None,
    trusted_only: bool = False,
) -> list[dict[str, Any]]:
    """Apply optional post-ranking filters. All filters are optional and safe."""
    out = []
    cat_lc = category.strip().lower()
    store_lc = store.strip().lower()

    for item in items:
        if cat_lc:
            item_cat = str(item.get('categoryGroup') or item.get('category') or '').lower()
            if cat_lc not in item_cat and not category_matches(cat_lc, item_cat):
                continue
        if store_lc:
            item_store = str(item.get('store') or item.get('source') or '').lower()
            if store_lc not in item_store:
                continue
        if min_price is not None:
            if _number(item.get('newPrice') or item.get('price')) < min_price:
                continue
        if max_price is not None:
            if _number(item.get('newPrice') or item.get('price')) > max_price:
                continue
        if min_discount is not None:
            if _number(item.get('discount')) < min_discount:
                continue
        if trusted_only:
            if str(item.get('trustStatus') or '').lower() not in ('trusted', 'ok'):
                continue
        out.append(item)
    return out


# ─── Sort ─────────────────────────────────────────────────────────────────────

def sort_results(
    items: list[dict[str, Any]],
    sort_mode: str = 'smart',
) -> list[dict[str, Any]]:
    if sort_mode == 'discount_desc':
        return sorted(items, key=lambda p: _number(p.get('discount')), reverse=True)
    if sort_mode == 'price_asc':
        return sorted(items, key=lambda p: _number(p.get('newPrice') or p.get('price')))
    if sort_mode == 'price_desc':
        return sorted(items, key=lambda p: _number(p.get('newPrice') or p.get('price')), reverse=True)
    if sort_mode == 'newest':
        return sorted(items, key=lambda p: str(p.get('updatedAt') or ''), reverse=True)
    if sort_mode == 'trusted':
        def _trust_key(p: dict) -> int:
            t = str(p.get('trustStatus') or '').lower()
            return 0 if t == 'trusted' else (1 if t == 'ok' else 2)
        return sorted(items, key=_trust_key)
    # default: smart (by smartSearchScore already applied)
    return items


# ─── Suggestions ─────────────────────────────────────────────────────────────

def build_suggestions(
    intent: dict[str, Any],
    result_categories: list[str],
    result_stores: list[str],
    max_suggestions: int = 8,
) -> list[str]:
    """
    Build query suggestion chips from synonym group + result facets.
    Never invents products — only names from synonym map and observed catalog facets.
    """
    suggestions: list[str] = []
    seen: set[str] = set()

    # 1. Synonyms from the detected intent group
    group = intent.get('category')
    if group and group in SYNONYM_GROUPS:
        # Pick a few human-friendly aliases from the group
        nice_aliases = [
            a for a in SYNONYM_GROUPS[group]
            if len(a) >= 4 and a.isascii() and a not in intent.get('tokens', [])
        ][:4]
        for a in nice_aliases:
            if a not in seen:
                seen.add(a)
                suggestions.append(a)

    # 2. Related groups (adjacent groups that share keywords)
    for token in intent.get('tokens', []):
        for group_name, aliases in SYNONYM_GROUPS.items():
            if group_name == group:
                continue
            if token in aliases and group_name not in seen:
                seen.add(group_name)
                suggestions.append(group_name)
            if len(suggestions) >= max_suggestions:
                break

    # 3. Top observed categories from results (real catalog values)
    for cat in result_categories[:3]:
        cat_norm = cat.strip().lower()
        if cat_norm and cat_norm not in seen:
            seen.add(cat_norm)
            suggestions.append(cat)

    # 4. Top observed stores from results
    for store in result_stores[:2]:
        store_norm = store.strip().lower()
        if store_norm and store_norm not in seen:
            seen.add(store_norm)
            suggestions.append(store)

    return suggestions[:max_suggestions]


# ─── Main entry point ─────────────────────────────────────────────────────────

def rank_search_results(
    candidates: list[dict[str, Any]],
    *,
    query: str = '',
    category: str = '',
    store: str = '',
    min_price: float | None = None,
    max_price: float | None = None,
    min_discount: int | None = None,
    trusted_only: bool = False,
    sort_mode: str = 'smart',
    limit: int = 40,
) -> dict[str, Any]:
    """
    Score, filter, sort and enrich a list of pre-fetched public product candidates.

    Input:  list of products that already passed public eligibility checks.
    Output: {
        ranked_products: list[dict],
        suggestions: list[str],
        detectedIntent: dict,
        filters: { categories: [...], stores: [...], priceRange: {...} }
    }
    """
    tokens = tokenize(query)
    intent = detect_intent(tokens)
    expanded = intent.get('expandedTokens') or tokens
    required, product_types = _query_constraints(query)
    has_query = bool(query.strip())

    # First pass: score generic relevance and classify intent relevance.
    scored_candidates: list[dict[str, Any]] = []
    for item in candidates:
        if has_query and not _matches_catalog_query(item, required, product_types):
            continue
        match = compute_match_score(item, tokens, expanded, intent)
        base_rank = compute_smart_rank(item, match)
        intent_boost, intent_relevant, clear_mismatch = compute_intent_relevance(
            item, intent
        )
        item = dict(item)
        item['searchMatchScore'] = match
        scored_candidates.append({
            'item': item,
            'base_rank': base_rank,
            'intent_boost': intent_boost,
            'intent_relevant': intent_relevant,
            'intent_authoritative': (
                intent_relevant
                and str(item.get('trustStatus') or '').lower() not in _QUARANTINED
            ),
            'clear_mismatch': clear_mismatch,
        })

    relevant_count = sum(
        1 for candidate in scored_candidates if candidate['intent_authoritative']
    )

    # Second pass: intent wins over public rank when something actually matches.
    # Products with no text match are dropped below, instead of returning the catalog.
    scored: list[tuple[float, float, float, float, dict[str, Any]]] = []
    for candidate in scored_candidates:
        intent_adjustment = 0.0
        if relevant_count:
            if candidate['intent_authoritative']:
                intent_adjustment = candidate['intent_boost']
            elif candidate['intent_relevant']:
                intent_adjustment = 0.0
            else:
                intent_adjustment = -35.0 if candidate['clear_mismatch'] else -20.0
                if relevant_count >= 3:
                    intent_adjustment -= 20.0

        rank = round(max(
            0.0,
            min(100.0, candidate['base_rank'] + intent_adjustment),
        ), 2)
        item = candidate['item']
        item['smartSearchScore'] = rank
        scored.append((
            rank,
            candidate['intent_boost'] if candidate['intent_authoritative'] else 0.0,
            item['searchMatchScore'],
            candidate['base_rank'],
            item,
        ))

    # Intent boost and text match break ties caused by the public 0–100 score cap.
    scored.sort(key=lambda x: x[:4], reverse=True)
    ranked = [item for *_, item in scored]

    # Apply filters (post-scoring so we can still access all products for facets)
    filtered = apply_filters(
        ranked,
        category=category,
        store=store,
        min_price=min_price,
        max_price=max_price,
        min_discount=min_discount,
        trusted_only=trusted_only,
    )

    # Re-sort after filtering (sort_mode may override smart order)
    if sort_mode != 'smart':
        filtered = sort_results(filtered, sort_mode)
    elif tokens and not str(store or '').strip():
        # One store must not fill the page. The best match still leads;
        # the next stores' matches follow it so a later catalog is visible.
        from services.catalog_snapshot import interleave_by_store

        filtered = interleave_by_store(filtered)

    # Paginate
    result_page = filtered[:limit]

    # Facets from the full result set (before pagination)
    cats_seen: dict[str, int] = {}
    stores_seen: dict[str, int] = {}
    prices: list[float] = []

    for item in filtered:
        cat = str(item.get('categoryGroup') or item.get('category') or '').strip()
        if cat and cat.lower() not in ('general', ''):
            cats_seen[cat] = cats_seen.get(cat, 0) + 1
        st = str(item.get('store') or '').strip()
        if st:
            stores_seen[st] = stores_seen.get(st, 0) + 1
        price = _number(item.get('newPrice') or item.get('price'))
        if price > 0:
            prices.append(price)

    top_categories = sorted(cats_seen, key=lambda c: cats_seen[c], reverse=True)[:10]
    top_stores = sorted(stores_seen, key=lambda s: stores_seen[s], reverse=True)[:10]

    suggestions = build_suggestions(intent, top_categories, top_stores)

    return {
        'ranked_products': result_page,
        'suggestions': suggestions,
        'detectedIntent': intent,
        'filters': {
            'categories': [{'name': c, 'count': cats_seen[c]} for c in top_categories],
            'stores': [{'name': s, 'count': stores_seen[s]} for s in top_stores],
            'priceRange': {
                'min': round(min(prices), 2) if prices else None,
                'max': round(max(prices), 2) if prices else None,
            },
        },
    }
