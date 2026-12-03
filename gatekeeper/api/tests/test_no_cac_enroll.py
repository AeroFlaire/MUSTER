"""No CAC and no sign-up step (FDR sprint).

* a grader whose camera is not working types first name, last name and the last four of the DoD ID
* a cadet seen for the first time is added at that moment, from the scanned card or from the typed
  details, with no admin step; the audit log says who added them and how
* the same name and last four always find the same cadet; a different last four is a different cadet
* a scanned card and a typed entry for the same person are one cadet, not two
* a cadet cannot add anyone; the last four is never stored or returned
"""
import json

import test_cac_identity as _t
from test_cac_identity import CTX, DEMO_AFT_SESSION, GRADER_CARD, STRANGER, CADET_A

MANUAL = {"first_name": "Zane", "last_name": "Zulu", "last4": "4821"}


class NoCacEnrollTest(_t.CacIdentityTest):
    def _open(self, body, tok):
        return self.call("POST", f"/v0/sessions/{DEMO_AFT_SESSION}/events", body, tok)

    def test_lookup_by_name_and_last4_reports_a_new_person(self):
        g = self.session(GRADER_CARD, "grader")
        r = self.call("POST", "/v0/identity/lookup", {"manual": MANUAL}, g)
        self.assertEqual(r.status_code, 200, r.get_json())
        body = r.get_json()
        self.assertFalse(body["found"])
        self.assertEqual(body["new_name"], "Zulu, Zane")
        self.assertEqual(self.count("cadet", "last_name = 'Zulu'"), 0)   # a look-up writes nothing

    def test_grading_without_a_card_adds_the_cadet_and_audits_it(self):
        g = self.session(GRADER_CARD, "grader")
        r = self._open({"manual": MANUAL}, g)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(r.get_json()["scorecard"]["cadet_name"], "Zulu, Zane")
        self.assertEqual(self.count("cadet", "last_name = 'Zulu'"), 1)
        self.assertEqual(self.count("audit_log", "action = 'CADET_ENROLLED'"), 1)
        self.assertNotIn("4821", json.dumps(r.get_json()))

    def test_same_details_find_the_same_cadet_and_a_new_last4_is_a_new_cadet(self):
        g = self.session(GRADER_CARD, "grader")
        self.assertEqual(self._open({"manual": MANUAL}, g).status_code, 201)
        look = self.call("POST", "/v0/identity/lookup",
                         {"manual": {**MANUAL, "first_name": "zane", "last_name": " ZULU "}}, g).get_json()
        self.assertTrue(look["found"])
        self.assertEqual(look["name"], "Zulu, Zane")
        again = self._open({"manual": MANUAL}, g)                  # one live score per session
        self.assertEqual(again.status_code, 409)
        other = self._open({"manual": {**MANUAL, "last4": "4822"}}, g)
        self.assertEqual(other.status_code, 201)
        self.assertEqual(self.count("cadet", "last_name = 'Zulu'"), 2)

    def test_scanned_new_card_is_added_from_the_card_name(self):
        g = self.session(GRADER_CARD, "grader")
        look = self.call("POST", "/v0/identity/lookup",
                         {"edipi": STRANGER, "card_name": {"first_name": "SAM", "last_name": "STRANGER"}}, g).get_json()
        self.assertFalse(look["found"])
        self.assertEqual(look["new_name"], "Stranger, Sam")
        r = self._open({"edipi": STRANGER, "card_name": {"first_name": "SAM", "last_name": "STRANGER"}}, g)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(r.get_json()["scorecard"]["cadet_name"], "Stranger, Sam")
        self.assertEqual(self.count("audit_log", "action = 'CADET_ENROLLED'"), 1)

    def test_card_and_typed_details_for_the_same_person_are_one_cadet(self):
        g = self.session(GRADER_CARD, "grader")
        typed = {"first_name": "Sam", "last_name": "Stranger", "last4": STRANGER[-4:]}
        self.assertEqual(self._open({"manual": typed}, g).status_code, 201)
        look = self.call("POST", "/v0/identity/lookup",
                         {"edipi": STRANGER, "card_name": {"first_name": "SAM", "last_name": "STRANGER"}}, g).get_json()
        self.assertTrue(look["found"])
        self.assertEqual(self.count("cadet", "last_name = 'Stranger'"), 1)

    def test_a_card_for_a_registered_cadet_is_not_added_twice(self):
        g = self.session(GRADER_CARD, "grader")
        before = self.count("cadet")
        r = self._open({"edipi": CADET_A, "card_name": {"first_name": "Avery", "last_name": "Alpha"}}, g)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(self.count("cadet"), before)

    def test_bad_details_are_refused_with_a_clear_message(self):
        g = self.session(GRADER_CARD, "grader")
        for bad in ({**MANUAL, "last4": "48"}, {**MANUAL, "last4": "abcd"}, {**MANUAL, "first_name": ""},
                    {"first_name": "A", "last_name": "B"}):
            r = self._open({"manual": bad}, g)
            self.assertEqual(r.status_code, 400, bad)
        both = self._open({"manual": MANUAL, "edipi": CADET_A}, g)
        self.assertEqual(both.status_code, 400)

    def test_a_cadet_cannot_add_or_grade_anyone(self):
        c = self.session(CADET_A, "cadet")
        self.assertEqual(self.call("POST", "/v0/identity/lookup", {"manual": MANUAL}, c).status_code, 403)
        self.assertEqual(self._open({"manual": MANUAL}, c).status_code, 403)
        self.assertEqual(self.count("cadet", "last_name = 'Zulu'"), 0)

    def test_typed_name_of_a_cadet_registered_earlier_is_that_cadet_not_a_second_one(self):
        g = self.session(GRADER_CARD, "grader")
        import vault_bridge as bridge
        conn = bridge.connect(self.db)          # an old registration: no name+last4 hash on file yet
        conn.execute("UPDATE cadet SET match_hash = NULL WHERE last_name = 'Alpha'"); conn.close()
        before = self.count("cadet")
        typed = {"first_name": "avery", "last_name": "ALPHA", "last4": "9999"}
        look = self.call("POST", "/v0/identity/lookup", {"manual": typed}, g).get_json()
        self.assertTrue(look["found"])
        self.assertEqual(look["via"], "name_only")
        r = self._open({"manual": typed}, g)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(self.count("cadet"), before)
        # from now on the last four is checked: a different last four is a different person
        wrong = self.call("POST", "/v0/identity/lookup", {"manual": {**typed, "last4": "1111"}}, g).get_json()
        self.assertFalse(wrong["found"])

    def test_made_up_cadets_are_found_by_name_and_last4_1234(self):
        g = self.session(GRADER_CARD, "grader")
        typed = {"first_name": "Avery", "last_name": "Alpha", "last4": "1234"}
        look = self.call("POST", "/v0/identity/lookup", {"manual": typed}, g).get_json()
        self.assertTrue(look["found"])
        self.assertEqual(look["via"], "name_and_last4")
        other = self.call("POST", "/v0/identity/lookup", {"manual": {**typed, "last4": "9999"}}, g).get_json()
        self.assertFalse(other["found"])
