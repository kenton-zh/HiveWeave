"""P1-7 / P2-2（TEST_DSH_93，2026-11-03）：工具描述前置 —— 撞墙前看到契约。

P1-7 病灶：`read_file tree=` 与共享路径互斥的拒绝发生在**读描述之后** ——
11 次 / 5 agent 撞同一堵墙（拒绝文案有处方，但模型下笔前没看到契约）。
修法：互斥条款前置到工具描述与参数描述（模型 schema 里两处都会看到）。

P2-2 病灶：pwsh 沙箱方言拒绝 10 次（head / ls 等肌肉记忆高频项）—— 拒绝
文案有处方但没前置；bash_main 的描述整体覆盖 bash 描述 ⇒ 连「实际跑 pwsh」
都不知道（P1-8a ③ pwsh_main 同型）。修法：bash 描述前置 Top-5 等价写法，
bash_main 补宿主方言句。

阳性对照口径：断言的是**描述文本内容**——去掉对应前置句 ⇒ 本文件全红。
行为面（tree=+共享路径拒绝 fact=bad_args）由 test_p1_2_fact_column.py 钉。
"""
from __future__ import annotations

from hiveweave.tools.base import _TOOL_REGISTRY
from hiveweave.tools.bash import BASH_MAIN_TOOL_DESCRIPTION, BASH_TOOL_DESCRIPTION
from hiveweave.tools.file import ReadFileParams


def test_p1_7_tool_description_fronts_tree_mutex():
    """正：read_file 工具描述带「共享路径不要传 tree=」前置句。"""
    desc = _TOOL_REGISTRY["read_file"].description
    assert "do NOT pass tree=" in desc, (
        "P1-7：互斥条款必须出现在工具描述里 —— 11 次 / 5 agent 的撞墙"
        "都发生在只看描述、不看拒绝文案的阶段。"
    )
    assert "reports|shared|drafts|handoffs" in desc


def test_p1_7_param_description_fronts_tree_mutex():
    """正：tree 参数描述自带互斥条款（模型下笔前看得见的地方）。"""
    field = ReadFileParams.model_fields["tree"]
    desc = field.description or ""
    assert "NEVER combine tree=" in desc, (
        "P1-7：参数级描述是模型决定是否传 tree= 时读的字段 —— 互斥条款"
        "只放工具级描述等于半前置。"
    )
    assert "bad_args" in desc, "互斥条款须说明后果（rejected bad_args）"


def test_p1_7_dialect_equivalences_in_bash_description():
    """正（P2-2）：bash 描述前置 Top-5 pwsh 等价写法。"""
    assert "Most common rewrites" in BASH_TOOL_DESCRIPTION
    for pair in (
        "Get-ChildItem",
        "Get-Content f",
        "Select-String -Pattern P -Path f",
        "-replace 'a','b'",
        "Copy-Item -Recurse -Force",
    ):
        assert pair in BASH_TOOL_DESCRIPTION, (
            f"P2-2：等价写法 `{pair}` 缺席 —— 拒绝文案有处方但前置缺失"
            "是 10 次方言拒绝的病灶。"
        )


def test_p1_7_bash_main_carries_dialect_note():
    """正（P2-2）：bash_main 整体覆盖 bash 描述 ⇒ 必须自带宿主方言句。

    同 P1-8a ③ 的 pwsh_main 教训：整体覆盖的描述不继承方言契约，
    main 路径会继续产方言拒绝。
    """
    assert "executes commands via **pwsh**" in BASH_MAIN_TOOL_DESCRIPTION
    assert "rejected up front" in BASH_MAIN_TOOL_DESCRIPTION
    # 原有的职责句不得被挤掉
    assert "PROJECT ROOT" in BASH_MAIN_TOOL_DESCRIPTION
