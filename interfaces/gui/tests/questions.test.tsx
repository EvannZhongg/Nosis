// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UserQuestion } from "@nosis/protocol";
import { QuestionForm } from "../src/chat/QuestionForm";

const request: UserQuestion = {
  type: "user_question", request_id: "job:1", turn_id: "turn",
  questions: [
    { id: "store", question: "Store?", multiple: false, allow_free_text: false,
      options: [{ id: "a", label: "SQLite", recommended: true }, { id: "b", label: "Redis" }] },
    { id: "clients", question: "Clients?", multiple: true, allow_free_text: true,
      options: [{ id: "a", label: "GUI" }, { id: "b", label: "TUI" }] },
  ],
};

describe("question batch form", () => {
  let container: HTMLDivElement;
  let root: Root;
  const onSubmit = vi.fn();
  const render = async (value = request) => act(async () => root.render(
    <QuestionForm key={value.request_id} request={value} onSubmit={onSubmit} />,
  ));
  const click = async (selector: string) => act(async () => container.querySelector<HTMLElement>(selector)!.click());

  beforeEach(async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    onSubmit.mockClear();
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    await render();
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it("requires all questions and submits single and multiple selections together", async () => {
    expect(container.querySelector<HTMLButtonElement>("button")!.disabled).toBe(true);
    expect(container.querySelector<HTMLInputElement>("input[type=radio]")!.checked).toBe(false);
    await click("input[type=radio]");
    expect(onSubmit).not.toHaveBeenCalled();
    expect(container.querySelector<HTMLButtonElement>("button")!.disabled).toBe(true);
    await click("input[type=checkbox]");
    await act(async () => container.querySelectorAll<HTMLInputElement>("input[type=checkbox]")[1].click());
    await click("button");
    expect(onSubmit).toHaveBeenCalledWith([
      { question_id: "store", option_ids: ["a"] },
      { question_id: "clients", option_ids: ["a", "b"] },
    ]);
  });

  it("preserves drafts for the same request and replaces selections with free text", async () => {
    await click("input[type=radio]");
    await click("input[type=checkbox]");
    await render({ ...request });
    expect(container.querySelector<HTMLInputElement>("input[type=checkbox]")!.checked).toBe(true);
    await act(async () => {
      const input = container.querySelector<HTMLInputElement>("input:not([type])")!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "IM");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(container.querySelector<HTMLInputElement>("input[type=checkbox]")!.checked).toBe(false);
    await click("button");
    expect(onSubmit).toHaveBeenLastCalledWith([
      { question_id: "store", option_ids: ["a"] }, { question_id: "clients", text: "IM" },
    ]);
    await render({ ...request, request_id: "job:2" });
    expect(container.querySelector<HTMLButtonElement>("button")!.disabled).toBe(true);
    expect(container.querySelector<HTMLInputElement>("input:not([type])")!.value).toBe("");
  });
});
