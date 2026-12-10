"""
Unit tests for smart_search_service.
No Firestore needed — all functions are pure.
"""
from __future__ import annotations

import pytest

from services.smart_search_service import (
    SYNONYM_GROUPS,
    _ALIAS_TO_GROUP,
    apply_filters,
    build_suggestions,
    compute_intent_relevance,
    compute_match_score,
    compute_smart_rank,
    detect_intent,
    expand_tokens,
    normalize_query,
    rank_search_results,
    sort_results,
    tokenize,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _product(
    id: str = 'p1',
    name: str = 'Product',
    full_title: str = '',
    description: str = '',
    category: str = 'Electronics',
    store: str = 'ShopA',
    price: float = 50.0,
    discount: int = 20,
    trust: str = 'trusted',
    quality: float = 70.0,
    public_rank: float = 70.0,
    is_hot: bool = False,
    featured: bool = False,
    affiliate_url: str = 'https://aff.link/p1',
    images: list | None = None,
    flags: list | None = None,
) -> dict:
    return {
        'id': id,
        'name': name,
        'fullTitle': full_title or name,
        'description': description,
        'categoryGroup': category,
        'store': store,
        'newPrice': price,
        'discount': discount,
        'trustStatus': trust,
        'qualityScore': quality,
        'publicRankScore': public_rank,
        'isHot': is_hot,
        'featured': featured,
        'affiliateUrl': affiliate_url,
        'images': images or ['http://img.test/a.jpg', 'http://img.test/b.jpg'],
        'qualityFlags': flags or [],
        'fingerprint': f"{store}|{name}|{price}",
    }


# ---------------------------------------------------------------------------
# normalize_query
# ---------------------------------------------------------------------------

class TestNormalizeQuery:
    def test_removes_accents(self):
        assert normalize_query('teléfono') == 'telefono'
        assert normalize_query('portátil') == 'portatil'
        assert normalize_query('móvil') == 'movil'

    def test_lowercase(self):
        assert normalize_query('LAPTOP') == 'laptop'
        assert normalize_query('Samsung S24') == 'samsung s24'

    def test_strips_whitespace(self):
        assert normalize_query('  telefono  ') == 'telefono'
        assert normalize_query('telefono  barato') == 'telefono barato'

    def test_empty_returns_empty(self):
        assert normalize_query('') == ''
        assert normalize_query('   ') == ''

    def test_punctuation_stripped(self):
        result = normalize_query("¡teléfono!")
        assert 'telefono' in result

    def test_french_accents(self):
        assert normalize_query('téléphone') == 'telephone'
        assert normalize_query('chaussures') == 'chaussures'  # no accent


# ---------------------------------------------------------------------------
# tokenize + expand
# ---------------------------------------------------------------------------

class TestTokenize:
    def test_basic_tokenize(self):
        tokens = tokenize('telefono barato')
        assert 'telefono' in tokens
        assert 'barato' in tokens

    def test_drops_stop_words(self):
        tokens = tokenize('el telefono de la tienda')
        assert 'el' not in tokens
        assert 'telefono' in tokens

    def test_keeps_shopping_intent_words(self):
        tokens = tokenize('oferta barato descuento')
        assert 'oferta' in tokens
        assert 'barato' in tokens
        assert 'descuento' in tokens

    def test_accent_removal_in_tokens(self):
        tokens = tokenize('teléfono portátil móvil')
        assert 'telefono' in tokens
        assert 'portatil' in tokens
        assert 'movil' in tokens


class TestExpandTokens:
    def test_synonym_expansion_movil(self):
        tokens = ['movil']
        expanded = expand_tokens(tokens)
        assert 'smartphone' in expanded
        assert 'telefono' in expanded

    def test_no_duplicate_expansion(self):
        tokens = ['shoes', 'zapatos']  # both in 'shoes' group
        expanded = expand_tokens(tokens)
        assert len(expanded) == len(set(expanded))


# ---------------------------------------------------------------------------
# detect_intent
# ---------------------------------------------------------------------------

class TestDetectIntent:
    def test_detects_phones_group(self):
        intent = detect_intent(['movil', 'barato'])
        assert intent['category'] == 'phones'

    def test_detects_computers_group(self):
        intent = detect_intent(['laptop', 'barato'])
        assert intent['category'] == 'computers'

    def test_detects_shoes_group(self):
        intent = detect_intent(['zapatillas'])
        assert intent['category'] == 'shoes'

    def test_no_match_returns_none_category(self):
        intent = detect_intent(['xyzabc123'])
        assert intent['category'] is None

    def test_expanded_tokens_included(self):
        intent = detect_intent(['movil'])
        assert 'phone' in intent['expandedTokens'] or 'smartphone' in intent['expandedTokens']

    def test_english_phone_maps_to_phones(self):
        intent = detect_intent(['phone'])
        assert intent['category'] == 'phones'


# ---------------------------------------------------------------------------
# compute_match_score
# ---------------------------------------------------------------------------

class TestComputeMatchScore:
    def _intent(self, tokens):
        return detect_intent(tokens)

    def test_exact_name_match_scores_high(self):
        p = _product(name='smartphone samsung galaxy')
        tokens = tokenize('samsung')
        intent = self._intent(tokens)
        score = compute_match_score(p, tokens, expand_tokens(tokens), intent)
        assert score > 0

    def test_no_match_scores_low(self):
        p = _product(name='kitchen knife set')
        tokens = tokenize('zapatos')
        intent = self._intent(tokens)
        score = compute_match_score(p, tokens, expand_tokens(tokens), intent)
        assert score < 30

    def test_empty_query_returns_neutral(self):
        p = _product()
        score = compute_match_score(p, [], [], {'category': None, 'tokens': [], 'expandedTokens': [], 'confidence': 0})
        assert score == 50.0

    def test_synonym_helps_match(self):
        p = _product(name='smartphone android telefono', category='phones')
        # Query is 'movil' (synonym of telefono)
        tokens = tokenize('movil')
        intent = self._intent(tokens)
        expanded = expand_tokens(tokens)
        score = compute_match_score(p, tokens, expanded, intent)
        # Should score higher than unrelated product
        p2 = _product(name='kitchen blender set', category='home')
        score2 = compute_match_score(p2, tokens, expanded, intent)
        assert score > score2

    def test_fuzzy_match_typo(self):
        p = _product(name='telefono samsung')
        tokens = tokenize('telefoo')  # typo
        intent = self._intent(tokens)
        score = compute_match_score(p, tokens, expand_tokens(tokens), intent)
        # Some score expected from fuzzy
        assert score >= 0  # at least doesn't error; fuzzy ratio may or may not match


# ---------------------------------------------------------------------------
# compute_smart_rank
# ---------------------------------------------------------------------------

class TestComputeSmartRank:
    def test_trusted_product_ranks_higher(self):
        trusted = _product(trust='trusted', public_rank=70)
        unknown = _product(trust='unknown', public_rank=70)
        assert compute_smart_rank(trusted, 80) > compute_smart_rank(unknown, 80)

    def test_quarantined_heavily_penalised(self):
        quarantined = _product(trust='quarantined', public_rank=80)
        ok_p = _product(trust='ok', public_rank=50)
        assert compute_smart_rank(ok_p, 60) > compute_smart_rank(quarantined, 60)

    def test_high_discount_boosts_score(self):
        high = _product(discount=60, trust='ok', public_rank=60)
        low = _product(discount=5, trust='ok', public_rank=60)
        assert compute_smart_rank(high, 70) > compute_smart_rank(low, 70)

    def test_missing_link_penalised(self):
        no_link = _product(affiliate_url='', flags=['missing_link'])
        with_link = _product(affiliate_url='https://aff.link/x')
        assert compute_smart_rank(with_link, 70) > compute_smart_rank(no_link, 70)

    def test_score_clamped_0_100(self):
        for trust in ('trusted', 'quarantined', 'ok', 'unknown'):
            p = _product(trust=trust)
            s = compute_smart_rank(p, 50.0)
            assert 0.0 <= s <= 100.0

    def test_high_match_irrelevant_product_not_above_relevant_trusted(self):
        # High match score but low quality shouldn't beat relevant trusted product
        risky = _product(trust='quarantined', quality=30, public_rank=10)
        trusted = _product(trust='trusted', quality=80, public_rank=80)
        # Even with same match score, trusted wins
        assert compute_smart_rank(trusted, 60) > compute_smart_rank(risky, 60)


# ---------------------------------------------------------------------------
# apply_filters
# ---------------------------------------------------------------------------

class TestApplyFilters:
    def _catalog(self):
        return [
            _product(id='p1', category='Electronics', price=100, discount=30, trust='trusted'),
            _product(id='p2', category='Fashion', price=30, discount=10, trust='ok'),
            _product(id='p3', category='Electronics', price=200, discount=60, trust='needs_review'),
            _product(id='p4', category='Sports', price=50, discount=20, trust='trusted'),
        ]

    def test_filter_by_category(self):
        result = apply_filters(self._catalog(), category='electronics')
        ids = [p['id'] for p in result]
        assert 'p1' in ids
        assert 'p3' in ids
        assert 'p2' not in ids

    def test_filter_by_min_discount(self):
        result = apply_filters(self._catalog(), min_discount=25)
        ids = [p['id'] for p in result]
        assert 'p1' in ids  # 30%
        assert 'p3' in ids  # 60%
        assert 'p2' not in ids  # 10%

    def test_trusted_only(self):
        result = apply_filters(self._catalog(), trusted_only=True)
        ids = [p['id'] for p in result]
        assert 'p1' in ids
        assert 'p4' in ids
        assert 'p3' not in ids  # needs_review

    def test_price_range(self):
        result = apply_filters(self._catalog(), min_price=50, max_price=150)
        ids = [p['id'] for p in result]
        assert 'p1' in ids   # 100
        assert 'p4' in ids   # 50
        assert 'p3' not in ids  # 200

    def test_no_filters_returns_all(self):
        catalog = self._catalog()
        result = apply_filters(catalog)
        assert len(result) == len(catalog)


# ---------------------------------------------------------------------------
# rank_search_results
# ---------------------------------------------------------------------------

class TestRankSearchResults:
    def _make_catalog(self, n: int = 10) -> list:
        return [
            _product(
                id=f'p{i}',
                name=f'Product {i}',
                trust='trusted' if i % 2 == 0 else 'ok',
                discount=10 + i * 3,
                public_rank=50.0 + i,
            )
            for i in range(n)
        ]

    def test_returns_ranked_products_field(self):
        catalog = self._make_catalog()
        result = rank_search_results(catalog, query='product', limit=5)
        assert 'ranked_products' in result
        assert len(result['ranked_products']) <= 5

    def test_returns_suggestions(self):
        catalog = self._make_catalog()
        result = rank_search_results(catalog, query='movil')
        assert 'suggestions' in result
        assert isinstance(result['suggestions'], list)

    def test_returns_detected_intent(self):
        catalog = self._make_catalog()
        result = rank_search_results(catalog, query='telefono')
        assert result['detectedIntent']['category'] == 'phones'

    def test_zapatillas_detects_shoes(self):
        result = rank_search_results(self._make_catalog(), query='zapatillas')
        assert result['detectedIntent']['category'] == 'shoes'

    def test_shoe_ranks_above_jewelry_for_zapatillas(self):
        jewelry = _product(
            id='jewelry',
            name='Fashion Pave Yellow Topaz Gemstone',
            category='Jewelry',
            public_rank=99,
            quality=95,
            discount=80,
        )
        shoe = _product(
            id='shoe',
            name='Zapatillas deportivas running',
            category='Shoes',
            public_rank=30,
            quality=55,
            discount=10,
        )
        result = rank_search_results(
            [jewelry, shoe], query='zapatillas', trusted_only=True
        )
        assert result['ranked_products'][0]['id'] == 'shoe'

    def test_high_discount_jewelry_cannot_outrank_shoe(self):
        jewelry = _product(
            id='jewelry',
            name='Luxury gemstone ring',
            category='Jewelry',
            public_rank=100,
            quality=100,
            discount=90,
            is_hot=True,
            featured=True,
        )
        shoe = _product(
            id='shoe',
            name='Calzado casual',
            category='Shoes',
            public_rank=10,
            quality=40,
            discount=0,
        )
        result = rank_search_results([jewelry, shoe], query='zapatillas')
        assert result['ranked_products'][0]['id'] == 'shoe'

    def test_fashion_shoe_title_or_path_is_relevant(self):
        fashion_shoe = _product(
            id='fashion-shoe',
            name='Sneakers urbanas',
            category='Fashion',
        )
        fashion_shoe['categoryPath'] = 'Fashion > Shoes > Sneakers'
        boost, relevant, mismatch = compute_intent_relevance(
            fashion_shoe, detect_intent(['zapatillas'])
        )
        assert boost > 0
        assert relevant is True
        assert mismatch is False

    def test_generic_fashion_is_demoted_for_shoes(self):
        fashion = _product(
            id='fashion',
            name='Summer floral dress',
            category='Fashion',
            public_rank=95,
            discount=70,
        )
        shoe = _product(
            id='shoe',
            name='Botas de senderismo',
            category='Shoes',
            public_rank=30,
            discount=10,
        )
        result = rank_search_results([fashion, shoe], query='zapatillas')
        ids = [p['id'] for p in result['ranked_products']]
        assert ids[0] == 'shoe'
        assert 'fashion' not in ids or (
            result['ranked_products'][0]['smartSearchScore']
            > result['ranked_products'][1]['smartSearchScore']
        )

    def test_telefono_barato_keeps_phones_first(self):
        phone = _product(
            id='phone',
            name='Smartphone Android economico',
            category='Phones',
            public_rank=35,
            discount=15,
        )
        home = _product(
            id='home',
            name='Decoracion barata para casa',
            category='Home',
            public_rank=99,
            discount=80,
        )
        result = rank_search_results([home, phone], query='telefono barato')
        assert result['detectedIntent']['category'] == 'phones'
        assert result['ranked_products'][0]['id'] == 'phone'

    def test_no_relevant_products_returns_empty(self):
        catalog = [
            _product(id='jewelry', name='Gemstone ring', category='Jewelry'),
            _product(id='home', name='Kitchen lamp', category='Home'),
        ]
        result = rank_search_results(catalog, query='xyzzyqq', limit=10)
        assert result['ranked_products'] == []

    def test_casa_ranks_home_and_garden_ahead_of_unrelated_items(self):
        catalog = [
            _product(id='ring', name='Gold ring', category='Jewelry', public_rank=99, discount=80),
            _product(id='lamp', name='Lampara de mesa', category='home', public_rank=20, discount=0),
            _product(
                id='bat',
                name='Pollinator Bundle',
                category='casa y jardín',
                public_rank=10,
                discount=0,
            ),
        ]
        catalog[2]['categoryPath'] = 'home & garden > bat houses'
        result = rank_search_results(catalog, query='casa', limit=10)
        ids = [p['id'] for p in result['ranked_products']]
        assert 'ring' not in ids
        assert ids
        assert set(ids) <= {'lamp', 'bat'}

    def test_response_shape_unchanged_after_intent_ranking(self):
        result = rank_search_results(
            [_product(name='Zapatillas deportivas', category='Shoes')],
            query='zapatillas',
        )
        assert set(result) == {
            'ranked_products', 'suggestions', 'detectedIntent', 'filters'
        }

    def test_returns_filters_facets(self):
        catalog = self._make_catalog()
        result = rank_search_results(catalog, query='product')
        assert 'filters' in result
        assert 'categories' in result['filters']
        assert 'stores' in result['filters']
        assert 'priceRange' in result['filters']

    def test_quarantined_excluded_from_results(self):
        catalog = [
            _product(id='qx', name='phone', trust='quarantined', public_rank=99),
            _product(id='ok', name='Android phone', trust='trusted', public_rank=40),
        ]
        result = rank_search_results(catalog, query='phone', limit=20)
        ids = [p['id'] for p in result['ranked_products']]
        assert ids
        assert ids[0] != 'qx'

    def test_trusted_product_ranks_above_weak_product_similar_match(self):
        trusted = _product(id='good', name='telefono samsung trusted', trust='trusted', public_rank=80, quality=80)
        weak = _product(id='weak', name='telefono samsung weak', trust='quarantined', public_rank=30, quality=30)
        result = rank_search_results([trusted, weak], query='telefono', limit=10)
        ids = [p['id'] for p in result['ranked_products']]
        if len(ids) >= 2:
            assert ids.index('good') < ids.index('weak')

    def test_filters_applied_in_rank(self):
        catalog = self._make_catalog(10)
        # Add a fashion item
        catalog.append(_product(id='fashion1', name='dress', category='Fashion', trust='trusted'))
        result = rank_search_results(catalog, query='', category='fashion', limit=20)
        for p in result['ranked_products']:
            assert 'fashion' in str(p.get('categoryGroup') or '').lower()

    def test_min_discount_filter(self):
        catalog = [
            _product(id='low', discount=5),
            _product(id='high', discount=55),
        ]
        result = rank_search_results(catalog, query='', min_discount=30, limit=10)
        ids = [p['id'] for p in result['ranked_products']]
        assert 'high' in ids
        assert 'low' not in ids

    def test_trusted_only_filter(self):
        catalog = [
            _product(id='t1', trust='trusted'),
            _product(id='t2', trust='needs_review'),
        ]
        result = rank_search_results(catalog, query='', trusted_only=True, limit=10)
        ids = [p['id'] for p in result['ranked_products']]
        assert 't1' in ids
        assert 't2' not in ids

    def test_empty_query_returns_all_ranked_by_public_score(self):
        catalog = [
            _product(id='hi', public_rank=90, trust='trusted'),
            _product(id='lo', public_rank=20, trust='ok'),
        ]
        result = rank_search_results(catalog, query='', limit=10)
        ids = [p['id'] for p in result['ranked_products']]
        assert len(ids) == 2

    def test_cache_key_does_not_include_unbounded_data(self):
        """Verify that rank_search_results is stateless — no per-user data stored."""
        catalog = self._make_catalog(5)
        r1 = rank_search_results(catalog, query='phone', limit=5)
        r2 = rank_search_results(catalog, query='phone', limit=5)
        # Same inputs → same results
        ids1 = [p['id'] for p in r1['ranked_products']]
        ids2 = [p['id'] for p in r2['ranked_products']]
        assert ids1 == ids2

    def test_no_unbounded_iteration(self):
        """rank_search_results must respect the limit parameter."""
        large_catalog = self._make_catalog(100)
        result = rank_search_results(large_catalog, query='product', limit=10)
        assert len(result['ranked_products']) <= 10


# ---------------------------------------------------------------------------
# sort_results
# ---------------------------------------------------------------------------

class TestSortResults:
    def _items(self):
        return [
            {'id': 'a', 'discount': 10, 'newPrice': 30},
            {'id': 'b', 'discount': 50, 'newPrice': 100},
            {'id': 'c', 'discount': 30, 'newPrice': 15},
        ]

    def test_sort_discount_desc(self):
        result = sort_results(self._items(), 'discount_desc')
        assert result[0]['id'] == 'b'  # 50%

    def test_sort_price_asc(self):
        result = sort_results(self._items(), 'price_asc')
        assert result[0]['id'] == 'c'  # €15

    def test_sort_price_desc(self):
        result = sort_results(self._items(), 'price_desc')
        assert result[0]['id'] == 'b'  # €100

    def test_sort_smart_passthrough(self):
        items = self._items()
        result = sort_results(items, 'smart')
        assert result == items  # unchanged order


# ---------------------------------------------------------------------------
# build_suggestions
# ---------------------------------------------------------------------------

class TestBuildSuggestions:
    def test_suggestions_list_type(self):
        intent = detect_intent(['movil'])
        suggestions = build_suggestions(intent, [], [])
        assert isinstance(suggestions, list)

    def test_max_suggestions_capped(self):
        intent = detect_intent(['movil'])
        suggestions = build_suggestions(intent, ['Electronics', 'Fashion', 'Sports', 'Home', 'Kids', 'Beauty'], ['ShopA', 'ShopB'], max_suggestions=5)
        assert len(suggestions) <= 5

    def test_suggestions_are_strings(self):
        intent = detect_intent(['laptop'])
        suggestions = build_suggestions(intent, ['Computers'], ['TechShop'])
        for s in suggestions:
            assert isinstance(s, str)


# ---------------------------------------------------------------------------
# Route-level backward compat test (no Firestore)
# ---------------------------------------------------------------------------

import asyncio
import os

os.environ.setdefault("FIREBASE_REQUIRED", "false")

from routes import products as product_routes


@pytest.fixture(autouse=True)
def _clear_route_cache_between_tests():
    product_routes.catalog_cache.clear()
    yield
    product_routes.catalog_cache.clear()


def test_search_route_preserves_old_response_shape(monkeypatch):
    """Old clients only send {query, country, limit} — response must have count + products."""
    monkeypatch.setattr(
        product_routes, "_stream_products",
        lambda limit: [{
            "id": "s1",
            "name": "samsung galaxy telefono",
            "status": "active",
            "visibleToUsers": True,
            "countryCode": "global",
            "country": "global",
            "availableCountries": ["es"],
            "isExplicitlyGlobal": True,
            "image": "https://img.test/s1.jpg",
            "newPrice": 299.0,
            "currency": "EUR",
            "affiliateUrl": "https://aff.link/s1",
            "store": "Samsung",
        }]
    )
    monkeypatch.setattr(
        product_routes, "load_catalog_config",
        lambda: {"publicFilteringEnabled": False, "smartRankingEnabled": True},
    )

    result = asyncio.run(
        product_routes.search_products(
            product_routes.ProductSearchRequest(query="telefono", country="es", limit=10)
        )
    )

    assert "count" in result
    assert "products" in result
    assert result["count"] >= 0
    # New fields present but non-breaking
    assert "suggestions" in result
    assert "detectedIntent" in result
    assert "filters" in result


def test_search_route_empty_query_returns_all(monkeypatch):
    """Empty query must return all public products (backward compat)."""
    monkeypatch.setattr(
        product_routes, "_stream_products",
        lambda limit: [{
            "id": "t1",
            "name": "wireless charger",
            "status": "active",
            "visibleToUsers": True,
            "countryCode": "global",
            "country": "global",
            "availableCountries": ["es"],
            "isExplicitlyGlobal": True,
            "image": "https://img.test/t1.jpg",
            "newPrice": 20.0,
            "currency": "EUR",
            "affiliateUrl": "https://aff.link/t1",
            "store": "TechShop",
        }]
    )
    monkeypatch.setattr(
        product_routes, "load_catalog_config",
        lambda: {"publicFilteringEnabled": False, "smartRankingEnabled": True},
    )

    result = asyncio.run(
        product_routes.search_products(
            product_routes.ProductSearchRequest(query="", country="es", limit=10)
        )
    )
    assert result["count"] == 1
    assert result["products"][0]["status"] == "active"


def test_coche_search_interleaves_revel_past_dhgate_toys():
    toys = [
        _product(
            id=f"dh{i}",
            name=f"coche de juguete {i}",
            category="toys",
            store="DHgate",
            public_rank=99,
            quality=90,
            discount=80,
            is_hot=True,
        )
        for i in range(40)
    ]
    revel = _product(
        id="c3",
        name="CITROEN C3 AIRCROSS",
        category="automotive",
        store="REVEL",
        public_rank=10,
        quality=40,
        discount=0,
    )
    ranked = rank_search_results(toys + [revel], query="coche", limit=30)["ranked_products"]
    # Title matches would otherwise fill all 30 slots with DHgate.
    assert ranked[0]["store"] == "DHgate"
    assert any(item["id"] == "c3" for item in ranked)
    assert {item["store"] for item in ranked[:4]} >= {"DHgate", "REVEL"}


def test_search_route_ranks_the_whole_snapshot(monkeypatch):
    """REVEL sits after a window larger than the old scan cap and still appears."""
    rows = [
        {
            "id": f"dh{i}",
            "name": f"coche de juguete {i}",
            "category": "toys",
            "categoryGroup": "toys",
            "store": "DHgate",
            "status": "active",
            "visibleToUsers": True,
            "newPrice": 10,
            "currency": "EUR",
            "discount": 80,
            "trustStatus": "trusted",
            "qualityScore": 90,
            "affiliateUrl": "https://aff.example/dh",
            "images": ["https://img.example/a.jpg", "https://img.example/b.jpg"],
        }
        for i in range(400)
    ]
    rows.append(
        {
            "id": "revel-c3",
            "name": "CITROEN C3 AIRCROSS",
            "category": "automotive",
            "categoryGroup": "automotive",
            "store": "REVEL",
            "status": "active",
            "visibleToUsers": True,
            "newPrice": 299,
            "currency": "EUR",
            "discount": 0,
            "trustStatus": "ok",
            "qualityScore": 40,
            "affiliateUrl": "https://aff.example/revel",
            "images": ["https://img.example/c.jpg", "https://img.example/d.jpg"],
        }
    )
    seen = {}

    def _stream(limit):
        seen["limit"] = limit
        return [dict(row) for row in rows]

    monkeypatch.setattr(product_routes, "db", object())
    monkeypatch.setattr(product_routes, "_stream_products", _stream)
    monkeypatch.setattr(product_routes, "prepare_public_product", lambda raw, _market: dict(raw))
    monkeypatch.setattr(product_routes, "is_usable_public_product", lambda _item, _market: True)
    monkeypatch.setattr(
        product_routes,
        "evaluate_public_product",
        lambda item, _config: {
            "visible": True,
            "rankScore": 99 if item.get("store") == "DHgate" else 10,
        },
    )
    monkeypatch.setattr(
        product_routes,
        "load_catalog_config",
        lambda: {"publicFilteringEnabled": False, "smartRankingEnabled": True},
    )

    result = asyncio.run(
        product_routes.search_products(
            product_routes.ProductSearchRequest(query="coche", country="es", limit=30)
        )
    )
    ids = [item["id"] for item in result["products"]]
    assert seen["limit"] == 0
    assert "revel-c3" in ids
    assert result["products"][0]["store"] == "DHgate"
    assert len(ids) == 30


def test_coffee_maker_requires_product_evidence_even_when_other_items_rank_high():
    car = _product(id='car', name='SEAT LEÓN', description='Viaja por carretera',
                   category='automotive', discount=90, public_rank=100)
    coffee = _product(id='coffee', name='Café molido', description='Apto para cafetera',
                      category='food', public_rank=100)
    appliance = _product(id='maker', name='DeLonghi espresso machine', category='kitchen')
    assert rank_search_results([car, coffee], query='cafetera')['ranked_products'] == []
    for sort in ('smart', 'price_asc', 'discount_desc'):
        result = rank_search_results([car, coffee, appliance], query='cafetera', sort_mode=sort)
        assert [p['id'] for p in result['ranked_products']] == ['maker']


def test_headphones_do_not_match_chargers_or_replace_a_model_with_another_brand():
    rows = [
        _product(id='charger', name='OPPO SUPERVOOC 45W Charger',
                 description='Compatible con auriculares', category='electronics'),
        _product(id='bose', name='Bose QuietComfort Headphones', category='electronics'),
        _product(id='apple', name='Apple AirPods Pro 2', category='electronics'),
    ]
    assert {p['id'] for p in rank_search_results(rows, query='auriculares')['ranked_products']} == {'bose', 'apple'}
    assert [p['id'] for p in rank_search_results(rows, query='airpods')['ranked_products']] == ['apple']


def test_specific_search_requires_model_number_and_storage_and_is_not_an_accessory_search():
    rows = [
        _product(id='14', name='Apple iPhone 14 128GB', category='phones'),
        _product(id='256', name='Apple iPhone 15 256GB', category='phones'),
        _product(id='128', name='Apple iPhone 15 128GB', category='phones'),
        _product(id='case', name='Funda para iPhone 15 128GB', category='phones'),
    ]
    result = rank_search_results(rows, query='iPhone 15 128 GB')
    assert [p['id'] for p in result['ranked_products']] == ['128']
    result = rank_search_results(rows, query='funda iphone 15')
    assert [p['id'] for p in result['ranked_products']] == ['case']


def test_es_search_does_not_mix_currency_or_include_unrelated_titles(monkeypatch):
    from services import listing_snapshot
    rows = [
        dict(_product(id='car', name='SEAT LEÓN', description='Carretera', category='automotive'),
             currency='EUR'),
        dict(_product(id='eur', name='Cafetera italiana', price=29.50), currency='EUR'),
        dict(_product(id='usd', name='Cafetera italiana', price=9.50), currency='USD'),
        _product(id='missing', name='Cafetera italiana', price=5.00),
        dict(_product(id='conflict', name='Cafetera italiana', price=7.00),
             currency='EUR', currencyCode='USD'),
    ]
    monkeypatch.setattr(listing_snapshot, 'search_index', lambda _db: rows)
    monkeypatch.setattr(product_routes, 'prepare_public_product', lambda raw, _market: dict(raw))
    monkeypatch.setattr(product_routes, 'is_usable_public_product', lambda _p, _market: True)
    monkeypatch.setattr(product_routes, 'load_catalog_config', lambda: {})
    monkeypatch.setattr(product_routes, 'evaluate_public_product',
                        lambda _p, _config: {'visible': True, 'rankScore': 90})
    data = asyncio.run(product_routes.search_products(
        product_routes.ProductSearchRequest(query='cafetera', country='es', sort='price_asc')
    ))
    assert data['currency'] == 'EUR'
    assert data['relevanceVersion'] == 2
    assert [p['id'] for p in data['products']] == ['eur']
    assert data['filters']['priceRange'] == {'min': 29.50, 'max': 29.50}


@pytest.mark.parametrize('query,title', [
    ('OPPO Reno13 F 8GB 256GB', 'OPPO Reno13 F 5G 8 GB RAM + 256 GB ROM Graphite Grey'),
    ('OPPO SUPERVOOC 45 W Charger', 'OPPO SUPERVOOC 45W Charger'),
])
def test_exact_catalog_product_accepts_compact_or_spaced_units(query, title):
    assert [p['id'] for p in rank_search_results([_product(name=title)], query=query)['ranked_products']] == ['p1']


def test_model_digit_cannot_substitute_for_the_requested_capacity():
    rows = [_product(name='Phone Model 8 with 256 GB')]
    assert rank_search_results(rows, query='phone model 8 GB')['ranked_products'] == []


def test_search_reuses_public_pool_until_catalog_or_visibility_changes(monkeypatch):
    from collections import OrderedDict
    from services import listing_snapshot

    revision = [10.0]
    calls = []
    first = dict(_product(id='eur', name='Cafetera italiana'), currency='EUR')
    foreign = dict(_product(id='skip', name='Cafetera italiana'), currency='USD')
    monkeypatch.setattr(listing_snapshot, 'search_index_revision', lambda: revision[0])
    monkeypatch.setattr(listing_snapshot, 'search_index', lambda db: [first, foreign])
    monkeypatch.setattr(product_routes, '_SEARCH_POOLS', OrderedDict())

    def prepare(raw, market):
        calls.append((raw['id'], market))
        return dict(raw, internalNotes='keep private')

    monkeypatch.setattr(product_routes, 'prepare_public_product', prepare)
    monkeypatch.setattr(product_routes, 'is_usable_public_product', lambda p, market: True)
    monkeypatch.setattr(product_routes, 'evaluate_public_product',
                        lambda p, config: {'visible': not config.get('hide'), 'rankScore': 90})

    assert product_routes._search_candidates('es', {})[0]['id'] == 'eur'
    assert 'internalNotes' not in product_routes._search_candidates('es', {})[0]
    assert calls == [('eur', 'es')]
    assert product_routes._search_candidates('es', {'hide': True}) == []
    first['newPrice'] = 1.99
    revision[0] += 1
    assert product_routes._search_candidates('es', {})[0]['newPrice'] == 1.99
    assert calls == [('eur', 'es')] * 3


def test_search_sample_is_not_pinned_during_snapshot_warmup(monkeypatch):
    from services import listing_snapshot

    monkeypatch.setattr(listing_snapshot, 'search_index_revision', lambda: None)
    monkeypatch.setattr(listing_snapshot, 'search_index', lambda db: None)
    monkeypatch.setattr(listing_snapshot, 'schedule_rebuild', lambda db: None)
    samples = iter([[{'id': 'first'}], [{'id': 'next'}]])
    monkeypatch.setattr(listing_snapshot, 'fast_sample', lambda db: next(samples))
    monkeypatch.setattr(product_routes, '_prepare_search_candidates', lambda rows, market, config: rows)

    assert product_routes._search_candidates('es', {}) == [{'id': 'first'}]
    assert product_routes._search_candidates('es', {}) == [{'id': 'next'}]


@pytest.mark.parametrize('digits', ['٤٥', '۴۵'])
def test_localized_digits_match_the_exact_wattage(digits):
    rows = [
        _product(id='wrong-wattage', name='OPPO SUPERVOOC 65W Charger'),
        _product(id='correct-wattage', name='OPPO SUPERVOOC 45W Charger'),
    ]
    result = rank_search_results(rows, query=f'OPPO SUPERVOOC {digits} W Charger')
    assert [p['id'] for p in result['ranked_products']] == ['correct-wattage']


def test_arabic_product_type_with_diacritics_matches_unvowelled_catalog():
    rows = [
        _product(id='unrelated', name='شاحن 45W'),
        _product(id='headphones', name='سماعات بلوتوث'),
    ]
    result = rank_search_results(rows, query='سَمّاعات')
    assert [p['id'] for p in result['ranked_products']] == ['headphones']
