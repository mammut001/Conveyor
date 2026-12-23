import { useCallback, useMemo } from 'react'
import type { Dispatch, SetStateAction } from 'react'
import { ROLE_META } from './labels'
import type {
  RoleOverrideEntry,
  RoleOverrides,
  SupervisorCapabilities,
  SupervisorRoleKey,
  WorktreeDraft,
} from './types'

export function useEffectiveRoles({
  capabilities,
  contextKey,
  currentDraft,
  setDraftsByContext,
}: {
  capabilities: SupervisorCapabilities | null
  contextKey: string
  currentDraft: WorktreeDraft
  setDraftsByContext: Dispatch<SetStateAction<Record<string, WorktreeDraft>>>
}) {
  // Effective roles for the current worktree (combining capability defaults + per-worktree overrides, NEVER silently falling back to a different provider)
  const effectiveRoles: RoleOverrides = useMemo(() => {
    const overrides = currentDraft.roleOverrides || {}
    const buildRole = (key: SupervisorRoleKey): RoleOverrideEntry => {
      const override = overrides[key]
      const capRole = capabilities?.roles?.[key]
      return {
        executor: override?.executor !== undefined ? override.executor : (capRole?.executor || ''),
        model: override?.model !== undefined ? override.model : (capRole?.model || ''),
      }
    }
    return {
      analyst: buildRole('analyst'),
      implementer: buildRole('implementer'),
      reviewer: buildRole('reviewer'),
    }
  }, [capabilities?.roles, currentDraft.roleOverrides])

  const handleRoleChange = useCallback((role: SupervisorRoleKey, patch: Partial<RoleOverrideEntry>) => {
    if (!contextKey) return
    setDraftsByContext(prev => {
      const cur = prev[contextKey] || { goal: '', acceptanceCriteria: '' }
      const prevRole = cur.roleOverrides?.[role] || effectiveRoles[role]
      return {
        ...prev,
        [contextKey]: {
          ...cur,
          roleOverrides: {
            ...(cur.roleOverrides || {}),
            [role]: { ...prevRole, ...patch },
          },
        },
      }
    })
  }, [contextKey, effectiveRoles])

  // Check if any selected role is marked unavailable
  const unavailableRoleReasons = useMemo(() => {
    if (!capabilities) return []
    const reasons: string[] = []
    for (const { key, label } of ROLE_META) {
      const chosen = effectiveRoles[key].executor
      const execInfo = (capabilities.executors || []).find(e => e.name === chosen)
      const capRole = capabilities.roles?.[key]
      const available = execInfo ? execInfo.available : (capRole?.executor === chosen ? capRole.available : true)
      const reason = execInfo?.reason || (capRole?.executor === chosen ? capRole.reason : undefined)
      if (!available) {
        reasons.push(`${label}（${chosen || '未指定'}）不可用${reason ? `：${reason}` : ''}`)
      }
    }
    return reasons
  }, [capabilities, effectiveRoles])

  return { effectiveRoles, handleRoleChange, unavailableRoleReasons }
}
