import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch


TEST_DATABASE_DIR = tempfile.TemporaryDirectory(prefix="assessment-admin-tests-")
os.environ["DB_ENGINE"] = "sqlite"
os.environ["DATABASE_PATH"] = str(Path(TEST_DATABASE_DIR.name) / "assessment.db")

import app as assessment_app


class QuestionSubmissionAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = assessment_app.app.test_client()
        cls.admin_id = assessment_app.query(
            "SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1",
            one=True,
        )["id"]

    def setUp(self):
        assessment_app.execute("DELETE FROM question_submissions")
        assessment_app.execute("DELETE FROM questions")
        self.submission_id = assessment_app.execute(
            """INSERT INTO question_submissions
            (remote_id, teacher_name, teacher_username, subject, topic, class_name, image_path,
             stem, option_a, option_b, option_c, option_d, correct_option, difficulty,
             explanation, standard, status, feedback, submitted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?)""",
            (
                "123e4567-e89b-12d3-a456-426614174000",
                "Teacher Name",
                "teacher.name",
                "Biology",
                "Roots",
                "SS1",
                "",
                "Which part absorbs water?",
                "Leaf",
                "Root",
                "Flower",
                "Stem",
                "B",
                "easy",
                "Roots absorb water.",
                "",
                "2026-10-15T12:00:00Z",
            ),
        )
        with self.client.session_transaction() as session:
            session["user_id"] = self.admin_id

    def test_approval_adds_question_to_bank_without_publishing_an_exam(self):
        response = self.client.post(
            f"/admin/question-submissions/{self.submission_id}/review",
            data={"status": "approved", "feedback": "Looks good."},
        )

        self.assertEqual(response.status_code, 302)
        question = assessment_app.query(
            "SELECT * FROM questions WHERE stem = ?",
            ("Which part absorbs water?",),
            one=True,
        )
        self.assertIsNotNone(question)
        self.assertEqual(question["created_by"], self.admin_id)
        self.assertEqual(
            assessment_app.query(
                "SELECT status, feedback, decision_synced FROM question_submissions WHERE id = ?",
                (self.submission_id,),
                one=True,
            )["status"],
            "approved",
        )
        self.assertEqual(
            assessment_app.query(
                "SELECT COUNT(*) AS count FROM exams WHERE published = 1",
                one=True,
            )["count"],
            0,
        )

    def test_pending_review_queue_offers_batch_approval_selection(self):
        response = self.client.get("/admin/question-submissions")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="batch-approve-form"', page)
        self.assertIn(f'value="{self.submission_id}" form="batch-approve-form"', page)
        self.assertIn("Approve selected questions", page)

    def test_batch_approval_adds_each_selected_pending_question(self):
        second_submission_id = assessment_app.execute(
            """INSERT INTO question_submissions
            (remote_id, teacher_name, teacher_username, subject, topic, class_name, image_path,
             stem, option_a, option_b, option_c, option_d, correct_option, difficulty,
             explanation, standard, status, feedback, submitted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?)""",
            (
                "123e4567-e89b-12d3-a456-426614174001",
                "Teacher Name", "teacher.name", "Biology", "Roots", "SS1", "",
                "Which part anchors the plant?", "Leaf", "Root", "Flower", "Stem",
                "B", "easy", "", "", "2026-10-15T12:01:00Z",
            ),
        )

        response = self.client.post(
            "/admin/question-submissions/batch-approve",
            data={"submission_ids": [str(self.submission_id), str(second_submission_id)]},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            assessment_app.query(
                "SELECT COUNT(*) AS count FROM questions WHERE subject = 'Biology'",
                one=True,
            )["count"],
            2,
        )
        self.assertEqual(
            assessment_app.query(
                "SELECT COUNT(*) AS count FROM question_submissions WHERE status = 'approved'",
                one=True,
            )["count"],
            2,
        )

    def test_batch_approval_is_all_or_nothing_when_a_selected_question_is_duplicate(self):
        second_submission_id = assessment_app.execute(
            """INSERT INTO question_submissions
            (remote_id, teacher_name, teacher_username, subject, topic, class_name, image_path,
             stem, option_a, option_b, option_c, option_d, correct_option, difficulty,
             explanation, standard, status, feedback, submitted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?)""",
            (
                "123e4567-e89b-12d3-a456-426614174002",
                "Teacher Name", "teacher.name", "Biology", "Roots", "SS1", "",
                "Which part anchors the plant?", "Leaf", "Root", "Flower", "Stem",
                "B", "easy", "", "", "2026-10-15T12:01:00Z",
            ),
        )
        assessment_app.execute(
            """INSERT INTO questions
            (subject, topic, class_name, image_path, stem, option_a, option_b, option_c,
             option_d, correct_option, difficulty, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "Biology", "Roots", "SS1", "", "Which part absorbs water?",
                "Leaf", "Root", "Flower", "Stem", "B", "easy", self.admin_id,
                "2026-10-15T12:00:00",
            ),
        )

        response = self.client.post(
            "/admin/question-submissions/batch-approve",
            data={"submission_ids": [str(self.submission_id), str(second_submission_id)]},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            assessment_app.query(
                "SELECT COUNT(*) AS count FROM question_submissions WHERE status = 'approved'",
                one=True,
            )["count"],
            0,
        )
        self.assertEqual(
            assessment_app.query(
                "SELECT COUNT(*) AS count FROM question_submissions WHERE status = 'pending'",
                one=True,
            )["count"],
            2,
        )

    def test_rejection_keeps_question_out_of_bank_and_saves_feedback(self):
        response = self.client.post(
            f"/admin/question-submissions/{self.submission_id}/review",
            data={"status": "rejected", "feedback": "Please correct option B."},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            assessment_app.query("SELECT COUNT(*) AS count FROM questions", one=True)["count"],
            0,
        )
        submission = assessment_app.query(
            "SELECT status, feedback FROM question_submissions WHERE id = ?",
            (self.submission_id,),
            one=True,
        )
        self.assertEqual(submission["status"], "rejected")
        self.assertEqual(submission["feedback"], "Please correct option B.")

    def test_duplicate_approval_is_refused(self):
        assessment_app.execute(
            """INSERT INTO questions
            (subject, topic, class_name, image_path, stem, option_a, option_b, option_c,
             option_d, correct_option, difficulty, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "Biology", "Roots", "SS1", "", "Which part absorbs water?",
                "Leaf", "Root", "Flower", "Stem", "B", "easy", self.admin_id,
                "2026-10-15T12:00:00",
            ),
        )

        response = self.client.post(
            f"/admin/question-submissions/{self.submission_id}/review",
            data={"status": "approved"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            assessment_app.query(
                "SELECT status FROM question_submissions WHERE id = ?",
                (self.submission_id,),
                one=True,
            )["status"],
            "pending",
        )

    def test_admin_can_reset_a_portal_teacher_password_through_sync(self):
        assessment_app.execute(
            """INSERT OR REPLACE INTO users
            (username, full_name, password_hash, role, class_name, subjects, active, created_at)
            VALUES (?, ?, ?, 'teacher', '', 'Biology', 1, ?)""",
            (
                "teacher.name",
                "Teacher Name",
                assessment_app.hash_password("OldTeacherPass123"),
                "2026-10-15T12:00:00",
            ),
        )
        with patch.object(assessment_app, "send_portal_teacher_password_hash") as reset_password:
            response = self.client.post(
                "/admin/question-submissions/reset-password",
                data={"username": "teacher.name", "password": "TemporaryPass123"},
            )

        self.assertEqual(response.status_code, 302)
        reset_password.assert_called_once()
        username, full_name, password_hash, active = reset_password.call_args.args
        self.assertEqual((username, full_name, active), ("teacher.name", "Teacher Name", True))
        self.assertTrue(assessment_app.check_password("TemporaryPass123", password_hash))
        self.assertEqual(
            assessment_app.query(
                "SELECT password_hash FROM users WHERE username = ?",
                ("teacher.name",),
                one=True,
            )["password_hash"],
            password_hash,
        )

    def test_admin_can_enable_or_disable_a_portal_teacher(self):
        with patch.object(assessment_app, "send_portal_teacher_status") as set_status:
            response = self.client.post(
                "/admin/question-submissions/teacher-access",
                data={"username": "teacher.name", "active": "0"},
            )

        self.assertEqual(response.status_code, 302)
        set_status.assert_called_once_with("teacher.name", False)

    def test_local_admin_can_reset_the_separate_aws_portal_password(self):
        with patch.object(assessment_app, "provision_portal_admin") as set_admin:
            response = self.client.post(
                "/admin/question-submissions/portal-admin",
                data={
                    "username": "Portal.Admin",
                    "full_name": "Portal Administrator",
                    "password": "NewUniquePortalPass123",
                },
            )

        self.assertEqual(response.status_code, 302)
        set_admin.assert_called_once_with(
            "portal.admin",
            "Portal Administrator",
            "NewUniquePortalPass123",
        )

    def test_admin_class_filter_matches_teacher_class_assignments(self):
        teacher_ids = []
        for username, class_name in (
            ("filter.teacher.ss1", "SS1"),
            ("filter.teacher.ss2", "SS2"),
        ):
            teacher_id = assessment_app.execute(
                """INSERT INTO users
                (username, full_name, password_hash, role, class_name, subjects, active, created_at)
                VALUES (?, ?, ?, 'teacher', '', 'Biology', 1, ?)""",
                (
                    username,
                    username,
                    assessment_app.hash_password("TeacherPass123"),
                    "2026-10-15T12:00:00",
                ),
            )
            teacher_ids.append(teacher_id)
            assessment_app.execute(
                "INSERT INTO teacher_class_assignments(teacher_id, class_name) VALUES (?, ?)",
                (teacher_id, class_name),
            )

        try:
            response = self.client.get("/admin?role=teacher&class_name=SS1")
            page = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn("filter.teacher.ss1", page)
            self.assertNotIn("filter.teacher.ss2", page)
        finally:
            for teacher_id in teacher_ids:
                assessment_app.execute(
                    "DELETE FROM teacher_class_assignments WHERE teacher_id = ?",
                    (teacher_id,),
                )
                assessment_app.execute("DELETE FROM users WHERE id = ?", (teacher_id,))

    def test_manual_teacher_creation_assigns_selected_classes(self):
        previous_classes = assessment_app.query(
            "SELECT value FROM settings WHERE key = ?",
            ("managed_classes",),
            one=True,
        )
        assessment_app.upsert_setting("managed_classes", "SS1, SS2")
        username = "manual.teacher.classes"
        try:
            response = self.client.post(
                "/admin",
                data={
                    "action": "user",
                    "username": username,
                    "full_name": "Manual Teacher",
                    "password": "LocalTeacherPass123",
                    "role": "teacher",
                    "subjects": "Biology",
                    "teacher_classes": ["SS1", "SS2"],
                },
            )

            self.assertEqual(response.status_code, 302)
            teacher = assessment_app.query(
                "SELECT id, password_hash FROM users WHERE username = ?",
                (username,),
                one=True,
            )
            self.assertTrue(
                assessment_app.check_password("LocalTeacherPass123", teacher["password_hash"])
            )
            self.assertEqual(
                [
                    row["class_name"]
                    for row in assessment_app.query(
                        "SELECT class_name FROM teacher_class_assignments WHERE teacher_id = ? ORDER BY class_name",
                        (teacher["id"],),
                    )
                ],
                ["SS1", "SS2"],
            )
        finally:
            teacher = assessment_app.query(
                "SELECT id FROM users WHERE username = ?",
                (username,),
                one=True,
            )
            if teacher:
                assessment_app.execute(
                    "DELETE FROM teacher_class_assignments WHERE teacher_id = ?",
                    (teacher["id"],),
                )
                assessment_app.execute("DELETE FROM users WHERE id = ?", (teacher["id"],))
            if previous_classes:
                assessment_app.upsert_setting("managed_classes", previous_classes["value"])
            else:
                assessment_app.execute(
                    "DELETE FROM settings WHERE key = ?",
                    ("managed_classes",),
                )

    def test_manual_teacher_creation_requires_valid_class_assignment(self):
        response = self.client.post(
            "/admin",
            data={
                "action": "user",
                "username": "manual.teacher.no-class",
                "full_name": "Teacher Without Class",
                "password": "LocalTeacherPass123",
                "role": "teacher",
                "subjects": "Biology",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertIsNone(
            assessment_app.query(
                "SELECT id FROM users WHERE username = ?",
                ("manual.teacher.no-class",),
                one=True,
            )
        )

    def test_teacher_csv_accepts_class_name_column_and_assigns_class(self):
        previous_classes = assessment_app.query(
            "SELECT value FROM settings WHERE key = ?",
            ("managed_classes",),
            one=True,
        )
        assessment_app.upsert_setting("managed_classes", "SS1, SS2")
        username = "csv.teacher.class"
        try:
            response = self.client.post(
                "/admin",
                data={
                    "action": "teachers_csv",
                    "teachers_csv": (
                        io.BytesIO(
                            b"username,full_name,password,subjects,class_name\n"
                            b"csv.teacher.class,CSV Teacher,TeacherPass123,Biology,SS1\n"
                        ),
                        "teachers.csv",
                    ),
                },
                content_type="multipart/form-data",
            )

            self.assertEqual(response.status_code, 302)
            teacher = assessment_app.query(
                "SELECT id FROM users WHERE username = ?",
                (username,),
                one=True,
            )
            self.assertIsNotNone(teacher)
            self.assertEqual(
                assessment_app.query(
                    "SELECT class_name FROM teacher_class_assignments WHERE teacher_id = ?",
                    (teacher["id"],),
                    one=True,
                )["class_name"],
                "SS1",
            )
        finally:
            teacher = assessment_app.query(
                "SELECT id FROM users WHERE username = ?",
                (username,),
                one=True,
            )
            if teacher:
                assessment_app.execute(
                    "DELETE FROM teacher_class_assignments WHERE teacher_id = ?",
                    (teacher["id"],),
                )
                assessment_app.execute("DELETE FROM users WHERE id = ?", (teacher["id"],))
            if previous_classes:
                assessment_app.upsert_setting("managed_classes", previous_classes["value"])
            else:
                assessment_app.execute(
                    "DELETE FROM settings WHERE key = ?",
                    ("managed_classes",),
                )

    def test_expired_registration_codes_are_deleted_automatically(self):
        expired_code = "expired-test-code"
        valid_code = "valid-test-code"
        assessment_app.execute(
            """INSERT INTO subject_access_codes
            (subject, role, code, expires_at, active, created_by, created_at)
            VALUES (?, 'student', ?, ?, 1, ?, ?)""",
            (
                "",
                expired_code,
                (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds"),
                self.admin_id,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        assessment_app.execute(
            """INSERT INTO subject_access_codes
            (subject, role, code, expires_at, active, created_by, created_at)
            VALUES (?, 'student', ?, ?, 1, ?, ?)""",
            (
                "",
                valid_code,
                (datetime.now() + timedelta(hours=1)).isoformat(timespec="seconds"),
                self.admin_id,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )

        self.assertFalse(assessment_app.valid_access_code(expired_code, "student"))
        self.assertIsNone(
            assessment_app.query(
                "SELECT id FROM subject_access_codes WHERE code = ?",
                (expired_code,),
                one=True,
            )
        )
        self.assertTrue(assessment_app.valid_access_code(valid_code, "student"))
        assessment_app.execute(
            "DELETE FROM subject_access_codes WHERE code = ?",
            (valid_code,),
        )

    def test_admin_page_shows_local_backup_button_and_teacher_class_field(self):
        response = self.client.get("/admin")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('action="/admin/backups/create"', page)
        self.assertIn("Create local backup", page)
        self.assertIn('name="teacher_classes"', page)
        self.assertIn("Sync now", page)

    def test_online_submissions_page_shows_live_aws_teacher_directory(self):
        remote_teacher = {
            "username": "aws.only.teacher",
            "full_name": "AWS Only Teacher",
            "active": True,
            "created_at": "2026-10-15T12:00:00Z",
        }
        with patch.dict(
            os.environ,
            {
                "CLOUD_PORTAL_URL": "https://portal.example.com",
                "CLOUD_PORTAL_SYNC_TOKEN": "private-test-token-value-with-at-least-32-characters",
            },
        ), patch.object(
            assessment_app,
            "get_portal_teacher_directory",
            return_value=[remote_teacher],
        ) as directory, patch.object(
            assessment_app,
            "get_portal_admin_directory",
            return_value=[{
                "username": "portal.admin",
                "full_name": "Portal Administrator",
                "active": True,
            }],
        ):
            response = self.client.get("/admin/question-submissions")

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Live AWS portal teacher accounts", page)
        self.assertIn("aws.only.teacher", page)
        self.assertIn("AWS Only Teacher", page)
        self.assertIn("Not synced locally", page)
        self.assertIn("Administrators", page)
        self.assertIn("portal.admin", page)
        self.assertIn("Portal Administrator", page)
        directory.assert_called_once_with()

    def test_admin_teacher_roster_shows_sync_state_without_credentials(self):
        teachers = [
            ("roster.pending", "Pending Teacher", "local-hash-pending", "Needs sync"),
            ("roster.synced", "Synced Teacher", "local-hash-synced", "Synced"),
            ("roster.conflict", "Conflict Teacher", "local-hash-conflict", "Conflict"),
        ]
        teacher_ids = []
        try:
            for username, full_name, password_hash, _ in teachers:
                teacher_id = assessment_app.execute(
                    """INSERT INTO users
                    (username, full_name, password_hash, role, class_name, subjects, active, created_at)
                    VALUES (?, ?, ?, 'teacher', '', 'Biology', 1, ?)""",
                    (username, full_name, password_hash, "2026-10-15T12:00:00"),
                )
                teacher_ids.append(teacher_id)
            synced = {
                "username": teachers[1][0],
                "full_name": teachers[1][1],
                "password_hash": teachers[1][2],
                "active": True,
            }
            assessment_app.execute(
                "INSERT INTO teacher_sync_state(username, synced_fingerprint) VALUES (?, ?)",
                (synced["username"], assessment_app.teacher_account_fingerprint(synced)),
            )
            assessment_app.execute(
                "INSERT INTO teacher_sync_conflicts(username, detected_at) VALUES (?, ?)",
                (teachers[2][0], "2026-10-15T12:00:00"),
            )

            response = self.client.get("/admin?role=teacher")
            page = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            for username, full_name, _, status in teachers:
                self.assertIn(username, page)
                self.assertIn(full_name, page)
                self.assertIn(status, page)
            self.assertNotIn("local-hash-", page)
            self.assertIn("Online portal sync", page)
        finally:
            for username, *_ in teachers:
                assessment_app.execute("DELETE FROM teacher_sync_state WHERE username = ?", (username,))
                assessment_app.execute("DELETE FROM teacher_sync_conflicts WHERE username = ?", (username,))
            for teacher_id in teacher_ids:
                assessment_app.execute(
                    "DELETE FROM teacher_class_assignments WHERE teacher_id = ?",
                    (teacher_id,),
                )
                assessment_app.execute("DELETE FROM users WHERE id = ?", (teacher_id,))

    def test_admin_can_filter_attempts_and_batch_grant_rewrites(self):
        students = []
        exam_id = None
        attempt_ids = []
        try:
            for username, full_name, class_name in (
                ("rewrite.batch.ss1", "Rewrite Batch Student SS1", "SS1"),
                ("rewrite.batch.ss2", "Rewrite Batch Student SS2", "SS2"),
            ):
                student_id = assessment_app.execute(
                    """INSERT INTO users
                    (username, full_name, password_hash, role, class_name, subjects, active, created_at)
                    VALUES (?, ?, 'student-hash', 'student', ?, '', 1, ?)""",
                    (username, full_name, class_name, "2026-10-15T12:00:00"),
                )
                students.append(student_id)
            exam_id = assessment_app.execute(
                """INSERT INTO exams
                (title, subject, class_name, exam_type, instructions, duration_minutes,
                 created_by, published, created_at)
                VALUES ('Batch rewrite exam', 'Biology', 'SS1', 'quiz', '', 30, ?, 1, ?)""",
                (self.admin_id, "2026-10-15T12:00:00"),
            )
            for student_id, submitted_at in zip(
                students,
                ("2026-10-15T12:30:00", ""),
            ):
                attempt_ids.append(assessment_app.execute(
                    """INSERT INTO attempts
                    (exam_id, student_id, score, total, started_at, submitted_at)
                    VALUES (?, ?, 1, 2, '2026-10-15T12:00:00', ?)""",
                    (exam_id, student_id, submitted_at),
                ))

            filtered = self.client.get(
                f"/admin?attempt_class=SS1&attempt_exam={exam_id}&attempt_status=submitted&attempt_permission=needed"
            )
            filtered_page = filtered.get_data(as_text=True)
            attempt_table = filtered_page.split('id="batch-rewrite-form"', 1)[1].split("</form>", 1)[0]
            self.assertEqual(filtered.status_code, 200)
            self.assertIn("Rewrite Batch Student SS1", attempt_table)
            self.assertNotIn("Rewrite Batch Student SS2", attempt_table)

            response = self.client.post(
                "/admin/rewrite/batch",
                data={"attempt_ids": [str(attempt_id) for attempt_id in attempt_ids]},
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(
                assessment_app.query(
                    "SELECT COUNT(*) AS count FROM rewrite_permissions WHERE attempt_id IN (?, ?)",
                    tuple(attempt_ids),
                    one=True,
                )["count"],
                2,
            )
        finally:
            for attempt_id in attempt_ids:
                assessment_app.execute("DELETE FROM rewrite_permissions WHERE attempt_id = ?", (attempt_id,))
                assessment_app.execute("DELETE FROM responses WHERE attempt_id = ?", (attempt_id,))
                assessment_app.execute("DELETE FROM attempts WHERE id = ?", (attempt_id,))
            if exam_id is not None:
                assessment_app.execute("DELETE FROM exams WHERE id = ?", (exam_id,))
            for student_id in students:
                assessment_app.execute("DELETE FROM users WHERE id = ?", (student_id,))

    def test_batch_rewrite_rejects_nonexistent_attempt_without_partial_grants(self):
        response = self.client.post(
            "/admin/rewrite/batch",
            data={"attempt_ids": ["999999999"]},
        )

        self.assertEqual(response.status_code, 302)
        self.assertIsNone(
            assessment_app.query(
                "SELECT id FROM rewrite_permissions WHERE attempt_id = ?",
                (999999999,),
                one=True,
            )
        )

    def test_exam_page_prompts_for_fullscreen_before_answering(self):
        student_username = "fullscreen.student"
        question_id = exam_id = student_id = None
        try:
            student_id = assessment_app.execute(
                """INSERT INTO users
                (username, full_name, password_hash, role, class_name, subjects, active, created_at)
                VALUES (?, 'Fullscreen Student', 'student-hash', 'student', 'SS1', '', 1, ?)""",
                (student_username, "2026-10-15T12:00:00"),
            )
            question_id = assessment_app.execute(
                """INSERT INTO questions
                (subject, topic, class_name, image_path, stem, option_a, option_b, option_c,
                 option_d, correct_option, difficulty, explanation, standard, created_by, created_at)
                VALUES ('Biology', 'Roots', 'SS1', '', 'Test question', 'A', 'B', 'C', 'D',
                        'A', 'easy', '', '', ?, ?)""",
                (self.admin_id, "2026-10-15T12:00:00"),
            )
            exam_id = assessment_app.execute(
                """INSERT INTO exams
                (title, subject, class_name, exam_type, instructions, duration_minutes,
                 created_by, published, created_at)
                VALUES ('Fullscreen test', 'Biology', 'SS1', 'quiz', '', 30, ?, 1, ?)""",
                (self.admin_id, "2026-10-15T12:00:00"),
            )
            assessment_app.execute(
                "INSERT INTO exam_questions(exam_id, question_id, position) VALUES (?, ?, 1)",
                (exam_id, question_id),
            )
            with self.client.session_transaction() as session:
                session["user_id"] = student_id

            response = self.client.get(f"/exams/{exam_id}/take")
            page = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn("Enter fullscreen to begin", page)
            self.assertIn("Enter fullscreen", page)
            self.assertIn("Continue without fullscreen", page)
            self.assertIn("Fullscreen was exited", page)
            self.assertIn("a fourth exit automatically submits the exam", page)
            self.assertIn("The exam clock is already running", page)
        finally:
            if exam_id is not None:
                attempt = assessment_app.query(
                    "SELECT id FROM attempts WHERE exam_id = ? AND student_id = ?",
                    (exam_id, student_id),
                    one=True,
                )
                if attempt:
                    assessment_app.execute("DELETE FROM responses WHERE attempt_id = ?", (attempt["id"],))
                    assessment_app.execute("DELETE FROM attempts WHERE id = ?", (attempt["id"],))
                assessment_app.execute("DELETE FROM exam_questions WHERE exam_id = ?", (exam_id,))
                assessment_app.execute("DELETE FROM exams WHERE id = ?", (exam_id,))
            if question_id is not None:
                assessment_app.execute("DELETE FROM questions WHERE id = ?", (question_id,))
            if student_id is not None:
                assessment_app.execute("DELETE FROM users WHERE id = ?", (student_id,))

    def test_local_backup_can_be_downloaded_and_restored_with_safety_copy(self):
        original_backup_dir = assessment_app.LOCAL_BACKUP_DIR
        original_upload_dir = assessment_app.UPLOAD_DIR
        with tempfile.TemporaryDirectory(prefix="assessment-admin-backup-") as backup_dir, tempfile.TemporaryDirectory(
            prefix="assessment-admin-uploads-"
        ) as uploads_dir:
            assessment_app.LOCAL_BACKUP_DIR = Path(backup_dir)
            assessment_app.UPLOAD_DIR = Path(uploads_dir)
            (assessment_app.UPLOAD_DIR / "before.txt").write_text("before", encoding="utf-8")
            try:
                create_response = self.client.post("/admin/backups/create")
                self.assertEqual(create_response.status_code, 302)
                backup = assessment_app.available_local_backups()[0]["name"]
                download = self.client.get(f"/admin/backups/{backup}")
                self.assertEqual(download.status_code, 200)
                self.assertEqual(download.mimetype, "application/zip")
                download.close()

                assessment_app.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?)",
                    ("local_restore_test", "should be removed"),
                )
                (assessment_app.UPLOAD_DIR / "after.txt").write_text("after", encoding="utf-8")
                restore_response = self.client.post(
                    "/admin/backups/restore",
                    data={"backup_name": backup, "restore_confirmation": "RESTORE"},
                )

                self.assertEqual(restore_response.status_code, 302)
                self.assertEqual(restore_response.location, "/login")
                self.assertIsNone(
                    assessment_app.query(
                        "SELECT value FROM settings WHERE key = ?",
                        ("local_restore_test",),
                        one=True,
                    )
                )
                self.assertTrue((assessment_app.UPLOAD_DIR / "before.txt").exists())
                self.assertFalse((assessment_app.UPLOAD_DIR / "after.txt").exists())
                self.assertEqual(len(assessment_app.available_local_backups()), 2)
                with self.client.session_transaction() as session:
                    self.assertNotIn("user_id", session)
            finally:
                assessment_app.LOCAL_BACKUP_DIR = original_backup_dir
                assessment_app.UPLOAD_DIR = original_upload_dir

    def test_teacher_results_require_both_assigned_subject_and_class(self):
        teacher_id = assessment_app.execute(
            """INSERT INTO users
            (username, full_name, password_hash, role, class_name, subjects, active, created_at)
            VALUES (?, ?, ?, 'teacher', '', 'Biology', 1, ?)""",
            ("scope.teacher", "Scope Teacher", assessment_app.hash_password("TeacherPass123"),
             "2026-10-15T12:00:00"),
        )
        assessment_app.execute(
            "INSERT INTO teacher_class_assignments(teacher_id, class_name) VALUES (?, ?)",
            (teacher_id, "SS1"),
        )
        inserted_usernames = []
        for index, (username, name, subject, class_name) in enumerate(
            [
                ("scope.student.allowed", "Assigned Student", "Biology", "SS1"),
                ("scope.student.class", "Wrong Class Student", "Biology", "SS2"),
                ("scope.student.subject", "Wrong Subject Student", "Chemistry", "SS1"),
            ]
        ):
            inserted_usernames.append(username)
            student_id = assessment_app.execute(
                """INSERT INTO users
                (username, full_name, password_hash, role, class_name, active, created_at)
                VALUES (?, ?, ?, 'student', ?, 1, ?)""",
                (username, name, assessment_app.hash_password("StudentPass123"), class_name,
                 "2026-10-15T12:00:00"),
            )
            exam_id = assessment_app.execute(
                """INSERT INTO exams
                (title, subject, class_name, exam_type, duration_minutes, created_by, published, created_at)
                VALUES (?, ?, ?, 'quiz', 30, ?, 1, ?)""",
                (f"Scope Exam {index}", subject, class_name, teacher_id, "2026-10-15T12:00:00"),
            )
            assessment_app.execute(
                """INSERT INTO attempts
                (exam_id, student_id, score, total, started_at, submitted_at)
                VALUES (?, ?, 8, 10, ?, ?)""",
                (exam_id, student_id, "2026-10-16T11:30:00", "2026-10-16T12:00:00"),
            )

        with self.client.session_transaction() as session:
            session["user_id"] = teacher_id

        try:
            dashboard = self.client.get("/dashboard").get_data(as_text=True)
            rankings = self.client.get("/rankings").get_data(as_text=True)
            analytics = self.client.get("/analytics").get_data(as_text=True)
            report = self.client.get("/reports/results.csv").get_data(as_text=True)
            results = self.client.get(
                "/reports/results?class_name=SS1&subject=Biology&exam_type=quiz"
            ).get_data(as_text=True)
            detailed_report = self.client.get(
                "/reports/results/details.csv?class_name=SS1&subject=Biology&exam_type=quiz"
            ).get_data(as_text=True)

            for output in (dashboard, rankings, report, results, detailed_report):
                self.assertIn("Assigned Student", output)
                self.assertNotIn("Wrong Class Student", output)
                self.assertNotIn("Wrong Subject Student", output)
            self.assertIn("1", analytics)
            self.assertNotIn("Wrong Class Student", analytics)
            self.assertNotIn("Wrong Subject Student", analytics)
        finally:
            assessment_app.execute(
                "DELETE FROM attempts WHERE student_id IN (SELECT id FROM users WHERE username LIKE 'scope.student.%')"
            )
            assessment_app.execute(
                "DELETE FROM teacher_class_assignments WHERE teacher_id = ?",
                (teacher_id,),
            )
            assessment_app.execute(
                "DELETE FROM exams WHERE created_by = ?",
                (teacher_id,),
            )
            assessment_app.execute(
                "DELETE FROM users WHERE username = ? OR username IN (?, ?, ?)",
                ( "scope.teacher", *inserted_usernames),
            )

    def test_student_results_filter_selects_individual_class_arm(self):
        student_ids = []
        exam_ids = []
        for index, (username, name, class_name) in enumerate(
            [
                ("class.filter.student.a", "Class Arm A Student", "SS1A"),
                ("class.filter.student.b", "Class Arm B Student", "SS1B"),
            ]
        ):
            student_id = assessment_app.execute(
                """INSERT INTO users
                (username, full_name, password_hash, role, class_name, active, created_at)
                VALUES (?, ?, ?, 'student', ?, 1, ?)""",
                (
                    username,
                    name,
                    assessment_app.hash_password("StudentPass123"),
                    class_name,
                    "2026-10-15T12:00:00",
                ),
            )
            student_ids.append(student_id)
            exam_id = assessment_app.execute(
                """INSERT INTO exams
                (title, subject, class_name, exam_type, duration_minutes, created_by, published, created_at)
                VALUES (?, ?, 'SS1', 'quiz', 30, ?, 1, ?)""",
                (f"Class Filter Exam {index}", "Biology", self.admin_id, "2026-10-15T12:00:00"),
            )
            exam_ids.append(exam_id)
            assessment_app.execute(
                """INSERT INTO attempts
                (exam_id, student_id, score, total, started_at, submitted_at)
                VALUES (?, ?, 8, 10, ?, ?)""",
                (exam_id, student_id, "2026-10-16T11:30:00", "2026-10-16T12:00:00"),
            )

        try:
            arm_results = self.client.get(
                "/reports/results?class_name=SS1A"
            ).get_data(as_text=True)
            cohort_results = self.client.get(
                "/reports/results?class_name=SS1"
            ).get_data(as_text=True)

            self.assertIn("Class Arm A Student", arm_results)
            self.assertNotIn("Class Arm B Student", arm_results)
            self.assertIn("Class Arm A Student", cohort_results)
            self.assertIn("Class Arm B Student", cohort_results)
        finally:
            assessment_app.execute(
                "DELETE FROM attempts WHERE student_id IN (?, ?)",
                student_ids,
            )
            assessment_app.execute(
                "DELETE FROM exams WHERE id IN (?, ?)",
                exam_ids,
            )
            assessment_app.execute(
                "DELETE FROM users WHERE id IN (?, ?)",
                student_ids,
            )

    def test_student_rankings_show_one_filtered_aggregate_table(self):
        student_ids = []
        exam_ids = []
        for index, (username, name, subject) in enumerate(
            [
                ("ranking.filter.student.bio", "Biology Ranking Student", "Biology"),
                ("ranking.filter.student.phy", "Physics Ranking Student", "Physics"),
            ]
        ):
            student_id = assessment_app.execute(
                """INSERT INTO users
                (username, full_name, password_hash, role, class_name, active, created_at)
                VALUES (?, ?, ?, 'student', 'SS1', 1, ?)""",
                (
                    username,
                    name,
                    assessment_app.hash_password("StudentPass123"),
                    "2026-10-15T12:00:00",
                ),
            )
            student_ids.append(student_id)
            exam_id = assessment_app.execute(
                """INSERT INTO exams
                (title, subject, class_name, exam_type, duration_minutes, created_by, published, created_at)
                VALUES (?, ?, 'SS1', 'quiz', 30, ?, 1, ?)""",
                (f"Ranking Filter Exam {index}", subject, self.admin_id, "2026-10-15T12:00:00"),
            )
            exam_ids.append(exam_id)
            assessment_app.execute(
                """INSERT INTO attempts
                (exam_id, student_id, score, total, started_at, submitted_at)
                VALUES (?, ?, 8, 10, ?, ?)""",
                (exam_id, student_id, "2026-10-16T11:30:00", "2026-10-16T12:00:00"),
            )

        try:
            page = self.client.get(
                "/rankings?class_name=SS1&subject=Biology&exam_type=quiz"
            ).get_data(as_text=True)

            self.assertEqual(page.count("<table>"), 1)
            self.assertIn("Biology Ranking Student", page)
            self.assertNotIn("Physics Ranking Student", page)
            self.assertIn("Combined score and percentage", page)
            self.assertNotIn('name="scope"', page)
        finally:
            assessment_app.execute(
                "DELETE FROM attempts WHERE student_id IN (?, ?)",
                student_ids,
            )
            assessment_app.execute(
                "DELETE FROM exams WHERE id IN (?, ?)",
                exam_ids,
            )
            assessment_app.execute(
                "DELETE FROM users WHERE id IN (?, ?)",
                student_ids,
            )

    def test_student_dashboard_hides_staff_navigation_and_summary_stats(self):
        student_id = assessment_app.execute(
            """INSERT INTO users
            (username, full_name, password_hash, role, class_name, active, created_at)
            VALUES (?, ?, ?, 'student', ?, 1, ?)""",
            (
                "dashboard.student",
                "Dashboard Student",
                assessment_app.hash_password("StudentPass123"),
                "SS1",
                "2026-10-15T12:00:00",
            ),
        )
        exam_id = assessment_app.execute(
            """INSERT INTO exams
            (title, subject, class_name, exam_type, duration_minutes, created_by, published, created_at)
            VALUES (?, ?, ?, 'quiz', 30, ?, 1, ?)""",
            ("Dashboard Exam", "Physics", "SS1", self.admin_id, "2026-10-15T12:00:00"),
        )
        with self.client.session_transaction() as session:
            session["user_id"] = student_id

        try:
            response = self.client.get(
                "/dashboard?subject=Chemistry&class_name=SS2&exam_type=midterm"
            )
            page = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn("Available examinations", page)
            self.assertIn("Choose an available examination to get started.", page)
            self.assertIn("Dashboard Exam", page)
            self.assertIn("student-start-exam", page)
            self.assertNotIn("Filter available examinations", page)
            self.assertNotIn("Filter exams", page)
            for staff_label in (
                "Question bank",
                "Student Rankings",
                "Student Results",
                "Performance Analytics",
                "Administration",
                "Create exam",
                "Submissions",
            ):
                self.assertNotIn(staff_label, page)
        finally:
            assessment_app.execute("DELETE FROM exams WHERE id = ?", (exam_id,))
            assessment_app.execute("DELETE FROM users WHERE id = ?", (student_id,))

    def test_school_logo_is_used_as_browser_tab_icon(self):
        with assessment_app.app.test_request_context("/"):
            page = assessment_app.app.jinja_env.get_template("base.html").render(
                school={
                    "school_name": "Test School",
                    "school_logo": "school-logo.png",
                    "theme": "ocean",
                    "theme_image": "",
                },
                user=None,
            )

        self.assertIn(
            '<link rel="icon" href="/uploads/school-logo.png">',
            page,
        )


if __name__ == "__main__":
    unittest.main()
