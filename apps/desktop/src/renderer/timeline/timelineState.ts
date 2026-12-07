import type { AgentMessage, ContentBlock, FileAttachmentMetadata, ImageAttachmentPayload, RuntimeEvent } from "../../shared/types";
import type { TurnChangesSummary } from "../../shared/workbench";
import { isToolActive, projectToolStatus, type ToolDisplayStatus } from "../../shared/toolStatus";

export type TimelineItemKind = "message" | "tool" | "compaction" | "changes";

interface TimelineItemBase {
  id: string;
  kind: TimelineItemKind;
  order: number;
  revision: number;
  sessionId: string | null;
  runId: string | null;
  createdAt: number;
  updatedAt: number;
  lastSeq?: number;
}

export interface TimelineMessageItem extends TimelineItemBase {
  kind: "message";
  role: "user" | "assistant";
  text: string;
  thinking: string;
  images?: ImageAttachmentPayload[];
  files?: FileAttachmentMetadata[];
  status?: string;
  /** The protocol-level id, when the runtime supplies one. */
  messageId?: string;
}

export interface TimelineApproval {
  approvalId: string;
  toolCallId: string;
  toolName: string;
  args: unknown;
}

export interface TimelineToolItem extends TimelineItemBase {
  kind: "tool";
  toolCallId: string;
  assistantEntryId?: string;
  name: string;
  args: unknown;
  result?: unknown;
  status: ToolDisplayStatus;
  approval?: TimelineApproval;
}

export type TimelineCompactionStatus =
  | "running"
  | "completed"
  | "skipped"
  | "failed"
  | "aborted";

export interface TimelineCompactionItem extends TimelineItemBase {
  kind: "compaction";
  status: TimelineCompactionStatus;
  reason: string;
  summary: string;
  tokensBefore?: number;
  detail?: string;
}

export interface TimelineChangesItem extends TimelineItemBase {
  kind: "changes";
  change: TurnChangesSummary;
}

export type TimelineItem =
  | TimelineMessageItem
  | TimelineToolItem
  | TimelineCompactionItem
  | TimelineChangesItem;

/**
 * A normalized timeline store. Rendering code can subscribe to an individual
 * entity without rebuilding every item for each streamed token.
 *
 * Fields below `active*` are reducer bookkeeping and deliberately kept in the
 * state so event reduction remains deterministic and unit-testable.
 */
export interface TimelineState {
  entities: Readonly<Record<string, TimelineItem>>;
  orderedIds: readonly string[];
  activeMessageIdsByRun: Readonly<Record<string, string>>;
  messageIdsByRoute: Readonly<Record<string, string>>;
  activeToolIdsByCall: Readonly<Record<string, string>>;
  initialUserMatchedByRun: Readonly<Record<string, boolean>>;
  activeCompactionId: string | null;
  lastOrder: number;
  assistantSequence: number;
  running: boolean;
  lastError: string | null;
}

interface MessageDeltaPatch {
  text: string;
  thinking: string;
  timestamp: number;
  seq: number;
}

interface ToolUpdatePatch {
  result: unknown;
  timestamp: number;
  seq: number;
}

export function createTimelineState(items: readonly TimelineItem[] = []): TimelineState {
  const entities: Record<string, TimelineItem> = {};
  const orderedIds: string[] = [];
  let lastOrder = 0;
  let assistantSequence = 0;

  for (const item of items) {
    if (!(item.id in entities)) orderedIds.push(item.id);
    entities[item.id] = item;
    lastOrder = Math.max(lastOrder, item.order);
    if (item.kind === "message" && item.role === "assistant") assistantSequence += 1;
  }

  return {
    entities,
    orderedIds,
    activeMessageIdsByRun: {},
    messageIdsByRoute: {},
    activeToolIdsByCall: {},
    initialUserMatchedByRun: {},
    activeCompactionId: null,
    lastOrder,
    assistantSequence,
    running: false,
    lastError: null,
  };
}

export function selectTimelineItems(state: TimelineState): TimelineItem[] {
  const items: TimelineItem[] = [];
  for (const id of state.orderedIds) {
    const item = state.entities[id];
    if (item) items.push(item);
  }
  return items;
}

function attachmentMetadata(value: unknown): FileAttachmentMetadata[] {
  return Array.isArray(value) ? value.flatMap((item) => {
    if (!item || typeof item !== "object") return [];
    const file = item as Partial<FileAttachmentMetadata>;
    return typeof file.name === "string" && typeof file.mime_type === "string" && typeof file.path === "string"
      && typeof file.size === "number" && Number.isSafeInteger(file.size) && file.size >= 0
      ? [{ name: file.name, mime_type: file.mime_type, path: file.path, size: file.size }] : [];
  }) : [];
}

function isAttachedFileContext(text: string | undefined, files: FileAttachmentMetadata[]): boolean {
  if (!files.length || !text?.startsWith("<attached_file>\n") || !text.endsWith("\n</attached_file>")) return false;
  try {
    const metadata = JSON.parse(text.slice("<attached_file>\n".length).split("\n", 1)[0]) as FileAttachmentMetadata;
    return files.some((file) => file.path === metadata.path && file.name === metadata.name
      && file.mime_type === metadata.mime_type && file.size === metadata.size);
  } catch { return false; }
}

