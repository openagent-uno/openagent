import type { ChatMessage } from './types';
import type { SharedSnapshot } from './collaboration';

/** A failed turn can publish both a final answer and its error signal. */
export function isFailureReply(message: ChatMessage | undefined, error: string): boolean {
  return message?.role === 'assistant' && (message.text === error || message.text === `Error: ${error}`);
}

/** Reconcile by durable run identity. Equal text from different turns is distinct. */
export function mergeSharedTranscript(previous: ChatMessage[], snapshot: SharedSnapshot): ChatMessage[] {
  const turns = new Set(snapshot.turns.map(t => t.id));
  const observedRuns = new Set(snapshot.turns.filter(t => t.runId && t.providerRunId).map(t => t.providerRunId));
  const durableRuns = new Map<string, ChatMessage[]>();
  for (const message of previous) {
    if (message.sharedTurnId || !message.providerRunId) continue;
    const group = durableRuns.get(message.providerRunId) ?? [];
    group.push(message);
    if (message.transcriptAfter) group.push(...message.transcriptAfter);
    durableRuns.set(message.providerRunId, group);
  }
  // Keep the canonical user and tool anchors even while streaming. An
  // overlapping page must update those rows in place, never introduce a
  // second copy of the input or detach the scrolling anchor.
  const base = previous.filter(message => !message.sharedTurnId
    || (!turns.has(message.sharedTurnId) && !observedRuns.has(message.providerRunId)));
  const indices = new Map(base.map((m, i) => [m, i]));
  for (const turn of snapshot.turns) {
    if (!turn.runId) continue; // Native transports have their own live reducer.
    const response = turn.messages.find(message => message.role === 'assistant');
    const durable = turn.providerRunId ? durableRuns.get(turn.providerRunId) : undefined;
    const durableReplies = durable?.filter(isTerminalAssistant) ?? [];
    if (durableReplies.length && (turn.active || durable?.some(m => m.transcriptSegment)
      || durableReplies.some(m => m.durableStatus && m.durableStatus !== 'complete'))) continue;
    const error = turn.error;
    const errorDisplayed = error && (durableReplies.length ? durableReplies : turn.messages)
      .some(message => isFailureReply(message, error));
    const hasPositions = turn.tools?.some(tool => tool.afterText !== undefined);
    // Only reuse positions for the exact canonical answer. A protected or
    // revised answer must not recover any obsolete streamed text or cards.
    const canonical = durableReplies.length === 1 && response && hasPositions
      && durableReplies[0].text === response.text ? durableReplies[0] : undefined;
    const responseId = canonical?.id ?? (response ? `shared:${turn.id}:${response.id}` : undefined);

    const toolRows = (turn.tools ?? []).map((tool, order): ChatMessage => ({
      id: `shared:${turn.id}:tool:${tool.id}`, sharedTurnId: turn.id, role: 'tool', text: '',
      toolInfo: tool.toolInfo, providerRunId: turn.providerRunId, timestamp: tool.timestamp * 1000,
      ...(responseId !== undefined && tool.afterText !== undefined
        ? { toolPosition: { messageId: responseId, afterText: tool.afterText, order } } : {}),
    }));
    if (durable) {
      if (canonical || !durableReplies.length) {
        const byCall = new Map(durable.filter(m => m.role === 'tool' && m.toolInfo?.tool_call_id)
          .map(m => [m.toolInfo!.tool_call_id, m]));
        for (const tool of toolRows) {
          const current = byCall.get(tool.toolInfo!.tool_call_id);
          if (!current) {
            // Once published, never graft an unpositioned observer card
            // onto a protected or revised answer.
            if (!canonical || tool.toolPosition) base.push(tool);
            continue;
          }
          const index = indices.get(current);
          if (index !== undefined && (tool.toolPosition || current.streaming)) {
            base[index] = {
              ...current, toolPosition: tool.toolPosition,
              toolInfo: current.streaming ? tool.toolInfo : current.toolInfo,
            };
          }
        }
      }
      // Acceptance can persist the user row before the completed reply is
      // projected. A durable input or tool is not a replacement for the reply.
      if (!durableReplies.length && response) {
        base.push({
          ...response, id: `shared:${turn.id}:${response.id}`, sharedTurnId: turn.id,
          providerRunId: turn.providerRunId, timestamp: response.timestamp * 1000,
          ...(turn.active ? { streaming: true } : {}),
        });
      }
      if (error && !errorDisplayed) {
        base.push({ id: `shared:${turn.id}:error`, sharedTurnId: turn.id,
          providerRunId: turn.providerRunId, role: 'assistant', text: error,
          timestamp: (turn.finishedAt || turn.startedAt) * 1000 });
      }
      continue;
    }
    for (const message of turn.messages) base.push({
      ...message, id: `shared:${turn.id}:${message.id}`, sharedTurnId: turn.id,
      providerRunId: turn.providerRunId, timestamp: message.timestamp * 1000,
      streaming: turn.active && message.role === 'assistant',
    });
    base.push(...toolRows);
    if (error && !errorDisplayed) base.push({ id: `shared:${turn.id}:error`, sharedTurnId: turn.id,
      providerRunId: turn.providerRunId, role: 'assistant', text: error,
      timestamp: (turn.finishedAt || turn.startedAt) * 1000 });
  }
  // An imported message can have an earlier timestamp than its predecessor.
  // Keep the authoritative page order when a live snapshot arrives.
  const saved = base.filter(m => m.ordinal != null).sort((a, b) => a.ordinal! - b.ordinal!);
  return mergeOutboundTranscript(saved, base.filter(m => m.ordinal == null));
}

