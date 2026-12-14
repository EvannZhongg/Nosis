import { memo, useCallback, useMemo, useRef } from "react";
import { AssistantRuntimeProvider, ThreadPrimitive } from "@assistant-ui/react";
import type { ContextWindow } from "@nosis/protocol";
import type { ModelOption, Session, WorkspaceOption } from "./api";
import { Composer } from "./chat/Composer";
import { SessionIdContext, UserMessageEditContext } from "./chat/Messages";
import { Transcript } from "./chat/Transcript";
import { useSessionRuntime } from "./chat/useSessionRuntime";

export const Chat = memo(function Chat({
  session,
  selected,
  searchTarget,
  forkPreview,
  contextWindow,
  workspaceOptions = [],
  backgroundActive = false,
  providers,
  provider,
  onProviderChange,
  onBusyChange,
  onContextWindowChange,
  onSessionAvailable,
  onTitleChange,
  onTurnEnd,
  onWorkspaceChange,
  onEditMessage,
  initialPrompt,
  onInitialPromptConsumed,
}: {
  session: Session;
  selected: boolean;
  searchTarget?: { itemIndex: number; requestId: string };
  forkPreview?: { itemIndex: number; text: string };
  contextWindow: ContextWindow | null;
  workspaceOptions?: WorkspaceOption[];
  backgroundActive?: boolean;
  providers: ModelOption[];
  provider?: string;
  onProviderChange: (sessionId: string, provider: string) => void;
  onBusyChange: (sessionId: string, busy: boolean) => void;
  onContextWindowChange: (sessionId: string, window: ContextWindow | null) => void;
  onSessionAvailable: () => void;
  onTitleChange?: (sessionId: string, title: string) => void;
  onTurnEnd: (sessionId: string) => void;
  onWorkspaceChange?: (sessionId: string, workspace: string) => void;
  onEditMessage: (session: Session, anchorId: string, content: string) => Promise<void>;
  initialPrompt?: string;
  onInitialPromptConsumed: (sessionId: string) => void;
}) {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const sessionId = session.session_id;
  const callbacks = useMemo(() => ({
    onProviderChange: (value: string) => onProviderChange(sessionId, value),
    onBusyChange: (value: boolean) => onBusyChange(sessionId, value),
    onContextWindowChange: (value: ContextWindow | null) => onContextWindowChange(sessionId, value),
    onTurnEnd: () => onTurnEnd(sessionId),
    onWorkspaceChange: onWorkspaceChange && ((value: string) => onWorkspaceChange(sessionId, value)),
    onInitialPromptConsumed: () => onInitialPromptConsumed(sessionId),
  }), [sessionId, onProviderChange, onBusyChange, onContextWindowChange, onTurnEnd, onWorkspaceChange, onInitialPromptConsumed]);
  const editMessage = useCallback((anchorId: string, content: string) => onEditMessage(session, anchorId, content), [onEditMessage, session]);
  const runtime = useSessionRuntime({
    session,
    selected,
    forkPreview,
    contextWindow,
    workspaceOptions,
    backgroundActive,
    providers,
    provider,
    ...callbacks,
    onSessionAvailable,
    onTitleChange,
    initialPrompt,
  });
  const editContext = useMemo(() => ({
    anchors: new Map(
      (session.editable_user_messages ?? []).map((target) => [target.item_index, target.anchor_id]),
    ),
    disabled: runtime.sessionRunning,
    previewing: Boolean(forkPreview),
    submit: editMessage,
  }), [forkPreview, editMessage, runtime.sessionRunning, session.editable_user_messages]);
  const targetMessage = searchTarget && runtime.messages.find((message) => {
    const indexes = message.metadata?.custom?.itemIndexes;
    return Array.isArray(indexes) && indexes.includes(searchTarget.itemIndex);
  });

  return <SessionIdContext.Provider value={session.session_id}>
    <UserMessageEditContext.Provider value={editContext}>
      <AssistantRuntimeProvider runtime={runtime.assistantRuntime}>
        <ThreadPrimitive.Root className="thread">
          <Transcript previews={runtime.turnPreviews} viewportRef={viewportRef} active={selected || Boolean(forkPreview)} navigation={searchTarget && { requestId: searchTarget.requestId, messageId: targetMessage?.id }} />
          <Composer runtime={runtime} />
        </ThreadPrimitive.Root>
      </AssistantRuntimeProvider>
    </UserMessageEditContext.Provider>
  </SessionIdContext.Provider>;
});
