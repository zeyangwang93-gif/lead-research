import json
import unittest
from unittest.mock import patch
from pathlib import Path

import mail_quality
import mail_sections as sections
from contacts import database, import_snapshot
from mail_drafts import SCHEMA, brief_for, generate, quality_history, retry_unknown_qa
from profiles import MailProfile, save_mail_profile
from tests import test_contacts as fixtures
from llm import LLMResult


class SectionWorkflowTests(unittest.TestCase):
    def setUp(self):
        fixture=fixtures.ContactTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.pair=fixture.lead_id,fixture.scenes[0]
        self.db=self.enterContext(database(fixture.path))
        import_snapshot(self.db,fixture.snapshot)
        self.db.executescript(SCHEMA)
        profile=MailProfile.model_validate_json((Path(__file__).resolve().parents[1]/"profiles/tidenvo/catalogue.json").read_bytes())
        save_mail_profile(self.db,profile,0)
        self.db.commit()
        self.entry=dict(domain="fixture.example",supplier="tidenvo",tier="B",contact_restricted=False,
            scope=dict(product_id="td-pc403",catalogue_question="waterline",target_markets=[]),
            observations=[dict(company_name="Test",prescreen_status="ok",revoked_claim_ids=[],evidence=[
                dict(predicate="lists_product",object="Patrol PURE",claim_id="customer-id",source_id="source",
                     evidence_url="https://fixture.example",passage="Patrol PURE für Boden- / Wand- / Wasserlinienreinigung")])])
        self.enterContext(patch("mail_drafts.scenario_row",return_value=self.entry))
        self.enterContext(patch("mail_drafts.config.PROVIDER","openai_compat"))
        self.enterContext(patch("mail_drafts.config.OPENAI_BASE_URL","https://api.deepseek.com"))
        self.call=self.enterContext(patch("mail_drafts.llm.call_structured"))

    def audit(self,angle,model):
        self.entry["scope"].update(product_id=model.lower(),catalogue_question=angle)
        brief=brief_for(self.entry,"de",self.db,full_model=True)
        return sections.project(mail_quality.snapshot(brief,self.entry),angle)

    def parts(self):
        return dict(subject="Frage zur Sortimentsplanung",customer_paragraph="Sie führen den Patrol PURE.",
            supplier_paragraph="Der TD-PC403 bietet laut Katalog ein eigenes Programm für die Wasserlinie.",
            closing_question="Wäre dieses Programm für Ihren Einkauf interessant?",customer_evidence_ids=["e1"],supplier_fact_ids=["p1"])

    def test_only_projected_facts_reach_model(self):
        for angle,model in sections.PLANS:
            audit=self.audit(angle,model)
            wire=sections.encoded(audit["generation_brief"])
            self.assertNotIn("Robotic pool cleaning solutions",wire)
            self.assertIn("Robotic pool cleaning solutions",str(audit["supplier"]))
            self.assertFalse(set(audit["excluded_fact_ids"]) & set(audit["included_fact_ids"]))
            self.assertTrue(all(k not in wire for k in audit["excluded_fact_ids"]))
            if model=="TD-PC103":
                self.assertNotIn("Laufzeit",wire)
                self.assertIn("gehört",wire)
                self.assertIn(7,audit["generation_brief"]["supplier"]["p2"]["pages"])
            if model=="TD-PC403":
                self.assertNotIn("300 m²",wire)
                self.assertNotIn("self_righting",wire)

    def test_wrong_owner_is_blocked_despite_valid_model_in_body(self):
        audit=self.audit("control_options","TD-PC302")
        p=sections.Sections(**dict(self.parts(),customer_paragraph="Der TD-PC302 hat 4 L.",customer_evidence_ids=["p1"],
                                   supplier_paragraph="Der TD-PC302 ist optional mit App-Steuerung erhältlich."))
        rules={i["rule_id"] for i in sections.verify(audit,p,p.assemble(audit))["issues"]}
        self.assertTrue({"CUSTOMER-SCOPE","SUPPLIER-SCOPE","OWNER-ID","QUANTITY"} <= rules)
        p=p.model_copy(update={"customer_paragraph":"Ihr Shop führt Geräte mit App-Steuerung.","customer_evidence_ids":["e1"]})
        self.assertIn("CUSTOMER-FEATURE",{i["rule_id"] for i in sections.verify(audit,p,p.assemble(audit))["issues"]})

    def test_semantic_vote_and_editorial_failures_stay_separate(self):
        raw=dict(self.parts(),closing_question="Wäre ein separates Wasserlinienprogramm interessant?")
        changed=dict(raw,supplier_paragraph="Beim TD-PC403 lässt sich das Wasserlinienprogramm separat wählen.")
        outputs=[raw,dict(passed=True,findings=[]),changed,dict(passed=True,findings=[])]
        self.call.side_effect=[LLMResult(obj,37,11,"offline") for obj in outputs]
        v,state=generate(self.db,*self.pair,"editorial",internal_preview=True,new_version=True,call_limit=4)
        self.assertEqual(state,"qa_failed")
        before,after=quality_history(self.db,v)
        for item in (before,after):
            self.assertEqual(item["semantic_qa"],"pending_review")
            self.assertEqual(item["qa_issues"],[])
            self.assertEqual(len(item["editorial_issues"]),1)
        self.assertEqual(self.call.call_count,4)

    def test_unknown_semantic_request_is_charged_and_not_retried(self):
        self.call.side_effect=[LLMResult(self.parts(),38,19,"offline"),ConnectionError()]
        v,state=generate(self.db,*self.pair,"timeout",internal_preview=True,new_version=True,call_limit=4)
        self.assertEqual(state,"needs_manual_review")
        with self.assertRaisesRegex(ValueError,"未知"):
            generate(self.db,*self.pair,"timeout",internal_preview=True,new_version=True,call_limit=4)
        attempt=quality_history(self.db,v)[0]["requests"][-1]
        self.assertEqual(attempt["state"],"unknown")
        self.assertGreater(attempt["reserved"],0)
        self.assertIsNone(attempt["estimated_usd"])
        self.assertEqual(self.call.call_count,2)

    def test_full_ids_bind_to_the_same_owner_only(self):
        audit=self.audit("waterline","TD-PC403")
        wire=audit["generation_brief"]
        p=sections.Sections(**dict(self.parts(),customer_evidence_ids=["customer-id"],
                    supplier_fact_ids=[wire["supplier"]["p1"]["fact_id"]])).resolve_ids(wire)
        self.assertTrue(sections.verify(audit,p,p.assemble(audit))["passed"])
        crossed=p.model_copy(update={"customer_evidence_ids":[wire["supplier"]["p1"]["fact_id"]]})
        crossed=crossed.resolve_ids(wire)
        self.assertFalse(sections.verify(audit,crossed,crossed.assemble(audit))["passed"])

    def test_stalled_revision_kept_without_further_calls(self):
        raw=self.parts()
        unchanged=dict(raw,subject="Anderer Betreff",customer_paragraph=raw["customer_paragraph"].upper()+"   ")
        outputs=[raw,dict(passed=False,findings=["Kundensatz präzisieren"]),unchanged]
        self.call.side_effect=[LLMResult(obj,30,10,"offline") for obj in outputs]
        version,state=generate(self.db,*self.pair,"stalled",internal_preview=True,new_version=True,call_limit=4)
        self.assertEqual(state,"revision_no_progress")
        first,second=quality_history(self.db,version)
        self.assertEqual(second["status"],state)
        self.assertEqual(second["semantic_qa"],"not_run")
        self.assertEqual(first["qa_issues"],[{"problem":"Kundensatz präzisieren"}])
        self.assertEqual(next(iter(json.loads(self.call.call_args.args[1]))),"qa_issues")
        self.assertEqual(self.call.call_count,3)

    def unknown_initial(self):
        self.call.side_effect=[LLMResult(self.parts(),30,10,"offline"),ConnectionError()]
        root,_=generate(self.db,*self.pair,"initial",internal_preview=True,new_version=True,call_limit=4)
        qa=quality_history(self.db,root)[0]["requests"][-1]["attempt_id"]
        return root,qa

    def test_recover_persisted_response_without_request(self):
        root,qa=self.unknown_initial()
        self.db.execute("UPDATE mail_quality_calls SET response=? WHERE attempt_id=?",('{"passed":true,"findings":[]}',qa))
        self.db.commit()
        self.assertEqual(retry_unknown_qa(self.db,root,qa,"fix"),(qa,"pending_review"))
        self.assertEqual(self.call.call_count,2)

    def test_unknown_retry_once_with_backoff_and_same_payload(self):
        root,qa=self.unknown_initial()
        with self.assertRaisesRegex(ValueError,"退避"):
            retry_unknown_qa(self.db,root,qa,"fix")
        self.db.execute("UPDATE mail_attempts SET created='2020-01-01T00:00:00+00:00' WHERE id=?",(qa,))
        self.db.commit()
        self.call.side_effect=[LLMResult(dict(passed=True,findings=[]),28,8,"offline")]
        with patch("mail_sections.verify",side_effect=AssertionError("hard check repeated")):
            new,status=retry_unknown_qa(self.db,root,qa,"fix")
        self.assertNotEqual(new,qa)
        self.assertEqual(status,"pending_review")
        self.assertEqual(self.call.call_args_list[1].args[1],self.call.call_args_list[2].args[1])
        self.assertEqual(retry_unknown_qa(self.db,root,qa,"another"),(new,"already_requested"))
        self.assertEqual(quality_history(self.db,root)[0]["requests"][1]["state"],"unknown")
        self.assertEqual(self.call.call_count,3)

    def test_explicit_failure_is_not_retryable(self):
        root,qa=self.unknown_initial()
        self.db.execute("UPDATE mail_attempts SET state='failed' WHERE id=?",(qa,))
        self.db.commit()
        with self.assertRaisesRegex(ValueError,"unknown"):
            retry_unknown_qa(self.db,root,qa,"fix")
        self.assertEqual(self.call.call_count,2)

    def test_local_edit_does_not_spend_call_slot_and_retry_timeout_is_terminal(self):
        root,qa=self.unknown_initial()
        self.db.execute("UPDATE mail_attempts SET created='2020-01-01T00:00:00+00:00' WHERE id=?",(qa,))
        self.db.execute("""INSERT INTO mail_attempts(batch,prospect_id,scenario_id,created,state,fingerprint,brief,
             model,reserved,input_tokens,output_tokens) VALUES('fix',?,?,'now','draft','local','{}','deterministic_edit',0,0,0)""",self.pair)
        self.db.commit()
        self.call.side_effect=[ConnectionError()]
        request,state=retry_unknown_qa(self.db,root,qa,"fix",call_limit=1)
        self.assertEqual(state,"needs_manual_review")
        self.assertEqual(retry_unknown_qa(self.db,root,qa,"fix"),(request,"already_requested"))
        history=quality_history(self.db,root)[0]
        self.assertEqual([r["state"] for r in history["requests"][1:]],["unknown","unknown"])
        self.assertEqual(history["semantic_qa"],"needs_manual_review")
        self.assertEqual(self.call.call_count,3)

    def test_whole_reservation_and_version_specific_semantic_reviews(self):
        first=self.parts()
        second=dict(first,closing_question="Möchten Sie die Katalogseite dazu sehen?")
        outputs=[first,dict(passed=False,findings=["Frage präzisieren"]),second,dict(passed=True,findings=[])]
        self.call.side_effect=[LLMResult(obj,37,11,"offline") for obj in outputs]
        with self.assertRaisesRegex(ValueError,"整家"):
            generate(self.db,*self.pair,"limit",internal_preview=True,new_version=True,call_limit=3)
        self.call.assert_not_called()
        version,status=generate(self.db,*self.pair,"four",internal_preview=True,new_version=True,call_limit=16)
        self.assertEqual(status,"draft")
        a,b=quality_history(self.db,version)
        self.assertEqual(a["qa_issues"],[{"problem":"Frage präzisieren"}])
        self.assertEqual(b["qa_issues"],[])
        self.assertEqual(b["semantic_qa"],"pending_review")
        self.assertEqual([r["stage"] for r in b["requests"]],["revision","final_qa"])
        payloads=[json.loads(c.args[1]) for c in self.call.call_args_list]
        self.assertEqual(payloads[2]["brief"],payloads[0]["brief"])
        self.assertEqual(payloads[2]["v1"]["body"],a["body"])
        self.assertEqual(payloads[3]["email"]["body"],b["body"])
        self.assertEqual(tuple(self.db.execute("SELECT tokens_left,calls_left FROM mail_cohort_reservations").fetchone()),(0,0))
        generate(self.db,*self.pair,"four",internal_preview=True,new_version=True,call_limit=16)
        self.assertEqual(self.call.call_count,4)
