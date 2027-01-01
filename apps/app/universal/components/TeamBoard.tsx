import { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';
import type { WorkChange, WorkTeam } from '../services/api';
import { colors } from '../theme';
import Button from './Button';
import Card from './Card';

type Props = {
  team: WorkTeam;
  session?: string | null;
  busy: boolean;
  paused: boolean;
  submit: (change: WorkChange, warning?: string) => void;
};

const columns = [
  { title: 'Queue', states: ['waiting', 'retry', 'blocked'], color: colors.textSecondary },
  { title: 'In progress', states: ['working', 'reviewing'], color: colors.accent },
  { title: 'Reviewed', states: ['checked'], color: colors.success },
];

export default function TeamBoard({ team, session, busy, paused, submit }: Props) {
  const [detail, setDetail] = useState(false);
  const ref = { key: team.id, revision: team.revision };
  const working = ['planning', 'running'].includes(team.state);
  const resume = ['interrupted', 'paused', 'blocked'].includes(team.state);
  const review = team.state === 'review';
  const complete = team.tasks.filter(t => t.state === 'checked').length;
  const remaining = team.budget - team.spent;
  const needed = team.tasks.length ? 2 * (team.tasks.length - complete) : 7;
  const result = team.tasks[team.tasks.length - 1];
  // Independent analyses address the same goal. Planned subtasks can have
  // different correct answers, so related labels alone cannot imply conflict.
  const opinions = team.tasks.filter(t => !t.needs.length && t.state === 'checked');
  const differs = team.strategy === 'independent' && opinions.length === 2 &&
    opinions.every(t => /^\S{1,80}$/.test(t.answer.trim())) &&
    new Set(opinions.map(t => t.answer.trim().replace(/\.$/, '').toLowerCase())).size > 1;
  const passages = [...new Set((result?.support ?? []).flat())]
    .sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
  return <Card rail={working}>
    <Text style={styles.status}>{team.state.toUpperCase()}  ·  {team.spent} of {team.budget} calls reserved</Text>
    <Text style={styles.goal}>{team.title}</Text>
    {team.automatic && <Text style={styles.hint}>Started automatically from private chat</Text>}
    {!!team.sources?.length && <Text selectable style={styles.hint}>Sources · {team.sources.join(' · ')}</Text>}
    {team.state === 'unavailable' && <Text style={styles.hint}>A source changed or access was lost. Run a fresh analysis to review the current data.</Text>}
    {team.strategy === 'independent' && <Text style={styles.hint}>Two independent analyses check the same goal before synthesis.</Text>}
    {differs && <Text selectable style={[styles.text, { color: colors.warning }]}>
      Independent answers differ ({opinions[0].answer} / {opinions[1].answer}). Check the source before accepting the synthesis.
    </Text>}
    {team.state === 'planning' && <Text style={styles.hint}>Planning assignments…</Text>}
    {team.tasks.length > 0 && <>
      <View style={styles.track}>
        <View style={[styles.progress, { width: `${100 * complete / team.tasks.length}%` }]} />
      </View>
      <View style={styles.lanes}>
        {columns.map(column => {
          const tasks = team.tasks.filter(t => column.states.includes(t.state));
          return <View style={styles.lane} key={column.title}>
            <Text style={[styles.caption, { color: column.color }]}>{column.title} · {tasks.length}</Text>
            {tasks.map(task => {
              const last = task.attempts[task.attempts.length - 1];
              return <View key={task.index} style={styles.task}>
                <Text style={styles.caption}>#{task.index + 1}  {last?.role ?? task.role}</Text>
                <Text style={styles.text}>{task.instruction}</Text>
                {!!task.needs.length && <Text style={styles.hint}>After {task.needs.map(i => '#' + (i + 1)).join(', ')}</Text>}
                <Text style={[styles.hint, task.state === 'blocked' && { color: colors.warning }]}>
                  {task.state}{last ? ' · attempt ' + task.attempts.length : ''}
                </Text>
                {!!task.feedback && <Text selectable style={styles.hint}>{task.feedback}</Text>}
                {detail && task.attempts.map(a => <Text style={styles.hint} key={a.worker}>
                  Agent {a.worker.slice(-6)}{a.reviewer ? ' · reviewer ' + a.reviewer.slice(-6) : ''}
                </Text>)}
                {detail && !!task.answer && task !== result && <Text selectable style={styles.text}>{task.answer}</Text>}
              </View>;
            })}
          </View>;
        })}
      </View>
    </>}
    {(detail || differs) && <Text selectable style={styles.hint}>{team.context}</Text>}
    {(review || team.state === 'accepted') && !!result?.answer &&
      <Text selectable style={styles.result}>{result.answer}</Text>}
    {(review || team.state === 'accepted') && !!passages.length &&
      <Text selectable style={styles.hint}>Checked against passages · {passages.slice(0, 12).join(' · ')}
        {passages.length > 12 ? ` · ${passages.length - 12} more` : ''}</Text>}
    {resume && remaining < needed && <Text style={styles.hint}>Insufficient budget to complete the remaining tasks.</Text>}
    {(working || resume) && !session && <Text style={styles.hint}>Reopen the original private chat to control this team.</Text>}
    <View style={styles.buttons}>
      <Button size="sm" label={detail ? 'Hide details' : 'Show details'} onPress={() => setDetail(!detail)} />
      {working && session && <Button size="sm" label="Pause team" disabled={busy}
        onPress={() => submit({ op: 'team', action: 'pause', session, ...ref })} />}
      {resume && session && <Button size="sm" label="Resume team" disabled={busy || paused || remaining < needed}
        onPress={() => submit({ op: 'team', action: 'resume', session, ...ref },
          'Keep reviewed results and use up to ' + remaining + ' more calls for unfinished work?')} />}
      {review && <Button size="sm" label="Accept team result" disabled={busy || paused}
        onPress={() => submit({ op: 'team', action: 'accept', ...ref },
          differs ? 'The agents gave different answers. Accept the synthesis after checking the source?' : undefined)} />}
      {!working && <Button size="sm" label="Delete team" disabled={busy}
        onPress={() => submit({ op: 'team', action: 'forget', ...ref }, 'Delete this board and its results?')} />}
    </View>
  </Card>;
}

const styles = StyleSheet.create({
  goal: { fontWeight: '600', fontSize: 19, lineHeight: 26, color: colors.text, marginVertical: 8 },
  status: { fontSize: 12, letterSpacing: 0.6, color: colors.textSecondary, fontWeight: '600' },
  track: { height: 4, backgroundColor: colors.border, borderRadius: 2, marginVertical: 10 },
  progress: { backgroundColor: colors.success, height: 4, borderRadius: 2 },
  lanes: { flexDirection: 'row', flexWrap: 'wrap', gap: 10, marginVertical: 8 },
  lane: { flex: 1, minWidth: 170, gap: 8 },
  caption: { fontSize: 13, fontWeight: '600', color: colors.text },
  text: { fontSize: 14, lineHeight: 20, color: colors.text },
  hint: { fontSize: 13, lineHeight: 19, color: colors.textSecondary },
  task: { backgroundColor: colors.panelBg, padding: 10, borderColor: colors.border, borderWidth: 1, borderRadius: 10, gap: 5 },
  result: { fontSize: 17, lineHeight: 25, color: colors.text, marginVertical: 12 },
  buttons: { flexDirection: 'row', flexWrap: 'wrap', gap: 8, marginTop: 12 },
});
