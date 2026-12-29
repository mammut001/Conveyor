import { useCallback, useState } from 'react'
import type { Dispatch, RefObject, SetStateAction } from 'react'
import { reconcileSelection } from './landing'
import { saveContext } from './storage'
import type { SupervisorRepo, SupervisorWorktree } from './types'

export function useRepositoryActions({
  apiCall,
  repositories,
  setRepositories,
  selectedRepoId,
  setSelectedRepoId,
  setSelectedWorktreeId,
  selectWorktreeContext,
  contextGenRef,
  contextAbortRef,
  goalInputRef,
  refreshRepositories,
}: {
  apiCall: <T>(path: string, init?: RequestInit) => Promise<T>
  repositories: SupervisorRepo[]
  setRepositories: Dispatch<SetStateAction<SupervisorRepo[]>>
  selectedRepoId: string
  setSelectedRepoId: Dispatch<SetStateAction<string>>
  setSelectedWorktreeId: Dispatch<SetStateAction<string>>
  selectWorktreeContext: (repoId: string, worktreeId: string) => void
  contextGenRef: RefObject<number>
  contextAbortRef: RefObject<AbortController | null>
  goalInputRef: RefObject<HTMLTextAreaElement | null>
  refreshRepositories: () => Promise<void>
}) {
  // Repository registration & worktree creation states
  const [registerBusy, setRegisterBusy] = useState(false)
  const [registerError, setRegisterError] = useState('')
  const [createWorktreeBusyRepoId, setCreateWorktreeBusyRepoId] = useState('')
  const [createWorktreeError, setCreateWorktreeError] = useState('')
  const [createProjectBusy, setCreateProjectBusy] = useState(false)
  const [createProjectError, setCreateProjectError] = useState('')
  // 文件夹丢了的工作目录：「恢复工作目录」的进行中 / 失败（按工作目录 id 记，哪个卡片说哪句）。
  const [restoreBusyWorktreeId, setRestoreBusyWorktreeId] = useState('')
  const [restoreWorktreeError, setRestoreWorktreeError] = useState<{ worktreeId: string; message: string } | null>(null)
  const [archiveBusyRepoId, setArchiveBusyRepoId] = useState('')
  const [archiveError, setArchiveError] = useState<{ repoId: string; message: string } | null>(null)
  const [unarchiveBusyRepoId, setUnarchiveBusyRepoId] = useState('')
  const [unarchiveError, setUnarchiveError] = useState('')

  const handleRegisterRepo = useCallback(async (path: string, name?: string): Promise<boolean> => {
    setRegisterBusy(true)
    setRegisterError('')
    try {
      const created = await apiCall<SupervisorRepo>('/api/supervisor/repositories', {
        method: 'POST',
        body: JSON.stringify({ path, ...(name ? { name } : {}) }),
      })
      setRepositories(prev => {
        const exists = prev.some(r => r.id === created.id)
        return exists ? prev.map(r => (r.id === created.id ? created : r)) : [...prev, created]
      })
      const firstWt = (created.worktrees || []).find(w => w.managed && !w.is_main) || created.worktrees?.[0]
      selectWorktreeContext(created.id, firstWt?.id || '')
      void refreshRepositories()
      return true
    } catch (err) {
      setRegisterError(err instanceof Error ? err.message : '注册仓库失败')
      return false
    } finally {
      setRegisterBusy(false)
    }
  }, [apiCall, refreshRepositories, selectWorktreeContext])

  const handleCreateProject = useCallback(async (name: string): Promise<boolean> => {
    setCreateProjectBusy(true)
    setCreateProjectError('')
    try {
      const created = await apiCall<{ repository: SupervisorRepo; worktree: SupervisorWorktree }>(
        '/api/supervisor/projects',
        {
          method: 'POST',
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({ name }),
        },
      )
      const repo = created.repository
      const wt = created.worktree
      setRepositories(prev => {
        const exists = prev.some(r => r.id === repo.id)
        const merged = exists ? prev.map(r => (r.id === repo.id ? repo : r)) : [...prev, repo]
        if (!wt) return merged
        return merged.map(item => {
          if (item.id !== repo.id) return item
          const wts = item.worktrees || []
          if (wts.some(row => row.id === wt.id)) return item
          return { ...item, worktrees: [...wts, wt] }
        })
      })
      if (wt && wt.managed && !wt.is_main) {
        selectWorktreeContext(repo.id, wt.id)
        window.setTimeout(() => goalInputRef.current?.focus(), 50)
      }
      void refreshRepositories()
      return true
    } catch (err) {
      setCreateProjectError(err instanceof Error ? err.message : '新建项目失败')
      return false
    } finally {
      setCreateProjectBusy(false)
    }
  }, [apiCall, refreshRepositories, selectWorktreeContext])

  const handleCreateWorktree = useCallback(async (repoId: string, branch?: string, baseRef?: string): Promise<boolean> => {
    setCreateWorktreeBusyRepoId(repoId)
    setCreateWorktreeError('')
    try {
      const createdWt = await apiCall<SupervisorWorktree>(
        `/api/supervisor/repositories/${encodeURIComponent(repoId)}/worktrees`,
        {
          method: 'POST',
          body: JSON.stringify({
            ...(branch ? { branch } : {}),
            ...(baseRef ? { base_ref: baseRef } : {}),
          }),
        },
      )
      setRepositories(prev =>
        prev.map(repo => {
          if (repo.id !== repoId) return repo
          const wts = repo.worktrees || []
          const exists = wts.some(w => w.id === createdWt.id)
          return {
            ...repo,
            worktrees: exists ? wts.map(w => (w.id === createdWt.id ? createdWt : w)) : [...wts, createdWt],
          }
        }),
      )
      selectWorktreeContext(repoId, createdWt.id)
      void refreshRepositories()
      return true
    } catch (err) {
      setCreateWorktreeError(err instanceof Error ? err.message : '新建工作目录失败')
      return false
    } finally {
      setCreateWorktreeBusyRepoId('')
    }
  }, [apiCall, refreshRepositories, selectWorktreeContext])

  // 文件夹丢了：POST .../restore 让服务器在原来的路径上把它建回来（分支和提交都没动），
  // 成功后选中它——老板点这一下就是要回到这个工作目录继续干活。
  const handleRestoreWorktree = useCallback(async (worktreeId: string) => {
    if (!worktreeId || restoreBusyWorktreeId) return
    setRestoreBusyWorktreeId(worktreeId)
    setRestoreWorktreeError(null)
    try {
      const restored = await apiCall<SupervisorWorktree>(
        `/api/supervisor/worktrees/${encodeURIComponent(worktreeId)}/restore`,
        {
          method: 'POST',
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({}),
        },
      )
      setRepositories(prev =>
        prev.map(repo => {
          const wts = repo.worktrees || []
          if (!wts.some(w => w.id === restored.id)) return repo
          return { ...repo, worktrees: wts.map(w => (w.id === restored.id ? restored : w)) }
        }),
      )
      const ownerRepo = repositories.find(r => (r.worktrees || []).some(w => w.id === restored.id))
      if (ownerRepo) selectWorktreeContext(ownerRepo.id, restored.id)
    } catch (err) {
      setRestoreWorktreeError({
        worktreeId,
        message: err instanceof Error ? err.message : '恢复工作目录失败，请稍后再试',
      })
    } finally {
      setRestoreBusyWorktreeId('')
    }
  }, [apiCall, repositories, restoreBusyWorktreeId, selectWorktreeContext])

  const handleArchiveRepo = useCallback(async (repoId: string): Promise<boolean> => {
    if (!repoId || archiveBusyRepoId) return false
    setArchiveBusyRepoId(repoId)
    setArchiveError(null)
    try {
      const updated = await apiCall<SupervisorRepo>(
        `/api/supervisor/repositories/${encodeURIComponent(repoId)}/archive`,
        {
          method: 'POST',
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({}),
        },
      )
      setRepositories(prev => {
        const exists = prev.some(r => r.id === updated.id)
        return exists ? prev.map(r => (r.id === updated.id ? updated : r)) : [...prev, updated]
      })
      if (selectedRepoId === repoId) {
        const nextActive = repositories.filter(r => !r.archived_at && r.id !== repoId)
        const next = reconcileSelection(nextActive, '', '')
        if (next.repoId && next.worktreeId) {
          selectWorktreeContext(next.repoId, next.worktreeId)
        } else {
          contextGenRef.current += 1
          contextAbortRef.current?.abort()
          setSelectedRepoId(next.repoId)
          setSelectedWorktreeId(next.worktreeId)
          saveContext(next.repoId, next.worktreeId)
        }
      }
      void refreshRepositories()
      return true
    } catch (err) {
      setArchiveError({
        repoId,
        message: err instanceof Error ? err.message : '归档项目失败，请稍后再试',
      })
      return false
    } finally {
      setArchiveBusyRepoId('')
    }
  }, [apiCall, archiveBusyRepoId, refreshRepositories, repositories, selectWorktreeContext, selectedRepoId])

  const handleUnarchiveRepo = useCallback(async (repoId: string) => {
    if (!repoId || unarchiveBusyRepoId) return
    setUnarchiveBusyRepoId(repoId)
    setUnarchiveError('')
    try {
      const updated = await apiCall<SupervisorRepo>(
        `/api/supervisor/repositories/${encodeURIComponent(repoId)}/unarchive`,
        {
          method: 'POST',
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({}),
        },
      )
      setRepositories(prev => {
        const exists = prev.some(r => r.id === updated.id)
        return exists ? prev.map(r => (r.id === updated.id ? updated : r)) : [...prev, updated]
      })
      if (!selectedRepoId) {
        const wts = updated.worktrees || []
        const preferred = wts.find(w => w.managed && !w.is_main && !w.locked)
          || wts.find(w => w.managed && !w.is_main)
          || wts[0]
        if (preferred) {
          selectWorktreeContext(updated.id, preferred.id)
        }
      }
      void refreshRepositories()
    } catch (err) {
      setUnarchiveError(err instanceof Error ? err.message : '恢复项目失败，请稍后再试')
    } finally {
      setUnarchiveBusyRepoId('')
    }
  }, [apiCall, refreshRepositories, selectWorktreeContext, selectedRepoId, unarchiveBusyRepoId])

  return {
    registerBusy,
    registerError,
    createWorktreeBusyRepoId,
    createWorktreeError,
    createProjectBusy,
    createProjectError,
    restoreBusyWorktreeId,
    restoreWorktreeError,
    archiveBusyRepoId,
    archiveError,
    setArchiveError,
    unarchiveBusyRepoId,
    unarchiveError,
    handleRegisterRepo,
    handleCreateProject,
    handleCreateWorktree,
    handleRestoreWorktree,
    handleArchiveRepo,
    handleUnarchiveRepo,
  }
}
