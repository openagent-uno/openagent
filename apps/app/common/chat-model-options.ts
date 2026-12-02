import type { ModelEntry, ServingAccount } from './types';

export type ModelAxis = 'effort' | 'speed';

export interface ChatModelOption {
  id: string;
  label: string;
  model: string;
  connection: string;
  connectionLabel: string;
  vendor: string;
  effort?: string;
  speed?: string;
  accountHint?: string;
  accountTone?: 'ok' | 'warn' | 'bad';
}

const EFFORTS = ['none', 'minimal', 'light', 'low', 'standard', 'medium', 'high', 'xhigh', 'max', 'ultra'];
const VENDORS = new Map([
  ['anthropic', 'Anthropic'], ['codex', 'Codex'], ['openai', 'OpenAI'], ['google', 'Google'],
  ['deepseek', 'DeepSeek'], ['mistral', 'Mistral'], ['groq', 'Groq'], ['openrouter', 'OpenRouter'], ['local', 'Local'],
]);

const asLabel = (value: unknown) => typeof value === 'string' && value.trim() ? value.trim() : undefined;
export const vendorLabel = (vendor: string) => VENDORS.get(vendor) || vendor;

export function modelVendor(model: ModelEntry): string {
  const connection = model.provider_name.toLowerCase();
  if (/^codex(?:$|[-_])/.test(connection)) return 'codex';
  const vendor = asLabel(model.metadata?.vendor)?.toLowerCase();
  if (vendor && VENDORS.has(vendor)) return vendor;
  const named = [...VENDORS.keys()].find(key => key !== 'local' && (connection === key || connection.startsWith(`${key}-`)));
  if (named) return named;
  if (/^claude-/.test(model.model)) return 'anthropic';
  if (/^gemini-/.test(model.model)) return 'google';
  if (/^gpt-/.test(model.model)) return 'openai';
  return connection || 'Models';
}

function configuredEffort(model: ModelEntry): string | undefined {
  return asLabel(model.metadata?.reasoning_effort) ?? asLabel(model.metadata?.thinking_effort)
    ?? asLabel(model.metadata?.effort);
}

/** A suffixed preset can share a row only when the exact base is actually
 * registered on the same connection. Selecting it still pins that exact ID. */
export function chatModelOption(model: ModelEntry, catalogue: ModelEntry[], accounts?: ServingAccount[]): ChatModelOption {
  const rawModel = model.model || model.runtime_id;
  const suffix = /-(minimal|low|medium|high|xhigh|max|ultra)$/.exec(rawModel);
  const explicitBase = asLabel(model.metadata?.base_model);
  const suffixBase = suffix && model.settings_schema?.some(setting => setting.key === 'reasoning_effort')
    ? rawModel.slice(0, -suffix[0].length) : undefined;
  const base = explicitBase ?? suffixBase;
  const entry = base ? catalogue.find(candidate => candidate.provider_id === model.provider_id && candidate.model === base) : undefined;
  const account = accounts?.length === 1 ? accounts[0] : undefined;
  return {
    id: model.runtime_id, label: entry?.display_name || (entry ? base : model.display_name) || rawModel,
    model: entry?.model ?? rawModel,
    connection: String(model.provider_id ?? model.provider_name),
    connectionLabel: account?.account_name || account?.name || model.provider_name,
    vendor: modelVendor(model),
    effort: configuredEffort(model) ?? (entry && !explicitBase ? suffix?.[1] : undefined),
    speed: asLabel(model.metadata?.speed) ?? asLabel(model.metadata?.service_tier),
  };
}

export function modelVariants(option: ChatModelOption, options: ChatModelOption[]) {
  return options.filter(candidate => candidate.connection === option.connection && candidate.model === option.model);
}

export function modelAxisPresets(option: ChatModelOption, options: ChatModelOption[], axis: ModelAxis) {
  const other = axis === 'effort' ? 'speed' : 'effort';
  const values = new Map<string, ChatModelOption>();
  for (const candidate of modelVariants(option, options)) {
    if (candidate[other] !== option[other]) continue;
    const value = candidate[axis] ?? 'default';
    if (!values.has(value) || candidate.id === option.id) values.set(value, candidate);
  }
  return [...values].sort(([a],[b]) => axis === 'effort' ? EFFORTS.indexOf(a) - EFFORTS.indexOf(b) : 0);
}
