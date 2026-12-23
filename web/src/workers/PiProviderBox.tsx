import { CHAT_BRIDGE_PROVIDER, formatBridgeProviderLabel } from './format'
import type { Worker } from './types'

/** The built-in Pi has no login of its own: it uses the provider saved in 模型设置. */
function openModelSettings() {
  window.dispatchEvent(new Event('conveyor:open-model-settings'))
}

export function PiProviderBox({ worker }: { worker: Worker }) {
  if (worker.id !== 'pi') return null
  const provider = worker.provider
  const configured = Boolean(provider?.configured)
  let detail = ''
  if (provider?.provider_name) {
    if (provider.provider_name === CHAT_BRIDGE_PROVIDER) {
      detail = formatBridgeProviderLabel(provider.model)
    } else if (
      provider.provider_name.startsWith('和对话')
      || (provider.model && provider.provider_name.includes(`（${provider.model}）`))
    ) {
      detail = provider.provider_name
    } else {
      detail = `${provider.provider_name}${provider.model ? ` / ${provider.model}` : ''}`
    }
  }
  return (
    <div className="worker-login-box" data-testid="pi-provider-box">
      {configured ? (
        <p className="guard-sub">
          内置 · 使用「模型设置」里的服务商：{detail || '已通过服务器环境变量配置'}
        </p>
      ) : (
        <>
          <p className="guard-sub">内置 · 使用「模型设置」里的服务商：未配置。{worker.auth_hint || '先在「设置 → 模型设置」里填服务商'}</p>
          <button type="button" className="guard-btn guard-btn-small" onClick={openModelSettings}>去模型设置</button>
        </>
      )}
    </div>
  )
}
