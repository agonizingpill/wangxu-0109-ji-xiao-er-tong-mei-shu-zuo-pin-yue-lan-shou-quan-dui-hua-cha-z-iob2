"""Paired weight A/B evaluation over pre-labeled gallery questions.

The brief behind this module:

* An organizer trials one alternative set of retrieval weights against the
  live weights. Only questions carrying a pre-labeled correct work qualify;
  labels added after a batch starts are frozen out and belong to the next
  batch.
* Every question is run as a pair: the live (``current``) weights and the
  trial weights both rank against the *same* browse scope pinned at batch
  start. A question contributes only once both arms have a result.
* Runs are resumable. Completed pairs are persisted and reused verbatim;
  a resumed run only processes ``pending`` pairs.
* If the pinned corpus loses authorization (a guardian revocation, a disabled
  or expired pass, or a grant/edition revision change), the reconciliation
  step recomputes both arms against the live scope for the audit trail and
  voids the whole question pair. Voided pairs never enter either arm's
  denominator, regardless of whether the revoked painting reached top three.
* :func:`review` is the review interface: it reconciles state and returns the
  common complete-pair sample count plus both arms' top-three hit rates.

The module is stdlib-only and follows the repository's command/handler
convention: every public ``*_command`` function has signature
``(conn, body, role)`` and is registered in ``domain.commands``.
"""
from math import isfinite
import json
import re

from runtime import storage
from runtime.errors import BusinessError

from domain import permissions, retrieval
from domain.inputs import anonymous, digest, now as clock, serial

TOP_K = 3
WEIGHT_KEYS = tuple(retrieval.WEIGHTS.keys())
WEIGHT_FIELD_ALIASES = {
    "invented_title": "invented_title", "title": "invented_title",
    "display_summary": "display_summary", "summary": "display_summary",
    "technique": "technique",
    "motif": "motif",
    "labels": "labels", "label": "labels", "structure_labels": "labels",
}
REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
BATCH_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,39}$")

PAIR_PENDING = "pending"
PAIR_PAIRED = "paired"
PAIR_VOID = "void"
BATCH_CREATED = "created"
BATCH_RUNNING = "running"
BATCH_COMPLETED = "completed"

VOID_CONSENT = "consent_revoked"
VOID_PASS_DISABLED = "pass_disabled"
VOID_PASS_EXPIRED = "pass_expired"
VOID_PASS_MISSING = "pass_missing"
VOID_SCOPE_DRIFT = "scope_changed"


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------

def _pick(body, *names, default=None):
    for name in names:
        if name in body and body[name] is not None:
            return body[name]
    return default


def batch_code(body):
    value = _pick(body, "batch", "batch_code", "code", "batchRef")
    if not isinstance(value, str) or not BATCH_PATTERN.fullmatch(value):
        raise BusinessError("A supported evaluation batch reference is required", 422, code="eval_batch_input")
    return value


def ref_value(value, field="ref"):
    if not isinstance(value, str) or not REF_PATTERN.fullmatch(value):
        raise BusinessError(f"{field} must be an opaque evaluation reference", 422, code="eval_ref_input")
    return value


def validate_weights(value):
    """Normalize a trial weight map to the five retrieval fields."""
    if not isinstance(value, dict) or not value:
        raise BusinessError("Trial weights must be an object of field weights", 422, code="eval_weights_input")
    weights = {}
    for raw_key, raw_value in value.items():
        key = WEIGHT_FIELD_ALIASES.get(str(raw_key))
        if key is None:
            raise BusinessError(f"Unknown retrieval weight field: {raw_key}", 422, code="eval_weights_field")
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)) or not isfinite(raw_value):
            raise BusinessError(f"Weight for {key} must be a finite number", 422, code="eval_weights_value")
        if not 0 <= raw_value <= 100:
            raise BusinessError(f"Weight for {key} must be between 0 and 100", 422, code="eval_weights_value")
        weights[key] = float(raw_value)
    missing = [key for key in WEIGHT_KEYS if key not in weights]
    if missing:
        raise BusinessError("Trial weights must cover every ranking field: " + ", ".join(missing),
                           422, code="eval_weights_complete")
    return {key: weights[key] for key in WEIGHT_KEYS}


