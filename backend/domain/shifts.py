"""Shift opening selection and the bad-bag void / replacement lifecycle.

A shift blind-tests at most four roasts. At opening the eligible pool is every
roast that already has a sealed score and has never been issued a blind code.
The three batches with the smallest gap between their top-two predicted class
probabilities are the model-uncertain picks; one further batch is drawn
uniformly at random from the remainder as the control.

The opening candidate set (with every probability gap and the RNG seed/state)
is snapshotted on the shift. Scores committed after opening are therefore
invisible to this shift and its replacements. A voided untested bag is revoked
together with its old blind code; its slot is refilled from the same snapshot
using the same leg rule (next smallest gap for an uncertain slot, a continued
seeded random draw for the control slot). Row locks plus a partial unique
index guarantee that concurrent replacements fill a slot exactly once and
that retries never reserve a second bag.
"""
import random
from datetime import datetime, timezone
from secrets import token_hex
from typing import Any

from fastapi import APIRouter, Depends, Header
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from core.access import allow
from core.db import transaction
from core.errors import DomainError

router = APIRouter(tags=["Blind shifts"])

MAX_PER_SHIFT = 4
UNCERTAIN_PICKS = 3
SHIFT_ADVISORY_LOCK = 884302
RANK_TIE_BREAK = "batch_code ascending"
RULE_TEXT = (
    "Pick the three scored, never-coded roasts with the smallest difference "
    "between the top-two predicted class probabilities, then draw one "
    "uniform random control from the remaining opening candidates; at most "
    "four bags per shift."
)
CLASS_KEYS = ("underdeveloped", "balanced", "overdeveloped")


def new_blind_code() -> str:
    """Generate the same CUP-<hex> blind code format as the panel packet flow."""
    return "CUP-" + token_hex(5).upper()


def probability_measure(evidence: Any, predicted: str | None, confidence: Any) -> dict:
    """Return top/second class probabilities and their gap from score evidence."""
    probabilities: dict[str, float] = {}
    if isinstance(evidence, dict) and isinstance(evidence.get("probabilities"), dict):
        for key in CLASS_KEYS:
            try:
                probabilities[key] = float(evidence["probabilities"].get(key, 0.0) or 0.0)
            except (TypeError, ValueError):
                probabilities[key] = 0.0
    if not probabilities and predicted in CLASS_KEYS:
        try:
            top = float(confidence or 0.0)
        except (TypeError, ValueError):
            top = 0.0
        probabilities = {key: (top if key == predicted else 0.0) for key in CLASS_KEYS}
    if len(probabilities) < 2:
        probabilities = {key: probabilities.get(key, 0.0) for key in CLASS_KEYS}
    ordered = sorted(probabilities.items(), key=lambda item: (-item[1], item[0]))
    (top_class, top_prob), (second_class, second_prob) = ordered[0], ordered[1]
    return {
        "top_class": top_class,
        "top_probability": top_prob,
        "second_class": second_class,
        "second_probability": second_prob,
        "gap": top_prob - second_prob,
    }


def candidate_from_row(row) -> dict:
    measure = probability_measure(row["evidence"], row["predicted_class"], row["confidence"])
    return {
        "batch_code": row["batch_code"],
        "blend_code": row["blend_code"],
        "roaster": row["roaster"],
        "scored_at": row["scored_at"],
        **measure,
    }


CANDIDATE_SQL = """
SELECT s.batch_code, s.predicted_class, s.confidence, s.evidence, s.scored_at,
       b.blend_code, b.roaster
FROM roast_scores s
JOIN roast_batches b ON b.code = s.batch_code
WHERE NOT EXISTS (
    SELECT 1 FROM blind_cups bc WHERE bc.batch_code = s.batch_code
)
ORDER BY s.scored_at ASC, s.batch_code ASC
"""


def load_candidates(conn) -> list[dict]:
    """Live opening pool: finished scores without any blind code ever issued."""
    return [candidate_from_row(row) for row in conn.execute(CANDIDATE_SQL).fetchall()]


def rank_candidates(candidates: list[dict]) -> list[dict]:
    ranked = sorted(candidates, key=lambda c: (c["gap"], c["batch_code"]))
    for index, candidate in enumerate(ranked, start=1):
        candidate["rank"] = index
    return ranked


