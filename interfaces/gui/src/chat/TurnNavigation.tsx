import { useEffect, useRef, useState, type RefObject } from "react";

export function TurnNavigation({ previews, viewportRef, active, onJump }: {
  previews: string[];
  viewportRef: RefObject<HTMLDivElement | null>;
  active: boolean;
  onJump: (message: HTMLElement, block: "start") => void;
}) {
  const [activeTurn, setActiveTurn] = useState(Math.max(0, previews.length - 1));
  const [preview, setPreview] = useState<{ index: number; top: number } | null>(null);
  const navigationRef = useRef<HTMLElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport || !active || previews.length === 0) return;

    let frame: number | null = null;
    const updateActiveTurn = () => {
      frame = null;
      const turns = Array.from(viewport.querySelectorAll<HTMLElement>(".user-turn"));
      if (turns.length === 0) return;
      if (viewport.scrollTop + viewport.clientHeight >= viewport.scrollHeight - 2) {
        setActiveTurn(turns.length - 1);
        return;
      }
      const marker = viewport.getBoundingClientRect().top + Math.min(viewport.clientHeight * 0.3, 180);
      let next = 0;
      turns.forEach((turn, index) => {
        if (turn.getBoundingClientRect().top <= marker) next = index;
      });
      setActiveTurn(next);
    };
    const scheduleUpdate = () => {
      if (frame === null) frame = requestAnimationFrame(updateActiveTurn);
    };

    updateActiveTurn();
    viewport.addEventListener("scroll", scheduleUpdate, { passive: true });
    window.addEventListener("resize", scheduleUpdate);
    return () => {
      viewport.removeEventListener("scroll", scheduleUpdate);
      window.removeEventListener("resize", scheduleUpdate);
      if (frame !== null) cancelAnimationFrame(frame);
    };
  }, [active, previews.length, viewportRef]);

  useEffect(() => {
    const list = listRef.current;
    if (!list || !active) return;
    const centerActiveTurn = () => {
      const mark = list.children[activeTurn] as HTMLElement | undefined;
      if (!mark) return;
      const target = mark.offsetTop - (list.clientHeight - mark.offsetHeight) / 2;
      list.scrollTop = Math.max(0, Math.min(target, list.scrollHeight - list.clientHeight));
    };
    centerActiveTurn();
    const observer = new ResizeObserver(centerActiveTurn);
    observer.observe(list);
    return () => observer.disconnect();
  }, [active, activeTurn, previews.length]);

  if (previews.length === 0) return null;
  const jumpToTurn = (index: number) => {
    const turn = viewportRef.current?.querySelectorAll<HTMLElement>(".user-turn")[index];
    if (!turn) return;
    setActiveTurn(index);
    onJump(turn, "start");
  };
  const showPreview = (index: number, mark: HTMLElement) => {
    const navigation = navigationRef.current;
    if (!navigation) return;
    const navigationRect = navigation.getBoundingClientRect();
    const markRect = mark.getBoundingClientRect();
    setPreview({ index, top: markRect.top - navigationRect.top + markRect.height / 2 });
  };

  return <nav ref={navigationRef} className="turn-navigation" aria-label="对话轮次导航" onMouseLeave={() => setPreview(null)}>
    <div ref={listRef} className="turn-navigation-list" onScroll={() => setPreview(null)}>
      {previews.map((text, index) => <button
        type="button"
        className={`turn-navigation-mark ${index === activeTurn ? "active" : ""}`}
        aria-label={`跳转到第 ${index + 1} 轮对话：${text}`}
        aria-current={index === activeTurn ? "true" : undefined}
        key={index}
        onClick={() => jumpToTurn(index)}
        onMouseEnter={(event) => showPreview(index, event.currentTarget)}
        onFocus={(event) => showPreview(index, event.currentTarget)}
        onBlur={() => setPreview(null)}
      />)}
    </div>
    {preview && <div className="turn-navigation-preview" style={{ top: `clamp(18px, ${preview.top}px, calc(100% - 18px))` }} role="tooltip">
      <span>第 {preview.index + 1} 轮</span>{previews[preview.index]}
    </div>}
  </nav>;
}
