import { memo, useCallback, useRef, useState } from 'react';
import { Platform, Pressable, ScrollView, StyleSheet, Text, View, useWindowDimensions } from 'react-native';
import Feather from '@expo/vector-icons/Feather';
import type { ModelEntry, ProviderAccounts, ServingAccount, SessionContext } from '../../common/types';
import { accountAtLimit, accountModel, isModelProvider, sessionContextPercent, sessionEntryModel } from '../../common/session-usage';
import { usePopoverDismiss } from '../hooks/usePopoverDismiss';
import { colors, radius } from '../theme';
import { accountState, formatDuration, headroomColor, limitedRemainingS, quotaWindows } from './accountQuota';
import Button from './Button';
import ContextPanel from './ContextPanel';

type Props = {
  context?: SessionContext;
  providers: ProviderAccounts[] | null;
  models: ModelEntry[];
  pin?: string;
  canSwitch: boolean;
  usageError: boolean;
  onRefresh: () => void;
  onSelectModel: (id: string | undefined) => void;
  onHandoff?: () => void;
};

const hoverClass = Platform.OS === 'web' ? { className: 'oa-side-row' } as any : {};
const labelFor = (account: ServingAccount) => account.account_name || account.name || account.id;
const contextLabel = (percent: number | null, estimated: boolean) =>
  percent === null ? 'Context' : `Context ${estimated ? '≈' : ''}${percent}%`;

function accountLabel(account: ServingAccount) {
  if (account.enabled === false) return 'Disabled';
  const state = accountState(account);
  if (state === 'auth_expired') return 'Sign-in expired';
  if (account.expires_at_ms && account.expires_at_ms <= Date.now()) return 'Sign-in refresh needed';
  if (state === 'rate_limited') {
    const remaining = limitedRemainingS(account);
    return remaining !== null ? `Limited · ${formatDuration(remaining)}` : 'Limited';
  }
  const windows = quotaWindows(account);
  if (!windows.length) return 'Quota unreported';
  return `${Math.max(0, 100 - Math.round(Math.max(...windows.map(window => window.usedPercent))))}% left`;
}

function Meter({ value }: { value: number }) {
  const percent = Math.max(0, Math.min(100, value));
  return <View style={styles.track}><View style={[styles.fill, { width: `${percent}%`, backgroundColor: headroomColor(percent) }]} /></View>;
}

