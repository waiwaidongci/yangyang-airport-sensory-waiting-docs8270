"""Reply spot-check batches over six inquiry answers.

A supervisor opens one batch per shift: six distinct question identifiers,
each pointing at one answer occurrence.  Both counters act under the
supervisor's account.  Ticket construction runs inside one write
transaction so the two counters cannot build the same batch twice; ticket
registration uses a single-row unique registration so concurrent draws of
different ticket numbers keep exactly one winner and retries never replace
the recorded ticket or the report.

Issuability is snapshotted when the batch is made.  Later rule changes,
reopened corridors or follow-up questions never alter what the report says
about that moment.  Current material and permission checks still gate any
later issuance of a reviewed reply.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import releases, sampling

SPOT_REPLIES = sampling.REPLY_COUNT
TICKET_NUMBERS = tuple(range(1, sampling.TICKET_COUNT + 1))


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS spot_batches (
        batch_id TEXT PRIMARY KEY,
        supervisor TEXT NOT NULL,
        min_comparisons INTEGER NOT NULL,
        max_worst_miss INTEGER NOT NULL,
        named_pairs TEXT NOT NULL,
        tickets TEXT NOT NULL,
        comparisons INTEGER NOT NULL,
        worst_miss INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS spot_replies (
        batch_id TEXT NOT NULL REFERENCES spot_batches(batch_id),
        position INTEGER NOT NULL CHECK(position BETWEEN 1 AND 6),
        question_id TEXT NOT NULL,
        answer_seq INTEGER NOT NULL,
        issuable_snapshot INTEGER NOT NULL,
        snapshot_reason TEXT NOT NULL,
        material_version TEXT NOT NULL,
        PRIMARY KEY(batch_id,position),
        UNIQUE(question_id,answer_seq)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS spot_registrations (
        batch_id TEXT PRIMARY KEY REFERENCES spot_batches(batch_id),
        ticket_number INTEGER NOT NULL CHECK(ticket_number BETWEEN 1 AND 6),
        report TEXT NOT NULL,
        registered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS spot_reviews (
        batch_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        outcome TEXT NOT NULL CHECK(outcome IN ('passed','rejected')),
        note TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(batch_id,position),
        FOREIGN KEY(batch_id,position) REFERENCES spot_replies(batch_id,position)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS spot_issuances (
        batch_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        guide_id TEXT NOT NULL,
        material_version TEXT NOT NULL,
        receipt TEXT NOT NULL,
        issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(batch_id,position),
        FOREIGN KEY(batch_id,position) REFERENCES spot_replies(batch_id,position)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS spot_material_versions (
        material_version TEXT PRIMARY KEY,
        published_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")


def _identifier(raw, field):
    return releases.key(raw[field])


def _batch(db, batch_id):
    row = db.execute("SELECT * FROM spot_batches WHERE batch_id=?",
                     (releases.key(batch_id),)).fetchone()
    if row is None:
        raise ServiceError(404, "spot_batch_unknown", "Spot-check batch is unavailable")
    return dict(row)


def _require_supervisor(db, batch, supervisor):
    actor = releases.key(supervisor)
    if actor != batch["supervisor"]:
        raise ServiceError(403, "spot_supervisor_denied", "Only the owning supervisor can use this batch")
    return actor


def _replies_payload(raw):
    replies = raw.get("replies")
    if not isinstance(replies, list) or len(replies) != SPOT_REPLIES:
        raise ValueError("Provide exactly six replies")
    questions, seen = [], set()
    for index, item in enumerate(replies, 1):
        releases.fields(item, ("question_id", "answer_seq", "issuable", "reason", "material_version"))
        question = releases.key(item["question_id"])
        answer_seq = releases.integer(item["answer_seq"], 1)
        if question in seen:
            raise ValueError("Question identifiers within a batch must be distinct")
        seen.add(question)
        if not isinstance(item["issuable"], bool):
            raise ValueError("Issuable snapshot must be a boolean")
        reason = releases.text(item["reason"], 280)
        material = releases.key(item["material_version"])
        questions.append((index, question, answer_seq, int(item["issuable"]), reason, material))
    return questions


def _ensure_material(db, material_version):
    db.execute("INSERT OR IGNORE INTO spot_material_versions(material_version) VALUES(?)",
               (material_version,))


def make_batch(db, raw):
    releases.fields(raw, ("batch_id", "supervisor", "replies", "named_pairs",
                          "min_comparisons", "max_worst_miss"))
    batch_id = releases.key(raw["batch_id"])
    supervisor = releases.key(raw["supervisor"])
    lower = releases.integer(raw["min_comparisons"], 0)
    upper = releases.integer(raw["max_worst_miss"], 0, sampling.TICKET_COUNT)
    named_pairs = sampling.normalise_pairs(raw["named_pairs"])
    replies = _replies_payload(raw)

    existing = db.execute("SELECT batch_id FROM spot_batches WHERE batch_id=?", (batch_id,)).fetchone()
    if existing:
        raise ServiceError(409, "spot_batch_exists", "Batch identifier is already in use")
    # Each answer occurrence participates in at most one batch, across both counters.
    occupied = db.execute("""SELECT question_id,answer_seq FROM spot_replies
                             WHERE (question_id,answer_seq) IN
                             (VALUES {})""".format(",".join("(?,?)" for _ in replies)),
                          [value for _, question, seq, *_ in replies for value in (question, seq)]).fetchall()
    if occupied:
        raise ServiceError(409, "spot_reply_already_batched",
                           "Each answer occurrence can participate in only one batch")

    chosen = sampling.DESIGN_BOOK.select(named_pairs, lower, upper)
    if chosen is None:
        raise ServiceError(422, "spot_design_infeasible",
                           "No six-ticket design satisfies both the comparison and worst-miss limits")

    for _, _, _, _, _, material in replies:
        _ensure_material(db, material)
    db.execute("""INSERT INTO spot_batches
                  (batch_id,supervisor,min_comparisons,max_worst_miss,named_pairs,tickets,
                   comparisons,worst_miss) VALUES(?,?,?,?,?,?,?,?)""",
               (batch_id, supervisor, lower, upper, encode(sorted(named_pairs)),
                encode(sampling.design_summary(chosen["design"])),
                chosen["comparisons"], chosen["worst_miss"]))
    db.executemany("""INSERT INTO spot_replies
                      (batch_id,position,question_id,answer_seq,issuable_snapshot,
                       snapshot_reason,material_version) VALUES(?,?,?,?,?,?,?)""",
                   [(batch_id, *row) for row in replies])
    return read_batch(db, {"batch_id": batch_id, "supervisor": supervisor})


def _reply_rows(db, batch_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM spot_replies WHERE batch_id=? ORDER BY position", (batch_id,))]


def read_batch(db, raw):
    releases.fields(raw, ("batch_id", "supervisor"))
    batch = _batch(db, raw["batch_id"])
    _require_supervisor(db, batch, raw["supervisor"])
    rows = _reply_rows(db, batch["batch_id"])
    registration = db.execute("SELECT * FROM spot_registrations WHERE batch_id=?",
                              (batch["batch_id"],)).fetchone()
    return {
        "batch_id": batch["batch_id"],
        "supervisor": batch["supervisor"],
        "tickets": json.loads(batch["tickets"]),
        "comparison_total": batch["comparisons"],
        "worst_miss": batch["worst_miss"],
        "limits": {"min_comparisons": batch["min_comparisons"],
                   "max_worst_miss": batch["max_worst_miss"]},
        "named_pairs": json.loads(batch["named_pairs"]),
        "pair_comparisons": sampling.pair_comparison_counts(
            tuple(tuple(pos - 1 for pos in ticket)
                  for ticket in json.loads(batch["tickets"]).values())),
        "replies": [
            {"position": row["position"], "question_id": row["question_id"],
             "answer_seq": row["answer_seq"], "issuable_at_batch_time": bool(row["issuable_snapshot"]),
             "snapshot_reason": row["snapshot_reason"],
             "material_version": row["material_version"]}
            for row in rows
        ],
        "registered": registration is not None,
        "ticket_number": None if registration is None else registration["ticket_number"],
    }


def _report(db, batch, ticket_number):
    positions = sampling.ticket_positions(
        tuple(tuple(pos - 1 for pos in ticket)
              for ticket in json.loads(batch["tickets"]).values()), ticket_number)
    placeholders = ",".join("?" for _ in positions)
    rows = db.execute(
        f"SELECT position,issuable_snapshot FROM spot_replies WHERE batch_id=? AND position IN ({placeholders})",
        (batch["batch_id"], *positions)).fetchall()
    issuable = sum(row["issuable_snapshot"] for row in rows)
    sampled = len(positions)
    return {
        "batch_id": batch["batch_id"],
        "ticket_number": ticket_number,
        "sampled_positions": list(positions),
        "sampled_count": sampled,
        "issuable_sampled": issuable,
        "issuable_ratio": [issuable, sampled],
        "issuable_percent": round(issuable / sampled, 4),
        "estimated_issuable_total": issuable * SPOT_REPLIES // sampled,
        "note": "2 times the sampled issuable count is unbiased for the six-reply total",
    }


def register_draw(db, raw):
    releases.fields(raw, ("batch_id", "supervisor", "ticket_number"))
    batch = _batch(db, raw["batch_id"])
    _require_supervisor(db, batch, raw["supervisor"])
    ticket_number = releases.integer(raw["ticket_number"], 1, sampling.TICKET_COUNT)

    registration = db.execute("SELECT * FROM spot_registrations WHERE batch_id=?",
                              (batch["batch_id"],)).fetchone()
    if registration is not None:
        # Concurrent counters and retries all observe the single committed draw.
        return {"batch_id": batch["batch_id"], "replayed": True,
                "ticket_number": registration["ticket_number"],
                "report": json.loads(registration["report"])}

    report = _report(db, batch, ticket_number)
    db.execute("INSERT INTO spot_registrations(batch_id,ticket_number,report) VALUES(?,?,?)",
               (batch["batch_id"], ticket_number, encode(report)))
    return {"batch_id": batch["batch_id"], "replayed": False,
            "ticket_number": ticket_number, "report": report}


def read_report(db, raw):
    releases.fields(raw, ("batch_id", "supervisor"))
    batch = _batch(db, raw["batch_id"])
    _require_supervisor(db, batch, raw["supervisor"])
    registration = db.execute("SELECT * FROM spot_registrations WHERE batch_id=?",
                              (batch["batch_id"],)).fetchone()
    if registration is None:
        raise ServiceError(409, "spot_not_registered", "No ticket has been registered for this batch")
    return json.loads(registration["report"])


def _drawn_positions(db, batch_id):
    registration = db.execute("SELECT ticket_number FROM spot_registrations WHERE batch_id=?",
                              (batch_id,)).fetchone()
    if registration is None:
        raise ServiceError(409, "spot_not_registered", "Register the drawn ticket before this action")
    batch = _batch(db, batch_id)
    return set(sampling.ticket_positions(
        tuple(tuple(pos - 1 for pos in ticket)
              for ticket in json.loads(batch["tickets"]).values()),
        registration["ticket_number"]))


def _drawn_reply(db, batch_id, position):
    position = releases.integer(position, 1, SPOT_REPLIES)
    row = db.execute("SELECT * FROM spot_replies WHERE batch_id=? AND position=?",
                     (batch_id, position)).fetchone()
    if row is None:
        raise ServiceError(404, "spot_reply_unknown", "Reply position is unavailable in this batch")
    if position not in _drawn_positions(db, batch_id):
        raise ServiceError(422, "spot_review_outside_sample",
                           "Late review only covers the three replies drawn in this batch")
    return dict(row)


def record_review(db, raw):
    releases.fields(raw, ("batch_id", "supervisor", "position", "outcome"), ("note",))
    batch = _batch(db, raw["batch_id"])
    _require_supervisor(db, batch, raw["supervisor"])
    reply = _drawn_reply(db, batch["batch_id"], raw["position"])
    if raw["outcome"] not in ("passed", "rejected"):
        raise ValueError("Outcome must be passed or rejected")
    note = releases.text(raw.get("note", ""), 280)
    previous = db.execute("SELECT outcome,note FROM spot_reviews WHERE batch_id=? AND position=?",
                          (batch["batch_id"], reply["position"])).fetchone()
    if previous is not None:
        if (previous["outcome"], previous["note"]) != (raw["outcome"], note):
            raise ServiceError(409, "spot_review_conflict",
                               "The review decision for this reply is already recorded")
        return {"batch_id": batch["batch_id"], "position": reply["position"],
                "outcome": previous["outcome"], "replayed": True}
    db.execute("INSERT INTO spot_reviews(batch_id,position,outcome,note) VALUES(?,?,?,?)",
               (batch["batch_id"], reply["position"], raw["outcome"], note))
    return {"batch_id": batch["batch_id"], "position": reply["position"],
            "outcome": raw["outcome"], "replayed": False}


def _current_material(db, material_version):
    row = db.execute("SELECT material_version FROM spot_material_versions WHERE material_version=?",
                     (material_version,)).fetchone()
    if row is None:
        raise ServiceError(409, "spot_material_unknown",
                           "Current material version has not been published to this service")


def issue_guide(db, raw):
    releases.fields(raw, ("batch_id", "supervisor", "position", "guide_id",
                          "current_material_version", "permission_ok", "material_ok"))
    batch = _batch(db, raw["batch_id"])
    _require_supervisor(db, batch, raw["supervisor"])
    reply = _drawn_reply(db, batch["batch_id"], raw["position"])
    guide_id = releases.key(raw["guide_id"])
    current_material = releases.key(raw["current_material_version"])
    _current_material(db, current_material)
    if not isinstance(raw["permission_ok"], bool) or not isinstance(raw["material_ok"], bool):
        raise ValueError("Permission and material checks must be booleans")

    review = db.execute("SELECT outcome FROM spot_reviews WHERE batch_id=? AND position=?",
                        (batch["batch_id"], reply["position"])).fetchone()
    if review is None:
        raise ServiceError(409, "spot_review_missing", "A review decision is required before issuance")
    if review["outcome"] == "rejected":
        raise ServiceError(410, "spot_reply_rejected",
                           "The reviewed answer was judged wrong and cannot be issued")
    if not raw["permission_ok"]:
        raise ServiceError(403, "spot_permission_denied", "Current permission check refused issuance")
    if not raw["material_ok"]:
        raise ServiceError(410, "spot_material_stale", "Current material check refused issuance")

    previous = db.execute("SELECT * FROM spot_issuances WHERE batch_id=? AND position=?",
                          (batch["batch_id"], reply["position"])).fetchone()
    if previous is not None:
        return {"batch_id": batch["batch_id"], "position": reply["position"],
                "guide_id": previous["guide_id"], "receipt": previous["receipt"],
                "material_version": previous["material_version"], "replayed": True}
    receipt = payload_hash({"batch_id": batch["batch_id"], "position": reply["position"],
                            "guide_id": guide_id, "material_version": current_material})
    db.execute("""INSERT INTO spot_issuances
                  (batch_id,position,guide_id,material_version,receipt) VALUES(?,?,?,?,?)""",
               (batch["batch_id"], reply["position"], guide_id, current_material, receipt))
    return {"batch_id": batch["batch_id"], "position": reply["position"],
            "guide_id": guide_id, "receipt": receipt,
            "material_version": current_material, "replayed": False}


def publish_material(db, raw):
    releases.fields(raw, ("material_version",))
    material = releases.key(raw["material_version"])
    _ensure_material(db, material)
    return {"material_version": material}


def receipt_lookup(db, raw):
    """Already issued guides remain traceable by their original guide identifier."""
    releases.fields(raw, ("guide_id",))
    guide_id = releases.key(raw["guide_id"])
    row = db.execute("SELECT * FROM spot_issuances WHERE guide_id=?", (guide_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "spot_receipt_unknown", "No issued guide matches this identifier")
    return {"guide_id": row["guide_id"], "batch_id": row["batch_id"], "position": row["position"],
            "material_version": row["material_version"], "receipt": row["receipt"],
            "issued_at": row["issued_at"]}


ACTIONS = {
    "make-spot-batch": make_batch,
    "read-spot-batch": read_batch,
    "register-spot-draw": register_draw,
    "read-spot-report": read_report,
    "record-spot-review": record_review,
    "issue-spot-guide": issue_guide,
    "publish-spot-material": publish_material,
    "find-spot-receipt": receipt_lookup,
}

# Writes are safe to replay with the caller's Idempotency-Key; reads always re-check state.
REPLAY_ACTIONS = {
    "make-spot-batch", "register-spot-draw", "record-spot-review",
    "issue-spot-guide", "publish-spot-material",
}