export function unconfirmedMessages(
  outbound: ChatMessage[] | undefined, messages: readonly ChatMessage[], snapshot?: SharedSnapshot,
): ChatMessage[] | undefined {
  if (!outbound?.length) return undefined;
  const confirmed = new Set(messages.filter(message => message.role === 'user'
    || (!message.sharedTurnId && hasTerminalReply(message))).map(message => message.providerRunId));
  for (const turn of snapshot?.turns ?? []) if (turn.runId) confirmed.add(turn.runId);
  const remaining = outbound.filter(message => !confirmed.has(message.providerRunId));
  return remaining.length === outbound.length ? outbound : remaining.length ? remaining : undefined;
}

/** Insert local sends by time without changing the order of durable rows. */
export function mergeOutboundTranscript(
  messages: ChatMessage[], outbound: readonly ChatMessage[] | undefined,
): ChatMessage[] {
  if (!outbound?.length) return messages;
  const local = [...outbound].sort((a, b) => a.timestamp - b.timestamp);
  const merged: ChatMessage[] = [];
  let index = 0;
  for (const message of messages) {
    while (index < local.length && local[index].timestamp < message.timestamp) {
      merged.push(local[index++]);
    }
    merged.push(message);
  }
  return [...merged, ...local.slice(index)];
}

function isTerminalAssistant(message: ChatMessage): boolean {
  return message.role === 'assistant' && !message.streaming
    && (!message.pageAnchorId || message.durableStatus === 'cancelled'
      || message.durableStatus === 'interrupted' || message.durableStatus === 'failed');
}

export function hasTerminalReply(message: ChatMessage): boolean {
  return isTerminalAssistant(message) || !!message.transcriptAfter?.some(isTerminalAssistant);
}