export function readAgentMessageContent(message: AgentMessage): {
  text: string; thinking: string; images?: ImageAttachmentPayload[]; files?: FileAttachmentMetadata[];
} {
  const files = attachmentMetadata(message.attachments);
  const fileProps = files.length ? { files } : {};
  if (typeof message.content === "string") return { text: message.content, thinking: "", ...fileProps };
  let text = "";
  let thinking = "";
  const images: ImageAttachmentPayload[] = [];
  for (const block of message.content as ContentBlock[]) {
    if (block.type === "text" && !isAttachedFileContext(block.text, files)) {
      text += block.text ?? "";
    }
    if (block.type === "thinking") thinking += block.thinking ?? "";
    if (block.type === "image" && typeof block.data === "string" && typeof block.mime_type === "string") {
      images.push({ data: block.data, mime_type: block.mime_type });
    }
  }
  return { text, thinking, ...fileProps, ...(images.length ? { images } : {}) };
}

const CONFIRMED_PLAN_EXECUTION_PREFIX = "<confirmed_plan_execution>";
const CONFIRMED_PLAN_EXECUTION_LABEL = "执行已确认计划";
const LEGACY_CONFIRMED_PLAN_EXECUTION_RE =
  /^\s*<confirmed_plan_execution>\r?\nplan_id:[ \t]+\S+\r?\nrevision:[ \t]+\d+\r?\ndigest:[ \t]+\S+\r?\ntitle:[ \t]+\S[^\r\n]*\r?\n\r?\n[\s\S]*\r?\n<\/confirmed_plan_execution>\r?\nExecute this exact confirmed plan now\.\s*$/;

const LEGACY_LOCAL_SLASH_COMMANDS = new Set([
  "help", "new", "model", "compact", "subagents", "clear",
  "session", "plan", "cancel-plan", "execute-plan", "memory",
  "login", "logout", "thinking", "tree", "resume", "settings",
  "name", "permissions", "export", "copy", "hotkeys", "exit", "quit",
]);

interface NormalizeUserDisplayOptions {
  allowLegacyPromptPlanExecution?: boolean;
  messageId?: string | null;
  hasMedia?: boolean;
}

function normalizeUserDisplayText(
  text: string,
  source?: string | null,
  options?: NormalizeUserDisplayOptions,
): string {
  const normalizedSource = typeof source === "string" ? source.trim() : "";
  if (normalizedSource === "plan_execution") {
    return CONFIRMED_PLAN_EXECUTION_LABEL;
  }
  if (normalizedSource.length === 0 && text.trimStart().startsWith(CONFIRMED_PLAN_EXECUTION_PREFIX)) {
    return CONFIRMED_PLAN_EXECUTION_LABEL;
  }
  const hasMessageId = typeof options?.messageId === "string" && options.messageId.trim().length > 0;
  if (
    options?.allowLegacyPromptPlanExecution
    && (normalizedSource === "prompt" || normalizedSource === "internal_retry")
    && !hasMessageId
    && !options.hasMedia
    && LEGACY_CONFIRMED_PLAN_EXECUTION_RE.test(text)
  ) {
    return CONFIRMED_PLAN_EXECUTION_LABEL;
  }
  return text;
}

function isLocalCommandUserMessage(
  message: AgentMessage,
  content: { text: string; images?: ImageAttachmentPayload[]; files?: FileAttachmentMetadata[] },
): boolean {
  if (message.role !== "user") return false;
  const source = typeof message.source === "string" ? message.source.trim() : "";
  if (source === "local_command") return true;
  if (source.length > 0) return false;
  if (content.images?.length || content.files?.length) return false;
  const trimmed = content.text.trimStart();
  if (!trimmed.startsWith("/")) return false;
  const body = trimmed.slice(1);
  if (!body || /^\s+$/.test(body)) return true;
  if (/^\s/.test(body)) return false;
  const token = body.split(/\s+/, 1)[0]?.toLowerCase() ?? "";
  return LEGACY_LOCAL_SLASH_COMMANDS.has(token);
}

interface NormalizedUserContent {
  text: string;
  thinking: string;
  images?: ImageAttachmentPayload[];
  files?: FileAttachmentMetadata[];
}

function normalizeUserMessageForTimeline(
  message: AgentMessage,
  options?: { allowLegacyPromptPlanExecution?: boolean },
): NormalizedUserContent | null {
  const content = readAgentMessageContent(message);
  if (isLocalCommandUserMessage(message, content)) return null;
  const text = normalizeUserDisplayText(content.text, message.source, {
    allowLegacyPromptPlanExecution: options?.allowLegacyPromptPlanExecution,
    messageId: message.message_id,
    hasMedia: Boolean(content.images?.length || content.files?.length),
  });
  if (!text && !content.images?.length && !content.files?.length) return null;
  return { ...content, text };
}

function userContentMatches(a: NormalizedUserContent, b: NormalizedUserContent): boolean {
  if (a.text !== b.text) return false;
  const aImages = a.images ?? [];
  const bImages = b.images ?? [];
  if (aImages.length !== bImages.length) return false;
  for (let i = 0; i < aImages.length; i += 1) {
    if (aImages[i].data !== bImages[i].data || aImages[i].mime_type !== bImages[i].mime_type) return false;
  }
  const aFiles = a.files ?? [];
  const bFiles = b.files ?? [];
  if (aFiles.length !== bFiles.length) return false;
  for (let i = 0; i < aFiles.length; i += 1) {
    if (aFiles[i].path !== bFiles[i].path || aFiles[i].name !== bFiles[i].name) return false;
  }
  return true;
}

