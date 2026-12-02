import type { ModelEntry, ServingAccount } from './types';

export type ModelAxis = 'effort' | 'speed';

export interface ChatModelOption {
  id: string;
  label: string;
  description?: string;
  model: string;
  connection: string;
  connectionLabel: string;
  vendor: string;
  modelClass: string;
  generation: number[];
  releasedAt?: number;
  isPreset?: boolean;
  advertised?: boolean;
  effort?: string;
  speed?: string;
  speedLabel?: string;
  accountHint?: string;
  accountTone?: 'ok' | 'warn' | 'bad';
}

const EFFORTS = ['default', 'none', 'minimal', 'light', 'low', 'standard', 'medium', 'high', 'xhigh', 'max', 'ultra'];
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

const CLASS_ORDER = ['opus', 'sonnet', 'haiku', 'sol', 'astra', 'terra', 'luna', 'pro', 'flash', 'mini', 'nano'];
const CLASS_PATTERN = /(?:^|[-_/])(flash-lite|flash|opus|sonnet|haiku|sol|astra|terra|luna|pro|mini|nano)(?=$|[-_.])/i;
const DATE_SUFFIX = /[-_](20\d{2})-?(0[1-9]|1[0-2])-?(0[1-9]|[12]\d|3[01])(?=$|[-_])/;
const capitalize = (value: string) => value.replace(/(^|[-_ ])(\w)/g, (_, separator, character) =>
  `${separator.replace(/[-_]/g, ' ')}${character.toUpperCase()}`);

function releaseTime(value: unknown): number | undefined {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) return value < 1e12 ? value * 1000 : value;
  const date = asLabel(value);
  if (!date || !/^\d{4}-\d{2}-\d{2}/.test(date)) return;
  const parsed = Date.parse(date);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function modelIdentity(model: ModelEntry, id: string) {
  const match = id.match(DATE_SUFFIX);
  const withoutDate = id.replace(DATE_SUFFIX, '');
  const kind = asLabel(model.metadata?.model_class) ?? withoutDate.match(CLASS_PATTERN)?.[1];
  const generation = withoutDate.match(/(?:^|[-_])(\d+(?:[.-]\d+)*)(?=$|[-_])/)?.[1];
  return {
    modelClass: kind ? capitalize(kind.toLowerCase()) : 'Models',
    generation: generation ? generation.split(/[.-]/).map(Number) : [],
    releasedAt: releaseTime(model.metadata?.released_at) ?? releaseTime(model.metadata?.release_date)
      ?? (match ? releaseTime(match.slice(1).join('-')) : undefined),
  };
}

function modelLabel(model: ModelEntry, id: string) {
  if (model.display_name) return model.display_name;
  const claude = /^claude-(opus|sonnet|haiku)-(\d+(?:[.-]\d+)*)(?:-|$)/i.exec(id.replace(DATE_SUFFIX, ''));
  if (claude) return `Claude ${capitalize(claude[1])} ${claude[2].replace(/-/g, '.')}`;
  const gpt = /^gpt-(\d+(?:\.\d+)*)(?:-(.+))?$/i.exec(id.replace(DATE_SUFFIX, ''));
  if (gpt) return `GPT-${gpt[1]}${gpt[2] ? ` ${capitalize(gpt[2])}` : ''}`;
  return id;
}

function compareRecency(a: ChatModelOption, b: ChatModelOption, byReleaseDate: boolean) {
  // Registration timestamps do not describe the provider's release order.
  if (byReleaseDate && a.releasedAt !== undefined && b.releasedAt !== undefined && a.releasedAt !== b.releasedAt) {
    return b.releasedAt - a.releasedAt;
  }
  for (let i = 0; i < Math.max(a.generation.length, b.generation.length); i++) {
    const difference = (b.generation[i] ?? 0) - (a.generation[i] ?? 0);
    if (difference) return difference;
  }
  return (b.releasedAt ?? 0) - (a.releasedAt ?? 0);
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
  const display = entry ?? model;
  const modelId = display.model || rawModel;
  return {
    id: model.runtime_id, label: modelLabel(display, modelId),
    description: model.description ?? display.description,
    model: modelId,
    ...modelIdentity(display, modelId),
    isPreset: !!entry && entry.runtime_id !== model.runtime_id,
    connection: String(model.provider_id ?? model.provider_name),
    connectionLabel: account?.account_name || account?.name || model.provider_name,
    vendor: modelVendor(model),
    effort: configuredEffort(model) ?? (entry && !explicitBase ? suffix?.[1] : undefined),
    speed: asLabel(model.metadata?.speed) ?? asLabel(model.metadata?.service_tier),
  };
}

