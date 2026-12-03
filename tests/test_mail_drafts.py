import unittest
from unittest.mock import patch

from tests import test_contacts as fixtures
from contacts import database, import_snapshot, set_state
from mail_drafts import SCHEMA, Selection, brief_for, compose, generate, current_draft, revise
from contacts import scenario_row
from profiles import MailProfile, save_mail_profile
from llm import LLMResult


class MailTests(unittest.TestCase):
    def test_supplier_scope_and_expiry(self):
        fixture = fixtures.ContactTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with database(fixture.path) as db:
            import_snapshot(db,fixture.snapshot)
            common = dict(value="test", basis="test", status="confirmed", wording={"en":"Test sentence."})
            facts = [dict(common, field="product"), dict(common, field="sample", product_id="other"),
                     dict(common, field="moq", status="pending"),dict(common, field="certification"),
                     dict(common, field="certification", expires="2000-01-01")]
            save_mail_profile(db, MailProfile(supplier_id="demo",test_profile=True,facts=facts), 0)
            brief = brief_for(scenario_row(db,fixture.lead_id,fixture.scenes[0]),"en",db)
            self.assertEqual(list(brief["capabilities"]), ["s1"])
            choice = Selection(evidence_id="e1",phrase="trekking tent",supplier_ids=["s1"],
                               approach="design",match_reason="测试",checks=[])
            self.assertIn("Test sentence.",compose(brief,choice)["body"])
            self.assertEqual(compose(brief,choice)["angle"], "询问合适的合作联系人")
            with self.assertRaises(ValueError):
                compose(brief,choice.model_copy(update={"supplier_ids":["s2"]}))
            with self.assertRaises(ValueError):
                compose(brief,choice.model_copy(update={"phrase":"unverified demand"}))

    def test_versions_restrictions_failures_and_budget(self):
        fixture = fixtures.ContactTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        lead,scene=fixture.lead_id,fixture.scenes[0]
        writer=LLMResult(dict(subject="Produktfrage",paragraphs=[
            dict(text="Guten Tag, führen Sie Trekkingzelte?",owner="customer",keys=["e1"])]),30,10,"mock")
        qa=LLMResult(dict(passed=True,issues=[]),20,5,"mock")
        with database(fixture.path) as db, patch("mail_drafts.config.PROVIDER","openai_compat"), patch(
                "mail_drafts.config.OPENAI_BASE_URL","https://api.deepseek.com"), patch(
                "mail_drafts.llm.call_structured",side_effect=[writer,qa,writer,qa,ConnectionError()]) as call:
            import_snapshot(db,fixture.snapshot)
            db.executescript(SCHEMA)
            first,status=generate(db,lead,scene,"test",internal_preview=True)
            self.assertEqual(status,"draft")
            with self.assertRaisesRegex(ValueError,"承诺"):
                revise(db,first,"OEM","ISO 9001, 15 days","approved")
            revise(db,first,"Edited","Human text","approved")
            db.commit()
            self.assertEqual(generate(db,lead,scene,"test",internal_preview=True),(first,"existing"))
            self.assertEqual(generate(db,lead,scene,"test",internal_preview=True,new_version=True)[0],first)
            generate(db,lead,scene,"other",internal_preview=True,new_version=True)
            with self.assertRaisesRegex(ValueError,"预算"):
                generate(db,lead,scene,"limit",internal_preview=True,new_version=True,call_limit=0)
            self.assertEqual(generate(db,lead,scene,"broken",internal_preview=True,new_version=True)[1],"unknown")
            with self.assertRaisesRegex(ValueError,"未知"):
                generate(db,lead,scene,"fresh",internal_preview=True,new_version=True)
            db.rollback()
            import_snapshot(db,fixture.snapshot)
            self.assertEqual(current_draft(db,lead,scene)["effective"]["body"],"Human text")
            self.assertEqual(current_draft(db,lead,scene)["review"],"approved")
            revise(db,first,"Edited again","Human text","approved")
            self.assertEqual(current_draft(db,lead,scene)["review"],"edited")
            with self.assertRaisesRegex(ValueError,"版本"):
                revise(db,first,"Stale","Human text","approved",expected_revision=0)
            set_state(db,lead,scene,block=True,expected_state_version=0,reason="do not contact")
            db.commit()
            with self.assertRaisesRegex(ValueError,"受限"):
                generate(db,lead,scene,"fresh",internal_preview=True)
            self.assertEqual(call.call_count,5)
