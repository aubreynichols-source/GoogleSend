import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from googlesend import db, engine  # noqa: E402
from googlesend.mailer import DryRunTransport, NullChecker, SendError, classify  # noqa: E402
from googlesend.templates import MissingField, render  # noqa: E402

# Tuesday 15:00 UTC = 10:00 New York (inside the default 09:00-17:00 window)
TUESDAY = datetime(2027, 1, 5, 15, 0, tzinfo=timezone.utc)


class FixedRng:
    def uniform(self, a, b):
        return a


def make(steps=None, **cfg):
    tmp = tempfile.mkdtemp()
    conn = db.connect(os.path.join(tmp, "t.db"))
    t = DryRunTransport(os.path.join(tmp, "outbox"))
    config = {"steps": steps or [
        {"subject": "Quick question, {first_name|there}", "body": "Hi {first_name|there},\n\nHello from us."},
        {"subject": "", "body": "Following up.", "delay_days": 2},
    ], "footer": "Acme Inc, 1 Main St. Reply 'stop' to opt out."}
    config.update(cfg)
    engine.save_campaign(conn, "c1", config)
    return conn, t


CSV = "Email,First Name,Company\nann@x.com,Ann,X\nbob@y.com,,Y\nbad-email,Z,Z\nann@x.com,Ann,X\n"


class TemplateTests(unittest.TestCase):
    def test_fallback_and_missing(self):
        self.assertEqual(render("Hi {first_name|there}", {"First Name": ""}), "Hi there")
        self.assertEqual(render("Hi {First Name}", {"first_name": "Ann"}), "Hi Ann")
        with self.assertRaises(MissingField):
            render("Hi {first_name}", {})


class ImportTests(unittest.TestCase):
    def test_contacts_import_dedupes_and_validates(self):
        conn, _ = make()
        r = engine.import_contacts_csv(conn, CSV, campaign="c1")
        self.assertEqual(r["enrolled"], 2)
        self.assertEqual(r["skipped_invalid"], 1)
        self.assertEqual(r["duplicates"], 1)
        # re-import does not double-enroll
        r2 = engine.import_contacts_csv(conn, CSV, campaign="c1")
        self.assertEqual(r2["enrolled"], 0)

    def test_suppressed_skipped(self):
        conn, _ = make()
        db.suppress(conn, "ann@x.com", "unsubscribed")
        r = engine.import_contacts_csv(conn, CSV, campaign="c1")
        self.assertEqual(r["skipped_suppressed"], 1)

    def test_inbox_import_caps_limit(self):
        conn, _ = make()
        r = engine.import_inboxes_csv(conn, "email,app_password,name,daily_limit\na@d.com,abcd efgh,Al,5000\n")
        self.assertEqual(r["imported"], 1)
        row = conn.execute("SELECT * FROM inboxes").fetchone()
        self.assertEqual(row["daily_limit"], engine.MAX_DAILY_PER_INBOX)
        self.assertEqual(row["password"], "abcdefgh")


