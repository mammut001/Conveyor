import { useCallback, useEffect, useRef, useState } from 'react'
import type { TranscriptMessage } from '../runtime'
import type { Job, ProviderConfig, Session, SystemStatus } from './consoleModel'

export function useOnboarding({
  api,
  providerConfig,
  system,
  workersData,
  setWorkersData,
  checkingExecutor: _checkingExecutor,
  setCheckingExecutor,
  checklistDismissed,
  setChecklistDismissed,
  chatMessageSent,
  anySessionHasMessages,
  sessions,
  jobs,
  transcript,
  extrasLoaded,
  initialLoaded,
}: {
  api: <T>(path: string, init?: RequestInit) => Promise<T>
  providerConfig: ProviderConfig | null
  system: SystemStatus | null
  workersData: any
  setWorkersData: (data: any) => void
  checkingExecutor: boolean
  setCheckingExecutor: (checking: boolean) => void
  checklistDismissed: boolean
  setChecklistDismissed: (dismissed: boolean) => void
  chatMessageSent: boolean
  anySessionHasMessages: boolean
  sessions: Session[]
  jobs: Job[]
  transcript: TranscriptMessage[]
  extrasLoaded: boolean
  initialLoaded: boolean
}) {
  // ② 算的是「服务器上任何一个能用的对话模型」：模型设置里存下来的，或者服务器用环境
  // 变量自己配好的（GET /api/config/provider 与 /api/system/status 都会说明这件事）。
  const modelConfigured = Boolean(
    (providerConfig && providerConfig.api_key_configured && providerConfig.model)
    || providerConfig?.chat_model_configured
    || system?.features?.chat_model_configured
  )
  const workersEnabled = Boolean(system?.features?.workers)
  const hasEligibleWorker = Boolean(
    workersData?.active ||
    (Array.isArray(workersData?.workers) && workersData.workers.some((w: any) =>
      w.enabled && w.installed && w.runnable && w.auth !== 'needs_login' && w.quota?.state !== 'cooling'
    ))
  )
  // The built-in Pi has no login of its own: it works as soon as 模型设置 has a provider, so
  // checklist step ① says that instead of 「并登录」 (QA N28).
  const builtinPiInstalled = Boolean(
    Array.isArray(workersData?.workers) && workersData.workers.some((w: any) =>
      w.id === 'pi' && w.installed && w.enabled !== false
    )
  )
  // The executor checklist step ① tests: prefer the built-in Pi, else the active worker, else
  // the first installed one. Its last 测试 decides whether ① is honestly done.
  const chosenWorker: any = (() => {
    const list = Array.isArray(workersData?.workers) ? workersData.workers.filter((w: any) => w.installed) : []
    return list.find((w: any) => w.id === 'pi')
      || list.find((w: any) => w.id === workersData?.active)
      || list[0]
      || null
  })()
  const chosenExecutorCheck: any = chosenWorker?.last_check ?? null
  const executorInstalled = Boolean(chosenWorker)
  const executorTestPassed = chosenExecutorCheck
    ? chosenExecutorCheck.kind === 'unsupported' || chosenExecutorCheck.ok === true
    : false
  // Step ③ ticks from data that survives a reload (any session with messages, or a
  // job) plus the message being sent right now, so it never depends on one poll.
  const hasSentFirstMessage = Boolean(
    chatMessageSent ||
    anySessionHasMessages ||
    (sessions && sessions.length > 0 && sessions.some(s => (s.message_count || 0) > 0 || (s.job_count || 0) > 0)) ||
    (jobs && jobs.length > 0) ||
    (transcript && transcript.length > 0)
  )
  const hasNoUsableWay = Boolean(extrasLoaded && initialLoaded && !modelConfigured && (!workersEnabled || !hasEligibleWorker))
  // ① is honest: the chosen executor must be installed AND actually work (or be untestable).
  // With the 执行者 feature off the owner cannot act, so ① never blocks (today's behaviour).
  const executorStepDone = !workersEnabled || (executorInstalled && executorTestPassed)
  const onboardingStepsOpen = Boolean(extrasLoaded && (hasNoUsableWay || !executorStepDone || !modelConfigured || !hasSentFirstMessage))

  // Checklist step ① inline 测试: really call the chosen executor once (up to ~45s) and adopt the
  // fresh workers payload so the badge / step ticks without a reload.
  async function runExecutorCheck() {
    const id = chosenWorker?.id || 'pi'
    setCheckingExecutor(true)
    try {
      const res = await api<any>(`/api/workers/${encodeURIComponent(id)}/check`, { method: 'POST', body: JSON.stringify({}) })
      if (res && Array.isArray(res.workers)) setWorkersData(res)
    } catch {
      // Leave the previous state; the owner can tap 测试 again.
    } finally {
      setCheckingExecutor(false)
    }
  }

  const ONBOARDING_DISMISSED_KEY = 'conveyor-onboarding-dismissed'
  const ONBOARDING_HEALTHY_KEY = 'conveyor-onboarding-healthy'

  useEffect(() => {
    if (!initialLoaded || !extrasLoaded) return
    if (hasNoUsableWay) {
      try {
        if (localStorage.getItem(ONBOARDING_HEALTHY_KEY) === 'true') {
          localStorage.removeItem(ONBOARDING_DISMISSED_KEY)
          localStorage.removeItem(ONBOARDING_HEALTHY_KEY)
          setChecklistDismissed(false)
        }
      } catch { /* ignore */ }
    } else {
      try {
        localStorage.setItem(ONBOARDING_HEALTHY_KEY, 'true')
      } catch { /* ignore */ }
    }
  }, [hasNoUsableWay, initialLoaded, extrasLoaded])

  const handleDismissChecklist = useCallback(() => {
    setChecklistDismissed(true)
    try {
      localStorage.setItem(ONBOARDING_DISMISSED_KEY, 'true')
    } catch { /* ignore */ }
  }, [])

  // N2: when the last step finishes on this page the card is shown once more, all three ticked
  // with 「都准备好了」, so the owner actually sees ③ tick. A reload (or 关闭) hides it for good.
  // Declared above every early return: hooks must run on every render of this component.
  const stepsOpenAtLoadRef = useRef<boolean | null>(null)
  const [checklistFinished, setChecklistFinished] = useState(false)
  useEffect(() => {
    // The extras (model config, workers) load after the essentials: wait for them, otherwise
    // "were the steps open?" would be answered from data that has not arrived yet.
    if (!initialLoaded || !extrasLoaded || checklistDismissed) return
    // Whether the steps were still open when this page opened: only then is there a
    // completed state worth showing once. A page that opens already finished shows nothing.
    if (stepsOpenAtLoadRef.current === null) stepsOpenAtLoadRef.current = onboardingStepsOpen
    if (!stepsOpenAtLoadRef.current) return
    if (!onboardingStepsOpen) setChecklistFinished(true)
  }, [checklistDismissed, initialLoaded, extrasLoaded, onboardingStepsOpen])

  return {
    modelConfigured,
    workersEnabled,
    builtinPiInstalled,
    chosenExecutorCheck,
    executorInstalled,
    hasSentFirstMessage,
    onboardingStepsOpen,
    runExecutorCheck,
    handleDismissChecklist,
    stepsOpenAtLoadRef,
    checklistFinished,
  }
}
