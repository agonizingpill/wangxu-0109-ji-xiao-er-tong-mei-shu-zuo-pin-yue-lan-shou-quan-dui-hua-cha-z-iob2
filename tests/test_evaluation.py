"""Tests for the paired current-vs-trial weight evaluation workflow."""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from domain.seed import GALLERY, MOSS, SAIL, STAR
from runtime import auth, storage, web
from runtime.errors import BusinessError
from tests import GalleryCase

ROOT = Path(__file__).resolve().parents[1]
TITLE_TRIAL = {"invented_title": 8, "display_summary": 1, "technique": 1, "motif": 1, "labels": 1}
BALANCED_TRIAL = {"invented_title": 4, "display_summary": 2, "technique": 1.5, "motif": 1.5, "labels": 1.1}


def crafted_weight_fixture(case):
    """Register TARGET plus three body-stuffed decoys and a scoped pass.

    Under the live weights the labeled TARGET ranks fourth (outside top three);
    the title-heavy trial weights lift it to first. Verified against the
    stdlib ranker so the assertion is deterministic.
    """
    works = [
        ("WORK-TARGET", "蓝纸剪出星轨", "灰纸上的透明线条与空白圆圈。", "剪接固定的手工做法。",
         "多层圆圈构成装饰。", ["灰纸", "圆圈"]),
        ("WORK-DEC-A", "蓝纸档案甲", "蓝纸蓝纸蓝纸，剪出星轨剪出星轨，星轨蓝纸。",
         "用蓝纸剪出后固定，剪出层次，蓝纸剪段。", "星轨主题反复出现，蓝纸镶边。", ["蓝纸", "星轨", "剪出"]),
        ("WORK-DEC-B", "星轨手册乙", "星轨星轨星轨铺在格线上，蓝纸剪出的片段。",
         "细点胶固定蓝纸，剪出星轨形状。", "剪出的蓝纸与星轨图案。", ["星轨", "蓝纸"]),
        ("WORK-DEC-C", "剪出工艺丙", "剪出蓝纸片段，剪出星轨轮廓，蓝纸叠层。",
         "专有黏膜制版，剪出凹槽，蓝纸压纹。", "星轨和蓝纸构成的画面。", ["剪出", "蓝纸"]),
    ]
    for code, title, summary, technique, motif, labels in works:
        case.call("gallery.work", {
            "work": code, "gallery": GALLERY, "intake_ref": "INTAKE-" + code,
            "invented_title": title, "display_summary": summary, "technique": technique,
            "motif": motif, "source_ref": "SHEET-" + code, "structure_labels": labels,
        }, "operator")
    for code, *_ in works:
        case.call("consent.record", {
            "work": code, "expected_revision": 0, "work_revision": 1,
            "authority_ref": "CONSENT-" + code, "level": "citations",
            "opens_at": case.now - 120, "expires_at": case.now + 7200,
        }, "admin")
    case.pass_([work[0] for work in works], code="PASS-WEIGHT", seconds=3600)
    return [work[0] for work in works]