def seed_rng(seed: int | str | None) -> tuple[str, random.Random]:
    if seed is None:
        seed_text = token_hex(16)
        return seed_text, random.Random(seed_text)
    if isinstance(seed, int):
        return str(seed), random.Random(seed)
    seed_text = str(seed)
    return seed_text, random.Random(seed_text)


def json_rng_state(state) -> list | None:
    if state is None:
        return None
    version, internal, gauss = state
    return [version, list(internal), gauss]


def restore_rng(state_json, seed_text: str) -> random.Random:
    rng = random.Random()
    if state_json:
        rng.setstate((state_json[0], tuple(state_json[1]), state_json[2] if len(state_json) > 2 else None))
    else:
        rng = random.Random(seed_text)
    return rng


def public_candidate(candidate: dict) -> dict:
    return {
        "rank": candidate.get("rank"),
        "batch_code": candidate["batch_code"],
        "blend_code": candidate.get("blend_code"),
        "roaster": candidate.get("roaster"),
        "scored_at": candidate.get("scored_at").isoformat() if hasattr(candidate.get("scored_at"), "isoformat") else candidate.get("scored_at"),
        "top_class": candidate["top_class"],
        "top_probability": candidate["top_probability"],
        "second_class": candidate["second_class"],
        "second_probability": candidate["second_probability"],
        "gap": candidate["gap"],
    }


def get_shift_ref(conn, ref: str | int, *, lock: bool = False):
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        query = "SELECT * FROM cupping_shifts WHERE id=%s"
        params: tuple = (int(ref),)
    else:
        query = "SELECT * FROM cupping_shifts WHERE code=%s"
        params = (str(ref),)
    if lock:
        query += " FOR UPDATE"
    row = conn.execute(query, params).fetchone()
    if row is None:
        raise DomainError(404, "Cupping shift not found")
    return row


DRAW_REASONS = {
    "gap_min": "Top-3 smallest top-two predicted probability gap (model-uncertain pick)",
    "random_control": "Uniform random control drawn from the remaining opening candidates",
    "gap_replacement": "Replacement follows the gap rule: next smallest unused opening gap",
    "random_replacement": "Replacement follows the control rule: seeded random draw from the remaining pool",
}


def sample_dict(row, *, replayed: bool = False) -> dict:
    return {
        "id": row["id"],
        "sample_id": row["id"],
        "shift_id": row["shift_id"],
        "slot_no": row["slot_no"],
        "slot": row["slot_no"],
        "leg": row["leg"],
        "selection_kind": row["leg"],
        "batch_code": row["batch_code"],
        "batch": row["batch_code"],
        "blind_code": row["blind_code"],
        "code": row["blind_code"],
        "draw_method": row["draw_method"],
        "selection_reason": DRAW_REASONS.get(row["draw_method"], ""),
        "gap": row["gap"],
        "probability_gap": row["gap"],
        "top_class": row["top_class"],
        "top_probability": row["top_probability"],
        "second_class": row["second_class"],
        "second_probability": row["second_probability"],
        "ranking_rank": row["ranking_rank"],
        "rank": row["ranking_rank"],
        "draw_index": row["draw_index"],
        "status": row["status"],
        "replaced_of_id": row["replaced_of_id"],
        "idempotency_key": row["idempotency_key"],
        "void_reason": row["void_reason"],
        "voided_at": row["voided_at"],
        "completed_at": row["completed_at"],
        "created_at": row["created_at"],
        "replayed": replayed,
    }


def shift_payload(conn, shift_id: int) -> dict:
    shift = conn.execute(
        "SELECT s.*, u.username AS opened_by_name FROM cupping_shifts s "
        "JOIN users u ON u.id = s.opened_by WHERE s.id=%s",
        (shift_id,),
    ).fetchone()
    samples = conn.execute(
        "SELECT * FROM shift_samples WHERE shift_id=%s ORDER BY slot_no, id", (shift_id,)
    ).fetchall()
    return {
        "id": shift["id"],
        "shift_id": shift["id"],
        "code": shift["code"],
        "shift_code": shift["code"],
        "status": shift["status"],
        "seed": shift["seed"],
        "rng_seed": shift["seed"],
        "rule": shift["rule"],
        "note": shift["note"],
        "idempotency_key": shift["idempotency_key"],
        "opened_by": shift["opened_by"],
        "opened_by_name": shift["opened_by_name"],
        "opened_at": shift["opened_at"],
        "closed_at": shift["closed_at"],
        "samples": [sample_dict(row) for row in samples],
        "items": [sample_dict(row) for row in samples],
        "roster": [sample_dict(row) for row in samples],
        "snapshot": shift["snapshot"],
        "selection": shift["audit"],
        "audit": shift["audit"],
        "active_count": sum(1 for row in samples if row["status"] == "active"),
        "void_count": sum(1 for row in samples if row["status"] == "void"),
        "completed_count": sum(1 for row in samples if row["status"] == "completed"),
    }


