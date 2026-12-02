import { useEffect, useMemo, useState } from 'react';
import { Platform, Pressable, ScrollView, StyleSheet, Text, TextInput, View, useWindowDimensions } from 'react-native';
import Feather from '@expo/vector-icons/Feather';
import { modelAxisPresets, modelConnectionOptions, modelVariants, pickerModelSections, vendorLabel, type ChatModelOption, type ModelAxis } from '../../common/chat-model-options';
import { colors, radius } from '../theme';
import ProviderMark from './models/ProviderMark';
import PopupMenu, { type PopupMenuItem } from './PopupMenu';

const hover = Platform.OS === 'web' ? { className: 'oa-side-row' } as any : {};
const presetLabel = (value: string) => {
  if (value === 'xhigh') return 'XHigh';
  return value.charAt(0).toUpperCase() + value.slice(1);
};

export default function ChatModelPicker({ options, activeId, disabled, onSelect, onClose }: {
  options: ChatModelOption[];
  activeId?: string;
  disabled?: boolean;
  onSelect: (id: string | undefined) => void;
  onClose: () => void;
}) {
  const [query, setQuery] = useState('');
  const { width, height } = useWindowDimensions();
  const active = options.find(item => item.id === activeId);
  const vendors = useMemo(() => [...new Set(options.map(option => option.vendor))], [options]);
  const [pickedVendor, setPickedVendor] = useState(active?.vendor ?? vendors[0]);
  const vendor = vendors.includes(pickedVendor) ? pickedVendor : active?.vendor ?? vendors[0];
  const sections = useMemo(() => pickerModelSections(options, vendor, query, activeId), [options, vendor, query, activeId]);
  const visibleModel = (active?.vendor === vendor ? active : undefined) ?? sections[0]?.rows[0];
  const isPreview = visibleModel !== undefined && visibleModel.id !== activeId;
  const accounts = visibleModel ? modelConnectionOptions(visibleModel, options) : [];

  useEffect(() => {
    if (Platform.OS !== 'web') return;
    const stop = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.preventDefault(); onClose(); }
    };
    window.addEventListener('keydown', stop);
    return () => window.removeEventListener('keydown', stop);
  }, [onClose]);

  const renderAxis = (axis: ModelAxis) => {
    if (!visibleModel) return null;
    const presets = modelAxisPresets(visibleModel, options, axis);
    if (!presets.length) return null;
    const label = axis === 'effort' ? 'Effort' : 'Speed';
    const value = visibleModel[axis];
    const current = axis === 'speed' && visibleModel.speedLabel
      ? visibleModel.speedLabel : value === undefined ? undefined : presetLabel(value);
    const clearSpeed = axis === 'speed' && visibleModel.advertised && visibleModel.speed !== undefined
      ? modelVariants(visibleModel, options).find(row => row.effort === visibleModel.effort && row.speed === undefined)
      : undefined;
    return (
      <View style={styles.axisRow}>
        <Text style={styles.axisLabel}>{label}</Text>
        {axis === 'speed' ? (
          <PopupMenu triggerIcon="chevron-down" triggerSize={13} triggerText={current ?? 'Choose speed'} triggerStyle={[styles.dropdown, styles.speedDropdown]}
            accessibilityLabel={current ? `Speed ${current}, menu` : 'Choose speed'} disabled={disabled}
            items={[...presets.map<PopupMenuItem>(([value, row]) => ({ label: `Speed ${row.speedLabel ?? presetLabel(value)}`,
              icon: row.id === visibleModel.id ? 'check' : undefined,
              onPress: () => { if (row.id !== activeId) onSelect(row.id); } })),
              ...(clearSpeed ? [{ label: 'Clear speed', onPress: () => onSelect(clearSpeed.id) }] : []),
            ]} />
        ) : (
          <View style={styles.presetList}>
            {presets.map(([value, row]) => {
              const selected = row.id === visibleModel.id;
              return <Pressable key={value} {...hover} disabled={disabled || row.id === activeId}
                accessibilityRole="button" accessibilityState={{ selected }}
                accessibilityLabel={`${label} ${presetLabel(value)}`} onPress={() => onSelect(row.id)}
                style={[styles.preset, selected && styles.activePreset]}>
                <Text style={[styles.presetText, selected && styles.activeText]}>{presetLabel(value)}</Text>
              </Pressable>;
            })}
          </View>
        )}
      </View>
    );
  };

  return (
    <View testID="chat-model-picker" style={[styles.menu, { width: Math.min(470, width - 58), maxHeight: Math.min(510, height * 0.63) }]}>
      <View style={styles.providerTabs} accessibilityRole="tablist" accessibilityLabel="Model providers">
        {vendors.map(item => {
          const selected = item === vendor;
          return (
            <Pressable key={item} {...hover} accessibilityRole="tab" accessibilityLabel={vendorLabel(item)}
              accessibilityState={{ selected }} aria-selected={selected}
              onPress={() => { setPickedVendor(item); setQuery(''); }}
              style={[styles.providerTab, selected && styles.activeProviderTab]}>
              <ProviderMark vendor={item === 'codex' ? 'openai' : item} access="api" size={19} />
              <Text numberOfLines={1} style={[styles.providerTabText, selected && styles.activeText]}>{vendorLabel(item)}</Text>
            </Pressable>
          );
        })}
      </View>
      <View style={styles.searchRow}>
        <Feather name="search" size={15} color={colors.textMuted} />
        <TextInput autoFocus accessibilityLabel="Search models" placeholder="Search models" placeholderTextColor={colors.textMuted}
          style={styles.search} value={query} onChangeText={setQuery} />
        <Pressable {...hover} accessibilityRole="button" accessibilityLabel="Close model picker" onPress={onClose} style={styles.close}>
          <Feather name="x" size={16} color={colors.textSecondary} />
        </Pressable>
      </View>
      <ScrollView key={vendor} style={styles.scroll} keyboardShouldPersistTaps="handled">
        {!query.trim() && <Pressable {...hover} disabled={disabled} accessibilityRole="button" accessibilityState={{ selected: !activeId }}
          style={[styles.row, !activeId && styles.activeRow]} onPress={() => onSelect(undefined)}>
          <Feather name="zap" size={14} color={colors.accent} />
          <Text style={[styles.rowTitle, styles.autoTitle]}>Auto (router)</Text>
          {!activeId && <Feather name="check" size={15} color={colors.accent} />}
        </Pressable>}
        {sections.map(section => (
          <View key={section.label} style={styles.section}>
            {section.label !== 'Models' && <Text accessibilityRole="header" style={styles.classLabel}>{section.label}</Text>}
            {section.rows.map(option => {
              const selected = option.id === activeId;
              return <Pressable key={option.model} {...hover} disabled={disabled} accessibilityRole="button"
                accessibilityState={{ selected }} accessibilityLabel={`${option.label}, ${option.connectionLabel}`}
                style={[styles.row, selected && styles.activeRow]} onPress={() => onSelect(option.id)}>
                <View style={styles.rowCopy}>
                  <Text style={styles.rowTitle} numberOfLines={1}>{option.label}</Text>
                  {!!option.description && <Text style={styles.hint} numberOfLines={2}>{option.description}</Text>}
                </View>
                {selected && <Feather name="check" size={15} color={colors.accent} />}
              </Pressable>;
            })}
          </View>
        ))}
        {!sections.length && !!query.trim() && <Text style={styles.empty}>No matching models</Text>}
      </ScrollView>
      <View testID="chat-model-controls" style={styles.controls}>
        {visibleModel && <View style={styles.selection}>
          <View style={styles.selectionText}>
            <Text style={styles.selectionName} numberOfLines={1}>
              {isPreview ? `Preview · ${visibleModel.label}` : visibleModel.label}
            </Text>
            {accounts.length < 2 && <Text style={styles.hint} numberOfLines={1}>{visibleModel.connectionLabel}</Text>}
          </View>
          {accounts.length > 1 && <PopupMenu triggerIcon="chevron-down" triggerSize={13}
            triggerText={visibleModel.connectionLabel} triggerStyle={styles.dropdown}
            accessibilityLabel="Choose model account" disabled={disabled}
            items={accounts.map(option => ({ label: option.connectionLabel,
              icon: option.id === visibleModel.id ? 'check' : undefined, onPress: () => onSelect(option.id) }))} />}
          {visibleModel.accountHint && <Text style={[styles.hint, visibleModel.accountTone === 'bad' && styles.limited]}>{visibleModel.accountHint}</Text>}
        </View>}
        {renderAxis('effort')}
        {renderAxis('speed')}
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  menu: { position: 'absolute', bottom: 36, left: 0, borderRadius: radius.lg, borderWidth: 1, borderColor: colors.borderStrong, backgroundColor: colors.panelBgSolid, shadowColor: colors.shadowColor, shadowOffset: { width: 0, height: 6 }, shadowOpacity: 0.9, shadowRadius: 16, zIndex: 50, elevation: 8 },
  providerTabs: { flexDirection: 'row', flexWrap: 'wrap', padding: 8, gap: 5, borderBottomWidth: 1, borderBottomColor: colors.border },
  providerTab: { minHeight: 34, flexDirection: 'row', alignItems: 'center', gap: 6, paddingHorizontal: 8, borderRadius: radius.sm, borderWidth: 1, borderColor: 'transparent' },
  activeProviderTab: { backgroundColor: colors.hover, borderColor: colors.borderStrong },
  providerTabText: { color: colors.textSecondary, fontSize: 12, fontWeight: '600' },
  searchRow: { flexDirection: 'row', alignItems: 'center', paddingHorizontal: 12, gap: 8, minHeight: 44, borderBottomWidth: 1, borderBottomColor: colors.border },
  search: { flex: 1, color: colors.text, fontSize: 13, minHeight: 36, minWidth: 0 },
  close: { width: 30, height: 30, alignItems: 'center', justifyContent: 'center', borderRadius: radius.sm },
  scroll: { flexGrow: 0, flexShrink: 1, minHeight: 0, marginVertical: 5 },
  section: { paddingVertical: 4, borderTopWidth: StyleSheet.hairlineWidth, borderTopColor: colors.borderLight },
  classLabel: { color: colors.textSecondary, fontSize: 11, fontWeight: '700', paddingHorizontal: 16, paddingTop: 6, paddingBottom: 3 },
  hint: { color: colors.textSecondary, fontSize: 11 },
  limited: { color: colors.warning },
  row: { flexDirection: 'row', alignItems: 'center', marginHorizontal: 6, paddingHorizontal: 10, gap: 8, minHeight: 34, borderRadius: radius.sm },
  activeRow: { backgroundColor: colors.hover },
  rowCopy: { flex: 1, minWidth: 0, gap: 2, paddingVertical: 6 },
  rowTitle: { color: colors.text, fontSize: 13, fontWeight: '600' },
  autoTitle: { flex: 1 },
  empty: { padding: 14, color: colors.textSecondary, fontSize: 13 },
  selection: { flexDirection: 'row', alignItems: 'center', gap: 8, paddingTop: 8 },
  selectionText: { flex: 1, minWidth: 0 },
  selectionName: { color: colors.text, fontSize: 12, fontWeight: '700' },
  dropdown: { maxWidth: '60%', minHeight: 30, paddingHorizontal: 9, borderRadius: radius.sm, borderWidth: 1, borderColor: colors.border },
  speedDropdown: { minWidth: 102 },
  controls: { flexShrink: 0, borderTopWidth: 1, borderTopColor: colors.border, paddingHorizontal: 12, paddingBottom: 4 },
  axisRow: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 10, minHeight: 42, paddingVertical: 4 },
  axisLabel: { color: colors.textSecondary, fontSize: 12, fontWeight: '600', minWidth: 44 },
  presetList: { flex: 1, flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'flex-end', gap: 5 },
  preset: { minHeight: 30, paddingHorizontal: 9, justifyContent: 'center', borderRadius: radius.sm, borderWidth: 1, borderColor: colors.border },
  activePreset: { borderColor: colors.accent, backgroundColor: colors.accentSoft },
  presetText: { color: colors.textSecondary, fontSize: 12 },
  activeText: { color: colors.text, fontWeight: '700' },
});