class EvaluationPairTests(GalleryCase):
    def eval_call(self, command, body, actor="operator"):
        return self.call(command, body, actor)

    def assert_eval_error(self, body, *codes):
        with self.assertRaises(BusinessError) as raised:
            self.eval_call("eval.create", body)
        self.assertIn(raised.exception.code, codes)
        return raised.exception

    def test_trial_weights_change_top3_hit_and_review_contract(self):
        codes = crafted_weight_fixture(self)
        self.assertEqual(codes[0], "WORK-TARGET")
        created = self.eval_call("eval.create", {
            "batch": "EVAL-FLIP", "title": "weight flip", "trial_weights": TITLE_TRIAL,
            "questions": [{"ref": "Q-FLIP", "query": "蓝纸剪出星轨",
                           "correct_work": "WORK-TARGET", "pass_code": "PASS-WEIGHT"}],
        })
        self.assertEqual(created["question_count"], 1)
        # Inline labels are registered as pre-labeled questions.
        with storage.transaction(self.path, write=False) as conn:
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM eval_labeled_questions WHERE ref='Q-FLIP'").fetchone())

        progress = self.eval_call("eval.run", {"batch": "EVAL-FLIP"})
        self.assertEqual(progress["ran"], 1)
        self.assertEqual(progress["status"], "completed")

        report = self.eval_call("eval.review", {"batch": "EVAL-FLIP"})
        # Contract: common paired sample count and both arms' top-3 rates.
        self.assertEqual(report["common_samples"], 1)
        self.assertEqual(report["common_count"], 1)
        self.assertEqual(report["current_top3_hits"], 0)
        self.assertEqual(report["trial_top3_hits"], 1)
        self.assertEqual(report["current_top3_hit_rate"], 0.0)
        self.assertEqual(report["trial_top3_hit_rate"], 1.0)
        # Alias spellings used across the transport surface.
        self.assertEqual(report["baseline_top3_hit_rate"], 0.0)
        self.assertEqual(report["candidate_top3_hit_rate"], 1.0)
        self.assertEqual(report["production_top3_hit_rate"], 0.0)
        self.assertEqual(report["experiment_top3_hit_rate"], 1.0)
        self.assertEqual(report["current"]["top3_hit_rate"], 0.0)
        self.assertEqual(report["trial"]["top3_hit_rate"], 1.0)
        self.assertEqual(report["improvement"], 1.0)

        pair = report["pairs"][0]
        self.assertEqual(pair["status"], "paired")
        self.assertEqual(pair["current_rank"],
                         ["WORK-DEC-A", "WORK-DEC-B", "WORK-DEC-C", "WORK-TARGET"])
        self.assertEqual(pair["trial_rank"],
                         ["WORK-TARGET", "WORK-DEC-A", "WORK-DEC-B", "WORK-DEC-C"])
        self.assertFalse(pair["current_top3_hit"])
        self.assertTrue(pair["trial_top3_hit"])

        # The read-only report command agrees with the reconciling review.
        plain = self.eval_call("eval.report", {"batch": "EVAL-FLIP"})
        self.assertEqual(plain["common_samples"], 1)
        self.assertEqual(plain["trial_top3_hit_rate"], 1.0)

    def test_chunked_run_is_resumable_and_paired_results_are_reused(self):
        self.pass_([STAR, SAIL], code="PASS-PAIR")
        questions = [
            {"ref": "Q1", "query": "纸星绕环", "correct_work": STAR, "pass_code": "PASS-PAIR"},
            {"ref": "Q2", "query": "折帆日记", "correct_work": SAIL, "pass_code": "PASS-PAIR"},
            {"ref": "Q3", "query": "纸星绕环的技法和图案", "correct_work": STAR, "pass_code": "PASS-PAIR"},
        ]
        self.eval_call("eval.create", {
            "batch": "EVAL-RESUME", "trial_weights": BALANCED_TRIAL, "questions": questions})

        first = self.eval_call("eval.run", {"batch": "EVAL-RESUME", "limit": 1})
        self.assertEqual((first["ran"], first["paired"], first["pending"]), (1, 1, 2))
        partial = self.eval_call("eval.review", {"batch": "EVAL-RESUME"})
        self.assertEqual(partial["common_samples"], 1)
        self.assertEqual(partial["pending_samples"], 2)

        with storage.transaction(self.path, write=False) as conn:
            row = conn.execute(
                "SELECT completed_at,current_rank,trial_rank FROM eval_pairs "
                "WHERE batch='EVAL-RESUME' AND position=1").fetchone()
            first_completed = row["completed_at"]
            first_current_rank = row["current_rank"]
        time.sleep(1.1)  # the seconds clock must move to expose any recompute

        second = self.eval_call("eval.run", {"batch": "EVAL-RESUME"})
        self.assertEqual((second["ran"], second["paired"], second["pending"]), (2, 3, 0))
        self.assertEqual(second["status"], "completed")

        with storage.transaction(self.path, write=False) as conn:
            row = conn.execute(
                "SELECT completed_at,current_rank,trial_rank FROM eval_pairs "
                "WHERE batch='EVAL-RESUME' AND position=1").fetchone()
            self.assertEqual(row["completed_at"], first_completed)
            self.assertEqual(row["current_rank"], first_current_rank)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM eval_pairs WHERE batch='EVAL-RESUME' AND status='paired'").fetchone()[0], 3)

        # A third invocation has nothing pending and must not rewrite pairs.
        third = self.eval_call("eval.run", {"batch": "EVAL-RESUME"})
        self.assertEqual(third["ran"], 0)
        self.assertEqual(third["paired"], 3)

        report = self.eval_call("eval.review", {"batch": "EVAL-RESUME"})
        self.assertEqual(report["common_samples"], 3)
        self.assertEqual(report["current_top3_hits"], 3)
        self.assertEqual(report["trial_top3_hits"], 3)
        self.assertEqual(report["current_top3_hit_rate"], 1.0)
        self.assertEqual(report["trial_top3_hit_rate"], 1.0)

    def test_labels_added_after_batch_freeze_are_left_for_next_batch(self):
        self.pass_([STAR, SAIL], code="PASS-LABEL")
        self.pass_([MOSS], code="PASS-MOSS", gallery="GALLERY-ELSE")
        self.eval_call("eval.label", {"ref": "QL1", "query": "纸星绕环",
                                      "correct_work": STAR, "pass_code": "PASS-LABEL"})
        self.eval_call("eval.label", {"ref": "QL2", "query": "折帆日记",
                                      "correct_work": SAIL, "pass_code": "PASS-LABEL"})
        batch_one = self.eval_call("eval.create", {
            "batch": "EVAL-B1", "trial_weights": TITLE_TRIAL, "label_refs": ["QL1", "QL2"]})
        self.assertEqual(batch_one["question_count"], 2)
        self.eval_call("eval.run", {"batch": "EVAL-B1"})

        # A supplementary judgment arriving after the run belongs to batch two.
        self.eval_call("eval.label", {"ref": "QL3", "query": "苔线迷径",
                                      "correct_work": MOSS, "pass_code": "PASS-MOSS"})
        with storage.transaction(self.path, write=False) as conn:
            refs = [row[0] for row in conn.execute(
                "SELECT ref FROM eval_questions WHERE batch='EVAL-B1' ORDER BY position")]
        self.assertEqual(refs, ["QL1", "QL2"])

        batch_two = self.eval_call("eval.create", {
            "batch": "EVAL-B2", "trial_weights": TITLE_TRIAL,
            "label_refs": ["QL1", "QL2", "QL3"]})
        self.assertEqual(batch_two["question_count"], 3)
        self.eval_call("eval.run", {"batch": "EVAL-B2"})
        report = self.eval_call("eval.review", {"batch": "EVAL-B2"})
        self.assertEqual(report["common_samples"], 3)
        moss_pair = next(p for p in report["pairs"] if p["ref"] == "QL3")
        self.assertEqual(moss_pair["current_rank"][:1], [MOSS])
        self.assertTrue(moss_pair["current_top3_hit"])

    def test_revocation_voids_related_pairs_even_if_revoked_work_missed_top3(self):
        self.pass_([STAR, SAIL], code="PASS-BOTH")
        self.pass_([SAIL], code="PASS-SAIL-ONLY")
        questions = [
            {"ref": "Q-STAR", "query": "纸星绕环", "correct_work": STAR, "pass_code": "PASS-BOTH"},
            # This query never matches STAR: the revoked painting is absent
            # from the ranking, yet the pair still shares the invalid corpus.
            {"ref": "Q-SAIL", "query": "折帆日记", "correct_work": SAIL, "pass_code": "PASS-BOTH"},
            {"ref": "Q-SOLO", "query": "折帆日记", "correct_work": SAIL, "pass_code": "PASS-SAIL-ONLY"},
        ]
        self.eval_call("eval.create", {
            "batch": "EVAL-VOID", "trial_weights": BALANCED_TRIAL, "questions": questions})
        self.eval_call("eval.run", {"batch": "EVAL-VOID"})
        before = self.eval_call("eval.review", {"batch": "EVAL-VOID"})
        self.assertEqual(before["common_samples"], 3)
        self.assertEqual(before["current_top3_hit_rate"], 1.0)

        # The organizer records the guardian revocation of STAR.
        self.grant()

        after = self.eval_call("eval.review", {"batch": "EVAL-VOID"})
        self.assertEqual(after["common_samples"], 1)
        self.assertEqual(after["voided_samples"], 2)
        self.assertEqual(after["pending_samples"], 0)
        self.assertEqual(after["current_top3_hits"], 1)
        self.assertEqual(after["trial_top3_hits"], 1)
        self.assertEqual(after["current_top3_hit_rate"], 1.0)
        self.assertEqual(after["trial_top3_hit_rate"], 1.0)

        voided = {item["ref"]: item for item in after["reconciliation"]["voided_pairs"]}
        self.assertEqual(set(voided), {"Q-STAR", "Q-SAIL"})
        self.assertEqual({item["reason"] for item in voided.values()}, {"consent_revoked"})

        sail_pair = voided["Q-SAIL"]
        self.assertNotIn(STAR, sail_pair["original"]["current_rank"])
        self.assertTrue(sail_pair["original"]["current_top3_hit"])
        self.assertEqual(sail_pair["recomputed_live"]["current_rank"], [SAIL])
        self.assertEqual(sail_pair["recomputed_live"]["trial_rank"], [SAIL])
        star_pair = voided["Q-STAR"]
        self.assertEqual(star_pair["recomputed_live"]["current_rank"], [])

        solo = next(p for p in after["pairs"] if p["ref"] == "Q-SOLO")
        self.assertEqual(solo["status"], "paired")
        self.assertTrue(solo["current_top3_hit"])
        self.assertTrue(solo["trial_top3_hit"])

        # Re-running the review is idempotent: void decisions persist.
        again = self.eval_call("eval.review", {"batch": "EVAL-VOID"})
        self.assertEqual(again["reconciliation"]["newly_voided"], 0)
        self.assertEqual(again["common_samples"], 1)
        self.assertEqual(again["voided_samples"], 2)

        with storage.transaction(self.path, write=False) as conn:
            statuses = {row["ref"]: row["status"] for row in conn.execute(
                "SELECT q.ref AS ref,p.status AS status FROM eval_questions q "
                "JOIN eval_pairs p ON (p.batch,p.position)=(q.batch,q.position) "
                "WHERE q.batch='EVAL-VOID'")}
        self.assertEqual(statuses, {"Q-STAR": "void", "Q-SAIL": "void", "Q-SOLO": "paired"})

    def test_revocation_between_chunks_voids_pairs_completed_after_resume(self):
        self.pass_([STAR, SAIL], code="PASS-MID")
        questions = [
            {"ref": "Q1", "query": "纸星绕环", "correct_work": STAR, "pass_code": "PASS-MID"},
            {"ref": "Q2", "query": "折帆日记", "correct_work": SAIL, "pass_code": "PASS-MID"},
        ]
        self.eval_call("eval.create", {
            "batch": "EVAL-MID", "trial_weights": BALANCED_TRIAL, "questions": questions})
        first = self.eval_call("eval.run", {"batch": "EVAL-MID", "limit": 1})
        self.assertEqual(first["ran"], 1)

        # Revocation lands while the batch is interrupted, before resume.
        self.grant()

        # Resume runs the remaining question against the run-start pinned scope.
        resumed = self.eval_call("eval.run", {"batch": "EVAL-MID"})
        self.assertEqual(resumed["ran"], 1)
        self.assertEqual(resumed["pending"], 0)
        with storage.transaction(self.path, write=False) as conn:
            q2_rank = conn.execute(
                "SELECT current_rank FROM eval_pairs WHERE batch='EVAL-MID' AND position=2").fetchone()[0]
        self.assertEqual(json.loads(q2_rank), [SAIL])

        report = self.eval_call("eval.review", {"batch": "EVAL-MID"})
        self.assertEqual(report["common_samples"], 0)
        self.assertEqual(report["voided_samples"], 2)
        voided = {item["ref"]: item for item in report["reconciliation"]["voided_pairs"]}
        self.assertEqual(set(voided), {"Q1", "Q2"})
        self.assertTrue(all(item["reason"] == "consent_revoked" for item in voided.values()))

    def test_drift_from_disabled_pass_also_voids_pair(self):
        issued = self.pass_([STAR], code="PASS-DISABLE")
        self.eval_call("eval.create", {
            "batch": "EVAL-DISABLE", "trial_weights": TITLE_TRIAL,
            "questions": [{"ref": "Q-D", "query": "纸星绕环", "correct_work": STAR,
                           "pass_code": "PASS-DISABLE"}]})
        self.eval_call("eval.run", {"batch": "EVAL-DISABLE"})
        self.call("pass.disable", {"pass_code": "PASS-DISABLE"}, "admin")
        report = self.eval_call("eval.review", {"batch": "EVAL-DISABLE"})
        self.assertEqual(report["common_samples"], 0)
        self.assertEqual(report["voided_samples"], 1)
        self.assertEqual(report["reconciliation"]["voided_pairs"][0]["reason"], "pass_disabled")
        self.assertIn("access_pass", issued)  # fixture still carries the raw pass secret

    def test_weight_input_validation_and_field_aliases(self):
        self.pass_([STAR], code="PASS-W")
        question = [{"ref": "Q-W", "query": "纸星绕环", "correct_work": STAR, "pass_code": "PASS-W"}]
        self.assert_eval_error({"batch": "EVAL-W0", "trial_weights": {}, "questions": question},
                               "eval_weights_input")
        self.assert_eval_error({"batch": "EVAL-W1", "trial_weights": {"invented_title": 4},
                                "questions": question}, "eval_weights_complete")
        self.assert_eval_error({
            "batch": "EVAL-W2",
            "trial_weights": {**BALANCED_TRIAL, "unknown_field": 1},
            "questions": question}, "eval_weights_field")
        self.assert_eval_error({
            "batch": "EVAL-W3",
            "trial_weights": {**BALANCED_TRIAL, "invented_title": "high"},
            "questions": question}, "eval_weights_value")
        self.assert_eval_error({
            "batch": "EVAL-W4",
            "trial_weights": {**BALANCED_TRIAL, "invented_title": True},
            "questions": question}, "eval_weights_value")
        self.assert_eval_error({
            "batch": "EVAL-W5",
            "trial_weights": {**BALANCED_TRIAL, "invented_title": -2},
            "questions": question}, "eval_weights_value")
        # Short field aliases are accepted and normalized to the ranker keys.
        created = self.eval_call("eval.create", {
            "batch": "EVAL-ALIAS",
            "trial_weights": {"title": 6, "summary": 1, "technique": 1, "motif": 1, "label": 1},
            "questions": question})
        self.assertEqual(created["trial_weights"], {
            "invented_title": 6.0, "display_summary": 1.0, "technique": 1.0,
            "motif": 1.0, "labels": 1.0})

    def test_batch_and_label_reference_errors(self):
        # Unknown pass / work are rejected at registration.
        with self.assertRaises(BusinessError) as raised:
            self.eval_call("eval.label", {"ref": "QL-BAD-PASS", "query": "纸星绕环",
                                          "correct_work": STAR, "pass_code": "PASS-MISSING"})
        self.assertEqual(raised.exception.code, "eval_pass_missing")
        self.pass_([STAR], code="PASS-OK")
        with self.assertRaises(BusinessError) as raised:
            self.eval_call("eval.label", {"ref": "QL-BAD-WORK", "query": "纸星绕环",
                                          "correct_work": "WORK-GHOST", "pass_code": "PASS-OK"})
        self.assertEqual(raised.exception.code, "eval_work_missing")
        # Unknown batch on review.
        with self.assertRaises(BusinessError) as raised:
            self.eval_call("eval.review", {"batch": "EVAL-GHOST"})
        self.assertEqual(raised.exception.code, "eval_batch_missing")
        # Duplicate batch code conflicts.
        body = {"batch": "EVAL-DUP", "trial_weights": TITLE_TRIAL,
                "questions": [{"ref": "Q-D", "query": "纸星绕环", "correct_work": STAR,
                               "pass_code": "PASS-OK"}]}
        self.eval_call("eval.create", body)
        with self.assertRaises(BusinessError) as raised:
            self.eval_call("eval.create", body)
        self.assertEqual(raised.exception.code, "eval_batch_exists")

    def test_viewer_role_cannot_drive_evaluation(self):
        with self.assertRaises(BusinessError) as raised:
            self.call("eval.review", {"batch": "EVAL-ANY"}, "viewer")
        self.assertEqual(raised.exception.code, "forbidden")
        with self.assertRaises(BusinessError) as raised:
            self.call("eval.run", {"batch": "EVAL-ANY"}, "viewer")
        self.assertEqual(raised.exception.code, "forbidden")

    def test_one_shot_evaluate_command_creates_runs_and_reviews(self):
        self.pass_([STAR], code="PASS-ONESHOT")
        report = self.eval_call("eval.evaluate", {
            "batch": "EVAL-ONESHOT", "trial_weights": TITLE_TRIAL,
            "questions": [{"ref": "Q-1", "query": "纸星绕环",
                           "correct_work": STAR, "pass_code": "PASS-ONESHOT"}]})
        self.assertEqual(report["common_samples"], 1)
        self.assertEqual(report["current_top3_hit_rate"], 1.0)
        self.assertEqual(report["trial_top3_hit_rate"], 1.0)
        self.assertEqual(report["run"]["ran"], 1)
        self.assertEqual(report["run"]["status"], "completed")
        # The batch is now persisted and a normal review agrees.
        again = self.eval_call("eval.review", {"batch": "EVAL-ONESHOT"})
        self.assertEqual(again["common_samples"], 1)

    def test_questions_may_reference_pass_by_access_secret(self):
        issued = self.pass_([STAR], code="PASS-SECRET")
        report = self.eval_call("eval.evaluate", {
            "batch": "EVAL-SECRET", "trial_weights": TITLE_TRIAL,
            "questions": [{"ref": "Q-S", "query": "纸星绕环", "correct_work": STAR,
                           "access_pass": issued["access_pass"]}]})
        self.assertEqual(report["common_samples"], 1)
        self.assertEqual(report["pairs"][0]["pass_code"], "PASS-SECRET")
        with storage.transaction(self.path, write=False) as conn:
            stored = conn.execute(
                "SELECT pass_code FROM eval_questions WHERE batch='EVAL-SECRET'").fetchone()[0]
        self.assertEqual(stored, "PASS-SECRET")

    def test_run_refuses_pass_unavailable_at_run_start(self):
        self.pass_([STAR], code="PASS-DEAD")
        self.call("pass.disable", {"pass_code": "PASS-DEAD"}, "admin")
        self.eval_call("eval.create", {
            "batch": "EVAL-DEAD", "trial_weights": TITLE_TRIAL,
            "questions": [{"ref": "Q-D", "query": "纸星绕环", "correct_work": STAR,
                           "pass_code": "PASS-DEAD"}]})
        with self.assertRaises(BusinessError) as raised:
            self.eval_call("eval.run", {"batch": "EVAL-DEAD"})
        self.assertEqual(raised.exception.code, "eval_pass_unavailable")

    def test_batch_listing_and_detail(self):
        self.pass_([STAR], code="PASS-LIST")
        self.eval_call("eval.create", {
            "batch": "EVAL-LIST", "trial_weights": TITLE_TRIAL,
            "questions": [{"ref": "Q-L", "query": "纸星绕环", "correct_work": STAR,
                           "pass_code": "PASS-LIST"}]})
        listed = self.eval_call("eval.batches", {})
        row = next(b for b in listed["batches"] if b["code"] == "EVAL-LIST")
        self.assertEqual(row["question_count"], 1)
        self.assertEqual(row["pending_count"], 1)
        detail = self.eval_call("eval.detail", {"batch": "EVAL-LIST"})
        self.assertEqual(detail["batch"]["status"], "created")
        self.assertEqual(detail["questions"][0]["ref"], "Q-L")


