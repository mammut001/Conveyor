import { MISSING_WORKTREE_NOTE } from './format'
import type { SupervisorRepo, SupervisorWorktree } from './types'

/**
 * 只读工作目录（主分支 / 未托管目录）上代替派发 / 目标表单的那一张卡：
 * 一句话说清为什么不能在这里改，一个主按钮去新建工作目录，
 * 再把这个仓库已有的受托管工作目录列出来，一键跳过去。
 */
export function SupervisorReadOnlyWorktreeCard({
  repo,
  worktree,
  busy,
  error,
  onCreateWorktree,
  onSelectWorktree,
}: {
  repo: SupervisorRepo
  worktree: SupervisorWorktree
  busy?: boolean
  error?: string
  onCreateWorktree: (repoId: string) => void | Promise<unknown>
  onSelectWorktree?: (repoId: string, worktreeId: string) => void
}) {
  const kindLabel = worktree.is_main ? '主分支' : '未托管目录'
  const managed = (repo.worktrees || []).filter(w => !w.is_main && w.managed).slice(0, 3)
  return (
    <section className="sup-card sup-readonly-card" aria-label="只读工作目录">
      <div className="sup-readonly-card-text">
        <strong>这是只读的{kindLabel}，不能直接在这里改。</strong>
        <span>新建一个工作目录，在独立副本里改；这个目录里的内容仍然可以随便看。</span>
      </div>
      <div className="sup-readonly-card-actions">
        <button
          type="button"
          className="shell-button primary"
          disabled={busy}
          onClick={() => { void onCreateWorktree(repo.id) }}
        >
          {busy ? '正在新建…' : '新建工作目录并开始'}
        </button>
        {managed.map(w => (
          <button
            key={w.id}
            type="button"
            className="shell-button"
            onClick={() => onSelectWorktree?.(repo.id, w.id)}
          >
            去 {w.branch}
          </button>
        ))}
      </div>
      {error && (
        <div className="sup-banner sup-banner--error" role="alert">
          <strong>没有新建成功</strong>
          <span>{error}</span>
        </div>
      )}
    </section>
  )
}

/**
 * 文件夹丢了的工作目录上代替派发 / 目标表单的这一张卡：
 * 一句话说清改动还在分支上，一个主按钮「恢复工作目录」（同一个路径恢复，
 * 之前的目标和任务都还指着它）。恢复失败也在这里说，不猜原因。
 */
export function SupervisorMissingWorktreeCard({
  worktree,
  busy,
  error,
  onRestore,
}: {
  worktree: SupervisorWorktree
  busy?: boolean
  error?: string
  onRestore: (worktreeId: string) => void | Promise<unknown>
}) {
  const branch = worktree.branch || 'detached'
  return (
    <section className="sup-card sup-missing-card" aria-label="工作目录文件夹丢了">
      <div className="sup-readonly-card-text">
        <strong>{MISSING_WORKTREE_NOTE} <code>{branch}</code> 上</strong>
        <span>
          服务器上这个工作目录的文件夹不在了，Git 分支和上面的提交都还在。恢复后会回到原来的位置，之前的目标和任务都还能找到它。
        </span>
      </div>
      <div className="sup-readonly-card-actions">
        <button
          type="button"
          className="shell-button primary"
          disabled={busy}
          onClick={() => { void onRestore(worktree.id) }}
        >
          {busy ? '正在恢复…' : '恢复工作目录'}
        </button>
      </div>
      {error && (
        <div className="sup-banner sup-banner--error" role="alert">
          <strong>没有恢复成功</strong>
          <span>{error}</span>
        </div>
      )}
    </section>
  )
}
