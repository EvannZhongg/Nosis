import { useState } from "react";
import { MessageCircleQuestion } from "lucide-react";
import type { UserQuestion, UserQuestionAnswer } from "@nosis/protocol";

export function QuestionForm({ request, onSubmit }: {
  request: UserQuestion;
  onSubmit: (answers: UserQuestionAnswer[]) => void;
}) {
  const [answers, setAnswers] = useState<Map<string, UserQuestionAnswer>>(() => new Map());
  const ready = request.questions.every((question) => {
    const answer = answers.get(question.id);
    return answer && (answer.text !== undefined ? Boolean(answer.text.trim()) : answer.option_ids.length > 0);
  });
  return <form className="question-card" aria-label="需要你的选择" onSubmit={(event) => {
    event.preventDefault();
    if (ready) onSubmit(request.questions.map((question) => answers.get(question.id)!));
  }}>
    {request.questions.map((question, index) => {
      const answer = answers.get(question.id);
      const selected = answer?.option_ids ?? [];
      const focusId = question.options.find((option) => option.recommended)?.id ?? question.options[0]?.id;
      return <fieldset key={question.id} className="question-fieldset">
        <legend className="question-title"><MessageCircleQuestion size={18} />{question.question}{question.multiple && <small>（可多选）</small>}</legend>
        <div className="question-options">{question.options.map((option) => <label className="question-option" key={option.id}>
          <span className="question-option-heading"><input
            type={question.multiple ? "checkbox" : "radio"} name={question.id}
            autoFocus={index === 0 && option.id === focusId} checked={selected.includes(option.id)}
            onChange={() => setAnswers((current) => new Map(current).set(question.id, {
              question_id: question.id,
              option_ids: question.multiple
                ? selected.includes(option.id) ? selected.filter((id) => id !== option.id) : [...selected, option.id]
                : [option.id],
            }))}
          /><span>{option.label}</span>{option.recommended && <span className="recommended-badge">推荐</span>}</span>
          {option.description && <span className="question-option-description">{option.description}</span>}
        </label>)}</div>
        {question.allow_free_text && <div className="question-free-text"><input
          value={answer?.text ?? ""} aria-label={`${question.question}：其他答案`} placeholder="输入其他答案…"
          onChange={(event) => setAnswers((current) => new Map(current).set(question.id, { question_id: question.id, text: event.target.value }))}
        /></div>}
      </fieldset>;
    })}
    <button type="submit" disabled={!ready}>提交回答</button>
  </form>;
}
