"""Amounts below are invented to test decisions; none is a real retail quote."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from tools.experiments.ready_to_work import Quote, compare

NOW = datetime(2026, 12, 11, 8, tzinfo=timezone.utc)
PARAMS = dict(model="DHP482", ecosystem="Makita 18V LXT", market="es",
              destination="08001", owned=frozenset(), now=NOW)
SOLO = Quote("solo", "Example A", "DHP482", "Makita 18V LXT", "es", "EUR", "08001",
             frozenset({"tool"}), 10000, 800, 0, True, NOW, "https://example.com/solo")
KIT = replace(SOLO, id="kit", store="Example B", item_cents=18000, shipping_cents=0,
              includes=frozenset({"tool", "battery", "charger"}))
BASKET = replace(KIT, id="basket", item_cents=17000, shipping_cents=1500)


class CompareReadyToWork(TestCase):
    def test_selects_total_not_shelf_price_and_rejects_incomplete(self):
        r = compare([SOLO, KIT, BASKET], **PARAMS)
        self.assertEqual(r.ranked, (("kit", 18000), ("basket", 18500)))
        self.assertEqual(r.cheapest, "kit")
        self.assertEqual(r.excluded, {"solo": "missing_parts"})

    def test_ownership_changes_the_real_answer(self):
        r = compare([SOLO, KIT], **{**PARAMS, "owned": frozenset({"battery", "charger"})})
        self.assertEqual(r.cheapest, "solo")
        self.assertEqual(r.ranked[0], ("solo", 10800))

    def test_missing_shipping_tax_or_stock_does_not_count_as_free(self):
        quotes = [replace(KIT, id="ship", shipping_cents=None),
                  replace(KIT, id="tax", tax_extra_cents=None),
                  replace(KIT, id="stock", in_stock=False)]
        r = compare(quotes, **PARAMS)
        self.assertEqual(r.excluded, {"ship": "unknown_checkout_total",
                                     "tax": "unknown_checkout_total", "stock": "stock_unconfirmed"})

    def test_wrong_platform_destination_currency_or_model_never_matches(self):
        quotes = [replace(KIT, id="wrong-battery", ecosystem="Makita 12V CXT"),
                  replace(KIT, id="wrong-model", model="DHP489"),
                  replace(KIT, id="wrong-destination", destination="35001"),
                  replace(KIT, id="wrong-money", currency="USD")]
        self.assertEqual(len(compare(quotes, **PARAMS).excluded), 4)

    def test_stale_data_one_result_and_ties_do_not_claim_cheapest(self):
        stale = replace(BASKET, checked_at=NOW - timedelta(hours=7))
        self.assertIsNone(compare([KIT, stale], **PARAMS).cheapest)
        tie = replace(BASKET, shipping_cents=1000)
        self.assertIsNone(compare([KIT, tie], **PARAMS).cheapest)
