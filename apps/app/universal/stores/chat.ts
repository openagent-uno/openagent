/**
 * Chat state: multiple sessions, messages, processing status.
 */

import { create } from 'zustand';
import { discardDraftFiles } from './attachmentDrafts';
import { forgetInterrupted, isLocalDraft, markLocalDraft, reconcileInterrupted, rememberInterrupted } from './interruptedSends';
import { resetSessionReadAccess, sessionIsRevoked, sessionReadGuard } from './sessionReadAccess';
import { hasTerminalReply, isFailureReply, mergeOutboundTranscript, mergeSharedTranscript, reconcileSharedReplies, replySegments } from '../../common/shared-transcript';
import {
  toolPhase,
  toolDisplay,
  isSubAgentSessionId,
  isHiddenChildSession,
  subAgentParentId,
  runLaunchTarget,
  runTargetForChildSession,
  type Attachment,
  type ChatMessage,
  type ChatSession,
  type CompactionInfo,
  type ServerMessage,
  type SessionContext,
  type ToolInfo,
} from '../../common/types';
import type { SessionEntry } from '../services/api';
import type { SessionMessage, SessionMessagePage, ToolInvocationDetail } from '../../common/unified-history';
import { normalizeAttachmentRefs, normalizeMessageContent, normalizeMessageParts } from '../../common/ui-views';
import type { OpenAgentWS } from '../services/ws';
import { attachmentKey, attachmentsForSend } from '../../common/attachments';
import { isAutomaticSessionTitle, sessionTitleFromPrompt } from '../../common/session-title';
import {
  clipLoadedRanges,
  hasHistoryBefore,
  hasUnloadedTail,
  mergeLoadedRanges,
  pageLoadedRange,
  type LoadedRange,
} from '../../common/transcript-window';
import {
  toolInfoFromInvocationDetail,
  toolInfoFromSummary,
} from '../../common/tool-presentation';
import {
  deleteSession as deleteSessionApi,
  fetchSessionRuns,
  getSessionContext,
  listSessionMessages,
  runMsgToChat,
  updateSessionMetadata,
} from '../services/api';

export type SessionHistoryMode = 'unknown' | 'legacy' | 'v2';
const SESSION_MESSAGE_PAGE_SIZE = 60;
/** Messages fetched before/after the target when jumping to an unloaded one. */
const JUMP_CONTEXT_BEFORE = 20;
const JUMP_CONTEXT_AFTER = 40;
/** In-flight transcript page loads keyed by session, anchor and direction. */
const transcriptPageLoads = new Map<string, { request: Promise<void>; authorized: () => boolean }>();
const latestReconciliation = new Map<string, symbol>();
type TailRead = { request: Promise<LoadedTranscript | undefined>; authorized: () => boolean; superseded?: boolean };
const tailTranscriptLoads = new Map<string, TailRead>();

let nextMsgId = 1;
const genId = () => `msg-${nextMsgId++}-${Date.now()}`;

function transcriptAfter(anchor: SessionMessage): ChatMessage[] | undefined {
  if (!anchor.run_id || (anchor.role !== 'user' && anchor.role !== 'tool')
    || !Array.isArray(anchor.transcript_after)) return;
  const ids = new Set([anchor.id]);
  const rows: ChatMessage[] = [];
  for (const row of anchor.transcript_after) {
    if (!row || row.session_id !== anchor.session_id || row.run_id !== anchor.run_id
        || row.ordinal !== anchor.ordinal || !row.id || ids.has(row.id)) continue;
    const base = { id: row.id, providerRunId: anchor.run_id, ordinal: anchor.ordinal, pageAnchorId: anchor.id,
      timestamp: Date.parse(row.created_at) || Date.parse(anchor.created_at) || 0, durableStatus: row.status };
    if (row.role === 'tool') {
      const info = toolInfoFromSummary(row.tool_summary);
      if (!info) continue;
      rows.push({ ...base, role: 'tool', text: '',
        toolInfo: { ...info, tool_invocation_id: undefined, details_deferred: false } });
    } else if (row.role === 'assistant') {
      // Only a published, nonempty fragment can precede another tool.
      // Empty text is meaningful solely on the turn's terminal outcome.
      const fragment = row.status === 'complete' && row.completeness === 'partial'
        && typeof row.text === 'string' && row.text.trim().length > 0;
      if (!fragment && !['interrupted', 'cancelled', 'failed'].includes(row.status)) continue;
      rows.push({ ...base, role: 'assistant', completeness: row.completeness,
        text: typeof row.text === 'string' ? row.text : '' });
    }
    ids.add(row.id);
  }
  return rows.length ? rows : undefined;
}

function canonicalMessageToChat(message: SessionMessage): ChatMessage {
  // Feed the server payload straight through the canonical normalizer so
  // additive CAS metadata is never lost while projecting history into chat.
  const attachments = normalizedAttachments(message.attachments);
  const parsedTimestamp = Date.parse(message.created_at);
  const segment = message.transcript_segment;
  return {
    id: message.id,
    providerRunId: message.run_id || undefined,
    model: message.model || undefined,
    role: message.role,
    text: message.text,
    transcriptAfter: transcriptAfter(message),
    transcriptSegment: segment && typeof segment.text === 'string' && Array.isArray(segment.parts)
      ? { text: segment.text, parts: normalizeMessageParts(segment.parts, segment.text) } : undefined,
    // Never manufacture a current time for an old/malformed row. The shared
    // transcript renderer intentionally hides metadata when no real timestamp
    // exists.
    timestamp: Number.isFinite(parsedTimestamp) && parsedTimestamp > 0 ? parsedTimestamp : 0,
    ordinal: message.ordinal,
    durableStatus: message.status,
    completeness: message.completeness,
    toolInvocationId: message.tool_invocation_id || undefined,
    toolInfo: message.role === 'tool'
      ? toolInfoFromSummary(message.tool_summary, message.tool_invocation_id || undefined)
      : undefined,
    streaming: message.status === 'streaming',
    author: {
      kind: message.author.kind === 'user' ? 'human' : 'agent',
      handle: message.author.handle || undefined,
      display: message.author.display || undefined,
    },
    attachments,
    parts: normalizeMessageContent(message.parts, message.artifacts, message.text, attachments ?? []),
  };
}

function normalizedAttachments(raw: unknown): Attachment[] | undefined {
  const attachments = normalizeAttachmentRefs(raw);
  return attachments.length ? attachments : undefined;
}

/** A newly revised or unsegmented turn must not keep prose from a previous
 * version on tool rows that were fetched on a different page. */
function reconcileCachedLayout(cached: readonly ChatMessage[], page: readonly ChatMessage[]): readonly ChatMessage[] {
  const annotated = new Set(cached.filter(m => m.transcriptSegment).map(m => m.id));
  // A newly encountered tool can legitimately have no narration. Only a
  // canonical answer or a changed annotation on the same row invalidates it.
  const unsegmented = new Set(page.filter(m => m.providerRunId && !m.transcriptSegment
    && (m.role === 'assistant' || annotated.has(m.id))).map(m => m.providerRunId));
  return unsegmented.size ? cached.map(m => m.transcriptSegment && unsegmented.has(m.providerRunId)
    ? { ...m, transcriptSegment: undefined, toolPosition: undefined } : m) : cached;
}

type LoadedTranscript =
  | { kind: 'v2'; page: SessionMessagePage }
  | { kind: 'legacy'; messages: ChatMessage[] };

type TranscriptWindow = NonNullable<ChatSession['messageWindow']>;

function compareTranscriptRevision(left: string, right: string): number {
  if (left === right) return 0;
  // The current gateway serializes an SQLite integer. Keep full precision
  // and accept nonnumeric opaque revisions from compatible servers.
  if (!/^\d+$/.test(left) || !/^\d+$/.test(right)) return 0;
  const a = BigInt(left);
  const b = BigInt(right);
  return a === b ? 0 : a < b ? -1 : 1;
}

function containsOrdinal(range: LoadedRange, ordinal?: number): boolean {
  return ordinal != null && (range.start == null || ordinal >= range.start)
    && (range.end == null || ordinal <= range.end);
}

/** Every history read, including search anchors, can overlap an observed
 * turn. Reapply the same projection once, with server ordinals authoritative
 * and commands inserted by time between those ordinals. */
function projectHistory(session: ChatSession, rows: ChatMessage[]) {
  const commands = session.commandSnapshot;
  const snapshot = session.sharedSnapshot;
  const withCommands = commands?.turns.length ? mergeSharedTranscript(rows, commands) : rows;
  return snapshot?.turns.length ? mergeSharedTranscript(withCommands, snapshot) : withCommands;
}

/** A page can extend the known transcript without replacing stronger
 * evidence about a row, a redaction, or the tail of the same conversation. */
function mergeCanonicalPage(
  session: ChatSession, page: SessionMessagePage, tool?: ToolInvocationDetail, windowAtRequest?: TranscriptWindow | null,
) {
  const current = session.messageWindow;
  const order = current ? compareTranscriptRevision(page.revision, current.revision) : 1;
  const preferCached = order < 0 || (order === 0 && windowAtRequest !== undefined
    && windowAtRequest !== (current ?? null));
  const previous = session.messages;
  const priorById = new Map(previous.map(message => [message.id, message]));
  const first = previous.find(message => message.ordinal != null)?.ordinal;
  const last = previous.findLast(message => message.ordinal != null)?.ordinal;
  const incoming = page.messages.map(canonicalMessageToChat);
  const pageFirst = incoming[0]?.ordinal;
  const pageLast = incoming.at(-1)?.ordinal;
  const range = pageLoadedRange(page);
  const covered = order < 0 ? session.loadedRanges ?? []
    : preferCached ? clipLoadedRanges(session.loadedRanges, last ?? null) : [];

  const eligible = preferCached ? incoming.filter(message =>
    !priorById.has(message.id) && !covered.some(item => containsOrdinal(item, message.ordinal))) : incoming;
  // Interleaved prose belongs to a particular version of the complete
  // answer. If the page demonstrates a conflicting version at an overlap,
  // keep the latest full canonical answer and omit fragments of that draft.
  const revisedRuns = new Set<string>();
  if (preferCached && eligible.length) {
    const extendedRuns = new Set(eligible.map(message => message.providerRunId));
    for (const message of incoming) {
      if (!message.providerRunId || !extendedRuns.has(message.providerRunId) || revisedRuns.has(message.providerRunId)) continue;
      const prior = priorById.get(message.id);
      if (prior && (prior.text !== message.text
        || JSON.stringify(prior.transcriptSegment) !== JSON.stringify(message.transcriptSegment))) {
        revisedRuns.add(message.providerRunId);
      }
    }
  }
  const withoutRevisedLayout = (messages: readonly ChatMessage[]) => revisedRuns.size ? messages.map(message =>
    message.transcriptSegment && message.providerRunId && revisedRuns.has(message.providerRunId)
      ? { ...message, transcriptSegment: undefined, toolPosition: undefined } : message) : messages;
  const accepted = preferCached
    ? reconcileCachedLayout(withoutRevisedLayout(eligible), previous.filter(message => message.ordinal != null))
    : eligible;
  const cached = preferCached ? withoutRevisedLayout(previous) : reconcileCachedLayout(previous, accepted).filter(message =>
    !range || !containsOrdinal(range, message.ordinal));
  const byId = new Map(cached.map(message => [message.id, message]));
  for (const message of accepted) {
    const prior = priorById.get(message.id);
    byId.set(message.id, { ...prior, ...message, toolInfo: message.toolInfo || prior?.toolInfo });
  }
  if (tool && !preferCached) {
    const match = incoming.find(message => message.id === tool.message_id || message.toolInvocationId === tool.id);
    const existing = match && byId.get(match.id);
    const detail = toolInfoFromInvocationDetail(tool);
    if (existing && detail) {
      byId.set(existing.id, { ...existing, role: 'tool', toolInvocationId: tool.id, toolInfo: detail });
    }
  }
  const all = [...byId.values()];
  const ordered = mergeOutboundTranscript(
    all.filter(m => m.ordinal != null).sort((a, b) => a.ordinal! - b.ordinal!),
    all.filter(m => m.ordinal == null),
  );
  const messages = projectHistory(session, reconcileSharedReplies([], ordered));
  // An older claim about reaching the live tail applies only to the rows it
  // actually fetched. Otherwise it could bridge a gap to a newer tail.
  const boundedRange = order < 0 && range?.end === null && pageLast != null
    ? { ...range, end: pageLast } : range;
  const previousRanges = order > 0 && last != null && pageLast != null && pageLast > last
    ? clipLoadedRanges(session.loadedRanges, last) : session.loadedRanges;
  const loadedRanges = mergeLoadedRanges(previousRanges, boundedRange);
  if (preferCached && !accepted.length && current && session.loadedRanges
      && loadedRanges.length === session.loadedRanges.length
      && loadedRanges.every((item, index) => item.start === session.loadedRanges?.[index].start
        && item.end === session.loadedRanges[index].end)) return undefined;
  const advances = preferCached ? accepted : incoming;
  const growsBefore = first == null || (!preferCached && range?.start === null)
    || (pageFirst != null && pageFirst <= first);
  const newest = advances.at(-1)?.ordinal;
  const growsAfter = last == null || (!preferCached && range?.end === null)
    || (newest != null && (newest > last || (newest === last && !preferCached)));
  return {
    messages,
    loadedRanges,
    messageWindow: {
      revision: preferCached && current ? current.revision : page.revision,
      beforeCursor: growsBefore ? page.before_cursor : current?.beforeCursor ?? null,
      afterCursor: growsAfter ? page.after_cursor : current?.afterCursor ?? null,
      hasMoreBefore: hasHistoryBefore(messages, loadedRanges, page.has_more_before),
      hasMoreAfter: loadedRanges.length ? hasUnloadedTail(loadedRanges) : page.has_more_after,
    },
  };
}