export default memo(function ChatUsageBar({ context, providers, models, pin, canSwitch, usageError,
  onRefresh, onSelectModel, onHandoff }: Props) {
  const [panel, setPanel] = useState<'context' | 'usage' | null>(null);
  const closePanel = useCallback(() => setPanel(null), []);
  const trigger = useRef<View>(null);
  const anchor = usePopoverDismiss(panel !== null, closePanel, trigger);
  const { height } = useWindowDimensions();
  const model = sessionEntryModel(models, pin);
  const activeProvider = model && providers?.find(provider => isModelProvider(model, provider));
  const activeAccount = activeProvider?.accounts.length === 1 ? activeProvider.accounts[0] : undefined;
  const rows = providers?.filter(provider => provider.accounts.length > 0) ?? [];
  const unavailable = providers?.some(provider => provider.enabled && provider.status === 'unreachable') === true;
  const contextPercent = sessionContextPercent(context);
  const hasPool = (activeProvider?.accounts.length ?? 0) > 1;
  const isLimited = !!activeProvider?.accounts.length && activeProvider.accounts.every(accountAtLimit);
  const usageLabel = activeAccount ? accountLabel(activeAccount) : hasPool ? (isLimited ? 'Pool limited' : 'Pooled accounts') : null;
  const usageText = activeAccount ? `${labelFor(activeAccount)} · ${usageLabel}`
    : usageLabel ?? (unavailable && !rows.length ? 'Usage unavailable' : 'Usage');
  const toggle = (next: 'context' | 'usage') => setPanel(current => current === next ? null : next);

  return (
    <View style={styles.root} testID="chat-usage-bar">
      {panel && (
        <View ref={anchor} style={[styles.panel, { maxHeight: Math.min(360, height * 0.47) }]}>
          <View style={styles.panelHead}>
            <Text style={styles.panelTitle}>{panel === 'context' ? 'Session context' : 'Provider usage'}</Text>
            {panel === 'usage' && <Button variant="ghost" size="xs" icon="refresh-cw" label="Refresh usage" onPress={onRefresh} />}
            <Pressable onPress={closePanel} style={styles.iconButton} {...hoverClass}
              accessibilityRole="button" accessibilityLabel={panel === 'context' ? 'Close context details' : 'Close usage details'}>
              <Feather name="x" size={15} color={colors.textSecondary} />
            </Pressable>
          </View>
          <ScrollView style={styles.scroll} keyboardShouldPersistTaps="handled">
            {panel === 'context' ? (
              contextPercent !== null && context?.sections?.length ? (
                <ContextPanel context={context} variant="embedded" respectVisibilityPreference={false} />
              ) : <Text style={styles.description}>{contextPercent === null
                ? 'Context usage is available after the first completed turn.'
                : `${context?.window_source === 'fallback' ? 'Estimated: ' : ''}${contextPercent}% of the context window used.`}</Text>
            ) : (
              <>
                {usageError && <Text style={styles.description}>{providers ? 'Last reported usage. Refresh failed.' : 'Usage could not be loaded.'}</Text>}
                {!usageError && !providers && <Text style={styles.description}>Loading usage…</Text>}
                {providers && !rows.length && <Text style={styles.description}>{unavailable
                  ? 'This agent could not return account usage for this login.'
                  : 'This agent reports no subscription accounts.'}</Text>}
                {pin && <Button variant="ghost" size="xs" label="Use automatic routing" disabled={!canSwitch}
                  onPress={() => onSelectModel(undefined)} style={styles.auto} />}
                {rows.map(provider => (
                  <View key={provider.provider_id ?? provider.provider} style={styles.provider}>
                    <Text style={styles.providerName}>{provider.provider}</Text>
                    {provider.accounts.map(account => {
                      const choice = accountModel(models, model, provider, account);
                      const active = pin !== undefined && activeAccount === account;
                      const windows = quotaWindows(account);
                      return (
                        <View key={account.id} style={styles.accountRow}>
                          <View style={styles.accountHead}>
                            <View style={styles.accountName}>
                              <Text style={styles.name} numberOfLines={1}>{labelFor(account)}</Text>
                              <Text style={styles.description}>{accountLabel(account)}</Text>
                            </View>
                            {active ? <Text style={styles.selected}>Selected</Text> : choice ? (
                              <Button label="Use account" accessibilityLabel={`Use account ${labelFor(account)}`}
                                variant="secondary" size="xs" disabled={!canSwitch || usageError}
                                onPress={() => onSelectModel(choice.runtime_id)} />
                            ) : null}
                          </View>
                          {windows.map((window, index) => (
                            <View key={index} style={styles.window}>
                              <Text style={styles.description} numberOfLines={1}>
                                {window.label} · {Math.round(window.usedPercent)}% used
                                {window.resetAfterS !== null ? ` · resets in ${formatDuration(window.resetAfterS)}` : ''}
                              </Text>
                              <Meter value={window.usedPercent} />
                            </View>
                          ))}
                        </View>
                      );
                    })}
                    {provider.accounts.length > 1 && <Text style={styles.description}>Account selection is managed by this provider’s pool.</Text>}
                  </View>
                ))}
              </>
            )}
          </ScrollView>
        </View>
      )}
      <View style={styles.bar}>
        <Pressable ref={panel === 'context' ? trigger : undefined} {...hoverClass} onPress={() => toggle('context')} style={styles.control}
          accessibilityRole="button" accessibilityState={{ expanded: panel === 'context' }} accessibilityLabel={contextLabel(contextPercent, context?.window_source === 'fallback')}>
          <Feather name="layers" color={contextPercent === null ? colors.textMuted : headroomColor(contextPercent)} size={13} />
          <Text style={styles.label} numberOfLines={1}>{contextLabel(contextPercent, context?.window_source === 'fallback')}</Text>
        </Pressable>
        <Pressable ref={panel === 'usage' ? trigger : undefined} {...hoverClass} onPress={() => toggle('usage')} style={[styles.control, styles.usageControl]}
          accessibilityRole="button" accessibilityState={{ expanded: panel === 'usage' }} accessibilityLabel={usageLabel ? `Usage, ${usageLabel}` : usageText}>
          <Feather name="activity" color={isLimited ? colors.warning : colors.textSecondary} size={13} />
          <Text style={[styles.label, isLimited && styles.warning]} numberOfLines={1}>
            {usageText}
          </Text>
        </Pressable>
        {onHandoff && <Pressable {...hoverClass} onPress={onHandoff} style={[styles.control, styles.handoff]}
          accessibilityRole="button" accessibilityLabel="Continue on another agent">
          <Feather name="repeat" color={isLimited ? colors.warning : colors.textSecondary} size={13} />
          <Text style={[styles.label, isLimited && styles.warning]} numberOfLines={1}>Handoff</Text>
        </Pressable>}
      </View>
    </View>
  );
});

const styles = StyleSheet.create({
  root: { marginHorizontal: 20, marginBottom: 8, position: 'relative', zIndex: 4 },
  bar: { flexDirection: 'row', alignItems: 'center', minHeight: 34, borderTopWidth: StyleSheet.hairlineWidth, borderTopColor: colors.border, gap: 5, paddingTop: 3 },
  control: { flexDirection: 'row', minHeight: 30, alignItems: 'center', borderRadius: radius.sm, paddingHorizontal: 7, gap: 5, flexShrink: 1 },
  usageControl: { flexShrink: 2, minWidth: 0 },
  handoff: { marginLeft: 'auto', flexShrink: 0 },
  label: { color: colors.textSecondary, fontSize: 12, flexShrink: 1 },
  warning: { color: colors.warning },
  panel: { position: 'absolute', bottom: 40, left: 0, width: 400, maxWidth: '100%', padding: 12, gap: 8, borderRadius: radius.lg, borderWidth: 1, borderColor: colors.borderStrong, backgroundColor: colors.surfaceElevated, zIndex: 5, elevation: 5 },
  panelHead: { flexDirection: 'row', alignItems: 'center', gap: 5 },
  panelTitle: { flex: 1, color: colors.text, fontSize: 14, fontWeight: '700' },
  iconButton: { width: 28, height: 28, alignItems: 'center', justifyContent: 'center', borderRadius: radius.sm },
  scroll: { flexGrow: 0, flexShrink: 1 },
  provider: { borderTopWidth: StyleSheet.hairlineWidth, borderTopColor: colors.border, marginTop: 8, paddingTop: 8, gap: 5 },
  providerName: { color: colors.textSecondary, fontSize: 12, fontWeight: '600' },
  accountRow: { paddingVertical: 5, gap: 5 },
  accountHead: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  accountName: { flex: 1, minWidth: 0 },
  name: { color: colors.text, fontSize: 13, fontWeight: '600' },
  selected: { color: colors.accent, fontSize: 12, fontWeight: '600' },
  description: { color: colors.textSecondary, fontSize: 12, lineHeight: 16 },
  window: { gap: 3 },
  track: { height: 3, borderRadius: 2, overflow: 'hidden', backgroundColor: colors.mutedSoft },
  fill: { height: '100%' },
  auto: { alignSelf: 'flex-start' },
});
