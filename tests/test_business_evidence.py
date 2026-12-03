import unittest

from facts import verify_claims
from sources import Fragment, SourceSnapshot


class BusinessEvidenceTests(unittest.TestCase):
    def claim(self, text, pred, obj, subject=None, **scope):
        source = SourceSnapshot.from_page("exemple.fr", None, "https://exemple.fr/catalogue", "", text)
        span = Fragment(source_id=source.source_id, fragment_id=f"{source.source_id}:text:0", start=0,
                        end=len(text), text=text, field="text")
        proposal = dict(subject=subject or {"kind":"site_operator"}, predicate=pred, object=obj,
                        fragment_id=span.fragment_id, **scope)
        claims, rejected = verify_claims("exemple.fr", [source], [span], [proposal])
        self.assertFalse(rejected)
        self.assertEqual(claims[0].original_proposal, proposal)
        return claims[0]

    def test_operating_market_distinct_from_delivery(self):
        text = "Nous distribuons nos produits en France et en Belgique."
        for proposed in ("operates_in", "ships_to"):
            c = self.claim(text, proposed, "France et en Belgique", market="France")
            self.assertEqual((c.semantic_status, c.predicate, c.market), ("supported", "operates_in", "France"))
            self.assertEqual(c.evidence_basis, "source_statement")
            self.assertIsNone(c.relation_offsets)
        for text in ("Nos partenaires distribuent en France.", "Nous ne distribuons pas nos produits en France.",
                     "Nous distribuons nos produits en France sauf en Corse.", "Livraison en France."):
            self.assertEqual(self.claim(text,"operates_in","France").semantic_status, "needs_review")
        self.assertEqual(self.claim("Nous distribuons nos produits en ligne.", "operates_in", "ligne").semantic_status,
                         "needs_review")

    def test_first_party_identity_and_product_with_punctuation(self):
        for text, pred, obj in [
            ("# Exemple est un grossiste.", "operates_as", "grossiste"),
            ("Exemple, votre fabricant.", "operates_as", "votre fabricant"),
            ("Wir sind ein Hersteller.", "operates_as", "Hersteller"),
            ("Wir stellen Sensoren her.", "manufactures", "Sensoren"),
            ("Nous fournissons des capteurs.", "offers_product", "capteurs"),
            ("Modules, capteurs, supports : vous trouvez chez nous tous les composants.", "lists_product", "capteurs"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.claim(text,pred,obj).semantic_status, "supported")
        for text in ("Autre est un grossiste.", "Exemple était un grossiste.", "Exemple n’est pas un grossiste."):
            self.assertEqual(self.claim(text,"operates_as","grossiste").semantic_status, "needs_review")
        c = self.claim("Nous fournissons des modules.", "offers_product", "modules",
                       subject={"kind":"named_company", "name":"Autre"})
        self.assertFalse(c.applicable)
        role = "votre fabricant et vendeur de capteurs pour distributeurs"
        self.assertEqual(self.claim("Exemple, " + role, "operates_as", role).stated_roles, ["manufacturer","seller"])
        self.assertEqual(self.claim("Der Sensorspezialist seit 1995.", "operates_as",
                                    "Der Sensorspezialist seit 1995").semantic_status, "needs_review")

    def test_direction_and_mandatory_qualifiers(self):
        text = "Les marques que vous retrouverez sur Exemple sont Alpha et Beta."
        c = self.claim(text, "resells_brands", "Alpha et Beta")
        self.assertEqual((c.predicate,c.semantic_status), ("carries_brands","supported"))
        self.assertEqual(self.claim(text,"purchases_goods","Alpha et Beta").semantic_status, "needs_review")
        for text, pred, obj in [
            ("Jetzt Händler werden!", "recruits_dealers", "Jetzt Händler werden"),
            ("Wir lassen Sensoren extern fertigen.", "commissions_manufacture", "Sensoren"),
            ("Nous confions la fabrication de modules à une usine externe.", "commissions_manufacture", "modules"),
            ("Nous achetons des modules.", "purchases_goods", "modules"),
        ]:
            self.assertEqual(self.claim(text,pred,obj).semantic_status, "supported")
        for text, pred, obj in [
            ("Unser Händlershop", "recruits_dealers", "Händlershop"),
            ("Wir stellen Sensoren her.", "commissions_manufacture", "Sensoren"),
            ("Wir lassen keine Sensoren extern fertigen.", "commissions_manufacture", "Sensoren"),
            ("Nos revendeurs achètent des modules.", "purchases_goods", "modules"),
        ]:
            self.assertEqual(self.claim(text,pred,obj).semantic_status, "needs_review")
        c = self.claim("Nous achetons des modules.", "purchases_goods","modules", market="France")
        self.assertEqual(c.semantic_status, "needs_review")