function requestTranscript<T>(load: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      reject(new Error('The conversation is taking too long to load.'));
      controller.abort();
    }, TRANSCRIPT_LOAD_TIMEOUT_MS);
  });
  return Promise.race([load(controller.signal), timeout]).finally(() => {
    if (timer) clearTimeout(timer);
  });
}

async function loadSessionTranscript(
  sessionId: string,
  mode: Exclude<SessionHistoryMode, 'unknown'>,
  fresh = false,
): Promise<LoadedTranscript | undefined> {
  const key = `${mode}:${sessionId}`;
  const running = tailTranscriptLoads.get(key);
  if (running?.authorized()) {
    if (!fresh) return running.request;
    // A read begun before the terminal receipt can only describe the
    // previous turn. Fence initial loads as well as manual refreshes.
    running.superseded = true;
  }
  const authorized = sessionReadGuard(sessionId);
  // Force an independent transport read when an old ACL generation has an
  // identical URL in flight. Single-flight for the current grant stays here.
  const request = requestTranscript<LoadedTranscript>((signal) => mode === 'v2'
    ? listSessionMessages(sessionId, { limit: SESSION_MESSAGE_PAGE_SIZE }, signal)
      .then(page => {
        if (page.session_id !== sessionId) throw new Error('Transcript page belongs to another session');
        return { kind: 'v2', page };
      })
    : fetchSessionRuns(sessionId, undefined, signal)
      .then(rows => ({ kind: 'legacy', messages: (rows || []).map(runMsgToChat) })))
    .then(value => entry.superseded ? undefined : value, error => {
      if (!entry.superseded) throw error;
      return undefined;
    })
    .finally(() => {
      if (tailTranscriptLoads.get(key) === entry) tailTranscriptLoads.delete(key);
    });
  const entry: TailRead = { request, authorized };
  tailTranscriptLoads.set(key, entry);
  return request;
}

function transcriptPatch(
  loaded: LoadedTranscript,
  session: ChatSession,
): Pick<ChatSession, 'messages' | 'messageWindow' | 'localDraft' | 'loadedRanges' | 'lastActiveAt'> {
  const { messages: previous, loadedRanges: previousRanges, messageWindow: previousWindow } = session;
  if (loaded.kind === 'legacy') {
    return {
      ...(loaded.messages.length ? { localDraft: false } : {}),
      messages: projectHistory(session, preserveToolMetadataAcrossReplay(previous, loaded.messages)),
      messageWindow: undefined,
      loadedRanges: undefined,
    };
  }
  const priorById = new Map(previous.map((message) => [message.id, message]));
  const page = loaded.page;
  const projected = page.messages.map((wire) => {
    const message = canonicalMessageToChat(wire);
    const prior = priorById.get(message.id);
    return prior?.toolInfo && !message.toolInfo
      ? { ...message, toolInfo: prior.toolInfo }
      : message;
  });
  // Live optimistic rows use local ids while canonical transcript rows use
  // durable database ids.  Merge the same call by tool_call_id as well, or a
  // post-turn reconcile can erase the trusted execution host even though the
  // user just observed it on the live frame.
  const tail = preserveToolMetadataAcrossReplay([...previous], projected);
  // A tail reload replaces only the rows it covers. Older canonical history
  // the reader already scrolled through stays loaded, and the ranges keep
  // proving which part of it is contiguous with the fresh tail.
  const pageStart = projected.length ? Math.min(...projected.map((m) => m.ordinal ?? Infinity)) : Infinity;
  const kept = page.has_more_before && previousRanges?.length
    ? reconcileCachedLayout(previous, projected).filter((message) => message.ordinal != null && message.ordinal < pageStart)
    : [];
  let previousMax: number | null = null;
  for (const message of previous) {
    if (message.ordinal != null && (previousMax == null || message.ordinal > previousMax)) previousMax = message.ordinal;
  }
  const loadedRanges = mergeLoadedRanges(
    kept.length ? clipLoadedRanges(previousRanges, previousMax) : [],
    pageLoadedRange(page),
  );
  const messages = reconcileSharedReplies(previous, [...kept, ...tail]);
  return {
    localDraft: false,
    messages: projectHistory(session, messages),
    lastActiveAt: Math.max(session.lastActiveAt ?? 0, ...projected.map(m => Math.floor(m.timestamp / 1000))) || undefined,
    loadedRanges,
    messageWindow: {
      revision: page.revision,
      beforeCursor: kept.length ? previousWindow?.beforeCursor ?? null : page.before_cursor,
      afterCursor: page.after_cursor,
      hasMoreBefore: hasHistoryBefore(messages, loadedRanges, page.has_more_before),
      hasMoreAfter: page.has_more_after,
    },
  };
}

/** An anchor can arrive while the latest page is in flight. Apply both
 * against the same revision rules used when an open chat reconnects. */
function applyTailPage(session: ChatSession, loaded: LoadedTranscript, originalWindow: TranscriptWindow | null) {
  const current = session.messageWindow;
  if (loaded.kind === 'v2' && current) {
    const order = compareTranscriptRevision(loaded.page.revision, current.revision);
    if (order < 0 || (order === 0 && originalWindow !== current)) {
      return mergeCanonicalPage(session, loaded.page, undefined, originalWindow);
    }
  }
  return transcriptPatch(loaded, session);
}

// When each session last heard anything at all from the server. Used by
// ``settleStaleTurns`` to tell a turn that is still running apart from one
// that died with the agent — see that action for why the timestamp, and not
// the session listing, is the signal that can answer the question.
const lastFrame = new Map<string, { at: number; type?: ServerMessage['type'] }>();
function noteFrame(sessionId: string | undefined, type?: ServerMessage['type']) {
  if (!sessionId) return;
  const previous = lastFrame.get(sessionId);
  lastFrame.set(sessionId, { at: Date.now(), type });
  return previous?.type;
}

// Infer a child session's label/origin from its id shape, so a stub created
// before any origin-bearing metadata loads (a deep-link, or a live stream
// frame for an unknown session) is tagged correctly — and stays HIDDEN from
// the sidebar (isHiddenChildSession keys off origin). Used by both the
// setActiveSession deep-link path and the handleServerMessage live-stub path
// so they never drift (a scheduler/workflow firing now streams live frames, so
// its stub must be tagged just like a sub-agent's).
function childStubFor(id: string): Pick<ChatSession, 'title'> & Partial<ChatSession> {
  if (isSubAgentSessionId(id)) {
    return { title: 'Sub-agent', origin: 'delegation', parentSessionId: subAgentParentId(id) };
  }
  if (id.startsWith('scheduler:')) return { title: 'Scheduled run', origin: 'scheduler' };
  if (id.startsWith('workflow:')) return { title: 'Workflow run', origin: 'workflow' };
  if (id.startsWith('event:')) return { title: 'Event delivery', origin: 'event' };
  return { title: 'New Chat' };
}

// A detached child run (scheduled firing / workflow node) now broadcasts its
// live frames to EVERY client, each of which lazy-creates a hidden stub for it.
// Those stubs are navigable only from a run screen (which falls back to a DB
// fetch if the stub is gone), so an unbounded pile-up would just leak memory.
// Keep the most-recent N hidden stubs (plus whatever's active); drop the oldest.
const MAX_HIDDEN_STUBS = 40;
function capHiddenStubs(sessions: ChatSession[], activeId: string | null): ChatSession[] {
  const hidden = sessions.filter((s) => isHiddenChildSession(s) && s.id !== activeId);
  if (hidden.length <= MAX_HIDDEN_STUBS) return sessions;
  const drop = new Set(hidden.slice(0, hidden.length - MAX_HIDDEN_STUBS).map((s) => s.id));
  return sessions.filter((s) => !drop.has(s.id));
}

// Flip a RUN-LAUNCH card clickable while its run is still in flight. A
// scheduled/workflow run-now executes in the scheduler loop — a different
// process context than the chat turn that called it — so the server can't
// re-stream the child id onto the in-flight chip the way a (same-context)
// delegation does. But that run DOES broadcast its live frames to every
// client, so the moment we first see a ``scheduler:…``/``workflow:…`` child
// session, we link it back to the matching running run-now chip (by parent
// task/workflow id), giving the card a deep-link target mid-run. No-op for a
// ``::sub::`` delegation (handled server-side) or an autonomous cron fire (no
// in-chat chip to match).
function linkRunNowChip(sessions: ChatSession[], childSid: string): ChatSession[] {
  const target = runTargetForChildSession(childSid);
  if (!target) return sessions;  // not a run-now child (e.g. a sub-agent)
  // Collect every still-in-flight, as-yet-unlinked run-now chip of this kind (a
  // chip that already resolved a runId — from its result or a prior link — has
  // ``t.runId`` set, so it's skipped). We can't just require
  // ``t.parentId === target.parentId``: mid-run a chip's parentId is the tool's
  // ``id_or_name`` argument, and for a WORKFLOW that's usually the NAME, while
  // the child session id embeds the workflow ID — so an equality test never
  // fires for a name-invoked run-now and its card stays unclickable until the
  // run ends. So prefer an exact parentId match (run-now by id — every
  // scheduled task), and otherwise fall back to the UNIQUE in-flight chip of
  // this kind (the name-invoked case). More than one candidate with no exact
  // match is ambiguous — leave it unlinked rather than bind the wrong card.
  const candidates: { si: number; mi: number; exact: boolean }[] = [];
  sessions.forEach((ses, si) => {
    ses.messages.forEach((m, mi) => {
      if (m.role !== 'tool' || !m.toolInfo) return;
      const t = runLaunchTarget(m.toolInfo);
      if (!t || t.kind !== target.kind || t.runId) return;
      candidates.push({ si, mi, exact: t.parentId === target.parentId });
    });
  });
  const exact = candidates.filter((c) => c.exact);
  const pick = exact.length > 0
    ? exact[exact.length - 1]              // most-recent exact id match
    : candidates.length === 1
      ? candidates[0]                      // unique in-flight chip (name-invoked)
      : null;                              // ambiguous (or none) — don't mislink
  if (!pick) return sessions;
  return sessions.map((ses, si) => {
    if (si !== pick.si) return ses;
    const next = [...ses.messages];
    const m = next[pick.mi];
    next[pick.mi] = { ...m, toolInfo: { ...m.toolInfo!, child_session_id: childSid } };
    return { ...ses, messages: next };
  });
}

// Map the child-session linkage the server stamps in metadata onto a
// ChatSession (sidebar origin chip + parent breadcrumb).
function sessionMetaFromEntry(e: SessionEntry): Partial<ChatSession> {
  const origin = (e.origin || 'chat') as ChatSession['origin'];
  return {
    localDraft: false,
    parentSessionId: e.parent_session_id || undefined,
    origin,
    originLabel: e.kind || undefined,
    createdAt: e.created_at ?? undefined,
    model: e.model ?? undefined,
    framework: e.framework ?? undefined,
  };
}