def _question_inputs(raw, position, default_pass=None):
    if not isinstance(raw, dict):
        raise BusinessError("Each evaluation question must be an object", 422, code="eval_question_input")
    query_text = _pick(raw, "query", "question", "text", "q")
    query = anonymous({"query": query_text}, "query", 2, 230) if isinstance(query_text, str) else None
    if query is None:
        raise BusinessError(f"Question {position} needs visible query text", 422, code="eval_question_input")
    correct = _pick(raw, "correct_work", "correct", "answer", "work", "expected_work")
    if not isinstance(correct, str) or not correct.strip():
        raise BusinessError(f"Question {position} must label its correct work", 422, code="eval_question_input")
    correct = correct.strip()
    pass_code = _pick(raw, "pass_code", "pass", "scope_pass", "access_pass",
                      "pass_secret", "access_token", "token") or default_pass
    if not isinstance(pass_code, str) or not pass_code.strip():
        raise BusinessError(f"Question {position} must reference a viewing pass", 422, code="eval_question_input")
    pass_code = pass_code.strip()
    ref = _pick(raw, "ref", "question_ref", "id", "label_ref")
    if ref is None:
        ref = f"Q-{position:03d}"
    ref = ref_value(str(ref), "question ref")
    note = raw.get("note", "")
    if note is not None and not isinstance(note, str):
        raise BusinessError(f"Question {position} note must be text", 422, code="eval_question_input")
    return {"ref": ref, "query": query, "correct_work": correct,
            "pass_code": pass_code, "note": note or ""}


# ---------------------------------------------------------------------------
# Label registry
# ---------------------------------------------------------------------------

def add_label(conn, body, _role=None):
    """Register one pre-labeled question (``eval.label``)."""
    item = _question_inputs(body, 1)
    return _insert_label(conn, item)


def add_labels(conn, body, _role=None):
    """Register a batch of pre-labeled questions (``eval.labels``)."""
    raw_questions = _pick(body, "questions", "labels", "items")
    if not isinstance(raw_questions, list) or not 1 <= len(raw_questions) <= 500:
        raise BusinessError("Provide one to five hundred labeled questions", 422, code="eval_labels_input")
    default_pass = body.get("pass_code") or body.get("pass")
    items = [_question_inputs(raw, i + 1, default_pass) for i, raw in enumerate(raw_questions)]
    refs = [item["ref"] for item in items]
    if len(set(refs)) != len(refs):
        raise BusinessError("Labeled question references must be distinct", 422, code="eval_label_duplicate")
    stored = [_insert_label(conn, item) for item in items]
    return {"labeled": len(stored), "refs": refs}


def _insert_label(conn, item):
    catalog_work = conn.execute("SELECT 1 FROM catalog_works WHERE code=?", (item["correct_work"],)).fetchone()
    if catalog_work is None:
        raise BusinessError("Labeled correct work is not in the catalog", 404, code="eval_work_missing")
    item["pass_code"] = resolve_pass_code(conn, item["pass_code"])
    existing = conn.execute("SELECT query,correct_work,pass_code FROM eval_labeled_questions WHERE ref=?",
                            (item["ref"],)).fetchone()
    if existing is not None:
        if tuple(existing) != (item["query"], item["correct_work"], item["pass_code"]):
            raise BusinessError("Label reference was already used with different content",
                                409, code="eval_label_conflict")
        return {"ref": item["ref"], "created": False}
    conn.execute(
        "INSERT INTO eval_labeled_questions(ref,query,correct_work,pass_code,note,created_at) "
        "VALUES (?,?,?,?,?,?)",
        (item["ref"], item["query"], item["correct_work"], item["pass_code"], item["note"], clock(conn)),
    )
    return {"ref": item["ref"], "created": True}