def list_shifts(conn, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        """
        SELECT s.id, s.code, s.status, s.seed, s.rule, s.note, s.opened_by,
               u.username AS opened_by_name, s.opened_at, s.closed_at,
               (SELECT count(*) FROM shift_samples ss WHERE ss.shift_id = s.id) AS sample_rows,
               (SELECT count(*) FROM shift_samples ss WHERE ss.shift_id = s.id AND ss.status='active') AS active_count,
               (SELECT count(*) FROM shift_samples ss WHERE ss.shift_id = s.id AND ss.status='void') AS void_count,
               (SELECT count(*) FROM shift_samples ss WHERE ss.shift_id = s.id AND ss.status='completed') AS completed_count
        FROM cupping_shifts s JOIN users u ON u.id = s.opened_by
        ORDER BY s.id DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def open_shift(conn, actor: dict, *, code: str | None = None, seed: int | str | None = None,
               idempotency_key: str | None = None, note: str | None = None) -> dict:
    # Serialize openings so two concurrent shifts cannot snapshot the same
    # uncoded batches and race on the blind_cups unique batch constraint.
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (SHIFT_ADVISORY_LOCK,))

    if idempotency_key:
        existing = conn.execute(
            "SELECT id FROM cupping_shifts WHERE idempotency_key=%s", (idempotency_key,)
        ).fetchone()
        if existing is not None:
            return shift_payload(conn, existing["id"])

    candidates = rank_candidates(load_candidates(conn))
    if not candidates:
        raise DomainError(409, "No scored roast without a blind code is available to open a shift")

    seed_text, rng = seed_rng(seed)
    uncertain = candidates[:UNCERTAIN_PICKS]
    control_pool = candidates[UNCERTAIN_PICKS:]

    draws: list[dict] = []
    rng_state_json = None
    control_pick = None
    control_index = None
    if control_pool:
        control_index = rng.randrange(len(control_pool))
        control_pick = control_pool[control_index]
        rng_state_json = json_rng_state(rng.getstate())
        draws.append({
            "seq": 0,
            "at": datetime.now(timezone.utc).isoformat(),
            "leg": "control",
            "method": "random_control",
            "pool": [c["batch_code"] for c in control_pool],
            "index": control_index,
            "chosen": control_pick["batch_code"],
            "actor": actor["username"],
        })

    opened_at = datetime.now(timezone.utc).isoformat()
    snapshot = {
        "opened_at": opened_at,
        "candidate_count": len(candidates),
        "selection_order": "top_two_gap_ascending_then_batch_code_ascending",
        "candidates": [public_candidate(c) for c in candidates],
        "uncertain_codes": [c["batch_code"] for c in uncertain],
        "control_pool_codes": [c["batch_code"] for c in control_pool],
        "control_code": control_pick["batch_code"] if control_pick else None,
    }
    audit = {
        "rule": RULE_TEXT,
        "max_per_shift": MAX_PER_SHIFT,
        "uncertain_picks": UNCERTAIN_PICKS,
        "control_picks": 1,
        "tie_break": RANK_TIE_BREAK,
        "seed": seed_text,
        "opened_at": opened_at,
        "opened_by": actor["username"],
        "ranking": [public_candidate(c) for c in candidates],
        "draws": draws,
    }

    shift_code = code or ("SHIFT-" + token_hex(4).upper())
    shift = conn.execute(
        """
        INSERT INTO cupping_shifts
            (code, status, seed, rng_state, rule, snapshot, audit, idempotency_key, note, opened_by)
        VALUES (%s, 'open', %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (shift_code, seed_text, Jsonb(rng_state_json) if rng_state_json is not None else None,
         RULE_TEXT, Jsonb(snapshot), Jsonb(audit), idempotency_key, note, actor["id"]),
    ).fetchone()
    shift_id = shift["id"]

    specs: list[dict] = [
        {"slot_no": position, "leg": "uncertain", "candidate": cand,
         "method": "gap_min", "rank": cand["rank"], "draw_index": None}
        for position, cand in enumerate(uncertain, start=1)
    ]
    if control_pick is not None:
        specs.append({
            "slot_no": MAX_PER_SHIFT, "leg": "control", "candidate": control_pick,
            "method": "random_control", "rank": control_pick["rank"], "draw_index": control_index,
        })

    for spec in specs:
        cand = spec["candidate"]
        blind_code = new_blind_code()
        conn.execute(
            "INSERT INTO blind_cups(code, batch_code, issued_by) VALUES (%s, %s, %s)",
            (blind_code, cand["batch_code"], actor["id"]),
        )
        conn.execute(
            """
            INSERT INTO shift_samples
                (shift_id, slot_no, leg, batch_code, blind_code, draw_method, gap,
                 top_class, top_probability, second_class, second_probability,
                 ranking_rank, draw_index, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active')
            """,
            (shift_id, spec["slot_no"], spec["leg"], cand["batch_code"], blind_code,
             spec["method"], cand["gap"], cand["top_class"], cand["top_probability"],
             cand["second_class"], cand["second_probability"], spec["rank"], spec["draw_index"]),
        )

    return shift_payload(conn, shift_id)


def mark_void(conn, sample: dict, actor: dict, reason: str) -> None:
    conn.execute(
        "UPDATE shift_samples SET status='void', voided_at=now(), voided_by=%s, void_reason=%s "
        "WHERE id=%s AND status='active'",
        (actor["id"], reason, sample["id"]),
    )
    if sample["blind_code"]:
        conn.execute(
            "UPDATE blind_cups SET revoked_at=now(), revoke_reason=%s, revoked_by=%s "
            "WHERE code=%s AND revoked_at IS NULL",
            (reason, actor["id"], sample["blind_code"]),
        )


def void_sample_by_id(conn, sample_id: int, actor: dict, reason: str | None) -> dict:
    sample = conn.execute("SELECT * FROM shift_samples WHERE id=%s FOR UPDATE", (sample_id,)).fetchone()
    if sample is None:
        raise DomainError(404, "Shift sample not found")
    if sample["status"] == "void":
        return sample_dict(sample, replayed=True)
    if sample["status"] == "completed":
        raise DomainError(409, "This bag already has a signed cup result and cannot be voided")
    if sample["blind_code"]:
        cup = conn.execute(
            "SELECT completed_at FROM blind_cups WHERE code=%s", (sample["blind_code"],)
        ).fetchone()
        if cup is not None and cup["completed_at"] is not None:
            raise DomainError(409, "The blind code already carries a cup result and cannot be voided")
    mark_void(conn, sample, actor, reason or "未测坏袋作废")
    row = conn.execute("SELECT * FROM shift_samples WHERE id=%s", (sample_id,)).fetchone()
    return sample_dict(row)


def _draw_replacement(conn, shift: dict, target: dict) -> tuple[dict, str, int | None, list | None, list[str] | None]:
    snapshot = shift["snapshot"]
    ranking = snapshot.get("candidates", [])
    consumed = {
        row["batch_code"]
        for row in conn.execute("SELECT batch_code FROM shift_samples WHERE shift_id=%s", (shift["id"],)).fetchall()
    }
    coded = {row["batch_code"] for row in conn.execute("SELECT batch_code FROM blind_cups").fetchall()}

    leg = target["leg"]
    if leg == "uncertain":
        for candidate in ranking:
            code = candidate["batch_code"]
            if code in consumed or code in coded:
                continue
            return candidate, "gap_replacement", None, None, None
        raise DomainError(409, "All opening candidates are already used; no replacement is available")

    pool_codes = set(snapshot.get("control_pool_codes", []))
    pool = [
        candidate for candidate in ranking
        if candidate["batch_code"] in pool_codes
        and candidate["batch_code"] not in consumed
        and candidate["batch_code"] not in coded
    ]
    if not pool:
        raise DomainError(409, "The opening control pool is exhausted; no replacement is available")
    rng = restore_rng(shift.get("rng_state"), shift["seed"])
    index = rng.randrange(len(pool))
    state_json = json_rng_state(rng.getstate())
    return pool[index], "random_replacement", index, state_json, [c["batch_code"] for c in pool]


def refill_slot(conn, shift: dict, target: dict, actor: dict,
                idempotency_key: str | None, reason: str | None) -> dict:
    """Void an active target bag if needed and place exactly one replacement."""
    # A live replacement already occupies this slot: concurrent duplicate
    # submissions and retries after a committed issuance return the same bag.
    active = conn.execute(
        "SELECT * FROM shift_samples WHERE shift_id=%s AND slot_no=%s AND status='active' "
        "ORDER BY id DESC LIMIT 1",
        (shift["id"], target["slot_no"]),
    ).fetchone()
    if active is not None and active["id"] != target["id"]:
        return sample_dict(active, replayed=True)

    if target["status"] == "completed":
        raise DomainError(409, "This bag already has a signed cup result and cannot be replaced")
    if target["status"] == "active":
        mark_void(conn, target, actor, reason or "未测坏袋作废，从开班候选按原抽法补位")
        target = conn.execute("SELECT * FROM shift_samples WHERE id=%s", (target["id"],)).fetchone()

    if idempotency_key:
        duplicate = conn.execute(
            "SELECT * FROM shift_samples WHERE shift_id=%s AND idempotency_key=%s",
            (shift["id"], idempotency_key),
        ).fetchone()
        if duplicate is not None:
            return sample_dict(duplicate, replayed=True)

    chosen, method, draw_index, rng_state_json, pool_codes = _draw_replacement(conn, shift, target)

    blind_code = new_blind_code()
    conn.execute(
        "INSERT INTO blind_cups(code, batch_code, issued_by) VALUES (%s, %s, %s)",
        (blind_code, chosen["batch_code"], actor["id"]),
    )
    row = conn.execute(
        """
        INSERT INTO shift_samples
            (shift_id, slot_no, leg, batch_code, blind_code, draw_method, gap,
             top_class, top_probability, second_class, second_probability,
             ranking_rank, draw_index, status, replaced_of_id, idempotency_key)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s)
        RETURNING *
        """,
        (shift["id"], target["slot_no"], target["leg"], chosen["batch_code"], blind_code,
         method, chosen["gap"], chosen["top_class"], chosen["top_probability"],
         chosen["second_class"], chosen["second_probability"], chosen.get("rank"),
         draw_index, target["id"], idempotency_key),
    ).fetchone()

    audit = shift["audit"] if isinstance(shift.get("audit"), dict) else {}
    draws = audit.setdefault("draws", [])
    draws.append({
        "seq": len(draws),
        "at": datetime.now(timezone.utc).isoformat(),
        "leg": target["leg"],
        "method": method,
        "slot_no": target["slot_no"],
        "replaces_sample_id": target["id"],
        "pool": pool_codes,
        "index": draw_index,
        "chosen": chosen["batch_code"],
        "blind_code": blind_code,
        "actor": actor["username"],
    })
    if rng_state_json is not None:
        conn.execute(
            "UPDATE cupping_shifts SET audit=%s, rng_state=%s WHERE id=%s",
            (Jsonb(audit), Jsonb(rng_state_json), shift["id"]),
        )
    else:
        conn.execute("UPDATE cupping_shifts SET audit=%s WHERE id=%s", (Jsonb(audit), shift["id"]))

    return sample_dict(row)


def replace_in_shift(conn, shift_ref: str | int, actor: dict, *,
                    sample_id: int | None = None, slot_no: int | None = None,
                    blind_code: str | None = None, batch_code: str | None = None,
                    idempotency_key: str | None = None, reason: str | None = None) -> dict:
    # Lock the shift first so concurrent replacements for any slot serialize
    # against the same roster snapshot and RNG stream.
    shift = get_shift_ref(conn, shift_ref, lock=True)

    if idempotency_key:
        duplicate_shift = conn.execute(
            "SELECT id FROM cupping_shifts WHERE idempotency_key=%s", (idempotency_key,)
        ).fetchone()
        if duplicate_shift is not None and duplicate_shift["id"] != shift["id"]:
            raise DomainError(409, "Idempotency key was used for another shift")
        duplicate = conn.execute(
            "SELECT * FROM shift_samples WHERE shift_id=%s AND idempotency_key=%s",
            (shift["id"], idempotency_key),
        ).fetchone()
        if duplicate is not None:
            return sample_dict(duplicate, replayed=True)

    target = None
    if sample_id is not None:
        target = conn.execute("SELECT * FROM shift_samples WHERE id=%s FOR UPDATE", (sample_id,)).fetchone()
        if target is None or target["shift_id"] != shift["id"]:
            raise DomainError(404, "Shift sample not found")
    elif blind_code:
        target = conn.execute(
            "SELECT * FROM shift_samples WHERE shift_id=%s AND blind_code=%s "
            "ORDER BY id DESC LIMIT 1 FOR UPDATE",
            (shift["id"], blind_code),
        ).fetchone()
        if target is None:
            raise DomainError(404, "No shift sample carries that blind code")
    elif batch_code:
        target = conn.execute(
            "SELECT * FROM shift_samples WHERE shift_id=%s AND batch_code=%s "
            "ORDER BY id DESC LIMIT 1 FOR UPDATE",
            (shift["id"], batch_code),
        ).fetchone()
        if target is None:
            raise DomainError(404, "That batch is not part of the shift roster")
    elif slot_no is not None:
        target = conn.execute(
            "SELECT * FROM shift_samples WHERE shift_id=%s AND slot_no=%s "
            "ORDER BY id DESC LIMIT 1 FOR UPDATE",
            (shift["id"], slot_no),
        ).fetchone()
        if target is None:
            raise DomainError(404, "That shift slot has no sample")
    else:
        raise DomainError(422, "Provide sample_id, slot_no, blind_code or batch_code to identify the bag")

    return refill_slot(conn, shift, target, actor, idempotency_key, reason)


# ---------------------------------------------------------------------------
# HTTP contract
# ---------------------------------------------------------------------------

class ShiftOpenIn(BaseModel):
    code: str | None = Field(default=None, min_length=3, max_length=40,
                             pattern=r"^[A-Z][A-Z0-9-]{2,39}$")
    seed: int | str | None = None
    idempotency_key: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=350)


