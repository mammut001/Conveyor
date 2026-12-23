import type { GoalExtend } from './useGoalExtend'

export default function GoalExtendForm({
  extend,
  readOnly,
}: {
  extend: GoalExtend
  readOnly: boolean
}) {
  const {
    extendRounds, setExtendRounds, extendMessage, setExtendMessage,
    extending, extendError, handleExtend,
  } = extend
  return (
    <form
      className="sup-goal-extend"
      aria-label="再试几轮"
      onSubmit={event => {
        void handleExtend(event)
      }}
    >
      <div className="sup-goal-form-row">
        <div className="sup-form-field sup-goal-rounds-field">
          <label htmlFor="sup-goal-extend-rounds">再试几轮</label>
          <input
            id="sup-goal-extend-rounds"
            aria-label="再试几轮"
            type="number"
            min={1}
            max={10}
            step={1}
            value={extendRounds}
            disabled={extending || readOnly}
            onChange={e => setExtendRounds(e.target.value)}
          />
        </div>
      </div>
      <div className="sup-form-field">
        <label htmlFor="sup-goal-extend-message">补充说明</label>
        <textarea
          id="sup-goal-extend-message"
          aria-label="补充说明"
          placeholder="补充说明（可选），例如：换个思路或重点检查哪里"
          rows={3}
          maxLength={2000}
          value={extendMessage}
          disabled={extending || readOnly}
          onChange={e => setExtendMessage(e.target.value)}
        />
      </div>
      {extendError && (
        <div className="sup-banner sup-banner--error" role="alert">
          <strong>没有继续成功</strong>
          <span>{extendError}</span>
        </div>
      )}
      <div className="sup-goal-extend-actions">
        <button
          type="submit"
          className="shell-button primary"
          disabled={extending || readOnly}
        >
          {extending ? '正在继续…' : '继续'}
        </button>
      </div>
    </form>
  )
}
