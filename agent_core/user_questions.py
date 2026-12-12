"""Shared question and answer validation for user interaction jobs."""

from .tools.base import JSONValue


def validate_questions(raw: JSONValue) -> list[dict[str, JSONValue]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("'questions' must be a non-empty array")
    questions = []
    ids = set()
    for question in raw:
        if not isinstance(question, dict) or set(question) - {
            "id",
            "question",
            "options",
            "multiple",
            "allow_free_text",
        }:
            raise ValueError("invalid question fields")
        normalized = {}
        for field in ("id", "question"):
            value = question.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"question '{field}' must be a non-empty string")
            normalized[field] = value.strip()
        if normalized["id"] in ids:
            raise ValueError(f"duplicate question id: {normalized['id']}")
        ids.add(normalized["id"])
        for field in ("multiple", "allow_free_text"):
            value = question.get(field, False)
            if not isinstance(value, bool):
                raise ValueError(f"'{field}' must be a boolean")
            normalized[field] = value
        options = question.get("options")
        if not isinstance(options, list) or not options:
            raise ValueError("'options' must be a non-empty array")
        normalized_options = []
        option_ids = set()
        for option in options:
            if not isinstance(option, dict) or set(option) - {
                "id",
                "label",
                "description",
                "recommended",
            }:
                raise ValueError("invalid option fields")
            item = {}
            for field in ("id", "label"):
                value = option.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"option '{field}' must be a non-empty string")
                item[field] = value.strip()
            if item["id"] in option_ids:
                raise ValueError(f"duplicate option id: {item['id']}")
            option_ids.add(item["id"])
            if "description" in option:
                if not isinstance(option["description"], str):
                    raise ValueError("option 'description' must be a string")
                item["description"] = option["description"]
            if "recommended" in option:
                if not isinstance(option["recommended"], bool):
                    raise ValueError("option 'recommended' must be a boolean")
                item["recommended"] = option["recommended"]
            normalized_options.append(item)
        normalized["options"] = normalized_options
        questions.append(normalized)
    return questions


def validate_answers(
    questions: list[dict[str, JSONValue]], raw: JSONValue
) -> list[dict[str, JSONValue]]:
    if not isinstance(raw, list) or len(raw) != len(questions):
        raise ValueError("answer every question exactly once")
    by_id = {}
    for answer in raw:
        if not isinstance(answer, dict) or set(answer) - {
            "question_id",
            "option_ids",
            "text",
        }:
            raise ValueError("invalid answer fields")
        question_id = answer.get("question_id")
        if not isinstance(question_id, str) or question_id in by_id:
            raise ValueError("invalid or duplicate question id")
        by_id[question_id] = answer
    if set(by_id) != {question["id"] for question in questions}:
        raise ValueError("unknown or missing question id")
    answers = []
    for question in questions:
        answer = by_id[question["id"]]
        result = {"question_id": question["id"]}
        if "text" in answer:
            text = answer["text"]
            if (
                "option_ids" in answer
                or not question["allow_free_text"]
                or not isinstance(text, str)
                or not text.strip()
            ):
                raise ValueError("invalid free text answer")
            result["text"] = text.strip()
        else:
            selected = answer.get("option_ids")
            if (
                not isinstance(selected, list)
                or not selected
                or not all(isinstance(value, str) for value in selected)
            ):
                raise ValueError("select at least one option")
            options = {option["id"]: option for option in question["options"]}
            if (
                len(set(selected)) != len(selected)
                or set(selected) - options.keys()
                or (not question["multiple"] and len(selected) != 1)
            ):
                raise ValueError("invalid option selection")
            result["options"] = [
                {"id": value, "label": options[value]["label"]} for value in selected
            ]
        answers.append(result)
    return answers