def _load_label_refs(conn, refs):
    if not isinstance(refs, list) or not refs:
        raise BusinessError("Provide at least one labeled question reference", 422, code="eval_refs_input")
    items = []
    for raw in refs:
        ref = ref_value(raw, "label ref") if not isinstance(raw, dict) else None
        if isinstance(raw, dict):
            items.append(_question_inputs(raw, len(items) + 1))
            continue
        row = conn.execute("SELECT * FROM eval_labeled_questions WHERE ref=?", (ref,)).fetchone()
        if row is None:
            raise BusinessError(f"Labeled question {ref} has not been registered", 404, code="eval_label_missing")
        items.append({"ref": row["ref"], "query": row["query"], "correct_work": row["correct_work"],
                       "pass_code": row["pass_code"], "note": row["note"]})
    return items


# ---------------------------------------------------------------------------
# Scope snapshots (the browse range pinned at run start)
# ---------------------------------------------------------------------------

def resolve_pass_code(conn, reference):
    """Accept either a pass code (``PASS-…``) or the raw ``access_pass`` secret."""
    if not isinstance(reference, str) or not reference.strip():
        raise BusinessError("Evaluation question must reference a viewing pass", 422, code="eval_pass_input")
    reference = reference.strip()
    row = conn.execute("SELECT code FROM visitor_passes WHERE code=?", (reference,)).fetchone()
    if row is None:
        row = conn.execute("SELECT code FROM visitor_passes WHERE secret_hash=?",
                           (permissions.token_hash(reference),)).fetchone()
    if row is None:
        raise BusinessError("Evaluation browse pass is not registered", 404, code="eval_pass_missing")
    return row["code"]


def _pass_is_live(row, moment):
    return not row["disabled"] and row["created_at"] <= moment < row["expires_at"]


def scope_snapshot(conn, pass_code, moment=None):
    """Return ``(pass_row, snapshot, digest)`` for a pass's current scope."""
    row = conn.execute("SELECT * FROM visitor_passes WHERE code=?", (pass_code,)).fetchone()
    if row is None:
        raise BusinessError("Evaluation browse pass is not registered", 404, code="eval_pass_missing")
    moment = clock(conn) if moment is None else moment
    if not _pass_is_live(row, moment):
        raise BusinessError("Evaluation browse pass is unavailable at run start", 409, code="eval_pass_unavailable")
    identity = dict(row)
    allowed = permissions.visible_scope(conn, identity, moment)
    snapshot = {
        work: {key: allowed[work][key] for key in ("work_revision", "grant_revision", "level")}
        for work in sorted(allowed)
    }
    return identity, snapshot, digest(snapshot)


def _live_scope_state(conn, pass_code, moment):
    """Recompute the live scope and classify why a pinned snapshot drifted."""
    row = conn.execute("SELECT * FROM visitor_passes WHERE code=?", (pass_code,)).fetchone()
    if row is None:
        return None, {}, None, VOID_PASS_MISSING
    identity = dict(row)
    reason = None
    if row["disabled"]:
        reason = VOID_PASS_DISABLED
    elif not row["created_at"] <= moment < row["expires_at"]:
        reason = VOID_PASS_EXPIRED
    allowed = permissions.visible_scope(conn, identity, moment)
    snapshot = {
        work: {key: allowed[work][key] for key in ("work_revision", "grant_revision", "level")}
        for work in sorted(allowed)
    }
    return identity, snapshot, digest(snapshot), reason


def _drift_reason(conn, pinned, live_digest, pinned_digest, pass_reason):
    if pass_reason is not None:
        return pass_reason
    if live_digest == pinned_digest:
        return None
    for work, meta in pinned.items():
        grant = permissions.last(conn, work)
        if grant is not None and grant["level"] == "revoked" and grant["grant_rev"] >= meta["grant_revision"]:
            return VOID_CONSENT
    return VOID_SCOPE_DRIFT


# ---------------------------------------------------------------------------
# Batch creation
# ---------------------------------------------------------------------------

