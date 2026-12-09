/**
 * Scheduled tasks — dashboard grid.
 *
 * Tasks live in the backend SQLite database, served over
 * /api/scheduled-tasks. Changes take effect within ~30 seconds (the
 * scheduler's next tick) — no restart required.
 *
 * Laid out as a tile grid that mirrors Connectors (``mcps/index.tsx``):
 * a fixed header band with the hint, then a measured-column grid of
 * ``TaskTile``s. Column count derives from the *container's* measured
 * width (via ``onLayout``) so it stays correct when the sidebar / window
 * chrome reduces content width below the window width.
 *
 * Creating, editing, and viewing a task's run history each open a
 * *detached* view (``openDetached``): a separate window on the desktop
 * app, a pushed full-screen route on web / native. The list itself only
 * handles enable/disable and delete inline, and refetches when the
 * gateway broadcasts a ``scheduled_task`` change (including saves made
 * from a detached editor window).
 */

import Feather from '@expo/vector-icons/Feather';
import { useRouter, useNavigation } from 'expo-router';
import { useCallback, useLayoutEffect, useState } from 'react';
import { View, Text, StyleSheet } from 'react-native';
import { colors, radius } from '../../../theme';
import { TileGridScreen, CONTENT_MAX_WIDTH } from '../../../components/TileGrid';
import { useTasks } from '../../../stores/tasks';
import { currentAgentScope } from '../../../services/api';
import { useAgentResourceRefresh } from '../../../hooks/useAgentResourceRefresh';
import { openDetached } from '../../../services/windows';
import { useConfirm } from '../../../components/ConfirmDialog';
import EmptyState from '../../../components/EmptyState';
import { HeaderAction, useHeaderInset } from '../../../components/screenHeader';
import TaskTile from '../../../components/tasks/TaskTile';
import { Skeleton } from '../../../components/Skeleton';
import SearchField from '../../../components/SearchField';
import ManagementOverview from '../../../components/ManagementOverview';
import type { ScheduledTask } from '../../../../common/types';

export default function TasksScreen() {
  const router = useRouter();
  const navigation = useNavigation();
  const headerInset = useHeaderInset();
  const [filter, setFilter] = useState('');
  const { tasks: storedItems, loaded: listLoaded, error: listError, listScope, listCanManage, summaries, loadTasks, deleteTask, toggleTask, runTask, stopTask } = useTasks();
  const connected = useAgentResourceRefresh('scheduled_task', loadTasks);
  const current = listScope === currentAgentScope();
  // A loop is a task bound to a conversation: it lives in that conversation's
  // Loops panel, not among the standalone scheduled tasks.
  const tasks = current ? storedItems.filter((task) => !task.target_session_id) : [];
  const query = filter.trim().toLocaleLowerCase();
  const visibleTasks = query
    ? tasks.filter((task) => [task.name, task.prompt, task.cron_expression]
      .some((value) => value?.toLocaleLowerCase().includes(query)))
    : tasks;
  const loaded = current && listLoaded;
  const error = connected ? (current ? listError : null) : 'Connection interrupted. The list will refresh when the agent reconnects.';
  const canManage = connected && current && listCanManage;
  const confirm = useConfirm();

  const handleAdd = useCallback(() => {
    // ``new`` is the create sentinel — caught by tasks/[id].tsx since
    // task ids are uuids and never literally "new".
    openDetached(router, 'tasks/new');
  }, [router]);

  // The "create" control lives in the navigator header (same position as
  // Workflows / Connectors).
  useLayoutEffect(() => {
    navigation.setOptions({
      headerRight: canManage ? () => <HeaderAction icon="plus" label="New task" onPress={handleAdd} /> : undefined,
    });
  }, [navigation, handleAdd, canManage]);


  const handleRemove = async (id: string) => {
    const t = tasks.find((x) => x.id === id);
    if (!t) return;
    const confirmed = await confirm({
      title: 'Remove Task',
      message: `Remove task "${t.name}"?`,
      confirmLabel: 'Remove',
    });
    if (!confirmed) return;
    await deleteTask(id);
  };

  const handleEdit = (t: ScheduledTask) => {
    openDetached(router, `tasks/${t.id}`);
  };

  if (current && summaries !== null) {
    return <ManagementOverview items={summaries} error={error} retry={connected ? loadTasks : undefined} title="No scheduled tasks yet" icon="clock" />;
  }

  return (
    <View style={styles.root}>
      {error && (
        <View style={[styles.errorWrap, { paddingTop: headerInset + 16 }]}>
          <View style={styles.errorBanner}>
            <Feather name="alert-circle" size={13} color={colors.error} />
            <Text style={styles.errorText}>{error}</Text>
            {connected && <Text accessibilityRole="button" style={{ color: colors.primary }} onPress={() => { void loadTasks(); }}>Retry</Text>}
          </View>
        </View>
      )}

      {loaded && !error && tasks.length === 0 ? (
        <EmptyState
          icon="clock"
          title="No scheduled tasks yet"
          message="Schedule a recurring prompt — or ask OpenAgent to set one up for you."
          action={canManage ? { label: 'New task', icon: 'plus', onPress: handleAdd } : undefined}
        />
      ) : (
        <TileGridScreen
          headerInset={headerInset}
          header={tasks.length > 0 ? (
            <View style={styles.search}>
              <SearchField value={filter} onChangeText={setFilter} label="Search scheduled tasks" />
              {!visibleTasks.length && <Text style={styles.noMatches}>No scheduled tasks match your search.</Text>}
            </View>
          ) : undefined}
        >
          {!loaded && !error
            ? Array.from({ length: 8 }).map((_, i) => <TaskTileSkeleton key={i} />)
            : visibleTasks.map((task) => (
                <TaskTile
                  key={task.id}
                  task={task}
                  onToggle={(v) => { void toggleTask(task.id, v); }}
                  onEdit={() => handleEdit(task)}
                  onHistory={() => openDetached(router, `tasks/runs/${task.id}`)}
                  onRemove={() => { void handleRemove(task.id); }}
                  onRun={() => runTask(task.id)}
                  onStop={() => stopTask(task.id)}
                />
              ))}
        </TileGridScreen>
      )}
    </View>
  );
}