/** Converts the current JSONL-backed transcript to the same item model as live events. */
export function timelineItemsFromPersistedMessages(
  messages: readonly AgentMessage[],
  sessionId: string | null = null,
): TimelineItem[] {
  const latestCall = new Map<string, { index: number; block: ContentBlock }>();
  const resultOwners = new Map<number, { index: number; block: ContentBlock }>();
  const answered = new Set<ContentBlock>();
  for (const [index, message] of messages.entries()) {
    if (message.role === "toolResult" && message.tool_call_id) {
      const owner = latestCall.get(message.tool_call_id);
      if (owner) {
        resultOwners.set(index, owner);
        answered.add(owner.block);
      }
    }
    if (message.role !== "assistant" || !Array.isArray(message.content)) continue;
    for (const block of message.content) {
      if (block.type === "toolCall" && block.id) latestCall.set(block.id, { index, block });
    }
  }
  const historyToolId = (callId: string, fallbackIndex: number, assistantEntryId?: string, blockIndex?: number) => {
    if (assistantEntryId) return scopedToolItemId(callId, assistantEntryId);
    const suffix = blockIndex !== undefined ? `${fallbackIndex}:${blockIndex}` : `${fallbackIndex}`;
    return `${toolItemId(callId)}@history:${suffix}`;
  };
  const seenVisibleUserIds = new Set<string>();
  let lastVisibleUserContent: NormalizedUserContent | null = null;
  return messages.flatMap<TimelineItem>((message, index): TimelineItem[] => {
    const timestamp = typeof message.timestamp === "number" ? message.timestamp : index;
    if (message.role === "toolResult") {
      if (!message.tool_call_id || message.tool_name === "request_user_input") return [];
      const owner = resultOwners.get(index);
      const assistantEntryId = resultAssistantEntryId(message);
      return [{
        id: historyToolId(message.tool_call_id, owner?.index ?? index, assistantEntryId), kind: "tool", order: index, revision: 0,
        sessionId, runId: null, createdAt: timestamp, updatedAt: timestamp,
        toolCallId: message.tool_call_id, ...(assistantEntryId ? { assistantEntryId } : {}),
        name: message.tool_name ?? "tool",
        args: owner?.block.arguments ?? {}, result: message,
        status: projectToolStatus(message.status, message.is_error),
      }];
    }
    if (message.role === "compactionSummary") {
      const tokensBefore = message.tokens_before ?? message.tokensBefore;
      return [{
        id: `persisted-compaction-${timestamp}-${index}`,
        kind: "compaction",
        order: index,
        revision: 0,
        sessionId,
        runId: null,
        createdAt: timestamp,
        updatedAt: timestamp,
        status: "completed",
        reason: "persisted",
        summary: message.summary ?? "",
        tokensBefore: typeof tokensBefore === "number" ? tokensBefore : undefined,
      } satisfies TimelineCompactionItem];
    }
    if (message.role !== "user" && message.role !== "assistant") return [];

    const incomplete: TimelineToolItem[] = message.role === "assistant" && Array.isArray(message.content)
      ? (() => {
        const callCounts = new Map<string, number>();
        for (const block of message.content) {
          if (block.type === "toolCall" && block.id) {
            callCounts.set(block.id, (callCounts.get(block.id) ?? 0) + 1);
          }
        }
        return message.content.flatMap((block, blockIndex) => block.type === "toolCall" && block.id
          && !answered.has(block) && block.name !== "request_user_input" ? [{
            id: historyToolId(block.id, index, undefined, (callCounts.get(block.id) ?? 0) > 1 ? blockIndex : undefined),
            kind: "tool", order: index, revision: 0,
            sessionId, runId: null, createdAt: timestamp, updatedAt: timestamp,
            toolCallId: block.id, name: block.name ?? "tool", args: block.arguments ?? {},
            result: "未找到执行结果；不能据此判断是否产生了副作用。", status: "uncertain",
          }] : []);
      })() : [];

    if (message.role === "user") {
      const content = normalizeUserMessageForTimeline(message, { allowLegacyPromptPlanExecution: true });
      if (!content) return [];
      const retryOf = typeof message.retry_of === "string" ? message.retry_of.trim() : "";
      if (retryOf) {
        if (seenVisibleUserIds.has(retryOf)) return [];
      } else if (
        message.source === "internal_retry"
        && lastVisibleUserContent
        && userContentMatches(lastVisibleUserContent, content)
      ) {
        return [];
      }
      lastVisibleUserContent = content;
      const persistedMessageId = typeof message.message_id === "string" ? message.message_id.trim() : "";
      if (persistedMessageId) seenVisibleUserIds.add(persistedMessageId);
      if (retryOf) seenVisibleUserIds.add(retryOf);
      return [{
        id: `persisted-${timestamp}-${index}`,
        kind: "message",
        order: index,
        revision: 0,
        sessionId,
        runId: null,
        createdAt: timestamp,
        updatedAt: timestamp,
        role: "user",
        text: content.text,
        thinking: content.thinking,
        ...(content.images ? { images: content.images } : {}),
        ...(content.files ? { files: content.files } : {}),
        status: message.stop_reason,
      } satisfies TimelineMessageItem];
    }

    const content = readAgentMessageContent(message);
    if (!content.text && !content.thinking && !content.images?.length) return incomplete;

    return [{
      id: `persisted-${timestamp}-${index}`,
      kind: "message",
      order: index,
      revision: 0,
      sessionId,
      runId: null,
      createdAt: timestamp,
      updatedAt: timestamp,
      role: "assistant",
      text: content.text,
      thinking: content.thinking,
      ...(content.images ? { images: content.images } : {}),
      ...(content.files ? { files: content.files } : {}),
      status: message.stop_reason,
    } satisfies TimelineMessageItem, ...incomplete];
  });
}

