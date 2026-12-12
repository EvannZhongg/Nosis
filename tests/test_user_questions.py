from copy import deepcopy
import unittest

from agent_core.user_questions import validate_answer, validate_questions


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

    def test_single_question_answer_keeps_selection_order_and_normalizes_labels(self):
        self.assertEqual(
            validate_answer(
                self.questions[1], {"question_id": "clients", "option_ids": ["b", "a"]}
            ),
            {
                "question_id": "clients",
                "options": [{"id": "b", "label": "TUI"}, {"id": "a", "label": "GUI"}],
            },
        )
        self.assertEqual(
            validate_answer(
                self.questions[1], {"question_id": "clients", "text": "  IM  "}
            ),
            {
                "question_id": "clients",
                "text": "IM",
            },
        )

    def test_answer_must_be_an_object_matching_the_current_question(self):
        for answer in (
            None,
            {},
            [],
            [{"question_id": "clients", "text": "IM"}],
            {"question_id": "store", "text": "IM"},
            {"question_id": "missing", "text": "IM"},
            {"question_id": "clients", "text": "IM", "extra": True},
        ):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                validate_answer(self.questions[1], answer)

    def test_invalid_selection_or_text_is_rejected_even_when_the_other_field_is_valid(
        self,
    ):
        invalid = [
            {"question_id": "clients", "option_ids": []},
            {"question_id": "clients", "option_ids": ["a", "a"]},
            {"question_id": "clients", "option_ids": [{}]},
            {"question_id": "clients", "text": " "},
            {"question_id": "clients", "text": "IM", "option_ids": ["unknown"]},
            {"question_id": "clients", "text": "IM", "option_ids": ["a", "a"]},
            {"question_id": "clients", "text": "IM", "option_ids": "a"},
            {"question_id": "clients", "text": 123, "option_ids": ["a"]},
            {"question_id": "clients"},
        ]
        for answer in invalid:
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                validate_answer(self.questions[1], answer)
        for answer in (
            {"question_id": "store", "option_ids": ["a", "b"]},
            {"question_id": "store", "text": "IM"},
            {"question_id": "store", "option_ids": ["a"], "text": "IM"},
        ):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                validate_answer(self.questions[0], answer)

    def test_options_and_text_are_validated_independently_and_both_retained(self):
        for selected in ([], ["a"], ["a", "b"]):
            with self.subTest(selected=selected):
                result = validate_answer(
                    self.questions[1],
                    {
                        "question_id": "clients",
                        "option_ids": selected,
                        "text": "  include IM  ",
                    },
                )
                self.assertEqual(result["text"], "include IM")
                self.assertEqual(
                    [option["id"] for option in result.get("options", [])], selected
                )
        result = validate_answer(
            self.questions[1],
            {"question_id": "clients", "option_ids": ["a"], "text": " "},
        )
        self.assertNotIn("text", result)
        self.assertEqual(result["options"], [{"id": "a", "label": "GUI"}])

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