class VoidIn(BaseModel):
    reason: str | None = Field(default=None, min_length=2, max_length=350)


class ReplaceIn(BaseModel):
    sample_id: int | None = None
    slot_no: int | None = Field(default=None, ge=1, le=4)
    blind_code: str | None = Field(default=None, max_length=40)
    batch_code: str | None = Field(default=None, max_length=40)
    idempotency_key: str | None = Field(default=None, max_length=120)
    reason: str | None = Field(default=None, min_length=2, max_length=350)


def _key(header_key: str | None, body_key: str | None) -> str | None:
    return body_key or header_key


@router.post("/shifts", status_code=201)
@router.post("/blind-shifts", status_code=201)
def open_shift_route(
    body: ShiftOpenIn | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor=Depends(allow("admin", "operator")),
):
    payload = body or ShiftOpenIn()
    with transaction() as conn:
        return open_shift(
            conn, actor, code=payload.code, seed=payload.seed,
            idempotency_key=_key(idempotency_key, payload.idempotency_key), note=payload.note,
        )


@router.get("/shifts")
@router.get("/blind-shifts")
def list_shifts_route(_actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return {"items": list_shifts(conn)}


@router.get("/shifts/{shift_ref}")
@router.get("/blind-shifts/{shift_ref}")
def shift_detail_route(shift_ref: str, _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return shift_payload(conn, get_shift_ref(conn, shift_ref)["id"])


@router.get("/shifts/{shift_ref}/audit")
@router.get("/blind-shifts/{shift_ref}/audit")
def shift_audit_route(shift_ref: str, _actor=Depends(allow("admin"))):
    with transaction() as conn:
        shift = get_shift_ref(conn, shift_ref)
        payload = shift_payload(conn, shift["id"])
        return {
            "shift_id": shift["id"],
            "code": shift["code"],
            "opened_by_name": payload["opened_by_name"],
            "opened_at": shift["opened_at"],
            "seed": shift["seed"],
            "rule": shift["rule"],
            "snapshot": shift["snapshot"],
            "audit": shift["audit"],
            "samples": payload["samples"],
        }


@router.post("/shift-samples/{sample_id}/void")
def void_sample_route(
    sample_id: int,
    body: VoidIn | None = None,
    actor=Depends(allow("admin", "operator")),
):
    with transaction() as conn:
        return void_sample_by_id(conn, sample_id, actor, body.reason if body else None)


@router.post("/shift-samples/{sample_id}/replace", status_code=201)
def replace_sample_route(
    sample_id: int,
    body: ReplaceIn | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor=Depends(allow("admin", "operator")),
):
    payload = body or ReplaceIn()
    with transaction() as conn:
        target = conn.execute("SELECT shift_id FROM shift_samples WHERE id=%s", (sample_id,)).fetchone()
        if target is None:
            raise DomainError(404, "Shift sample not found")
        return replace_in_shift(
            conn, target["shift_id"], actor, sample_id=sample_id,
            idempotency_key=_key(idempotency_key, payload.idempotency_key), reason=payload.reason,
        )


@router.post("/shifts/{shift_ref}/replacements", status_code=201)
@router.post("/blind-shifts/{shift_ref}/replacements", status_code=201)
def replace_shift_route(
    shift_ref: str,
    body: ReplaceIn | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor=Depends(allow("admin", "operator")),
):
    payload = body or ReplaceIn()
    with transaction() as conn:
        return replace_in_shift(
            conn, shift_ref, actor, sample_id=payload.sample_id, slot_no=payload.slot_no,
            blind_code=payload.blind_code, batch_code=payload.batch_code,
            idempotency_key=_key(idempotency_key, payload.idempotency_key), reason=payload.reason,
        )


@router.post("/blind-panel/{code}/void")
@router.post("/blind-panel/{code}/bad-bag")
def void_by_blind_code_route(
    code: str,
    body: VoidIn | None = None,
    actor=Depends(allow("admin", "operator")),
):
    with transaction() as conn:
        row = conn.execute(
            "SELECT id FROM shift_samples WHERE blind_code=%s ORDER BY id DESC LIMIT 1", (code,)
        ).fetchone()
        if row is None:
            raise DomainError(404, "This blind code is not assigned to a shift sample")
        return void_sample_by_id(conn, row["id"], actor, body.reason if body else None)


@router.post("/blind-panel/{code}/replace", status_code=201)
def replace_by_blind_code_route(
    code: str,
    body: ReplaceIn | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor=Depends(allow("admin", "operator")),
):
    payload = body or ReplaceIn()
    with transaction() as conn:
        row = conn.execute(
            "SELECT shift_id FROM shift_samples WHERE blind_code=%s ORDER BY id DESC LIMIT 1", (code,)
        ).fetchone()
        if row is None:
            raise DomainError(404, "This blind code is not assigned to a shift sample")
        return replace_in_shift(
            conn, row["shift_id"], actor, blind_code=code,
            idempotency_key=_key(idempotency_key, payload.idempotency_key), reason=payload.reason,
        )


@router.post("/shifts/{shift_ref}/samples/{sample_id}/void")
def void_shift_sample_route(
    shift_ref: str,
    sample_id: int,
    body: VoidIn | None = None,
    actor=Depends(allow("admin", "operator")),
):
    with transaction() as conn:
        shift = get_shift_ref(conn, shift_ref)
        owned = conn.execute(
            "SELECT 1 FROM shift_samples WHERE id=%s AND shift_id=%s", (sample_id, shift["id"])
        ).fetchone()
        if owned is None:
            raise DomainError(404, "Shift sample not found")
        return void_sample_by_id(conn, sample_id, actor, body.reason if body else None)


@router.post("/shifts/{shift_ref}/samples/{sample_id}/replace", status_code=201)
def replace_shift_sample_route(
    shift_ref: str,
    sample_id: int,
    body: ReplaceIn | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor=Depends(allow("admin", "operator")),
):
    payload = body or ReplaceIn()
    with transaction() as conn:
        shift = get_shift_ref(conn, shift_ref)
        owned = conn.execute(
            "SELECT 1 FROM shift_samples WHERE id=%s AND shift_id=%s", (sample_id, shift["id"])
        ).fetchone()
        if owned is None:
            raise DomainError(404, "Shift sample not found")
        return replace_in_shift(
            conn, shift["id"], actor, sample_id=sample_id,
            idempotency_key=_key(idempotency_key, payload.idempotency_key), reason=payload.reason,
        )
