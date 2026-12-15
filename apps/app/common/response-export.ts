import type { ChatMessage } from './types.ts';
import type { AttachmentRef } from './attachments.ts';

/** Preserve the visible sequence. Never include storage references or an executable spec. */
export function transcriptBody(message: Pick<ChatMessage,'text'|'parts'|'attachments'>): string {
  const blocks: string[] = [];
  const seen = new Set<string>();
  function file(ref: AttachmentRef) {
    if (ref.artifact_id && seen.has(ref.artifact_id)) return;
    if (ref.artifact_id) seen.add(ref.artifact_id);
    const name = safeFilename(ref.filename).replaceAll('`', '_');
    const caption = ref.caption && ref.caption !== message.text ? ' — ' + ref.caption : '';
    blocks.push('- attached ' + ref.type + ': `' + name + '`' + caption);
  }
  if (message.parts?.length) {
    for (const part of message.parts) {
      if (part.kind === 'attachment') file(part.attachment);
      if (part.kind === 'text' && part.text) blocks.push(part.text);
      if (part.kind === 'ui_block') blocks.push(part.block.fallback);
      if (part.kind === 'ui_view') blocks.push('_Interactive view (revision ' + part.revision + ')_');
    }
  } else {
    if (message.text) blocks.push(message.text);
    for (const ref of message.attachments ?? []) file(ref);
  }
  return blocks.join('\n\n') || '_(empty)_';
}

export function safeFilename(name: string): string {
  const base = name.split(/[\\/]/).at(-1)?.replace(/[\x00-\x1f:*?"<>|%#]/g, '_').replace(/^\.+/, '').trim();
  return base?.slice(-150) || 'attachment';
}

/** Only canonical view paths. Raw paths, including traversal, must never become API routes. */
export function isViewAssetPath(path: string): boolean {
  const match = /^\/api\/ui\/views\/[A-Za-z0-9_-]+\/revisions\/[1-9][0-9]*\/assets\/([A-Za-z0-9][A-Za-z0-9_./-]{0,1023})$/.exec(path);
  return !!match && match[1].split('/').every(piece => piece && piece !== '.' && piece !== '..');
}
