import { createContext, useCallback, useContext, useRef, useState, type ReactNode } from 'react';
import { useRouter } from 'expo-router';
import { Modal, Platform, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import Feather from '@expo/vector-icons/Feather';
import { accountAgentPresentation } from '../../common/account-target-recovery';
import { chatSessionIntent } from '../../common/search-navigation';
import { useChat } from '../stores/chat';
import { useConnection } from '../stores/connection';
import { colors, radius } from '../theme';
import Button from './Button';

type SessionDestination = { accountId: string; sessionId: string; text: string }
  | { accountId: string; sessionId?: never; text?: never };
const HandoffContext = createContext<((destination: SessionDestination) => void) | null>(null);

export const useSessionHandoff = () => useContext(HandoffContext);

async function selectSessionAgent(id: string) {
  const connection = useConnection.getState();
  if (!connection.accounts.some(account => account.id === id)) throw new Error('This agent is no longer saved.');
  const selecting = connection.selectAccount(id);
  return new Promise<void>((resolve, reject) => {
    const settle = (error?: string) => {
      clearTimeout(timer);
      unsubscribe();
      if (error) reject(new Error(error));
      else resolve();
    };
    const check = () => {
      const state = useConnection.getState();
      if (state.activeAccountId !== id) settle('Agent selection changed. The draft is still here.');
      else if (state.isConnected && !state.isReconnecting) settle();
      else if (!state.isConnecting && !state.isReconnecting) settle(state.error || 'Could not connect to this agent.');
    };
    const unsubscribe = useConnection.subscribe(check);
    const timer = setTimeout(() => settle('Connecting took too long. You can try again.'), 35_000);
    void selecting.then(check, () => settle('Could not connect to this agent.'));
    check();
  });
}

/** This lives above the account-keyed navigator, so the review survives reauthentication. */
export function SessionHandoffProvider({ children }: { children: ReactNode }) {
  const router = useRouter();
  const accounts = useConnection(state => state.accounts);
  const [handoff, setHandoff] = useState<SessionDestination | null>(null);
  const [target, setTarget] = useState<string | null>(null);
  const [text, setText] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const attemptedTarget = useRef<string | null>(null);
  const open = useCallback((next: SessionDestination) => {
    if (submitting.current) return;
    setHandoff(next);
    setText(next.text ?? '');
    setTarget(next.sessionId ? null : next.accountId);
    setError(null);
    attemptedTarget.current = null;
  }, []);
  const close = () => {
    if (submitting.current) return;
    setHandoff(null);
    setText('');
  };
  const openDraft = async () => {
    if (!handoff || !target || (handoff.sessionId && !text.trim()) || submitting.current) return;
    const active = useConnection.getState().activeAccountId;
    const chat = useChat.getState();
    const source = chat.sessions.find(session => session.id === handoff.sessionId);
    // On the first attempt, verify the reviewed source is still the active chat.
    // After an unsuccessful connection, allow retry of that exact destination.
    if (attemptedTarget.current === null
      ? active !== handoff.accountId || (handoff.sessionId !== undefined && (
          chat.activeSessionId !== handoff.sessionId || !source || source.accessRevoked || source.isProcessing))
      : active !== attemptedTarget.current || target !== attemptedTarget.current) {
      setError('The source or destination changed. Open the handoff again from the source chat.');
      return;
    }
    submitting.current = true;
    attemptedTarget.current = target;
    setBusy(true);
    setError(null);
    try {
      await selectSessionAgent(target);
      const connection = useConnection.getState();
      if (connection.activeAccountId !== target || !connection.isConnected || connection.isReconnecting) {
        throw new Error('The destination agent is no longer ready.');
      }
      const targetChat = useChat.getState();
      const id = targetChat.createSession();
      if (handoff.sessionId) targetChat.setDraftInput(id, text);
      targetChat.requestChatDestination(id);
      router.replace(chatSessionIntent(id) as any);
      setHandoff(null);
      setText('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not open the handoff draft.');
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  };

  const isHandoff = !!handoff?.sessionId;
  const destinations = isHandoff ? accounts.filter(account => account.id !== handoff.accountId) : accounts;
  const dialogTitle = isHandoff ? 'Continue on another agent' : 'Choose session host';
  return (
    <HandoffContext.Provider value={open}>
      {children}
      <Modal visible={handoff !== null} transparent animationType={Platform.OS === 'web' ? 'none' : 'fade'} onRequestClose={close}>
        <View style={styles.overlay}>
          <Pressable style={StyleSheet.absoluteFill} onPress={close} disabled={busy}
            accessible={false} testID="session-destination-backdrop" />
          <View style={styles.dialog} accessibilityViewIsModal>
            <View style={styles.header}>
              <Text style={styles.title} accessibilityRole="header">{dialogTitle}</Text>
              <Pressable accessibilityRole="button" accessibilityLabel={isHandoff ? 'Close handoff' : 'Close session hosts'}
                disabled={busy} onPress={close} style={[styles.close, busy && styles.closeDisabled]}
                {...(Platform.OS === 'web' ? { className: 'oa-side-row' } as any : {})}>
                <Feather name="x" size={16} color={colors.textSecondary} />
              </Pressable>
            </View>
            <Text style={styles.copy}>{isHandoff
              ? 'Review the recent excerpts and choose a destination. They open as an unsent draft.'
              : 'The selected agent runs the new session on its host.'}</Text>
            <ScrollView accessibilityRole="radiogroup" style={styles.destinations} keyboardShouldPersistTaps="handled">
              {destinations.map(account => {
                const { primary, alias } = accountAgentPresentation(account);
                const name = account.agentDisplayName || alias || primary;
                const selected = account.id === target;
                const targetDetails = [name !== primary ? primary : null, account.network].filter(Boolean).join(' · ');
                const disabled = busy || (attemptedTarget.current !== null && !selected);
                return (
                  <Pressable key={account.id} onPress={() => setTarget(account.id)}
                    accessibilityRole="radio" accessibilityLabel={name} accessibilityState={{ checked: selected, disabled }}
                    disabled={disabled}
                    {...(Platform.OS === 'web' ? { className: 'oa-side-row' } as any : {})}
                    style={[styles.destination, selected && styles.selected]}>
                    <Feather name={selected ? 'check-circle' : 'circle'} size={15} color={selected ? colors.accent : colors.textMuted} />
                    <Text style={styles.name} numberOfLines={1}>{name}</Text>
                    {!!targetDetails && <Text style={styles.copy} numberOfLines={1}>{targetDetails}</Text>}
                  </Pressable>
                );
              })}
            </ScrollView>
            {isHandoff && <TextInput value={text} onChangeText={setText} accessibilityLabel="Handoff draft" multiline
              editable={!busy} style={styles.preview} />}
            {error && <Text accessibilityRole="alert" style={styles.error}>{error}</Text>}
            <View style={styles.actions}>
              <Button label="Cancel" variant="secondary" disabled={busy} onPress={close} />
              <Button label={busy ? 'Connecting…' : isHandoff ? 'Open draft' : 'New session'} disabled={busy || !target || (isHandoff && !text.trim())} onPress={() => void openDraft()} />
            </View>
          </View>
        </View>
      </Modal>
    </HandoffContext.Provider>
  );
}

const styles = StyleSheet.create({
  overlay: { flex: 1, justifyContent: 'center', alignItems: 'center', padding: 18, backgroundColor: 'rgba(2, 4, 10, 0.53)' },
  dialog: { width: 540, maxWidth: '100%', maxHeight: '94%', minHeight: 0, borderRadius: radius.xl, borderWidth: 1, borderColor: colors.border, padding: 20, gap: 12, backgroundColor: colors.bg },
  header: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  title: { flex: 1, color: colors.text, fontSize: 17, fontWeight: '700' },
  close: { width: 32, height: 32, alignItems: 'center', justifyContent: 'center', borderRadius: radius.md },
  closeDisabled: { opacity: 0.4 },
  copy: { color: colors.textSecondary, fontSize: 13, lineHeight: 18, flexShrink: 1 },
  destinations: { maxHeight: 132, flexGrow: 0 },
  destination: { flexDirection: 'row', alignItems: 'center', gap: 9, paddingHorizontal: 10, minHeight: 36, borderRadius: radius.sm },
  selected: { backgroundColor: colors.accentSoft },
  name: { color: colors.text, fontSize: 13, fontWeight: '600', flexShrink: 1 },
  preview: { minHeight: 85, height: 190, flexShrink: 1, textAlignVertical: 'top', borderRadius: radius.md, borderWidth: 1, borderColor: colors.border, color: colors.text, backgroundColor: colors.codeBg, padding: 10, fontSize: 13, lineHeight: 18 },
  actions: { flexDirection: 'row', justifyContent: 'flex-end', gap: 8 },
  error: { color: colors.error, fontSize: 13 },
});
