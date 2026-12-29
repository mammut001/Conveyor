import type { Dispatch, RefObject, SetStateAction } from 'react'
import type { ApiCall } from '../../http/request'
import { SupervisorDiffView, type SupervisorDiffState } from '../../components/SupervisorDiff'
import SupervisorMerge from '../../components/SupervisorMerge'
import type { SupervisorWorktree } from '../types'
import GoalExtendForm from './GoalExtendForm'
import type { GoalExtend } from './useGoalExtend'

export default function GoalResult({
  resultCopy,
  lastTaskId,
  worktree,
  missing,
  integrityWarnings,
  changesOpen,
  setChangesOpen,
  canOfferExtend,
  extend,
  readOnly,
  onStartNew: handleStartNew,
  changesPanelRef,
  goalDiff,
  canOfferMerge,
  mergeOpen,
  setMergeOpen,
  apiCall,
}: {
  resultCopy: { headline: string; main: string; extra: string }
  lastTaskId: string
  worktree: SupervisorWorktree
  missing?: boolean
  integrityWarnings: string[]
  changesOpen: boolean
  setChangesOpen: Dispatch<SetStateAction<boolean>>
  canOfferExtend: boolean
  extend: GoalExtend
  readOnly: boolean
  onStartNew: () => void
  changesPanelRef: RefObject<HTMLDivElement | null>
  goalDiff: SupervisorDiffState
  canOfferMerge: boolean
  mergeOpen: boolean
  setMergeOpen: Dispatch<SetStateAction<boolean>>
  apiCall: ApiCall
}) {
  const { extendOpen, setExtendOpen, setExtendError } = extend
  return (
    <div className="sup-goal-result">
      <strong>{resultCopy.headline}</strong>
      <p>{resultCopy.main}</p>
      {resultCopy.extra && <p className="sup-goal-result-note">{resultCopy.extra}</p>}
      {lastTaskId && (
        <p className="sup-goal-result-where">
          改动在工作目录 <code>{worktree.branch}</code> 里{worktree.is_main ? '。' : '（还没有合并到主分支）。'}
          {missing && ' 这个工作目录的文件夹丢了，先在 项目 里点「恢复工作目录」再合并。'}
        </p>
      )}
      {integrityWarnings.length > 0 && (
        <div className="sup-goal-integrity-note" role="note">
          <strong>请复核：这个目标改动了验证相关文件</strong>
          <p>检查结果可能不可靠。合并前先点「查看改动」看一下这些文件改了什么。</p>
          <ul>
            {integrityWarnings.map((line, index) => (
              <li key={`${index}-${line}`}>{line}</li>
            ))}
          </ul>
        </div>
      )}
      <div className="sup-goal-result-actions">
        {lastTaskId && (
          <button
            type="button"
            className="shell-button"
            aria-expanded={changesOpen}
            onClick={() => setChangesOpen(prev => !prev)}
          >
            查看改动
          </button>
        )}
        {canOfferExtend && (
          <button
            type="button"
            className="shell-button sup-goal-extend-button"
            aria-expanded={extendOpen}
            onClick={() => {
              setExtendOpen(prev => !prev)
              setExtendError('')
            }}
          >
            再试几轮
          </button>
        )}
        {!readOnly && (
          <button type="button" className="shell-button primary sup-goal-new-button" onClick={handleStartNew}>
            开始新目标
          </button>
        )}
      </div>
      {extendOpen && canOfferExtend && (
        <GoalExtendForm extend={extend} readOnly={readOnly} />
      )}
      {changesOpen && (
        <div ref={changesPanelRef} className="sup-goal-changes-panel">
          <SupervisorDiffView diffState={goalDiff} />
        </div>
      )}
      {canOfferMerge && (
        <button
          type="button"
          className="shell-button sup-goal-merge-button"
          aria-expanded={mergeOpen}
          onClick={() => setMergeOpen(prev => !prev)}
        >
          合并到主分支…
        </button>
      )}
      {mergeOpen && canOfferMerge && <SupervisorMerge apiCall={apiCall} worktree={worktree} />}
    </div>
  )
}
