# ALVENOOK: Ready-to-work comparison
Status: private decision prototype, not an app feature. No mock prices in public feeds.

**One job:** “Which exact option gets me working for the least total cost, using the equipment I already own?” Open it from an existing barcode or model result, not a new app tab. Start with cordless tools in Spain. Expansion to the US depends on separate authorized USD feeds and delivery data.

## Competitive baseline
- [idealo's Makita DHP482 results](https://www.idealo.es/precios/5432931/makita-dhp482.html) already expose body and kit variants; [idealo's FAQ](https://www.idealo.es/magazin/e-commerce/faqs-idealo) covers stock, retailer price and delivery. A list of variants, price history and a shipping column are not a competitive moat.
- [Chollometro](https://www.chollometro.com/p%C3%A1gina/faqs) already offers community votes and alerts. [Keepa](https://keepa.com/) already provides Amazon histories and alerts.
- Our hypothesis is a shorter buying decision, not a bigger catalogue. For a known exact model: show what the offer includes, ask if the buyer has a compatible battery and charger, and compare the total for a usable setup with a traceable seller quote. Do not claim competitors cannot support this or that ALVENOOK already wins.

## Evidence and gate
[Makita Spain's DHP482Z sheet](https://www.makita.es/data/sr/productinfo/generated/dhp482z_3.pdf) confirms the basic model excludes battery, charger and case. A kit and a body-only listing must never be treated as interchangeable prices. Battery compatibility must come from the manufacturer for the exact tool, battery and charger, not the voltage, seller title or an AI guess. For launch, pin the exact GTIN or manufacturer SKU and verify region, condition, pack contents, shipping, tax and stock. Record any meaningful kit extras such as a second battery or case rather than hiding them.

Before wiring the prototype into a release: audit 20 models against at least two authorized merchants in Spain. Recheck the checkout total, package contents and destination in each comparison; report both accuracy and the share of cases with two verified options. If the total can't be checked, say what's missing, don't substitute zero or mark a winner. Test the same shopping tasks on idealo and ALVENOOK with/without an owned compatible kit; qualify any “faster” or “better” claim with those results. Keep credentials and spending out of the pilot. No public changes until this is reviewed.

Run the five offline tests from repo root: `python3 -m unittest -v tools.experiments.test_ready_to_work`. Amounts in tests are scenarios, not merchant quotes.
