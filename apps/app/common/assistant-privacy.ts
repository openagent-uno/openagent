import type { ChatMessage } from './types';

const label = /\b(?:password|passphrase|passcode|pwd|api[ _-]?key|access[ _-]?token|client[ _-]?secret)\b(?:\*\*|__|`(?=[ \t]*[:=(]))?[ \t]*(?:(:|=|is\b|è(?!\w))(?:(?:\*\*|__)(?=[ \t]))?[ \t]*)?(?:\([ \t]*)?/gi;
const closing: Record<string, string> = { '“': '”', '‘': '’' };
const mask = '••••••';

/** Only explicit disclosures in prose. An unfinished quotation is already
 * sensitive on the first streamed character. Leave fenced examples alone. */
function sensitiveRanges(text: string): [number, number][] {
  const ranges: [number, number][] = [];
  let fence = '';
  for (const { 0: line, index } of text.matchAll(/[^\r\n]+/g)) {
    const marker = line.match(/^\s*(`{3,}|~{3,})/)?.[1];
    if (marker) {
      if (!fence) fence = marker;
      else if (marker.startsWith(fence)) fence = '';
      continue;
    }
    if (fence) continue;
    let covered = 0;
    for (const match of line.matchAll(label)) {
      if (match.index < covered) continue;
      let start = match.index + match[0].length;
      const rest = line.slice(start);
      const opener = rest.match(/^(?:\*\*|__)?([`"'“‘])|^(\*\*|__)/);
      let end: number;
      if (opener) {
        // Closing quotes around the label and English possessives are prose.
        if (!match[1] && !match[0].includes('(') && (!opener[1] || !/[ \t]$/.test(match[0]))) continue;
        start += opener[0].length;
        const quote = opener[1] || opener[2];
        end = line.indexOf(closing[quote] ?? quote, start);
        if (end < 0) end = line.length;
      } else {
        // A bare value needs an assignment. "The password is expired" and
        // ordinary instructions about passwords are not credentials.
        if (match[1] !== ':' && match[1] !== '=') continue;
        const value = rest.match(/^[^\s`]+/)?.[0];
        if (!value || /^(?:\$\{\w+\}|<[^>]+>|\{\{.+\}\}|process\.env\.\w+|os\.environ.*|\[redacted\]|••+)$/.test(value)) continue;
        end = start + value.length;
      }
      covered = end;
      if (end > start) ranges.push([index + start, index + end]);
    }
  }
  return ranges;
}

/** Scan the whole utterance so ordered parts and intervening tools cannot
 * split a credential away from its label. Offsets refer to unmodified text. */
function internalHeader(text: string): number {
  const offset = text.search(/<openagent-turn-context>|<session-id>|Private procedure for this task only\.|Personal defaults for this user only\./i);
  if (offset >= 0) return offset;
  // A partial XML header can be the last fragment received before a disconnect.
  const start = text.lastIndexOf('<');
  if (start < 0 || text.length - start > 24) return text.length;
  const tail = text.slice(start).toLowerCase();
  return tail.length > 1 && ('<openagent-turn-context>'.startsWith(tail) || '<session-id>'.startsWith(tail))
    ? start : text.length;
}

function protectChunks(chunks: string[]): string[] {
  const text = chunks.join('');
  const cut = internalHeader(text);
  const prose = text.slice(0, cut);
  const ranges = prose.search(label) < 0 ? [] : sensitiveRanges(prose);
  if (cut < text.length) ranges.push([cut, text.length]);
  if (!ranges.length) return chunks;
  let offset = 0;
  let range = 0;
  return chunks.map(chunk => {
    const start = offset;
    offset += chunk.length;
    let result = '';
    let cursor = 0;
    while (range < ranges.length && ranges[range][0] < offset) {
      const [from, to] = ranges[range];
      if (to > start + cursor && chunk.length) {
        result += chunk.slice(cursor, Math.max(cursor, from - start)) + mask;
        cursor = Math.min(chunk.length, to - start);
      }
      if (to > offset) break;
      range++;
    }
    return result + chunk.slice(cursor);
  });
}

export function protectAssistantText(text: string): string {
  return protectChunks([text])[0];
}

/** Apply after tool placement and before windowing. The chat store, tool
 * offsets, non-text parts and user inputs remain untouched. */
export function protectAssistantRows(rows: readonly ChatMessage[]): readonly ChatMessage[] {
  let output: ChatMessage[] | undefined;
  let group: number[] = [];
  function flush() {
    if (!group.length) return;
    const plain = group.map(i => rows[i].text);
    const parts = group.some(i => rows[i].parts?.length) ? group.flatMap(i => {
      const row = rows[i];
      return row.parts?.length ? row.parts.flatMap(p => p.kind === 'text' ? [p.text] : []) : [row.text];
    }) : plain;
    const safeText = protectChunks(plain);
    const safeParts = parts === plain ? safeText : protectChunks(parts);
    if (plain !== safeText || parts !== safeParts) {
      output ??= [...rows];
      let part = 0;
      for (const [position, i] of group.entries()) {
        const row = rows[i];
        const safe = row.parts?.map(p => p.kind === 'text' ? { ...p, text: safeParts[part++] } : p);
        if (!row.parts?.length) part++;
        output[i] = { ...row, text: safeText[position], parts: safe };
      }
    }
    group = [];
  }
  for (const [i, row] of rows.entries()) {
    if (row.role === 'user' || row.role === 'compaction') flush();
    if (row.role !== 'assistant') continue;
    if (group.length && rows[group[0]].providerRunId !== row.providerRunId) flush();
    group.push(i);
  }
  flush();
  return output ?? rows;
}
