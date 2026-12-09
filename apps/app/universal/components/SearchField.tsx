import Feather from '@expo/vector-icons/Feather';
import { useState } from 'react';
import { ActivityIndicator, Platform, Pressable, StyleSheet, TextInput, View } from 'react-native';
import { colors, font, radius } from '../theme';

export default function SearchField({ value, onChangeText, label, placeholder = label + '…', size = 'md', loading = false }: {
  value: string;
  onChangeText: (value: string) => void;
  label: string;
  placeholder?: string;
  size?: 'md' | 'lg';
  loading?: boolean;
}) {
  const [focused, setFocused] = useState(false);
  const large = size === 'lg';
  return (
    <View style={[styles.field, large && styles.large, focused && styles.focused]}>
      <Feather name="search" size={large ? 15 : 13} color={colors.textMuted} accessible={false} />
      <TextInput
        value={value}
        onChangeText={onChangeText}
        accessibilityLabel={label}
        placeholder={placeholder}
        placeholderTextColor={colors.textMuted}
        autoCapitalize="none"
        autoCorrect={false}
        returnKeyType="search"
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        style={[styles.input, large && styles.largeInput]}
      />
      {loading ? (
        <ActivityIndicator size="small" color={colors.primary} />
      ) : value ? (
        <Pressable accessibilityRole="button" accessibilityLabel="Clear search" onPress={() => onChangeText('')} hitSlop={8}>
          <Feather name="x" size={14} color={colors.textMuted} />
        </Pressable>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  field: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
    paddingHorizontal: 12,
    paddingVertical: 8,
    borderRadius: radius.md,
    backgroundColor: colors.inputBg,
    borderWidth: 1,
    borderColor: colors.border,
  },
  large: { paddingHorizontal: 14, paddingVertical: 11, borderRadius: radius.lg },
  focused: { borderColor: colors.accent },
  input: {
    flex: 1,
    minWidth: 0,
    padding: 0,
    fontSize: 13,
    lineHeight: 18,
    fontFamily: font.sans,
    color: colors.text,
    ...(Platform.OS === 'web' ? { outlineStyle: 'none' as const } : {}),
  },
  largeInput: { fontSize: 14, lineHeight: 20 },
});