export function modelVariants(option: ChatModelOption, options: ChatModelOption[]) {
  return options.filter(candidate => candidate.vendor === option.vendor && candidate.connection === option.connection && candidate.model === option.model);
}

export function chatModelChoices(model: ModelEntry, catalogue: ModelEntry[], accounts?: ServingAccount[]): ChatModelOption[] {
  const option = chatModelOption(model, catalogue, accounts);
  const capabilities = model.chat_options;
  if (!capabilities) return [option];
  return [
    { ...option, effort: capabilities.effort ?? undefined, speed: capabilities.speed ?? undefined },
    ...capabilities.variants.map(variant => ({
      ...option,
      id: variant.runtime_id,
      isPreset: true,
      advertised: true,
      effort: variant.effort ?? undefined,
      speed: variant.speed ?? undefined,
      speedLabel: variant.speed_label ?? undefined,
    })),
  ];
}

export function modelAxisPresets(option: ChatModelOption, options: ChatModelOption[], axis: ModelAxis) {
  const other = axis === 'effort' ? 'speed' : 'effort';
  const values = new Map<string, ChatModelOption>();
  for (const candidate of modelVariants(option, options)) {
    if (candidate[other] !== option[other]) continue;
    const value = candidate[axis];
    if (value === undefined) continue;
    const existing = values.get(value);
    if (!existing || candidate.id === option.id
      || (candidate.advertised && !existing.advertised && existing.id !== option.id)) {
      values.set(value, candidate);
    }
  }
  const rank = (value: string) => {
    const index = EFFORTS.indexOf(value);
    return index < 0 ? EFFORTS.length : index;
  };
  return [...values].sort(([a], [b]) => axis === 'effort' ? rank(a) - rank(b) : 0);
}

/** Model rows are logical models. Account and preset selection still resolve
 * to a registered runtime on a concrete connection. */
export function pickerModelSections(options: ChatModelOption[], vendor: string, query: string, activeId?: string) {
  const active = options.find(row => row.id === activeId);
  const matches = new Map<string, ChatModelOption[]>();
  const search = query.trim().toLowerCase();
  for (const row of options) {
    if (row.vendor !== vendor) continue;
    if (search && ![row.label, row.model, row.id, row.modelClass, row.connectionLabel].join(' ').toLowerCase().includes(search)) continue;
    const variants = matches.get(row.model) ?? [];
    variants.push(row);
    matches.set(row.model, variants);
  }
  const classes = new Map<string, ChatModelOption[]>();
  for (const variants of matches.values()) {
    const usable = variants.filter(row => row.accountTone !== 'bad');
    const available = usable.length ? usable : variants;
    const sameConnection = available.filter(row => row.connection === active?.connection);
    const preferred = sameConnection.length ? sameConnection : available;
    const row = variants.find(row => row.id === activeId) ?? preferred.find(row => !row.isPreset) ?? preferred[0];
    const group = classes.get(row.modelClass) ?? [];
    group.push(row);
    classes.set(row.modelClass, group);
  }
  const rank = (label: string) => {
    const value = CLASS_ORDER.indexOf(label.toLowerCase());
    return value < 0 ? CLASS_ORDER.length : value;
  };
  return [...classes].sort(([a], [b]) => rank(a) - rank(b)).map(([label, rows]) => {
    const byReleaseDate = rows.every(row => row.releasedAt !== undefined);
    return { label, rows: rows.sort((a, b) => compareRecency(a, b, byReleaseDate)) };
  });
}

export function modelConnectionOptions(option: ChatModelOption, options: ChatModelOption[]) {
  const connections = new Map<string, ChatModelOption[]>();
  for (const row of options) {
    if (row.vendor !== option.vendor || row.model !== option.model) continue;
    const choice = connections.get(row.connection) ?? [];
    choice.push(row);
    connections.set(row.connection, choice);
  }
  return [...connections.values()].map(choices => {
    return choices.find(row => row.id === option.id)
      ?? choices.find(row => row.effort === option.effort && row.speed === option.speed)
      ?? choices.find(row => !row.isPreset) ?? choices[0];
  });
}
