import unittest
from pathlib import Path

from facts import verify_claims, review_claim
from policy import decide
from product_match import matches_product
from profiles import load_context
from sources import SourceSnapshot, fragments


class FactRetentionTests(unittest.TestCase):
    def setUp(self):
        self.ctx = load_context("demo-led", "compact", "brand_distribution",
                                directory=Path(__file__).resolve().parents[1] / "profiles")

    def verify(self, text, predicate, obj, *, title=False, subject=None, **qualifiers):
        source = SourceSnapshot.from_page("buyer.test", None, "https://buyer.test/catalog",
                                          text if title else "", "" if title else text)
        spans = fragments([source])
        raw = {"fragment_id": spans[0].fragment_id, "predicate": predicate, "object": obj,
               "subject": subject or {"kind": "site_operator"}, **qualifiers}
        claims, rejected = verify_claims("buyer.test", [source], spans, [raw])
        self.assertFalse(rejected)
        self.assertEqual(claims[0].original_proposal, raw)
        return claims[0]

    def test_separate_missing_qualifiers_and_identity(self):
        claim = self.verify("Shop portable meters", "lists_product", "meters", title=True, product="multimeter")
        self.assertEqual((claim.semantic_status, claim.product, claim.scope_status["product"]),
                         ("supported", "", "unlocated"))
        unknown = self.verify("Portable meters", "lists_product", "meters", title=True,
                              subject={"kind":"site_operator", "name":"Unseen"}, product="multimeter")
        self.assertTrue(unknown.core_supported)
        self.assertEqual((unknown.subject.kind, unknown.applicable, unknown.semantic_status),
                         ("unknown", False, "needs_review"))
        mentioned = self.verify("History of meters", "lists_product", "meters", title=True, product="multimeter")
        self.assertEqual(mentioned.semantic_status, "needs_review")
        malformed = self.verify("Shop portable meters", "lists_product", "meters", title=True, brand=["unknown"])
        self.assertEqual((malformed.semantic_status, malformed.scope_status["brand"]), ("supported", "invalid_type"))

    def test_directory_title_cannot_verify_listed_product_for_publisher(self):
        source = SourceSnapshot(candidate_id="trade.test", kind="search", original_url="https://trade.test/",
                                observed_at=None, title="Supplier directory for flow meters", text="")
        spans = fragments([source])
        raw = dict(predicate="lists_product", object="flow meters", subject={"kind":"site_operator"},
                   fragment_id=spans[0].fragment_id)
        claims, rejected = verify_claims("trade.test", [source], spans, [raw])
        self.assertFalse(rejected)
        self.assertTrue(claims[0].located)
        self.assertFalse(claims[0].applicable)
        self.assertEqual(claims[0].semantic_status, "needs_review")

    def test_unverified_scope_cannot_widen_a_purchase_relation(self):
        claim = self.verify("We import switches.", "purchases_goods", "switches", market="Germany")
        self.assertTrue(claim.core_supported)
        self.assertEqual(claim.semantic_status, "needs_review")
        with self.assertRaises(ValueError):
            review_claim(claim, "analyst", supported=True)
        other = self.verify("We import switches; the German office serves France.",
                            "purchases_goods", "switches", market="France")
        self.assertEqual((other.scope_status["market"], other.semantic_status), ("unconfirmed", "needs_review"))

    def test_affirmative_first_party_shipping_only(self):
        text = "] ◆ Free shipping within Germany — EU shipping from €19"
        claim = self.verify(text, "ships_to", "Germany", market="Germany")
        self.assertEqual(claim.semantic_status, "supported")
        a, b = claim.relation_offsets
        self.assertEqual(text[a:b], "Free shipping within Germany")
        for text in ("Our partners ship to Germany", "We do not ship to Germany", "Delivery to Germany only for samples",
                     "Germany | Contact us", "We ship to Germany — suspended", "We may ship to Germany",
                     "We ship to Germany — for sample orders"):
            with self.subTest(text=text):
                self.assertEqual(self.verify(text, "ships_to", "Germany").semantic_status, "needs_review")
        self.assertEqual(self.verify("Menu | Shipping | We ship to Germany", "ships_to", "Germany").semantic_status,
                         "supported")

    def test_aliases_local_reordering_and_category_independent_of_specs(self):
        profile = self.ctx.product.model_copy(update={"name":"industrial sensor", "keywords":["IR sensor", "capteur optique"],
                                                     "aliases":["optical detector", "optischer Sensor"]})
        ctx = self.ctx.model_copy(update={"product":profile})
        for name in ("Capteur IR optique", "Sensor IR", "optischer Sensor", "optical detectors"):
            self.assertTrue(matches_product(ctx, name), name)
        for name in ("capteur pour un viseur optique", "capteur, optique", "sensorium IR", "9 W 3000 K"):
            self.assertFalse(matches_product(ctx, name), name)

    def test_specified_product_can_request_channel_evidence_only(self):
        for title, action in (("Spot LED encastré 9W 3000K", "check_channel"),
                              ("Spot LED encastré 19W 3000K", "hold"),
                              ("Spot LED encastré 9W", "hold"), ("Spot encastré 9W, other bulbs 3000K", "hold"),
                              ("Unrelated device 9W 3000K", "hold")):
            c = self.verify(title, "lists_product", title, title=True)
            decision = decide(self.ctx, "buyer.test", [c])
            self.assertEqual((decision.label, decision.next_action), ("unsure", action))
            self.assertIn("channel", decision.gaps)
            self.assertIn("market", decision.gaps)
