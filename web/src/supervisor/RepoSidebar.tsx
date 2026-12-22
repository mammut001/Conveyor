import { FormEvent, useCallback, useMemo, useState } from 'react'
import { MISSING_WORKTREE_NOTE, isMissingWorktree, shortSha, worktreeBadgeInfo } from './format'
import type { SupervisorRepo } from './types'

export function SupervisorRepoSidebar({
  repositories,
  selectedRepoId,
  selectedWorktreeId,
  expandedRepos,
  searchQuery,
  onSearchChange,
  onToggleRepo,
  onSelectWorktree,
  onRegisterRepo,
  onCreateProject,
  onCreateWorktree,
  onRestoreWorktree,
  onArchiveRepo,
  onUnarchiveRepo,
  archiveBusyRepoId,
  archiveError,
  onClearArchiveError,
  unarchiveBusyRepoId,
  unarchiveError,
  restoreBusyWorktreeId,
  restoreWorktreeError,
  registerBusy,
  registerError,
  createProjectBusy,
  createProjectError,
  createWorktreeBusyRepoId,
  createWorktreeError,
  openCreateForRepoId,
  onOpenCreateWorktree,
  mobileCloseButton,
}: {
  repositories: SupervisorRepo[]
  selectedRepoId: string
  selectedWorktreeId: string
  expandedRepos: Record<string, boolean>
  searchQuery: string
  onSearchChange: (q: string) => void
  onToggleRepo: (repoId: string) => void
  onSelectWorktree: (repoId: string, worktreeId: string) => void
  onRegisterRepo: (path: string, name?: string) => Promise<boolean>
  onCreateProject: (name: string) => Promise<boolean>
  onCreateWorktree: (repoId: string, branch?: string, baseRef?: string) => Promise<boolean>
  /** 文件夹丢了的工作目录：「恢复工作目录」。 */
  onRestoreWorktree: (worktreeId: string) => void | Promise<unknown>
  onArchiveRepo: (repoId: string) => Promise<boolean>
  onUnarchiveRepo: (repoId: string) => void | Promise<unknown>
  archiveBusyRepoId: string
  archiveError: { repoId: string; message: string } | null
  onClearArchiveError: () => void
  unarchiveBusyRepoId: string
  unarchiveError: string
  restoreBusyWorktreeId: string
  restoreWorktreeError: { worktreeId: string; message: string } | null
  registerBusy: boolean
  registerError: string
  createProjectBusy: boolean
  createProjectError: string
  createWorktreeBusyRepoId: string
  createWorktreeError: string
  openCreateForRepoId: string
  onOpenCreateWorktree: (repoId: string) => void
  mobileCloseButton?: React.ReactNode
}) {
  const [registerOpen, setRegisterOpen] = useState(false)
  const [createOpen, setCreateOpen] = useState(false)
  const [projectName, setProjectName] = useState('')
  const [repoPath, setRepoPath] = useState('')
  const [repoName, setRepoName] = useState('')
  const [newBranch, setNewBranch] = useState('')
  const [newBaseRef, setNewBaseRef] = useState('')
  const [confirmArchiveRepoId, setConfirmArchiveRepoId] = useState('')

  const activeRepositories = useMemo(
    () => repositories.filter(repo => !repo.archived_at),
    [repositories],
  )
  const archivedRepositories = useMemo(
    () => repositories.filter(repo => Boolean(repo.archived_at)),
    [repositories],
  )

  const matchesSearch = useCallback((repo: SupervisorRepo, q: string) => (
    repo.name.toLowerCase().includes(q)
    || repo.path.toLowerCase().includes(q)
    || (repo.worktrees || []).some(wt => wt.branch.toLowerCase().includes(q) || wt.path.toLowerCase().includes(q))
  ), [])

  const filteredRepos = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    if (!q) return activeRepositories
    return activeRepositories.filter(repo => matchesSearch(repo, q))
  }, [activeRepositories, matchesSearch, searchQuery])

  const filteredArchivedRepos = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    if (!q) return archivedRepositories
    return archivedRepositories.filter(repo => matchesSearch(repo, q))
  }, [archivedRepositories, matchesSearch, searchQuery])

  const submitCreateProject = async (event: FormEvent) => {
    event.preventDefault()
    const name = projectName.trim()
    if (!name || createProjectBusy) return
    const ok = await onCreateProject(name)
    if (ok) {
      setProjectName('')
      setCreateOpen(false)
    }
  }

  const submitRegister = async (event: FormEvent) => {
    event.preventDefault()
    if (!repoPath.trim() || registerBusy) return
    const ok = await onRegisterRepo(repoPath.trim(), repoName.trim() || undefined)
    if (ok) {
      setRepoPath('')
      setRepoName('')
      setRegisterOpen(false)
    }
  }

  const submitCreateWorktree = async (event: FormEvent, repoId: string) => {
    event.preventDefault()
    if (createWorktreeBusyRepoId) return
    const ok = await onCreateWorktree(repoId, newBranch.trim() || undefined, newBaseRef.trim() || undefined)
    if (ok) {
      setNewBranch('')
      setNewBaseRef('')
      onOpenCreateWorktree('')
    }
  }

  return (
    <div className="sup-sidebar-inner">
      <div className="sup-sidebar-header">
        <h2>仓库</h2>
        <div className="sup-sidebar-header-actions">
          <button
            type="button"
            className="agent-new-btn sup-register-toggle"
            aria-expanded={createOpen}
            aria-label="新建项目"
            onClick={() => {
              setCreateOpen(prev => !prev)
              setRegisterOpen(false)
            }}
          >
            <span aria-hidden="true">+</span> 新建项目
          </button>
          <button
            type="button"
            className="agent-new-btn sup-register-toggle"
            aria-expanded={registerOpen}
            aria-label="注册仓库"
            onClick={() => {
              setRegisterOpen(prev => !prev)
              setCreateOpen(false)
            }}
          >
            <span aria-hidden="true">+</span> 注册仓库
          </button>
          {mobileCloseButton}
        </div>
      </div>

      <div className="sup-search-box">
        <input
          type="search"
          aria-label="搜索仓库"
          placeholder="搜索仓库或分支…"
          value={searchQuery}
          onChange={e => onSearchChange(e.target.value)}
        />
      </div>

      {createOpen && (
        <form className="sup-inline-form" aria-label="新建项目表单" onSubmit={e => void submitCreateProject(e)}>
          <p className="sup-form-help">
            只需要一个名称。Conveyor 会在服务器托管的位置新建一个空的 Git 仓库，并准备一份可写的独立工作目录。不用填写服务器上的文件夹路径。
          </p>
          <div className="sup-form-field">
            <label htmlFor="sup-project-name-input">项目名称</label>
            <input
              id="sup-project-name-input"
              type="text"
              required
              maxLength={64}
              placeholder="运维门户"
              value={projectName}
              onChange={e => setProjectName(e.target.value)}
              disabled={createProjectBusy}
            />
          </div>
          {createProjectError && (
            <p className="sup-inline-error" role="alert">{createProjectError}</p>
          )}
          <div className="sup-form-actions">
            <button type="button" className="shell-button" onClick={() => setCreateOpen(false)} disabled={createProjectBusy}>
              取消
            </button>
            <button type="submit" className="shell-button primary" disabled={!projectName.trim() || createProjectBusy}>
              {createProjectBusy ? '正在创建…' : '创建项目'}
            </button>
          </div>
        </form>
      )}

      {registerOpen && (
        <form className="sup-inline-form" aria-label="注册仓库表单" onSubmit={e => void submitRegister(e)}>
          <div className="sup-form-field">
            <label htmlFor="sup-repo-path-input">仓库路径</label>
            <input
              id="sup-repo-path-input"
              type="text"
              required
              placeholder="/path/to/git/repo"
              value={repoPath}
              onChange={e => setRepoPath(e.target.value)}
              disabled={registerBusy}
            />
          </div>
          <div className="sup-form-field">
            <label htmlFor="sup-repo-name-input">显示名称（可选）</label>
            <input
              id="sup-repo-name-input"
              type="text"
              placeholder="例如：Conveyor"
              value={repoName}
              onChange={e => setRepoName(e.target.value)}
              disabled={registerBusy}
            />
          </div>
          {registerError && (
            <p className="sup-inline-error" role="alert">{registerError}</p>
          )}
          <div className="sup-form-actions">
            <button type="button" className="shell-button" onClick={() => setRegisterOpen(false)} disabled={registerBusy}>
              取消
            </button>
            <button type="submit" className="shell-button primary" disabled={!repoPath.trim() || registerBusy}>
              {registerBusy ? '正在添加…' : '确认添加'}
            </button>
          </div>
        </form>
      )}

      <div className="sup-repo-tree" role="tree" aria-label="仓库与工作目录列表">
        {filteredRepos.map(repo => {
          const isExpanded = expandedRepos[repo.id] ?? (repo.id === selectedRepoId || activeRepositories.length <= 3)
          const isCreatingHere = openCreateForRepoId === repo.id
          const isConfirmingArchive = confirmArchiveRepoId === repo.id
          return (
            <div key={repo.id} className={`sup-repo-node ${repo.id === selectedRepoId ? 'is-selected-repo' : ''}`} role="treeitem" aria-expanded={isExpanded}>
              <div className="sup-repo-row">
                <button
                  type="button"
                  className="sup-repo-toggle"
                  aria-expanded={isExpanded}
                  onClick={() => onToggleRepo(repo.id)}
                >
                  <span className="sup-tree-chevron" aria-hidden="true">{isExpanded ? '▾' : '▸'}</span>
                  <span className="sup-repo-info">
                    <strong>{repo.name}</strong>
                    <small title={repo.path}>{repo.path}</small>
                  </span>
                  <span className="sup-worktree-count">{(repo.worktrees || []).length}</span>
                </button>
                <button
                  type="button"
                  className="sup-repo-archive-btn"
                  title={`归档 ${repo.name}`}
                  disabled={archiveBusyRepoId === repo.id}
                  onClick={() => {
                    setConfirmArchiveRepoId(prev => (prev === repo.id ? '' : repo.id))
                    onClearArchiveError()
                  }}
                >
                  归档
                </button>
              </div>

              {isConfirmingArchive && (
                <div className="sup-repo-archive-confirm" role="region" aria-label={`确认归档 ${repo.name}`}>
                  <p>归档后这个项目会从列表里隐藏，代码、分支和目标记录都不会删除，随时可以恢复。</p>
                  {archiveError && archiveError.repoId === repo.id && (
                    <p className="sup-inline-error" role="alert">{archiveError.message}</p>
                  )}
                  <div className="sup-form-actions">
                    <button
                      type="button"
                      className="shell-button"
                      disabled={archiveBusyRepoId === repo.id}
                      onClick={() => {
                        setConfirmArchiveRepoId('')
                        onClearArchiveError()
                      }}
                    >
                      取消
                    </button>
                    <button
                      type="button"
                      className="shell-button primary"
                      disabled={archiveBusyRepoId === repo.id}
                      onClick={() => {
                        void onArchiveRepo(repo.id).then(ok => {
                          if (ok) setConfirmArchiveRepoId('')
                        })
                      }}
                    >
                      {archiveBusyRepoId === repo.id ? '正在归档…' : '确认归档'}
                    </button>
                  </div>
                </div>
              )}

              {isExpanded && (
                <div className="sup-worktree-list" role="group" aria-label={`${repo.name} 的工作目录`}>
                  {(repo.worktrees || []).map(wt => {
                    const active = repo.id === selectedRepoId && wt.id === selectedWorktreeId
                    const badge = worktreeBadgeInfo(wt)
                    const missing = isMissingWorktree(wt)
                    if (missing) {
                      // 文件夹丢了：选中和「恢复工作目录」必须是两个按钮，不能套在一起。
                      return (
                        <div
                          key={wt.id}
                          className={`sup-worktree-item sup-worktree-item--missing ${active ? 'active' : ''}`}
                          aria-current={active ? 'true' : undefined}
                        >
                          <button
                            type="button"
                            className="sup-worktree-item-main"
                            onClick={() => onSelectWorktree(repo.id, wt.id)}
                          >
                            <div className="sup-worktree-item-top">
                              <span className="sup-worktree-branch" title={wt.branch || wt.path}>
                                <span className="sup-branch-glyph" aria-hidden="true">⑂</span>
                                <strong>{wt.branch || 'detached'}</strong>
                              </span>
                              <span className={`sup-wt-badge sup-wt-badge--${badge.tone}`}>{badge.label}</span>
                            </div>
                            <div className="sup-worktree-item-meta">
                              {wt.head && <code>{shortSha(wt.head)}</code>}
                            </div>
                            <p className="sup-worktree-item-note">
                              {MISSING_WORKTREE_NOTE} <strong>{wt.branch || 'detached'}</strong> 上
                            </p>
                          </button>
                          {restoreWorktreeError && restoreWorktreeError.worktreeId === wt.id && (
                            <p className="sup-inline-error" role="alert">{restoreWorktreeError.message}</p>
                          )}
                          <button
                            type="button"
                            className="shell-button sup-worktree-restore"
                            disabled={restoreBusyWorktreeId === wt.id}
                            onClick={() => onRestoreWorktree(wt.id)}
                          >
                            {restoreBusyWorktreeId === wt.id ? '正在恢复…' : '恢复工作目录'}
                          </button>
                        </div>
                      )
                    }
                    return (
                      <button
                        key={wt.id}
                        type="button"
                        className={`sup-worktree-item ${active ? 'active' : ''}`}
                        aria-current={active ? 'true' : undefined}
                        onClick={() => onSelectWorktree(repo.id, wt.id)}
                      >
                        <div className="sup-worktree-item-top">
                          <span className="sup-worktree-branch" title={wt.branch || wt.path}>
                            <span className="sup-branch-glyph" aria-hidden="true">⑂</span>
                            <strong>{wt.branch || 'detached'}</strong>
                          </span>
                          <span className={`sup-wt-badge sup-wt-badge--${badge.tone}`}>{badge.label}</span>
                        </div>
                        <div className="sup-worktree-item-meta">
                          {wt.head && <code>{shortSha(wt.head)}</code>}
                          <span title={wt.path}>{wt.path}</span>
                        </div>
                      </button>
                    )
                  })}

                  {isCreatingHere ? (
                    <form
                      className="sup-inline-form sup-worktree-create-form"
                      aria-label={`为 ${repo.name} 新建工作目录`}
                      onSubmit={e => void submitCreateWorktree(e, repo.id)}
                    >
                      <div className="sup-form-field">
                        <label htmlFor={`sup-wt-branch-${repo.id}`}>分支名称（可选）</label>
                        <input
                          id={`sup-wt-branch-${repo.id}`}
                          type="text"
                          placeholder="例如：feat/supervisor-ui"
                          value={newBranch}
                          onChange={e => setNewBranch(e.target.value)}
                          disabled={Boolean(createWorktreeBusyRepoId)}
                        />
                      </div>
                      <div className="sup-form-field">
                        <label htmlFor={`sup-wt-base-${repo.id}`}>基准分支或提交（可选）</label>
                        <input
                          id={`sup-wt-base-${repo.id}`}
                          type="text"
                          placeholder="默认：main / HEAD"
                          value={newBaseRef}
                          onChange={e => setNewBaseRef(e.target.value)}
                          disabled={Boolean(createWorktreeBusyRepoId)}
                        />
                      </div>
                      {createWorktreeError && (
                        <p className="sup-inline-error" role="alert">{createWorktreeError}</p>
                      )}
                      <div className="sup-form-actions">
                        <button
                          type="button"
                          className="shell-button"
                          onClick={() => onOpenCreateWorktree('')}
                          disabled={Boolean(createWorktreeBusyRepoId)}
                        >
                          取消
                        </button>
                        <button
                          type="submit"
                          className="shell-button primary"
                          disabled={Boolean(createWorktreeBusyRepoId)}
                        >
                          {createWorktreeBusyRepoId === repo.id ? '创建中…' : '创建工作目录'}
                        </button>
                      </div>
                    </form>
                  ) : (
                    <button
                      type="button"
                      className="sup-create-wt-btn"
                      onClick={() => {
                        setNewBranch('')
                        setNewBaseRef('')
                        onOpenCreateWorktree(repo.id)
                      }}
                    >
                      + 新建工作目录
                    </button>
                  )}
                </div>
              )}
            </div>
          )
        })}

        {!filteredRepos.length && (
          <div className="sup-empty-tree">
            {activeRepositories.length === 0
              ? archivedRepositories.length > 0
                ? '当前没有显示中的项目。可以在下方「已归档」里恢复，或点上面的「新建项目」。'
                : '还没有项目。点上面的「新建项目」创建一个空仓库，或点「注册仓库」登记已有的 Git 路径。'
              : '没有匹配的仓库或分支。'}
          </div>
        )}

        {filteredArchivedRepos.length > 0 && (
          <details className="sup-archived-section">
            <summary className="sup-archived-summary">
              已归档（{filteredArchivedRepos.length}）
            </summary>
            <div className="sup-archived-list" role="list" aria-label="已归档项目">
              {unarchiveError && (
                <p className="sup-inline-error" role="alert">{unarchiveError}</p>
              )}
              {filteredArchivedRepos.map(repo => (
                <div key={repo.id} className="sup-archived-item" role="listitem">
                  <div className="sup-repo-info">
                    <strong>{repo.name}</strong>
                    <small title={repo.path}>{repo.path}</small>
                  </div>
                  <button
                    type="button"
                    className="shell-button sup-repo-unarchive-btn"
                    title={`恢复 ${repo.name}`}
                    disabled={unarchiveBusyRepoId === repo.id}
                    onClick={() => void onUnarchiveRepo(repo.id)}
                  >
                    {unarchiveBusyRepoId === repo.id ? '正在恢复…' : '恢复'}
                  </button>
                </div>
              ))}
            </div>
          </details>
        )}
      </div>
    </div>
  )
}
