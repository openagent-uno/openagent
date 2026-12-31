import { useCallback, useRef, useState } from 'react';
import { ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { useFocusEffect } from '@react-navigation/native';
import Button from '../../../components/Button';
import Card from '../../../components/Card';
import { useConfirm } from '../../../components/ConfirmDialog';
import { useHeaderInset } from '../../../components/screenHeader';
import { useConnection } from '../../../stores/connection';
import {
  changeLearning, createScheduledTask, currentAgentScope, exportMethod, personalLearning, type LearningChange, type PersonalLearning,
} from '../../../services/api';
import { colors, font } from '../../../theme';

export default function LearningScreen() {
  useConnection((s) => s.ws);
  const scope = currentAgentScope();
  return <PrivateSettings key={scope} scope={scope} />;
}

function PrivateSettings({ scope }: { scope: ReturnType<typeof currentAgentScope> }) {
  const inset = useHeaderInset();
  const confirm = useConfirm();
  const [profile, setProfile] = useState('');
  const [message, setMessage] = useState('');
  const [data, setData] = useState<PersonalLearning>();
  const [error, setError] = useState(false);
  const [busy, setBusy] = useState(true);
  const [refresh, reload] = useState(0);
  const current = useRef<AbortController | null>(null);
  useFocusEffect(useCallback(() => {
    const controller = new AbortController();
    current.current = controller;
    setBusy(true);
    setError(false);
    personalLearning(controller.signal).then(
      (value) => { if (!controller.signal.aborted && scope === currentAgentScope()) setData(value); },
      () => { if (!controller.signal.aborted) setError(true); },
    ).finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => { controller.abort(); setData(undefined); setProfile(''); setMessage(''); };
  }, [scope, refresh]));

  async function change(input: LearningChange) {
    const request = current.current;
    if (busy || !request) return;
    if ('clear_procedures' in input && !await confirm({
      title: 'Forget all procedures?',
      message: 'Remove all methods, their plans, earlier versions and drafts here, including hidden ones from unavailable notes. Your notes, defaults, chats and scheduled tasks will stay.',
      confirmLabel: 'Forget all',
    })) return;
    if ('action' in input && input.action === 'forget' && !await confirm({
      title: 'Forget this procedure?', message: 'This removes the saved procedure and its history.', confirmLabel: 'Forget',
    })) return;
    if (request.signal.aborted || scope !== currentAgentScope()) return;
    setBusy(true);
    try {
      const updated = await changeLearning(input);
      if (!request.signal.aborted && scope === currentAgentScope()) {
        setData(updated);
        if ('clear_procedures' in input) {
          setProfile('');
          setMessage('All procedures and drafts removed.');
        }
      }
    } catch {
      if (!request.signal.aborted) { setData(undefined); setError(true); }
    } finally {
      if (!request.signal.aborted) setBusy(false);
    }
  }

  async function importProfile() {
    try {
      const proposed: unknown = JSON.parse(profile);
      await change({ profile: proposed });
      setProfile('');
    } catch {
      setMessage('Paste a valid procedure profile.');
    }
  }

  async function showProfile(task: string, revision: string) {
    const request = current.current;
    if (!request || request.signal.aborted || scope !== currentAgentScope()) return;
    try {
      const value = await exportMethod(task, revision);
      if (!request.signal.aborted && scope === currentAgentScope()) {
        setProfile(JSON.stringify(value));
        setMessage('Your method is in the profile field below. Copy it to import on another account.');
      }
    } catch {
      if (!request.signal.aborted) setMessage('Only active methods independent of a document can be exported.');
    }
  }

  async function schedule(task: string, revision: string, steps: string) {
    const request = current.current;
    if (!request || busy || !await confirm({
      title: 'Save a disabled schedule?',
      message: 'This copies the steps into a scheduled task visible to task administrators. It will stay off until you review the source, timing and permissions. No messages will be sent.',
      confirmLabel: 'Save disabled',
    })) return;
    if (request.signal.aborted || scope !== currentAgentScope()) return;
    setBusy(true);
    try {
      // Consume the exact invitation before creating anything. A second
      // client with the same revision cannot create another schedule.
      const next = await changeLearning({ action: 'dismiss_schedule', task, revision });
      if (request.signal.aborted || scope !== currentAgentScope()) return;
      setData(next);
      await createScheduledTask({
        name: task.replace(/[:_-]/g, ' '), cron_expression: '0 9 * * 1', timezone: 'UTC', enabled: false,
        prompt: 'Prepare a ' + task.replace(/[:_-]/g, ' ') + ' draft. Use only authorized sources. If data is missing, stop and request it. Keep the result in this task. Do not send it.\n' + steps,
      });
      if (!request.signal.aborted) setMessage('Saved disabled. Review this schedule in Tasks before enabling it.');
    } catch {
      if (!request.signal.aborted) setMessage('Could not confirm creation. Check Tasks before trying again.');
    } finally {
      if (!request.signal.aborted) setBusy(false);
    }
  }

  const action = (label: string, input: LearningChange) => (
    <Button label={label} size="sm" variant={'action' in input && input.action === 'forget' ? 'danger' : 'secondary'}
      disabled={busy} onPress={() => { void change(input); }} />
  );
  return (
    <ScrollView contentContainerStyle={[styles.page, { paddingTop: inset + 16 }]}>
      <Text style={styles.title}>What I’ve learned</Text>
      <Text style={styles.detail}>Only you can see these defaults. Your latest instructions take priority in private chats. Approving a method saves its steps without running them.</Text>
      {error && <View><Text style={styles.detail}>Learning is unavailable or has changed. Reload to review your settings.</Text>
        <Button label="Reload" onPress={() => reload((n) => n + 1)} /></View>}
      {busy && !data && <Text style={styles.detail}>Loading private settings…</Text>}
      {data && <>
        <View style={styles.row}>{action(data.paused ? 'Resume learning' : 'Pause learning', { paused: !data.paused })}</View>
        {!!message && <Text accessibilityLiveRegion="polite" style={styles.detail}>{message}</Text>}
        {!data.procedures.length && !Object.keys(data.defaults).length &&
          <Text style={styles.detail}>Nothing saved yet. In a private chat, tell me how to handle a recurring task or ask me to learn from the conversation.</Text>}
        {data.procedures.map(({ task, revision, state, origin, before, steps, health, previous_health, suggest_schedule }) => {
          const key = { task, revision };
          return <Card key={revision}>
            <Text style={styles.heading}>{task.replace(/[._-]/g, ' ')} · {state}</Text>
            <Text style={styles.detail}>{origin}{health?.review ? ' · Needs review' : ''}</Text>
            {before && <Text style={styles.detail}>Before{previous_health ? ' · ' + previous_health.verified + ' verified' : ''}{'\n'}{before}</Text>}
            <Text selectable style={styles.body}>{state === 'draft' ? 'Proposed' : 'Saved'}{'\n'}{steps}</Text>
            {health && <Text style={styles.detail}>{health.verified} verified · {health.method_error} failed · {health.corrected} corrected</Text>}
            {suggest_schedule && !data.paused && <View>
              <Text style={styles.detail}>Verified in multiple chats. Prepare a draft every Monday at 09:00 UTC using this method and authorized sources? Keep results in Tasks with no external delivery.</Text>
              <View style={styles.row}>
                <Button label="Review schedule" size="sm" disabled={busy} onPress={() => { void schedule(task, revision, steps); }} />
                {action('Dismiss', { ...key, action: 'dismiss_schedule' })}
              </View>
            </View>}
            <View style={styles.row}>
              {state === 'draft' ? <>
                {action('Approve', { ...key, action: 'approve' })}
                {action('Reject', { ...key, action: 'reject' })}
              </> : <>
                {state === 'paused' || state === 'suspended'
                  ? action('Resume', { ...key, action: 'active' })
                  : action('Pause', { ...key, action: 'paused' })}
                {state === 'active' && action('Pin', { ...key, action: 'pinned' })}
                {state === 'pinned' && action('Unpin', { ...key, action: 'active' })}
                {(state === 'active' || state === 'pinned') && origin !== 'document' &&
                  <Button size="sm" variant="secondary" label="Export" disabled={busy} onPress={() => { void showProfile(task, revision); }} />}
                {before && action('Undo edit', { ...key, action: 'undo' })}
                {action('Forget', { ...key, action: 'forget' })}
              </>}
            </View>
          </Card>;
        })}
        {Object.entries(data.defaults).map(([task, row]) => (
          <Card key={task}>
            <Text style={styles.heading}>{task.replace(/[._-]/g, ' ')}</Text>
            <Text style={styles.body}>{row.previous ? row.previous + ' → ' : ''}{row.current}</Text>
            {action(row.previous ? 'Restore previous' : 'Remove', { action: 'undo_default', task, revision: row.revision })}
          </Card>
        ))}
        <Card>
          <Text style={styles.heading}>Procedure profile</Text>
          <Text style={styles.detail}>Profiles contain only task and step names. Imported changes wait for your approval.</Text>
          <TextInput multiline accessibilityLabel="Procedure profile" value={profile} onChangeText={setProfile}
            maxLength={1024} style={styles.body} placeholder="Paste an exported profile" placeholderTextColor={colors.textMuted} />
          <Button size="sm" label="Preview import" disabled={busy || data.paused || !profile.trim()} onPress={() => { void importProfile(); }} />
        </Card>
        <Button size="sm" label="Forget all procedures" variant="danger" disabled={busy}
          onPress={() => { void change({ clear_procedures: true }); }} />
      </>}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  page: { padding: 18, gap: 14, maxWidth: 760, width: '100%', alignSelf: 'center' },
  title: { color: colors.text, fontSize: 24, fontFamily: font.display, fontWeight: '600' },
  heading: { color: colors.text, fontSize: 16, fontWeight: '600', textTransform: 'capitalize' },
  body: { color: colors.text, fontSize: 15, lineHeight: 23, marginVertical: 10 },
  detail: { color: colors.textSecondary, fontSize: 14, lineHeight: 21, marginVertical: 4 },
  row: { flexDirection: 'row', flexWrap: 'wrap', gap: 8, marginTop: 6 },
});
