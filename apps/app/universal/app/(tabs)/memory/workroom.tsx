import { useCallback, useRef, useState } from 'react';
import { Platform, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useFocusEffect } from '@react-navigation/native';
import Button from '../../../components/Button';
import Card from '../../../components/Card';
import Input from '../../../components/Input';
import TeamBoard from '../../../components/TeamBoard';
import { useConfirm } from '../../../components/ConfirmDialog';
import { useHeaderInset } from '../../../components/screenHeader';
import { useConnection } from '../../../stores/connection';
import { useChat } from '../../../stores/chat';
import {
  changeWork, currentAgentScope, previewWork, workroom, type Workroom, type WorkChange,
  type WorkFile, type WorkMethod, type WorkPlan,
} from '../../../services/api';
import { restoreWorkFile, type SelectedFile } from '../../../services/restoreWorkFile';
import { colors, font } from '../../../theme';

type RecordRef = { id: string; revision: string };
const ref = ({ id, revision }: RecordRef) => ({ key: id, revision });
const tabs = ['Briefing', 'Methods', 'Teams', 'Plans', 'Files'] as const;
type Tab = typeof tabs[number];
const timestamp = (seconds: number) => new Date(seconds * 1000).toLocaleString();
const labels: Record<string, string> = {
  due: 'Due', changed: 'File changed', rollback: 'Review earlier version', errors: 'Repeated errors',
  repeated: 'Repeated request', proposal: 'New draft', stale: 'Unused for 60 days', archived: 'Archived',
  similar: 'Similar methods', review: 'Ready to review', interrupted: 'Interrupted', blocked: 'Needs attention',
  exhausted: 'Plan budget used',
};

export default function WorkroomScreen() {
  useConnection(s => s.ws);
  const scope = currentAgentScope();
  return <PrivateSpace scope={scope} key={scope} />;
}

