"""Gatekeeper -> Vault bridge (PBI-04 L24, SR-3).

This is the only place the Gatekeeper touches the Vault. It turns a request into
Vault calls and turns Vault errors into contract error codes.

The "one record + one audit entry, together or not at all" rule is enforced by the
Vault, not here: every Vault write (fitness.open_event, fitness.record_component,
fitness.submit) runs inside one `db.transaction()` that inserts the record AND calls
`audit.append`. If either step fails, SQLite rolls the whole transaction back. The
Gatekeeper must therefore call exactly one Vault write function per POST and never
wrap two of them in its own transaction. tests/test_live_vault.py proves it, including
a real database failure on the audit insert.

Raw barcodes and raw EDIPIs live only inside parse_barcode and hash_barcode. They are
never stored, logged, or returned.
"""

import re
import sys
from pathlib import Path

try:
    import muster_vault  # noqa: F401
except ImportError:  # running from the repo: the Vault package sits in <repo>/vault
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "vault"))
    import muster_vault  # noqa: F401

import scoring
from muster_vault import attendance, audit, clock, db, fitness, identity, ioct
from muster_vault.errors import (ChallengeError, InvalidTransition, NotFound,
                                 PermissionDenied, SignatureInvalid, TimingError, VaultError)


# Test pack format only. The real CAC PDF417 parser is not built (contract section 11).
_SYNTHETIC_BARCODE = re.compile(r"^PDF417_TEST_DATA_(\d{10})_END$")


class BadBarcode(ValueError):
    """The barcode string is not one we can read. Never carries the string itself."""


def parse_barcode(raw):
    m = _SYNTHETIC_BARCODE.match((raw or "").strip())
    if not m:
        raise BadBarcode("barcode is not in a format the Gatekeeper can read")
    return m.group(1)


_EDIPI = re.compile(r"^\d{10}$")


def hash_identity(barcode=None, edipi=None):
    """Who is this card? Either the raw barcode string (test pack format) or the 10 digit DoD ID
    that the scanner page already parsed on the device. Exactly one. Either way the ID is hashed
    with the secret key right here and the raw value goes out of scope."""
    if (barcode is None) == (edipi is None):
        raise ValueError("Field 'barcode': send the card barcode or the DoD ID (edipi), "
                         "not both and not neither.")
    if barcode is not None:
        return hash_barcode(barcode)
    if not isinstance(edipi, str) or not _EDIPI.match(edipi.strip()):
        raise ValueError("Field 'edipi': must be 10 digits.")
    return identity.hash_edipi(edipi.strip(), identity.load_edipi_key())


def hash_barcode(raw):
    """Raw barcode in, keyed EDIPI hash out. The raw strings go out of scope here."""
    edipi = parse_barcode(raw)
    return identity.hash_edipi(edipi, identity.load_edipi_key())


# ---- connection -------------------------------------------------------------

def connect(db_path):
    """Open the Vault database through the Vault's own helper (SQLCipher-encrypted,
    manual transactions, rows as mappings, foreign keys on, schema in place).
    The database key comes from the MUSTER_DB_KEY environment variable."""
    return db.connect(db_path)


def init_schema(conn):
    db.init_schema(conn)


def role_of(conn, actor_id):
    """The caller's role AS THE VAULT HAS IT, or None if the user is missing or inactive.
    The role is never taken from the request."""
    row = conn.execute("SELECT role, active FROM app_user WHERE id = ?", (actor_id,)).fetchone()
    return row["role"] if row is not None and row["active"] else None


# ---- error mapping ----------------------------------------------------------

def map_error(exc):
    """Vault exception -> (http status, contract code, message). Order matters:
    specific errors first, VaultError (the base) last."""
    if isinstance(exc, BadBarcode):
        return 400, "validation_failed", "Field 'barcode': " + str(exc) + "."
    if isinstance(exc, PermissionDenied):
        return 403, "forbidden_role", str(exc)
    if isinstance(exc, NotFound):
        return 404, "not_found", str(exc)
    if isinstance(exc, InvalidTransition):
        return 409, "invalid_transition", str(exc)
    if isinstance(exc, ChallengeError):
        return 400, "challenge_invalid", str(exc)
    if isinstance(exc, SignatureInvalid):
        return 400, "signature_invalid", str(exc)
    if isinstance(exc, TimingError):
        return 422, "timing_error", str(exc)
    if isinstance(exc, ValueError):
        return 400, "validation_failed", str(exc)
    if isinstance(exc, VaultError):
        return 500, "internal_error", "Internal error. Nothing was written."
    return 500, "internal_error", "Internal error. Nothing was written."


