// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { AssistantRuntimeProvider, ThreadPrimitive, useExternalStoreRuntime } from "@assistant-ui/react";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Incoming, UserAttachment } from "@nosis/protocol/internal";
import { AssistantMessage } from "../src/chat/Messages/AssistantMessage";
import { UserMessage } from "../src/chat/Messages/UserMessage";
import { applyMessage, toMessages, type TranscriptItem } from "../src/transcript";

function TestMessages({ items, running = false }: { items: TranscriptItem[]; running?: boolean }) {
  const runtime = useExternalStoreRuntime({
    messages: toMessages(items, "image-session"),
    convertMessage: (message) => message,
    isRunning: running,
    onNew: async () => {},
  });
  return <AssistantRuntimeProvider runtime={runtime}><ThreadPrimitive.Root>
    <ThreadPrimitive.Messages components={{ AssistantMessage, UserMessage }} />
  </ThreadPrimitive.Root></AssistantRuntimeProvider>;
}

const png: UserAttachment = {
  type: "image", path: ".nosis/attachments/snapshot.png", filename: "图片 原稿.png",
  mime_type: "image/png", size_bytes: 68,
};

function deliveryItems(attachments: UserAttachment[] = [png]): TranscriptItem[] {
  return [
    { role: "user", content: "生成图片" },
    { role: "assistant", content: null, tool_calls: [{ id: "delivery", name: "present_file", arguments: { path: "original.png" } }] },
    { role: "tool", tool_call_id: "delivery", content: '{"ok":true}' },
    { role: "user", origin: "tool_delivery", content: attachments },
  ];
}

