import json
import unittest
from pathlib import Path

from product_match import product_match
from profiles import load_context
from screening import prepare
from sources import SearchHit


class ProductInputTests(unittest.TestCase):
    def setUp(self):
        directory = Path(__file__).resolve().parents[1] / "profiles"
        self.tents = load_context("demo-tents", "compact", "oem", directory)
        self.led = load_context("demo-led", "compact", "brand_distribution", directory)

    def test_category_series_and_literal_specs_are_distinct(self):
        for phrase in ("Trekkingzelte", "tentes de randonnée", "backpacking tents"):
            self.assertEqual(product_match(self.tents, phrase).level, "series")
        self.assertEqual(product_match(self.tents, "inflatable tents").level, "category_only")
        broad = product_match(self.tents, "inflatable tent 1.8 kg")
        self.assertEqual((broad.level, broad.specifications), ("category_only", ["重量"]))
        self.assertEqual(product_match(self.tents, "Voyager 3 Exp").level, "no_catalogue_term")
        self.assertEqual(product_match(self.tents, "Trekkingzelt 1,8 kg").specifications, ["重量"])
        for phrase in ("spots LED encastrables 9W 3000K", "Einbaustrahler 9 W 3000 K",
                       "Downlight LED 9 W 3000 K"):
            self.assertEqual(product_match(self.led, phrase).specifications, ["功率", "色温"])

    def test_words_outside_one_product_phrase_do_not_certify_a_series_or_specs(self):
        for phrase in ("Spots pour rails, boîtier encastrable", "9W 3000K", "spot encastrable de sol 9W 3000K"):
            self.assertEqual(product_match(self.led, phrase).level, "no_catalogue_term")
        self.assertEqual(product_match(self.led, "Spot encastrable 19W, ampoule 9W 3000K").specifications, [])
        self.assertEqual(product_match(self.led, "Spot encastrable 9W / autre spot encastrable 3000K").specifications,
                         ["功率"])

    def test_all_hits_compete_for_a_fixed_budget_with_original_offsets(self):
        hits = [SearchHit(url=f"https://unit.example/{i}", title=f"Spot encastrable {i}",
                          snippet="Catalogue. " * 45) for i in range(3)]
        hits.append(SearchHit(url="https://unit.example/trade", title="Contacts",
                              snippet="Intro. " * 55 + "Nous assurons la distribution en France.",
                              query="QUERY_ONLY_COUNTRY", target_market="QUERY_ONLY_MARKET"))
        hits.append(SearchHit(url="https://unit.example/brands", title="Trade wholesaler of independent brands.",
                              snippet="Catalogue."))
        row = {"domain": "unit.example", "search_hits": hits}
        inputs, wire = prepare([row], self.led)
        record, = json.loads(wire)
        self.assertEqual(prepare([row], self.led)[1], wire)
        self.assertLessEqual(len(record["sources"]), 3)
        self.assertIn("independent brands", wire)
        self.assertIn("distribution en France", wire)
        self.assertIn("Spot encastrable", wire)
        self.assertNotIn("QUERY_ONLY", wire)
        sources, spans = inputs[row["domain"]]
        self.assertEqual(len(sources), len(hits))
        for f in spans:
            original = next(s for s in sources if s.source_id == f.source_id)
            self.assertEqual(f.text, getattr(original, f.field)[f.start:f.end])
        self.assertGreater(next(f.start for f in spans if "en France" in f.text), 300)

    def test_long_navigation_does_not_hide_downstream_portal_or_shipping_qualifier(self):
        row = {"domain": "unit.example", "title": "Inflatable tents", "snippet":
               "Distributor Portal   + Store   + Menu   + Back   " * 15 +
               "◆  Free shipping within Germany except for islands."}
        _, wire = prepare([row], self.tents)
        self.assertIn("Distributor Portal", wire)
        self.assertIn("Free shipping within Germany except for islands.", wire)
        self.assertIn("Inflatable tents", wire)
