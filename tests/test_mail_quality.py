import json
import unittest
from unittest.mock import patch

import mail_quality as q
from contacts import database,import_snapshot,scenario_row
from llm import LLMResult
from mail_drafts import SCHEMA,_event,_request,auto_revise,brief_for,current_draft,generate,quality_history,revise
from tests import test_contacts as fixtures


def response(data):
    return LLMResult(data,32,12,"offline")


def email(body):
    return dict(subject="Sortimentsfrage",paragraphs=[dict(owner="customer",keys=["e1"],text=body)])


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.b=dict(language="de",customer={"e1":dict(quote="Roboter zur Reinigung von Boden Wand und Wasserlinie",
                    evidence_id="customer:1",use=q.TITLE_NOTE)},supplier={},product_fact_ids=[],model="TD-PC201")

    def check(self,text,subject="Frage"):
        return q.check(self.b,q.Email(subject=subject,body=text,claims=[]),human=True)

    def test_risk_clauses(self):
        for text,risk in [
                ("Wir sind CE-zertifiziert.","certification"),("Wir bieten OEM.","oem_odm"),
                ("Wir bauen Roboter für die Poolreinigung.","manufacturer"),
                ("Unsere CNC-Fertigung ist flexibel.","process_equipment"),
                ("Der Preis beträgt 99 EUR.","price"),("Die MOQ beträgt 100.","moq"),
                ("Die Lieferzeit beträgt 10 Tage.","lead_time"),("Wir haben 500 Mitarbeiter.","scale"),
                ("Wir bieten zwei Jahre Garantie.","warranty_service"),("Exklusivvertrieb ist möglich.","commercial")]:
            with self.subTest(text=text):
                issues=self.check(text)["issues"]
                self.assertIn(risk,[i["category"] for i in issues])
                self.assertTrue(all(i["text"] and i["missing_evidence"] and i["rule_id"] for i in issues))
        for text in ["Welche Zertifizierung benötigen Sie?","Wir bieten kein OEM an.","Wir sind kein Hersteller.",
                     "Die Lieferzeit ist nicht bestätigt.","Welche Anforderungen haben Sie an die Garantie?"]:
            self.assertTrue(self.check(text)["passed"],text)
        self.assertFalse(self.check("Wir bieten kein OEM an, aber wir haben eine eigene Fabrik.")["passed"])
        self.assertFalse(self.check("Benötigen Sie Produkte aus unserer eigenen Fabrik?")["passed"])

    def test_length_title_model_and_units(self):
        self.assertTrue(self.check("Wort "*140,subject="Thema "*6)["passed"])
        self.assertFalse(self.check("Wort "*141)["passed"])
        self.assertFalse(self.check("Roboter zur Reinigung von Boden")["passed"])
        self.assertTrue(self.check("Roboter zur Reinigung von")["passed"])
        self.assertFalse(self.check("Der TD-PC501 eignet sich.")["passed"])
        self.assertFalse(self.check("Akkulaufzeit: 600 h.")["passed"])

    def test_python_locates_claim_and_resolves_only_known_owner_keys(self):
        text="Die nominelle Angabe stammt aus dem Katalog."
        mail=q.AuthoredEmail.model_validate(email(text)).assemble()
        self.assertEqual(mail.body,mail.claims[0].span)
        self.assertTrue(q.check(self.b,mail)["passed"])
        located=q.located_sources(self.b,mail)
        self.assertEqual(located[0]["source"]["quote"],self.b["customer"]["e1"]["quote"])
        self.assertEqual(located[0]["source"]["evidence_id"],"customer:1")
        mail.claims[0].keys=["unbekannt"]
        self.assertEqual(q.located_sources(self.b,mail),[])
        self.assertIn("OWNER-ID",[i["rule_id"] for i in q.check(self.b,mail)["issues"]])
        mail.claims[0].span=text.replace("nominelle","nominielle")
        self.assertIn("SPAN",[i["rule_id"] for i in q.check(self.b,mail)["issues"]])

    def test_invalid_paragraph_ownership_keeps_blocked_text(self):
        authored=q.AuthoredEmail.model_validate(dict(subject="Frage",paragraphs=[
            dict(text="Ein Roboter.",owner="none",keys=["e1"])]))
        with self.assertRaises(ValueError):
            authored.assemble()

    def test_owner_and_optional(self):
        self.b["supplier"]["test/app_control"]=dict(value="Optional",wording=None)
        self.assertTrue(self.check("Welche Rolle spielt eine App für Sie?")["passed"])
        self.assertTrue(self.check("Eine App-Steuerung ist ausdrücklich als Option vorgesehen.")["passed"])
        self.assertFalse(self.check("Eine App-Steuerung ist nicht als Option vorgesehen.")["passed"])
        self.assertFalse(self.check("Der TD-PC201 enthält App-Steuerung.")["passed"])
        mail=q.Email(subject="Frage",body="Unser Sortiment ist CE-zertifiziert.",claims=[
            q.Attribution(owner="customer",keys=["e1"],span="Unser Sortiment")])
        self.assertIn("CLAIM-ACTOR",[i["rule_id"] for i in q.check(self.b,mail)["issues"]])
        self.assertFalse(q.check(self.b,mail,prior_keys=set())["passed"])

    def test_qa_transport_recovery_is_strict(self):
        self.assertTrue(q.recover_complete_assessment('{"passed": true, "issues": []}}').passed)
        for raw in ('{"passed": true', '{"passed": true,"issues": []} more',
                    '{"passed": false,"issues": []}}'):
            self.assertIsNone(q.recover_complete_assessment(raw))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        case=fixtures.ContactTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.db=self.enterContext(database(case.path))
        self.lead,self.scene=case.lead_id,case.scenes[0]
        import_snapshot(self.db,case.snapshot)
        self.db.executescript(SCHEMA)
        self.enterContext(patch("mail_drafts.config.PROVIDER","openai_compat"))
        self.enterContext(patch("mail_drafts.config.OPENAI_BASE_URL","https://api.deepseek.com"))
        self.call=self.enterContext(patch("mail_drafts.llm.call_structured"))
        self.issue=dict(category="repetition",passage="Zelte",problem="内容重复",fix="合并两句")

    def run_mail(self,batch,limit=5):
        return generate(self.db,self.lead,self.scene,batch,internal_preview=True,new_version=True,call_limit=limit)

    def test_snapshot_without_calls_and_failed_v1(self):
        entry=scenario_row(self.db,self.lead,self.scene)
        brief=brief_for(entry,"de",self.db)
        self.assertEqual(q.snapshot(brief,entry),q.snapshot(brief,entry))
        self.call.assert_not_called()
        self.call.return_value=response(email("Zelte. Wir haben eine eigene Fabrik."))
        root,state=self.run_mail("bad")
        self.assertEqual(state,"fact_check_failed")
        self.assertEqual(quality_history(self.db,root)[0]["fact_check_result"]["issues"][0]["category"],"manufacturer")
        with self.assertRaises(ValueError):auto_revise(self.db,root)
        with self.assertRaises(ValueError):revise(self.db,root,"A","New","approved")
        self.assertEqual(self.call.call_count,1)

    def test_v2_history_and_human_binding(self):
        self.call.side_effect=[response(email("Zelte im Angebot?")),response(dict(passed=True,issues=[])),
            response(email("Zelte. Zelte.")),response(dict(passed=False,issues=[self.issue])),
            response(email("Sind diese Zelte von Interesse?"))]
        first,_=self.run_mail("original")
        revise(self.db,first,"Betreff","Human text","approved")
        self.db.commit()
        second,state=self.run_mail("revised")
        self.assertEqual(state,"needs_manual_review")
        history=quality_history(self.db,second)
        self.assertEqual([v["status"] for v in history],["qa_failed","needs_manual_review"])
        self.assertEqual(history[0]["brief_snapshot"],history[1]["brief_snapshot"])
        self.assertNotEqual(history[0]["body"],history[1]["body"])
        payload=json.loads(self.call.call_args.args[1])
        self.assertEqual(payload["v1"]["body"],history[0]["body"])
        self.assertEqual(payload["brief"],history[1]["brief_snapshot"])
        self.assertIn("内容重复",str(payload["qa_issues"]))
        self.assertEqual(quality_history(self.db,first)[0]["status"],"approved")
        self.assertEqual(current_draft(self.db,self.lead,self.scene)["effective"]["body"],"Human text")
        auto_revise(self.db,history[0]["draft_id"])
        self.assertEqual(self.call.call_count,5)

    def test_failed_revision_and_budget(self):
        self.call.side_effect=[response(email("Zelte.")),response(dict(passed=False,issues=[self.issue])),
                               response(email("Zelte. Unser Preis beträgt 99 EUR."))]
        second,state=self.run_mail("three")
        self.assertEqual(state,"fact_check_failed")
        v1,v2=quality_history(self.db,second)
        self.assertEqual(len(v1["requests"])+len(v2["requests"]),3)
        self.assertEqual(v2["events"][-1]["issues"][0]["rule_id"],"RISK-PRICE")
        self.call.side_effect=[response(email("Zelte."))]
        with self.assertRaisesRegex(ValueError,"预算"):self.run_mail("one",1)
        self.assertEqual(self.call.call_count,4)
        self.assertIsNone(current_draft(self.db,self.lead,self.scene))

    def test_standalone_review_belongs_only_to_reviewed_version(self):
        self.call.side_effect=[response(email("Zelte. Zelte.")),response(dict(passed=False,issues=[self.issue])),
                               response(email("Sind diese Zelte von Interesse?")),response(dict(passed=True,issues=[]))]
        version,_=self.run_mail("separate")
        before,after=quality_history(self.db,version)
        self.assertEqual(after["semantic_qa"],"not_run")
        self.db.execute("BEGIN IMMEDIATE")
        request,_,_=_request(self.db,self.lead,self.scene,"review","version_qa",{"internal_preview":True},{"email":after["body"]},
                             q.QA,q.Assessment,version,2,None)
        _event(self.db,version,"pending_review",request_id=request)
        self.db.commit()
        first,second=quality_history(self.db,request)
        self.assertEqual(first,before)
        self.assertEqual(second["semantic_qa"],"pending_review")
        self.assertEqual(second["requests"][-1]["attempt_id"],request)
        self.assertEqual(second["body"],after["body"])

    def test_no_call_on_token_reservation_and_no_malformed_version_lost(self):
        self.db.execute("""INSERT INTO mail_attempts
          (batch,prospect_id,scenario_id,created,state,fingerprint,brief,model,reserved)
          VALUES(?,?,?,'now','failed','prior','{}','offline',29999)""",("full",self.lead,self.scene))
        self.db.commit()
        with self.assertRaisesRegex(ValueError,"预算"):self.run_mail("full")
        self.call.assert_not_called()
        self.call.return_value=response(dict(subject="Unvollständig",body="Zelte",claims="broken"))
        version,state=self.run_mail("schema")
        self.assertEqual(state,"fact_check_failed")
        self.assertEqual(quality_history(self.db,version)[0]["body"],"Zelte")
