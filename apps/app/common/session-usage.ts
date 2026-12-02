import type { ChatMessage, ModelEntry, ProviderAccounts, ServingAccount, SessionContext } from './types';

export function sessionContextPercent(context?: SessionContext): number | null {
  if (!context || !Number.isFinite(context.context_window) || context.context_window <= 0) return null;
  const percent = context.used_pct ?? (typeof context.used_tokens === 'number'
    ? context.used_tokens / context.context_window * 100 : NaN);
  return Number.isFinite(percent) && percent >= 0 ? Math.round(percent) : null;
}

export function sessionEntryModel(models: ModelEntry[], pin?: string): ModelEntry | undefined {
  const enabled = models.filter(model => model.kind === 'llm' && model.enabled && model.provider_enabled !== false);
  return pin ? enabled.find(model => model.runtime_id === pin || model.chat_options?.variants.some(option => option.runtime_id === pin))
    : enabled.find(model => model.is_classifier) ?? enabled[0];
}

export function isModelProvider(model: ModelEntry, provider: ProviderAccounts): boolean {
  return provider.provider_id == null ? model.provider_name === provider.provider : model.provider_id === provider.provider_id;
}

export function accountAtLimit(account: ServingAccount): boolean {
  return account.limited === true || account.status === 'rate_limited'
    || [account.quota?.primary_used_percent, account.quota?.secondary_used_percent].some(value => typeof value === 'number' && value >= 100);
}

/** A connection with a single account can be picked through the existing model pin.
 * Choosing an individual account inside a pool is the provider's responsibility. */
export function accountModel(
  models: ModelEntry[], entry: ModelEntry | undefined, provider: ProviderAccounts, account: ServingAccount,
): ModelEntry | undefined {
  if (!entry || !provider.enabled || !provider.reachable || provider.accounts.length !== 1
    || provider.accounts[0].id !== account.id || account.enabled === false || account.dead
    || (account.status && account.status !== 'ok') || accountAtLimit(account)) return;
  return models.find(model => model.kind === 'llm' && model.enabled && model.provider_enabled !== false
    && isModelProvider(model, provider) && model.model === entry.model);
}

const HANDOFF_LIMIT = 12_000;

/** Quote only user-visible text from recent messages, with no tool bodies,
 * attachment references or sends whose delivery is still unknown. */
export function sessionHandoffDraft(messages: ChatMessage[], draft: string): string {
  const userDraft = draft.trim();
  const header = 'Continue the work from these recent conversation excerpts. Verify unfinished actions before repeating them.';
  const excerpts: string[] = [];
  const draftSection = userDraft ? `\n\n## Unsent draft\n${userDraft.slice(0, 4_000)}${userDraft.length > 4_000 ? '\n[…]': ''}` : '';
  let available = HANDOFF_LIMIT - header.length - draftSection.length;
  for (let i = messages.length - 1; i >= 0 && available > 200 && excerpts.length < 16; i--) {
    const message = messages[i];
    if ((message.role !== 'user' && message.role !== 'assistant') || message.streaming
      || (message.delivery && message.delivery !== 'confirmed' && message.delivery !== 'failed') || !message.text?.trim()) continue;
    const author = message.role === 'user' ? 'User' : 'Agent';
    const title = message.delivery === 'failed' ? `${author} (rejected send)` : author;
    const text = message.text.trim();
    const limit = Math.min(available - title.length - 12, 4_000);
    const excerpt = `\n\n## ${title}\n${text.slice(0, limit)}${text.length > limit ? '\n[…]': ''}`;
    excerpts.push(excerpt);
    available -= excerpt.length;
  }
  if (!excerpts.length && !userDraft) return '';
  return header + excerpts.reverse().join('') + draftSection;
}
