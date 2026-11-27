from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from .services.omr_service import score_answers
from .views import _find_student_by_roll_or_pen, compute_plagiarism_score


class OMRScoringTests(SimpleTestCase):
    def test_scores_are_weighted_by_question_marks(self):
        score, total, percentage, details = score_answers(
            {"1": "a", "2": "D", "3": ""},
            {"q1": "A", "q2": "B", "q3": "C"},
            ["q1", "q2", "q3"],
            {"q1": 3, "q2": 2, "q3": 1},
        )

        self.assertEqual((score, total, percentage), (3, 6, 50.0))
        self.assertTrue(details["1"]["is_correct"])
        self.assertFalse(details["2"]["is_correct"])
        self.assertEqual(details["3"]["student_ans"], "—")

    def test_matches_roll_or_pen_case_insensitively(self):
        student = SimpleNamespace(pk="s1", roll_number="R 104", pen="P-77")
        manager = SimpleNamespace(filter=lambda **kwargs: [student])
        with patch("django.contrib.auth.get_user_model", return_value=SimpleNamespace(objects=manager)):
            matched, status = _find_student_by_roll_or_pen("r104")

        self.assertIs(matched, student)
        self.assertEqual(status, "matched")

    def test_duplicate_identifiers_are_not_auto_mapped(self):
        students = [
            SimpleNamespace(pk="s1", roll_number="R104", pen=""),
            SimpleNamespace(pk="s2", roll_number="", pen="r104"),
        ]
        manager = SimpleNamespace(filter=lambda **kwargs: students)
        with patch("django.contrib.auth.get_user_model", return_value=SimpleNamespace(objects=manager)):
            matched, status = _find_student_by_roll_or_pen("R104")

        self.assertIsNone(matched)
        self.assertEqual(status, "ambiguous")

    @patch("teacher.views.attempts_collection")
    def test_similarity_comparison_is_limited_to_the_same_exam(self, attempts):
        attempts.find.return_value = []

        result = compute_plagiarism_score("an answer", "question-1", "attempt-1", "exam-1")

        self.assertEqual(result["pct"], 0)
        query = attempts.find.call_args.args[0]
        self.assertEqual(query["exam_id"], "exam-1")
