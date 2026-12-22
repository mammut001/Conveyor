import type { ProviderConfig } from '../consoleModel'
import { describeFailure } from '../failureText'

export type ProviderField = 'provider_id' | 'provider_name' | 'base_url' | 'model' | 'wire_api' | 'reasoning_effort' | 'env_key' | 'api_key'
export type ProviderDraft = Record<ProviderField, string>
export const PROVIDER_FIELDS: ProviderField[] = ['provider_id', 'provider_name', 'base_url', 'model', 'wire_api', 'reasoning_effort', 'env_key', 'api_key']
export const REASONING_LABELS: [string, string][] = [['none', '不推理'], ['minimal', '最低'], ['low', '低'], ['medium', '中'], ['high', '高'], ['xhigh', '最高']]
export const PROVIDER_HINTS: Partial<Record<ProviderField, string>> = {
  provider_id: '给这家服务商起个英文小名，选了上面的预设会自动填好',
  base_url: '服务商给你的接口网址，远程服务必须用 https',
  wire_api: '选了服务商会自动填好。只有 OpenAI 官方用 Responses；其他服务商（包括 Anthropic、Gemini）都用 Chat Completions。',
  model: '点「获取模型列表」从服务商读取可用模型',
  reasoning_effort: '越高越仔细，也越慢',
  env_key: '密钥在服务器上的存放名称，选了预设会自动填好，一般不用改',
}

export function isLocalBaseUrl(url: string): boolean {
  try { return ['localhost', '127.0.0.1', '[::1]'].includes(new URL(url.trim()).hostname) } catch { return false }
}

export function providerDraft(config: ProviderConfig | null): ProviderDraft {
  return {
    provider_id: config?.provider_id || '', provider_name: config?.provider_name || '', base_url: config?.base_url || '',
    // Chat Completions is what most OpenAI-compatible providers speak; Responses is only chosen explicitly (see OpenAI preset).
    model: config?.model || '', wire_api: config?.wire_api || 'chat', reasoning_effort: config?.reasoning_effort || 'minimal',
    env_key: config?.env_key || 'OPENAI_API_KEY', api_key: '',
  }
}

/** Presets whose key is optional (a local service such as Ollama) skip the "key required" check. */
export function presetKeyOptional(providerId: string): boolean {
  return Boolean(PROVIDER_PRESETS.find(preset => preset.provider_id === providerId.trim().toLowerCase())?.keyOptional)
}

export function normalizeEndpoint(url: string): string {
  return url.trim().replace(/\/+$/, '').toLowerCase()
}

export function hostnameOf(url: string): string {
  try { return new URL(url.trim()).hostname.toLowerCase() } catch { return '' }
}