def create_batch(conn, body, _role=None):
    """Freeze the labeled question set and weight maps for a new batch."""
    code = batch_code(body)
    if conn.execute("SELECT 1 FROM eval_batches WHERE code=?", (code,)).fetchone() is not None:
        raise BusinessError("Evaluation batch code already exists; resume it instead",
                            409, code="eval_batch_exists")
    trial_weights = validate_weights(_pick(body, "trial_weights", "weights", "candidate_weights", "trial"))
    current_weights = {key: float(retrieval.WEIGHTS[key]) for key in WEIGHT_KEYS}
    title = _pick(body, "title", "name", default="")
    if title is not None and not isinstance(title, str):
        raise BusinessError("Batch title must be text", 422, code="eval_batch_input")
    default_pass = body.get("pass_code") or body.get("pass")

    inline = _pick(body, "questions", "items")
    refs = _pick(body, "label_refs", "labels", "refs", "label_refs")
    if inline is not None:
        if not isinstance(inline, list) or not 1 <= len(inline) <= 500:
            raise BusinessError("Provide one to five hundred evaluation questions", 422, code="eval_questions_input")
        items = [_question_inputs(raw, i + 1, default_pass) for i, raw in enumerate(inline)]
        for item in items:
            _insert_label(conn, item)
    elif refs is not None:
        items = _load_label_refs(conn, refs)
    else:
        raise BusinessError("Provide inline questions or registered label references",
                            422, code="eval_questions_input")
    # Normalize pass codes (an access-pass secret is accepted as a reference).
    for item in items:
        item["pass_code"] = resolve_pass_code(conn, item["pass_code"])
    refs_in_batch = [item["ref"] for item in items]
    if len(set(refs_in_batch)) != len(refs_in_batch):
        raise BusinessError("Questions in a batch must have distinct references", 422, code="eval_duplicate_ref")

    moment = clock(conn)
    conn.execute(
        "INSERT INTO eval_batches(code,title,trial_weights,current_weights,status,created_at) "
        "VALUES (?,?,?,?,?,?)",
        (code, title or "", serial(trial_weights), serial(current_weights), BATCH_CREATED, moment),
    )
    for position, item in enumerate(items, start=1):
        conn.execute(
            "INSERT INTO eval_questions(batch,position,ref,query,correct_work,pass_code) "
            "VALUES (?,?,?,?,?,?)",
            (code, position, item["ref"], item["query"], item["correct_work"], item["pass_code"]),
        )
        conn.execute(
            "INSERT INTO eval_pairs(batch,position,status) VALUES (?,?,?)",
            (code, position, PAIR_PENDING),
        )
    return {
        "batch": code, "code": code, "status": BATCH_CREATED,
        "title": title or "", "question_count": len(items),
        "current_weights": current_weights, "trial_weights": trial_weights,
        "questions": [{"position": i + 1, "ref": item["ref"], "query": item["query"],
                       "correct_work": item["correct_work"], "pass_code": item["pass_code"]}
                      for i, item in enumerate(items)],
    }


# Backwards-friendly aliases for callers that name the operation differently.
create_evaluation = create_batch


def _get_batch(conn, code):
    row = conn.execute("SELECT * FROM eval_batches WHERE code=?", (code,)).fetchone()
    if row is None:
        raise BusinessError("Evaluation batch not found", 404, code="eval_batch_missing")
    return dict(row)


def _limit(body, default=None, maximum=100000):
    value = _pick(body, "limit", "max_questions", "batch_size")
    if value is None:
        return default
    if type(value) is not int or not 1 <= value <= maximum:
        raise BusinessError("limit must be a positive integer", 422, code="eval_limit_input")
    return value


# ---------------------------------------------------------------------------
# Running (resumable paired execution)
# ---------------------------------------------------------------------------