// Token-streaming throttle: coalesce all deltas that land within one
// animation frame into a single store mutation. Without this, a model
// streaming at 200 tok/s triggers ~200 set() calls per second — each
// schedules a re-render of every subscriber. With it we cap mutations
// at ~60/s which is plenty for visual feedback and stays well below
// MessageList memo's effective re-render budget.
const pendingDeltas = new Map<string, string>();
let flushScheduled = false;
function scheduleDeltaFlush(
  apply: (next: Map<string, string>) => void,
) {
  if (flushScheduled) return;
  flushScheduled = true;
  const runFlush = () => {
    flushScheduled = false;
    if (pendingDeltas.size === 0) return;
    const snapshot = new Map(pendingDeltas);
    pendingDeltas.clear();
    apply(snapshot);
  };
  if (typeof requestAnimationFrame !== 'undefined') {
    requestAnimationFrame(runFlush);
  } else {
    setTimeout(runFlush, 16);
  }
}

/** The caller owns this array. Replay and the frame-batched live path use the same reducer. */
function appendAssistantDelta(messages: ChatMessage[], text: string) {
  const last = messages.at(-1);
  if (last?.role === 'assistant' && last.streaming) {
    messages[messages.length - 1] = { ...last, text: last.text + text };
  } else {
    messages.push({ id: genId(), role: 'assistant', text, timestamp: Date.now(), streaming: true });
  }
}

function applyDelta(session: ChatSession, delta: string | undefined, activeId: string | null): ChatSession {
  if (!delta || session.accessRevoked) return session;
  const messages = [...session.messages];
  appendAssistantDelta(messages, delta);
  return { ...session, messages, statusText: undefined, isReasoning: false,
    hasUnread: activeId === session.id ? session.hasUnread : true };
}

function takeDelta(sessionId: string) {
  const text = pendingDeltas.get(sessionId);
  pendingDeltas.delete(sessionId);
  return text;
}

/** A response frame contains the whole answer, including prose before tools.
 * Keep exact published fragments in place and replace a revised draft as a unit. */
function finishNativeResponse(messages: ChatMessage[], frame: Extract<ServerMessage, { type: 'response' }>): ChatMessage[] {
  const tail = messages.at(-1);
  const hasTail = tail?.role === 'assistant' && tail.streaming;
  const prior = hasTail ? messages.slice(0, -1) : [...messages];
  const attachments = normalizedAttachments(frame.attachments);
  const reply: ChatMessage = {
    id: hasTail ? tail.id : genId(), role: 'assistant', timestamp: hasTail ? tail.timestamp : Date.now(),
    text: frame.text, model: frame.model, attachments, streaming: false,
    parts: normalizeMessageContent(frame.parts, frame.artifacts, frame.text, attachments ?? []),
  };
  const start = prior.findLastIndex(m => m.role === 'user' || (m.role === 'assistant' && !m.streaming)) + 1;
  const open = prior.slice(start).filter(m => m.role === 'assistant' && m.streaming);
  if (!open.length) return [...prior, reply];
  const draft = open.map(m => m.text).join('');
  if (reply.text.startsWith(draft)) {
    let offset = 0;
    const ends = open.map(m => (offset += Array.from(m.text).length));
    const segments = replySegments(reply, ends);
    if (segments) {
      const byId = new Map(open.map((row, index) => [row.id, segments[index]]));
      const settled = prior.map(row => byId.has(row.id) ? { ...row, ...byId.get(row.id), streaming: false } : row);
      const suffix = segments[open.length];
      return [...settled, { ...reply, transcriptSegment: { text: suffix.text,
        parts: normalizeMessageParts(suffix.parts, suffix.text, suffix.attachments ?? []) } }];
    }
  }
  return [...prior.filter((row, index) => index < start || row.role !== 'assistant' || !row.streaming), reply];
}

// Native frames have no run ID. Only pair adjacent session-scoped frames,
// never a global error, a prior turn, or an arbitrary historical row.
function appendNativeFailure(messages: ChatMessage[], error: string, followsResponse: boolean): ChatMessage[] {
  const last = messages.at(-1);
  if (followsResponse && last?.streaming === false && !last.sharedTurnId && last.ordinal == null
      && isFailureReply(last, error)) return messages;
  return [...messages, { id: genId(), role: 'assistant', text: `Error: ${error}`, timestamp: Date.now() }];
}

/** Native audio and older gateways can lack a durable run ID. Only the
 * current open input is eligible for replacement. An equal prompt in a
 * completed or earlier turn cannot identify this turn. */
function nativeReplayStart(session: ChatSession, first: ChatMessage) {
  const { messages } = session;
  if (first.role === 'assistant' && first.streaming && session.isProcessing) {
    // Voice snapshots can start directly with the assistant's draft.
    const tail = messages.at(-1);
    if (tail?.role === 'assistant' && tail.streaming && !tail.sharedTurnId && tail.ordinal == null
      && first.text.startsWith(tail.text)) return messages.length - 1;
  }
  const last = messages.findLastIndex(m => m.role === 'user');
  const input = messages[last];
  const open = session.isProcessing && input && !input.sharedTurnId && input.ordinal == null
    && !messages.slice(last + 1).some(hasTerminalReply);
  if (first.nativeTurnId) {
    const known = messages.findLastIndex(m => m.nativeTurnId === first.nativeTurnId);
    if (known >= 0) return known === last && open ? last : 'stale';
  }
  if (!open || first.role !== 'user' || (first.nativeTurnId && input.nativeTurnId)) return -1;
  const matches = (m: ChatMessage) => first.text === m.text
    && (first.author?.kind ?? '') === (m.author?.kind ?? '')
    && (first.author?.handle ?? '') === (m.author?.handle ?? '')
    && attachmentSignature(first.attachments) === attachmentSignature(m.attachments);
  if (matches(input)) return last;
  // A replay of an older unresolved input must not consume the more
  // recent input that superseded it. Stop at the first finished turn.
  if (!first.nativeTurnId) {
    for (let i = last - 1; i >= 0; i--) {
      const row = messages[i];
      if (row.ordinal != null || row.sharedTurnId || hasTerminalReply(row)) break;
      if (row.role === 'user' && matches(row)) return 'stale';
    }
  }
  return -1;
}

function liveSnapshotHasReplayContent(frames: ServerMessage[]): boolean {
  return frames.some((frame) => {
    if (!frame || typeof frame !== 'object') return false;
    if (frame.type === 'context_report' || frame.type === 'reasoning') return false;
    return !!frame.type;
  });
}

function clearLiveFlags(session: ChatSession, contextReport?: SessionContext): ChatSession {
  return {
    ...session,
    messages: session.messages.map((m) =>
      m.role === 'assistant' && m.streaming ? { ...m, streaming: false } : m,
    ),
    isProcessing: false,
    isReasoning: false,
    statusText: undefined,
    contextUsage: contextReport || session.contextUsage,
  };
}

type ToolPhase = ReturnType<typeof toolPhase>;

const TOOL_PHASE_PRECEDENCE: Record<ToolPhase, number> = {
  running: 0,
  completed: 1,
  stopped: 2,
  error: 3,
};

/**
 * Merge a later wire frame without letting an out-of-order, weaker lifecycle
 * state reopen a terminal tool call. Metadata is still additive (for example
 * a late started frame may carry args or execution_host), while error/stopped
 * states remain sticky and may correct an earlier optimistic completion.
 */
function mergeToolLifecycle(existing: ToolInfo, incoming: ToolInfo): ToolInfo {
  const existingPhase = toolPhase(existing);
  const incomingPhase = toolPhase(incoming);
  const merged: ToolInfo = { ...existing, ...incoming };

  if (TOOL_PHASE_PRECEDENCE[incomingPhase] >= TOOL_PHASE_PRECEDENCE[existingPhase]) {
    return merged;
  }

  // These three fields determine toolPhase and the terminal card copy. When
  // the stronger frame omitted one of them, remove the weaker frame's value
  // instead of accidentally manufacturing a contradictory hybrid state.
  for (const key of ['status', 'tool_call_error', 'result'] as const) {
    if (Object.prototype.hasOwnProperty.call(existing, key)) {
      merged[key] = existing[key];
    } else {
      delete merged[key];
    }
  }
  return merged;
}

export function appendOrPatchTool(messages: ChatMessage[], toolInfo: ToolInfo): ChatMessage[] {
  const phase = toolPhase(toolInfo);
  const msgs = [...messages];
  const callId = toolInfo.tool_call_id;
  const childSid = toolInfo.child_session_id;
  // Provider tool-call ids identify an invocation inside a model turn; they
  // are not guaranteed to be unique for the lifetime of a long session.  A
  // new turn may therefore legitimately reuse an old id. Restrict live-frame
  // reconciliation to the open/current turn (everything after its latest
  // user/seed message) so idempotency can never rewrite durable history.
  let currentTurnStart = 0;
  for (let i = msgs.length - 1; i >= 0; i -= 1) {
    if (msgs[i].role !== 'user') continue;
    currentTurnStart = i + 1;
    break;
  }
  const matches = (existing: ToolInfo): boolean => {
    if (callId && existing.tool_call_id) return existing.tool_call_id === callId;
    if (childSid && existing.child_session_id) return existing.child_session_id === childSid;
    return existing.tool_name === toolInfo.tool_name;
  };

  // tool_call_id is the stable identity of one invocation. Patch it for every
  // phase, not just running -> terminal: a gateway retry, reconnect, or an
  // older server that emits both completed and error must still render one
  // card. If an earlier client update already left duplicates in memory,
  // collapse them at the first subsequent frame while keeping the original
  // row/id (and therefore the invocation's place in transcript order).
  if (callId) {
    const indexes: number[] = [];
    for (let i = currentTurnStart; i < msgs.length; i += 1) {
      if (msgs[i].toolInfo?.tool_call_id === callId) indexes.push(i);
    }
    if (indexes.length > 0) {
      const keep = indexes[0];
      let merged = msgs[keep].toolInfo!;
      for (let i = 1; i < indexes.length; i += 1) {
        merged = mergeToolLifecycle(merged, msgs[indexes[i]].toolInfo!);
      }
      merged = mergeToolLifecycle(merged, toolInfo);
      const duplicates = new Set(indexes.slice(1));
      return msgs
        .filter((_, index) => !duplicates.has(index))
        .map((message, index) => (
          index === keep ? { ...message, toolInfo: merged } : message
        ));
    }
  }

  // child_session_id is also a stable identity when a legacy frame omitted a
  // call id. Treat it idempotently, but do not deduplicate by tool name alone:
  // same-name invocations may legitimately execute concurrently.
  if (!callId && childSid) {
    for (let i = msgs.length - 1; i >= currentTurnStart; i--) {
      const existing = msgs[i].toolInfo;
      if (existing?.child_session_id !== childSid) continue;
      msgs[i] = { ...msgs[i], toolInfo: mergeToolLifecycle(existing, toolInfo) };
      return msgs;
    }
  }

  for (let i = msgs.length - 1; i >= currentTurnStart; i--) {
    const existing = msgs[i].toolInfo;
    if (!existing) continue;
    if (phase !== 'running' && matches(existing) && toolPhase(existing) === 'running') {
      // Completion/error frames may be intentionally sparse. Preserve the
      // identity and execution boundary learned from the started frame while
      // letting every field the terminal frame does carry win.
      msgs[i] = { ...msgs[i], toolInfo: mergeToolLifecycle(existing, toolInfo) };
      return msgs;
    }
  }

  const d = toolDisplay(toolInfo);
  msgs.push({
    id: genId(),
    role: 'tool',
    text: phase === 'running'
      ? (d.detail ? `${d.title} ${d.detail}` : d.title)
      : phase === 'error'
        ? `✗ ${toolInfo.tool_name} failed`
        : phase === 'stopped'
          ? `${toolInfo.tool_name} stopped`
        : `✓ ${toolInfo.tool_name} done`,
    timestamp: Date.now(),
    toolInfo,
  });
  return msgs;
}

/**
 * A reconnect snapshot is authoritative for ordering and current values, but
 * older servers and in-flight channel buffers can carry a deliberately sparse
 * terminal tool frame.  Retain trusted metadata already observed on the live
 * frame (most importantly execution_host) while letting every replayed field
 * win.  Match exact call identities first; only use the tool name when the
 * replay itself has no stronger identifier.
 */