export function createTimelineStateFromMessages(
  messages: readonly AgentMessage[],
  sessionId: string | null = null,
  turnChanges: readonly TurnChangesSummary[] = [],
): TimelineState {
  const items = timelineItemsFromPersistedMessages(messages, sessionId);
  for (const change of turnChanges) {
    // Anchors refer to the persisted transcript, including hidden empty
    // error/aborted messages. Projection must not discard their saved changes.
    if (!change.files.length || !Number.isInteger(change.afterMessageIndex)
      || change.afterMessageIndex < 0 || change.afterMessageIndex >= messages.length) continue;
    items.push({ id: `changes:${change.runId}`, kind: "changes", change,
      order: change.afterMessageIndex + .5, revision: 0, sessionId, runId: change.runId,
      createdAt: change.timestamp, updatedAt: change.timestamp });
  }
  return createTimelineState(items.sort((left, right) => left.order - right.order));
}

export function reduceRuntimeEvent(state: TimelineState, event: RuntimeEvent): TimelineState {
  return reduceRuntimeEventBatch(state, [event]);
}

/**
 * Reduces all runtime events collected for one render frame.
 *
 * text_delta/thinking_delta events are accumulated by resolved message id and
 * written once at the end of the batch. Delta order is retained inside each
 * stream, while non-delta lifecycle events are still observed in input order.
 */