# ---- the three live writes ---------------------------------------------------
# Each makes exactly ONE Vault call. Each Vault call is one transaction that writes
# the record and its audit entry together.

def _view(conn, event_id):
    ev = fitness.get_event(conn, event_id)
    card = fitness.scorecard(conn, event_id)
    view = {"event_id": event_id, "status": ev["status"], "scorecard": card}
    if card["test_type"] == "AFT":
        # Contract v1: total and pass or fail, worked out from the points the Vault holds.
        view["grading"] = scoring.summarize(
            {c["component"]: c["points"] for c in card["components"]})
    elif card.get("ioct"):
        # IOCT: the Vault's computed time, graded with the DPE grade scale.
        view["grading"] = scoring.ioct_grade(card["ioct"]["elapsed_ms"])
        sex = conn.execute("SELECT c.sex FROM fitness_event e JOIN cadet c ON c.id = e.cadet_id "
                           "WHERE e.id = ?", (event_id,)).fetchone()["sex"]
        if sex:
            view["grading"]["scoring_column"] = scoring.COLUMN_FOR_SEX[sex]
    return view


def _nice(name):
    n = " ".join(name.split())
    return n.title() if n.isupper() else n


def _legacy_same_name(conn, first, last):
    """Cadets registered before name+last-four matching existed have no match hash, so their last
    four cannot be checked. A typed name that matches exactly one of them is that person (a second
    cadet with the same name is refused: scan the card instead)."""
    rows = conn.execute("SELECT id, edipi_hash, last_name, first_name FROM cadet WHERE active = 1 "
                        "AND match_hash IS NULL AND upper(first_name) = ? AND upper(last_name) = ?",
                        (" ".join(first.upper().split()), " ".join(last.upper().split()))).fetchall()
    if len(rows) > 1:
        raise ValueError("More than one registered cadet has this name. Scan the cadet's CAC instead.")
    return rows[0] if rows else None


def _resolve_identity(conn, actor_id, barcode=None, edipi=None, manual=None, card_name=None):
    """Who is this cadet, and are they in the Vault yet? Returns the cadet's stored ID hash.
    A cadet seen for the first time is added right here (no separate sign-up step):
      - card scanned: the name printed on the card is used;
      - no card: the grader's typed first name, last name and last four of the DoD ID.
    The same name and last four always find the same cadet again. Only a keyed hash of them is
    kept, never the last four. The audit entry says how the cadet was identified."""
    key = identity.load_edipi_key()
    if manual is not None:
        first, last, l4 = manual["first_name"].strip(), manual["last_name"].strip(), manual["last4"].strip()
        mh = identity.hash_match(first, last, l4, key)
        row = identity.cadet_by_match_hash(conn, mh)
        if row is not None:
            return row["edipi_hash"]
        old = _legacy_same_name(conn, first, last)
        if old is not None:                         # registered earlier: from now on the last 4 is checked
            identity.set_match_hash(conn, actor_id, old["id"], mh)
            return old["edipi_hash"]
        h = identity.hash_manual(first, last, l4, key)
        identity.enroll_cadet(conn, actor_id, h, _nice(last), _nice(first), mh, "manual")
        return h
    h = hash_identity(barcode, edipi)
    row = conn.execute("SELECT id, match_hash FROM cadet WHERE edipi_hash = ?", (h,)).fetchone()
    if edipi is None or card_name is None:
        return h                                   # a test barcode, or no name to go on
    first, last, l4 = card_name["first_name"].strip(), card_name["last_name"].strip(), edipi.strip()[-4:]
    mh = identity.hash_match(first, last, l4, key)
    if row is not None:
        if row["match_hash"] is None:
            identity.set_match_hash(conn, actor_id, row["id"], mh)
        return h
    same = identity.cadet_by_match_hash(conn, mh)  # added earlier without a card
    if same is not None:
        return same["edipi_hash"]
    identity.enroll_cadet(conn, actor_id, h, _nice(last), _nice(first), mh, "cac")
    return h


# ---- birth date and sex: given once, then used for every score ----------------------

