"""Birth date and sex fill in the scoring context (contract 5F, 3-Dec-2026).

* the card's birth date and the sex picked once are stored on the cadet
* after that a grader sends only the raw result: the age group (age on the session date) and the
  scoring column come from what is on file, and they win over anything the client sends
* a grader can only fill an empty field; a different value is reported back, never written
* only the OIC changes a stored value, with a reason, and the audit entry keeps old and new
* the birth date is never returned by any endpoint
"""
import json

import test_cac_identity as _t
from test_cac_identity import (CADET_A, DEMO_AFT_SESSION, DEMO_IOCT_SESSION, GRADER_CARD,
                               OIC_CARD, STRANGER)

NEW_CARD = {"edipi": STRANGER, "card_name": {"first_name": "SAM", "last_name": "STRANGER"}}
DOB = "2005-06-15"            # 21 on the demo session date (2026-11-19): age group 17-21


class BirthDateSexTest(_t.CacIdentityTest):
    def _open(self, body, tok, session=DEMO_AFT_SESSION):
        return self.call("POST", f"/v0/sessions/{session}/events", body, tok)

    def _comp(self, event_id, tok, component="MDL", raw="340", **extra):
        return self.call("POST", f"/v0/events/{event_id}/components",
                         {"component": component, "raw_value": raw, **extra}, tok)

    def _new_session(self, tok, test_type="AFT", day="2026-12-03"):
        r = self.call("POST", "/v0/sessions",
                      {"test_type": test_type, "session_date": day, "location": "Test"}, tok)
        self.assertEqual(r.status_code, 201, r.get_json())
        return r.get_json()["session_id"]

    def test_a_new_cadet_is_stored_with_birth_date_and_sex(self):
        g = self.session(GRADER_CARD, "grader")
        r = self._open({**NEW_CARD, "birth_date": DOB, "sex": "female"}, g)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(r.get_json()["profile"],
                         {"sex": "female", "has_birth_date": True, "age_group": "17-21"})
        row = self.q("SELECT birth_date, sex FROM cadet WHERE last_name = 'Stranger'")[0]
        self.assertEqual((row["birth_date"], row["sex"]), (DOB, "female"))
        self.assertNotIn(DOB, json.dumps(r.get_json()))

    def test_the_grader_sends_only_the_raw_result_and_the_stored_values_score_it(self):
        g = self.session(GRADER_CARD, "grader")
        ev = self._open({**NEW_CARD, "birth_date": DOB, "sex": "female"}, g).get_json()["event_id"]
        r = self._comp(ev, g)
        self.assertEqual(r.status_code, 200, r.get_json())
        body = r.get_json()
        self.assertEqual((body["age_group"], body["scoring_column"]), ("17-21", "F"))
        self.assertEqual(body["context_source"],
                         {"age_group": "birth_date_on_file", "scoring_column": "sex_on_file"})
        # same points as a grader picking 17-21 / F by hand
        other = self._open({"edipi": CADET_A}, g).get_json()["event_id"]
        by_hand = self._comp(other, g, age_group="17-21", scoring_column="F").get_json()
        self.assertEqual(body["points"], by_hand["points"])

    def test_stored_values_win_over_what_the_client_sends(self):
        g = self.session(GRADER_CARD, "grader")
        ev = self._open({**NEW_CARD, "birth_date": DOB, "sex": "female"}, g).get_json()["event_id"]
        body = self._comp(ev, g, age_group="62+", scoring_column="M|C").get_json()
        self.assertEqual((body["age_group"], body["scoring_column"]), ("17-21", "F"))

    def test_age_is_counted_on_the_session_date(self):
        g = self.session(GRADER_CARD, "grader")
        # turns 22 on 2026-11-20, the day after the demo session (2026-11-19)
        ev = self._open({**NEW_CARD, "birth_date": "2004-11-20", "sex": "male"}, g).get_json()["event_id"]
        self.assertEqual(self._comp(ev, g).get_json()["age_group"], "17-21")
        later = self._new_session(g, day="2026-11-20")
        ev2 = self._open({"edipi": STRANGER}, g, later).get_json()["event_id"]
        self.assertEqual(self._comp(ev2, g).get_json()["age_group"], "22-26")

    def test_nothing_on_file_and_nothing_sent_is_refused(self):
        g = self.session(GRADER_CARD, "grader")
        ev = self._open({"edipi": CADET_A}, g).get_json()["event_id"]   # seeded, no birth date or sex
        r = self._comp(ev, g)
        self.assertEqual(r.status_code, 400)
        self.assertIn("age_group", r.get_json()["error"]["message"])
        self.assertEqual(self._comp(ev, g, age_group="17-21").status_code, 400)     # still no sex
        self.assertEqual(self._comp(ev, g, age_group="17-21", scoring_column="M|C").status_code, 200)

    def test_under_17_cannot_be_scored(self):
        g = self.session(GRADER_CARD, "grader")
        ev = self._open({**NEW_CARD, "birth_date": "2010-01-01", "sex": "male"}, g).get_json()["event_id"]
        r = self._comp(ev, g)
        self.assertEqual(r.status_code, 400)
        self.assertIn("17", r.get_json()["error"]["message"])

    def test_an_existing_cadet_gets_filled_in_once_and_never_overwritten_by_a_grader(self):
        g = self.session(GRADER_CARD, "grader")
        r = self._open({"edipi": CADET_A, "birth_date": DOB, "sex": "male"}, g)
        self.assertEqual(r.get_json()["profile"]["age_group"], "17-21")
        self.assertEqual(self.count("audit_log", "action = 'CADET_PROFILE_SET'"), 1)
        later = self._new_session(g)
        r2 = self._open({"edipi": CADET_A, "birth_date": "1999-01-01", "sex": "female"}, g, later)
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(sorted(r2.get_json()["profile"]["conflicts"]), ["birth_date", "sex"])
        row = self.q("SELECT c.birth_date, c.sex FROM cadet c WHERE c.last_name = 'Alpha'")[0]
        self.assertEqual((row["birth_date"], row["sex"]), (DOB, "male"))
        self.assertEqual(self.count("audit_log", "action = 'CADET_PROFILE_SET'"), 1)

    def test_lookup_returns_sex_and_age_group_never_the_birth_date(self):
        g = self.session(GRADER_CARD, "grader")
        new = self.call("POST", "/v0/identity/lookup", {**NEW_CARD, "birth_date": DOB}, g).get_json()
        self.assertFalse(new["found"])
        self.assertEqual((new["age_group"], new["age_group_from"], new["sex"]), ("17-21", "card", None))
        self._open({**NEW_CARD, "birth_date": DOB, "sex": "female"}, g)
        known = self.call("POST", "/v0/identity/lookup", NEW_CARD, g).get_json()
        self.assertEqual((known["sex"], known["age_group_from"]), ("female", "birth_date_on_file"))
        self.assertIsNotNone(known["age_group"])
        everything = json.dumps([new, known,
                                 self.call("GET", "/v0/results", token=g).get_json()])
        self.assertNotIn(DOB, everything)
        self.assertNotIn("birth_date\"", everything)

    def test_ioct_uses_the_stored_sex_for_its_column(self):
        g = self.session(GRADER_CARD, "grader")
        r = self.call("POST", f"/v0/sessions/{DEMO_IOCT_SESSION}/ioct/pair",
                      {**NEW_CARD, "birth_date": DOB, "sex": "female", "tag_uid": "TAG-017"}, g)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(r.get_json()["profile"]["sex"], "female")

    def test_only_the_oic_corrects_a_stored_value_with_a_reason(self):
        g, o = self.session(GRADER_CARD, "grader"), self.session(OIC_CARD, "grader")
        self._open({**NEW_CARD, "birth_date": DOB, "sex": "female"}, g)
        cid = self.q("SELECT id FROM cadet WHERE last_name = 'Stranger'")[0]["id"]
        path = f"/v0/cadets/{cid}/profile"
        self.assertEqual(self.call("POST", path, {"reason": "x", "sex": "male"}, g).status_code, 403)
        self.assertEqual(self.call("POST", path, {"sex": "male"}, o).status_code, 400)       # no reason
        r = self.call("POST", path, {"reason": "Wrong tap at the first event", "sex": "male"}, o)
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["sex"], "male")
        self.assertNotIn(DOB, json.dumps(r.get_json()))
        e = self.q("SELECT data FROM audit_log WHERE action = 'CADET_PROFILE_CORRECTED'")[0]
        data = json.loads(e["data"])
        self.assertEqual((data["old"], data["new"]), ({"sex": "female"}, {"sex": "male"}))
        self.assertEqual(self.q("SELECT sex FROM cadet WHERE id = ?", cid)[0]["sex"], "male")

    def test_a_bad_birth_date_or_sex_is_refused_and_writes_nothing(self):
        g = self.session(GRADER_CARD, "grader")
        for extra in ({"birth_date": "2005-02-30"}, {"birth_date": "2099-01-01"}, {"sex": "other"}):
            r = self._open({**NEW_CARD, **extra}, g)
            self.assertEqual(r.status_code, 400, (extra, r.get_json()))
        self.assertEqual(self.count("cadet", "last_name = 'Stranger'"), 0)
