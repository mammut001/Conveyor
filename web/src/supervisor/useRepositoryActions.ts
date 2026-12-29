import { useCallback, useState } from 'react'
import type { Dispatch, RefObject, SetStateAction } from 'react'
import type { ApiCall } from '../http/request'
import { reconcileSelection } from './landing'
import { saveContext } from './storage'
import type { SupervisorRepo, SupervisorWorktree } from './types'

/** The list with this entry in it: in place of the old one, or at the end. */
const withEntry = <T extends { id: string }>(list: T[], entry: T): T[] => (
  list.some(item => item.id === entry.id) ? list.map(item => (item.id === entry.id ? entry : item)) : [...list, entry]
)

// Every action below can be answered with null: it was done, but the reply was cut off. The list
// that is read again afterwards then shows the result. It has to be a new read (fresh), because one
// that is already under way may have been asked before the change.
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
  apiCall: ApiCall
  repositories: SupervisorRepo[]
  setRepositories: Dispatch<SetStateAction<SupervisorRepo[]>>
  selectedRepoId: string
  setSelectedRepoId: Dispatch<SetStateAction<string>>
  setSelectedWorktreeId: Dispatch<SetStateAction<string>>
  selectWorktreeContext: (repoId: string, worktreeId: string) => void
  contextGenRef: RefObject<number>
  contextAbortRef: RefObject<AbortController | null>
  goalInputRef: RefObject<HTMLTextAreaElement | null>
  refreshRepositories: (options?: { fresh?: boolean }) => Promise<void>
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
        json: { path, ...(name ? { name } : {}) },
      })
      if (created) {
        setRepositories(prev => withEntry(prev, created))
        const firstWt = (created.worktrees || []).find(w => w.managed && !w.is_main) || created.worktrees?.[0]
        selectWorktreeContext(created.id, firstWt?.id || '')
      }
      void refreshRepositories({ fresh: !created })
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
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          json: { name },
        },
      )
      if (created) {
        const { repository: repo, worktree: wt } = created
        const wts = repo.worktrees || []
        const listed = !wt || wts.some(row => row.id === wt.id) ? repo : { ...repo, worktrees: [...wts, wt] }
        setRepositories(prev => withEntry(prev, listed))
        if (wt && wt.managed && !wt.is_main) {
          selectWorktreeContext(repo.id, wt.id)
          window.setTimeout(() => goalInputRef.current?.focus(), 50)
        }
      }
      void refreshRepositories({ fresh: !created })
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
          json: {
            ...(branch ? { branch } : {}),
            ...(baseRef ? { base_ref: baseRef } : {}),
          },
        },
      )
      if (createdWt) {
        setRepositories(prev => prev.map(repo => (
          repo.id === repoId ? { ...repo, worktrees: withEntry(repo.worktrees || [], createdWt) } : repo
        )))
        selectWorktreeContext(repoId, createdWt.id)
      }
      void refreshRepositories({ fresh: !createdWt })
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
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          json: {},
        },
      )
      const holds = (repo: SupervisorRepo) => (repo.worktrees || []).some(w => w.id === worktreeId)
      if (restored) {
        setRepositories(prev => prev.map(repo => (
          holds(repo) ? { ...repo, worktrees: withEntry(repo.worktrees, restored) } : repo
        )))
      } else await refreshRepositories({ fresh: true })
      const ownerRepo = repositories.find(holds)
      if (ownerRepo) selectWorktreeContext(ownerRepo.id, worktreeId)
    } catch (err) {
      setRestoreWorktreeError({
        worktreeId,
        message: err instanceof Error ? err.message : '恢复工作目录失败，请稍后再试',
      })
    } finally {
      setRestoreBusyWorktreeId('')
    }
  }, [apiCall, refreshRepositories, repositories, restoreBusyWorktreeId, selectWorktreeContext])

  const handleArchiveRepo = useCallback(async (repoId: string): Promise<boolean> => {
    if (!repoId || archiveBusyRepoId) return false
    setArchiveBusyRepoId(repoId)
    setArchiveError(null)
    try {
      const updated = await apiCall<SupervisorRepo>(
        `/api/supervisor/repositories/${encodeURIComponent(repoId)}/archive`,
        {
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          json: {},
        },
      )
      if (updated) setRepositories(prev => withEntry(prev, updated))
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
      void refreshRepositories({ fresh: !updated })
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
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          json: {},
        },
      )
      if (updated) setRepositories(prev => withEntry(prev, updated))
      if (updated && !selectedRepoId) {
        const wts = updated.worktrees || []
        const preferred = wts.find(w => w.managed && !w.is_main && !w.locked)
          || wts.find(w => w.managed && !w.is_main)
          || wts[0]
        if (preferred) {
          selectWorktreeContext(updated.id, preferred.id)
        }
      }
      void refreshRepositories({ fresh: !updated })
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