class SendingTests(unittest.TestCase):
    def setUp(self):
        self.conn, self.t = make()
        db.upsert_inbox(self.conn, "s1@d.com", "pw", "Sam", 2)
        db.upsert_inbox(self.conn, "s2@d.com", "pw", "Sue", 2)
        self.conn.commit()
        engine.import_contacts_csv(self.conn, CSV, campaign="c1")

    def test_paused_campaign_sends_nothing(self):
        self.assertEqual(engine.tick(self.conn, self.t, TUESDAY, FixedRng()), 0)

    def test_outside_window_sends_nothing(self):
        engine.set_campaign_status(self.conn, "c1", "running")
        self.assertEqual(engine.tick(self.conn, self.t, TUESDAY.replace(hour=3), FixedRng()), 0)
        saturday = datetime(2027, 1, 9, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(engine.tick(self.conn, self.t, saturday, FixedRng()), 0)

    def test_spreads_across_inboxes_and_respects_gap(self):
        engine.set_campaign_status(self.conn, "c1", "running")
        self.assertEqual(engine.tick(self.conn, self.t, TUESDAY, FixedRng()), 2)
        senders = {m["From"] for m in self.t.sent}
        self.assertEqual(len(senders), 2)
        # both inboxes in their gap now
        self.assertEqual(engine.tick(self.conn, self.t, TUESDAY + timedelta(minutes=1), FixedRng()), 0)
        first = self.t.sent[0]
        self.assertIn("List-Unsubscribe", first)
        self.assertIn("Acme Inc", first.get_content())
        bob = [m for m in self.t.sent if m["To"] == "bob@y.com"][0]
        self.assertEqual(bob["Subject"], "Quick question, there")

    def test_followup_threads_from_same_inbox(self):
        engine.set_campaign_status(self.conn, "c1", "running")
        engine.tick(self.conn, self.t, TUESDAY, FixedRng())
        first = {m["To"]: m for m in self.t.sent}
        later = TUESDAY + timedelta(days=2, minutes=1)
        self.assertEqual(engine.tick(self.conn, self.t, later, FixedRng()), 2)
        for m in self.t.sent[2:]:
            orig = first[m["To"]]
            self.assertEqual(m["From"], orig["From"])
            self.assertEqual(m["In-Reply-To"], orig["Message-ID"])
            self.assertTrue(m["Subject"].startswith("Re: "))
        st = engine.campaign_summary(self.conn, "c1")
        self.assertEqual(st.get("finished"), 2)

    def test_daily_limit(self):
        for i in range(10):
            engine.import_contacts_csv(self.conn, f"email\nu{i}@z.com\n", campaign="c1")
        engine.set_campaign_status(self.conn, "c1", "running")
        total = 0
        for k in range(60):
            total += engine.tick(self.conn, self.t, TUESDAY + timedelta(minutes=6 * k), FixedRng())
        self.assertEqual(total, 4)  # 2 inboxes x limit 2 in 24h

    def test_reply_stops_sequence(self):
        engine.set_campaign_status(self.conn, "c1", "running")
        engine.tick(self.conn, self.t, TUESDAY, FixedRng())
        reply = EmailMessage()
        reply["From"] = "Ann <ann@x.com>"
        reply["Subject"] = "Re: Quick question"
        reply.set_content("Sounds interesting, tell me more")
        r = engine.check_inboxes(self.conn, NullChecker({"s1@d.com": [("1", bytes(reply))]}), TUESDAY)
        self.assertEqual(r["replies"], 1)
        engine.tick(self.conn, self.t, TUESDAY + timedelta(days=3), FixedRng())
        self.assertFalse(any(m["To"] == "ann@x.com" for m in self.t.sent[2:]))

    def test_unsubscribe_and_bounce(self):
        unsub = EmailMessage()
        unsub["From"] = "bob@y.com"
        unsub["Subject"] = "unsubscribe"
        unsub.set_content("")
        bounce = EmailMessage()
        bounce["From"] = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"
        bounce["Subject"] = "Delivery Status Notification (Failure)"
        bounce["X-Failed-Recipients"] = "ann@x.com"
        bounce.set_content("Address not found")
        r = engine.check_inboxes(self.conn, NullChecker({"s1@d.com": [("1", bytes(unsub)), ("2", bytes(bounce))]}), TUESDAY)
        self.assertEqual((r["unsubscribes"], r["bounces"]), (1, 1))
        engine.set_campaign_status(self.conn, "c1", "running")
        self.assertEqual(engine.tick(self.conn, self.t, TUESDAY, FixedRng()), 0)
        # seen messages aren't processed twice
        r2 = engine.check_inboxes(self.conn, NullChecker({"s1@d.com": [("1", bytes(unsub))]}), TUESDAY)
        self.assertEqual(r2["unsubscribes"], 0)

    def test_errors(self):
        class Failing:
            def __init__(self, kind):
                self.kind = kind

            def send(self, inbox, msg, thread_id=None):
                raise SendError("boom", self.kind)

        engine.set_campaign_status(self.conn, "c1", "running")
        engine.tick(self.conn, Failing("recipient"), TUESDAY, FixedRng())
        self.assertTrue(db.is_suppressed(self.conn, "ann@x.com") or db.is_suppressed(self.conn, "bob@y.com"))
        conn, t = make()
        db.upsert_inbox(conn, "s1@d.com", "pw", "Sam", 5)
        engine.import_contacts_csv(conn, CSV, campaign="c1")
        engine.set_campaign_status(conn, "c1", "running")
        engine.tick(conn, Failing("inbox"), TUESDAY, FixedRng())
        nxt = conn.execute("SELECT next_allowed_at FROM inboxes").fetchone()[0]
        self.assertGreater(db.parse_iso(nxt), TUESDAY + timedelta(hours=23))
        engine.tick(conn, Failing("temporary"), TUESDAY + timedelta(days=2), FixedRng())
        self.assertEqual(conn.execute("SELECT MAX(attempts) FROM enrollments").fetchone()[0], 1)

    def test_missing_field_fails_contact_not_send(self):
        conn, t = make(steps=[{"subject": "Hi {first_name}", "body": "x"}])
        db.upsert_inbox(conn, "s1@d.com", "pw", "Sam", 5)
        engine.import_contacts_csv(conn, "email,first_name\nno@name.com,\n", campaign="c1")
        engine.set_campaign_status(conn, "c1", "running")
        self.assertEqual(engine.tick(conn, t, TUESDAY, FixedRng()), 0)
        self.assertEqual(conn.execute("SELECT status FROM enrollments").fetchone()[0], "failed")


class ValidationTests(unittest.TestCase):
    def test_rejects_bad_config(self):
        conn, _ = make()
        with self.assertRaises(engine.ValidationError):
            engine.save_campaign(conn, "x", {"steps": [{"subject": "", "body": "hi"}]})
        with self.assertRaises(engine.ValidationError):
            engine.save_campaign(conn, "x", {"steps": [{"subject": "s", "body": "b"}], "timezone": "Mars/Base"})
        cfg = engine.save_campaign(conn, "x", {"steps": [{"subject": "s", "body": "b"}], "min_gap_minutes": 0})
        self.assertGreaterEqual(cfg["min_gap_minutes"], engine.MIN_GAP_FLOOR_MINUTES)


if __name__ == "__main__":
    unittest.main()
