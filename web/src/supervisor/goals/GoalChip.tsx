import { goalStateLabel, goalStateTone } from './text'

export default function GoalChip({ state }: { state?: string | null }) {
  return <span className={`sup-goal-chip sup-goal-chip--${goalStateTone(state)}`}>{goalStateLabel(state)}</span>
}
