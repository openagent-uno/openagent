/**
 * Skills — the agent's skill library.
 *
 * One folder per skill on disk, a SKILL.md inside it. The framework prompt
 * carries only the index (category → `name: description`); the body is read
 * on demand. This screen is the human half of that: read what the agent has
 * learned, write a skill by hand, retire one that has gone stale.
 *
 * Grouped by category because that is how the prompt index is grouped — the
 * shape the agent sees is the shape the user should see.
 *
 * **Agent** marks a skill the agent wrote itself, which is the only
 * kind its curator may consolidate.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { View, Text, ScrollView, StyleSheet, Pressable } from 'react-native';
import { useRouter, useNavigation, useFocusEffect } from 'expo-router';
import { Feather } from '@expo/vector-icons';
import { colors, font, radius } from '../../../theme';
import { HeaderAction, useHeaderInset } from '../../../components/screenHeader';
import Card from '../../../components/Card';
import Button from '../../../components/Button';
import Input from '../../../components/Input';
import EmptyState from '../../../components/EmptyState';
import { Skeleton } from '../../../components/Skeleton';
import SearchField from '../../../components/SearchField';
import Notice from '../../../components/Notice';
import { CONTENT_MAX_WIDTH } from '../../../components/TileGrid';
import { listSkills, searchSkills, createSkill, currentAgentScope, isUnsupportedByAgent } from '../../../services/api';
import { useConnection } from '../../../stores/connection';
import type { SkillSummary } from '../../../../common/types';

export default function SkillsScreen() {
  const router = useRouter();
  const navigation = useNavigation();
  const headerInset = useHeaderInset();
  const scroll = useRef<ScrollView>(null);
  const connected = useConnection((s) => s.isConnected && !s.isReconnecting);
  const accountId = useConnection((s) => s.activeAccountId);
  const scope = currentAgentScope();
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [library, setLibrary] = useState<{ key: string; rows: SkillSummary[] | null; error?: string } | null>(null);
  const [refresh, setRefresh] = useState(0);
  const libraryKey = JSON.stringify([accountId, scope]);
  const currentLibrary = library?.key === libraryKey ? library : null;
  const skills = currentLibrary?.rows ?? null;
  const [filter, setFilter] = useState('');
  const query = filter.trim();
  const searchKey = JSON.stringify([libraryKey, query]);
  const [search, setSearch] = useState<{ key: string; rows: SkillSummary[] | null; error?: string } | null>(null);
  const [creating, setCreating] = useState(false);
  const [saving, setSaving] = useState(false);
  const [draft, setDraft] = useState({ name: '', description: '', category: '', body: '' });

  // Reauthentication refreshes the library even when Skills stays focused.
  useFocusEffect(useCallback(() => {
    if (!connected) return;
    const controller = new AbortController();
    listSkills(false, controller.signal).then(rows => {
      if (!controller.signal.aborted) setLibrary({ key: libraryKey, rows: rows.filter(skill => !skill.archived) });
    }).catch(e => {
      if (controller.signal.aborted) return;
      const message = isUnsupportedByAgent(e)
        ? 'Update this agent to use Skills.'
        : e instanceof Error ? e.message : String(e);
      setLibrary(previous => ({
        key: libraryKey,
        rows: previous?.key === libraryKey ? previous.rows : null,
        error: message,
      }));
    });
    return () => controller.abort();
  }, [connected, libraryKey, refresh]));

  const startCreating = useCallback(() => {
    setCreating(true);
    scroll.current?.scrollTo({ y: 0, animated: true });
  }, []);
  useLayoutEffect(() => {
    navigation.setOptions({
      headerRight: () => <HeaderAction label="New skill" onPress={startCreating} disabled={!connected || creating} />,
    });
  }, [navigation, connected, creating, startCreating]);

  const save = useCallback(async () => {
    if (!connected) return;
    const name = draft.name.trim();
    const body = draft.body.trim();
    if (!name || !body) {
      setError('A skill needs a name and a body.');
      return;
    }
    setSaving(true);
    try {
      const r = await createSkill({
        name,
        description: draft.description.trim() || undefined,
        category: draft.category.trim() || undefined,
        body,
      });
      setCreating(false);
      setDraft({ name: '', description: '', category: '', body: '' });
      setError(null);
      // The write landed on disk; the prompt index is a frozen snapshot.
      // Saying so is the difference between "it didn't work" and "not yet".
      setNotice(r.index_refreshed === false
        ? `"${name}" written. The agent picks it up on its next reload — the skills index in its prompt is a cached snapshot.`
        : `"${name}" written.`);
      setRefresh(value => value + 1);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  }, [connected, draft]);

  useEffect(() => {
    if (!connected || !query || !skills) return;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const results = await searchSkills(query, false, controller.signal);
        if (!controller.signal.aborted) {
          const currentSkills = new Map(skills.map((skill) => [skill.name, skill]));
          // Older gateways return a slim hit. Resolve its metadata from the active library.
          setSearch({ key: searchKey, rows: results.flatMap((skill) => {
            const current = typeof skill.archived === 'boolean' ? skill : currentSkills.get(skill.name);
            return current && !current.archived ? [current] : [];
          }) });
        }
      } catch (e) {
        if (!controller.signal.aborted) {
          setSearch({ key: searchKey, rows: null,
            error: e instanceof Error ? e.message : String(e) });
        }
      }
    }, 250);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [connected, query, searchKey, skills]);

  const currentSearch = query && search?.key === searchKey ? search : null;
  const visibleSkills = query ? currentSearch?.rows ?? null : skills;
  const readError = currentLibrary?.error || currentSearch?.error;
  const grouped = useMemo(() => {
    if (!visibleSkills) return null;
    const byCategory = new Map<string, SkillSummary[]>();
    for (const s of visibleSkills) {
      const key = s.category || 'general';
      const bucket = byCategory.get(key);
      if (bucket) bucket.push(s);
      else byCategory.set(key, [s]);
    }
    return [...byCategory.entries()].sort(([a], [b]) => a.localeCompare(b));
  }, [visibleSkills]);

  return (
    <View style={styles.screen}>
      <ScrollView
        ref={scroll}
        style={styles.scroll}
        contentContainerStyle={[styles.content, { paddingTop: headerInset + 20 }]}
        keyboardShouldPersistTaps="handled"
      >
        <SearchField value={filter} onChangeText={setFilter} label="Search skills" />

        {!connected && <Notice tone="info">Connection interrupted. Skills will refresh when the agent reconnects.</Notice>}
        {connected && readError && <Notice>{readError}</Notice>}
        {error && <Notice onDismiss={() => setError(null)}>{error}</Notice>}
        {notice && <Notice tone="info" onDismiss={() => setNotice(null)}>{notice}</Notice>}

        {creating && (
          <Card style={styles.formCard}>
            <Text style={styles.formTitle}>New skill</Text>
            <Input
              label="Name"
              placeholder="Deploy check"
              value={draft.name}
              onChangeText={(v: string) => setDraft({ ...draft, name: v })}
            />
            <Input
              label="Description"
              hint="One line. This is what the agent sees in its prompt index."
              placeholder="Verify a release before shipping it"
              value={draft.description}
              onChangeText={(v: string) => setDraft({ ...draft, description: v })}
            />
            <Input
              label="Category"
              hint="Groups the skill in the index. Defaults to “general”."
              placeholder="ops"
              value={draft.category}
              onChangeText={(v: string) => setDraft({ ...draft, category: v })}
            />
            <Input
              label="Body"
              hint="Markdown instructions. Do not write a --- frontmatter block; it is generated from the fields above."
              placeholder={'1. Run the test suite\n2. Check the changelog\n3. Tag the release'}
              value={draft.body}
              onChangeText={(v: string) => setDraft({ ...draft, body: v })}
              multiline
              rows={8}
              mono
            />
            <View style={styles.formActions}>
              <Button label="Cancel" variant="ghost" size="sm" onPress={() => setCreating(false)} />
              <Button
                label={saving ? 'Writing…' : 'Create'}
                size="sm"
                disabled={saving || !connected}
                onPress={() => { void save(); }}
              />
            </View>
          </Card>
        )}

        {visibleSkills === null ? (
          connected && !readError && <Card><Skeleton height={90} /></Card>
        ) : grouped && grouped.length === 0 ? (
          <EmptyState
            icon="book"
            title={query ? 'No skill matches that' : 'No skills yet'}
            message={query
              ? 'Try a shorter search.'
              : 'A skill is a reusable procedure the agent can read on demand. The agent writes its own as it learns; you can also write one by hand.'}
          />
        ) : (
          grouped?.map(([category, rows]) => (
            <View key={category} style={styles.group}>
              <Text style={styles.groupTitle}>{category}</Text>
              <Card padded={false}>
                {rows.map((s, i) => (
                  <Pressable
                    key={s.name}
                    style={[styles.row, i > 0 && styles.rowBorder]}
                    onPress={() => router.push({
                      pathname: '/(tabs)/skills/[name]',
                      params: { name: s.name },
                    })}
                  >
                    <View style={{ flex: 1 }}>
                      <Text style={styles.rowName}>{s.name}</Text>
                      {s.description ? (
                        <Text style={styles.rowDesc} numberOfLines={2}>{s.description}</Text>
                      ) : null}
                      <View style={styles.badgeRow}>
                        {s.agent_authored && <Badge icon="cpu" label="Agent" />}
                        {s.from_hub && <Badge icon="download-cloud" label="Hub" />}
                      </View>
                    </View>
                    <Feather name="chevron-right" size={15} color={colors.textMuted} />
                  </Pressable>
                ))}
              </Card>
            </View>
          ))
        )}
        <View style={{ height: 40 }} />
      </ScrollView>
    </View>
  );
}

function Badge({ icon, label }: { icon: keyof typeof Feather.glyphMap; label: string }) {
  return (
    <View style={styles.badge}>
      <Feather name={icon} size={9} color={colors.textMuted} />
      <Text style={styles.badgeText}>{label}</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1 },
  scroll: { flex: 1 },
  content: { width: '100%', maxWidth: CONTENT_MAX_WIDTH, alignSelf: 'center', paddingHorizontal: 24, gap: 14 },

  errorBar: {
    flexDirection: 'row', alignItems: 'center', gap: 8,
    paddingHorizontal: 10, paddingVertical: 8,
    borderRadius: radius.md,
    backgroundColor: colors.errorSoft,
    borderWidth: 1, borderColor: colors.errorBorder,
  },
  errorText: { flex: 1, fontSize: 12, color: colors.error },
  noticeBar: {
    flexDirection: 'row', alignItems: 'flex-start', gap: 8,
    paddingHorizontal: 10, paddingVertical: 8,
    borderRadius: radius.md,
    backgroundColor: colors.accentSoft,
  },
  noticeText: { flex: 1, fontSize: 11, color: colors.textSecondary, lineHeight: 16 },

  formCard: { gap: 4 },
  formTitle: {
    fontSize: 13, fontWeight: '600', color: colors.text,
    fontFamily: font.display, marginBottom: 4,
  },
  formActions: { flexDirection: 'row', justifyContent: 'flex-end', gap: 8, marginTop: 10 },

  group: { gap: 6 },
  groupTitle: {
    fontSize: 10, color: colors.textMuted,
    textTransform: 'uppercase', letterSpacing: 0.8,
  },
  row: {
    flexDirection: 'row', alignItems: 'center', gap: 10,
    paddingHorizontal: 14, paddingVertical: 11,
  },
  rowBorder: { borderTopWidth: 1, borderTopColor: colors.borderLight },
  rowName: { fontSize: 13, fontWeight: '600', color: colors.text },
  rowDesc: { fontSize: 11, color: colors.textMuted, marginTop: 2, lineHeight: 15 },

  badgeRow: { flexDirection: 'row', gap: 5, marginTop: 6 },
  badge: {
    flexDirection: 'row', alignItems: 'center', gap: 3,
    paddingHorizontal: 6, paddingVertical: 2,
    borderRadius: radius.full,
    backgroundColor: colors.mutedSoft,
  },
  badgeText: { fontSize: 9, color: colors.textMuted },
});
