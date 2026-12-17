import { useCallback, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject, type WheelEvent } from "react";

type ScrollState =
  | { mode: "following" | "reading" }
  | { mode: "jumping"; top: number | null; destination: "message" | "bottom" };

const atBottom = (viewport: HTMLElement) => viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop <= 2;

export function useTranscriptScroll(
  viewportRef: RefObject<HTMLDivElement | null>,
  active: boolean,
  navigation?: { requestId: string; messageId?: string },
) {
  const [state, setState] = useState<ScrollState>(() => navigation
    ? { mode: "jumping", top: null, destination: "message" }
    : { mode: "following" });
  // Scroll/resize callbacks must see transitions before React commits a render.
  const current = useRef(state);
  const lastTop = useRef(0);
  const transition = useCallback((next: ScrollState) => {
    current.current = next;
    setState(next);
  }, []);

  const follow = useCallback(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    viewport.scrollTo({ top: viewport.scrollHeight, behavior: "instant" });
    lastTop.current = viewport.scrollTop;
  }, [viewportRef]);

  const finishJump = useCallback(() => {
    const viewport = viewportRef.current;
    const pending = current.current;
    if (!viewport || pending.mode !== "jumping" || pending.top === null) return;
    if (pending.destination === "bottom" || atBottom(viewport)) {
      transition({ mode: "following" });
      follow();
    } else {
      transition({ mode: "reading" });
    }
  }, [follow, transition, viewportRef]);

  const jump = useCallback((top: number, destination: "message" | "bottom") => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    top = Math.max(0, Math.min(top, viewport.scrollHeight - viewport.clientHeight));
    transition({ mode: "jumping", top, destination });
    const behavior = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth";
    viewport.scrollTo({ top, behavior });
    // A no-op jump (or reduced motion) need not produce a scrollend event.
    if (Math.abs(viewport.scrollTop - top) <= 2) finishJump();
  }, [finishJump, transition, viewportRef]);

  const jumpToMessage = useCallback((message: HTMLElement, block: "start" | "center") => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const offset = block === "center" ? (viewport.clientHeight - message.offsetHeight) / 2 : 0;
    jump(viewport.scrollTop + message.getBoundingClientRect().top - viewport.getBoundingClientRect().top - offset, "message");
  }, [jump, viewportRef]);

  const requestId = navigation?.requestId;
  const messageId = navigation?.messageId;
  const lastRequest = useRef(requestId);
  useLayoutEffect(() => {
    if (lastRequest.current === requestId) return;
    lastRequest.current = requestId;
    if (requestId) transition({ mode: "jumping", top: null, destination: "message" });
    else if (current.current.mode === "jumping" && current.current.top === null) transition({ mode: "reading" });
  }, [requestId, transition]);

  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (!active || !viewport || !requestId || !messageId) return;
    let frame: number | null = null;
    const navigate = () => {
      const pending = current.current;
      if (pending.mode !== "jumping" || pending.top !== null) return;
      const message = Array.from(viewport.querySelectorAll<HTMLElement>("[data-message-id]"))
        .find((element) => element.dataset.messageId === messageId);
      if (!message || frame !== null) return;
      frame = requestAnimationFrame(() => {
        observer.disconnect();
        if (current.current.mode !== "jumping" || current.current.top !== null) return;
        jumpToMessage(message, "center");
        message.classList.remove("search-message-highlight");
        void message.offsetWidth;
        message.classList.add("search-message-highlight");
      });
    };
    // External-store messages may commit after the parent render.
    const observer = new MutationObserver(navigate);
    observer.observe(viewport, { childList: true, subtree: true });
    navigate();
    return () => { observer.disconnect(); if (frame !== null) cancelAnimationFrame(frame); };
  }, [active, messageId, requestId, jumpToMessage, viewportRef]);

  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (!active || !viewport) return;
    const update = () => { if (current.current.mode === "following") follow(); };
    // A hidden session may miss the end of its smooth scroll.
    if (current.current.mode === "jumping" && current.current.top !== null) finishJump();
    update();
    const resize = new ResizeObserver(update);
    resize.observe(viewport);
    resize.observe(viewport.querySelector(".messages")!);
    const mutations = new MutationObserver(update);
    mutations.observe(viewport, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["open"] });
    return () => { resize.disconnect(); mutations.disconnect(); };
  }, [active, finishJump, follow, viewportRef]);

  const interrupt = () => {
    const viewport = viewportRef.current;
    if (!viewport || !active) return;
    const jumping = current.current.mode === "jumping";
    transition({ mode: "reading" });
    if (jumping) viewport.scrollTo({ top: viewport.scrollTop, behavior: "instant" });
    lastTop.current = viewport.scrollTop;
  };
  const onScroll = () => {
    const viewport = viewportRef.current;
    if (!active || !viewport) return;
    if (current.current.mode !== "jumping") {
      if (atBottom(viewport)) {
        if (current.current.mode !== "following") transition({ mode: "following" });
      } else if (viewport.scrollTop < lastTop.current) {
        transition({ mode: "reading" });
      }
    }
    lastTop.current = viewport.scrollTop;
  };

  return {
    mode: state.mode,
    jumpToMessage,
    returnToBottom: () => jump(viewportRef.current?.scrollHeight ?? 0, "bottom"),
    viewportHandlers: {
      onScroll,
      onScrollEnd: () => { if (active) finishJump(); },
      onWheel: (event: WheelEvent) => {
        if (event.deltaY < 0 || current.current.mode === "jumping") interrupt();
      },
      onPointerDown: () => { if (current.current.mode === "jumping") interrupt(); },
      onKeyDown: (event: KeyboardEvent) => {
        if ((event.target as HTMLElement).closest("input, textarea, [contenteditable=true]")) return;
        const keys = current.current.mode === "jumping"
          ? ["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "]
          : ["ArrowUp", "PageUp", "Home"];
        if (keys.includes(event.key)) interrupt();
      },
    },
  };
}
