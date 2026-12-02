import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path


TEST_DATABASE_DIR = tempfile.TemporaryDirectory(prefix="assessment-exam-deadline-tests-")
os.environ["DB_ENGINE"] = "sqlite"
os.environ["DATABASE_PATH"] = str(Path(TEST_DATABASE_DIR.name) / "assessment.db")

import app as assessment_app


class ExamDeadlineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = assessment_app.app.test_client()
        cls.student_id = assessment_app.query(
            "SELECT id FROM users WHERE role = 'student' ORDER BY id LIMIT 1",
            one=True,
        )["id"]
        cls.teacher_id = assessment_app.query(
            "SELECT id FROM users WHERE role = 'teacher' ORDER BY id LIMIT 1",
            one=True,
        )["id"]

    def setUp(self):
        assessment_app.execute("DELETE FROM responses")
        assessment_app.execute("DELETE FROM fullscreen_exit_events")
        assessment_app.execute("DELETE FROM attempts")
        assessment_app.execute("DELETE FROM exam_questions")
        assessment_app.execute("DELETE FROM exams")
        assessment_app.execute("DELETE FROM questions")
        now = datetime.now().isoformat(timespec="seconds")
        self.question_id = assessment_app.execute(
            """INSERT INTO questions
            (subject, topic, class_name, image_path, stem, option_a, option_b, option_c,
             option_d, correct_option, difficulty, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "Biology", "Plants", "SS1", "", "Which is correct?",
                "Correct", "Incorrect", "Incorrect", "Incorrect", "A", "easy",
                self.teacher_id, now,
            ),
        )
        self.exam_id = assessment_app.execute(
            """INSERT INTO exams
            (title, subject, class_name, exam_type, instructions, duration_minutes,
             created_by, published, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("Deadline test", "Biology", "SS1", "other", "", 1, self.teacher_id, 1, now),
        )
        assessment_app.execute(
            "INSERT INTO exam_questions(exam_id, question_id, position) VALUES (?, ?, 1)",
            (self.exam_id, self.question_id),
        )
        self.attempt_id = assessment_app.execute(
            """INSERT INTO attempts
            (exam_id, student_id, score, total, started_at, submitted_at)
            VALUES (?, ?, 0, 1, ?, '')""",
            (self.exam_id, self.student_id, (datetime.now() - timedelta(minutes=2)).isoformat(timespec="seconds")),
        )
        assessment_app.execute(
            "INSERT INTO responses(attempt_id, question_id, answer, correct) VALUES (?, ?, 'A', 0)",
            (self.attempt_id, self.question_id),
        )
        with self.client.session_transaction() as session:
            session["user_id"] = self.student_id

    def tearDown(self):
        assessment_app.execute("DELETE FROM responses")
        assessment_app.execute("DELETE FROM fullscreen_exit_events")
        assessment_app.execute("DELETE FROM attempts")
        assessment_app.execute("DELETE FROM exam_questions")
        assessment_app.execute("DELETE FROM exams")
        assessment_app.execute("DELETE FROM questions")

    def assert_expired_submission_keeps_only_saved_answers(self):
        response = assessment_app.query(
            "SELECT answer FROM responses WHERE attempt_id = ? AND question_id = ?",
            (self.attempt_id, self.question_id),
            one=True,
        )
        attempt = assessment_app.query(
            "SELECT score, submitted_at FROM attempts WHERE id = ?",
            (self.attempt_id,),
            one=True,
        )
        self.assertEqual(response["answer"], "A")
        self.assertEqual(attempt["score"], 1)
        self.assertTrue(attempt["submitted_at"])

    def test_expired_save_request_does_not_replace_a_saved_answer(self):
        response = self.client.post(
            f"/exams/{self.exam_id}/save",
            json={"answers": {str(self.question_id): "B"}, "submit": False},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "submitted")
        self.assert_expired_submission_keeps_only_saved_answers()

    def test_expired_form_submission_does_not_replace_a_saved_answer(self):
        response = self.client.post(
            f"/exams/{self.exam_id}/take",
            data={f"question_{self.question_id}": "B"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, f"/exams/{self.exam_id}/result")
        self.assert_expired_submission_keeps_only_saved_answers()

    def test_fourth_fullscreen_exit_submits_with_only_previously_saved_answers(self):
        assessment_app.execute(
            "UPDATE attempts SET started_at = ? WHERE id = ?",
            (datetime.now().isoformat(timespec="seconds"), self.attempt_id),
        )

        for violations in range(1, 4):
            response = self.client.post(
                f"/exams/{self.exam_id}/fullscreen-exit",
                json={"event_id": f"fullscreen-exit-event-{violations}"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["status"], "warning")
            self.assertEqual(response.json["violations"], violations)

        duplicate = self.client.post(
            f"/exams/{self.exam_id}/fullscreen-exit",
            json={"event_id": "fullscreen-exit-event-3"},
        )
        self.assertEqual(duplicate.json["violations"], 3)

        fourth = self.client.post(
            f"/exams/{self.exam_id}/fullscreen-exit",
            json={"event_id": "fullscreen-exit-event-4"},
        )
        self.assertEqual(fourth.status_code, 200)
        self.assertEqual(fourth.json["status"], "submitted")
        self.assertEqual(fourth.json["reason"], "fullscreen_limit")
        self.assertEqual(fourth.json["violations"], 4)
        self.assert_expired_submission_keeps_only_saved_answers()


if __name__ == "__main__":
    unittest.main()
