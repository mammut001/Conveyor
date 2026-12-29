import { describeCron, splitCron, validateCron } from '../ux/knowledgeKit';

export function cronReading(schedule: string, serverTimezone: string) {
  const fieldCount = splitCron(schedule).length;
  const cronError = fieldCount === 5 ? validateCron(schedule) : null;
  const described = describeCron(schedule);
  return !schedule.trim()
    ? { text: '请选一个常用时间，或直接填写 cron 表达式。', bad: false }
    : fieldCount !== 5
      ? { text: 'cron 需要 5 段，用空格分开：分 时 日 月 周，例如 0 9 * * *', bad: true }
      : cronError
        ? { text: cronError, bad: true }
        : described
          ? (() => {
              const suffix = serverTimezone
                ? serverTimezone === Intl.DateTimeFormat().resolvedOptions().timeZone
                  ? '运行（按你这里的时间）'
                  : `运行（按 ${serverTimezone} 时间）`
                : '运行（服务器时间）';
              return { text: `${described}${/\d$/.test(described) ? ' ' : ''}${suffix}`, bad: false };
            })()
          : { text: '自定义时间，创建时会检查格式。', bad: false };
}