describe("workspace images through the assistant-ui runtime", () => {
  let container: HTMLDivElement;
  let root: Root;
  const fetchMock = vi.fn();

  // jsdom does not implement the native dialog lifecycle.
  beforeAll(() => {
    Object.defineProperties(HTMLDialogElement.prototype, {
      showModal: { configurable: true, value: function (this: HTMLDialogElement) { this.open = true; } },
      close: { configurable: true, value: function (this: HTMLDialogElement) {
        this.open = false;
        this.dispatchEvent(new Event("close"));
      } },
    });
  });

  afterAll(() => {
    Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
    Reflect.deleteProperty(HTMLDialogElement.prototype, "close");
  });

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    fetchMock.mockReset().mockImplementation(async () => ({
      ok: true, json: async () => ({ url: `/api/images/signed-${fetchMock.mock.calls.length}` }),
    }));
    vi.stubGlobal("fetch", fetchMock);
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function render(items: TranscriptItem[], running = false) {
    await act(async () => root.render(<TestMessages items={items} running={running} />));
  }

  it.each([
    ["png", "image/png"], ["jpg", "image/jpeg"], ["gif", "image/gif"], ["webp", "image/webp"],
  ])("shows a %s delivery only after turn completion and restores it as a thumbnail", async (extension, mime_type) => {
    const attachment: UserAttachment = { ...png, path: `.nosis/attachments/snapshot.${extension}`, mime_type };
    let items = deliveryItems().slice(0, -1);
    await render(items, true);
    const event: Incoming = { type: "tool_media", turn_id: "turn", present_to_user: true, attachments: [attachment] };
    items = applyMessage(items, event).items;
    await render(items, true);
    expect(container.querySelector(".turn-deliveries")).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();

    items = applyMessage(items, { type: "turn_completed", turn_id: "turn", usage: null }).items;
    await render(items);
    expect(container.querySelector<HTMLImageElement>(".assistant-message .message-image")?.getAttribute("src"))
      .toBe("/api/images/signed-1");
    expect(container.querySelector(".turn-deliveries .message-image-preview")).not.toBeNull();
    expect(container.querySelector(".turn-process .message-image")).toBeNull();
    expect(fetchMock).toHaveBeenCalledWith("/api/image-url", expect.objectContaining({
      body: JSON.stringify({ path: attachment.path, session_id: "image-session" }),
    }));

    await act(async () => root.unmount());
    root = createRoot(container);
    await render(items);
    expect(container.querySelector<HTMLImageElement>(".assistant-message .message-image")?.getAttribute("src"))
      .toBe("/api/images/signed-2");
    expect(container.querySelector(".message-image-download")).not.toBeNull();
  });

  it("never loads read_image or screenshot observations, including missing files", async () => {
    const observations: TranscriptItem = { role: "user", origin: "tool_media", content: [
      { ...png, path: "tools/deleted-crop.png" },
      { ...png, path: ".nosis/attachments/mcp-screenshot.png" },
    ] };
    const items = deliveryItems().slice(0, -1);
    items[1] = { role: "assistant", content: null, tool_calls: [{ id: "observe", name: "read_image", arguments: { path: "tools/deleted-crop.png" } }] };
    items.push(observations, { role: "assistant", content: "最终回答" });
    await render(items, true);
    await render(items);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(container.querySelector(".message-image-attachment")).toBeNull();
    expect(container.textContent).not.toContain("图片无法加载");
    expect(container.textContent).toContain("read_image");
  });

  it("places multiple delivered thumbnails and files together after the final answer", async () => {
    const items = deliveryItems([png, { ...png, path: ".nosis/attachments/second.png", filename: "second.png" }]);
    items.push({ role: "assistant", content: "最终回答" });
    await render(items);
    const gallery = container.querySelector(".turn-deliveries")!;
    expect(gallery.querySelectorAll(".message-image-attachment")).toHaveLength(2);
    expect(container.querySelectorAll(".turn-deliveries")).toHaveLength(1);
    const answer = Array.from(container.querySelectorAll("p")).find((p) => p.textContent === "最终回答")!;
    expect(answer.compareDocumentPosition(gallery) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(gallery.querySelectorAll("button.message-image-preview")).toHaveLength(2);
  });

  it("opens a full image and closes with the close button, Escape or blank area", async () => {
    await render(deliveryItems());
    const preview = container.querySelector<HTMLButtonElement>(".message-image-preview")!;
    await act(async () => preview.click());
    const dialog = container.querySelector<HTMLDialogElement>(".image-preview-dialog")!;
    expect(dialog.open).toBe(true);
    expect(dialog.getAttribute("aria-label")).toBe(`图片预览：${png.filename}`);
    expect(dialog.querySelector<HTMLImageElement>(".message-image")?.getAttribute("src")).toBe("/api/images/signed-2");
    await act(async () => dialog.querySelector<HTMLButtonElement>('button[aria-label="关闭图片预览"]')!.click());
    expect(container.querySelector(".image-preview-dialog")).toBeNull();
    await act(async () => preview.click());
    await act(async () => container.querySelector(".image-preview-dialog")!.dispatchEvent(new Event("cancel")));
    expect(container.querySelector(".image-preview-dialog")).toBeNull();
    await act(async () => preview.click());
    const reopened = container.querySelector<HTMLDialogElement>(".image-preview-dialog")!;
    await act(async () => reopened.querySelector<HTMLImageElement>(".message-image")!.click());
    expect(reopened.open).toBe(true);
    await act(async () => reopened.click());
    expect(container.querySelector(".image-preview-dialog")).toBeNull();
  });

  it.each(["turn_cancelled", "turn_failed"] as const)("reveals already delivered files when a turn ends with %s", async (type) => {
    let items = deliveryItems();
    await render(items, true);
    expect(fetchMock).not.toHaveBeenCalled();
    const event: Incoming = type === "turn_failed"
      ? { type, turn_id: "turn", error: { type: "ProviderError", message: "failed", details: {} } }
      : { type, turn_id: "turn" };
    items = applyMessage(items, event).items;
    await render(items);
    expect(container.querySelector(".turn-deliveries .message-image")).not.toBeNull();
  });

  it("keeps earlier deliveries visible while the next turn is running", async () => {
    await render([...deliveryItems(), { role: "user", content: "继续" }, { role: "assistant", content: "处理中" }], true);
    expect(container.querySelectorAll(".turn-deliveries .message-image")).toHaveLength(1);
  });

  it("renders user uploads through the same workspace image part", async () => {
    await render([{ role: "user", content: [png] }]);
    const image = container.querySelector<HTMLImageElement>(".user-message .message-image");
    expect(image?.getAttribute("src")).toBe("/api/images/signed-1");
    expect(image?.alt).toBe(png.filename);
    expect(container.querySelector(".message-image-download")).not.toBeNull();
  });

  it("downloads with a fresh signed URL and the original filename", async () => {
    await render(deliveryItems());
    const downloads: { href: string; filename: string }[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      expect(this.isConnected).toBe(true);
      downloads.push({ href: this.getAttribute("href")!, filename: this.download });
    });
    await act(async () => container.querySelector<HTMLButtonElement>(".message-image-download")!.click());
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ path: png.path, session_id: "image-session" });
    expect(downloads).toEqual([{ href: "/api/images/signed-2", filename: png.filename }]);
    expect(document.querySelector('a[download]')).toBeNull();
  });

  it("shows a download error without removing the displayed image", async () => {
    await render(deliveryItems());
    fetchMock.mockResolvedValueOnce({ ok: false, json: async () => ({ detail: "图片不存在。" }) });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    await act(async () => container.querySelector<HTMLButtonElement>(".message-image-download")!.click());
    expect(container.querySelector('[role="alert"]')?.textContent).toBe("图片下载失败");
    expect(container.querySelector<HTMLImageElement>(".message-image")?.getAttribute("src")).toBe("/api/images/signed-1");
    expect(container.querySelector<HTMLButtonElement>(".message-image-download")!.disabled).toBe(false);
    expect(click).not.toHaveBeenCalled();
  });

  it("keeps the image loading error visible and leaves download available", async () => {
    fetchMock.mockResolvedValueOnce({ ok: false, json: async () => ({ detail: "图片不存在。" }) });
    await render(deliveryItems());
    expect(container.textContent).toContain("图片无法加载");
    expect(container.querySelector<HTMLButtonElement>(".message-image-download")!.disabled).toBe(false);
  });

  it("preserves ordinary file downloads beside images", async () => {
    await render(deliveryItems([png, {
      type: "file", path: ".nosis/attachments/report.pdf", filename: "report.pdf",
      mime_type: "application/pdf", size_bytes: 32,
    }]));
    const file = container.querySelector<HTMLAnchorElement>(".message-file")!;
    expect(file.getAttribute("href")).toBe("/api/attachments/report.pdf?session_id=image-session&download_name=report.pdf");
    expect(file.download).toBe("report.pdf");
    expect(container.querySelector(".message-image")).not.toBeNull();
  });

  it.each([
    ["report.pdf", "application/pdf"],
    ["report.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
    ["report.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"],
    ["archive.zip", "application/zip"],
    ["audio.mp3", "audio/mpeg"],
  ])("defers a %s delivery to the file cards at the end of the reply", async (filename, mime_type) => {
    const items = deliveryItems([{ type: "file", path: `.nosis/attachments/${filename}`, filename, mime_type, size_bytes: 32 }]);
    items.push({ role: "assistant", content: "最终回答" });
    await render(items, true);
    expect(container.querySelector(".message-file")).toBeNull();
    await render(items);
    const file = container.querySelector<HTMLAnchorElement>(".turn-deliveries .message-file")!;
    expect(file.download).toBe(filename);
    const answer = Array.from(container.querySelectorAll("p")).find((p) => p.textContent === "最终回答")!;
    expect(answer.compareDocumentPosition(file) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
