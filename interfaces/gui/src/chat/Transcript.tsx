import { type RefObject } from "react";
import { ThreadPrimitive } from "@assistant-ui/react";
import { ArrowDown, Terminal } from "lucide-react";
import { AssistantMessage, UserMessage } from "./Messages";
import { TurnNavigation } from "./TurnNavigation";
import { useTranscriptScroll } from "./useTranscriptScroll";

export function Transcript({ previews, viewportRef, active, navigation }: {
  previews: string[];
  viewportRef: RefObject<HTMLDivElement | null>;
  active: boolean;
  navigation?: { requestId: string; messageId?: string };
}) {
  const scroll = useTranscriptScroll(viewportRef, active, navigation);

  return <div className="thread-scroll-area">
    <ThreadPrimitive.Viewport ref={viewportRef} className="thread-viewport"
      autoScroll={false} scrollToBottomOnInitialize={false} scrollToBottomOnRunStart={false} scrollToBottomOnThreadSwitch={false}
      {...scroll.viewportHandlers}>
      <ThreadPrimitive.Empty>
        <div className="welcome"><div className="welcome-symbol"><Terminal size={26} /></div><div className="eyebrow">YOUR PERSONAL AGENT</div><h1>一起，把想法变成现实。</h1><p>聊聊你的项目，或者交给 Nosis 一个任务。</p></div>
      </ThreadPrimitive.Empty>
      <div className="messages"><ThreadPrimitive.Messages components={{ UserMessage, AssistantMessage }} /></div>
    </ThreadPrimitive.Viewport>
    {scroll.mode !== "following" && <button type="button" className="thread-return-bottom" aria-label="回到底部" title="回到底部" onClick={scroll.returnToBottom}><ArrowDown size={16} /></button>}
    <TurnNavigation previews={previews} viewportRef={viewportRef} active={active} onJump={scroll.jumpToMessage} />
  </div>;
}
