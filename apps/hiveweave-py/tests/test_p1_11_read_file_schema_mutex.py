"""P1-11 tripwire：`tree=` 的互斥条款必须出现在**模型可见**的手写 schema 里。

`@tool` 装饰器上的 docstring 模型看不见 —— 只有 `TOOL_PARAM_SCHEMAS` 会被
下发。此前同一条款只写在 `@tool`，于是「复发」：模型继续把
`.hiveweave/reports/x` 和 `tree=` 一起传，被拒后再盲试。
"""

from __future__ import annotations

from hiveweave.tools.executor import TOOL_PARAM_SCHEMAS


def test_read_file_tree_mutex_is_model_visible():
    schema = TOOL_PARAM_SCHEMAS["read_file"]
    tree_desc = schema["properties"]["tree"]["description"]

    # 正向：互斥结论 + 反例都在
    assert "MUTUAL EXCLUSION" in tree_desc
    assert ".hiveweave/" in tree_desc
    # 反向：不得只说「另一个 worktree 的 id」而把边界留给模型猜
    assert "do NOT pass" in tree_desc


def test_read_file_tree_mutex_has_counter_example():
    """反例必须具体到可对照（路径 + tree 同时出现）。"""
    desc = TOOL_PARAM_SCHEMAS["read_file"]["properties"]["tree"]["description"]
    assert "reports" in desc and "tree='A730'" in desc