export function preserveToolMetadataAcrossReplay(
  previous: ChatMessage[],
  replay: ChatMessage[],
  options: { preserveMessageIds?: boolean } = {},
): ChatMessage[] {
  const claimed = new Set<number>();

  return replay.map((message) => {
    const incoming = message.toolInfo;
    if (!incoming) return message;

    let match = -1;
    for (let i = 0; i < previous.length; i += 1) {
      if (claimed.has(i) || previous[i].providerRunId !== message.providerRunId) continue;
      const prior = previous[i].toolInfo;
      if (!prior) continue;
      if (incoming.tool_call_id) {
        if (prior.tool_call_id === incoming.tool_call_id) {
          match = i;
          break;
        }
        continue;
      }
      if (incoming.child_session_id) {
        if (prior.child_session_id === incoming.child_session_id) {
          match = i;
          break;
        }
        continue;
      }
      if (prior.tool_name === incoming.tool_name) {
        match = i;
        break;
      }
    }

    if (match < 0) return message;
    claimed.add(match);
    return {
      ...message,
      ...(options.preserveMessageIds ? { id: previous[match].id } : {}),
      toolInfo: { ...previous[match].toolInfo!, ...incoming },
    };
  });
}

function liveMessagesFromFrames(
  frames: ServerMessage[],
  active: boolean,
): {
  messages: ChatMessage[];
  isProcessing: boolean;
  isReasoning?: boolean;
  statusText?: string;
} {
  let messages: ChatMessage[] = [];
  let isProcessing = active;
  let isReasoning = false;
  let statusText: string | undefined;

  const pushUser = (text: string, attachments?: Attachment[], author?: ChatMessage['author'], nativeTurnId?: string) => {
    if (!text && !attachments?.length) return;
    const last = messages[messages.length - 1];
    if (nativeTurnId && last?.nativeTurnId === nativeTurnId) return;
    messages.push({
      id: genId(),
      role: 'user',
      text,
      timestamp: Date.now(),
      attachments: attachments && attachments.length ? attachments : undefined,
      nativeTurnId, author,
    });
  };

  for (const [index, frame] of frames.entries()) {
    if (!frame || typeof frame !== 'object') continue;
    if (frame.type === 'text_final') {
      pushUser(frame.text || '', normalizedAttachments(frame.attachments), undefined, frame.turn_id);
      isProcessing = true;
      continue;
    }
    if (frame.type === 'seed') {
      pushUser(frame.text || '', undefined, frame.author, frame.turn_id);
      isProcessing = true;
      continue;
    }
    if (frame.type === 'reasoning') {
      isReasoning = !!frame.active;
      continue;
    }
    if (frame.type === 'session_compacted') {
      const info: CompactionInfo = {
        phase: frame.phase || 'done',
        foldedRuns: frame.folded_runs,
        keptRuns: frame.kept_runs_count,
        summaryChars: frame.summary_chars,
        tokensBefore: frame.tokens_before,
        tokensAfter: frame.tokens_after,
      };
      messages.push({
        id: genId(),
        role: 'compaction',
        text: '',
        timestamp: Date.now(),
        compactionInfo: info,
      });
      continue;
    }
    if (frame.type === 'status') {
      const text = frame.text || '';
      let toolInfo: ToolInfo | undefined;
      try {
        const parsed = JSON.parse(text);
        if (parsed && parsed.tool_name) toolInfo = parsed as ToolInfo;
      } catch { /* plain text */ }
      if (toolInfo) {
        messages = appendOrPatchTool(messages, toolInfo);
      } else if (text.startsWith('Using ')) {
        messages.push({ id: genId(), role: 'tool', text, timestamp: Date.now() });
      } else if (text) {
        statusText = text;
      }
      isReasoning = false;
      continue;
    }
    if (frame.type === 'delta') {
      const delta = frame.text || '';
      if (!delta) continue;
      appendAssistantDelta(messages, delta);
      statusText = undefined;
      isReasoning = false;
      continue;
    }
    if (frame.type === 'response') {
      messages = finishNativeResponse(messages, frame);
      isProcessing = false;
      isReasoning = false;
      statusText = undefined;
      continue;
    }
    if (frame.type === 'error') {
      const previous = frames[index - 1];
      messages = appendNativeFailure(messages, frame.text,
        previous?.type === 'response' && previous.session_id === frame.session_id);
      isProcessing = false;
      isReasoning = false;
      statusText = undefined;
      continue;
    }
    if (frame.type === 'turn_complete') {
      messages = messages.map((m) =>
        m.role === 'assistant' && m.streaming ? { ...m, streaming: false } : m,
      );
      isProcessing = false;
      isReasoning = false;
      statusText = undefined;
    }
  }

  return { messages, isProcessing, isReasoning, statusText };
}

function attachmentSignature(attachments?: Attachment[]): string {
  return (attachments ?? []).map((item) => `${item.type}:${attachmentKey(item)}:${item.filename}`).join('|');
}

interface ChatState {
  sessions: ChatSession[];
  activeSessionId: string | null;
  /** True once either the first v2 summary page or the legacy flat session
   * list has resolved. */
  sessionsHydrated: boolean;
  /** Chooses canonical paged messages for v2 agents and preserves the old
   * runs endpoint only as a compatibility path for legacy agents. */
  sessionHistoryMode: SessionHistoryMode;
  /** Sessions whose first transcript page is being fetched. While a session
   * is listed here and has no rows yet, the chat shows a loading state rather
   * than the "new conversation" placeholder. */
  transcriptLoading: Record<string, true>;
  /** Last initial-load failure per session, cleared by a successful load. */
  transcriptLoadError: Record<string, string>;
  /** Fetch the newest transcript page, including when only search context is loaded. */
  loadInitialTranscript: (id: string, fresh?: boolean) => Promise<void>;
  /** Sessions whose initial load already settled (with or without rows) since
   * the last (re)connect, so an empty-but-real conversation is not refetched
   * in a loop. Cleared on reconnect. */
  transcriptChecked: Record<string, true>;
  /** A server-known active session with no rows, no load in flight and no
   * error must never sit on the "new conversation" placeholder: load it once
   * (the result shows its messages, or the load error with Retry). Safe to
   * call on every render-relevant change. */
  ensureActiveTranscript: () => void;
  /** On reconnect, refresh the visible tail even if it used to be complete. */
  refreshActiveTranscript: () => void;
  /** Conversation chosen in-app (sidebar row, New session) that Chat must show
   * even if its route still carries an older ``?session=`` (see
   * common/chat-route-session.ts). Consumed by Chat. */
  chatDestination: string | null;
  /** Route ``?session=`` value consumed together with the last destination. */
  staleRouteSession: string | null;
  requestChatDestination: (id: string) => void;
  consumeChatDestination: (staleRouteSession: string | null) => void;

  createSession: () => string;
  setActiveSession: (id: string) => void;
  removeSession: (id: string, accountId?: string | null) => void;
  /** Rename a session optimistically, rolling back if durable persistence fails. */
  renameSession: (id: string, title: string) => Promise<void>;
  /** Apply a server-confirmed title without writing it back. */
  applySessionTitle: (id: string, title: string) => void;
  /** Populate local sessions from the server's persisted list. */
  hydrateFromServer: (entries: SessionEntry[]) => void;
  /** Mark hydration as done even when the server returned no sessions. */
  markHydrated: () => void;
  setSessionHistoryMode: (mode: SessionHistoryMode) => void;
  /** Merge a stable-ID v2 transcript window without replacing live tail rows. */
  mergeMessageWindow: (page: SessionMessagePage, tool?: ToolInvocationDetail, windowAtRequest?: TranscriptWindow | null) => void;
  /** Fetch the previous canonical message page for the focused v2 session. */
  loadEarlierMessages: (sessionId: string) => Promise<void>;
  /** Load one canonical page next to ``messageId`` — the rows before it,
   *  after it, or a small window around it — and merge it with its loaded
   *  range. Concurrent identical requests share one promise. Rejects when the
   *  request fails so the caller can back off. */
  loadTranscriptPage: (
    sessionId: string,
    messageId: string,
    direction: 'before' | 'after' | 'around',
  ) => Promise<void>;
  addUserMessage: (sessionId: string, text: string, attachments?: Attachment[]) => void;
  /** Replace a previous user message in place (Edit & retry).
   *  Truncates everything after the edited message so the new turn
   *  starts from a clean tail. Returns true when the id was found. */
  editUserMessage: (sessionId: string, messageId: string, newText: string) => boolean;
  /** Persist composer text per-session so switching sessions doesn't
   *  lose work. */
  setDraftInput: (sessionId: string, text: string) => void;
  /** Toggle the sticky-pin flag (sidebar surfaces pinned sessions first). */
  togglePinned: (sessionId: string) => void;
  /** Per-session LLM override. Stored on the session row and applied
   *  on the next ``session_open`` — chat.tsx is responsible for
   *  forcing a reopen (close + clear opened-cache) when this changes. */
  setLlmPin: (sessionId: string, model: string | undefined) => void;
  /** Per-session system prompt. Same gating as setLlmPin — the next
   *  outgoing turn is rebased on the new prompt. */
  setSystemPrompt: (sessionId: string, prompt: string) => void;
  handleServerMessage: (msg: ServerMessage) => void;
  /** Apply a server-owned snapshot of a turn that is still running after the
   *  client detached/reconnected. Replaces the live tail instead of replaying
   *  frames into the existing transcript, so reconnects stay idempotent. */
  applyLiveState: (sessionId: string, frames: ServerMessage[], active?: boolean, turnId?: string) => void;
  /** Re-derive a session's transcript from the server (the database) after a
   *  turn completes, so the LIVE view becomes byte-identical to what a
   *  reopen/rehydration shows — same data, same source. The optimistic live
   *  rendering (deltas, tool chips) is only a transient preview; this snaps it
   *  to the authoritative `_expand_run_messages` output (real authorship,
   *  delegation cards with child_session_id, no missing/duplicated messages).
   *  No-op while the session is still processing (so it never clobbers a turn
   *  the user just started) or when the server returns nothing.
   *  Returns false for failed/superseded reads or history not yet persisted. */
  reconcileSession: (sessionId: string, fresh?: boolean) => Promise<boolean>;
  /** Set a session's live context-window composition (from the
   *  ``context_report`` push frame or the ``/context`` command_result). */
  applyContextReport: (sessionId: string, report: SessionContext) => void;
  /** Pull ``GET /api/sessions/{id}/context`` and store it — used on session
   *  activation and after a turn completes (covers child/run sessions that
   *  don't get the push frame). */
  refreshContext: (sessionId: string) => void;
  /** Called on ``turn_complete`` to synchronously clear any stuck
   *  ``streaming: true`` / ``isProcessing: true`` state left behind when a
   *  gateway omits the ``response`` frame or when the RAF delta flush races
   *  past it. This unblocks ``reconcileSession`` and ensures the markdown
   *  renderer switches from plain-text fallback to full parsing. Safe to call
   *  redundantly — it is a no-op when nothing is stuck. */
  finaliseStreaming: (sessionId: string) => void;
  /** Settle any turn this client still believes is running but that the
   *  server, on reattaching at ``attachedAt``, said nothing about. Call it a
   *  few seconds after ``auth_ok``: the gateway replays a ``live_state``
   *  snapshot for every turn it still owns immediately after auth, so silence
   *  past that point means the turn is gone — the agent restarted
   *  (auto-update, deploy, crash) and no terminal frame is ever coming. */
  settleStaleTurns: (attachedAt: number) => void;
  /** Record how a turn ended when it did not simply succeed. The server now
   *  says so on ``turn_complete`` (reason + error); this puts it where the
   *  user is looking, instead of letting a failed turn end as quietly as a
   *  successful one. Only for a turn that produced no visible answer — when
   *  the assistant did reply, the reply IS the outcome and a banner under it
   *  would be noise. */
  noteTurnOutcome: (sessionId: string, reason: string, error?: string) => void;
  /** Remove a session row locally WITHOUT calling the delete API — used when
   *  the server broadcasts that a session was deleted elsewhere (another
   *  device, a prune), so it disappears from this sidebar in realtime. */
  dropSessionLocal: (sessionId: string, accountId?: string | null) => void;
  clearAll: () => void;
  loadSession: (id: string, title: string, history: { role: string; content: string; tool_result?: string; tool_error?: string; tool_name?: string; tool_args?: Record<string, any> }[]) => string;
}

function sessionId(): string {
  return `session-${Date.now()}`;
}

/** Bound an unresponsive transport so the reader can retry a transcript page. */
export const TRANSCRIPT_LOAD_TIMEOUT_MS = 20_000;
const transcriptLoadAttempts = new Map<string, () => boolean>();

