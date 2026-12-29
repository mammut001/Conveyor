"""Whether a message asks to change, run or investigate something."""
from __future__ import annotations

import re

# Mutations stay on Codex even when they also mention disk or a service.
# Bare "运行" is omitted so "服务在运行吗" stays a status question.
# "运行一下", "排查", "生成", and run/debug/investigate still count,
# so "生成磁盘报告脚本" / "run the disk cleanup" do not take the disk hop.
_EDIT_IMPERATIVE_RE = re.compile(
    r"(改一下|修改|修复|修一下|帮我修|实现|重构|部署|回滚|跑一下|跑下|执行|提交|推送|合并"
    r"|安装|卸载|重启|删除|删掉|新建|创建|排查|运行一下|生成"
    r"|写.{0,4}(?:脚本|代码|程序|函数|测试)"
    r"|\b(?:fix|implement|refactor|deploy|rollback|execute|commit|push|merge|install"
    r"|uninstall|restart|delete|remove|create|run|debug|investigate)\b)",
    re.IGNORECASE,
)


def host_edit_imperative(text: str) -> bool:
    """True when the text asks to change, run, or investigate something.

    Bare "运行" is not an imperative: "服务在运行吗" stays a status question.
    """
    return bool(_EDIT_IMPERATIVE_RE.search(text or ""))