def _pin_scopes(conn, batch):
    """Pin every question's browse scope at the first run of the batch."""
    rows = conn.execute("SELECT position,pass_code FROM eval_questions WHERE batch=? ORDER BY position",
                       (batch["code"],)).fetchall()
    pinned = {}
    for row in rows:
        _identity, snapshot, digest = scope_snapshot(conn, row["pass_code"])
        pinned[row["position"]] = (serial(snapshot), digest)
    for position, (snapshot_json, digest) in pinned.items():
        conn.execute("UPDATE eval_questions SET scope_snapshot=?,scope_digest=? WHERE batch=? AND position=?",
                     (snapshot_json, digest, batch["code"], position))


def _arm_ranking(conn, snapshot_json, query, weights):
    allowed = json.loads(snapshot_json)
    ranked = retrieval.rank(conn, allowed, query, weights=weights)
    return [row["work"] for row in ranked], [{"work": row["work"], "score": row["score"]} for row in ranked]


def _hit(correct_work, rank_codes):
    return int(correct_work in rank_codes[:TOP_K])


def run_pending(conn, code, limit=None):
    """Execute pending pairs, committing each completed pair durably."""
    batch = _get_batch(conn, code)
    started_now = False
    if batch["status"] == BATCH_CREATED:
        # The run-start browse range is pinned for the whole batch before any
        # pair executes, so resumed chunks share the same opening corpus.
        _pin_scopes(conn, batch)
        moment = clock(conn)
        conn.execute("UPDATE eval_batches SET status=?,started_at=? WHERE code=?",
                     (BATCH_RUNNING, moment, code))
        batch["status"] = BATCH_RUNNING
        batch["started_at"] = moment
        conn.commit()
        started_now = True

    trial_weights = json.loads(batch["trial_weights"])
    current_weights = json.loads(batch["current_weights"])
    sql = (
        "SELECT q.position,q.ref,q.query,q.correct_work,q.scope_snapshot,p.status "
        "FROM eval_questions q JOIN eval_pairs p ON (p.batch,p.position)=(q.batch,q.position) "
        "WHERE q.batch=? AND p.status=? ORDER BY q.position"
    )
    params = [code, PAIR_PENDING]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    pending = conn.execute(sql, params).fetchall()

    ran = 0
    for row in pending:
        if not row["scope_snapshot"]:
            raise BusinessError("Question scope was not pinned at run start", 409, code="eval_scope_unpinned")
        current_rank, current_full = _arm_ranking(
            conn, row["scope_snapshot"], row["query"], current_weights)
        trial_rank, trial_full = _arm_ranking(
            conn, row["scope_snapshot"], row["query"], trial_weights)
        completed = clock(conn)
        conn.execute(
            "UPDATE eval_pairs SET status=?,current_rank=?,trial_rank=?,"
            "current_ranking=?,trial_ranking=?,current_top3_hit=?,trial_top3_hit=?,completed_at=? "
            "WHERE batch=? AND position=? AND status=?",
            (PAIR_PAIRED, serial(current_rank), serial(trial_rank),
             serial(current_full), serial(trial_full),
             _hit(row["correct_work"], current_rank), _hit(row["correct_work"], trial_rank),
             completed, code, row["position"], PAIR_PENDING),
        )
        # Durable pair boundary: an interrupted process resumes past this pair
        # and the stored result is reused rather than recomputed.
        conn.commit()
        ran += 1

    counts = _pair_counts(conn, code)
    if counts[PAIR_PENDING] == 0 and batch["status"] != BATCH_COMPLETED:
        conn.execute("UPDATE eval_batches SET status=?,finished_at=? WHERE code=?",
                      (BATCH_COMPLETED, clock(conn), code))
        conn.commit()
    return {
        "batch": code,
        "status": BATCH_COMPLETED if counts[PAIR_PENDING] == 0 else BATCH_RUNNING,
        "started_this_call": started_now,
        "ran": ran,
        "paired": counts[PAIR_PAIRED],
        "pending": counts[PAIR_PENDING],
        "void": counts[PAIR_VOID],
    }