def _cadet_by_hash_row(conn, edipi_hash):
    return conn.execute("SELECT id, birth_date, sex FROM cadet WHERE edipi_hash = ? AND active = 1",
                        (edipi_hash,)).fetchone()


def _age_group(birth_date, day):
    """The AFT age group on `day`, or None if under 17 (no AFT table) or no birth date."""
    if not birth_date:
        return None
    try:
        return scoring.age_group_for(identity.age_on(birth_date, day))
    except scoring.ScoringError:
        return None


def profile_summary(conn, cadet_id, day=None):
    """What the grading screen may know about a cadet: sex and today's age group. Never the
    birth date itself."""
    f = identity.cadet_profile_fields(conn, cadet_id)
    day = day or clock.now_iso()[:10]
    return {"sex": f["sex"], "has_birth_date": f["birth_date"] is not None,
            "age_group": _age_group(f["birth_date"], day)}


def resolve_cadet_hash(conn, actor_id, barcode=None, edipi=None, manual=None, card_name=None,
                       birth_date=None, sex=None):
    """Find (or add) the cadet, then fill in a birth date or sex that is not on file yet.
    A stored value is never changed here; only the OIC corrects one (correct_profile).
    Returns (hash, profile_result or None)."""
    # Check both before anything is written: a bad value must not leave a half-added cadet.
    birth_date, sex = identity.check_birth_date(birth_date), identity.check_sex(sex)
    h = _resolve_identity(conn, actor_id, barcode, edipi, manual, card_name)
    filled = None
    if birth_date is not None or sex is not None:
        row = _cadet_by_hash_row(conn, h)
        if row is not None:
            filled = identity.fill_profile(conn, actor_id, row["id"], birth_date, sex)
    return h, filled


def _with_profile(conn, view, edipi_hash, filled):
    row = _cadet_by_hash_row(conn, edipi_hash)
    if row is not None:
        view["profile"] = profile_summary(conn, row["id"], view["scorecard"].get("session_date"))
        if filled and filled["conflicts"]:
            view["profile"]["conflicts"] = filled["conflicts"]
    return view


def open_event(conn, actor_id, session_id, barcode, client_ref=None, edipi=None,
               manual=None, card_name=None, birth_date=None, sex=None):
    edipi_hash, filled = resolve_cadet_hash(conn, actor_id, barcode, edipi, manual, card_name,
                                            birth_date, sex)
    event_id = fitness.open_event(conn, actor_id, session_id, edipi_hash, client_ref)
    return _with_profile(conn, _view(conn, event_id), edipi_hash, filled)


def _session_row(r):
    return {"session_id": r["id"], "test_type": r["test_type"], "session_date": r["session_date"],
            "location": r["location"], "oic_id": r["oic_id"], "opened_at": r["opened_at"],
            "closed_at": r["closed_at"]}


def open_session(conn, actor_id, test_type, session_date, location):
    """A grader (or the OIC) starts a new AFT or IOCT. Each session holds one live score per cadet,
    so a retake is simply a new session. Only the OIC can later change a saved score."""
    sid = fitness.open_session(conn, actor_id, test_type, session_date, location)
    return _session_row(conn.execute("SELECT * FROM test_session WHERE id = ?", (sid,)).fetchone())


def sessions_list(conn):
    rows = conn.execute("SELECT * FROM test_session ORDER BY id DESC").fetchall()
    return {"count": len(rows), "sessions": [_session_row(r) for r in rows]}


def scoring_context(conn, event_id, age_group=None, scoring_column=None):
    """Which age group and column to score this event with. The cadet's stored sex and birth
    date win (age on the session's date); the grader's picks are used only when nothing is
    on file. Returns (age_group, column, where each came from)."""
    row = conn.execute(
        "SELECT c.birth_date, c.sex, s.session_date FROM fitness_event e "
        "JOIN cadet c ON c.id = e.cadet_id JOIN test_session s ON s.id = e.session_id "
        "WHERE e.id = ?", (event_id,)).fetchone()
    if row is None:
        raise NotFound(f"event {event_id} not found")
    source = {"age_group": "grader", "scoring_column": "grader"}
    if row["sex"]:
        scoring_column = scoring.COLUMN_FOR_SEX[row["sex"]]
        source["scoring_column"] = "sex_on_file"
    if row["birth_date"]:
        age = identity.age_on(row["birth_date"], row["session_date"])
        age_group = scoring.age_group_for(age)        # under 17: ScoringError, 400
        source["age_group"] = "birth_date_on_file"
    if not age_group:
        raise ValueError("Field 'age_group': required (no birth date on file for this cadet)")
    if not scoring_column:
        raise ValueError("Field 'scoring_column': required (no sex on file for this cadet)")
    return age_group, scoring_column, source


