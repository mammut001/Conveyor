import { formatChatTime, formatFullTime } from '../components/chatFormat';

export function MessageTime({ value }: { value: string }) {
  const label = formatChatTime(value);
  if (!label) return null;
  return <time dateTime={value} title={formatFullTime(value)}>{label}</time>;
}
