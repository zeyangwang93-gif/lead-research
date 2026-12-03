import unittest
from openpyxl import load_workbook

from tests import test_contacts as fixtures
from contacts import database, import_snapshot, set_state
from export_outreach import export
from sources import digest


class ExportTests(unittest.TestCase):
    def test_mixed_supplier_export_requires_scope(self):
        case = fixtures.ContactTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with database(case.path) as db:
            import_snapshot(db,case.snapshot)
            case.lead["supplier_id"] = "second"
            case.lead["prospect_id"] = digest(["second",case.domain])
            for scene in case.lead["scenarios"].values():
                scene["observations"]["run"]["context"]["supplier_id"] = "second"
            import_snapshot(db,case.snapshot)
        output = case.path.with_suffix(".xlsx")
        with self.assertRaisesRegex(ValueError,"供应商"):
            export(case.path,output)
        self.assertFalse(output.exists())
        export(case.path,output,supplier="second")
        wb = load_workbook(output)
        self.assertEqual(wb.worksheets[0].max_row,3)
        self.assertTrue(all(row[1].value.startswith("second /") for row in list(wb.worksheets[0].rows)[1:]))
        wb.close()

    def test_read_only_export_preserves_manual_values_and_limits_scope(self):
        case=fixtures.ContactTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        scope=case.scenes[0]
        with database(case.path) as db:
            import_snapshot(db,case.snapshot)
            set_state(db,case.lead_id,scope,review="declined",unsubscribe=True,expected_state_version=0,reason="Fixture")
            for field,value in [("note","=1+1"),("followup","in_progress")]:
                db.execute("INSERT INTO state_events VALUES(NULL,?,?,?,?,?,?)",
                           (case.lead_id,scope,field,value,"manual","2026-01-01"))
            import_snapshot(db,case.snapshot)
        before=case.path.read_bytes()
        for n in (1,2):
            path=case.path.with_name(f"output{n}.xlsx")
            export(case.path,path,[(case.lead_id,scope)])
            wb=load_workbook(path)
            sheet=wb["开发名单"]
            self.assertEqual(sheet.max_row,2)
            self.assertEqual(sheet["P2"].value,"=1+1")
            self.assertEqual(sheet["P2"].data_type,"s")
            self.assertIn("退订",sheet["O2"].value)
            self.assertEqual(sheet["N2"].value,"跟进中")
            self.assertEqual(sheet["K2"].value,"尚未查找")
            self.assertTrue(sheet.auto_filter.ref)
            self.assertEqual(sheet.freeze_panes,"C2")
            wb.close()
        self.assertEqual(before,case.path.read_bytes())
