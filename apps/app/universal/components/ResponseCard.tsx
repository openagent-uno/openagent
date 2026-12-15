import { useEffect, useRef, useState } from 'react';
import { Platform, View, Text } from 'react-native';
import { ResponseBlock } from '@openagent/response-ui/native';
import type { MessagePart } from '../../common/ui-views';
import { useConnection } from '../stores/connection';
import { responseThumbnail } from '../services/api';
import { bytesToBase64 } from '../services/voice/encoding';
import { colors } from '../theme';

type Block = Extract<MessagePart, {kind:'ui_block'}>['block'];
type Props = { block: Block; parts: MessagePart[]; onAsk?: (text: string) => void };

export default function ResponseCard({block, parts, onAsk}: Props) {
  const account = useConnection(state => state.activeAccountId);
  const host = useRef<View>(null);
  const [visible, setVisible] = useState(Platform.OS !== 'web' || typeof IntersectionObserver === 'undefined');
  const [previews, setPreviews] = useState<{key:string; images: Record<string,string>}>();
  const requested = new Set(Array.isArray(block.items)
    ? block.items.slice(0, 40).map(item => item?.imageId).filter(id => typeof id === 'string')
    : []);
  // Do not load a thumbnail from an arbitrary ID embedded by the model.
  const selected = parts.flatMap(p => p.kind === 'attachment' && p.attachment.type === 'image' &&
    p.attachment.artifact_id && requested.has(p.attachment.artifact_id) ? [p.attachment] : []).slice(0, 6);
  const key = JSON.stringify([account, selected]);

  useEffect(() => {
    if (visible || !host.current) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (entry?.isIntersecting) setVisible(true);
    }, {rootMargin: '200px'});
    observer.observe(host.current as unknown as Element);
    return () => observer.disconnect();
  }, [visible]);

  useEffect(() => {
    if (!visible) return;
    const abort = new AbortController();
    const images: Record<string,string> = Object.create(null);
    const urls: string[] = [];
    const [, attachments] = JSON.parse(key);
    if (!attachments.length) return;
    void (async () => {
      for (const ref of attachments) {
        const result = await responseThumbnail(ref, abort.signal).catch(() => null);
        if (abort.signal.aborted) return;
        if (!result) continue;
        if (Platform.OS === 'web') {
          const url = URL.createObjectURL(new Blob([result.data], {type:result.mime}));
          urls.push(url);
          images[ref.artifact_id] = url;
        } else {
          images[ref.artifact_id] = 'data:' + result.mime + ';base64,' + bytesToBase64(new Uint8Array(result.data));
        }
      }
      if (Object.keys(images).length) setPreviews({key,images});
    })();
    return () => {
      abort.abort();
      urls.forEach(url => URL.revokeObjectURL(url));
    };
  }, [key, visible]);

  return <View ref={host} style={{width:'100%', minHeight:48}}>
    {visible ? <ResponseBlock block={block} onAsk={onAsk}
      images={previews?.key === key ? previews.images : undefined}
      theme={{background:colors.surface, color:colors.text, muted:colors.textSecondary,
        border:colors.border, accent:colors.accent}} />
      : <Text style={{color:colors.text}}>{block.fallback}</Text>}
  </View>;
}
