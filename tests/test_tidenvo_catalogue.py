import hashlib
import os
import random
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path

from mail_drafts import approved_wording, brief_for
from profiles import MailProfile, read_mail_profile, save_mail_profile

DIRECTORY = Path(__file__).resolve().parents[1] / "profiles" / "tidenvo"


class TidenvoCatalogueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = MailProfile.model_validate_json((DIRECTORY / "catalogue.json").read_bytes())
        cls.catalogue = cls.profile.catalogue
        cls.models = cls.catalogue.models

    def test_versions_model_identity_and_unknowns(self):
        self.assertEqual(self.profile.supplier_id, "tidenvo")
        self.assertFalse(self.profile.test_profile)
        self.assertEqual(self.catalogue.pages,24)
        self.assertEqual(set(self.models), {f"td-pc{i}" for i in (101,102,103,104,105,106,201,301,302,401,402,403,501)} | {"td-ps101"})
        self.assertEqual({m.series for m in self.models.values()},
                         {"TD-PC100 Series","TD-PC200","TD-PC300","TD-PS100","TD-PC400 Series","TD-PC501"})
        identity={f.field:f.value for f in self.profile.facts}
        self.assertEqual(set(identity), {"company","brand","business","published_email","published_whatsapp"})
        self.assertEqual(hashlib.sha256(identity["published_email"].encode()).hexdigest(),
                         "aee353daa2143858b32290a742c5ce7c91a189069c09e384eb28e7fcc4b694e8")
        self.assertEqual(hashlib.sha256(identity["published_whatsapp"].encode()).hexdigest(),
                         "199c737700200a87316cdfb2ba72e5fe4a363d162ccf52d29e45e54a4418fdd8")
        self.assertIn("OEM", self.catalogue.unknowns)
        with closing(sqlite3.connect(":memory:")) as db, db:
            self.assertEqual(save_mail_profile(db,self.profile,0),1)
            self.assertEqual(save_mail_profile(db,self.profile,1),1)
            self.assertEqual(read_mail_profile(db,"tidenvo"),(1,self.profile))
            self.assertEqual(read_mail_profile(db,"demo-tents")[0],0)

    def test_power_and_connectivity(self):
        for number in range(101,107):
            params=self.models[f"td-pc{number}"].parameters
            if number < 104:
                self.assertEqual(params["battery_runtime"].value,"2–3.5 h nominal")
                self.assertNotIn("ac_dc_runtime",params)
            else:
                self.assertEqual(params["ac_dc_runtime"].value,"8 h rated with external AC/DC")
                self.assertNotIn("battery_runtime",params)
                self.assertNotIn("battery_capacity",params)
            self.assertEqual("ota" in params, number in (102,106))
            self.assertEqual("motors_with_buoy" in params, number in (103,105,106))
        self.assertEqual(self.models["td-pc302"].parameters["app_control"].value,"Optional")
        self.assertNotIn("battery_runtime",self.models["td-ps101"].parameters)

    def test_pc400_columns(self):
        columns=[("200 m²","1.5–2.5 h","No","300 μm","7800 mAh",3),
                 ("200 m²","2–3 h","Yes","250 μm","7800 mAh",3),
                 ("300 m²","2–3 h","Yes","250 μm","10400 mAh",4)]
        for number,expected in enumerate(columns,401):
            params=self.models[f"td-pc{number}"].parameters
            self.assertEqual(tuple(params[k].value for k in ("pool_area","battery_runtime","self_righting","filtration","battery_capacity"))
                             +(len(params["cleaning_modes"].value.split(" / ")),),expected)

    def test_brief_uses_one_model_and_keeps_brand_hold(self):
        with closing(sqlite3.connect(":memory:")) as db:
            save_mail_profile(db,self.profile,0)
            scope=dict(product_id=self.catalogue.category_id,mode="oem",target_markets=[])
            entry=dict(domain="fixture.example",supplier="tidenvo",scope=scope,observations=[dict(
                revoked_claim_ids=[],prescreen_status="ok",evidence=[],search_clues=[dict(
                    url="https://fixture.example/skimmers",product_excerpt="Solar pool skimmer for floating debris",
                    trade_excerpt="retailer")])])
            brief=brief_for(entry,"en",db)
            self.assertEqual(brief["catalogue"]["model"],"TD-PS101")
            self.assertIsNone(brief["mode"])
            key="tidenvo/TD-PS101/filter_capacity"
            self.assertIn(key,approved_wording(brief))
            self.assertEqual(brief["capabilities"][key]["evidence"][0]["page"],18)
            self.assertTrue(all(k.startswith("tidenvo/TD-PS101/") for k in approved_wording(brief)))
            scope["product_id"]="td-pc501"
            held=brief_for(entry,"en",db)
            self.assertIn("DREAME Z1",held["catalogue"]["brand_review"])
            self.assertIn("max_pool_area",held["catalogue"]["review_only_parameters"])
            self.assertFalse(approved_wording(held))
            self.assertIsNone(self.catalogue.select(self.catalogue.category_id,["pool cleaning"]))
            self.assertIsNone(self.catalogue.select("td-pc999",[]))

    @unittest.skipUnless(os.getenv("TIDENVO_PDF"),"original PDF path not supplied")
    def test_original_pdf_references_and_five_sampled_models(self):
        pdf=Path(os.environ["TIDENVO_PDF"])
        self.assertEqual(hashlib.sha256(pdf.read_bytes()).hexdigest(),self.catalogue.sha256)
        raw=subprocess.check_output([os.environ.get("PDFTOTEXT","pdftotext"),"-raw","-enc","UTF-8",str(pdf),"-"]).decode("utf8")
        pages=[" ".join(p.split()) for p in raw.strip().split("\f")]
        self.assertEqual(len(pages),24)
        refs=[r for f in self.profile.facts for r in f.evidence]
        for model in self.models.values():
            refs.extend(model.evidence)
            for fact in model.parameters.values():
                refs.extend(fact.evidence)
        for r in refs:
            self.assertIn(r.original,pages[r.page-1])
        # Independent readings of the specification cells, including the power qualifier.
        expected={
            "td-pc501":("max_pool_area","Up to 180 m²",22,"Cleaning area Up to 180 m²"),
            "td-pc103":("battery_capacity","9000 mAh lithium",7,"9000 mAh battery / Remote control / Cleaning buoy configuration"),
            "td-pc401":("battery_runtime","1.5–2.5 h",20,"Working time 1.5–2.5 h 2–3 h 2–3 h"),
            "td-pc101":("battery_runtime","2–3.5 h nominal",3,"TD-PC101 Up to 100 m² Battery 2–3.5 h"),
            "td-pc106":("ac_dc_runtime","8 h rated with external AC/DC",3,"TD-PC106 Up to 800 m² AC/DC 8 h³ Included")}
        for model in random.Random(20261130).sample(sorted(self.models),5):
            key,value,page,spec=expected[model]
            self.assertEqual(self.models[model].parameters[key].value,value)
            self.assertIn(spec,pages[page-1])
