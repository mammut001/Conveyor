import { MISSING_WORKTREE_NOTE, shortSha, type worktreeBadgeInfo } from './format'
import type { SupervisorCapabilities, SupervisorRepo, SupervisorWorktree } from './types'

export function ContextBar({
  narrowViewport,
  setMobileRepoDrawerOpen,
  selectedRepo,
  selectedWorktree,
  activeWorktreeBadge,
  capabilities,
  isMissingWorktreeSelected,
  restoreBusyWorktreeId,
  handleRestoreWorktree,
  unarchiveBusyRepoId,
  handleUnarchiveRepo,
  unarchiveError,
  subTab,
  handleSubTabChange,
}: {
  narrowViewport: boolean
  setMobileRepoDrawerOpen: (open: boolean) => void
  selectedRepo: SupervisorRepo | null
  selectedWorktree: SupervisorWorktree | null
  activeWorktreeBadge: ReturnType<typeof worktreeBadgeInfo> | null
  capabilities: SupervisorCapabilities | null
  isMissingWorktreeSelected: boolean
  restoreBusyWorktreeId: string
  handleRestoreWorktree: (worktreeId: string) => void | Promise<unknown>
  unarchiveBusyRepoId: string
  handleUnarchiveRepo: (repoId: string) => void | Promise<unknown>
  unarchiveError: string
  subTab: 'goals' | 'workspace' | 'chat' | 'deploy'
  handleSubTabChange: (tab: 'goals' | 'workspace' | 'chat' | 'deploy') => void
}) {
  return (
    <header className="sup-context-bar">
      <div className="sup-context-title-group">
        {narrowViewport && (
          <button
            type="button"
            className="shell-header-button sup-mobile-repo-btn"
            aria-label="选择仓库与工作目录"
            onClick={() => setMobileRepoDrawerOpen(true)}
          >
            <span>仓库</span>
          </button>
        )}
        <div className="sup-context-heading">
          <h3>
            {selectedRepo && selectedWorktree
              ? `${selectedRepo.name} / ${selectedWorktree.branch || 'detached'}`
              : selectedRepo
                ? selectedRepo.name
                : '请选择或注册 Git 仓库'}
          </h3>
          <div className="sup-context-sub">
            {selectedWorktree && activeWorktreeBadge && (
              <span className={`sup-wt-badge sup-wt-badge--${activeWorktreeBadge.tone}`}>
                {activeWorktreeBadge.label}
              </span>
            )}
            {selectedWorktree?.head && <code>{shortSha(selectedWorktree.head)}</code>}
            {(selectedRepo?.source_machine || capabilities?.source_machine) && (
              <span>主机：{selectedRepo?.source_machine || capabilities?.source_machine}</span>
            )}
          </div>
          {isMissingWorktreeSelected && selectedWorktree && (
            <div className="sup-context-missing" role="status">
              <span>
                {MISSING_WORKTREE_NOTE} <strong>{selectedWorktree.branch || 'detached'}</strong> 上
              </span>
              <button
                type="button"
                className="shell-button primary"
                disabled={restoreBusyWorktreeId === selectedWorktree.id}
                onClick={() => void handleRestoreWorktree(selectedWorktree.id)}
              >
                {restoreBusyWorktreeId === selectedWorktree.id ? '正在恢复…' : '恢复工作目录'}
              </button>
            </div>
          )}
          {selectedRepo?.archived_at && (
            <div className="sup-context-archived" role="status">
              <span>这个项目已归档，不在项目列表里。要继续使用，请先恢复。</span>
              <button
                type="button"
                className="shell-button primary"
                disabled={unarchiveBusyRepoId === selectedRepo.id}
                onClick={() => void handleUnarchiveRepo(selectedRepo.id)}
              >
                {unarchiveBusyRepoId === selectedRepo.id ? '正在恢复…' : '恢复项目'}
              </button>
              {unarchiveError && <div role="alert">{unarchiveError}</div>}
            </div>
          )}
        </div>
      </div>

      <div className="sup-subnav" role="tablist" aria-label="项目视图">
        <button
          type="button"
          role="tab"
          aria-selected={subTab === 'goals'}
          className={`sup-subnav-tab ${subTab === 'goals' ? 'active' : ''}`}
          onClick={() => handleSubTabChange('goals')}
        >
          目标
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={subTab === 'workspace'}
          className={`sup-subnav-tab ${subTab === 'workspace' ? 'active' : ''}`}
          onClick={() => handleSubTabChange('workspace')}
        >
          任务与结果
        </button>
        {narrowViewport && (
          <button
            type="button"
            role="tab"
            aria-selected={subTab === 'chat'}
            className={`sup-subnav-tab ${subTab === 'chat' ? 'active' : ''}`}
            onClick={() => handleSubTabChange('chat')}
          >
            讨论
          </button>
        )}
        <button
          type="button"
          role="tab"
          aria-selected={subTab === 'deploy'}
          className={`sup-subnav-tab ${subTab === 'deploy' ? 'active' : ''}`}
          onClick={() => handleSubTabChange('deploy')}
        >
          部署
        </button>
      </div>
    </header>
  )
}
