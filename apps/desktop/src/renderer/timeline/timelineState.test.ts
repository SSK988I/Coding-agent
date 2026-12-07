import { describe, expect, it } from "vitest";
import type { AgentMessage, RuntimeEvent } from "../../shared/types";
import type { TurnChangesSummary } from "../../shared/workbench";
import {
  createTimelineState,
  createTimelineStateFromMessages,
  reduceRuntimeEventBatch,
  readAgentMessageContent,
  selectTimelineItems,
  type TimelineCompactionItem,
  type TimelineMessageItem,
  type TimelineToolItem,
} from "./timelineState";

describe("per-turn change records", () => {
  const change: TurnChangesSummary = { runId: "run-1", entryId: "entry-1", timestamp: 100,
    afterMessageIndex: 1, additions: 1, deletions: 1, truncated: false,
    files: [{ path: "main.ts", status: "M", additions: 1, deletions: 1, binary: false }] };

  it("restores each card after its exact message index even when timestamps match", () => {
    const messages: AgentMessage[] = ["user", "assistant", "user", "assistant"].map((role) => ({ role, content: role, timestamp: 1 }));
    const state = createTimelineStateFromMessages(messages, "session-1", [change,
      { ...change, runId: "run-2", entryId: "entry-2", afterMessageIndex: 3 },
      { ...change, runId: "compacted", afterMessageIndex: 99 }]);
    expect(selectTimelineItems(state).map((item) => item.kind)).toEqual(["message", "message", "changes", "message", "message", "changes"]);
    expect(selectTimelineItems(state).filter((item) => item.kind === "changes").map((item) => item.runId)).toEqual(["run-1", "run-2"]);
  });

  it.each(["error", "aborted"])("restores saved changes after a hidden %s message", (stopReason) => {
    const messages: AgentMessage[] = [
      { role: "user", content: "write code.py", timestamp: 1 },
      { role: "assistant", content: [{ type: "toolCall", id: "write-1", name: "write", arguments: { path: "code.py" } }], timestamp: 2 },
      { role: "toolResult", tool_call_id: "write-1", tool_name: "write", content: "written", timestamp: 3 },
      { role: "assistant", content: [], stop_reason: stopReason, timestamp: 4 },
      { role: "user", content: "next task", timestamp: 5 },
      { role: "assistant", content: "next reply", timestamp: 6 },
    ];
    const items = selectTimelineItems(createTimelineStateFromMessages(messages, "session-1", [
      { ...change, afterMessageIndex: 3 },
      { ...change, runId: "run-2", entryId: "entry-2", afterMessageIndex: 5 },
    ]));
    expect(items.map((item) => item.kind)).toEqual(["message", "tool", "changes", "message", "message", "changes"]);
    expect(items[2]).toMatchObject({ runId: "run-1", change: { afterMessageIndex: 3 } });
    expect(items[3]).toMatchObject({ text: "next task" });
    expect(items.filter((item) => item.kind === "message").map((item) => item.text))
      .toEqual(["write code.py", "next task", "next reply"]);
  });

  it("rejects invalid persisted change anchors without losing valid hidden anchors", () => {
    const messages: AgentMessage[] = [{ role: "assistant", content: [], stop_reason: "error" }];
    const invalid = [-1, .5, Number.NaN, Number.POSITIVE_INFINITY, messages.length]
      .map((afterMessageIndex, index) => ({ ...change, runId: `invalid-${index}`, afterMessageIndex }));
    const items = selectTimelineItems(createTimelineStateFromMessages(messages, "session-1", [
      ...invalid, { ...change, afterMessageIndex: 0 },
    ]));
    expect(items).toHaveLength(1);
    expect(items[0]).toMatchObject({ kind: "changes", runId: "run-1" });
  });

  it("adds a changed turn once and rejects an empty or mismatched run notification", () => {
    const valid = runtimeEvent(2, "workbench.turnChanged", { change });
    const result = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { text: "edit" }), valid, valid,
      runtimeEvent(3, "workbench.turnChanged", { change: { ...change, runId: "another-run" } }),
      runtimeEvent(4, "workbench.turnChanged", { change: { ...change, files: [] } }),
      runtimeEvent(5, "run.completed"),
    ]);
    expect(selectTimelineItems(result).map((item) => item.kind)).toEqual(["message", "changes"]);
    expect(result.running).toBe(false);
  });
});

describe("file attachment timeline", () => {
  const file = { name: "notes.txt", mime_type: "text/plain", size: 5, path: "G:/managed/notes.txt" };
  it("projects file-only admission once and restores the same file card from history", () => {
    const started = runtimeEvent(1, "run.started", { text: "", files: [file] });
    const state = reduceRuntimeEventBatch(createTimelineState(), [started, started]);
    const items = selectTimelineItems(state) as TimelineMessageItem[];
    expect(items).toHaveLength(1);
    expect(items[0].files).toEqual([file]);
    const restored = selectTimelineItems(createTimelineStateFromMessages([{ role: "user", content: [], attachments: [file] }], "session-1"));
    expect((restored[0] as TimelineMessageItem).files).toEqual([file]);
  });

  it("hides only generated context matching the recorded attachment and retains ordinary user text", () => {
    const block = `<attached_file>\n${JSON.stringify(file)}\nhello\n</attached_file>`;
    const user = { role: "user", content: [{ type: "text", text: block }] };
    expect(readAgentMessageContent(user).text).toBe(block);
    expect(readAgentMessageContent({ ...user, attachments: [file] }).text).toBe("");
    expect(readAgentMessageContent({ ...user, attachments: [{ ...file, path: "G:/another-file.txt" }] }).text).toBe(block);
    expect(readAgentMessageContent({ role: "user", content: "user body", attachments: [file] })).toMatchObject({ text: "user body", files: [file] });
  });
});

function runtimeEvent(
  seq: number,
  type: string,
  payload: Record<string, unknown> = {},
  runId: string | null = "run-1",
): RuntimeEvent {
  return {
    v: 1,
    type: "event",
    seq,
    timestamp: 1_000 + seq,
    sessionId: "session-1",
    runId,
    event: { type, payload },
  };
}

const assistant = (
  content: AgentMessage["content"],
  extra: Partial<AgentMessage> = {},
): AgentMessage => ({ role: "assistant", content, ...extra });

