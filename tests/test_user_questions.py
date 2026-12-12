from copy import deepcopy
import unittest

from agent_core.user_questions import validate_answers, validate_questions


class UserQuestionsTest(unittest.TestCase):
    def setUp(self):
        self.questions = validate_questions(
            [
                {
                    "id": "store",
                    "question": "Store?",
                    "options": [
                        {"id": "a", "label": "SQLite"},
                        {"id": "b", "label": "Redis"},
                    ],
                },
                {
                    "id": "clients",
                    "question": "Clients?",
                    "multiple": True,
                    "allow_free_text": True,
                    "options": [
                        {"id": "a", "label": "GUI"},
                        {"id": "b", "label": "TUI"},
                    ],
                },
            ]
        )

    def test_mixed_answers_are_matched_by_id_and_normalized_in_question_order(self):
        answers = validate_answers(
            self.questions,
            [
                {"question_id": "clients", "option_ids": ["b", "a"]},
                {"question_id": "store", "option_ids": ["a"]},
            ],
        )
        self.assertEqual(
            answers,
            [
                {"question_id": "store", "options": [{"id": "a", "label": "SQLite"}]},
                {
                    "question_id": "clients",
                    "options": [
                        {"id": "b", "label": "TUI"},
                        {"id": "a", "label": "GUI"},
                    ],
                },
            ],
        )
        answers = validate_answers(
            self.questions,
            [
                {"question_id": "store", "option_ids": ["b"]},
                {"question_id": "clients", "text": "  IM  "},
            ],
        )
        self.assertEqual(answers[1], {"question_id": "clients", "text": "IM"})

    def test_incomplete_duplicate_unknown_and_invalid_answers_are_rejected(self):
        valid = [
            {"question_id": "store", "option_ids": ["a"]},
            {"question_id": "clients", "option_ids": ["a", "b"]},
        ]
        invalid = [None, {}, [], valid[:1], valid + valid[:1], [valid[0], valid[0]]]
        for answer in (
            {"question_id": "missing", "option_ids": ["a"]},
            {"question_id": "store", "option_ids": ["a", "b"]},
            {"question_id": "store", "option_ids": ["unknown"]},
            {"question_id": "store", "text": "disallowed"},
            {"question_id": "store", "option_ids": ["a"], "extra": True},
        ):
            invalid.append([answer, valid[1]])
        for answer in (
            {"question_id": "clients", "option_ids": []},
            {"question_id": "clients", "option_ids": ["a", "a"]},
            {"question_id": "clients", "option_ids": [{}]},
            {"question_id": "clients", "text": " "},
            {"question_id": "clients", "text": "IM", "option_ids": ["a"]},
        ):
            invalid.append([valid[0], answer])
        for answers in invalid:
            with self.subTest(answers=answers), self.assertRaises(ValueError):
                validate_answers(self.questions, answers)

    def test_question_ids_are_unique_and_selection_flags_are_booleans(self):
        invalid = [[], None, [self.questions[0], self.questions[0]]]
        for field, value in (
            ("multiple", "yes"),
            ("allow_free_text", 1),
            ("id", " "),
            ("question", ""),
            ("options", []),
            ("unknown", True),
        ):
            question = deepcopy(self.questions[0])
            question[field] = value
            invalid.append([question])
        for questions in invalid:
            with self.subTest(questions=questions), self.assertRaises(ValueError):
                validate_questions(questions)