def run(conn, body, _role=None):
    return run_pending(conn, batch_code(body), _limit(body))


def run_evaluation(conn, body, _role=None):
    return run(conn, body, _role)


def evaluate(conn, body, _role=None):
    """One-shot organizer entry: create the frozen batch, run every pair, review."""
    created = create_batch(conn, body, _role)
    code = created["batch"]
    progress = run_pending(conn, code, _limit(body))
    report = review(conn, {"batch": code})
    report["run"] = progress
    return report


evaluate_weights = evaluate
compare_weights = evaluate


# ---------------------------------------------------------------------------
# Reconciliation (revocation invalidation -> void whole pairs) and review
# ---------------------------------------------------------------------------

def _pair_counts(conn, code):
    counts = {PAIR_PENDING: 0, PAIR_PAIRED: 0, PAIR_VOID: 0}
    for row in conn.execute("SELECT status,COUNT(*) AS n FROM eval_pairs WHERE batch=? GROUP BY status", (code,)):
        counts[row["status"]] = row["n"]
    return counts


def reconcile(conn, code, moment=None):
    """Void paired questions whose pinned corpus no longer has authority.

    Affected pairs get both arms recomputed against the live scope for the
    record, then are marked void as complete pairs. Already-void pairs are
    left untouched. Returns the list of newly voided pair descriptions.
    """
    batch = _get_batch(conn, code)
    moment = clock(conn) if moment is None else moment
    trial_weights = json.loads(batch["trial_weights"])
    current_weights = json.loads(batch["current_weights"])
    rows = conn.execute(
        "SELECT q.position,q.ref,q.query,q.correct_work,q.pass_code,q.scope_snapshot,"
        "q.scope_digest,p.current_rank,p.trial_rank,p.current_top3_hit,p.trial_top3_hit "
        "FROM eval_questions q JOIN eval_pairs p ON (p.batch,p.position)=(q.batch,q.position) "
        "WHERE q.batch=? AND p.status=? ORDER BY q.position",
        (code, PAIR_PAIRED),
    ).fetchall()
    voided = []
    for row in rows:
        pinned = json.loads(row["scope_snapshot"])
        _identity, live_snapshot, live_digest, pass_reason = _live_scope_state(
            conn, row["pass_code"], moment)
        reason = _drift_reason(conn, pinned, live_digest, row["scope_digest"], pass_reason)
        if reason is None:
            continue
        # Recompute both sides against the current corpus ("重算两边成绩")
        # so the invalidation is observable, but the pair itself is annulled.
        live_json = serial(live_snapshot)
        recomputed_current, _ = _arm_ranking(conn, live_json, row["query"], current_weights)
        recomputed_trial, _ = _arm_ranking(conn, live_json, row["query"], trial_weights)
        now = clock(conn)
        conn.execute(
            "UPDATE eval_pairs SET status=?,voided_at=?,void_reason=?,"
            "recomputed_current_rank=?,recomputed_trial_rank=?,recomputed_at=? "
            "WHERE batch=? AND position=?",
            (PAIR_VOID, now, reason, serial(recomputed_current), serial(recomputed_trial), now,
             code, row["position"]),
        )
        voided.append({
            "position": row["position"], "ref": row["ref"], "query": row["query"],
            "correct_work": row["correct_work"], "pass_code": row["pass_code"],
            "reason": reason,
            "original": {
                "current_rank": json.loads(row["current_rank"]),
                "trial_rank": json.loads(row["trial_rank"]),
                "current_top3_hit": bool(row["current_top3_hit"]),
                "trial_top3_hit": bool(row["trial_top3_hit"]),
            },
            "recomputed_live": {
                "current_rank": recomputed_current,
                "trial_rank": recomputed_trial,
                "current_top3_hit": _hit(row["correct_work"], recomputed_current),
                "trial_top3_hit": _hit(row["correct_work"], recomputed_trial),
                "scope": live_snapshot,
            },
        })
    if voided:
        conn.commit()
    return {"checked": len(rows), "voided": voided}