export function reduceRuntimeEventBatch(
  state: TimelineState,
  events: readonly RuntimeEvent[],
): TimelineState {
  if (events.length === 0) return state;

  const entities: Record<string, TimelineItem> = { ...state.entities };
  let orderedIds: string[] | undefined;
  const activeMessageIdsByRun: Record<string, string> = { ...state.activeMessageIdsByRun };
  const messageIdsByRoute: Record<string, string> = { ...state.messageIdsByRoute };
  const activeToolIdsByCall: Record<string, string> = { ...state.activeToolIdsByCall };
  const initialUserMatchedByRun: Record<string, boolean> = { ...state.initialUserMatchedByRun };
  let activeCompactionId = state.activeCompactionId;
  let lastOrder = state.lastOrder;
  let assistantSequence = state.assistantSequence;
  let running = state.running;
  let lastError = state.lastError;
  let changed = false;
  const pendingDeltas = new Map<string, MessageDeltaPatch>();
  const pendingToolUpdates = new Map<string, ToolUpdatePatch>();

  const nextOrder = (): number => {
    lastOrder += 1;
    return lastOrder;
  };

  const insert = (item: TimelineItem): void => {
    if (!(item.id in entities)) (orderedIds ??= [...state.orderedIds]).push(item.id);
    entities[item.id] = item;
    changed = true;
  };

  const remove = (id: string): void => {
    if (!(id in entities)) return;
    delete entities[id];
    orderedIds = (orderedIds ?? state.orderedIds).filter((candidate) => candidate !== id);
    pendingDeltas.delete(id);
    pendingToolUpdates.delete(id);
    changed = true;
  };

  const applyPendingDelta = (id: string): void => {
    const patch = pendingDeltas.get(id);
    if (!patch) return;
    pendingDeltas.delete(id);
    const item = entities[id];
    if (!item || item.kind !== "message") return;
    entities[id] = {
      ...item,
      text: item.text + patch.text,
      thinking: item.thinking + patch.thinking,
      revision: item.revision + 1,
      updatedAt: patch.timestamp,
      lastSeq: patch.seq,
    };
    changed = true;
  };

  const applyPendingToolUpdate = (id: string): void => {
    const patch = pendingToolUpdates.get(id);
    if (!patch) return;
    pendingToolUpdates.delete(id);
    const item = entities[id];
    if (!item || item.kind !== "tool") return;
    entities[id] = {
      ...item,
      result: patch.result,
      status: "running",
      revision: item.revision + 1,
      updatedAt: patch.timestamp,
      lastSeq: patch.seq,
    };
    changed = true;
  };

  const clearMessageRoutes = (runKey: string, itemId?: string): void => {
    if (activeMessageIdsByRun[runKey] && (!itemId || activeMessageIdsByRun[runKey] === itemId)) {
      delete activeMessageIdsByRun[runKey];
      changed = true;
    }
    for (const [route, routedId] of Object.entries(messageIdsByRoute)) {
      const shouldDelete = itemId
        ? routedId === itemId
        : route.startsWith(`${encodeURIComponent(runKey)}|`);
      if (shouldDelete) {
        delete messageIdsByRoute[route];
        changed = true;
      }
    }
  };

  const clearToolRoutes = (runKey: string): void => {
    const prefix = `${encodeURIComponent(runKey)}|`;
    for (const route of Object.keys(activeToolIdsByCall)) {
      if (route.startsWith(prefix)) {
        delete activeToolIdsByCall[route];
        changed = true;
      }
    }
  };

  const resolveActiveToolId = (
    runKey: string,
    toolCallId: string,
    assistantEntryId: string | undefined,
  ): string | undefined => {
    const routed = activeToolIdsByCall[toolRoute(runKey, toolCallId)];
    if (assistantEntryId) {
      const matched = findToolByEntry(entities, toolCallId, assistantEntryId);
      if (matched) return matched.id;
      const routedItem = routed ? entities[routed] : undefined;
      if (routedItem?.kind === "tool" && !toolAssistantEntryId(routedItem)) return routedItem.id;
      return scopedToolItemId(toolCallId, assistantEntryId);
    }
    if (routed && entities[routed]?.kind === "tool") return routed;
    const legacy = toolItemId(toolCallId);
    return entities[legacy]?.kind === "tool" ? legacy : undefined;
  };

  for (const envelope of events) {
    const { type, payload } = envelope.event;
    const runKey = runtimeRunKey(envelope);

    if (type === "workbench.turnChanged") {
      const change = payload.change as TurnChangesSummary | undefined;
      if (!change || change.runId !== envelope.runId || !Array.isArray(change.files) || !change.files.length) continue;
      const id = `changes:${change.runId}`;
      if (!entities[id]) insert({ id, kind: "changes", change, order: nextOrder(), revision: 0,
        sessionId: envelope.sessionId, runId: envelope.runId, createdAt: envelope.timestamp,
        updatedAt: envelope.timestamp, lastSeq: envelope.seq });
      continue;
    }

    if (type === "run.started") {
      // Admission is authoritative: rejected requests never become sent messages.
      // The stable run key also makes duplicate start notifications idempotent.
      const rawText = typeof payload.text === "string" ? payload.text : "";
      const text = rawText
        ? normalizeUserDisplayText(rawText, payload.planExecution === true ? "plan_execution" : "prompt")
        : "";
      const files = attachmentMetadata(payload.files);
      const images: ImageAttachmentPayload[] = Array.isArray(payload.images)
        ? payload.images.flatMap((image) => {
          if (!image || typeof image !== "object") return [];
          const block = image as Record<string, unknown>;
          return typeof block.data === "string" && typeof block.mime_type === "string"
            ? [{ data: block.data, mime_type: block.mime_type }] : [];
        }) : [];
      const id = `user:${encodeURIComponent(runKey)}`;
      if ((text || images.length || files.length) && !entities[id]) {
        insert({ id, kind: "message", order: nextOrder(), revision: 0,
          sessionId: envelope.sessionId, runId: envelope.runId,
          createdAt: envelope.timestamp, updatedAt: envelope.timestamp, lastSeq: envelope.seq,
          role: "user", text, thinking: "", ...(images.length ? { images } : {}), ...(files.length ? { files } : {}) });
      }
      if (!running) {
        running = true;
        changed = true;
      }
      continue;
    }
    if (type === "run.completed" || type === "run.cancelled" || type === "run.failed") {
      const terminalStatus = type === "run.completed"
        ? "end_turn"
        : type === "run.cancelled"
          ? "cancelled"
          : "error";

      for (const [id, item] of Object.entries(entities)) {
        if (item.sessionId !== envelope.sessionId || item.runId !== envelope.runId) continue;

        if (item.kind === "tool" && isToolActive(item.status)) {
          pendingToolUpdates.delete(id);
          entities[id] = {
            ...item,
            approval: undefined,
            status: "uncertain",
            result: item.result ?? "运行已结束，但未收到工具终态。",
            revision: item.revision + 1,
            updatedAt: envelope.timestamp,
            lastSeq: envelope.seq,
          };
          changed = true;
          continue;
        }

        if (item.kind === "message" && item.role === "assistant" && item.status === "streaming") {
          applyPendingDelta(id);
          const current = entities[id];
          if (!current || current.kind !== "message") continue;
          if (!current.text && !current.thinking && !current.images?.length && !current.files?.length) {
            remove(id);
          } else {
            entities[id] = {
              ...current,
              status: terminalStatus,
              revision: current.revision + 1,
              updatedAt: envelope.timestamp,
              lastSeq: envelope.seq,
            };
            changed = true;
          }
        }
      }
      if (running) {
        running = false;
        changed = true;
      }
      if (initialUserMatchedByRun[runKey]) {
        delete initialUserMatchedByRun[runKey];
        changed = true;
      }
      clearMessageRoutes(runKey);
      clearToolRoutes(runKey);
      if (type === "run.failed") {
        const error = String(payload.message ?? "运行失败");
        if (lastError !== error) {
          lastError = error;
          changed = true;
        }
      }
      continue;
    }
    if (type === "message_start") {
      const raw = agentMessage(payload.message);
      if (raw?.role !== "assistant") continue;
      const protocolMessageId = protocolMessageIdFromPayload(payload);
      const existingId = protocolMessageId
        ? messageIdsByRoute[messageRoute(runKey, protocolMessageId)]
        : undefined;
      if (existingId) applyPendingDelta(existingId);

      assistantSequence += 1;
      const id = existingId ?? (protocolMessageId
        ? `message:${encodeURIComponent(runKey)}:${encodeURIComponent(protocolMessageId)}`
        : `${runKey}-assistant-${assistantSequence}`);
      const existing = entities[id];
      const order = existing?.order ?? nextOrder();
      const createdAt = existing?.createdAt ?? envelope.timestamp;
      insert({
        id,
        kind: "message",
        order,
        revision: existing ? existing.revision + 1 : 0,
        sessionId: envelope.sessionId,
        runId: envelope.runId,
        createdAt,
        updatedAt: envelope.timestamp,
        lastSeq: envelope.seq,
        role: "assistant",
        text: "",
        thinking: "",
        status: "streaming",
        messageId: protocolMessageId,
      });
      activeMessageIdsByRun[runKey] = id;
      if (protocolMessageId) messageIdsByRoute[messageRoute(runKey, protocolMessageId)] = id;
      continue;
    }
    if (type === "message_update") {
      const kind = String(payload.kind ?? "");
      if (kind !== "text_delta" && kind !== "thinking_delta") continue;
      const delta = typeof payload.delta === "string" ? payload.delta : "";
      if (!delta) continue;
      const id = resolveMessageId(
        activeMessageIdsByRun,
        messageIdsByRoute,
        runKey,
        payload,
      );
      if (!id) continue;
      const patch = pendingDeltas.get(id) ?? {
        text: "",
        thinking: "",
        timestamp: envelope.timestamp,
        seq: envelope.seq,
      };
      if (kind === "text_delta") patch.text += delta;
      else patch.thinking += delta;
      patch.timestamp = envelope.timestamp;
      patch.seq = envelope.seq;
      pendingDeltas.set(id, patch);
      continue;
    }
    if (type === "message_end") {
      const raw = agentMessage(payload.message);
      if (!raw) continue;
      if (raw.role === "user") {
        const retryOf = typeof raw.retry_of === "string" ? raw.retry_of.trim() : "";
        if (
          payload.internalRetry === true
          || payload.internal_retry === true
          || retryOf.length > 0
          || raw.source === "internal_retry"
        ) {
          continue;
        }
        const content = normalizeUserMessageForTimeline(raw);
        if (!content) continue;
        const isQueuedDelivery = raw.source === "steer" || raw.source === "follow_up";
        const initialId = `user:${encodeURIComponent(runKey)}`;
        const initialItem = entities[initialId];
        if (
          !isQueuedDelivery
          && initialItem?.kind === "message"
          && initialItem.role === "user"
          && !initialUserMatchedByRun[runKey]
          && initialItem.text === content.text
          && (initialItem.images?.length ?? 0) === (content.images?.length ?? 0)
          && (initialItem.files?.length ?? 0) === (content.files?.length ?? 0)
        ) {
          const hasSubsequentRunActivity = Object.values(entities).some((candidate) => (
            candidate.id !== initialId
            && candidate.sessionId === envelope.sessionId
            && candidate.runId === envelope.runId
            && candidate.order > initialItem.order
          ));
          if (!hasSubsequentRunActivity) {
            initialUserMatchedByRun[runKey] = true;
            changed = true;
            continue;
          }
        }
        const protocolMessageId = protocolMessageIdFromPayload(payload);
        const id = protocolMessageId
          ? `user:${encodeURIComponent(runKey)}:${encodeURIComponent(protocolMessageId)}`
          : `user:${encodeURIComponent(runKey)}:${envelope.seq}`;
        if (entities[id]) continue;
        insert({
          id,
          kind: "message",
          order: nextOrder(),
          revision: 0,
          sessionId: envelope.sessionId,
          runId: envelope.runId,
          createdAt: envelope.timestamp,
          updatedAt: envelope.timestamp,
          lastSeq: envelope.seq,
          role: "user",
          text: content.text,
          thinking: "",
          ...(content.images?.length ? { images: content.images } : {}),
          ...(content.files?.length ? { files: content.files } : {}),
        });
        continue;
      }
      if (raw.role !== "assistant") continue;
      const id = resolveMessageId(
        activeMessageIdsByRun,
        messageIdsByRoute,
        runKey,
        payload,
      );
      if (!id) continue;

      // message_end carries the authoritative full snapshot, so a pending
      // delta patch for the same item is superseded rather than written first.
      pendingDeltas.delete(id);
      const item = entities[id];
      if (!item || item.kind !== "message") continue;
      const content = readAgentMessageContent(raw);
      if (!content.text && !content.thinking && !content.images?.length) {
        remove(id);
      } else {
        entities[id] = {
          ...item,
          ...content,
          status: raw.stop_reason,
          revision: item.revision + 1,
          updatedAt: envelope.timestamp,
          lastSeq: envelope.seq,
        };
        changed = true;
      }
      clearMessageRoutes(runKey, id);
      if (raw.error_message) {
        lastError = raw.error_message;
        changed = true;
      }
      continue;
    }
    if (type === "tool_execution_start") {
      if (payload.tool_name === "request_user_input") continue;
      const toolCallId = nonEmptyString(payload.tool_call_id);
      if (!toolCallId) continue;
      const assistantEntryId = payloadAssistantEntryId(payload);
      const route = toolRoute(runKey, toolCallId);
      let id: string;
      let order: number | undefined;
      if (assistantEntryId) {
        id = findToolByEntry(entities, toolCallId, assistantEntryId)?.id
          ?? scopedToolItemId(toolCallId, assistantEntryId);
      } else {
        const routedId = activeToolIdsByCall[route];
        const routed = routedId ? entities[routedId] : undefined;
        if (routed?.kind === "tool" && isToolActive(routed.status)) {
          id = routed.id;
        } else {
          order = nextOrder();
          id = `${toolItemId(toolCallId)}@live:${encodeURIComponent(runKey)}:${order}`;
        }
      }
      const existing = entities[id];
      const existingTool = existing?.kind === "tool" ? existing : undefined;
      const resolvedEntryId = assistantEntryId ?? existingTool?.assistantEntryId;
      insert({
        id,
        kind: "tool",
        order: existingTool?.order ?? order ?? nextOrder(),
        revision: existingTool ? existingTool.revision + 1 : 0,
        sessionId: envelope.sessionId,
        runId: envelope.runId,
        createdAt: existingTool?.createdAt ?? envelope.timestamp,
        updatedAt: envelope.timestamp,
        lastSeq: envelope.seq,
        toolCallId,
        ...(resolvedEntryId ? { assistantEntryId: resolvedEntryId } : {}),
        name: String(payload.tool_name ?? ""),
        args: payload.args,
        result: existingTool?.result,
        status: payload.status === "pending" ? "pending" : "running",
        approval: existingTool?.approval,
      });
      if (activeToolIdsByCall[route] !== id) {
        activeToolIdsByCall[route] = id;
        changed = true;
      }
      continue;
    }
    if (type === "tool_execution_running") {
      const toolCallId = nonEmptyString(payload.tool_call_id);
      if (!toolCallId) continue;
      const id = resolveActiveToolId(runKey, toolCallId, payloadAssistantEntryId(payload));
      const item = id ? entities[id] : undefined;
      if (item?.kind === "tool" && isToolActive(item.status)) {
        entities[item.id] = { ...item, status: "running", approval: undefined,
          revision: item.revision + 1, updatedAt: envelope.timestamp, lastSeq: envelope.seq };
        changed = true;
      }
      continue;
    }
    if (type === "tool_execution_update") {
      if (payload.tool_name === "request_user_input") continue;
      const toolCallId = nonEmptyString(payload.tool_call_id);
      if (!toolCallId) continue;
      const id = resolveActiveToolId(runKey, toolCallId, payloadAssistantEntryId(payload));
      const item = id ? entities[id] : undefined;
      if (!item || item.kind !== "tool" || !isToolActive(item.status)) continue;
      pendingToolUpdates.set(item.id, {
        result: payload.partial_result,
        timestamp: envelope.timestamp,
        seq: envelope.seq,
      });
      continue;
    }
    if (type === "edit_recovery_updated" && Array.isArray(payload.results)) {
      for (const result of payload.results as AgentMessage[]) {
        const entry = resultAssistantEntryId(result);
        const callId = nonEmptyString(result.tool_call_id);
        if (!entry || !callId) continue;
        const card = findToolByEntry(entities, callId, entry);
        if (!card) continue;
        entities[card.id] = {
          ...card,
          assistantEntryId: entry,
          result,
          status: projectToolStatus(result.status, Boolean(result.is_error)),
          approval: undefined,
          revision: card.revision + 1,
          updatedAt: envelope.timestamp,
          lastSeq: envelope.seq,
        };
        changed = true;
      }
      continue;
    }
    if (type === "tool_execution_end") {
      if (payload.tool_name === "request_user_input") continue;
      const toolCallId = nonEmptyString(payload.tool_call_id);
      if (!toolCallId) continue;
      const assistantEntryId = payloadAssistantEntryId(payload);
      const id = resolveActiveToolId(runKey, toolCallId, assistantEntryId);
      if (!id) continue;
      // The final result is authoritative when an update and end event arrive
      // in the same animation frame.
      pendingToolUpdates.delete(id);
      const item = entities[id];
      if (!item || item.kind !== "tool") continue;
      const resolvedEntryId = assistantEntryId ?? item.assistantEntryId;
      entities[id] = {
        ...item,
        ...(resolvedEntryId ? { assistantEntryId: resolvedEntryId } : {}),
        approval: undefined,
        result: payload.result,
        status: projectToolStatus(payload.status, Boolean(payload.is_error)),
        revision: item.revision + 1,
        updatedAt: envelope.timestamp,
        lastSeq: envelope.seq,
      };
      const route = toolRoute(runKey, toolCallId);
      if (activeToolIdsByCall[route] === id) {
        delete activeToolIdsByCall[route];
      }
      changed = true;
      continue;
    }
    if (type === "approval.requested") {
      const approval = approvalFromPayload(payload);
      if (!approval) continue;
      const assistantEntryId = payloadAssistantEntryId(payload);
      const route = toolRoute(runKey, approval.toolCallId);
      let id: string;
      let order: number | undefined;
      if (assistantEntryId) {
        id = findToolByEntry(entities, approval.toolCallId, assistantEntryId)?.id
          ?? scopedToolItemId(approval.toolCallId, assistantEntryId);
      } else {
        const routedId = activeToolIdsByCall[route];
        const routed = routedId ? entities[routedId] : undefined;
        if (routed?.kind === "tool" && isToolActive(routed.status)) {
          id = routed.id;
        } else {
          order = nextOrder();
          id = `${toolItemId(approval.toolCallId)}@live:${encodeURIComponent(runKey)}:${order}`;
        }
      }
      const existing = entities[id];
      const existingTool = existing?.kind === "tool" ? existing : undefined;
      const resolvedEntryId = assistantEntryId ?? existingTool?.assistantEntryId;
      insert({
        id,
        kind: "tool",
        order: existingTool?.order ?? order ?? nextOrder(),
        revision: existingTool ? existingTool.revision + 1 : 0,
        sessionId: envelope.sessionId,
        runId: existingTool ? existingTool.runId : envelope.runId,
        createdAt: existingTool?.createdAt ?? envelope.timestamp,
        updatedAt: envelope.timestamp,
        lastSeq: envelope.seq,
        toolCallId: approval.toolCallId,
        ...(resolvedEntryId ? { assistantEntryId: resolvedEntryId } : {}),
        name: approval.toolName,
        args: approval.args,
        result: existingTool?.result,
        status: "approval",
        approval,
      });
      if ((envelope.runId !== null || !assistantEntryId) && activeToolIdsByCall[route] !== id) {
        activeToolIdsByCall[route] = id;
        changed = true;
      }
      continue;
    }
    if (type === "approval.expired") {
      const toolCallId = nonEmptyString(payload.toolCallId);
      if (!toolCallId) continue;
      const approvalId = nonEmptyString(payload.approvalId);
      const byApproval = approvalId
        ? Object.values(entities).find((candidate): candidate is TimelineToolItem => (
          candidate.kind === "tool"
          && candidate.toolCallId === toolCallId
          && candidate.approval?.approvalId === approvalId
        ))
        : undefined;
      const fallbackId = byApproval
        ? undefined
        : resolveActiveToolId(runKey, toolCallId, payloadAssistantEntryId(payload));
      const item = byApproval ?? (fallbackId ? entities[fallbackId] : undefined);
      if (!item || item.kind !== "tool") continue;
      entities[item.id] = {
        ...item,
        approval: undefined,
        result: "工具审批已超时",
        status: "timed_out",
        revision: item.revision + 1,
        updatedAt: envelope.timestamp,
        lastSeq: envelope.seq,
      };
      const route = toolRoute(runKey, toolCallId);
      if (activeToolIdsByCall[route] === item.id) {
        delete activeToolIdsByCall[route];
      }
      changed = true;
      continue;
    }
    if (type === "compaction_start") {
      if (activeCompactionId) continue;
      const order = nextOrder();
      const id = `compaction-${envelope.timestamp}-${order}`;
      activeCompactionId = id;
      insert({
        id,
        kind: "compaction",
        order,
        revision: 0,
        sessionId: envelope.sessionId,
        runId: envelope.runId,
        createdAt: envelope.timestamp,
        updatedAt: envelope.timestamp,
        lastSeq: envelope.seq,
        status: "running",
        reason: String(payload.reason ?? "automatic"),
        summary: "",
      });
      continue;
    }
    if (type === "compaction_end") {
      if (!activeCompactionId) continue;
      const item = entities[activeCompactionId];
      if (!item || item.kind !== "compaction") {
        activeCompactionId = null;
        changed = true;
        continue;
      }
      const error = typeof payload.error === "string" && payload.error.length > 0
        ? payload.error
        : undefined;
      const status: Exclude<TimelineCompactionStatus, "running" | "skipped"> = error
        ? "failed"
        : payload.aborted ? "aborted" : "completed";
      entities[item.id] = {
        ...item,
        status,
        reason: String(payload.reason ?? item.reason),
        summary: String(payload.summary_preview ?? item.summary),
        detail: error,
        revision: item.revision + 1,
        updatedAt: envelope.timestamp,
        lastSeq: envelope.seq,
      };
      activeCompactionId = null;
      changed = true;
    }
  }

  // A message receives one entity replacement for all deltas in this batch.
  for (const id of pendingDeltas.keys()) applyPendingDelta(id);
  // Partial tool results are snapshots; only the latest snapshot in a frame is
  // committed, avoiding a React update for every stdout/progress event.
  for (const id of pendingToolUpdates.keys()) applyPendingToolUpdate(id);

  if (!changed) return state;
  return {
    entities,
    orderedIds: orderedIds ?? state.orderedIds,
    activeMessageIdsByRun,
    messageIdsByRoute,
    activeToolIdsByCall,
    initialUserMatchedByRun,
    activeCompactionId,
    lastOrder,
    assistantSequence,
    running,
    lastError,
  };
}