def add_component(conn, actor_id, event_id, component, raw_value, age_group=None,
                  scoring_column=None):
    """Contract v1: the grader sends the raw result. The points come from the official tables
    (scoring.py), never from the client. The age group and column come from the cadet's
    stored birth date and sex when they are on file. One Vault call."""
    age_group, scoring_column, source = scoring_context(conn, event_id, age_group, scoring_column)
    points, raw_text = scoring.points(component, raw_value, age_group, scoring_column)
    fitness.record_component(conn, actor_id, event_id, component, raw_text, points)
    return {"event_id": event_id, "component": component, "raw_value": raw_text,
            "points": points, "age_group": age_group, "scoring_column": scoring_column,
            "context_source": source, "standards_status": scoring.STANDARDS_STATUS}


def submit(conn, actor_id, event_id):
    fitness.submit(conn, actor_id, event_id)
    return _view(conn, event_id)


# ---- IOCT (timing) writes ----------------------------------------------------
# Same rule: one Vault call per POST, and the Vault writes the record and its audit entry
# in one transaction.

def ioct_pair(conn, actor_id, session_id, barcode, tag_uid, client_ref=None, edipi=None,
              manual=None, card_name=None, birth_date=None, sex=None):
    edipi_hash, filled = resolve_cadet_hash(conn, actor_id, barcode, edipi, manual, card_name,
                                            birth_date, sex)
    event_id = ioct.pair(conn, actor_id, session_id, edipi_hash, tag_uid, client_ref)
    return _with_profile(conn, _view(conn, event_id), edipi_hash, filled)


def gate_read(conn, actor_id, session_id, tag_uid, gate, read_at_ms, gate_device,
              client_ref=None):
    read_id = ioct.record_gate_read(conn, actor_id, session_id, tag_uid, gate, read_at_ms,
                                    gate_device, client_ref)
    return {"gate_read_id": read_id}


def compute_run(conn, actor_id, event_id):
    elapsed_ms = ioct.compute_run(conn, actor_id, event_id)
    return {"event_id": event_id, "elapsed_ms": elapsed_ms,
            "elapsed": fitness.format_elapsed(elapsed_ms)}


# ---- corrections (PBI-08 L31) ------------------------------------------------
# A correction never overwrites a saved score. `supersede` keeps the old event, marks it
# SUPERSEDED, and opens a new event whose supersedes_event_id points at the original, with
# its own audit entry. `reopen` sends a disputed or submitted event back to ENTERED (the audit
# log keeps the old scorecard). Each is one Vault call, so one audit entry.

def reopen(conn, actor_id, event_id, note):
    fitness.reopen(conn, actor_id, event_id, note)
    return {"event_id": event_id, "status": fitness.get_event(conn, event_id)["status"]}


def supersede(conn, actor_id, event_id, reason):
    new_id = fitness.supersede(conn, actor_id, event_id, reason)
    return {"superseded_event_id": event_id, "new_event_id": new_id,
            "status": fitness.get_event(conn, new_id)["status"]}


# ---- attendance (PBI-09 L32, SR-2) -------------------------------------------
# The Vault already refuses a mark for someone else's section or a cadet who is not
# enrolled, but a refused write rolls back, so it leaves no trace. SR-2 wants every refused
# attempt logged, so the Gatekeeper writes ONE rejected-attempt audit entry (its own small
# transaction, after the failed write rolled back) and then re-raises the error as a 403.
# The entry names the section, date and reason only: no barcode, no ID, no cadet hash.

def _log_rejected(conn, actor_id, section_id, class_date, reason):
    with db.transaction(conn):
        audit.append(conn, function="ATTENDANCE", action="ATTENDANCE_REJECTED",
                     actor_id=actor_id, entity_type="class_section", entity_id=section_id,
                     data={"class_date": class_date, "reason": reason})