/** Keep a finalized reply through a reconnect until its exact run is projected. */
export function reconcileSharedReplies(
  previous: readonly ChatMessage[], canonical: ChatMessage[],
): ChatMessage[] {
  const admitted = new Set<string>();
  const published = new Set<string>();
  const inputs = new Set<string>();
  const ids = new Set<string>();
  for (const message of canonical) {
    ids.add(message.id);
    const run = message.providerRunId;
    if (message.sharedTurnId || !run) continue;
    if (message.role === 'user') inputs.add(run);
    // A long run can fill the entire tail with tools.
    if (message.role === 'user' || message.role === 'tool') admitted.add(run);
    if (hasTerminalReply(message)) published.add(run);
  }
  // An empty/pruned observer can precede the first durable read of a
  // freshly admitted turn. Keep its input and partial together until then.
  // Never recover previously canonical inputs omitted by a newer page.
  const pending = new Set(previous.filter(m => m.sharedTurnId && m.role === 'user' && m.providerRunId)
    .map(m => m.providerRunId));
  const keep = (m: ChatMessage) => {
    const run = m.providerRunId;
    if (!m.sharedTurnId || !run) return true;
    if (published.has(run)) return false;
    return m.role !== 'user' || !inputs.has(run);
  };
  const current = canonical.filter(keep);
  const missing = previous.filter(m => m.sharedTurnId && m.providerRunId
    && (m.role === 'user' || m.role === 'assistant') && !ids.has(m.id) && keep(m)
    && (admitted.has(m.providerRunId) || pending.has(m.providerRunId)))
    .map(m => m.streaming ? { ...m, streaming: false } : m);
  return mergeOutboundTranscript(current, missing);
}

/** An older page may lack its final placement metadata. Match each loaded
 * fragment in order against the published reply, preserving omitted prose.
 * A paragraph separator alone is already represented by the row boundary.
 * Never infer positions for rich parts or reuse text from a revised draft. */
function placePublishedSegments(
  tools: ChatMessage[], answer: ChatMessage, gaps: Map<ChatMessage, string>,
): boolean {
  const segments = [...tools, answer];
  const rich = (parts: ChatMessage['parts']) => (parts ?? [])
    .filter(part => part.kind !== 'text').map(part => JSON.stringify(part));
  const expected = rich(answer.parts ?? answer.attachments?.map(attachment => ({ kind: 'attachment', attachment })));
  const loaded = segments.flatMap(row => rich(row.transcriptSegment!.parts));
  if (expected.length !== loaded.length || expected.some((part, i) => part !== loaded[i])) return false;
  let cursor = 0;
  for (const row of segments) {
    const text = row.transcriptSegment!.text;
    const start = row === answer ? answer.text.length - text.length : answer.text.indexOf(text, cursor);
    if (start < cursor || (row === answer && !answer.text.endsWith(text))) return false;
    const gap = answer.text.slice(cursor, start);
    if (gap.trim()) {
      if (!tools.length || loaded.length) return false;
      gaps.set(row, gap);
    }
    cursor = start + text.length;
  }
  return true;
}

/** Split only the rendered reply. Keep durable rows and pagination anchors
 * intact in the store. Tool updates keep their card ID. */
export function placeSharedTools(messages: readonly ChatMessage[]): readonly ChatMessage[] {
  if (messages.some(message => message.transcriptAfter)) {
    messages = messages.flatMap(m => m.transcriptAfter ? [m, ...m.transcriptAfter] : [m]);
  }
  if (messages.some(message => message.transcriptSegment)) {
    const durable = new Set<string | undefined>();
    const incomplete = new Set<string>();
    const prefix = new Map<string, ChatMessage[]>();
    const gaps = new Map<ChatMessage, string>();
    for (const row of messages) {
      if (!row.transcriptSegment) continue;
      const run = row.providerRunId;
      durable.add(run);
      if (!run) continue; // Native replies are split by their own reducer.
      if (row.role === 'tool') {
        const pieces = prefix.get(run) ?? [];
        pieces.push(row);
        prefix.set(run, pieces);
      } else if (row.role === 'assistant' && !placePublishedSegments(prefix.get(run) ?? [], row, gaps)) {
        incomplete.add(run);
      }
    }
    // A live observer can still be attached to a published turn. Apply each
    // placement once, and only within its run.
    const live = placeLiveTools(messages, durable);
    return live.flatMap((message): ChatMessage[] => {
      const segment = message.transcriptSegment;
      if (!segment || (message.providerRunId && incomplete.has(message.providerRunId))) return [message];
      const gap = gaps.get(message);
      const before: ChatMessage[] = gap ? [{
        text: gap, id: `before-segment:${message.id}`, role: 'assistant', pageAnchorId: message.id,
        ordinal: message.ordinal, timestamp: message.timestamp, providerRunId: message.providerRunId,
      }] : [];
      if (message.role === 'assistant') {
        return [...before, { ...message, ...segment, attachments: undefined }];
      }
      if (message.role !== 'tool' || (!segment.text && !segment.parts.length)) return [message];
      return [...before, {
        ...segment, id: `before-tool:${message.id}`, role: 'assistant', pageAnchorId: message.id,
        ordinal: message.ordinal, timestamp: message.timestamp, providerRunId: message.providerRunId,
        model: message.model,
      }, message];
    });
  }
  return placeLiveTools(messages);
}