function runtimeRunKey(event: RuntimeEvent): string {
  if (event.runId) return event.runId;
  if (event.sessionId) return `session:${event.sessionId}`;
  return "unscoped";
}

function protocolMessageIdFromPayload(payload: Record<string, unknown>): string | undefined {
  const direct = nonEmptyString(payload.messageId) ?? nonEmptyString(payload.message_id);
  if (direct) return direct;
  const message = payload.message;
  if (!message || typeof message !== "object" || Array.isArray(message)) return undefined;
  const record = message as Record<string, unknown>;
  return nonEmptyString(record.messageId)
    ?? nonEmptyString(record.message_id)
    ?? nonEmptyString(record.id);
}

function messageRoute(runKey: string, messageId: string): string {
  return `${encodeURIComponent(runKey)}|${encodeURIComponent(messageId)}`;
}

function resolveMessageId(
  activeMessageIdsByRun: Readonly<Record<string, string>>,
  messageIdsByRoute: Readonly<Record<string, string>>,
  runKey: string,
  payload: Record<string, unknown>,
): string | undefined {
  const protocolMessageId = protocolMessageIdFromPayload(payload);
  if (protocolMessageId) {
    return messageIdsByRoute[messageRoute(runKey, protocolMessageId)];
  }
  return activeMessageIdsByRun[runKey];
}