def attendance_mark(conn, actor_id, section_id, class_date, status, barcode=None,
                    client_ref=None, cadet_id=None, edipi=None):
    """Scan a card (`barcode`) to mark a cadet, or send `cadet_id` (from the roster) to correct
    one row by hand. Exactly one of the two. Marking again with a different status is a
    correction: the Vault keeps the old status in the audit entry."""
    if (barcode is None and edipi is None) == (cadet_id is None):
        raise ValueError("Field 'barcode': send the card (barcode or edipi), or cadet_id (from the "
                         "roster) to correct a row, but not both and not neither.")
    if cadet_id is None:
        edipi_hash = hash_identity(barcode, edipi)
    else:
        row = conn.execute("SELECT edipi_hash FROM cadet WHERE id = ?", (cadet_id,)).fetchone()
        edipi_hash = row["edipi_hash"] if row is not None else None  # unknown id: not on a roster
    try:
        if edipi_hash is None:
            raise NotFound("cadet not found")
        att_id = attendance.mark(conn, actor_id, section_id, edipi_hash, class_date,
                                 status, client_ref)
    except (PermissionDenied, NotFound) as exc:
        reason = str(exc)
        if isinstance(exc, NotFound) and "section" not in reason:
            reason = "cadet is not enrolled in this section"
            exc = PermissionDenied(reason)  # a cadet we do not know is not on any roster
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        _log_rejected(conn, actor_id, section_id, class_date, reason)
        raise exc
    who = identity.cadet_by_hash(conn, edipi_hash)
    return {"attendance_id": att_id, "section_id": section_id, "class_date": class_date,
            "status": status, "cadet_name": f"{who['last_name']}, {who['first_name']}"}


def attendance_roster(conn, actor_id, section_id, class_date):
    sec = conn.execute("SELECT instructor_id FROM class_section WHERE id = ?",
                       (section_id,)).fetchone()
    if sec is None:
        raise NotFound(f"section {section_id} not found")
    if sec["instructor_id"] != actor_id:
        _log_rejected(conn, actor_id, section_id, class_date,
                      "only this section's instructor can view the roster")
        raise PermissionDenied("only this section's instructor can view the roster")
    return {"section_id": section_id, "class_date": class_date,
            "roster": attendance.roster(conn, section_id, class_date)}


# ---- who is this card? (CAC sign-in, lookup, registration) -------------------------
# The scanner page parses the card on the device and sends the 10 digit DoD ID over HTTPS. It is
# hashed here with the secret key (the page never holds it) and never stored, logged or returned.
# Staff and cadets live in the Vault (app_user and cadet tables, keyed by the hash). A scan
# IDENTIFIES a person, it does not prove it is them: anyone holding a photo of a card barcode could
# present it. Real proof needs the card chip and a reader, which is out of scope.

SIGNIN_ROLES = {"grader": {"grader", "oic"}}   # position -> Vault roles allowed to sign in as it
REGISTER_ROLES = {"grader", "oic", "instructor", "cadet"}


def _log_core(conn, actor_id, action, data):
    with db.transaction(conn):
        audit.append(conn, function="CORE", action=action, actor_id=actor_id,
                     entity_type="app_user", entity_id=actor_id, data=data)


def cac_signin(conn, edipi, position):
    """Returns what the caller needs to issue a session: kind, actor_id or cadet hash, role, name.
    Raises PermissionDenied (403) if this card is not registered for that position. Each refusal
    is written to the audit log (position and reason only, never an ID or hash)."""
    h = hash_identity(None, edipi)
    if position == "grader":
        row = conn.execute("SELECT id, display_name, role FROM app_user WHERE edipi_hash = ? "
                           "AND active = 1", (h,)).fetchone()
        if row is None or row["role"] not in SIGNIN_ROLES["grader"]:
            _log_core(conn, None, "SIGN_IN_REFUSED",
                      {"position": position, "reason": "card is not a registered grader or OIC"})
            raise PermissionDenied("This card is not registered as a grader or OIC.")
        _log_core(conn, row["id"], "SIGNED_IN", {"position": position, "role": row["role"]})
        return {"kind": "staff", "actor_id": row["id"], "role": row["role"],
                "name": row["display_name"], "cadet_hash": None}
    row = conn.execute("SELECT last_name, first_name FROM cadet WHERE edipi_hash = ? AND active = 1",
                       (h,)).fetchone()
    if row is None:
        _log_core(conn, None, "SIGN_IN_REFUSED",
                  {"position": position, "reason": "card is not a registered cadet"})
        raise PermissionDenied("This card is not registered as a cadet.")
    _log_core(conn, None, "SIGNED_IN", {"position": position, "role": "cadet"})
    return {"kind": "cadet", "actor_id": None, "role": "cadet",
            "name": f"{row['last_name']}, {row['first_name']}", "cadet_hash": h}