def _rate(hits, samples):
    return (hits / samples) if samples else None


def _arm_summary(hits, samples):
    rate = _rate(hits, samples)
    return {
        "top3_hits": hits,
        "top3_hit_count": hits,
        "top3_hit_rate": rate,
        "hits": hits,
        "hit_rate": rate,
    }


def build_report(conn, code, reconciliation=None):
    batch = _get_batch(conn, code)
    counts = _pair_counts(conn, code)
    samples = counts[PAIR_PAIRED]
    agg = conn.execute(
        "SELECT COALESCE(SUM(current_top3_hit),0) AS c_hits, "
        "COALESCE(SUM(trial_top3_hit),0) AS t_hits FROM eval_pairs "
        "WHERE batch=? AND status=?", (code, PAIR_PAIRED),
    ).fetchone()
    c_hits, t_hits = agg["c_hits"], agg["t_hits"]
    c_rate, t_rate = _rate(c_hits, samples), _rate(t_hits, samples)

    pair_rows = conn.execute(
        "SELECT q.position,q.ref,q.query,q.correct_work,q.pass_code,"
        "p.status,p.current_rank,p.trial_rank,p.current_top3_hit,p.trial_top3_hit,"
        "p.void_reason,p.voided_at,p.recomputed_current_rank,p.recomputed_trial_rank "
        "FROM eval_questions q JOIN eval_pairs p ON (p.batch,p.position)=(q.batch,q.position) "
        "WHERE q.batch=? ORDER BY q.position", (code,),
    ).fetchall()
    pairs = []
    for row in pair_rows:
        entry = {
            "position": row["position"], "ref": row["ref"], "query": row["query"],
            "correct_work": row["correct_work"], "pass_code": row["pass_code"],
            "status": row["status"],
        }
        if row["status"] in (PAIR_PAIRED, PAIR_VOID):
            entry["current_rank"] = json.loads(row["current_rank"] or "[]")
            entry["trial_rank"] = json.loads(row["trial_rank"] or "[]")
            entry["current_top3_hit"] = bool(row["current_top3_hit"])
            entry["trial_top3_hit"] = bool(row["trial_top3_hit"])
        if row["status"] == PAIR_VOID:
            entry["void_reason"] = row["void_reason"]
            entry["voided_at"] = row["voided_at"]
            entry["recomputed_current_rank"] = json.loads(row["recomputed_current_rank"] or "[]")
            entry["recomputed_trial_rank"] = json.loads(row["recomputed_trial_rank"] or "[]")
        pairs.append(entry)

    delta = (t_rate - c_rate) if c_rate is not None and t_rate is not None else None
    reconciliation = reconciliation or {"checked": 0, "voided": []}
    report = {
        "batch": code,
        "code": code,
        "title": batch["title"],
        "status": batch["status"],
        "top_k": TOP_K,
        # The contracted review fields: common complete pairs and both rates.
        "common_samples": samples,
        "common_count": samples,
        "common_sample_count": samples,
        "sample_count": samples,
        "paired_samples": samples,
        "paired_count": samples,
        "total_questions": sum(counts.values()),
        "pending_samples": counts[PAIR_PENDING],
        "pending_count": counts[PAIR_PENDING],
        "voided_samples": counts[PAIR_VOID],
        "voided_count": counts[PAIR_VOID],
        "current_weights": json.loads(batch["current_weights"]),
        "trial_weights": json.loads(batch["trial_weights"]),
        "current": _arm_summary(c_hits, samples),
        "trial": _arm_summary(t_hits, samples),
        "baseline": _arm_summary(c_hits, samples),
        "candidate": _arm_summary(t_hits, samples),
        "production": _arm_summary(c_hits, samples),
        "experiment": _arm_summary(t_hits, samples),
        "current_top3_hits": c_hits,
        "trial_top3_hits": t_hits,
        "current_top3_hit_rate": c_rate,
        "trial_top3_hit_rate": t_rate,
        "baseline_top3_hit_rate": c_rate,
        "candidate_top3_hit_rate": t_rate,
        "production_top3_hit_rate": c_rate,
        "experiment_top3_hit_rate": t_rate,
        "current_top3_hit_count": c_hits,
        "trial_top3_hit_count": t_hits,
        "top3_hit_rate_delta": delta,
        "improvement": delta,
        "reconciliation": {
            "checked": reconciliation["checked"],
            "newly_voided": len(reconciliation["voided"]),
            "voided_pairs": reconciliation["voided"],
        },
        "pairs": pairs,
    }
    return report