function toolItemId(toolCallId: string): string {
  return `tool:${encodeURIComponent(toolCallId)}`;
}

function scopedToolItemId(toolCallId: string, assistantEntryId: string): string {
  return `${toolItemId(toolCallId)}@entry:${encodeURIComponent(assistantEntryId)}`;
}

function toolRoute(runKey: string, toolCallId: string): string {
  return `${encodeURIComponent(runKey)}|${encodeURIComponent(toolCallId)}`;
}

function payloadAssistantEntryId(payload: Record<string, unknown>): string | undefined {
  return nonEmptyString(payload.assistantEntryId) ?? nonEmptyString(payload.assistant_entry_id);
}

function resultAssistantEntryId(result: unknown): string | undefined {
  if (!result || typeof result !== "object" || Array.isArray(result)) return undefined;
  const details = (result as { details?: unknown }).details;
  if (!details || typeof details !== "object" || Array.isArray(details)) return undefined;
  return nonEmptyString((details as { assistantEntryId?: unknown }).assistantEntryId);
}

function toolAssistantEntryId(item: TimelineToolItem): string | undefined {
  return item.assistantEntryId ?? resultAssistantEntryId(item.result);
}

function findToolByEntry(
  entities: Readonly<Record<string, TimelineItem>>,
  toolCallId: string,
  assistantEntryId: string,
): TimelineToolItem | undefined {
  const direct = entities[scopedToolItemId(toolCallId, assistantEntryId)];
  if (direct?.kind === "tool") return direct;
  return Object.values(entities).find(
    (item): item is TimelineToolItem => item.kind === "tool"
      && item.toolCallId === toolCallId
      && toolAssistantEntryId(item) === assistantEntryId,
  );
}

function agentMessage(value: unknown): AgentMessage | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const message = value as Partial<AgentMessage>;
  if (typeof message.role !== "string") return undefined;
  if (typeof message.content !== "string" && !Array.isArray(message.content)) return undefined;
  return message as AgentMessage;
}

function approvalFromPayload(payload: Record<string, unknown>): TimelineApproval | undefined {
  const approvalId = nonEmptyString(payload.approvalId);
  const toolCallId = nonEmptyString(payload.toolCallId);
  const toolName = nonEmptyString(payload.toolName);
  if (!approvalId || !toolCallId || !toolName) return undefined;
  return { approvalId, toolCallId, toolName, args: payload.args };
}

function nonEmptyString(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined;
}