def identity_lookup(conn, edipi=None, manual=None, card_name=None, birth_date=None):
    """As _identity_lookup, plus what the grading screen needs: the cadet's sex and age group
    today, from what is on file (or from the card's birth date for a cadet not on file yet).
    The birth date itself is never returned."""
    out = _identity_lookup(conn, edipi, manual, card_name)
    birth_date = identity.check_birth_date(birth_date)
    today = clock.now_iso()[:10]
    row = None
    if out.get("found") and out.get("kind") == "cadet":
        if manual is not None:
            key = identity.load_edipi_key()
            c = identity.cadet_by_match_hash(conn, identity.hash_match(
                manual["first_name"], manual["last_name"], manual["last4"], key))
            row = c or _legacy_same_name(conn, manual["first_name"], manual["last_name"])
        else:
            row = _cadet_by_hash_row(conn, hash_identity(None, edipi))
            if row is None and card_name is not None:
                row = identity.cadet_by_match_hash(conn, identity.hash_match(
                    card_name["first_name"], card_name["last_name"], edipi.strip()[-4:],
                    identity.load_edipi_key()))
    if row is not None:
        p = profile_summary(conn, row["id"], today)
        out.update({"sex": p["sex"], "age_group": p["age_group"],
                    "age_group_from": "birth_date_on_file" if p["has_birth_date"] else None})
        if not p["has_birth_date"] and birth_date:
            out.update({"age_group": _age_group(birth_date, today), "age_group_from": "card"})
    elif out.get("kind") != "staff":
        out.update({"sex": None, "age_group": _age_group(birth_date, today),
                    "age_group_from": "card" if birth_date else None})
    return out


def _identity_lookup(conn, edipi=None, manual=None, card_name=None):
    """A grader scans a cadet's card (or types name and last four) to confirm who it is. Returns
    the name the database holds, never the hash. Read only. A person not in the database yet is
    reported as found=False with `new_name`: they are added the moment they are first graded."""
    key = identity.load_edipi_key()
    if manual is not None:
        mh = identity.hash_match(manual["first_name"], manual["last_name"], manual["last4"], key)
        c = identity.cadet_by_match_hash(conn, mh)
        if c is not None:
            return {"found": True, "kind": "cadet", "name": f"{c['last_name']}, {c['first_name']}",
                    "role": "cadet", "via": "name_and_last4"}
        old = _legacy_same_name(conn, manual["first_name"], manual["last_name"])
        if old is not None:
            return {"found": True, "kind": "cadet", "name": f"{old['last_name']}, {old['first_name']}",
                    "role": "cadet", "via": "name_only"}
        return {"found": False, "kind": "unknown", "name": None, "role": None,
                "new_name": f"{_nice(manual['last_name'].strip())}, {_nice(manual['first_name'].strip())}"}
    h = hash_identity(None, edipi)
    c = conn.execute("SELECT last_name, first_name FROM cadet WHERE edipi_hash = ? AND active = 1",
                     (h,)).fetchone()
    if c is None and card_name is not None:
        mh = identity.hash_match(card_name["first_name"], card_name["last_name"], edipi.strip()[-4:], key)
        c = identity.cadet_by_match_hash(conn, mh)
    if c is not None:
        return {"found": True, "kind": "cadet", "name": f"{c['last_name']}, {c['first_name']}",
                "role": "cadet"}
    u = conn.execute("SELECT display_name, role FROM app_user WHERE edipi_hash = ? AND active = 1",
                     (h,)).fetchone()
    if u is not None:
        return {"found": True, "kind": "staff", "name": u["display_name"], "role": u["role"]}
    out = {"found": False, "kind": "unknown", "name": None, "role": None}
    if card_name is not None:
        out["new_name"] = f"{_nice(card_name['last_name'].strip())}, {_nice(card_name['first_name'].strip())}"
    return out