function placeLiveTools(messages: readonly ChatMessage[], durable?: ReadonlySet<string | undefined>): readonly ChatMessage[] {
  if (!messages.some(message => message.toolPosition)) return messages;
  const replies = new Map(messages.filter(m => m.role === 'assistant').map(m => [m.id, m]));
  const toolsByReply = new Map<string, ChatMessage[]>();
  const placed = new Set<ChatMessage>();
  for (const tool of messages) {
    const position = tool.toolPosition;
    if (tool.role !== 'tool' || !position || !replies.has(position.messageId) || durable?.has(tool.providerRunId)) continue;
    const tools = toolsByReply.get(position.messageId) ?? [];
    tools.push(tool);
    toolsByReply.set(position.messageId, tools);
    placed.add(tool);
  }
  if (!placed.size) return messages;
  return messages.flatMap(message => {
    if (placed.has(message)) return [];
    const tools = toolsByReply.get(message.id);
    if (!tools) return [message];
    tools.sort((a, b) => a.toolPosition!.order - b.toolPosition!.order);
    return splitReply(message, tools);
  });
}

/** Slice only an exact public answer. The same operation handles a live
 * response receipt and the collaboration observer's Unicode offsets. */
export function replySegments(message: ChatMessage, ends: readonly number[]) {
  const characters = Array.from(message.text);
  const original = message.parts ?? [];
  if (original.length && original.map(p => p.kind === 'text' ? p.text : '').join('') !== message.text) return null;
  let offset = 0;
  let partIndex = 0;
  let partOffset = 0;
  return [...ends, characters.length].map((requested, index) => {
    const end = Math.max(offset, Math.min(requested, characters.length));
    const text = characters.slice(offset, end).join('');
    offset = end;
    let remaining = text.length;
    const final = index === ends.length;
    const parts: NonNullable<ChatMessage['parts']> = [];
    while (partIndex < original.length && (remaining > 0 || final)) {
      const part = original[partIndex];
      if (part.kind !== 'text') {
        parts.push(part);
      } else {
        const length = Math.min(remaining, part.text.length - partOffset);
        if (length) parts.push({ ...part, text: part.text.slice(partOffset, partOffset + length) });
        remaining -= length;
        partOffset += length;
        if (partOffset < part.text.length) break;
      }
      partIndex++;
      partOffset = 0;
    }
    return { text, parts, attachments: final && !original.length ? message.attachments : undefined };
  });
}

function splitReply(message: ChatMessage, tools: ChatMessage[]): ChatMessage[] {
  const segments = replySegments(message, tools.map(tool => tool.toolPosition!.afterText));
  if (!segments) return [...tools, message];
  const rows: ChatMessage[] = [];
  let first = true;
  for (const [index, { text, parts, attachments }] of segments.entries()) {
    if (text || parts.length || attachments?.length) {
      rows.push({
        ...message, id: first ? message.id : `${message.id}:after:${tools[index - 1].id}`,
        text, parts: parts.length ? parts : undefined, attachments,
        streaming: index === tools.length && message.streaming,
      });
      first = false;
    }
    if (index < tools.length) rows.push(tools[index]);
  }
  return rows;
}
