"""Expose a scoped synthetic gallery with separate curatorial and pass interfaces."""
from domain import catalog, dialogue, evaluation, evidence, permissions, retrieval

ROLES = {"admin", "operator", "viewer"}
CURATOR = {"admin", "operator"}
ADMIN = {"admin"}

OPERATIONS = {
    "gallery.create": (catalog.create_gallery, ADMIN),
    "gallery.work": (catalog.register, CURATOR),
    "gallery.revise": (catalog.revise, CURATOR),
    "gallery.metadata": (catalog.own_metadata, CURATOR),
    "gallery.stats": (catalog.work_state, CURATOR),
    "gallery.provenance": (catalog.inspect_catalogue, CURATOR),
    "gallery.source_check": (catalog.check_source, CURATOR),
    "consent.record": (permissions.write_grant, ADMIN),
    "consent.history": (permissions.consent_history, ADMIN),
    "pass.issue": (permissions.issue, CURATOR),
    "pass.disable": (permissions.revoke_pass, ADMIN),
    "pass.status": (permissions.status, ROLES),
    "pass.coverage": (permissions.disclosure_counts, ROLES),
    "search.query": (retrieval.explicit, ROLES),
    "search.browse": (retrieval.browse, ROLES),
    "search.scope": (retrieval.exact_scope, ROLES),
    "search.sections": (retrieval.matching_sections, ROLES),
    "dialogue.begin": (dialogue.begin, ROLES),
    "dialogue.ask": (dialogue.ask, ROLES),
    "dialogue.history": (dialogue.history, ROLES),
    "dialogue.close": (dialogue.close, ROLES),
    "dialogue.replay": (dialogue.replay, ROLES),
    "dialogue.context": (dialogue.context_state, ROLES),
    "dialogue.timeline": (dialogue.safe_timeline, ROLES),
    "evidence.issue": (evidence.issue, ROLES),
    "evidence.check": (evidence.check, ROLES),
    "evidence.metadata": (evidence.metadata, ROLES),
    "evidence.sections": (evidence.follow_up_sections, ROLES),
    "evidence.quote": (evidence.quotes, ROLES),
    "evidence.verify": (evidence.verify_packed_digest, ROLES),
    "evidence.history": (evidence.history, ROLES),
    # Paired retrieval-weight evaluation (organizer workflow).
    "eval.label": (evaluation.add_label, CURATOR),
    "eval.labels": (evaluation.add_labels, CURATOR),
    "eval.create": (evaluation.create_batch, CURATOR),
    "eval.batch_create": (evaluation.create_batch, CURATOR),
    "eval.evaluate": (evaluation.evaluate, CURATOR),
    "eval.compare": (evaluation.evaluate, CURATOR),
    "eval.run": (evaluation.run, CURATOR),
    "eval.execute": (evaluation.run, CURATOR),
    "eval.review": (evaluation.review, CURATOR),
    "eval.recheck": (evaluation.recheck, CURATOR),
    "eval.report": (evaluation.review, CURATOR),
    "eval.summary": (evaluation.review, CURATOR),
    "eval.detail": (evaluation.detail, CURATOR),
    "eval.list": (evaluation.list_batches, CURATOR),
    "eval.batches": (evaluation.list_batches, CURATOR),
}

NO_REPLAY = {name for name in OPERATIONS if name.startswith(("pass.", "search.", "dialogue.", "evidence."))}


def worker_once(conn):
    from domain.inputs import now

    conn.execute("UPDATE visitor_passes SET disabled=1 WHERE expires_at<=? AND disabled=0", (now(conn),))
