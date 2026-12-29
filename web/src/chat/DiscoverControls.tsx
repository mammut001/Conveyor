import type { Dispatch, RefObject, SetStateAction } from 'react';

export type DiscoverControlsProps = {
  recentProjectName: string;
  hasRunningGoal: boolean;
  examplesOpen: boolean;
  setExamplesOpen: Dispatch<SetStateAction<boolean>>;
  examplesWrapRef: RefObject<HTMLDivElement | null>;
  examplesLinkRef: RefObject<HTMLButtonElement | null>;
  fillComposer: (text: string) => void;
};

export function DiscoverControls({
  recentProjectName,
  hasRunningGoal,
  examplesOpen,
  setExamplesOpen,
  examplesWrapRef,
  examplesLinkRef,
  fillComposer,
}: DiscoverControlsProps) {
  const trimmedProject = recentProjectName.trim();
  const exampleProject = trimmedProject || 'todo-app';
  const suggestionChips = [
    {
      label: '帮我建个新项目',
      fill: '帮我建个项目叫 ',
    },
    {
      label: '让它连续改几个小时',
      fill: trimmedProject ? `迭代 3 个小时，把 ${trimmedProject} 做好` : '迭代 3 个小时，把 ',
    },
    {
      label: '看看进度',
      fill: trimmedProject ? `${trimmedProject} 进度怎么样了` : '进度怎么样了',
    },
    ...(hasRunningGoal ? [{
      label: '先停下来',
      fill: '先停一下',
    }] : []),
  ];
  const exampleSentences = [
    '帮我建个项目叫 todo-app',
    `迭代 3 个小时，把 ${exampleProject} 做好`,
    `在 ${exampleProject} 上持续改进 2 小时：把首页做好`,
    `${exampleProject} 进度怎么样了`,
    '先停一下',
    `把 ${exampleProject} 接着做`,
  ];
  return (
    <>
      <div className="chat-suggestion-chips" role="group" aria-label="快捷说法">
        {suggestionChips.map(chip => (
          <button
            key={chip.label}
            type="button"
            className="chat-suggestion-chip"
            onClick={() => fillComposer(chip.fill)}
          >
            {chip.label}
          </button>
        ))}
      </div>
      <div className="chat-examples-wrap" ref={examplesWrapRef}>
        <button
          ref={examplesLinkRef}
          type="button"
          className="chat-examples-link"
          aria-expanded={examplesOpen}
          aria-haspopup="dialog"
          onClick={() => setExamplesOpen(open => !open)}
        >
          你可以这样说
        </button>
        {examplesOpen && (
          <div className="chat-examples-popover" role="dialog" aria-label="你可以这样说">
            <div className="chat-examples-popover-head">
              <span>直接这样发消息就行</span>
              <button
                type="button"
                className="chat-examples-close"
                aria-label="关闭"
                onClick={() => {
                  setExamplesOpen(false);
                  examplesLinkRef.current?.focus();
                }}
              >
                ×
              </button>
            </div>
            <ul className="chat-examples-list">
              {exampleSentences.map(sentence => (
                <li key={sentence}>
                  <button
                    type="button"
                    className="chat-example-item"
                    onClick={() => {
                      fillComposer(sentence);
                      setExamplesOpen(false);
                    }}
                  >
                    {sentence}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </>
  );
}