function PrivateSpace({ scope }: { scope: ReturnType<typeof currentAgentScope> }) {
  const inset = useHeaderInset();
  const confirm = useConfirm();
  const session = useChat(s => s.activeSessionId);
  const [data, setData] = useState<Workroom>();
  const [running, setRunning] = useState(false);
  const stop = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [tab, setTab] = useState<Tab>('Briefing');
  const refresh = useRef<() => void>(() => undefined);
  const [title, setTitle] = useState('');
  const [steps, setSteps] = useState('');
  const [edit, setEdit] = useState<WorkMethod>();
  const [selected, setSelected] = useState<WorkMethod>();
  const [context, setContext] = useState('');
  const [goal, setGoal] = useState('');
  const [source, setSource] = useState('');
  const [budget, setBudget] = useState('17');
  const [label, setLabel] = useState('');
  const [minutes, setMinutes] = useState('60');
  const [repeat, setRepeat] = useState(0);
  const [name, setName] = useState('');
  const [body, setBody] = useState('');
  const [file, setFile] = useState<WorkFile>();
  const [notice, setNotice] = useState('');
  const [preview, setPreview] = useState<Awaited<ReturnType<typeof previewWork>>>();
  const request = useRef<AbortController | null>(null);
  const locked = useRef(false);
  const epoch = useRef(0);
  const valid = useCallback((req: AbortController) =>
    req === request.current && !req.signal.aborted && scope === currentAgentScope(), [scope]);

  useFocusEffect(useCallback(() => {
    const req = new AbortController();
    request.current = req;
    locked.current = false;
    setRunning(false);
    setError(''); setBusy(false);
    async function read() {
      if (locked.current) return;
      const seq = ++epoch.current;
      try {
        const view = await workroom(req.signal);
        if (valid(req) && seq === epoch.current) setData(view);
      } catch {
        if (valid(req) && seq === epoch.current) {
          setData(undefined); setError('Workspace unavailable. Check your connection and permissions.');
        }
      }
    }
    refresh.current = () => { setError(''); void read(); };
    void read();
    const timer = setInterval(read, 60000);
    return () => {
      req.abort(); clearInterval(timer); setData(undefined); setSelected(undefined); setEdit(undefined);
      setTitle(''); setSteps(''); setLabel(''); setContext(''); setName(''); setBody('');
      setFile(undefined); setPreview(undefined); setNotice(''); setSource(''); setGoal('');
    };
  }, [valid]));

  const dispatching = data?.teams?.some(team => team.state === 'running' || team.state === 'planning');
  useFocusEffect(useCallback(() => {
    if (!dispatching) return;
    const timer = setInterval(() => refresh.current(), 2200);
    return () => clearInterval(timer);
  }, [dispatching]));

  async function act(change: WorkChange, onSuccess?: (value: Workroom) => void, warning?: string) {
    const req = request.current;
    if (!req || !valid(req) || locked.current) return;
    if (warning && !await confirm({ title: 'Confirm change', message: warning, confirmLabel: 'Continue' })) return;
    if (!valid(req) || locked.current) return;
    locked.current = true; ++epoch.current; setBusy(true); setError('');
    try {
      const next = await changeWork(change);
      if (valid(req)) { setData(next); onSuccess?.(next); }
    } catch {
      if (valid(req)) setError('Change unconfirmed. Check the fields and reload before trying again.');
    } finally {
      if (valid(req)) { locked.current = false; setBusy(false); }
    }
  }

  async function runPlan(plan: WorkPlan) {
    const req = request.current;
    if (!req || !valid(req) || !session || locked.current) return;
    if (!await confirm({
      title: 'Run remaining stages?',
      message: 'Use up to ' + (plan.budget - plan.spent) + ' more model calls. Stop on errors or when the result needs review.',
      confirmLabel: 'Run plan',
    })) return;
    if (!valid(req) || locked.current) return;
    locked.current = true; ++epoch.current; stop.current = false;
    setRunning(true); setBusy(true); setError('');
    try {
      let next: WorkPlan | undefined = plan;
      while (next?.state === 'ready' && !stop.current && valid(req) && useChat.getState().activeSessionId === session) {
        const updated: Workroom = await changeWork({ op: 'advance', session, ...ref(next) });
        if (!valid(req)) break;
        setData(updated);
        const stage = updated.plans.find(p => p.id === plan.id);
        if (!stage || stage.spent <= next.spent || updated.paused) break;
        next = stage;
      }
    } catch {
      if (valid(req)) setError('Plan stopped. Reload and review its status before continuing.');
    } finally {
      if (valid(req)) { locked.current = false; setRunning(false); setBusy(false); }
    }
  }

  async function open(file: WorkFile, version: string) {
    const req = request.current;
    if (!req || locked.current || !valid(req)) return;
    locked.current = true; ++epoch.current; setBusy(true); setError('');
    try {
      const result = await previewWork(ref(file), version);
      if (valid(req)) {
        setFile(file); setName(file.name); setBody(result.text); setPreview(result);
      }
    } catch {
      if (valid(req)) setError('Version unavailable. Reload the file list.');
    } finally {
      if (valid(req)) { locked.current = false; setBusy(false); }
    }
  }

  const picker = Platform.OS === 'web' && typeof window !== 'undefined'
    ? (window as unknown as { showOpenFilePicker?: (options: {multiple: boolean}) => Promise<SelectedFile[]> }).showOpenFilePicker
    : undefined;

  async function restoreLocal() {
    const req = request.current;
    if (!picker || !file || !preview || !req || !valid(req) || locked.current) return;
    locked.current = true; setBusy(true); setError(''); setNotice('');
    try {
      const [handle] = await picker.call(window, { multiple: false });
      if (!handle || !valid(req)) return;
      const latest = await previewWork(ref(file), file.versions[0].id);
      const restored = await restoreWorkFile(handle, { name: file.name, text: latest.text },
        preview.text, () => valid(req), async () => {
          const yes = await confirm({
            title: 'Replace the selected local file?',
            message: 'Save the previewed text over ' + file.name + ' on this computer. The current version stays in your private history.',
            confirmLabel: 'Replace file',
          });
          if (!yes || !valid(req)) return false;
          // Revalidate the server revision and live owner after the prompt.
          await previewWork(ref(file), preview.id);
          return valid(req);
        });
      if (restored && valid(req)) setNotice('Local file restored. Your private history is unchanged.');
    } catch (e) {
      if (valid(req) && (e as Error).name !== 'AbortError') {
        setError('Could not confirm replacement. Select the matching file with the same contents as the current saved version.');
      }
    } finally {
      if (valid(req)) { locked.current = false; setBusy(false); }
    }
  }

  function importText() {
    const req = request.current;
    if (!req || !valid(req) || Platform.OS !== 'web') return;
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.txt,.csv,.tsv,.md,.json,.yaml,.yml,.log,.py,.js,.ts,.sql';
    input.onchange = async () => {
      const local = input.files?.[0];
      if (!local || !valid(req)) return;
      try {
        if (local.size > 32768) throw new Error('size');
        const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(await local.arrayBuffer());
        if (!valid(req)) return;
        setFile(undefined); setPreview(undefined); setName(local.name); setBody(text);
      } catch {
        if (valid(req)) setError('Select UTF-8 text up to 32 KiB.');
      }
    };
    input.click();
  }

  function download() {
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([body], { type: 'text/plain' }));
    link.download = name;
    link.click();
    URL.revokeObjectURL(link.href);
  }

  const btn = (label: string, fn: () => void, disabled = false, primary = false) => (
    <Button label={label} size="sm" disabled={busy || disabled} variant={primary ? 'primary' : 'secondary'} onPress={fn} />
  );
  const action = (label: string, change: WorkChange, warning?: string, disabled = false) =>
    btn(label, () => { void act(change, undefined, warning); }, disabled);
  const clearMethod = () => { setEdit(undefined); setTitle(''); setSteps(''); };
  const clearFile = () => { setFile(undefined); setPreview(undefined); setName(''); setBody(''); };
  const isPast = file && preview && file.versions[0].id !== preview.id;
  const lines = steps.split('\n').map(s => s.trim()).filter(Boolean);
  const version = edit?.revision ?? '';

  function method(m: WorkMethod) {
    const decide = (label: string, action: string, warning?: string) =>
      btn(label, () => { void act({ op: 'method', action, ...ref(m) }, undefined, warning); },
        data?.paused && !['forget', 'reject', 'paused', 'archived'].includes(action));
    const active = ['active', 'pinned'].includes(m.state);
    return <Card key={m.id}>
      <Text style={styles.heading}>{m.title} · {m.state}</Text>
      <Text style={styles.detail}>{m.health.uses} uses · {m.health.helpful} helpful · {m.health.failures} recent failures · {m.health.corrections} corrections</Text>
      {!!m.active.length && <Text selectable style={styles.body}>{m.active.join('\n')}</Text>}
      {!!m.draft.length && <>
        <Text style={styles.detail}>Proposed from {m.source} · {m.health.examples} matching turns</Text>
        <Text selectable style={styles.body}>{m.draft.join('\n')}</Text>
        <View style={styles.row}>{decide('Approve', 'approve')}{decide('Reject', 'reject')}</View>
      </>}
      {!!m.previous.length && <Text style={styles.detail}>Earlier version{'\n'}{m.previous.join('\n')}</Text>}
      <View style={styles.row}>
        {active && btn('Plan', () => { setSelected(m); setTab('Plans'); }, data?.paused)}
        {(active || !m.active.length) && btn('Edit', () => {
          setEdit(m); setTitle(m.title); setSteps((m.draft.length ? m.draft : m.active).join('\n'));
        }, data?.paused)}
        {active && decide('Helpful', 'helpful')}{active && decide('Failed', 'failed')}
        {active && decide(m.state === 'pinned' ? 'Unpin' : 'Pin', m.state === 'pinned' ? 'active' : 'pinned')}
        {!!m.active.length && (active ? decide('Pause', 'paused') : decide('Resume', 'active'))}
        {active && decide('Archive', 'archived')}
        {!!m.previous.length && decide('Undo', 'undo', 'Restore the earlier steps and discard pending edits?')}
        {decide('Forget', 'forget', 'Remove this method, its history and all associated plans?')}
      </View>
    </Card>;
  }

  function plan(p: WorkPlan) {
    const ready = ['ready', 'blocked', 'interrupted'].includes(p.state);
    return <Card key={p.id}>
      <Text style={styles.heading}>{p.title} · {p.state}</Text>
      <Text style={styles.detail}>{p.spent} of {p.budget} calls reserved</Text>
      <Text style={styles.body}>{p.context}</Text>
      {p.tasks.map(t => <View key={t.index}>
        <Text style={styles.detail}>{t.index + 1}. {t.instruction} · {t.state} {t.worker}</Text>
        {!!t.answer && <Text selectable style={styles.body}>{t.answer}</Text>}
        {!!t.feedback && <Text style={styles.detail}>{t.feedback}</Text>}
      </View>)}
      <View style={styles.row}>
        {p.state === 'ready' && session && btn('Run all stages', () => void runPlan(p), data?.paused)}
        {ready && session && action(p.state === 'ready' ? 'Run next stage' : 'Retry stage',
          { op: 'advance', session, ...ref(p) }, undefined, data?.paused)}
        {p.state === 'review' && action('Accept result', { op: 'finish', action: 'accept', ...ref(p) }, undefined, data?.paused)}
        {action('Delete plan', { op: 'finish', action: 'forget', ...ref(p) }, 'Remove the saved plan and its results?')}
      </View>
    </Card>;
  }

  return <ScrollView contentContainerStyle={[styles.page, { paddingTop: inset + 16 }]}>
    <View style={styles.row}>
      {tabs.filter(t => t !== 'Teams' || data?.teams).map(t => <Button key={t} size="sm" label={t} variant={t === tab ? 'primary' : 'secondary'}
        onPress={() => setTab(t)} />)}
    </View>
    {!!error && <Card>
      <Text style={styles.detail}>{error}</Text>
      {btn('Reload', () => refresh.current())}
    </Card>}
    {!data && !error && <Text style={styles.detail}>Loading private workspace…</Text>}
    {data && <>
      {running && <Button size="sm" label="Stop after this stage" onPress={() => { stop.current = true; }} />}
      {busy && <Text accessibilityLiveRegion="polite" style={styles.detail}>Working…</Text>}
      {data.paused && <Text style={styles.detail}>Learning is paused. Resume it in Personal learning to use methods and plans.</Text>}
      {tab === 'Briefing' && <>
        <Text style={styles.title}>What needs attention</Text>
        <Text style={styles.detail}>Updated {timestamp(data.generated)}. This private view refreshes each minute while open.</Text>
        {!data.inbox.length && <Text style={styles.body}>You’re up to date.</Text>}
        {data.inbox.map(item => <Card key={item.id}>
          <Text style={styles.detail}>{labels[item.kind] ?? item.kind}</Text>
          <Text style={styles.heading}>{item.title}</Text>
          <View style={styles.row}>
            {item.kind !== 'due' && btn('Review', () => setTab(item.kind === 'changed' ? 'Files' :
              data.teams?.some(p => p.id === item.key) ? 'Teams' :
              data.plans.some(p => p.id === item.key) ? 'Plans' : 'Methods'))}
            {action('Dismiss', { op: 'seen', tokens: [item.id] })}
          </View>
        </Card>)}
        <Card>
          <Text style={styles.heading}>New reminder</Text>
          <Input label="Reminder" accessibilityLabel="Reminder" value={label} onChangeText={setLabel} maxLength={180} />
          <Input label="Due in minutes" accessibilityLabel="Due in minutes" value={minutes} onChangeText={setMinutes}
            keyboardType="number-pad" maxLength={6} />
          <View style={styles.row}>
            {['Once', 'Daily', 'Weekly'].map((name, index) => {
              const interval = [0, 86400, 604800][index];
              return <Button key={name} size="sm" label={name} variant={interval === repeat ? 'primary' : 'secondary'}
                onPress={() => setRepeat(interval)} />;
            })}
          </View>
          {btn('Add reminder', () => void act({
            op: 'remind', label, due: Math.floor(Date.now() / 1000) + Number(minutes) * 60, repeat,
          }, () => setLabel('')), !label.trim() || !/^\d{1,6}$/.test(minutes))}
        </Card>
        {data.reminders.map(r => <Card key={r.id}>
          <Text style={styles.heading}>{r.label}</Text>
          <Text style={styles.detail}>{timestamp(r.due)} · {r.repeat ? (r.repeat === 86400 ? 'Daily' : 'Weekly') : 'Once'}</Text>
          <View style={styles.row}>
            {action('Done', { op: 'complete', remove: false, ...ref(r) })}
            {action('Remove', { op: 'complete', remove: true, ...ref(r) }, 'Remove this reminder and future repeats?')}
          </View>
        </Card>)}
      </>}
      {tab === 'Methods' && <>
        <Text style={styles.title}>Your methods</Text>
        <Text style={styles.detail}>Write one step per line, or give the model an example to turn into a draft. Use | between independent steps on the same line. Review each draft before using it. In chat, type “Use” followed by the name.</Text>
        <Card>
          <Input label="Method name" accessibilityLabel="Method name" value={title} editable={!edit} onChangeText={setTitle} maxLength={64} />
          <Input label="Steps or example" accessibilityLabel="Steps or example" multiline rows={5}
            value={steps} onChangeText={setSteps} maxLength={6000} />
          <View style={styles.row}>
            {btn('Save draft', () => void act({ op: 'propose', title, steps: lines, revision: version }, clearMethod),
              data.paused || lines.length < 2 || !title.trim(), true)}
            {session && btn('Learn from example', () => void act({
              op: 'distill', title, example: lines.join(' '), revision: version, session,
            }, clearMethod, 'Send this example to the configured model to prepare a draft? Remove any sensitive information first.'),
            data.paused || !title.trim() || !steps.trim() || steps.length > 1600)}
            {edit && btn('Cancel edit', clearMethod)}
          </View>
          {!session && <Text style={styles.detail}>Open a private chat to use model-assisted learning.</Text>}
        </Card>
        {data.methods.map(method)}
      </>}
      {tab === 'Teams' && data.teams && <>
        <Text style={styles.title}>Agent teams</Text>
        {data.automation && <Card>
          <Text style={styles.title}>Automatic analysis</Text>
          <Text style={styles.detail}>{!data.automation.available ? 'Disabled by your server.' :
            data.paused ? 'Private learning is paused.' :
            data.automation.enabled ? 'On for new private requests.' : 'Off for new private requests.'}</Text>
          <Text style={styles.detail}>Name your files in chat. A simple total can run locally. A comparison can use separate agents and reviewers, with up to {data.automation.budget} model calls. The configured model may receive source data.</Text>
          <Text style={styles.detail}>Only authorized reads are available to automatic analysis. To stop work already in progress, pause that team.</Text>
          {data.automation.available && action(data.automation.enabled ? 'Turn off automatic analysis' : 'Turn on automatic analysis',
            { op: 'automation', enabled: !data.automation.enabled, revision: data.automation.revision },
            undefined, data.paused && !data.automation.enabled)}
        </Card>}
        <Text style={styles.detail}>Set one goal. The coordinator splits it into tasks, assigns agents and checks their results. Work continues on the server when you leave this screen.</Text>
        <Card>
          <Input label="What should the team deliver?" accessibilityLabel="Team goal" value={goal}
            onChangeText={setGoal} maxLength={360} placeholder="Compare the two proposals and recommend one" />
          <Input label="Information for the team" accessibilityLabel="Team input" value={source}
            onChangeText={setSource} maxLength={4000} multiline rows={4} />
          <Input label="Maximum model calls (7–49)" accessibilityLabel="Team budget" value={budget}
            onChangeText={setBudget} keyboardType="number-pad" maxLength={2} />
          <Text style={styles.detail}>Up to three agents at once. Each task reserves two calls including review. Only the supplied information is shared with the configured model. No tools or external actions.</Text>
          {session ? btn('Start team', () => void act({
            op: 'coordinate', goal: goal.trim(), context: source.trim(), budget: Number(budget), session,
          }, () => { setGoal(''); setSource(''); }, 'Start an analysis with up to ' + budget + ' model calls?'),
          data.paused || goal.trim().length < 2 || !source.trim() || !/^([7-9]|[1-3][0-9]|4[0-9])$/.test(budget), true)
            : <Text style={styles.detail}>Open a private chat to start a team.</Text>}
        </Card>
        {data.teams.map(team => <TeamBoard key={team.id} team={team} session={session}
          busy={busy} paused={data.paused} submit={(change, message) => void act(change, undefined, message)} />)}
      </>}
      {tab === 'Plans' && <>
        <Text style={styles.title}>Analysis plans</Text>
        <Text style={styles.detail}>Choose Plan on an approved method to start. Each stage sends the input and required earlier results to the configured model. A separate review checks each answer. No tools run. Check the final result yourself.</Text>
        {!session && <Text style={styles.detail}>Open a private chat to run a stage.</Text>}
        {selected && <Card>
          <Text style={styles.heading}>{selected.title}</Text>
          <Text style={styles.body}>{selected.active.join('\n')}</Text>
          <Input label="Input for this plan" accessibilityLabel="Plan input" multiline rows={4} value={context} onChangeText={setContext} maxLength={2000} />
          <Text style={styles.detail}>Up to four model calls per step including reviews and retries. Up to three parallel steps per stage.</Text>
          {btn('Create plan', () => void act({
            op: 'plan', ...ref(selected), context, budget: selected.active.join('|').split('|').length * 4,
          }, () => { setSelected(undefined); setContext(''); }), data.paused || !context.trim(), true)}
        </Card>}
        {data.plans.map(plan)}
      </>}
      {tab === 'Files' && <>
        {!!notice && <Text style={styles.detail}>{notice}</Text>}
        <Text style={styles.title}>File history</Text>
        <Text style={styles.detail}>Save private text copies up to 32 KiB. Keep up to ten versions per file. Restoring creates a new copy. Changes outside this workspace are not tracked.</Text>
        <Card>
          <Input label="File name" accessibilityLabel="File name" placeholder="notes.md" editable={!file}
            value={name} onChangeText={setName} maxLength={86} />
          <Input label="Contents" accessibilityLabel="File contents" multiline rows={6} mono editable={!isPast}
            value={body} onChangeText={setBody} />
          {isPast && <Text style={styles.body} selectable>{preview?.diff ?? 'Diff too long. Review the selected contents above.'}</Text>}
          <View style={styles.row}>
            {isPast && file && preview ?
              btn('Restore version', () => void act({ op: 'file', action: 'restore', ...ref(file), version: preview.id },
                clearFile, 'Save this earlier version as the current copy?')) :
              btn('Save copy', () => void act({ op: 'save', name, text: body, revision: file?.revision ?? '' }, clearFile),
                !name.trim(), true)}
            {Platform.OS === 'web' && !name && !body && btn('Import text file', importText)}
            {picker && isPast && btn('Restore local file', () => void restoreLocal())}
            {Platform.OS === 'web' && !!file && btn('Download copy', download)}
            {(!!name || !!body) && btn('Close editor', clearFile)}
          </View>
        </Card>
        {data.files.map(f => <Card key={f.id}>
          <Text style={styles.heading}>{f.name}</Text>
          {f.versions.map((v, i) => <View key={v.id} style={styles.row}>
            {btn(i ? 'Preview version ' + (f.versions.length - i) : 'Open current', () => void open(f, v.id))}
            <Text style={styles.detail}>{timestamp(v.time)} · {v.size} bytes{v.restored ? ' · restored' : ''}</Text>
          </View>)}
          <View style={styles.row}>
            {action(f.watch ? 'Stop watching' : 'Watch changes', { op: 'file', action: 'watch', version: '', ...ref(f) })}
            {btn('Delete file', () => void act({ op: 'file', action: 'forget', version: '', ...ref(f) },
              () => { if (file?.id === f.id) clearFile(); }, 'Delete every saved version of this file?'))}
          </View>
        </Card>)}
      </>}
    </>}
  </ScrollView>;
}

const styles = StyleSheet.create({
  page: { padding: 18, gap: 14, maxWidth: 760, width: '100%', alignSelf: 'center' },
  title: { color: colors.text, fontSize: 24, fontFamily: font.display, fontWeight: '600' },
  heading: { color: colors.text, fontSize: 16, fontWeight: '600', marginBottom: 8 },
  body: { color: colors.text, fontSize: 15, lineHeight: 23, marginVertical: 8 },
  detail: { color: colors.textSecondary, fontSize: 14, lineHeight: 21, marginVertical: 5 },
  row: { flexDirection: 'row', flexWrap: 'wrap', gap: 8, marginVertical: 9, alignItems: 'center' },
});
