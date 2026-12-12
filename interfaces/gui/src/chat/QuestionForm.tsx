import { useState } from "react";
import { MessageCircleQuestion } from "lucide-react";
import type { UserQuestion, UserQuestionAnswer } from "@nosis/protocol";

export function QuestionForm({ request, onSubmit, onCancel }: {
  request: UserQuestion;
  onSubmit: (answer: UserQuestionAnswer) => void;
  onCancel: () => void;
}) {
  const question = request.question;
  const [selected, setSelected] = useState<string[]>([]);
  const [text, setText] = useState("");
  const ready = selected.length > 0 || Boolean(text.trim());
  const focusId = question.options.find((option) => option.recommended)?.id ?? question.options[0]?.id;
  return <form className="question-card" aria-label="需要你的选择" onSubmit={(event) => {
    event.preventDefault();
    if (ready) onSubmit({ question_id: question.id, option_ids: selected, ...(text.trim() ? { text: text.trim() } : {}) });
  }}>
    <fieldset className="question-fieldset">
      <legend className="question-title"><MessageCircleQuestion size={18} /><span className="question-progress" aria-label="问题进度">第 {request.progress.current}/{request.progress.total} 题</span>{question.question}{question.multiple && <small>（可多选）</small>}</legend>
      <div className="question-options">{question.options.map((option) => <label className="question-option" key={option.id}>
        <input type={question.multiple ? "checkbox" : "radio"} name={question.id}
          autoFocus={option.id === focusId} checked={selected.includes(option.id)}
          onChange={() => setSelected((current) => question.multiple
            ? current.includes(option.id) ? current.filter((id) => id !== option.id) : [...current, option.id]
            : [option.id])}
        />
        <span className="question-option-copy">
          <span className="question-option-heading"><span>{option.label}</span>{option.recommended && <span className="recommended-badge">推荐</span>}</span>
          {option.description && <span className="question-option-description">{option.description}</span>}
        </span>
      </label>)}</div>
      {selected.length > 0 && <button type="button" onClick={() => setSelected([])}>清除选择</button>}
      {question.allow_free_text && <div className="question-free-text"><input
        value={text} aria-label={`${question.question}：补充文字或自定义答案`} placeholder="补充文字或自定义答案…"
        onChange={(event) => setText(event.target.value)}
      /></div>}
    </fieldset>
    <button type="submit" disabled={!ready}>提交本题</button>
    <button type="button" onClick={onCancel}>取消本题</button>
  </form>;
}
