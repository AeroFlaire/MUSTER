"""Birth date and sex on the cadet (3-Dec-2026). SYNTHETIC DATA ONLY."""
import datetime as dt
import json

import pytest

from .conftest import TEST_HMAC_KEY
from muster_vault import audit, db, identity
from muster_vault.errors import PermissionDenied


def _alpha(world):
    return world.cadets["alpha"][0]


def test_age_on_counts_whole_years_including_29_february():
    assert identity.age_on("2005-06-15", "2026-06-14") == 20
    assert identity.age_on("2005-06-15", "2026-06-15") == 21
    assert identity.age_on("2004-02-29", "2025-02-28") == 20      # no 29 Feb in 2025
    assert identity.age_on("2004-02-29", "2025-03-01") == 21


@pytest.mark.parametrize("bad", ["2005-02-30", "15/06/2005", "1899-12-31", "2999-01-01", ""])
def test_check_birth_date_refuses_bad_dates(bad):
    with pytest.raises(ValueError):
        identity.check_birth_date(bad)


def test_check_birth_date_and_sex_accept_good_values():
    today = dt.date.today().isoformat()
    assert identity.check_birth_date(today) == today
    assert identity.check_birth_date(None) is None
    assert identity.check_sex("female") == "female" and identity.check_sex(None) is None
    with pytest.raises(ValueError):
        identity.check_sex("F")


def test_enroll_can_store_birth_date_and_sex(conn, world):
    h = identity.hash_manual("Zane", "Zulu", "4821", TEST_HMAC_KEY)
    mh = identity.hash_match("Zane", "Zulu", "4821", TEST_HMAC_KEY)
    cid = identity.enroll_cadet(conn, world.grader, h, "Zulu", "Zane", mh, "manual",
                                birth_date="2005-06-15", sex="male")
    assert identity.cadet_profile_fields(conn, cid) == {"birth_date": "2005-06-15", "sex": "male"}


def test_a_grader_fills_empty_fields_once_and_never_overwrites(conn, world):
    cid = _alpha(world)
    assert identity.fill_profile(conn, world.grader, cid, "2005-06-15", "female") == \
        {"set": ["birth_date", "sex"], "conflicts": []}
    assert identity.fill_profile(conn, world.grader, cid, "1999-01-01", "male") == \
        {"set": [], "conflicts": ["birth_date", "sex"]}
    assert identity.fill_profile(conn, world.grader, cid, "2005-06-15", None) == \
        {"set": [], "conflicts": []}
    assert identity.cadet_profile_fields(conn, cid) == {"birth_date": "2005-06-15", "sex": "female"}
    assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'CADET_PROFILE_SET'"
                        ).fetchone()[0] == 1
    assert audit.verify(conn).ok


def test_only_grading_staff_fill_and_only_the_oic_corrects(conn, world):
    cid = _alpha(world)
    for actor in (world.instructor, world.station):
        with pytest.raises(PermissionDenied):
            identity.fill_profile(conn, actor, cid, sex="male")
    identity.fill_profile(conn, world.grader, cid, sex="male")
    with pytest.raises(PermissionDenied):
        identity.correct_profile(conn, world.grader, cid, "wrong tap", sex="female")
    with pytest.raises(ValueError):
        identity.correct_profile(conn, world.oic, cid, "   ", sex="female")
    out = identity.correct_profile(conn, world.oic, cid, "Wrong tap", sex="female")
    assert out["sex"] == "female"
    e = conn.execute("SELECT data FROM audit_log WHERE action = 'CADET_PROFILE_CORRECTED'").fetchone()
    assert json.loads(e["data"]) == {"reason": "Wrong tap", "old": {"sex": "male"},
                                     "new": {"sex": "female"}}


def test_the_database_refuses_a_sex_that_is_not_male_or_female(conn, world):
    with pytest.raises(Exception):
        conn.execute("UPDATE cadet SET sex = 'X' WHERE id = ?", (_alpha(world),))


def test_an_older_database_gets_the_new_columns(tmp_path, monkeypatch):
    """A database made before 3-Dec (no birth_date or sex column) is upgraded on open."""
    monkeypatch.setenv(db.DB_KEY_ENV, db.new_key())
    path = str(tmp_path / "old.db")
    conn = db.connect(path)
    db.init_schema(conn)
    conn.executescript("""
        ALTER TABLE cadet RENAME TO cadet_new;
        CREATE TABLE cadet (id INTEGER PRIMARY KEY, edipi_hash TEXT, last_name TEXT,
                            first_name TEXT, company_id INTEGER, class_year INTEGER,
                            active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
        DROP TABLE cadet_new;
    """)
    assert "birth_date" not in {r[1] for r in conn.execute("PRAGMA table_info(cadet)")}
    db.init_schema(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(cadet)")}
    assert {"match_hash", "birth_date", "sex"} <= cols
    conn.close()