def _company_id(conn, actor_id, name):
    """The company row for a name, made if it does not exist yet. None when no name is given."""
    if not name:
        return None
    row = conn.execute("SELECT id FROM company WHERE name = ?", (name,)).fetchone()
    return row["id"] if row is not None else identity.add_company(conn, actor_id, name)


def register_person(conn, actor_id, edipi, first_name, last_name, role, company=None,
                    class_year=None):
    """Admin adds one person. A cadet goes in the cadet table (with an optional company and class
    year), everyone else in app_user. The person is one Vault call (one transaction, one audit
    entry)."""
    if role not in REGISTER_ROLES:
        raise ValueError("Field 'role': must be one of " + str(sorted(REGISTER_ROLES)) + ".")
    h = hash_identity(None, edipi)
    if (conn.execute("SELECT 1 FROM cadet WHERE edipi_hash = ?", (h,)).fetchone()
            or conn.execute("SELECT 1 FROM app_user WHERE edipi_hash = ?", (h,)).fetchone()):
        raise InvalidTransition("This person is already registered.")
    last, first = last_name.strip(), first_name.strip()
    if role == "cadet":
        identity.add_cadet(conn, actor_id, h, last, first,
                           _company_id(conn, actor_id, (company or "").strip() or None),
                           class_year)
    else:
        identity.add_user(conn, actor_id, f"{last}, {first}", role, h)
    return {"registered": True, "name": f"{last}, {first}", "role": role}


def people(conn):
    """Everyone registered with a card, by name and role. No hashes, no IDs."""
    out = [{"name": r["display_name"], "kind": "staff", "role": r["role"], "active": bool(r["active"])}
           for r in conn.execute("SELECT display_name, role, active FROM app_user "
                                 "WHERE edipi_hash IS NOT NULL ORDER BY display_name")]
    out += [{"name": f"{r['last_name']}, {r['first_name']}", "kind": "cadet", "role": "cadet",
             "active": bool(r["active"])}
            for r in conn.execute("SELECT last_name, first_name, active FROM cadet "
                                  "ORDER BY last_name, first_name")]
    return {"count": len(out), "people": out}


# ---- results read (Demo 3, PBI-08) -------------------------------------------
# Read only: nothing here writes to the Vault. Staff roles that may grade (grader, oic) see every
# score. A cadet sees only the scores that belong to the hash on their own credential. The
# caller never names a cadet, so there is no parameter a cadet could change to see another's.
# The cadet's ID hash is left out of the response for everyone.

def results(conn, cadet_hash=None, test_type=None, session_id=None):
    sql = ("SELECT e.id FROM fitness_event e JOIN cadet c ON c.id = e.cadet_id WHERE 1 = 1")
    params = []
    if cadet_hash is not None:
        sql += " AND c.edipi_hash = ?"
        params.append(cadet_hash)
    if test_type is not None:
        sql += " AND e.test_type = ?"
        params.append(test_type)
    if session_id is not None:
        sql += " AND e.session_id = ?"
        params.append(session_id)
    out = []
    for row in conn.execute(sql + " ORDER BY e.id", params).fetchall():
        view = _view(conn, row["id"])
        view["scorecard"].pop("cadet_edipi_hash", None)
        out.append(view)
    return {"scope": "own" if cadet_hash is not None else "all", "count": len(out),
            "results": out}


# ---- cadet records (OIC look-up, cadet's own record) --------------------------
# Read only, except that an OIC opening a cadet's record leaves one audit entry saying who looked
# (a record of who read personal information is part of handling it). The cadet's ID hash is never
# returned. The caller names a cadet by the database's own number, which is not an identifier from
# the card, and a cadet token cannot use it: a cadet reaches only their own record through /v0/me.

def _cadet_row(conn, cadet_id):
    row = conn.execute(
        "SELECT c.id, c.last_name, c.first_name, c.class_year, c.active, co.name AS company "
        "FROM cadet c LEFT JOIN company co ON co.id = c.company_id WHERE c.id = ?",
        (cadet_id,)).fetchone()
    if row is None:
        raise NotFound(f"Cadet {cadet_id} not found.")
    return row


def _cadet_head(row):
    return {"cadet_id": row["id"], "name": f"{row['last_name']}, {row['first_name']}",
            "company": row["company"], "class_year": row["class_year"],
            "active": bool(row["active"])}