describe("timeline state", () => {
  it("projects ids in order, skips missing entities and preserves duplicate identities without mutation", () => {
    const initial = createTimelineStateFromMessages([
      { role: "user", content: "first", timestamp: 1 },
      { role: "user", content: "second", timestamp: 2 },
    ]);
    const first = initial.entities[initial.orderedIds[0]];
    const second = initial.entities[initial.orderedIds[1]];
    const ids = Object.freeze([second.id, "missing", first.id, second.id]);
    const entities = Object.freeze({ ...initial.entities });
    const state = Object.freeze({ ...initial, orderedIds: ids, entities });
    const projected = selectTimelineItems(state);

    expect(projected).toEqual([second, first, second]);
    expect(projected[0]).toBe(second);
    expect(projected[1]).toBe(first);
    expect(projected[2]).toBe(second);
    expect(state.orderedIds).toBe(ids);
    expect(state.orderedIds).toEqual([second.id, "missing", first.id, second.id]);
    expect(state.entities).toBe(entities);
    expect(state.entities).toEqual(initial.entities);
  });

  it("restores image-only content and accepts the same structured content from run.started", () => {
    const image = { data: "aGVsbG8=", mime_type: "image/png" };
    const restored = selectTimelineItems(createTimelineStateFromMessages([
      { role: "user", content: [{ type: "image", ...image }], timestamp: 1 },
    ]));
    expect(restored[0]).toMatchObject({ role: "user", text: "", images: [image] });
    const event = runtimeEvent(1, "run.started", { text: "", images: [image] });
    const live = selectTimelineItems(reduceRuntimeEventBatch(createTimelineState(), [event, event]));
    expect(live).toHaveLength(1);
    expect(live[0]).toMatchObject({ role: "user", text: "", images: [image] });
  });

  it("does not show execution until Core admits the tool", () => {
    let state = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "tool_execution_start", { tool_call_id: "t", tool_name: "bash", status: "pending" }),
    ]);
    expect(selectTimelineItems(state)[0]).toMatchObject({ status: "pending" });
    state = reduceRuntimeEventBatch(state, [
      runtimeEvent(2, "approval.requested", { approvalId: "a", toolCallId: "t", toolName: "bash", args: {} }),
    ]);
    expect(selectTimelineItems(state)[0]).toMatchObject({ status: "approval" });
    state = reduceRuntimeEventBatch(state, [
      runtimeEvent(3, "tool_execution_running", { tool_call_id: "t" }),
    ]);
    expect(selectTimelineItems(state)[0]).toMatchObject({ status: "running", approval: undefined });
  });

  it.each(["failed", "cancelled", "timed_out", "blocked", "completed"])(
    "preserves the %s outcome live and after JSONL rehydration", (status) => {
      const expected = status === "failed" ? "error" : status === "completed" ? "done" : status;
      const message: AgentMessage = { role: "toolResult", tool_call_id: "t", tool_name: "bash",
        content: [{ type: "text", text: "result" }], status, is_error: status !== "completed" };
      const live = reduceRuntimeEventBatch(createTimelineState(), [
        runtimeEvent(1, "tool_execution_start", { tool_call_id: "t", tool_name: "bash", status: "pending" }),
        runtimeEvent(2, "tool_execution_running", { tool_call_id: "t" }),
        runtimeEvent(3, "tool_execution_end", { tool_call_id: "t", result: message, status, is_error: message.is_error }),
        runtimeEvent(4, "tool_execution_update", { tool_call_id: "t", partial_result: "late output" }),
      ]);
      expect(selectTimelineItems(live)[0]).toMatchObject({ status: expected, result: message });
      const restored = createTimelineStateFromMessages([
        assistant([{ type: "toolCall", id: "t", name: "bash", arguments: { command: "exit 7" } }]), message,
      ]);
      expect(selectTimelineItems(restored)[0]).toMatchObject({ status: expected, args: { command: "exit 7" } });
    },
  );

  it("does not invent a terminal result for an interrupted persisted call", () => {
    const restored = createTimelineStateFromMessages([
      assistant([{ type: "toolCall", id: "t", name: "write", arguments: {} }]),
    ]);
    expect(selectTimelineItems(restored)[0]).toMatchObject({ status: "uncertain" });
  });

  it("hydrates messages and compactions into one normalized ordered store", () => {
    const state = createTimelineStateFromMessages([
      { role: "user", content: "hello", timestamp: 10 },
      { role: "user", content: "/model", timestamp: 11 },
      assistant([
        { type: "thinking", thinking: "reason" },
        { type: "text", text: "answer" },
      ], { timestamp: 12, stop_reason: "end_turn" }),
      {
        role: "compactionSummary",
        content: "",
        summary: "older context",
        tokens_before: 4_200,
        timestamp: 13,
      },
    ], "session-1");

    expect(Object.keys(state.entities)).toHaveLength(3);
    expect(selectTimelineItems(state).map((item) => item.kind)).toEqual([
      "message",
      "message",
      "compaction",
    ]);
    expect(selectTimelineItems(state)[1]).toMatchObject({
      role: "assistant",
      text: "answer",
      thinking: "reason",
      status: "end_turn",
    });
    expect(selectTimelineItems(state)[2]).toMatchObject({
      kind: "compaction",
      summary: "older context",
      tokensBefore: 4_200,
    });
  });

  it("coalesces every text and thinking delta for a message into one batch revision", () => {
    const started = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "message_start", { message: assistant("") }),
    ]);
    const messageId = started.orderedIds[0];
    const startItem = started.entities[messageId] as TimelineMessageItem;

    const reduced = reduceRuntimeEventBatch(started, [
      runtimeEvent(2, "message_update", { kind: "text_delta", delta: "hel" }),
      runtimeEvent(3, "message_update", { kind: "thinking_delta", delta: "why " }),
      runtimeEvent(4, "message_update", { kind: "text_delta", delta: "lo" }),
      runtimeEvent(5, "message_update", { kind: "thinking_delta", delta: "now" }),
    ]);
    const item = reduced.entities[messageId] as TimelineMessageItem;

    expect(item.text).toBe("hello");
    expect(item.thinking).toBe("why now");
    expect(item.revision).toBe(startItem.revision + 1);
    expect(item.lastSeq).toBe(5);
    expect(started.entities[messageId]).toBe(startItem);
    expect(reduced.orderedIds).toBe(started.orderedIds);
  });

  it("copies timeline order only when adding or removing items in a batch", () => {
    const initial = createTimelineStateFromMessages([
      { role: "user", content: "preserved", timestamp: 1 },
    ], "session-1");
    const initialIds = [...initial.orderedIds];
    const inserted = reduceRuntimeEventBatch(initial, [
      runtimeEvent(1, "message_start", { messageId: "empty", message: assistant("") }),
      runtimeEvent(2, "message_start", { messageId: "kept", message: assistant("") }),
      runtimeEvent(3, "message_end", { messageId: "empty", message: assistant("") }),
      runtimeEvent(4, "tool_execution_start", { tool_call_id: "t", tool_name: "read" }),
      runtimeEvent(5, "message_end", { messageId: "kept", message: assistant("answer") }),
      runtimeEvent(6, "message_start", { messageId: "removed-later", message: assistant("") }),
    ]);

    expect(inserted.orderedIds).not.toBe(initial.orderedIds);
    expect(initial.orderedIds).toEqual(initialIds);
    expect(selectTimelineItems(initial)).toMatchObject([{ text: "preserved" }]);
    expect(selectTimelineItems(inserted)).toMatchObject([
      { text: "preserved" }, { text: "answer" }, { toolCallId: "t" }, { text: "" },
    ]);
    expect(new Set(inserted.orderedIds).size).toBe(inserted.orderedIds.length);

    const insertedIds = [...inserted.orderedIds];
    const removed = reduceRuntimeEventBatch(inserted, [
      runtimeEvent(7, "message_end", { messageId: "removed-later", message: assistant("") }),
    ]);
    expect(removed.orderedIds).not.toBe(inserted.orderedIds);
    expect(inserted.orderedIds).toEqual(insertedIds);
    expect(removed.orderedIds).toEqual(insertedIds.slice(0, -1));
  });

  it("keeps interleaved streams isolated by run id and preserves start order", () => {
    const state = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "message_start", { message: assistant("") }, "run-a"),
      runtimeEvent(2, "message_start", { message: assistant("") }, "run-b"),
      runtimeEvent(3, "message_update", { kind: "text_delta", delta: "A1" }, "run-a"),
      runtimeEvent(4, "message_update", { kind: "text_delta", delta: "B1" }, "run-b"),
      runtimeEvent(5, "message_update", { kind: "text_delta", delta: "A2" }, "run-a"),
    ]);
    const items = selectTimelineItems(state) as TimelineMessageItem[];

    expect(items.map((item) => item.runId)).toEqual(["run-a", "run-b"]);
    expect(items.map((item) => item.text)).toEqual(["A1A2", "B1"]);
    expect(items[0].order).toBeLessThan(items[1].order);
  });

  it("routes explicit message ids even when a newer message is active for the run", () => {
    const state = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "message_start", {
        messageId: "message-a",
        message: assistant(""),
      }),
      runtimeEvent(2, "message_start", {
        messageId: "message-b",
        message: assistant(""),
      }),
      runtimeEvent(3, "message_update", {
        messageId: "message-a",
        kind: "text_delta",
        delta: "first",
      }),
      runtimeEvent(4, "message_update", {
        kind: "text_delta",
        delta: "second",
      }),
    ]);
    const items = selectTimelineItems(state) as TimelineMessageItem[];

    expect(items.map((item) => [item.messageId, item.text])).toEqual([
      ["message-a", "first"],
      ["message-b", "second"],
    ]);
    expect(items.map((item) => item.revision)).toEqual([1, 1]);
  });

  it("stops routing an ended explicit message without disturbing another active message", () => {
    const state = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "message_start", {
        messageId: "message-a",
        message: assistant(""),
      }),
      runtimeEvent(2, "message_start", {
        messageId: "message-b",
        message: assistant(""),
      }),
      runtimeEvent(3, "message_end", {
        messageId: "message-a",
        message: assistant("A final"),
      }),
      runtimeEvent(4, "message_update", {
        messageId: "message-a",
        kind: "text_delta",
        delta: " ignored",
      }),
      runtimeEvent(5, "message_update", {
        messageId: "message-b",
        kind: "text_delta",
        delta: "B explicit",
      }),
      runtimeEvent(6, "message_update", {
        kind: "text_delta",
        delta: " active",
      }),
    ]);
    const items = selectTimelineItems(state) as TimelineMessageItem[];

    expect(items.map((item) => item.text)).toEqual(["A final", "B explicit active"]);
  });

  it("uses message_end as the authoritative snapshot and removes empty assistant records", () => {
    const completed = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "message_start", { message: assistant("") }),
      runtimeEvent(2, "message_update", { kind: "text_delta", delta: "partial" }),
      runtimeEvent(3, "message_end", {
        message: assistant("final", { stop_reason: "end_turn" }),
      }),
    ]);
    expect(selectTimelineItems(completed)).toMatchObject([
      { kind: "message", text: "final", status: "end_turn", revision: 1 },
    ]);

    const removed = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "message_start", { message: assistant("") }),
      runtimeEvent(2, "message_end", { message: assistant("") }),
    ]);
    expect(selectTimelineItems(removed)).toEqual([]);
  });

  it("updates tool and compaction lifecycle items without changing timeline order", () => {
    const state = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "message_start", { message: assistant("") }),
      runtimeEvent(2, "tool_execution_start", {
        tool_call_id: "call-1",
        tool_name: "read_file",
        args: { path: "README.md" },
      }),
      runtimeEvent(3, "compaction_start", { reason: "threshold" }),
      runtimeEvent(4, "tool_execution_end", {
        tool_call_id: "call-1",
        tool_name: "read_file",
        result: "contents",
        is_error: false,
      }),
      runtimeEvent(5, "compaction_end", {
        reason: "threshold",
        aborted: false,
        summary_preview: "summary",
      }),
    ]);
    const items = selectTimelineItems(state);
    const tool = items[1] as TimelineToolItem;
    const compaction = items[2] as TimelineCompactionItem;

    expect(items.map((item) => item.kind)).toEqual(["message", "tool", "compaction"]);
    expect(tool).toMatchObject({ status: "done", result: "contents", revision: 1 });
    expect(compaction).toMatchObject({
      status: "completed",
      reason: "threshold",
      summary: "summary",
      revision: 1,
    });
    expect(state.activeCompactionId).toBeNull();
  });

  it("coalesces partial tool snapshots per frame and lets the final result win", () => {
    const started = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "tool_execution_start", {
        tool_call_id: "shell-1",
        tool_name: "bash",
        args: { command: "pnpm test" },
      }),
    ]);
    const toolId = started.orderedIds[0];

    const updated = reduceRuntimeEventBatch(started, [
      runtimeEvent(2, "tool_execution_update", {
        tool_call_id: "shell-1",
        tool_name: "bash",
        partial_result: { content: [{ type: "text", text: "running" }] },
      }),
      runtimeEvent(3, "tool_execution_update", {
        tool_call_id: "shell-1",
        tool_name: "bash",
        partial_result: { content: [{ type: "text", text: "almost done" }] },
      }),
    ]);
    expect(updated.entities[toolId]).toMatchObject({
      status: "running",
      revision: 1,
      result: { content: [{ text: "almost done" }] },
      lastSeq: 3,
    });
    expect(updated.orderedIds).toBe(started.orderedIds);

    const completed = reduceRuntimeEventBatch(updated, [
      runtimeEvent(4, "tool_execution_update", {
        tool_call_id: "shell-1",
        tool_name: "bash",
        partial_result: { content: [{ type: "text", text: "stale partial" }] },
      }),
      runtimeEvent(5, "tool_execution_end", {
        tool_call_id: "shell-1",
        tool_name: "bash",
        result: { content: [{ type: "text", text: "complete" }] },
        is_error: false,
      }),
    ]);
    expect(completed.entities[toolId]).toMatchObject({
      status: "done",
      revision: 2,
      result: { content: [{ text: "complete" }] },
      lastSeq: 5,
    });
  });

  it("merges approval events into the matching tool and ignores request_user_input cards", () => {
    const state = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "tool_execution_start", {
        tool_call_id: "hidden",
        tool_name: "request_user_input",
        args: {},
      }),
      runtimeEvent(2, "tool_execution_start", {
        tool_call_id: "shell-1",
        tool_name: "bash",
        args: { command: "git status" },
      }),
      runtimeEvent(3, "approval.requested", {
        approvalId: "approval-1",
        toolCallId: "shell-1",
        toolName: "bash",
        args: { command: "git status" },
      }),
      runtimeEvent(4, "approval.expired", { toolCallId: "shell-1" }),
    ]);
    const items = selectTimelineItems(state) as TimelineToolItem[];

    expect(items).toHaveLength(1);
    expect(items[0]).toMatchObject({
      toolCallId: "shell-1",
      name: "bash",
      status: "timed_out",
      result: "工具审批已超时",
      revision: 2,
    });
    expect(items[0].approval).toBeUndefined();
  });

  it("tracks run failure while leaving unrelated runtime events to other stores", () => {
    const initial = createTimelineState();
    const ignored = reduceRuntimeEventBatch(initial, [
      runtimeEvent(1, "model.changed", { id: "another-model" }),
    ]);
    expect(ignored).toBe(initial);

    const failed = reduceRuntimeEventBatch(initial, [
      runtimeEvent(2, "run.started"),
      runtimeEvent(3, "run.failed", { message: "network unavailable" }),
    ]);
    expect(failed.running).toBe(false);
    expect(failed.lastError).toBe("network unavailable");
  });

  it("clears active routing on run completion even without a run.started event", () => {
    const started = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "message_start", { message: assistant("") }),
    ]);
    const completed = reduceRuntimeEventBatch(started, [
      runtimeEvent(2, "run.completed"),
    ]);
    const afterLateDelta = reduceRuntimeEventBatch(completed, [
      runtimeEvent(3, "message_update", { kind: "text_delta", delta: "late" }),
    ]);

    expect(completed.activeMessageIdsByRun).toEqual({});
    expect(afterLateDelta).toBe(completed);
    expect(selectTimelineItems(completed)).toEqual([]);
  });

  it("removes empty streaming placeholders and finalizes partial assistant text on run failure or cancellation", () => {
    const emptyFailed = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started"),
      runtimeEvent(2, "message_start", { message: assistant("") }),
      runtimeEvent(3, "run.failed", { message: "stream dropped" }),
    ]);
    expect(emptyFailed.running).toBe(false);
    expect(selectTimelineItems(emptyFailed)).toEqual([]);

    const partialCancelled = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started"),
      runtimeEvent(2, "message_start", { message: assistant("") }),
      runtimeEvent(3, "message_update", { kind: "text_delta", delta: "已收到的部分输出" }),
      runtimeEvent(4, "run.cancelled"),
    ]);
    expect(partialCancelled.running).toBe(false);
    expect(selectTimelineItems(partialCancelled)).toMatchObject([
      { kind: "message", role: "assistant", text: "已收到的部分输出", status: "cancelled" },
    ]);
  });

  it("displays delivered steer/follow-up user messages live while deduplicating the initial prompt from run.started", () => {
    const state = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { text: "原提问" }),
      // Initial prompt echoed by agent_loop must deduplicate with run.started.
      runtimeEvent(2, "message_start", { message: { role: "user", content: "原提问" } }),
      runtimeEvent(3, "message_end", { message: { role: "user", content: "原提问" } }),
      runtimeEvent(4, "message_start", { message: assistant("") }),
      runtimeEvent(5, "message_end", { message: assistant("回复一", { stop_reason: "end_turn" }) }),
      // Delivered steer/follow-up message in the same run must appear between replies.
      runtimeEvent(6, "message_start", { message: { role: "user", content: "补充指令" } }),
      runtimeEvent(7, "message_end", { message: { role: "user", content: "补充指令" } }),
      runtimeEvent(8, "message_start", { message: assistant("") }),
      runtimeEvent(9, "message_end", { message: assistant("回复二", { stop_reason: "end_turn" }) }),
      // Even a later follow-up with the same text as the initial prompt must still appear.
      runtimeEvent(10, "message_start", { message: { role: "user", content: "原提问" } }),
      runtimeEvent(11, "message_end", { message: { role: "user", content: "原提问" } }),
      runtimeEvent(12, "run.completed"),
    ]);

    const items = selectTimelineItems(state) as TimelineMessageItem[];
    expect(items.map((item) => [item.role, item.text])).toEqual([
      ["user", "原提问"],
      ["assistant", "回复一"],
      ["user", "补充指令"],
      ["assistant", "回复二"],
      ["user", "原提问"],
    ]);
  });

  it("deduplicates overflow auto-retry user echo while keeping explicit same-text steer/follow-up messages", () => {
    const retryOnly = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { text: "请总结这个大仓库" }),
      runtimeEvent(2, "message_start", { message: { role: "user", content: "请总结这个大仓库", source: "prompt" } }),
      runtimeEvent(3, "message_end", { message: { role: "user", content: "请总结这个大仓库", source: "prompt" } }),
      runtimeEvent(4, "message_start", { message: assistant("") }),
      runtimeEvent(5, "message_end", { message: assistant("", { stop_reason: "error", error_message: "context overflow" }) }),
      runtimeEvent(6, "compaction_start", { reason: "overflow" }),
      runtimeEvent(7, "compaction_end", { reason: "overflow", aborted: false, summary_preview: "已压缩旧上下文" }),
      // Overflow auto-retry re-prompts the same user text with internalRetry: true -> must NOT duplicate.
      runtimeEvent(8, "message_start", { message: { role: "user", content: "请总结这个大仓库", source: "prompt" } }),
      runtimeEvent(9, "message_end", {
        message: { role: "user", content: "请总结这个大仓库", source: "prompt" },
        internalRetry: true,
      }),
      runtimeEvent(10, "message_start", { message: assistant("") }),
      runtimeEvent(11, "message_end", { message: assistant("压缩后重试成功", { stop_reason: "end_turn" }) }),
      runtimeEvent(12, "run.completed"),
    ]);

    const retryItems = selectTimelineItems(retryOnly);
    expect(retryItems.map((item) => (
      item.kind === "message"
        ? [item.role, item.text]
        : item.kind === "compaction"
          ? [item.kind, item.summary]
          : [item.kind, item.id]
    ))).toEqual([
      ["user", "请总结这个大仓库"],
      ["compaction", "已压缩旧上下文"],
      ["assistant", "压缩后重试成功"],
    ]);

    // Persisted reopen when overflow compaction kept the original prompt + empty error before internal_retry:
    const persistedKeptOriginal = createTimelineStateFromMessages([
      { role: "compactionSummary", content: "", summary: "已压缩旧上下文", tokens_before: 9000, timestamp: 1 },
      { role: "user", content: "请总结这个大仓库", source: "prompt", timestamp: 2 },
      assistant("", { timestamp: 3, stop_reason: "error", error_message: "context overflow" }),
      { role: "user", content: "请总结这个大仓库", source: "internal_retry", timestamp: 4 },
      assistant("压缩后重试成功", { timestamp: 5, stop_reason: "end_turn" }),
    ], "session-1");
    expect(selectTimelineItems(persistedKeptOriginal).map((item) => (
      item.kind === "message"
        ? [item.role, item.text]
        : item.kind === "compaction"
          ? [item.kind, item.summary]
          : [item.kind, item.id]
    ))).toEqual([
      ["compaction", "已压缩旧上下文"],
      ["user", "请总结这个大仓库"],
      ["assistant", "压缩后重试成功"],
    ]);

    // Persisted reopen when overflow compaction summarized away the original prompt, leaving only internal_retry:
    const persistedSummarizedOriginal = createTimelineStateFromMessages([
      { role: "compactionSummary", content: "", summary: "已压缩旧上下文", tokens_before: 9000, timestamp: 1 },
      { role: "user", content: "请总结这个大仓库", source: "internal_retry", timestamp: 4 },
      assistant("压缩后重试成功", { timestamp: 5, stop_reason: "end_turn" }),
    ], "session-1");
    expect(selectTimelineItems(persistedSummarizedOriginal).map((item) => (
      item.kind === "message"
        ? [item.role, item.text]
        : item.kind === "compaction"
          ? [item.kind, item.summary]
          : [item.kind, item.id]
    ))).toEqual([
      ["compaction", "已压缩旧上下文"],
      ["user", "请总结这个大仓库"],
      ["assistant", "压缩后重试成功"],
    ]);

    // Persisted reopen when tool calls or partial length-truncated output occurred before overflow retry:
    const persistedToolOverflow = createTimelineStateFromMessages([
      { role: "compactionSummary", content: "", summary: "已压缩旧上下文", tokens_before: 9000, timestamp: 1 },
      { role: "user", content: "请总结这个大仓库", source: "prompt", timestamp: 2 },
      assistant([{ type: "toolCall", id: "call-read-1", name: "read", arguments: { path: "big.txt" } }], { timestamp: 3 }),
      { role: "toolResult", tool_call_id: "call-read-1", tool_name: "read", content: "huge output", timestamp: 4 },
      assistant("截断前部分输出", { timestamp: 5, stop_reason: "length" }),
      { role: "user", content: "请总结这个大仓库", source: "internal_retry", timestamp: 6 },
      assistant("压缩后重试成功", { timestamp: 7, stop_reason: "end_turn" }),
    ], "session-1");
    expect(selectTimelineItems(persistedToolOverflow).map((item) => (
      item.kind === "message"
        ? [item.role, item.text]
        : item.kind === "compaction"
          ? [item.kind, item.summary]
          : item.kind === "tool"
            ? [item.kind, item.name]
            : [item.kind, item.id]
    ))).toEqual([
      ["compaction", "已压缩旧上下文"],
      ["user", "请总结这个大仓库"],
      ["tool", "read"],
      ["assistant", "截断前部分输出"],
      ["assistant", "压缩后重试成功"],
    ]);

    // Contrast: user explicitly sends the exact same text via steer/follow_up -> MUST show two user messages.
    const explicitDuplicate = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { text: "请总结这个大仓库" }),
      runtimeEvent(2, "message_end", { message: { role: "user", content: "请总结这个大仓库", source: "prompt" } }),
      runtimeEvent(3, "message_start", { message: assistant("") }),
      runtimeEvent(4, "message_end", { message: assistant("第一轮回复", { stop_reason: "end_turn" }) }),
      runtimeEvent(5, "message_end", { message: { role: "user", content: "请总结这个大仓库", source: "follow_up" } }),
      runtimeEvent(6, "message_start", { message: assistant("") }),
      runtimeEvent(7, "message_end", { message: assistant("第二轮回复", { stop_reason: "end_turn" }) }),
      runtimeEvent(8, "run.completed"),
    ]);

    const explicitItems = selectTimelineItems(explicitDuplicate) as TimelineMessageItem[];
    expect(explicitItems.map((item) => [item.role, item.text])).toEqual([
      ["user", "请总结这个大仓库"],
      ["assistant", "第一轮回复"],
      ["user", "请总结这个大仓库"],
      ["assistant", "第二轮回复"],
    ]);

    // Interleaved follow-up B + overflow retry of original A -> live and reopened timelines both show A, B (not A, B, A).
    const interleavedLive = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { text: "A" }),
      runtimeEvent(2, "message_end", { message: { role: "user", content: "A", source: "prompt", message_id: "m-a" } }),
      runtimeEvent(3, "message_start", { message: assistant("") }),
      runtimeEvent(4, "message_end", { message: assistant("回复 A", { stop_reason: "end_turn" }) }),
      runtimeEvent(5, "message_end", { message: { role: "user", content: "B", source: "follow_up" } }),
      runtimeEvent(6, "message_start", { message: assistant("") }),
      runtimeEvent(7, "message_end", { message: assistant("", { stop_reason: "error", error_message: "context overflow" }) }),
      runtimeEvent(8, "compaction_start", { reason: "overflow" }),
      runtimeEvent(9, "compaction_end", { reason: "overflow", aborted: false, summary_preview: "摘要" }),
      runtimeEvent(10, "message_end", {
        message: { role: "user", content: "A", source: "prompt", message_id: "m-a-retry", retry_of: "m-a" },
        internalRetry: true,
      }),
      runtimeEvent(11, "message_start", { message: assistant("") }),
      runtimeEvent(12, "message_end", { message: assistant("压缩后回复", { stop_reason: "end_turn" }) }),
      runtimeEvent(13, "run.completed"),
    ]);
    expect(selectTimelineItems(interleavedLive).map((item) => (
      item.kind === "message" ? [item.role, item.text] : item.kind === "compaction" ? [item.kind, item.summary] : [item.kind, item.id]
    ))).toEqual([
      ["user", "A"],
      ["assistant", "回复 A"],
      ["user", "B"],
      ["compaction", "摘要"],
      ["assistant", "压缩后回复"],
    ]);

    // Persisted reopen when A and B are both still present: retry of A (retry_of: "m-a") is skipped.
    const interleavedReopenKept = createTimelineStateFromMessages([
      { role: "compactionSummary", content: "", summary: "摘要", tokens_before: 9000, timestamp: 1 },
      { role: "user", content: "A", source: "prompt", message_id: "m-a", timestamp: 2 },
      assistant("回复 A", { timestamp: 3, stop_reason: "end_turn" }),
      { role: "user", content: "B", source: "follow_up", timestamp: 4 },
      assistant("", { timestamp: 5, stop_reason: "error", error_message: "context overflow" }),
      { role: "user", content: "A", source: "prompt", message_id: "m-a-retry", retry_of: "m-a", timestamp: 6 },
      assistant("压缩后回复", { timestamp: 7, stop_reason: "end_turn" }),
    ], "session-1");
    expect(selectTimelineItems(interleavedReopenKept).map((item) => (
      item.kind === "message" ? [item.role, item.text] : item.kind === "compaction" ? [item.kind, item.summary] : [item.kind, item.id]
    ))).toEqual([
      ["compaction", "摘要"],
      ["user", "A"],
      ["assistant", "回复 A"],
      ["user", "B"],
      ["assistant", "压缩后回复"],
    ]);

    // Persisted reopen when original A was summarized into CompactionSummary: retry of A must stay visible.
    const interleavedReopenSummarized = createTimelineStateFromMessages([
      { role: "compactionSummary", content: "", summary: "摘要", tokens_before: 9000, timestamp: 1 },
      { role: "user", content: "B", source: "follow_up", timestamp: 4 },
      { role: "user", content: "A", source: "prompt", message_id: "m-a-retry", retry_of: "m-a", timestamp: 6 },
      assistant("压缩后回复", { timestamp: 7, stop_reason: "end_turn" }),
    ], "session-1");
    expect(selectTimelineItems(interleavedReopenSummarized).map((item) => (
      item.kind === "message" ? [item.role, item.text] : item.kind === "compaction" ? [item.kind, item.summary] : [item.kind, item.id]
    ))).toEqual([
      ["compaction", "摘要"],
      ["user", "B"],
      ["user", "A"],
      ["assistant", "压缩后回复"],
    ]);

    // Contrast: user actively sends A again after B (no retry_of) -> must show A, B, A.
    const explicitRepeatAfterB = createTimelineStateFromMessages([
      { role: "user", content: "A", source: "prompt", message_id: "m-a", timestamp: 1 },
      assistant("回复 A", { timestamp: 2, stop_reason: "end_turn" }),
      { role: "user", content: "B", source: "follow_up", timestamp: 3 },
      assistant("回复 B", { timestamp: 4, stop_reason: "end_turn" }),
      { role: "user", content: "A", source: "follow_up", timestamp: 5 },
      assistant("再次回复 A", { timestamp: 6, stop_reason: "end_turn" }),
    ], "session-1");
    expect((selectTimelineItems(explicitRepeatAfterB) as TimelineMessageItem[]).map((item) => [item.role, item.text])).toEqual([
      ["user", "A"],
      ["assistant", "回复 A"],
      ["user", "B"],
      ["assistant", "回复 B"],
      ["user", "A"],
      ["assistant", "再次回复 A"],
    ]);
  });

  it("renders confirmed plan execution identically across live events and persisted history without hijacking pasted examples", () => {
    const executionPrompt = [
      "<confirmed_plan_execution>",
      "plan_id: plan-1",
      "revision: 2",
      "digest: abc123",
      "title: 修复时间线",
      "",
      "1. 修改 timelineState.ts",
      "</confirmed_plan_execution>",
      "Execute this exact confirmed plan now.",
    ].join("\n");

    const liveState = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { planExecution: true }),
      runtimeEvent(2, "message_start", { message: { role: "user", content: executionPrompt, source: "plan_execution", message_id: "plan-m1" } }),
      runtimeEvent(3, "message_end", { message: { role: "user", content: executionPrompt, source: "plan_execution", message_id: "plan-m1" } }),
      // Even an overflow retry during plan execution must not duplicate the collapsed label.
      runtimeEvent(4, "message_end", {
        message: { role: "user", content: executionPrompt, source: "plan_execution", message_id: "plan-m2", retry_of: "plan-m1" },
        internalRetry: true,
      }),
      runtimeEvent(5, "message_start", { message: assistant("") }),
      runtimeEvent(6, "message_end", { message: assistant("计划已执行完成", { stop_reason: "end_turn" }) }),
      runtimeEvent(7, "run.completed"),
    ]);

    const persistedState = createTimelineStateFromMessages([
      { role: "user", content: executionPrompt, source: "plan_execution", message_id: "plan-m1", timestamp: 10 },
      { role: "user", content: executionPrompt, source: "plan_execution", message_id: "plan-m2", retry_of: "plan-m1", timestamp: 10.5 },
      assistant("计划已执行完成", { timestamp: 11, stop_reason: "end_turn" }),
    ], "session-1");

    // Legacy persisted record without explicit source still collapses backward-compatibly.
    const legacyPersistedState = createTimelineStateFromMessages([
      { role: "user", content: executionPrompt, timestamp: 10 },
      assistant("计划已执行完成", { timestamp: 11, stop_reason: "end_turn" }),
    ], "session-1");

    // Intermediate PR version (78ac462) saved plan execution with source: "prompt", no message_id,
    // and optional overflow retry with source: "internal_retry" and no message_id.
    const intermediatePrPersistedState = createTimelineStateFromMessages([
      { role: "user", content: executionPrompt, source: "prompt", timestamp: 10 },
      { role: "user", content: executionPrompt, source: "internal_retry", timestamp: 10.5 },
      assistant("计划已执行完成", { timestamp: 11, stop_reason: "end_turn" }),
    ], "session-1");

    const project = (state: ReturnType<typeof createTimelineState>) =>
      (selectTimelineItems(state) as TimelineMessageItem[]).map((item) => [item.role, item.text]);

    expect(project(liveState)).toEqual([
      ["user", "执行已确认计划"],
      ["assistant", "计划已执行完成"],
    ]);
    expect(project(liveState)).toEqual(project(persistedState));
    expect(project(liveState)).toEqual(project(legacyPersistedState));
    expect(project(liveState)).toEqual(project(intermediatePrPersistedState));

    // Pasting a <confirmed_plan_execution> example in ordinary chat (source: "prompt") must preserve verbatim text,
    // including both an exact template paste in current sessions (with message_id) and partial snippets in legacy sessions.
    const pastedExample = "<confirmed_plan_execution>\n示例内容\n</confirmed_plan_execution>\n请问这个标签是什么含义？";
    const pastedLive = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { text: pastedExample }),
      runtimeEvent(2, "message_end", { message: { role: "user", content: pastedExample, source: "prompt", message_id: "u-1" } }),
      runtimeEvent(3, "message_start", { message: assistant("") }),
      runtimeEvent(4, "message_end", { message: assistant("这是内部计划执行标记", { stop_reason: "end_turn" }) }),
      runtimeEvent(5, "run.completed"),
    ]);
    const pastedPersisted = createTimelineStateFromMessages([
      { role: "user", content: pastedExample, source: "prompt", message_id: "u-1", timestamp: 1 },
      assistant("这是内部计划执行标记", { timestamp: 2, stop_reason: "end_turn" }),
    ], "session-1");
    const intermediatePrPastedSnippet = createTimelineStateFromMessages([
      { role: "user", content: pastedExample, source: "prompt", timestamp: 1 },
      assistant("这是内部计划执行标记", { timestamp: 2, stop_reason: "end_turn" }),
    ], "session-1");
    const pastedExactTemplateLive = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { text: executionPrompt }),
      runtimeEvent(2, "message_end", { message: { role: "user", content: executionPrompt, source: "prompt", message_id: "u-exact" } }),
      runtimeEvent(3, "message_start", { message: assistant("") }),
      runtimeEvent(4, "message_end", { message: assistant("收到粘贴模板", { stop_reason: "end_turn" }) }),
      runtimeEvent(5, "run.completed"),
    ]);
    const pastedExactTemplatePersisted = createTimelineStateFromMessages([
      { role: "user", content: executionPrompt, source: "prompt", message_id: "u-exact", timestamp: 1 },
      assistant("收到粘贴模板", { timestamp: 2, stop_reason: "end_turn" }),
    ], "session-1");
    const intermediatePrMediaWithTemplate = createTimelineStateFromMessages([
      {
        role: "user",
        content: [
          { type: "text", text: executionPrompt },
          { type: "image", data: "aGVsbG8=", mime_type: "image/png" },
        ],
        source: "prompt",
        timestamp: 1,
      },
      assistant("收到带图消息", { timestamp: 2, stop_reason: "end_turn" }),
    ], "session-1");
    const intermediatePrFileAttachmentWithTemplate = createTimelineStateFromMessages([
      {
        role: "user",
        content: executionPrompt,
        attachments: [{ name: "plan.txt", path: "plan.txt", mime_type: "text/plain", size: 12 }],
        source: "prompt",
        timestamp: 1,
      },
      assistant("收到带文件消息", { timestamp: 2, stop_reason: "end_turn" }),
    ], "session-1");
    const intermediatePrCompactedInternalRetryOnly = createTimelineStateFromMessages([
      { role: "compactionSummary", content: "", summary: "摘要", tokens_before: 9000, timestamp: 1 },
      { role: "user", content: executionPrompt, source: "internal_retry", timestamp: 2 },
      assistant("计划已执行完成", { timestamp: 3, stop_reason: "end_turn" }),
    ], "session-1");

    expect(project(pastedLive)).toEqual([
      ["user", pastedExample],
      ["assistant", "这是内部计划执行标记"],
    ]);
    expect(project(pastedPersisted)).toEqual(project(pastedLive));
    expect(project(intermediatePrPastedSnippet)).toEqual(project(pastedLive));
    expect(project(pastedExactTemplateLive)).toEqual([
      ["user", executionPrompt],
      ["assistant", "收到粘贴模板"],
    ]);
    expect(project(pastedExactTemplatePersisted)).toEqual(project(pastedExactTemplateLive));
    expect(project(intermediatePrMediaWithTemplate)).toEqual([
      ["user", executionPrompt],
      ["assistant", "收到带图消息"],
    ]);
    expect(project(intermediatePrFileAttachmentWithTemplate)).toEqual([
      ["user", executionPrompt],
      ["assistant", "收到带文件消息"],
    ]);
    expect(selectTimelineItems(intermediatePrCompactedInternalRetryOnly).map((item) => (
      item.kind === "message" ? [item.role, item.text] : item.kind === "compaction" ? [item.kind, item.summary] : [item.kind, item.id]
    ))).toEqual([
      ["compaction", "摘要"],
      ["user", "执行已确认计划"],
      ["assistant", "计划已执行完成"],
    ]);
  });

  it("preserves slash-prefixed steer/follow-up messages across live and persisted timelines while filtering local commands", () => {
    const liveState = reduceRuntimeEventBatch(createTimelineState(), [
      runtimeEvent(1, "run.started", { text: "帮我检查代码" }),
      runtimeEvent(2, "message_end", { message: { role: "user", content: "帮我检查代码", source: "prompt" } }),
      runtimeEvent(3, "message_start", { message: assistant("") }),
      runtimeEvent(4, "message_end", { message: assistant("正在检查", { stop_reason: "end_turn" }) }),
      runtimeEvent(5, "message_end", { message: { role: "user", content: "/src/main.py 是要改的文件", source: "steer" } }),
      runtimeEvent(6, "message_start", { message: assistant("") }),
      runtimeEvent(7, "message_end", { message: assistant("已定位 /src/main.py", { stop_reason: "end_turn" }) }),
      runtimeEvent(8, "message_end", { message: { role: "user", content: "/model 顺便核对模型配置", source: "follow_up" } }),
      runtimeEvent(9, "message_start", { message: assistant("") }),
      runtimeEvent(10, "message_end", { message: assistant("已核对模型配置", { stop_reason: "end_turn" }) }),
      runtimeEvent(11, "run.completed"),
    ]);

    const persistedState = createTimelineStateFromMessages([
      { role: "user", content: "帮我检查代码", source: "prompt", timestamp: 1 },
      { role: "user", content: "/model", timestamp: 2 },
      { role: "user", content: "/ ", timestamp: 2.5 },
      { role: "user", content: "/anything", source: "local_command", timestamp: 3 },
      assistant("正在检查", { timestamp: 4, stop_reason: "end_turn" }),
      { role: "user", content: "/src/main.py 是要改的文件", source: "steer", timestamp: 5 },
      assistant("已定位 /src/main.py", { timestamp: 6, stop_reason: "end_turn" }),
      { role: "user", content: "/model 顺便核对模型配置", source: "follow_up", timestamp: 7 },
      assistant("已核对模型配置", { timestamp: 8, stop_reason: "end_turn" }),
    ], "session-1");

    const untaggedSpaceAfterSlash = createTimelineStateFromMessages([
      { role: "user", content: "/ model", timestamp: 1 },
      { role: "user", content: "/\n", timestamp: 2 },
    ], "session-1");
    expect((selectTimelineItems(untaggedSpaceAfterSlash) as TimelineMessageItem[]).map((item) => item.text)).toEqual([
      "/ model",
    ]);

    const project = (state: ReturnType<typeof createTimelineState>) =>
      (selectTimelineItems(state) as TimelineMessageItem[]).map((item) => [item.role, item.text]);

    expect(project(liveState)).toEqual([
      ["user", "帮我检查代码"],
      ["assistant", "正在检查"],
      ["user", "/src/main.py 是要改的文件"],
      ["assistant", "已定位 /src/main.py"],
      ["user", "/model 顺便核对模型配置"],
      ["assistant", "已核对模型配置"],
    ]);
    expect(project(persistedState)).toEqual(project(liveState));
  });

  it("preserves historical edit recovery cards when a live edit reuses the same toolCallId", () => {
    const duplicateCallId = "call-edit-dup";
    const oldAssistant: AgentMessage = assistant([
      { type: "toolCall", id: duplicateCallId, name: "edit", arguments: { path: "old.txt", edits: [{ oldText: "a = 1", newText: "a = 10" }] } },
    ], { timestamp: 10 });
    const oldPendingResult: AgentMessage = {
      role: "toolResult",
      tool_call_id: duplicateCallId,
      tool_name: "edit",
      content: [{ type: "text", text: "old.txt 的编辑结果待核对。" }],
      status: "uncertain",
      is_error: true,
      details: { code: "EDIT_RECOVERY_PENDING", retryable: false, assistantEntryId: "entry-old" },
      timestamp: 10,
    };

    const restored = createTimelineStateFromMessages([oldAssistant, oldPendingResult], "session-1");
    const afterLive = reduceRuntimeEventBatch(restored, [
      runtimeEvent(1, "run.started", { text: "编辑 new.txt" }, "run-new"),
      runtimeEvent(2, "edit_recovery_updated", {
        session_id: "session-1",
        results: [{
          ...oldPendingResult,
          content: [{ type: "text", text: "old.txt 仍是原版本，可重试原编辑。" }],
          details: { code: "EDIT_RECOVERY_PENDING", retryable: true, assistantEntryId: "entry-old" },
        }],
      }, "run-new"),
      runtimeEvent(3, "tool_execution_start", {
        tool_call_id: duplicateCallId,
        assistantEntryId: "entry-new",
        tool_name: "edit",
        args: { path: "new.txt", edits: [{ oldText: "b = 1", newText: "b = 2" }] },
        status: "pending",
      }, "run-new"),
      runtimeEvent(4, "approval.requested", {
        approvalId: "approval-new",
        toolCallId: duplicateCallId,
        assistantEntryId: "entry-new",
        toolName: "edit",
        args: { path: "new.txt", edits: [{ oldText: "b = 1", newText: "b = 2" }] },
      }, "run-new"),
      runtimeEvent(5, "tool_execution_running", {
        tool_call_id: duplicateCallId,
        assistantEntryId: "entry-new",
        tool_name: "edit",
      }, "run-new"),
      runtimeEvent(6, "tool_execution_end", {
        tool_call_id: duplicateCallId,
        assistantEntryId: "entry-new",
        tool_name: "edit",
        result: {
          content: [{ type: "text", text: "Successfully replaced 1 block(s) in new.txt." }],
          details: { patch: "--- new.txt\n+++ new.txt\n-b = 1\n+b = 2" },
        },
        status: "completed",
        is_error: false,
      }, "run-new"),
      runtimeEvent(7, "run.completed", {}, "run-new"),
    ]);

    const tools = selectTimelineItems(afterLive).filter((item): item is TimelineToolItem => item.kind === "tool");
    expect(tools).toHaveLength(2);
    expect(tools[0]).toMatchObject({
      toolCallId: duplicateCallId,
      assistantEntryId: "entry-old",
      args: { path: "old.txt" },
      status: "uncertain",
      result: { details: { code: "EDIT_RECOVERY_PENDING", retryable: true, assistantEntryId: "entry-old" } },
    });
    expect(tools[1]).toMatchObject({
      toolCallId: duplicateCallId,
      assistantEntryId: "entry-new",
      args: { path: "new.txt" },
      status: "done",
    });

    // A later recovery approval for entry-old must target only old.txt and keep new.txt completed.
    const retryingOld = reduceRuntimeEventBatch(afterLive, [
      runtimeEvent(8, "approval.requested", {
        approvalId: "approval-old",
        toolCallId: duplicateCallId,
        assistantEntryId: "entry-old",
        toolName: "edit",
        args: { path: "old.txt" },
      }, null),
    ]);
    const toolsDuringRetry = selectTimelineItems(retryingOld).filter((item): item is TimelineToolItem => item.kind === "tool");
    expect(toolsDuringRetry).toHaveLength(2);
    expect(toolsDuringRetry[0]).toMatchObject({ status: "approval", approval: { approvalId: "approval-old" }, assistantEntryId: "entry-old" });
    expect(toolsDuringRetry[1]).toMatchObject({ status: "done", assistantEntryId: "entry-new", args: { path: "new.txt" } });

    // Even when live events omit assistantEntryId, historical cards must never be overwritten.
    const unscopedLive = reduceRuntimeEventBatch(restored, [
      runtimeEvent(1, "run.started", { text: "编辑 new.txt" }, "run-unscoped"),
      runtimeEvent(2, "tool_execution_start", {
        tool_call_id: duplicateCallId,
        tool_name: "edit",
        args: { path: "new.txt" },
        status: "pending",
      }, "run-unscoped"),
      runtimeEvent(3, "tool_execution_end", {
        tool_call_id: duplicateCallId,
        tool_name: "edit",
        result: { content: [{ type: "text", text: "done" }] },
        status: "completed",
        is_error: false,
      }, "run-unscoped"),
      runtimeEvent(4, "run.completed", {}, "run-unscoped"),
    ]);
    const unscopedTools = selectTimelineItems(unscopedLive).filter((item): item is TimelineToolItem => item.kind === "tool");
    expect(unscopedTools).toHaveLength(2);
    expect(unscopedTools[0]).toMatchObject({ args: { path: "old.txt" }, status: "uncertain", assistantEntryId: "entry-old" });
    expect(unscopedTools[1]).toMatchObject({ args: { path: "new.txt" }, status: "done" });
  });
});
