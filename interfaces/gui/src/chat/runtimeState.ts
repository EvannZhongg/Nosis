import type { ThreadMessageLike } from "@assistant-ui/react";
import type { ApprovalKind, BackgroundJob, PlanSnapshot } from "@nosis/protocol";

export type { BackgroundJob } from "@nosis/protocol/internal";

export type Approval = {
  requestId: string;
  command: string;
  kind?: ApprovalKind;
  server?: string;
  toolName?: string;
};

export type RuntimeIndicator = "plan" | "jobs";

export function updateBackgroundJobs(
  current: Record<string, BackgroundJob>,
  update: BackgroundJob,
): Record<string, BackgroundJob> {
  const next = { ...current };
  if (update.status === "submitted" || update.status === "running") {
    next[update.job_id] = update;
  } else {
    delete next[update.job_id];
  }
  return next;
}

export function shouldShowPlan(plan: PlanSnapshot | null): plan is PlanSnapshot {
  return plan !== null && plan.steps.some(
    (step) => step.status === "pending" || step.status === "in_progress",
  );
}

export function updateRuntimeIndicatorOrder(
  current: RuntimeIndicator[],
  planVisible: boolean,
  jobsVisible: boolean,
): RuntimeIndicator[] {
  const visible = new Set<RuntimeIndicator>([
    ...(planVisible ? ["plan" as const] : []),
    ...(jobsVisible ? ["jobs" as const] : []),
  ]);
  const next = current.filter((item) => visible.has(item));
  for (const item of ["plan", "jobs"] as const) {
    if (visible.has(item) && !next.includes(item)) next.push(item);
  }
  return next.length === current.length && next.every((item, index) => item === current[index])
    ? current
    : next;
}

export function userMessagePreview(message: Pick<ThreadMessageLike, "content">, maxLength = 48): string {
  const text = (typeof message.content === "string"
    ? message.content
    : message.content
      .filter((part) => part.type === "text")
      .map((part) => part.text)
      .join(" "))
    .replace(/\s+/g, " ")
    .trim();
  if (!text) return "附件消息";
  const characters = Array.from(text);
  return characters.length > maxLength
    ? `${characters.slice(0, maxLength).join("")}…`
    : text;
}

export function jobKindLabel(kind: string): string {
  if (kind === "subagent") return "子代理";
  if (kind === "shell") return "后台命令";
  if (kind === "ask_user") return "待回答问题";
  return kind;
}