export function validateProvider(draft: ProviderDraft, keyConfigured: boolean, keyOptional = false): Partial<Record<ProviderField, string>> {
  const errors: Partial<Record<ProviderField, string>> = {}
  const providerId = draft.provider_id.trim().toLowerCase()
  if (!providerId) errors.provider_id = '请填写服务商代号'
  else if (!/^[a-z][a-z0-9_-]{0,39}$/.test(providerId)) errors.provider_id = '需以小写字母开头，只能用小写字母、数字、- 和 _'
  if (!draft.provider_name.trim()) errors.provider_name = '请填写显示名称'
  else if (draft.provider_name.trim().length > 80) errors.provider_name = '显示名称最多 80 个字'
  const address = draft.base_url.trim()
  let url: URL | null = null
  try { url = new URL(address) } catch { url = null }
  if (!address) errors.base_url = '请填写接口地址'
  else if (!url || !['http:', 'https:'].includes(url.protocol) || !url.host) errors.base_url = '请填写完整网址，例如 https://api.deepseek.com/v1'
  else if (url.username || url.password) errors.base_url = '网址里不能带用户名或密码'
  else if (url.protocol === 'http:' && !['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)) errors.base_url = '远程服务必须使用 https'
  if (!draft.model.trim()) errors.model = '请填写模型名称'
  else if (draft.model.trim().length > 120) errors.model = '模型名称最多 120 个字符'
  if (!/^[A-Z][A-Z0-9_]{1,63}$/.test(draft.env_key.trim().toUpperCase())) errors.env_key = '只能用大写字母、数字和下划线，并以字母开头'
  const key = draft.api_key.trim()
  if (key && (key.length < 8 || key.length > 4096)) errors.api_key = '密钥长度应为 8–4096 个字符'
  else if (!key && !keyConfigured && !keyOptional) errors.api_key = '还没有配置密钥，请填写'
  return errors
}

// Name prefixes the server refuses for 密钥名称 (provider_config.py _RUNTIME_PREFIXES).
/** A saved row already holds a key under this key name, so the form needs no key typed again. */
export function hasStoredKey(config: ProviderConfig | null, envKey: string) {
  const name = envKey.trim().toUpperCase()
  return Boolean(name && config?.saved_providers?.some(row => row.api_key_configured && row.env_key.trim().toUpperCase() === name))
}

export const RESERVED_ENV_PREFIXES = ['LD_', 'PYTHON', 'CONVEYOR_', 'CODEX_', 'GIT_', 'NODE_', 'PI_', 'SSL_', 'REQUESTS_', 'CURL_', 'HTTP', 'NO_PROXY', 'PATH', 'HOME', 'SHELL', 'TELEGRAM_', 'LARK_']

/** 服务商代号 for a custom provider: from 显示名称, else from the 接口地址 host. Always [a-z][a-z0-9-]{0,39}. */
export function deriveProviderCode(name: string, address: string): string {
  const slug = (value: string) => value.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '')
  let code = slug(name)
  if (!code) {
    let host = ''
    try { host = new URL(address.trim()).hostname } catch {
      try { host = new URL(`https://${address.trim()}`).hostname } catch { host = '' }
    }
    code = slug(host.replace(/^www\./, ''))
  }
  if (!code) return 'custom'
  if (!/^[a-z]/.test(code)) code = `p-${code}`
  return code.slice(0, 40).replace(/-+$/, '')
}

/** 密钥名称 default: <CODE>_API_KEY, moved under PROVIDER_ when the plain name would hit a reserved prefix. */
export function deriveEnvKey(code: string): string {
  const name = `${code.toUpperCase().replace(/[^A-Z0-9]/g, '_')}_API_KEY`
  return RESERVED_ENV_PREFIXES.some(prefix => name.startsWith(prefix)) ? `PROVIDER_${name}` : name
}

/** A custom provider can be saved without opening 高级: fill only the two hidden fields that are still empty. */
export function withDerivedIdentity(draft: ProviderDraft): ProviderDraft {
  const providerId = draft.provider_id.trim() ? draft.provider_id : deriveProviderCode(draft.provider_name, draft.base_url)
  const envKey = draft.env_key.trim() ? draft.env_key : deriveEnvKey(providerId.trim().toLowerCase())
  return { ...draft, provider_id: providerId, env_key: envKey }
}

/** Server messages (English) → a Chinese sentence, attached to the field it is about. */
export function describeProviderError(message: string): { field?: ProviderField; text: string; detail?: string } {
  const rules: [RegExp, ProviderField, string][] = [
    [/^provider_id/i, 'provider_id', '需以小写字母开头，只能用小写字母、数字、- 和 _'],
    [/^provider_name/i, 'provider_name', '显示名称需要 1–80 个字'],
    [/^model must/i, 'model', '模型名称需要 1–120 个字符'],
    [/must use https/i, 'base_url', '远程服务必须使用 https'],
    [/^base_url/i, 'base_url', '请填写完整网址，且不能带用户名或密码'],
    [/^wire_api/i, 'wire_api', '请重新选择接口类型'],
    [/reasoning effort/i, 'reasoning_effort', '不支持这个推理强度'],
    [/environment key name/i, 'env_key', '只能用大写字母、数字和下划线，并以字母开头'],
    [/api_key is required/i, 'api_key', '需要填写 API 密钥：服务器上还没有这个密钥。'],
    [/^api_key must be/i, 'api_key', '密钥长度应为 8–4096 个字符，且不能换行'],
  ]
  const rule = rules.find(([pattern]) => pattern.test(message))
  return rule ? { field: rule[1], text: rule[2] } : describeFailure(message, '保存没有成功，请稍后再试。')
}

/** Owner-facing (Chinese only) reason a model-list fetch failed. The raw server text is shown only under 技术详情. */
export function describeModelsFailure(raw: string, code?: string): string {
  if (code === 'api_key_required') return '获取模型列表失败：请先填写 API 密钥。'
  const upstream = Number(raw.match(/(?:HTTP |returned )(\d{3})/)?.[1] ?? raw.match(/\b(401|403|404)\b/)?.[1]) || 0
  if (upstream === 501 || upstream === 405) return '这个服务商不支持自动获取模型列表，请直接在「模型」里填写模型名称。'
  if (upstream === 401 || upstream === 403) return `获取模型列表失败：API 密钥不对或没有权限（${upstream}）。请检查后再试。`
  if (upstream === 404) return '获取模型列表失败：接口地址不对（404）。请检查后再试。'
  if (/超时|网络|连接|timeout|network|refused|ECONN/i.test(raw)) return '获取模型列表失败：连不上服务商。请检查网络和接口地址后再试。'
  if (/服务地址|base url|接口地址/i.test(raw)) return '获取模型列表失败：接口地址还没填好或格式不对。请检查后再试。'
  return `获取模型列表失败：服务商没有正常返回${upstream ? `（${upstream}）` : ''}。请检查接口地址和 API 密钥后再试。`
}

/** Fields that live under the collapsed 高级 section of 模型设置. */
export const PROVIDER_ADVANCED_FIELDS: ProviderField[] = ['provider_id', 'env_key', 'reasoning_effort']
/** The two machine names (服务商代号 / 密钥名称) sit one level deeper, under 技术设置 (QA N26). */
export const PROVIDER_TECH_FIELDS: ProviderField[] = ['provider_id', 'env_key']

export type ProviderPreset = {
  id: string
  /** Short name on the chip. */
  label: string
  provider_id: string
  /** Name filled into 显示名称. */
  provider_name: string
  base_url: string
  wire_api: 'chat' | 'responses'
  env_key: string
  /** Recommended model ids; the first one is filled in when the preset is applied. */
  models: string[]
  /** Page where the owner gets a key; '' when there is none to link. */
  keyUrl: string
  /** Local services run without a key. */
  keyOptional?: boolean
}

// All presets use OpenAI-compatible endpoints. Responses is only for OpenAI itself.
export const PROVIDER_PRESETS: ProviderPreset[] = [
  { id: 'openai', label: 'OpenAI', provider_id: 'openai', provider_name: 'OpenAI', base_url: 'https://api.openai.com/v1', wire_api: 'responses', env_key: 'OPENAI_API_KEY', models: ['gpt-6.1-sol', 'gpt-5.5', 'gpt-5.4-mini'], keyUrl: 'https://platform.openai.com/api-keys' },
  { id: 'anthropic', label: 'Anthropic', provider_id: 'anthropic', provider_name: 'Anthropic (Claude)', base_url: 'https://api.anthropic.com/v1', wire_api: 'chat', env_key: 'ANTHROPIC_API_KEY', models: ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5'], keyUrl: 'https://console.anthropic.com/settings/keys' },
  { id: 'gemini', label: 'Gemini', provider_id: 'gemini', provider_name: 'Google Gemini', base_url: 'https://generativelanguage.googleapis.com/v1beta/openai', wire_api: 'chat', env_key: 'GEMINI_API_KEY', models: ['gemini-pro-latest', 'gemini-flash-latest', 'gemini-flash-lite-latest'], keyUrl: 'https://aistudio.google.com/apikey' },
  { id: 'deepseek', label: 'DeepSeek', provider_id: 'deepseek', provider_name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', wire_api: 'chat', env_key: 'DEEPSEEK_API_KEY', models: ['deepseek-v4-pro', 'deepseek-flash'], keyUrl: 'https://platform.deepseek.com/api_keys' },
  { id: 'moonshot', label: 'Moonshot', provider_id: 'moonshot', provider_name: 'Moonshot (Kimi)', base_url: 'https://api.moonshot.cn/v1', wire_api: 'chat', env_key: 'MOONSHOT_API_KEY', models: ['kimi-k3.1-pro', 'kimi-k3', 'kimi-k2.7-code'], keyUrl: 'https://platform.moonshot.cn/console/api-keys' },
  { id: 'qwen', label: '通义千问', provider_id: 'qwen', provider_name: '通义千问', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', wire_api: 'chat', env_key: 'DASHSCOPE_API_KEY', models: ['qwen3.8-max', 'qwen3.7-plus', 'qwen3.8-flash'], keyUrl: 'https://bailian.console.aliyun.com/' },
  { id: 'zhipu', label: '智谱 GLM', provider_id: 'zhipu', provider_name: '智谱 GLM', base_url: 'https://open.bigmodel.cn/api/paas/v4', wire_api: 'chat', env_key: 'ZHIPUAI_API_KEY', models: ['glm-5.3', 'glm-5.3-flash'], keyUrl: 'https://open.bigmodel.cn/usercenter/apikeys' },
  { id: 'stepfun', label: 'StepFun', provider_id: 'stepfun', provider_name: 'StepFun', base_url: 'https://api.stepfun.com/v1', wire_api: 'chat', env_key: 'STEPFUN_API_KEY', models: ['step-5-preview', 'step-3.7-flash'], keyUrl: 'https://platform.stepfun.com/interface-key' },
  { id: 'minimax', label: 'MiniMax', provider_id: 'minimax', provider_name: 'MiniMax', base_url: 'https://api.minimaxi.com/v1', wire_api: 'chat', env_key: 'MINIMAX_API_KEY', models: ['MiniMax-M3', 'MiniMax-M3.1-Flash'], keyUrl: 'https://platform.minimaxi.com/' },
  { id: 'xai', label: 'xAI (Grok)', provider_id: 'xai', provider_name: 'xAI (Grok)', base_url: 'https://api.x.ai/v1', wire_api: 'chat', env_key: 'XAI_API_KEY', models: ['grok-4.7', 'grok-4.6'], keyUrl: 'https://console.x.ai/' },
  { id: 'openrouter', label: 'OpenRouter', provider_id: 'openrouter', provider_name: 'OpenRouter', base_url: 'https://openrouter.ai/api/v1', wire_api: 'chat', env_key: 'OPENROUTER_API_KEY', models: [], keyUrl: 'https://openrouter.ai/keys' },
  { id: 'mistral', label: 'Mistral', provider_id: 'mistral', provider_name: 'Mistral', base_url: 'https://api.mistral.ai/v1', wire_api: 'chat', env_key: 'MISTRAL_API_KEY', models: ['mistral-large-latest', 'mistral-medium-latest', 'devstral-latest'], keyUrl: 'https://console.mistral.ai/api-keys' },
  { id: 'ollama', label: 'Ollama', provider_id: 'ollama', provider_name: 'Ollama（本机）', base_url: 'http://localhost:11434/v1', wire_api: 'chat', env_key: 'OLLAMA_API_KEY', models: [], keyUrl: '', keyOptional: true },
]
/** The first chips are always visible; the rest sit behind 更多服务商. */
export const PRIMARY_PROVIDER_PRESET_COUNT = 6
