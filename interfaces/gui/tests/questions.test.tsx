// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UserQuestion } from "@nosis/protocol";
import { QuestionForm } from "../src/chat/QuestionForm";

const request: UserQuestion = {
  type: "user_question", request_id: "job:1", job_id: "job", turn_id: "turn",
  question: { id: "clients", question: "Clients?", multiple: true, allow_free_text: true,
    options: [{ id: "a", label: "GUI", description: "Desktop application", recommended: true }, { id: "b", label: "TUI" }] }, progress: { current: 1, total: 3 },
};

describe("current question form", () => {
  let container: HTMLDivElement;
  let root: Root;
  const onSubmit = vi.fn();
  const onCancel = vi.fn();
  const render = async (value = request) => act(async () => root.render(
    <QuestionForm key={value.request_id} request={value} onSubmit={onSubmit} onCancel={onCancel} />,
  ));
  const click = async (selector: string) => act(async () => container.querySelector<HTMLElement>(selector)!.click());
  const type = async (text: string) => act(async () => {
    const input = container.querySelector<HTMLInputElement>("input:not([type])")!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, text);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  beforeEach(async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    onSubmit.mockClear();
    onCancel.mockClear();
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

  it("submits just the current question with selections and text", async () => {
    expect(container.querySelector<HTMLButtonElement>("button[type=submit]")!.disabled).toBe(true);
    expect(container.querySelectorAll("fieldset")).toHaveLength(1);
    expect(container.textContent).toContain("第 1/3 题");
    await click("input[type=checkbox]");
    await type("include IM");
    await act(async () => container.querySelectorAll<HTMLInputElement>("input[type=checkbox]")[1].click());
    await render({ ...request });
    expect(container.querySelector<HTMLInputElement>("input:not([type])")!.value).toBe("include IM");
    expect(onSubmit).not.toHaveBeenCalled();
    await click("button[type=submit]");
    expect(onSubmit).toHaveBeenCalledWith({ question_id: "clients", option_ids: ["a", "b"], text: "include IM" });
    await act(async () => Array.from(container.querySelectorAll("button")).find(button => button.textContent === "清除选择")!.click());
    await click("button[type=submit]");
    expect(onSubmit).toHaveBeenLastCalledWith({ question_id: "clients", option_ids: [], text: "include IM" });
  });

  it("shows the next request in the same job with a fresh draft", async () => {
    await click("input[type=checkbox]");
    await type("first answer");
    await click("button[type=submit]");
    await render({ ...request, request_id: "job:2", question: {
      id: "store", question: "Store?", multiple: false, allow_free_text: false,
      options: [{ id: "sqlite", label: "SQLite" }, { id: "redis", label: "Redis" }],
    }, progress: { current: 2, total: 3 } });
    expect(container.textContent).toContain("Store?");
    expect(container.textContent).toContain("第 2/3 题");
    expect(container.textContent).not.toContain("Clients?");
    expect(container.querySelector<HTMLButtonElement>("button[type=submit]")!.disabled).toBe(true);
    await click("input[type=radio]");
    await click("button[type=submit]");
    expect(onSubmit).toHaveBeenLastCalledWith({ question_id: "store", option_ids: ["sqlite"] });
  });

  it("cancels the current question without submitting an answer", async () => {
    await type("unfinished");
    const cancel = Array.from(container.querySelectorAll("button")).find(button => button.textContent === "取消本题")!;
    await act(async () => cancel.click());
    expect(onCancel).toHaveBeenCalledOnce();
    expect(onSubmit).not.toHaveBeenCalled();
  });
});