class EvaluationConsoleTests(GalleryCase):
    def _spec(self, directory, name="spec.json"):
        self.pass_([STAR, SAIL], code="PASS-CLI")
        spec = {
            "batch": "EVAL-CLI",
            "trial_weights": TITLE_TRIAL,
            "questions": [
                {"ref": "Q-CLI-1", "query": "纸星绕环", "correct_work": STAR, "pass_code": "PASS-CLI"},
                {"ref": "Q-CLI-2", "query": "折帆日记", "correct_work": SAIL, "pass_code": "PASS-CLI"},
            ],
        }
        path = directory / name
        path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        return path

    def test_app_eval_subcommand_runs_and_resumes_spec(self):
        spec = self._spec(self.path.parent)
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        first = subprocess.run(
            [sys.executable, "-m", "app", "--database", str(self.path), "eval", "--spec", str(spec)],
            cwd=ROOT, capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        report = json.loads(first.stdout)
        self.assertEqual(report["batch"], "EVAL-CLI")
        self.assertEqual(report["common_samples"], 2)
        self.assertEqual(report["current_top3_hit_rate"], 1.0)
        self.assertEqual(report["trial_top3_hit_rate"], 1.0)

        # Same spec again resumes the existing batch instead of recreating it.
        second = subprocess.run(
            [sys.executable, "-m", "app", "--database", str(self.path), "eval", "--spec", str(spec)],
            cwd=ROOT, capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        resumed = json.loads(second.stdout)
        self.assertEqual(resumed["common_samples"], 2)
        self.assertEqual(resumed["status"], "completed")

        # The generic command channel exposes the review interface to the CLI.
        reviewed = subprocess.run(
            [sys.executable, "-m", "app", "--database", str(self.path), "call",
             "eval.review", "--role", "operator", "--body", json.dumps({"batch": "EVAL-CLI"})],
            cwd=ROOT, capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(reviewed.returncode, 0, reviewed.stderr)
        via_call = json.loads(reviewed.stdout)
        self.assertEqual(via_call["common_samples"], 2)

    def test_module_entrypoint_runs_spec(self):
        spec = self._spec(self.path.parent, name="module-spec.json")
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        run = subprocess.run(
            [sys.executable, "-m", "domain.evaluation", "--database", str(self.path),
             "--spec", str(spec)],
            cwd=ROOT, capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["common_samples"], 2)


class EvaluationHttpReviewTests(GalleryCase):
    def setUp(self):
        super().setUp()
        self._old_database = os.environ.get("SERVICE_DATABASE")
        os.environ["SERVICE_DATABASE"] = str(self.path)
        self.addCleanup(self._restore_database)
        self.pass_([STAR, SAIL], code="PASS-HTTP")
        self.call("eval.create", {
            "batch": "EVAL-HTTP", "trial_weights": TITLE_TRIAL,
            "questions": [
                {"ref": "Q-H1", "query": "纸星绕环", "correct_work": STAR, "pass_code": "PASS-HTTP"},
                {"ref": "Q-H2", "query": "折帆日记", "correct_work": SAIL, "pass_code": "PASS-HTTP"},
            ]}, "operator")
        self.call("eval.run", {"batch": "EVAL-HTTP"}, "operator")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _restore_database(self):
        if self._old_database is None:
            os.environ.pop("SERVICE_DATABASE", None)
        else:
            os.environ["SERVICE_DATABASE"] = self._old_database

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _get(self, path, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        request = urllib.request.Request(self.base + path, headers=headers)
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def _post_command(self, command, body, token):
        request = urllib.request.Request(
            f"{self.base}/commands/{command}", data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_get_review_endpoint_returns_common_samples_and_rates(self):
        token = auth.issue("operator")
        report = self._get("/eval/review?batch=EVAL-HTTP", token)
        self.assertEqual(report["batch"], "EVAL-HTTP")
        self.assertEqual(report["common_samples"], 2)
        self.assertEqual(report["current_top3_hit_rate"], 1.0)
        self.assertEqual(report["trial_top3_hit_rate"], 1.0)
        # The generic command transport serves the same review interface.
        posted = self._post_command("eval.review", {"batch": "EVAL-HTTP"}, token)
        self.assertEqual(posted["common_samples"], 2)

    def test_review_endpoint_requires_bearer_session(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self._get("/eval/review?batch=EVAL-HTTP")
        self.assertEqual(raised.exception.code, 401)

    def test_review_endpoint_requires_batch_parameter(self):
        token = auth.issue("operator")
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self._get("/eval/review", token)
        self.assertEqual(raised.exception.code, 400)


class EvaluationImportShimTests(GalleryCase):
    def test_alias_modules_expose_engine(self):
        from domain import eval as domain_eval_alias
        from domain import evaluation as domain_evaluation
        import evaluation as root_evaluation
        import eval as root_eval
        for module in (domain_evaluation, domain_eval_alias, root_evaluation, root_eval):
            self.assertTrue(callable(module.review))
            self.assertTrue(callable(module.create_batch))
            self.assertTrue(hasattr(module, "TOP_K"))
