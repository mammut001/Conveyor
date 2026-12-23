import type { Dispatch, SetStateAction } from 'react'

export default function GoalReplyForm({
  replyMessage,
  setReplyMessage,
  replyError,
  replying,
  onReply: handleReply,
}: {
  replyMessage: string
  setReplyMessage: Dispatch<SetStateAction<string>>
  replyError: string
  replying: boolean
  onReply: (achieved: boolean) => void | Promise<void>
}) {
  return (
    <form
      className="sup-goal-reply"
      onSubmit={event => {
        event.preventDefault()
        void handleReply(false)
      }}
    >
      <label htmlFor="sup-goal-reply-input" className="sr-only">补充说明或回答</label>
      <textarea
        id="sup-goal-reply-input"
        aria-label="补充说明或回答"
        placeholder="补充说明或回答"
        rows={3}
        value={replyMessage}
        disabled={replying}
        onChange={e => setReplyMessage(e.target.value)}
      />
      {replyError && (
        <div className="sup-banner sup-banner--error" role="alert">
          <span>{replyError}</span>
        </div>
      )}
      <div className="sup-goal-reply-actions">
        <button
          type="submit"
          className="shell-button primary"
          disabled={replying || !replyMessage.trim()}
        >
          {replying ? '正在提交…' : '继续'}
        </button>
        <button
          type="button"
          className="shell-button"
          disabled={replying}
          onClick={() => void handleReply(true)}
        >
          已经达成了
        </button>
      </div>
    </form>
  )
}