export const useChat = create<ChatState>((set, get) => ({
  sessions: [],
  activeSessionId: null,
  sessionsHydrated: false,
  sessionHistoryMode: 'unknown',
  transcriptLoading: {},
  transcriptLoadError: {},
  transcriptChecked: {},
  chatDestination: null,
  staleRouteSession: null,
  requestChatDestination: (id) => set({ chatDestination: id }),
  consumeChatDestination: (staleRouteSession) => set({ chatDestination: null, staleRouteSession }),

  loadInitialTranscript: async (id, fresh = false) => {
    const mode = get().sessionHistoryMode;
    // A live frame or a deep link can precede capability discovery. Unknown
    // does not mean legacy: wait for the authenticated server contract.
    if (mode === 'unknown' || (!fresh && transcriptLoadAttempts.get(id)?.())) return;
    const current = sessionReadGuard(id);
    if (!current()) return;
    const originalWindow = get().sessions.find(session => session.id === id)?.messageWindow ?? null;
    transcriptLoadAttempts.set(id, current);
    set((s) => {
      const { [id]: _previous, ...errors } = s.transcriptLoadError;
      return { transcriptLoading: { ...s.transcriptLoading, [id]: true }, transcriptLoadError: errors };
    });
    let failure: string | null = null;
    try {
      const loaded = await loadSessionTranscript(id, mode, fresh);
      if (!loaded || !current() || transcriptLoadAttempts.get(id) !== current) return;
      const hasMessages = loaded.kind === 'v2'
        ? loaded.page.messages.length > 0
        : loaded.messages.length > 0;
      set((s) => ({
        sessions: s.sessions.map(session => {
          if (session.id !== id) return session;
          if (!hasMessages) return { ...session, outbound: reconcileInterrupted(session, session.messages) };
          // Native in-flight rows are reconciled by their terminal frame.
          if (session.messages.length && !session.sharedSnapshot
              && (loaded.kind !== 'v2' || !session.messageWindow || session.isProcessing)) return session;
          const patch = applyTailPage(session, loaded, originalWindow);
          return patch ? { ...session, ...patch, outbound: reconcileInterrupted(session, patch.messages) } : session;
        }),
      }));
    } catch (error) {
      failure = error instanceof Error && error.message ? error.message : 'The conversation could not be loaded.';
    } finally {
      if (transcriptLoadAttempts.get(id) === current) {
        transcriptLoadAttempts.delete(id);
        set((s) => {
          const { [id]: _done, ...loading } = s.transcriptLoading;
          if (!current()) return { transcriptLoading: loading };
          const checked = { ...s.transcriptChecked, [id]: true as const };
          return failure
            ? { transcriptLoading: loading, transcriptChecked: checked, transcriptLoadError: { ...s.transcriptLoadError, [id]: failure } }
            : { transcriptLoading: loading, transcriptChecked: checked };
        });
      }
    }
  },

  ensureActiveTranscript: () => {
    const state = get();
    const id = state.activeSessionId;
    if (!id || state.sessionHistoryMode === 'unknown') return;
    const session = state.sessions.find((s) => s.id === id);
    if (!session || session.localDraft) return;
    // Search and live observation may both precede the initial latest page.
    // An anchor window with a finite end still needs that page.
    if (session.messages.length && (state.sessionHistoryMode !== 'v2'
      || (session.messageWindow ? !hasUnloadedTail(session.loadedRanges) : !session.sharedSnapshot))) return;
    if (state.transcriptLoadError[id] || state.transcriptChecked[id]) return;
    void get().loadInitialTranscript(id);
  },

  refreshActiveTranscript: () => {
    set({ transcriptChecked: {} });
    const { activeSessionId, sessions, sessionHistoryMode } = get();
    if (!activeSessionId || sessionHistoryMode !== 'v2') return;
    const session = sessions.find(s => s.id === activeSessionId);
    if (!session || session.localDraft || session.accessRevoked) return;
    if (session.isProcessing && !session.sharedSnapshot) return;
    // The old connection may still have a read in flight. Its page cannot
    // account for messages delivered while the client was disconnected.
    void get().loadInitialTranscript(activeSessionId, true);
  },

  createSession: () => {
    const id = sessionId();
    markLocalDraft(id, true);
    const session: ChatSession = {
      id,
      title: 'New Chat',
      messages: [],
      localDraft: true,
      isProcessing: false,
      // An empty local session is not in durable history yet. Give it real
      // recency immediately so the v2 Sidebar overlay keeps it visible at the
      // top instead of sorting its timestamp-less row below the loaded page.
      lastActiveAt: Math.floor(Date.now() / 1000),
    };
    set((s) => ({
      sessions: [...s.sessions, session],
      activeSessionId: id,
    }));
    return id;
  },

  setActiveSession: (id) => {
    const state = get();
    const known = state.sessions.some((s) => s.id === id);
    // A sub-agent session is hidden from the flat list, so navigating into it
    // from a parent's delegation card lands on an id not in the store. Create
    // a local entry — tagged so the sidebar keeps hiding it — so its transcript
    // can render; its runs are fetched below like any focused-but-unloaded row.
    // Infer the label/origin from the id shape so a child opened straight from
    // a deep link is correct before any (origin-bearing) metadata loads.
    const stub = childStubFor(id);
    if (!known && !sessionIsRevoked(id) && isLocalDraft(id)) stub.localDraft = true;
    const sessions = known
      ? state.sessions
      : [...state.sessions, { id, messages: [], isProcessing: false, ...stub } as ChatSession];
    set({
      activeSessionId: id,
      // Bringing a session to focus clears its unread indicator.
      sessions: sessions.map((se) =>
        se.id === id && se.hasUnread ? { ...se, hasUnread: false } : se,
      ),
    });
    if (sessions.find(session => session.id === id)?.localDraft) return;
    // Fetch run history from the server when switching to a hydrated
    // session that hasn't loaded its messages yet (e.g. from a previous run
    // that survived in the server's session store, or a just-created child
    // stub above). A lazy-created child has sessionsHydrated already true.
    if (state.sessionsHydrated) {
      const ses = sessions.find((s) => s.id === id);
      if (ses && ses.messages.length === 0) {
        void get().loadInitialTranscript(id);
      }
    }
    // Load the context-window composition for the newly-focused session so
    // the panel paints immediately (before the next turn pushes a fresh one).
    // Covers chat, sub-agent, scheduled-firing and workflow-AI-node sessions.
    get().refreshContext(id);
  },

  removeSession: (id, accountId) => set((s) => {
    forgetInterrupted(id, undefined, accountId);
    if (accountId !== undefined) discardDraftFiles(accountId, id);
    // Best-effort delete on the server (fire-and-forget).
    deleteSessionApi(id).catch(() => {});
    const sessions = s.sessions.filter((ses) => ses.id !== id);
    let activeSessionId = s.activeSessionId;
    if (s.activeSessionId === id) {
      activeSessionId = sessions[0]?.id ?? null;
    }
    return { sessions, activeSessionId };
  }),

  renameSession: async (id, rawTitle) => {
    const title = rawTitle.trim().slice(0, 200);
    if (!title) throw new Error('A conversation name is required.');
    const previousTitle = get().sessions.find((session) => session.id === id)?.title;
    set((s) => ({
      sessions: s.sessions.map((se) =>
        se.id !== id ? se : { ...se, title },
      ),
    }));
    try {
      await updateSessionMetadata(id, { title });
    } catch (error) {
      // Do not undo a newer rename that completed while this request was in
      // flight. Roll back only the optimistic value owned by this attempt.
      set((s) => ({
        sessions: s.sessions.map((se) =>
          se.id !== id || se.title !== title
            ? se
            : { ...se, title: previousTitle || 'New Chat' },
        ),
      }));
      throw error;
    }
  },

  applySessionTitle: (id, title) => set((state) => ({
    sessions: state.sessions.map((session) =>
      session.id === id ? { ...session, title } : session,
    ),
  })),

  hydrateFromServer: (entries) => {
    if (!entries || entries.length === 0) return;
    const existing = get().sessions;
    const existingIds = new Set(existing.map((s) => s.id));
    // Metadata (parent/origin link, title, recency) keyed by id, so an
    // event-driven re-hydrate can refresh links on sessions already in the
    // store — used to attach a child to its parent once the server announces
    // it — WITHOUT clobbering live messages / isProcessing / draftInput.
    const metaById = new Map<string, Partial<ChatSession>>();
    const imported: ChatSession[] = [];
    for (const e of entries) {
      const sid = e.session_id;
      if (!sid) continue;
      const meta = sessionMetaFromEntry(e);
      if (existingIds.has(sid)) {
        metaById.set(sid, {
          ...meta,
          // Carry the server title so a lazy-created sub-agent stub gets its
          // real name; applied only onto placeholder titles below so a
          // user-renamed chat is never clobbered.
          ...(e.title ? { title: e.title } : {}),
          lastActiveAt: e.last_active_at ?? e.created_at ?? undefined,
        });
        continue;
      }
      imported.push({
        id: sid,
        title: e.title || 'New Chat',
        messages: [],
        isProcessing: !!e._live,
        lastActiveAt: e.last_active_at ?? e.created_at ?? undefined,
        ...meta,
      });
    }
    if (imported.length === 0 && metaById.size === 0) return;
    const prevActive = get().activeSessionId;
    const autoSelectId = prevActive ?? imported[0]?.id ?? null;
    set((s) => ({
      sessions: [
        ...s.sessions.map((se) => {
          const meta = metaById.get(se.id);
          if (!meta) return se;
          // Merge metadata only; never touch messages/isProcessing/draftInput.
          // Backfill a real title only onto a placeholder stub, so a
          // user-renamed chat title is never overwritten by a re-hydrate.
          if (se.localDraft) markLocalDraft(se.id, false);
          const { title: serverTitle, ...rest } = meta;
          const titlePatch = serverTitle && (se.title === 'Sub-agent' || se.title === 'New Chat')
            ? { title: serverTitle } : {};
          // Session-list metadata is not a turn-lifecycle authority. Its
          // `_live=false` can race a just-started turn (for example the title
          // PATCH that follows the first user message) before the server's
          // durable run projection catches up. Clearing the optimistic user
          // row/stream here made a chat roll back to its last completed turn
          // when the user navigated away and back. Terminal stream frames and
          // reconnect `live_state` are the only paths allowed to settle a
          // locally-open turn.
          return { ...se, ...rest, ...titlePatch,
            lastActiveAt: Math.max(se.lastActiveAt ?? 0, rest.lastActiveAt ?? 0) || undefined };
        }),
        ...imported,
      ],
      sessionsHydrated: true,
      activeSessionId: autoSelectId,
    }));
    // Fetch only the newest canonical message page for the auto-selected
    // v2 session (legacy agents keep their old runs loader) — but ONLY when
    // it's a freshly
    // imported, message-less session. On a metadata-only re-hydrate (e.g.
    // triggered by a child-session ``resource_event``), refetching an active
    // session here would clobber its in-flight streaming transcript.
    const importedIds = new Set(imported.map((i) => i.id));
    if (autoSelectId && importedIds.has(autoSelectId)) {
      void get().loadInitialTranscript(autoSelectId);
    }
    // Paint the context panel on first load: hydration sets the active session
    // directly (not via ``setActiveSession``), so without this the panel stayed
    // blank until the user switched chats. Only fire when the active session is
    // newly selected here — a metadata-only re-hydrate that keeps the same
    // active session leaves live context to the turn/context-report frames.
    if (autoSelectId && autoSelectId !== prevActive) {
      get().refreshContext(autoSelectId);
    }
  },

  markHydrated: () => set({ sessionsHydrated: true }),

  setSessionHistoryMode: (sessionHistoryMode) => {
    const previous = get().sessionHistoryMode;
    set({ sessionHistoryMode });
    if (previous !== sessionHistoryMode && sessionHistoryMode !== 'unknown') {
      get().ensureActiveTranscript();
    }
  },

  mergeMessageWindow: (page, tool, windowAtRequest) => set((state) => {
    if (sessionIsRevoked(page.session_id)) return {};
    const known = state.sessions.find(session => session.id === page.session_id);
    const session: ChatSession = known ?? {
      id: page.session_id, messages: [], isProcessing: false, ...childStubFor(page.session_id),
    };
    const patch = mergeCanonicalPage(session, page, tool, windowAtRequest);
    if (!patch) return {};
    const updated = { ...session, ...patch, outbound: reconcileInterrupted(session, patch.messages) };
    return { sessions: known
      ? state.sessions.map(value => value === known ? updated : value)
      : [...state.sessions, updated] };
  }),

  loadEarlierMessages: async (sessionId) => {
    const current = get().sessions.find((session) => session.id === sessionId);
    const first = current?.messages.find((message) => message.ordinal != null) ?? current?.messages[0];
    if (!first || !current?.messageWindow?.hasMoreBefore) return;
    return get().loadTranscriptPage(sessionId, first.id, 'before');
  },

  loadTranscriptPage: (sessionId, messageId, direction) => {
    if (get().sessionHistoryMode !== 'v2') return Promise.resolve();
    const key = `${sessionId}\u0000${messageId}\u0000${direction}`;
    const running = transcriptPageLoads.get(key);
    if (running?.authorized()) return running.request;
    const authorized = sessionReadGuard(sessionId);
    if (!authorized()) return Promise.resolve();
    // Keep store single-flight scoped to this ACL generation. The transport
    // must not share a pending HTTP response started before a regrant.
    const originalWindow = get().sessions.find(session => session.id === sessionId)?.messageWindow ?? null;
    // Page by message id with the around query: it needs no cursor, so any
    // loaded row can extend history in either direction (including both
    // sides of a gap left by a jump to a distant message).
    const window = direction === 'before'
      ? { before: SESSION_MESSAGE_PAGE_SIZE, after: 0 }
      : direction === 'after'
        ? { before: 0, after: SESSION_MESSAGE_PAGE_SIZE }
        : { before: JUMP_CONTEXT_BEFORE, after: JUMP_CONTEXT_AFTER };
    const request = requestTranscript(signal => listSessionMessages(sessionId, { around: messageId, ...window }, signal))
      .then((page) => {
        if (!authorized()) return;
        if (page.anchor_found === false) throw new Error('Transcript anchor is no longer available');
        if (page.session_id !== sessionId) throw new Error('Transcript page belongs to another session');
        get().mergeMessageWindow(page, undefined, originalWindow);
        if (direction === 'around'
            && !get().sessions.find(session => session.id === sessionId)?.messages.some(message => message.id === messageId)) {
          throw new Error('Transcript anchor is no longer available');
        }
      })
      .finally(() => {
        if (transcriptPageLoads.get(key)?.request === request) transcriptPageLoads.delete(key);
      });
    transcriptPageLoads.set(key, { request, authorized });
    return request;
  },

  addUserMessage: (sessionId, text, attachments) => {
    const state = get();
    const ses = state.sessions.find((s) => s.id === sessionId);
    const suggestedTitle = sessionTitleFromPrompt(text)
      || (!text.trim() ? attachments?.[0]?.filename : undefined);
    const newTitle = suggestedTitle && (!ses || isAutomaticSessionTitle(ses.title, sessionId))
      ? suggestedTitle
      : undefined;

    const pending = takeDelta(sessionId);
    set((s) => {
      const known = s.sessions.some((se) => se.id === sessionId);
      const sessions = known
        ? s.sessions
        : capHiddenStubs([
            ...s.sessions,
            {
              id: sessionId,
              messages: [],
              isProcessing: false,
              ...childStubFor(sessionId),
            } as ChatSession,
          ], s.activeSessionId);

      return {
        sessions: sessions.map((se) =>
          se.id !== sessionId ? se : {
            ...se,
            isProcessing: true,
            statusText: 'Thinking...',
            // Stamp recency (epoch seconds) so the sidebar floats this
            // conversation to the top of its unified feed immediately.
            lastActiveAt: Math.floor(Date.now() / 1000),
            messages: [...applyDelta(se, pending, s.activeSessionId).messages, {
              id: genId(),
              awaitingNativeEcho: true,
              role: 'user' as const,
              text,
              timestamp: Date.now(),
              attachments: attachments && attachments.length ? attachments : undefined,
            }],
            title: newTitle ?? se.title,
          },
        ),
      };
    });

    // Persist the title to the server so it shows up on reconnect.
    if (newTitle) {
      updateSessionMetadata(sessionId, { title: newTitle }).catch(() => {});
    }
  },

  editUserMessage: (sessionId, messageId, newText) => {
    let found = false;
    set((s) => ({
      sessions: s.sessions.map((se) => {
        if (se.id !== sessionId) return se;
        const idx = se.messages.findIndex((m) => m.id === messageId);
        if (idx < 0) return se;
        found = true;
        const edited: ChatMessage = { ...se.messages[idx], text: newText };
        return {
          ...se,
          // Truncate after the edited message — the next assistant turn
          // gets a clean slate. Matches ChatGPT's edit-and-resend flow.
          messages: [...se.messages.slice(0, idx), edited],
          isProcessing: true,
          statusText: 'Thinking...',
        };
      }),
    }));
    return found;
  },

  setDraftInput: (sessionId, text) => {
    set((s) => ({
      sessions: s.sessions.map((se) =>
        se.id === sessionId ? { ...se, draftInput: text } : se,
      ),
    }));
  },

  togglePinned: (sessionId) => {
    set((s) => ({
      sessions: s.sessions.map((se) =>
        se.id === sessionId ? { ...se, pinned: !se.pinned } : se,
      ),
    }));
  },

  setLlmPin: (sessionId, model) => {
    set((s) => ({
      sessions: s.sessions.map((se) =>
        se.id === sessionId ? { ...se, llmPin: model } : se,
      ),
    }));
  },

  setSystemPrompt: (sessionId, prompt) => {
    set((s) => ({
      sessions: s.sessions.map((se) =>
        se.id === sessionId ? { ...se, systemPrompt: prompt } : se,
      ),
    }));
  },

  applyLiveState: (sessionId, frames, active = true, turnId) => {
    if (!sessionId || sessionIsRevoked(sessionId) || !Array.isArray(frames)) return;
    const live = liveMessagesFromFrames(frames, active);
    const first = live.messages[0];
    if (turnId && first?.role === 'user') first.nativeTurnId ??= turnId;
    const previous = get().sessions.find(se => se.id === sessionId);
    const replaceFrom = first && previous ? nativeReplayStart(previous, first) : -1;
    if (replaceFrom === 'stale') return;
    noteFrame(sessionId);
    const pending = takeDelta(sessionId);
    const contextFrame = [...frames]
      .reverse()
      .find((frame): frame is Extract<ServerMessage, { type: 'context_report' }> =>
        frame?.type === 'context_report' && !!frame.report,
      );
    const contextReport = contextFrame?.report;
    let shouldReconcile = false;
    set((s) => {
      const known = s.sessions.some((ses) => ses.id === sessionId);
      if (!known && !active) return {};
      const baseSessions = known
        ? s.sessions
        : capHiddenStubs([
            ...s.sessions,
            {
              id: sessionId,
              messages: [],
              isProcessing: false,
              ...childStubFor(sessionId),
            } as ChatSession,
          ], s.activeSessionId);

      return {
        sessions: baseSessions.map((ses) => {
          if (ses.id !== sessionId) return ses;
          if (replaceFrom < 0 || !active) ses = applyDelta(ses, pending, s.activeSessionId);
          if (live.messages.length && ses.localDraft) {
            markLocalDraft(sessionId, false);
            ses = { ...ses, localDraft: false };
          }
          if (!active || !liveSnapshotHasReplayContent(frames)) {
            shouldReconcile = true;
            return clearLiveFlags(ses, contextReport);
          }
          let liveMessages = live.messages;
          let messages = ses.messages;
          if (liveMessages.length > 0) {
            const prefix = replaceFrom >= 0 ? messages.slice(0, replaceFrom) : messages;
            const previousLive = replaceFrom >= 0 ? messages.slice(replaceFrom) : [];
            liveMessages = preserveToolMetadataAcrossReplay(
              previousLive,
              liveMessages,
              { preserveMessageIds: true },
            );
            messages = [...prefix, ...liveMessages];
          }
          return {
            ...ses,
            messages,
            isProcessing: live.isProcessing,
            isReasoning: live.isReasoning,
            statusText: live.statusText,
            contextUsage: contextReport || ses.contextUsage,
            lastActiveAt: Math.floor(Date.now() / 1000),
            hasUnread: s.activeSessionId === sessionId ? ses.hasUnread : true,
          };
        }),
      };
    });
    if (shouldReconcile) {
      get().reconcileSession(sessionId);
      get().refreshContext(sessionId);
    }
  },

  handleServerMessage: (msg) => set((s) => {
    const sessionId = (msg as { session_id?: string }).session_id;
    if (sessionId && sessionIsRevoked(sessionId)) return {};
    if (sessionId && ['status', 'reasoning', 'delta', 'response', 'seed', 'text_final', 'command_result'].includes(msg.type)
        && s.sessions.some(session => session.id === sessionId && session.localDraft)) {
      markLocalDraft(sessionId, false);
      s = { ...s, sessions: s.sessions.map(session => session.id === sessionId
        ? { ...session, localDraft: false } : session) };
    }
    const previousFrame = noteFrame(sessionId, msg.type);
    // A streaming frame may arrive for a freshly-spawned child session (a
    // delegated sub-agent streaming live) a beat before the sidebar's
    // session-event refetch lands. Lazy-create a placeholder row so the frame
    // isn't dropped — hydrateFromServer backfills its real title/origin. The
    // app already routes every frame by session_id, so a child session streams
    // exactly like any session once its row exists.
    let stubAdded = false;
    if (
      (
        msg.type === 'status' || msg.type === 'delta' || msg.type === 'response'
        || msg.type === 'seed' || msg.type === 'session_compacted' || msg.type === 'text_final'
        || (msg.type === 'reasoning' && msg.active)
      )
      && msg.session_id
      && !s.sessions.some((x) => x.id === msg.session_id)
    ) {
      // First sight of a freshly-spawned child session. For a scheduler/
      // workflow run (whose run-now executes in a detached context the server
      // can't link back to the chat chip), this broadcast IS the cross-context
      // signal — use it to flip the matching run-now card clickable mid-run.
      const withLink = linkRunNowChip(s.sessions, msg.session_id);
      s = {
        ...s,
        sessions: capHiddenStubs([
          ...withLink,
          {
            id: msg.session_id,
            messages: [],
            isProcessing: msg.type === 'reasoning' ? msg.active : false,
            // Tag from the id shape so a hidden child (sub-agent, scheduled
            // firing, workflow node) stays hidden from the sidebar — its origin
            // metadata never arrives via the (excluded) history list.
            ...childStubFor(msg.session_id),
          } as ChatSession,
        ], s.activeSessionId),
      };
      stubAdded = true;
    }

    // A tool, prompt or terminal event can arrive before the next animation
    // frame. Commit this session's preceding text before placing the event.
    const boundaryId = sessionId ?? (msg.type === 'error' || msg.type === 'command_result' ? s.activeSessionId : null);
    if (boundaryId && ['status', 'text_final', 'seed', 'session_compacted', 'error', 'command_result'].includes(msg.type)) {
      const delta = takeDelta(boundaryId);
      if (delta) {
        s = { ...s, sessions: s.sessions.map(se => se.id === boundaryId ? applyDelta(se, delta, s.activeSessionId) : se) };
        stubAdded = true;
      }
    }

    if (msg.type === 'text_final') {
      const text = msg.text || '';
      const attachments = normalizedAttachments(msg.attachments);
      if (!text && !attachments?.length) return stubAdded ? { sessions: s.sessions } : {};
      return {
        sessions: s.sessions.map((ses) => {
          if (ses.id !== msg.session_id) return ses;
          const last = ses.messages[ses.messages.length - 1];
          if (msg.turn_id && ses.messages.some(m => m.nativeTurnId === msg.turn_id)) return ses;
          if (last?.role === 'user' && last.awaitingNativeEcho && last.text === text
              && attachmentSignature(last.attachments) === attachmentSignature(attachments)) {
            return { ...ses, messages: [...ses.messages.slice(0, -1),
              { ...last, awaitingNativeEcho: false, nativeTurnId: msg.turn_id }] };
          }
          return {
            ...ses,
            isProcessing: true,
            statusText: undefined,
            lastActiveAt: Math.floor(Date.now() / 1000),
            messages: [...ses.messages, {
              id: genId(),
              role: 'user' as const,
              nativeTurnId: msg.turn_id,
              text,
              timestamp: Date.now(),
              attachments,
            }],
          };
        }),
      };
    }

    if (msg.type === 'seed') {
      // The agent-self mission/role/task prompt that opens a spawned child
      // session, streamed before any delta so the Mission block shows at the
      // top WHILE the run executes (a scheduled firing / workflow node) — not
      // only once its canonical transcript persists at completion. Rendered as
      // a user-role, agent-authored message (MessageList's SelfPromptBlock).
      const text = msg.text || '';
      if (!text) return stubAdded ? { sessions: s.sessions } : {};
      return {
        sessions: s.sessions.map((ses) => {
          if (ses.id !== msg.session_id) return ses;
          // Idempotent: the mission opens the transcript exactly once. Skip if
          // it's already present (a re-broadcast, or reconcile beat us to the
          // canonical row) so we never double the Mission block.
          if (ses.messages.some((m) => m.role === 'user' && m.author?.kind === 'agent')) {
            return ses;
          }
          const seedMsg: ChatMessage = {
            id: genId(),
            role: 'user',
            text,
            timestamp: Date.now(),
            author: msg.author,
            nativeTurnId: msg.turn_id,
          };
          // Prepend so the mission stays at the top even if a delta raced ahead
          // of this frame.
          return { ...ses, messages: [seedMsg, ...ses.messages] };
        }),
      };
    }

    if (msg.type === 'reasoning') {
      // Transient reasoning signal: flip the matching session's animated
      // "Reasoning" indicator on/off. ``active=true`` → thinking with no
      // visible output yet; ``active=false`` → output started or turn ended.
      // The reasoning ping is frequently the FIRST frame emitted by a child.
      // The lazy-stub path above therefore creates the row and opens its local
      // turn before this branch runs, so navigating into that child paints the
      // same animated indicator as the parent immediately.
      return {
        sessions: s.sessions.map((ses) =>
          ses.id !== msg.session_id
            ? ses
            : {
              ...ses,
              isProcessing: msg.active ? true : ses.isProcessing,
              isReasoning: msg.active,
            },
        ),
      };
    }

    if (msg.type === 'session_compacted') {
      // In-place compaction (vision §2). ``running`` opens a compaction
      // card; the terminal ``done``/``error`` frame resolves that same
      // card in place so the two render as ONE tool-style entry. A
      // terminal frame with no running card to patch (running missed, or
      // a manual /compact with no prior card) still lands as its own card.
      const phase = msg.phase || 'done';
      const info: CompactionInfo = {
        phase,
        foldedRuns: msg.folded_runs,
        keptRuns: msg.kept_runs_count,
        summaryChars: msg.summary_chars,
        tokensBefore: msg.tokens_before,
        tokensAfter: msg.tokens_after,
      };
      return {
        sessions: s.sessions.map((ses) => {
          if (ses.id !== msg.session_id) return ses;
          const msgs = [...ses.messages];
          if (phase !== 'running') {
            for (let i = msgs.length - 1; i >= 0; i--) {
              if (msgs[i].role === 'compaction'
                  && msgs[i].compactionInfo?.phase === 'running') {
                msgs[i] = { ...msgs[i], compactionInfo: info };
                return { ...ses, messages: msgs };
              }
            }
          }
          msgs.push({
            id: genId(),
            role: 'compaction' as const,
            text: '',
            timestamp: Date.now(),
            compactionInfo: info,
          });
          return { ...ses, messages: msgs };
        }),
      };
    }

    if (msg.type === 'status') {
      const text = msg.text || '';

      // Try to parse as structured tool event. The server emits
      // its native ``ToolExecution.to_dict()`` shape — phase
      // (running / completed / error) is derived locally below.
      let toolInfo: ToolInfo | undefined;
      try {
        const parsed = JSON.parse(text);
        if (parsed && parsed.tool_name) toolInfo = parsed as ToolInfo;
      } catch { /* plain text status */ }

      if (toolInfo) {
        return {
          sessions: s.sessions.map((ses) => {
            if (ses.id !== msg.session_id) return ses;
            return { ...ses, messages: appendOrPatchTool(ses.messages, toolInfo!) };
          }),
        };
      }

      // Legacy plain text tool status ("Using ...")
      const isTool = text.startsWith('Using ');
      return {
        sessions: s.sessions.map((ses) => {
          if (ses.id !== msg.session_id) return ses;
          if (isTool) {
            return {
              ...ses,
              statusText: text,
              messages: [...ses.messages, {
                id: genId(),
                role: 'tool' as const,
                text,
                timestamp: Date.now(),
              }],
            };
          }
          return { ...ses, statusText: text };
        }),
      };
    }

    if (msg.type === 'delta') {
      // Token-streaming chunk for the in-progress assistant bubble.
      // Coalesced via the module-level buffer above so we collapse a
      // burst of deltas into one set() per animation frame.
      const delta = msg.text || '';
      // Commit a just-created stub session so the deferred flush below (which
      // reads fresh state) can find it; otherwise the first child delta drops.
      if (!delta) return stubAdded ? { sessions: s.sessions } : {};
      const sid = msg.session_id;
      pendingDeltas.set(sid, (pendingDeltas.get(sid) ?? '') + delta);
      scheduleDeltaFlush((snapshot) => {
        set((cur) => ({
          sessions: cur.sessions.map(ses => applyDelta(ses, snapshot.get(ses.id), cur.activeSessionId)),
        }));
      });
      // Commit the stub (if any) so the deferred flush finds the session row.
      return stubAdded ? { sessions: s.sessions } : {};
    }

    if (msg.type === 'response') {
      // The receipt already includes any as-yet unpainted trailing delta.
      pendingDeltas.delete(msg.session_id);
      return { sessions: s.sessions.map(ses => {
        if (ses.id !== msg.session_id) return ses;
        // A new local echo may precede the previous turn's final frame.
        // Settle its exact streaming prefix before the pending input.
        const firstPending = ses.messages.findLastIndex(m => !m.awaitingNativeEcho) + 1;
        const draft = ses.messages[firstPending - 1];
        if (firstPending < ses.messages.length && draft?.streaming && draft.text
            && msg.text.startsWith(draft.text)) {
          const prior = finishNativeResponse(ses.messages.slice(0, firstPending), msg);
          return { ...ses, messages: [...prior, ...ses.messages.slice(firstPending)] };
        }
        return { ...ses, messages: finishNativeResponse(ses.messages, msg),
          isProcessing: false, isReasoning: false, statusText: undefined };
      }) };
    }

    if (msg.type === 'command_result') {
      // Show a command's answer (/goal status, /status, /model…) in the
      // conversation it was typed in. /context answers with a structured
      // breakdown that _layout.tsx applies to the context panel instead.
      if (msg.context || !msg.text) return {};
      const targetId = msg.session_id ?? s.activeSessionId;
      return {
        sessions: s.sessions.map((ses) =>
          ses.id !== targetId ? ses : {
            ...ses,
            messages: [...ses.messages, {
              id: genId(),
              role: 'assistant' as const,
              text: msg.text,
              timestamp: Date.now(),
            }],
          },
        ),
      };
    }

    if (msg.type === 'error') {
      // Route to the originating session (gateway sets session_id on
      // errors raised inside _process_message). Fall back to the chat
      // tab's active session for legacy/global errors with no id —
      // without this fallback an old gateway would silently swallow
      // every error frame.
      const targetId = msg.session_id ?? s.activeSessionId;
      return {
        sessions: s.sessions.map((ses) =>
          ses.id !== targetId ? ses : {
            ...ses,
            isProcessing: false,
            statusText: undefined,
            // Turn ended (errored) — clear the reasoning shimmer (safety net).
            isReasoning: false,
            messages: appendNativeFailure(ses.messages, msg.text, previousFrame === 'response'),
          },
        ),
      };
    }

    return {};
  }),

  finaliseStreaming: (sessionId) => {
    noteFrame(sessionId, 'turn_complete');
    set((s) => ({
      sessions: s.sessions.map((ses) => {
        if (ses.id !== sessionId) return ses;
        // A turn_complete can be the only terminal frame.
        ses = applyDelta(ses, takeDelta(sessionId), s.activeSessionId);
        // Clear the stuck streaming flag on the last assistant bubble (if any)
        // and mark the session as no longer processing. This is idempotent:
        // if ``response`` already landed and cleaned up, the messages and
        // isProcessing flag are already correct and this is a no-op.
        const msgs = ses.messages.map((m) =>
          m.role === 'assistant' && m.streaming ? { ...m, streaming: false } : m,
        );
        return {
          ...ses,
          isProcessing: false,
          isReasoning: false,
          statusText: undefined,
          messages: msgs,
        };
      }),
    }));
  },

  noteTurnOutcome: (sessionId, reason, error) => set((s) => {
    const ses = s.sessions.find((x) => x.id === sessionId);
    if (!ses) return {};
    // Did this turn actually produce something? The last message being an
    // assistant one with text is the honest test: an errored turn that still
    // streamed an answer before failing does not need a tombstone.
    const last = ses.messages[ses.messages.length - 1];
    if (last && last.role === 'assistant' && (last.text || '').trim()) return {};
    const text = reason === 'cancelled'
      ? 'Turn stopped.'
      : reason === 'empty'
        ? 'The turn ended without an answer.'
        : `Turn failed${error ? `: ${error}` : '.'}`;
    return {
      sessions: s.sessions.map((x) => (x.id !== sessionId ? x : {
        ...x,
        messages: [...x.messages, {
          id: genId(),
          role: 'assistant' as const,
          text,
          timestamp: Date.now(),
        }],
      })),
    };
  }),

  settleStaleTurns: (attachedAt) => {
    // The question this answers is "is that turn still alive?", and neither
    // the session listing nor a timeout can answer it on their own: a turn
    // that is genuinely running is absent from the listing until its run is
    // persisted (which happens at the END of the turn), and a long tool call
    // is legitimately silent for a while. What IS decisive is the gateway's
    // reattach contract — right after ``auth_ok`` it replays a ``live_state``
    // snapshot for every turn it still owns, and prunes the ones it does not.
    // So: heard nothing since we attached ⇒ nobody is running this turn.
    const stale = get().sessions.filter((se) => (
      (se.isProcessing || se.isReasoning)
      && !se.sharedSnapshot?.turns.some(turn => turn.active)
      && !se.messages.some(message => message.sharedTurnId && message.streaming)
      && (lastFrame.get(se.id)?.at ?? 0) < attachedAt
    ));
    if (stale.length === 0) return;
    const staleIds = new Set(stale.map((se) => se.id));
    set((s) => ({
      sessions: s.sessions.map((se) => {
        if (!staleIds.has(se.id)) return se;
        return {
          ...se,
          isProcessing: false,
          isReasoning: false,
          statusText: undefined,
          messages: [
            ...se.messages.map((m) => (
              m.role === 'assistant' && m.streaming ? { ...m, streaming: false } : m
            )),
            {
              id: genId(),
              role: 'assistant' as const,
              text: 'Turn interrupted — the agent restarted or the connection '
                + 'dropped before it could answer. Send the message again to retry.',
              timestamp: Date.now(),
            },
          ],
        };
      }),
    }));
    // Now that the flags are clear, ask the database. Two outcomes, both
    // right: the turn actually finished while we were away and its runs are
    // stored, so the real transcript replaces the note; or there is nothing
    // stored, ``reconcileSession`` leaves the optimistic transcript alone,
    // and the note stands as the explanation.
    staleIds.forEach((sid) => get().reconcileSession(sid));
  },

  reconcileSession: async (sessionId, fresh) => {
    const ses = get().sessions.find((s) => s.id === sessionId);
    // A shared snapshot can reapply its live turn on top of durable history.
    // Without one, replacing the transcript mid-turn loses the live rows.
    const canReconcile = (session: ChatSession) => !session.isProcessing
      || session.sharedSnapshot?.turns.some(turn => turn.active && turn.runId);
    if (!ses || !canReconcile(ses)) return false;
    const mode = get().sessionHistoryMode;
    if (mode === 'unknown') return false;
    const current = sessionReadGuard(sessionId);
    if (!current()) return false;
    const originalWindow = ses.messageWindow ?? null;
    const request = Symbol();
    latestReconciliation.set(sessionId, request);
    return loadSessionTranscript(sessionId, mode, fresh)
      .then((loaded) => {
        if (!loaded || !current() || latestReconciliation.get(sessionId) !== request) return false;
        // Empty result → keep the optimistic transcript (the runs may not be
        // flushed yet); never wipe a visible conversation to nothing.
        const hasMessages = loaded.kind === 'v2'
          ? loaded.page.messages.length > 0
          : loaded.messages.length > 0;
        if (!hasMessages) return !ses.messages.length
          && !ses.sharedSnapshot?.turns.some(turn => turn.messages.length || turn.tools?.length);
        set((s) => ({
          sessions: s.sessions.map((se) => {
            if (se.id !== sessionId) return se;
            // Re-check at apply time: a turn may have started during the fetch.
            if (!canReconcile(se)) return se;
            const patch = applyTailPage(se, loaded, originalWindow);
            return patch ? { ...se, ...patch, outbound: reconcileInterrupted(se, patch.messages) } : se;
          }),
        }));
        return true;
      })
      .catch(() => false)
      .finally(() => {
        if (latestReconciliation.get(sessionId) === request) latestReconciliation.delete(sessionId);
      });
  },

  applyContextReport: (sessionId, report) => set((s) => {
    // Only patch a session we already know about — the panel binds to the
    // active session, which always exists by the time a report arrives.
    if (!report || !s.sessions.some((ses) => ses.id === sessionId)) return {};
    return {
      sessions: s.sessions.map((ses) =>
        ses.id === sessionId ? { ...ses, contextUsage: report } : ses,
      ),
    };
  }),

  refreshContext: (sessionId) => {
    if (!sessionId) return;
    const current = sessionReadGuard(sessionId);
    getSessionContext(sessionId)
      .then((report) => {
        if (!current()) return;
        // A valid report has a real window; the empty-session shape
        // (context_window 0) is ignored so the panel keeps its last good state.
        if (!report || !report.context_window) return;
        get().applyContextReport(sessionId, report);
      })
      .catch(() => {});
  },

  dropSessionLocal: (sessionId, accountId) => set((s) => {
    forgetInterrupted(sessionId, undefined, accountId);
    if (accountId !== undefined) discardDraftFiles(accountId, sessionId);
    pendingDeltas.delete(sessionId);
    if (!s.sessions.some((ses) => ses.id === sessionId)) return {};
    const sessions = s.sessions.filter((ses) => ses.id !== sessionId);
    let activeSessionId = s.activeSessionId;
    if (s.activeSessionId === sessionId) {
      activeSessionId = sessions[0]?.id ?? null;
    }
    return { sessions, activeSessionId };
  }),

  clearAll: () => {
    pendingDeltas.clear();
    lastFrame.clear();
    resetSessionReadAccess();
    transcriptPageLoads.clear();
    latestReconciliation.clear();
    tailTranscriptLoads.clear();
    set({
      sessions: [],
      activeSessionId: null,
      sessionsHydrated: false,
      sessionHistoryMode: 'unknown',
      transcriptLoading: {},
      transcriptLoadError: {},
      transcriptChecked: {},
      chatDestination: null,
      staleRouteSession: null,
    });
    transcriptLoadAttempts.clear();
  },

  loadSession: (id, title, history) => {
    const buildToolInfo = (entry: typeof history[0]): ToolInfo | undefined => {
      const name = entry.tool_name;
      if (!name) return undefined;
      // Server-native tool-execution shape — phase is derived in the
      // renderer from ``tool_call_error`` + ``result`` presence. Errors
      // carry the message in ``result`` (same convention live wire
      // frames use).
      const isError = !!entry.tool_error;
      return {
        tool_name: name,
        tool_args: entry.tool_args ?? {},
        tool_call_error: isError,
        result: isError
          ? (entry.tool_error ?? null)
          : (entry.tool_result ?? null),
      };
    };
    const messages: ChatMessage[] = history.map((entry, i) => {
      const toolInfo = buildToolInfo(entry);
      if (toolInfo) {
        return {
          id: `load-${id}-${i}-${Date.now()}`,
          role: 'tool' as const,
          text: JSON.stringify(toolInfo),
          timestamp: Date.now() - (history.length - i) * 1000,
          toolInfo,
        };
      }
      if (entry.role === 'user') {
        return {
          id: `load-${id}-${i}-${Date.now()}`,
          role: 'user' as const,
          text: entry.content,
          timestamp: Date.now() - (history.length - i) * 1000,
        };
      }
      return {
        id: `load-${id}-${i}-${Date.now()}`,
        role: 'assistant' as const,
        text: entry.content,
        timestamp: Date.now() - (history.length - i) * 1000,
      };
    });
    const session: ChatSession = { id, title, messages, isProcessing: false };
    set((s) => {
      const existing = s.sessions.some((ses) => ses.id === id);
      const sessions = existing
        ? s.sessions.map((ses) => (ses.id === id ? session : ses))
        : [...s.sessions, session];
      return { sessions, activeSessionId: id };
    });
    return id;
  },
}));