def _attendance_summary(conn, cadet_id):
    out = {"PRESENT": 0, "LATE": 0, "ABSENT": 0, "EXCUSED": 0}
    for r in conn.execute("SELECT status, COUNT(*) AS n FROM attendance WHERE cadet_id = ? "
                          "GROUP BY status", (cadet_id,)):
        out[r["status"]] = r["n"]
    return out


def _latest(conn, cadet_id, test_type):
    """The newest score that still counts (not replaced by a correction), or None."""
    row = conn.execute(
        "SELECT id FROM fitness_event WHERE cadet_id = ? AND test_type = ? AND status != 'SUPERSEDED' "
        "ORDER BY id DESC LIMIT 1", (cadet_id, test_type)).fetchone()
    if row is None:
        return None
    v = _view(conn, row["id"])
    g = v.get("grading") or {}
    if test_type == "AFT":
        return {"status": v["status"], "total_points": v["scorecard"].get("total_points"),
                "result": g.get("result")}
    run = v["scorecard"].get("ioct")
    return {"status": v["status"], "elapsed": run["elapsed"] if run else None,
            "grades": {c: x["grade"] for c, x in (g.get("by_column") or {}).items()}}


def cadet_directory(conn):
    """Every cadet in the database with a one-line summary. The page searches this list."""
    out = []
    for r in conn.execute(
            "SELECT c.id, c.last_name, c.first_name, c.class_year, c.active, co.name AS company "
            "FROM cadet c LEFT JOIN company co ON co.id = c.company_id "
            "ORDER BY c.last_name, c.first_name"):
        item = _cadet_head(r)
        item["aft"] = _latest(conn, r["id"], "AFT")
        item["ioct"] = _latest(conn, r["id"], "IOCT")
        item["attendance"] = _attendance_summary(conn, r["id"])
        out.append(item)
    return {"count": len(out), "cadets": out}


def _profile(conn, cadet_id):
    head = _cadet_head(_cadet_row(conn, cadet_id))
    results = []
    for r in conn.execute("SELECT id FROM fitness_event WHERE cadet_id = ? ORDER BY id", (cadet_id,)):
        v = _view(conn, r["id"])
        v["scorecard"].pop("cadet_edipi_hash", None)
        results.append(v)
    records = [dict(r) for r in conn.execute(
        "SELECT s.course, s.section, a.class_date, a.status FROM attendance a "
        "JOIN class_section s ON s.id = a.section_id WHERE a.cadet_id = ? "
        "ORDER BY a.class_date DESC, a.id DESC LIMIT 30", (cadet_id,))]
    sections = [dict(r) for r in conn.execute(
        "SELECT s.course, s.section, s.period FROM enrollment e "
        "JOIN class_section s ON s.id = e.section_id WHERE e.cadet_id = ? ORDER BY s.course, s.section",
        (cadet_id,))]
    return {"cadet": head, "results": results, "sections": sections,
            "attendance": {"summary": _attendance_summary(conn, cadet_id), "records": records}}


def cadet_profile(conn, actor_id, cadet_id):
    """One cadet's full record, for an OIC. Opening it is written to the audit log."""
    out = _profile(conn, cadet_id)
    _log_core(conn, actor_id, "CADET_RECORD_VIEWED", {"cadet_id": cadet_id})
    return out


def my_profile(conn, cadet_hash=None, actor_id=None):
    """The caller's own record. A cadet credential is tied to a hashed ID and nothing else.
    A staff credential returns only the staff member's name and role."""
    if cadet_hash is not None:
        row = conn.execute("SELECT id FROM cadet WHERE edipi_hash = ? AND active = 1",
                           (cadet_hash,)).fetchone()
        if row is None:
            raise NotFound("No active cadet record for this sign-in.")
        out = _profile(conn, row["id"])
        out["kind"] = "cadet"
        return out
    u = conn.execute("SELECT display_name, role FROM app_user WHERE id = ?", (actor_id,)).fetchone()
    return {"kind": "staff", "name": u["display_name"], "role": u["role"]}


def correct_cadet_profile(conn, actor_id, cadet_id, reason, birth_date=None, sex=None):
    """OIC: fix a stored birth date or sex. Answers with the new sex and age group, never the
    birth date. Scores already saved are not re-scored (use supersede for that)."""
    identity.correct_profile(conn, actor_id, cadet_id, reason, birth_date, sex)
    return {"cadet_id": cadet_id, **profile_summary(conn, cadet_id)}
