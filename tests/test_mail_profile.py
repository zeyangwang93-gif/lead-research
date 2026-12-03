import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path

from profiles import MailProfile, read_mail_profile, save_mail_profile


class ProfileRoundTrip(unittest.TestCase):
    def test_create_edit_reopen_and_conflict(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "profiles.db"
        profile = MailProfile(supplier_id="demo-tents", test_profile=True)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(save_mail_profile(db, profile, 0), 1)
        changed = MailProfile.model_validate_json(Path("profiles/mail-test.example.json").read_text("utf-8-sig"))
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(save_mail_profile(db, changed, 1), 2)
            self.assertEqual(save_mail_profile(db, changed, 2), 2)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(read_mail_profile(db, "demo-tents"), (2, changed))
            self.assertEqual(read_mail_profile(db, "another")[0], 0)
            with self.assertRaises(ValueError):
                save_mail_profile(db, profile, 1)