def review(conn, body, _role=None):
    """Review interface: reconcile revocation effects and report the metrics."""
    code = batch_code(body)
    reconciliation = reconcile(conn, code)
    return build_report(conn, code, reconciliation)


def review_batch(conn, body, _role=None):
    return review(conn, body, _role)


def recheck(conn, body, _role=None):
    """Alias for review that emphasizes the revocation reconciliation pass."""
    return review(conn, body, _role)


def report(conn, body, _role=None):
    """Read-only report without mutating reconciliation state."""
    return build_report(conn, batch_code(body))


def detail(conn, body, _role=None):
    code = batch_code(body)
    batch = _get_batch(conn, code)
    questions = conn.execute(
        "SELECT position,ref,query,correct_work,pass_code,scope_digest FROM eval_questions "
        "WHERE batch=? ORDER BY position", (code,),
    ).fetchall()
    return {"batch": dict(batch), "questions": [dict(row) for row in questions],
            "counts": _pair_counts(conn, code)}


def list_batches(conn, body=None, _role=None):
    rows = conn.execute(
        "SELECT b.code,b.title,b.status,b.created_at,b.started_at,b.finished_at,"
        "(SELECT COUNT(*) FROM eval_questions q WHERE q.batch=b.code) AS question_count,"
        "(SELECT COUNT(*) FROM eval_pairs p WHERE p.batch=b.code AND p.status='paired') AS paired_count,"
        "(SELECT COUNT(*) FROM eval_pairs p WHERE p.batch=b.code AND p.status='pending') AS pending_count,"
        "(SELECT COUNT(*) FROM eval_pairs p WHERE p.batch=b.code AND p.status='void') AS void_count "
        "FROM eval_batches b ORDER BY b.created_at,b.code"
    ).fetchall()
    return {"batches": [dict(row) for row in rows]}


# ---------------------------------------------------------------------------
# Whole-workflow entry point used by the CLI / ``python -m domain.evaluation``
# ---------------------------------------------------------------------------

def run_spec(database, spec):
    """Create (or resume) a batch from a JSON spec and return the review report."""
    if not isinstance(spec, dict):
        raise BusinessError("Evaluation spec must be a JSON object", 400)
    code = spec.get("batch") or spec.get("code")
    with storage.transaction(database) as conn:
        if not code or conn.execute("SELECT 1 FROM eval_batches WHERE code=?", (code,)).fetchone() is None:
            create_body = dict(spec)
            create_body.setdefault("batch", code or "EVAL-BATCH")
            create_batch(conn, create_body)
            code = create_body["batch"]
        run_body = {"batch": code}
        if spec.get("limit") is not None:
            run_body["limit"] = spec["limit"]
        run_pending(conn, code, _limit(run_body))
        return review(conn, {"batch": code})


def main(argv=None):
    import argparse
    import logging
    import sys
    from pathlib import Path

    root = argparse.ArgumentParser(description="Run a paired weights evaluation from a JSON spec")
    root.add_argument("--database", help="Override the SQLite file for this invocation")
    root.add_argument("--spec", required=True, help="JSON spec with trial_weights and questions")
    args = root.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    try:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        outcome = run_spec(args.database, spec)
        print(serial(outcome))
        return 0
    except (BusinessError, ValueError, OSError) as error:
        payload = error.payload() if isinstance(error, BusinessError) else {"error": "invalid_input", "detail": str(error)}
        print(serial(payload), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
