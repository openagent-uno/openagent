/**
 * PersonalNotices — what the agent must tell this person, over any screen.
 *
 * Each card stays until it is opened or dismissed; doing either on one device
 * removes it from the others. When the window is not in front, a system
 * notification says the same once.
 */

import { router } from 'expo-router';
import { useEffect } from 'react';
import { StyleSheet, Text, View } from 'react-native';
import type { PersonalNotice } from '../services/api';
import { notifyWhenAway } from '../services/systemNotification';
import { useConnection } from '../stores/connection';
import { noticeRoute, useNotices, watchNotices } from '../stores/notices';
import { colors, font, radius } from '../theme';
import Button from './Button';
import Notice from './Notice';

const SHOWN = 3;

function open(notice: PersonalNotice) {
  router.push(noticeRoute(notice) as any);
  void useNotices.getState().dismiss(notice.id);
}

export default function PersonalNotices() {
  const ws = useConnection((s) => s.ws);
  const notices = useNotices((s) => s.notices);
  const dismiss = useNotices((s) => s.dismiss);

  useEffect(() => {
    if (!ws) return;
    return watchNotices(ws, (notice) => { void notifyWhenAway(notice.title, notice.body, () => open(notice)); });
  }, [ws]);

  if (!ws || !notices.length) return null;
  const hidden = notices.length - SHOWN;
  return (
    <View style={styles.stack} pointerEvents="box-none">
      {notices.slice(0, SHOWN).map((notice) => (
        <Notice key={notice.id} tone="warning" style={styles.card} onDismiss={() => { void dismiss(notice.id); }}>
          <Text style={styles.title}>{notice.title}</Text>
          <Text style={styles.body}>{notice.body}</Text>
          <Button variant="secondary" size="sm" label="Open run" style={styles.open} onPress={() => open(notice)} />
        </Notice>
      ))}
      {hidden > 0 && <Text style={styles.more}>{`${hidden} more`}</Text>}
    </View>
  );
}

const styles = StyleSheet.create({
  stack: {
    position: 'absolute', top: 56, right: 16, left: 16, zIndex: 250, gap: 8, alignItems: 'flex-end',
  },
  card: {
    width: '100%', maxWidth: 380, padding: 12,
    backgroundColor: colors.panelBgSolid,
    borderWidth: 1, borderColor: colors.borderStrong, borderRadius: radius.lg,
  },
  title: { fontFamily: font.sans, fontSize: 13, fontWeight: '600', color: colors.text },
  body: { fontFamily: font.sans, fontSize: 12, lineHeight: 17, color: colors.textSecondary, marginTop: 4 },
  open: { alignSelf: 'flex-start', marginTop: 10 },
  more: { fontFamily: font.sans, fontSize: 12, color: colors.textMuted },
});