/** A run can finish in history after its live observer is already closed.
 * Refresh only the visible v2 tail. Never resubmit the user's request. */
export function watchLateReplies() {
  const delays = [5_000, 15_000, 40_000, 120_000, 240_000, 300_000];
  let timer: ReturnType<typeof setTimeout> | undefined;
  let pending: string | undefined;
  const visible = () => {
    const state = useChat.getState();
    if (state.sessionHistoryMode !== 'v2' || !state.activeSessionId) return;
    const session = state.sessions.find(se => se.id === state.activeSessionId);
    if (!session || session.accessRevoked || session.localDraft || session.messageWindow?.hasMoreAfter) return;
    return session;
  };
  const unanswered = (session: ChatSession) => {
    // A long run can fill the page with tools, pushing its input out of
    // view. A confirmed local send can precede both the input and the first
    // snapshot. Neither condition means the user has received the answer.
    const failed = new Set(session.sharedSnapshot?.turns.filter(turn => turn.error).map(turn => turn.id));
    const answered = new Set<string>();
    for (const row of session.messages) {
      if (row.providerRunId && hasTerminalReply(row) && (!row.sharedTurnId || failed.has(row.sharedTurnId))) {
        answered.add(row.providerRunId);
      }
    }
    const waiting = session.outbound?.findLast(m => m.delivery === 'confirmed'
      && m.providerRunId && !answered.has(m.providerRunId));
    if (waiting) return waiting.providerRunId;
    const tail = session.messages.slice(-SESSION_MESSAGE_PAGE_SIZE);
    return tail.findLast(m => m.providerRunId && !answered.has(m.providerRunId)
      && (m.role === 'user' || m.role === 'tool' || m.sharedTurnId))?.providerRunId;
  };
  const update = () => {
    const session = visible();
    const id = session?.id;
    const run = session && !session.isProcessing && unanswered(session);
    const key = run ? JSON.stringify([id, run]) : undefined;
    if (pending === key) return;
    pending = key;
    clearTimeout(timer);
    if (!id || !key) return;
    const current = sessionReadGuard(id);
    const schedule = (attempt: number) => {
      if (attempt >= delays.length) return;
      timer = setTimeout(() => {
        if (pending !== key || !current()) return;
        void useChat.getState().reconcileSession(id);
        schedule(attempt + 1);
      }, delays[attempt]);
    };
    schedule(0);
  };
  const unsubscribe = useChat.subscribe(update);
  update();
  return {
    onResource({ resource, action, id }: Extract<ServerMessage, { type: 'resource_event' }>) {
      if (resource !== 'session' || action !== 'updated' || !id) return;
      const session = visible();
      if (session?.id === id && unanswered(session)) {
        void useChat.getState().reconcileSession(id);
      }
    },
    dispose() { unsubscribe(); clearTimeout(timer); },
  };
}

