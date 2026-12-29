// Replies wear a robot avatar, not a Latin letter: the owner reads Chinese only (QA N29).
export function Avatar({ agentColor }: { agentColor?: string }) {
  return (
    <div className="transcript-avatar chat-avatar" aria-hidden="true" style={agentColor ? { background: agentColor } : undefined}>
      <span aria-hidden="true">🤖</span>
    </div>
  );
}
