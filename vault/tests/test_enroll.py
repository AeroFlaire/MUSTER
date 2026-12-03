"""Adding a cadet at first grading, with a card or without one (FDR sprint). SYNTHETIC DATA ONLY."""
import pytest

from .conftest import TEST_HMAC_KEY, dump_all_rows
from muster_vault import identity
from muster_vault.errors import PermissionDenied


def _mh(first="Zane", last="Zulu", l4="4821"):
    return identity.hash_match(first, last, l4, TEST_HMAC_KEY)


def test_grader_can_enroll_and_it_is_audited(conn, world):
    h = identity.hash_manual("Zane", "Zulu", "4821", TEST_HMAC_KEY)
    cid = identity.enroll_cadet(conn, world.grader, h, "Zulu", "Zane", _mh(), "manual")
    assert identity.cadet_by_match_hash(conn, _mh())["id"] == cid
    assert conn.execute("SELECT count(*) c FROM audit_log WHERE action = 'CADET_ENROLLED'").fetchone()["c"] == 1


def test_only_staff_who_grade_can_enroll(conn, world):
    h = identity.hash_manual("Zane", "Zulu", "4821", TEST_HMAC_KEY)
    for actor in (world.instructor, world.station):
        with pytest.raises(PermissionDenied):
            identity.enroll_cadet(conn, actor, h, "Zulu", "Zane", _mh(), "manual")


def test_match_hash_ignores_case_and_spacing_but_not_the_last_four(conn):
    assert _mh() == identity.hash_match(" zane ", "ZULU", "4821", TEST_HMAC_KEY)
    assert _mh() != _mh(l4="4822")
    assert _mh() != _mh(first="Zan")


def test_last_four_is_not_stored(conn, world):
    h = identity.hash_manual("Zane", "Zulu", "4821", TEST_HMAC_KEY)
    identity.enroll_cadet(conn, world.grader, h, "Zulu", "Zane", _mh(), "manual")
    assert "4821" not in dump_all_rows(conn)


def test_manual_hash_never_equals_a_card_hash():
    card = identity.hash_edipi("1234564821", TEST_HMAC_KEY)
    assert identity.hash_manual("Zane", "Zulu", "4821", TEST_HMAC_KEY) != card
    assert _mh() != card


@pytest.mark.parametrize("bad", ["", "123", "12345", "12a4"])
def test_bad_last_four_is_refused(bad):
    with pytest.raises(ValueError):
        identity.hash_match("Zane", "Zulu", bad, TEST_HMAC_KEY)


def test_match_hash_is_filled_in_once(conn, world):
    h = identity.hash_edipi("1234564821", TEST_HMAC_KEY)
    cid = identity.add_cadet(conn, world.admin, h, "Zulu", "Zane")
    identity.set_match_hash(conn, world.grader, cid, _mh())
    identity.set_match_hash(conn, world.grader, cid, _mh(l4="9999"))      # already set: ignored
    assert identity.cadet_by_match_hash(conn, _mh())["id"] == cid