/** Display a typed turn before discovery/admission, then reconcile by the
 * idempotency key. Legacy transports keep their existing local echo. */
type TypedChatOptions = { llmPin?: string; systemPrompt?: string; attachments?: Attachment[]; legacyEditMessageId?: string };

export function sendTypedChat(connection: OpenAgentWS, sessionId: string, text: string, options: TypedChatOptions = {}) {
  return submitTypedChat(connection, sessionId, text, options);
}

function submitTypedChat(connection: OpenAgentWS, sessionId: string, text: string, options: TypedChatOptions, original?: ChatMessage) {
  const current = sessionReadGuard(sessionId);
  if (!current()) return false;
  const requestId = original?.id ?? globalThis.crypto?.randomUUID?.() ?? genId();
  const { attachments, llmPin, systemPrompt, legacyEditMessageId } = options;
  const message: ChatMessage = {
    id: requestId, providerRunId: requestId, role: 'user', text,
    timestamp: original?.timestamp ?? Date.now(), attachments,
    delivery: original?.delivery === 'unconfirmed' && !original.retryable ? 'checking' : 'pending',
  };
  const update = (change: (outbound: ChatMessage[]) => ChatMessage[]) => {
    if (!current()) return;
    useChat.setState(state => ({
      sessions: state.sessions.map(session => session.id === sessionId
        ? { ...session, outbound: change(session.outbound ?? []) } : session),
    }));
  };
  useChat.setState(state => {
    const known = state.sessions.some(session => session.id === sessionId);
    const sessions = known ? state.sessions : capHiddenStubs([
      ...state.sessions,
      { id: sessionId, messages: [], isProcessing: false, ...childStubFor(sessionId) } as ChatSession,
    ], state.activeSessionId);
    return { sessions: sessions.map(session => session.id === sessionId
      ? { ...session, outbound: original ? session.outbound?.map(item => item.id === requestId ? message : item)
          : [...(session.outbound ?? []), message] } : session) };
  });
  const rejected = (unconfirmed: boolean, reason?: string, retryable?: boolean) => {
    update(outbound => outbound.map(item => {
      if (item.id !== requestId) return item;
      const failed: ChatMessage = { ...item, delivery: unconfirmed ? 'unconfirmed' : 'failed', deliveryError: reason, retryable };
      if (unconfirmed || retryable) rememberInterrupted(sessionId, failed);
      else forgetInterrupted(sessionId, requestId);
      return failed;
    }));
  };
  const settled = () => {
    if (!current()) return;
    forgetInterrupted(sessionId, requestId);
    update(outbound => outbound.map(item => item.id === requestId ? { ...item, delivery: 'confirmed' } : item));
    const state = useChat.getState();
    const seen = state.sessions.find(se => se.id === sessionId)?.sharedSnapshot?.turns
      .some(turn => turn.runId === requestId && !turn.active);
    // An observed finish has already started a post-turn read. Otherwise
    // force a new one instead of joining a pre-submission GET.
    void state.reconcileSession(sessionId, !seen);
  };
  if (original?.delivery === 'unconfirmed') {
    // A changed chat, withdrawn access, or a late transcript row can retire
    // this specific action while its read or capability registration waits.
    const active = () => {
      const state = useChat.getState();
      return current() && state.activeSessionId === sessionId &&
        !!state.sessions.find(session => session.id === sessionId && !session.accessRevoked)?.outbound?.includes(message);
    };
    void connection.checkDelivery(sessionId, requestId, text, attachments, original.retryable === true, active)
      .then(receipt => {
        if (receipt === 'missing' && active()) {
          rejected(true, 'No receipt found. Retry uses the same message ID.', true);
        } else if (receipt && receipt !== 'missing') settled();
        else rejected(true, 'The turn could not be confirmed.');
      })
      .catch(() => rejected(true, 'The turn could not be confirmed.'));
    return true;
  }
  connection.sendMessage(text, sessionId, {
    requestId, llmPin, systemPrompt, attachments: attachmentsForSend(attachments), retrySharedTurn: !!original,
    onSharedSubmit: () => {
      // A renderer lost with the HTTP POST in flight may only check its receipt.
      if (!current()) return false;
      rememberInterrupted(sessionId, { ...message, delivery: 'unconfirmed' });
    },
    onSessionReady: () => {
      if (!current()) return;
      markLocalDraft(sessionId, false);
      useChat.setState(state => {
        if (!state.sessions.some(session => session.id === sessionId && session.localDraft)) return state;
        return { sessions: state.sessions.map(session => session.id === sessionId
          ? { ...session, localDraft: false } : session) };
      });
    },
    onLegacy: () => {
      update(outbound => outbound.filter(item => item.id !== requestId));
      if (!current()) return false;
      if (legacyEditMessageId) return useChat.getState().editUserMessage(sessionId, legacyEditMessageId, text);
      useChat.getState().addUserMessage(sessionId, text, attachments);
    },
    onRejected: rejected,
    onSettled: settled,
  });
  return true;
}

export function retryTypedChat(connection: OpenAgentWS, sessionId: string, id: string) {
  const state = useChat.getState();
  if (state.activeSessionId !== sessionId) return false;
  const session = state.sessions.find(item => item.id === sessionId);
  const row = session?.outbound?.find(item => item.id === id);
  if (!row || session?.accessRevoked || !(row.delivery === 'unconfirmed' || (row.delivery === 'failed' && row.retryable))) return false;
  return submitTypedChat(connection, sessionId, row.text, { attachments: row.attachments }, row);
}
