/**
 * Memory — graph dashboard (stack root).
 *
 * The graph fills the content area. Tapping a graph node pushes
 * ``[...path]`` onto the Memory Stack, which hosts the editor.
 * ``router.push`` keeps ``index`` on the stack so the editor's back
 * chevron (the shared ``HeaderBack`` → ``goBack`` → ``router.back()``)
 * returns here cleanly.
 *
 * The nav header carries History/Search icon buttons like the file viewer.
 * Search opens below the header, filters the graph (matching nodes glow,
 * others dim), and shows a shared Memory results panel.
 */

import { useCallback, useEffect, useLayoutEffect, useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';
import { useRouter, useNavigation } from 'expo-router';
import { useIsFocused } from '@react-navigation/native';
import GraphView from '../../../components/GraphView';
import { HeaderIconButton, HeaderRight, useHeaderInset } from '../../../components/screenHeader';
import { MemorySearchBar, MemorySearchResults } from '../../../components/memory/MemorySearch';
import { useAgentResourceRefresh } from '../../../hooks/useAgentResourceRefresh';
import { useVault } from '../../../stores/vault';
import Button from '../../../components/Button';
import { usePrivateInbox } from '../../../hooks/usePrivateInbox';
import { currentAgentScope } from '../../../services/api';
import { colors } from '../../../theme';

// ── Main screen ──

export default function MemoryGraphScreen() {
  const router = useRouter();
  const navigation = useNavigation();
  const headerInset = useHeaderInset();
  const focused = useIsFocused();
  const scope = currentAgentScope();
  const {
    graph: storedGraph,
    graphScope,
    graphLoading,
    graphError,
    highlightNodeIds,
    searchQuery,
    searchResults,
    search,
    clearSearch,
    loadGraph,
  } = useVault();
  const connected = useAgentResourceRefresh('vault', loadGraph);
  const count = usePrivateInbox(connected && focused);
  const [searchVisible, setSearchVisible] = useState(false);
  const graph = graphScope === scope ? storedGraph : null;

  useEffect(() => { clearSearch(); }, [clearSearch, scope]);

  const openNote = (path: string) => {
    // Split on ``/`` so folder segments become individual route segments
    // — the ``[...path]`` catch-all receives them as an array.
    router.push({
      pathname: '/(tabs)/memory/[...path]',
      params: { path: path.split('/') },
    });
  };

  const openLearning = useCallback(() => router.push('/(tabs)/memory/learning'), [router]);
  const openHistory = useCallback(() => router.push('/(tabs)/memory/history'), [router]);
  const openHealth = useCallback(() => router.push('/(tabs)/memory/health'), [router]);
  const openSearch = useCallback(() => setSearchVisible(true), []);
  const closeSearch = useCallback(() => {
    clearSearch();
    setSearchVisible(false);
  }, [clearSearch]);

  // Match the file viewer header: History and Search sit together as
  // icon-only actions in the right slot, while search itself opens below.
  useLayoutEffect(() => {
    navigation.setOptions({
      title: 'Memory',
      headerRight: () => (
        <HeaderRight>
          <HeaderIconButton icon="book-open" accessibilityLabel="Personal learning" onPress={openLearning} />
          <HeaderIconButton icon="activity" accessibilityLabel="Vault health" onPress={openHealth} />
          <HeaderIconButton icon="clock" accessibilityLabel="History" onPress={openHistory} />
          <HeaderIconButton
            icon="search"
            active={searchVisible}
            accessibilityLabel="Search"
            onPress={openSearch}
          />
        </HeaderRight>
      ),
    });
  }, [navigation, openLearning, openHistory, openHealth, openSearch, searchVisible]);

  return (
    <View style={styles.mainArea}>
      {count !== undefined && !searchVisible && (
        <View style={[styles.banner, { top: headerInset + 10 }]}>
          <Button icon="inbox" size="sm" variant={count ? 'primary' : 'secondary'}
            label={count ? 'Private workspace · ' + count + ' to review' : 'Private workspace'}
            onPress={() => router.push('/(tabs)/memory/workroom')} />
        </View>
      )}
      {graph && graph.nodes.length > 0 ? (
        <GraphView
          data={graph}
          active={focused}
          highlightNodeIds={highlightNodeIds}
          onSelectNode={openNote}
        />
      ) : (
        <View style={styles.graphEmpty}>
          <Text style={styles.emptyText}>
            {!connected ? 'Reconnecting to the agent…' : graphLoading || graphScope !== scope
              ? 'Loading graph…' : graphError ? 'Could not load the memory graph.' : 'No notes to visualize'}
          </Text>
          {connected && graphError && !graphLoading && (
            <Text accessibilityRole="button" style={styles.retry} onPress={() => { void loadGraph(); }}>Retry</Text>
          )}
        </View>
      )}
      <View style={[styles.searchOverlay, { top: headerInset + 10 }]}>
        <MemorySearchBar
          visible={searchVisible}
          query={searchQuery}
          placeholder="Search notes..."
          countLabel={searchQuery ? String(searchResults.length) : undefined}
          onChangeQuery={(q) => {
            if (q) void search(q);
            else clearSearch();
          }}
          onClose={closeSearch}
        />
        {searchVisible ? (
          <MemorySearchResults
            query={searchQuery}
            results={searchResults}
            onSelect={openNote}
            onClear={closeSearch}
          />
        ) : null}
      </View>
    </View>
  );
}

// ── Styles ──

const styles = StyleSheet.create({
  mainArea: { flex: 1 },
  banner: { position: 'absolute', alignSelf: 'center', zIndex: 10 },
  searchOverlay: {
    position: 'absolute',
    left: 0,
    right: 0,
    zIndex: 50,
  },
  graphEmpty: { flex: 1, justifyContent: 'center', alignItems: 'center' },
  emptyText: { color: colors.textMuted, fontSize: 12, padding: 14 },
  retry: { color: colors.primary, fontSize: 13, padding: 8 },
});
