import { describe, expect, it } from "vitest";
import { composerConnectionGate, shouldBlockRunningAttachmentSubmit, shouldSubmitAttachmentOnly } from "../src/chat/composerState";
import { shouldShowPlan, updateBackgroundJobs } from "../src/chat/runtimeState";

describe("background job state", () => {
  it("updates a job in place and removes terminal jobs", () => {
    const submitted = updateBackgroundJobs({}, {
      job_id: "job-1",
      kind: "subagent",
      status: "submitted",
      details: { role: "researcher", task: "inspect the workspace" },
    });
    const running = updateBackgroundJobs(submitted, {
      job_id: "job-1",
      kind: "subagent",
      status: "running",
      details: { role: "researcher", task: "inspect the workspace" },
    });
    const completed = updateBackgroundJobs(running, {
      job_id: "job-1",
      kind: "subagent",
      status: "completed",
      details: { role: "researcher", task: "inspect the workspace" },
    });

    expect(Object.keys(submitted)).toEqual(["job-1"]);
    expect(Object.keys(running)).toEqual(["job-1"]);
    expect(running["job-1"]?.status).toBe("running");
    expect(running["job-1"]?.details).toEqual({ role: "researcher", task: "inspect the workspace" });
    expect(completed).toEqual({});
  });

  it("keeps concurrent jobs independent", () => {
    const first = updateBackgroundJobs({}, {
      job_id: "job-1",
      kind: "subagent",
      status: "running",
      details: { role: "researcher", task: "inspect" },
    });
    const both = updateBackgroundJobs(first, {
      job_id: "job-2",
      kind: "shell",
      status: "running",
      details: { command: "npm test" },
    });
    const secondOnly = updateBackgroundJobs(both, {
      job_id: "job-1",
      kind: "subagent",
      status: "failed",
      details: { role: "researcher", task: "inspect" },
    });

    expect(Object.keys(both)).toEqual(["job-1", "job-2"]);
    expect(Object.keys(secondOnly)).toEqual(["job-2"]);
    expect(secondOnly["job-2"]?.details).toEqual({ command: "npm test" });
  });
});

describe("running attachment submission", () => {
  it("blocks submission while a turn is running so the composer stays intact", () => {
    expect(shouldBlockRunningAttachmentSubmit(true, 1)).toBe(true);
  });

  it("allows steering without attachments", () => {
    expect(shouldBlockRunningAttachmentSubmit(true, 0)).toBe(false);
  });
});

describe("attachment-only submission", () => {
  it("submits when attachments are present and text is empty", () => {
    expect(shouldSubmitAttachmentOnly("", 1)).toBe(true);
    expect(shouldSubmitAttachmentOnly("   ", 2)).toBe(true);
  });

  it("leaves text messages and empty composers to the normal submit path", () => {
    expect(shouldSubmitAttachmentOnly("describe this", 1)).toBe(false);
    expect(shouldSubmitAttachmentOnly("", 0)).toBe(false);
  });
});

describe("composer connection state", () => {
  it("keeps the draft editable while the opening snapshot is pending", () => {
    expect(composerConnectionGate({
      attaching: true,
      configurationPending: false,
      attachmentReplaced: false,
      interactionActive: false,
      backgroundDisconnected: false,
      workspaceSelected: true,
    })).toEqual({ inputDisabled: false, sendDisabled: true });
  });

  it("disables input when another interaction owns it", () => {
    expect(composerConnectionGate({
      attaching: false,
      configurationPending: false,
      attachmentReplaced: false,
      interactionActive: true,
      backgroundDisconnected: false,
      workspaceSelected: true,
    })).toEqual({ inputDisabled: true, sendDisabled: true });
  });

  it("keeps the draft editable but waits for settings to apply before sending", () => {
    expect(composerConnectionGate({
      attaching: false,
      configurationPending: true,
      attachmentReplaced: false,
      interactionActive: false,
      backgroundDisconnected: false,
      workspaceSelected: true,
    })).toEqual({ inputDisabled: false, sendDisabled: true });
  });

  it("allows sending after the connection and settings are ready", () => {
    expect(composerConnectionGate({
      attaching: false,
      configurationPending: false,
      attachmentReplaced: false,
      interactionActive: false,
      backgroundDisconnected: false,
      workspaceSelected: true,
    })).toEqual({ inputDisabled: false, sendDisabled: false });
  });

  it("keeps the draft editable but blocks sending without a workspace", () => {
    expect(composerConnectionGate({
      attaching: false,
      configurationPending: false,
      attachmentReplaced: false,
      interactionActive: false,
      backgroundDisconnected: false,
      workspaceSelected: false,
    })).toEqual({ inputDisabled: false, sendDisabled: true });
  });
});

describe("plan visibility", () => {
  it("shows a plan while any step still needs attention", () => {
    expect(shouldShowPlan({
      plan_id: "plan-1",
      goal: "Ship",
      revision: 1,
      steps: [
        { id: "done", title: "Done", status: "completed" },
        { id: "next", title: "Next", status: "pending" },
      ],
    })).toBe(true);
  });

  it("removes a plan from the GUI once every step is completed", () => {
    expect(shouldShowPlan({
      plan_id: "plan-1",
      goal: "Ship",
      revision: 2,
      steps: [
        { id: "done", title: "Done", status: "completed" },
        { id: "next", title: "Next", status: "completed" },
      ],
    })).toBe(false);
  });

  it("removes a plan from the GUI once every step is completed or blocked", () => {
    expect(shouldShowPlan({
      plan_id: "plan-1",
      goal: "Ship",
      revision: 3,
      steps: [
        { id: "done", title: "Done", status: "completed" },
        { id: "blocked", title: "Blocked", status: "blocked" },
      ],
    })).toBe(false);
  });

  it("keeps a plan with a blocked step and remaining work visible", () => {
    expect(shouldShowPlan({
      plan_id: "plan-1",
      goal: "Ship",
      revision: 2,
      steps: [
        { id: "blocked", title: "Blocked", status: "blocked" },
        { id: "next", title: "Next", status: "pending" },
      ],
    })).toBe(true);
  });
});