// Placeholder tile mirroring TaskTile's footprint — shown while the
// first /api/scheduled-tasks fetch is in flight so the screen renders
// immediately instead of flashing the empty state.
function TaskTileSkeleton() {
  return (
    <View style={skeletonStyles.tile}>
      <View style={skeletonStyles.rail} />
      <View style={skeletonStyles.body}>
        <View style={skeletonStyles.headRow}>
          <Skeleton width="55%" height={14} />
          <Skeleton width={34} height={18} rounded={radius.lg} />
        </View>
        <Skeleton width="100%" height={11} />
        <Skeleton width="80%" height={11} />
        <View style={skeletonStyles.badgesRow}>
          <Skeleton width={72} height={16} rounded={radius.sm} />
        </View>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  root: { flex: 1 },
  search: { gap: 14, marginBottom: 14 },
  noMatches: { color: colors.textMuted, fontSize: 13 },

  errorWrap: {
    maxWidth: CONTENT_MAX_WIDTH,
    width: '100%',
    alignSelf: 'center',
    paddingHorizontal: 24,
    paddingTop: 16,
  },
  errorBanner: {
    flexDirection: 'row', alignItems: 'center', gap: 8,
    paddingHorizontal: 12, paddingVertical: 8,
    backgroundColor: colors.errorSoft,
    borderWidth: 1, borderColor: colors.errorBorder,
    borderRadius: radius.md,
  },
  errorText: { color: colors.error, fontSize: 12, flex: 1 },
});

const skeletonStyles = StyleSheet.create({
  tile: {
    flexDirection: 'row',
    backgroundColor: colors.surface,
    borderRadius: radius.lg,
    borderWidth: 1,
    borderColor: colors.border,
    overflow: 'hidden',
    minHeight: 138,
  },
  rail: { width: 3, backgroundColor: colors.borderStrong },
  body: { flex: 1, padding: 14, gap: 8 },
  headRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 8,
  },
  badgesRow: { flexDirection: 'row', gap: 4, marginTop: 2 },
});
