"""Failure-signature broadcast (F10 — 平台修复计划 2026-08-30).

背景（r4 + 四轮报告）：平台建了三层共享空间，四轮下来**零使用**。可机检的
后果 = 同一失败签名被多个 Agent 各自独立撞到：``unix-only…`` 被 4 个
Agent 撞到、``No worktree branch…`` 被 2 个 Agent 撞到（回归 R7）。

方案：某 Agent 撞到**新**失败签名时，连同根因提示写入项目共享空间
（scope='project' 的 memories，type='failure_signature'），供同项目其他
Agent 在同类调用**前**检索（工具调用前置检查注入 —— 与 F8 的重复检测共用
签名哈希，不依赖 Agent 主动去查）。

设计约束：
- 签名 = 失败 error 的规范化前缀（截断 + 空白归一），至少 12 字符才可写
  （太短的 error 缺信息量，写进去只会制造噪音）。
- 只写「新」签名：DB 里已存在同签名条目（同 project）则只更新时间戳，
  不重复新增（save_memory upsert 由 module_id 保证）。
- best-effort：共享空间写失败只记日志，绝不影响工具执行。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

import structlog

log = structlog.get_logger(__name__)

#: 签名长度下限 —— 低于此阈值不写入共享空间（info 不足，易误伤）。
_MIN_SIG_LEN = 24
#: 签名截断上限（存储友好 + 前缀可检索）。
_MAX_SIG_LEN = 160

_WS_RE = re.compile(r"\s+")

# ── #5（fixplan-16items）：签名身份 = 错误类别，不是错误原文 ─────────────
# 「空白归一 + 截断后的原文」会把每次生成都不同的噪声（uuid / 时间戳 /
# 绝对路径里的用户名盘符）当进身份 ⇒ 同类错误记成多条互异签名（实测
# 31 条零重复），R7 因此算出 0 的假阴性。下面四类噪声在进身份前剥掉。
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_HEX32_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])")
_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_EPOCH_MS_RE = re.compile(r"(?<![0-9])1[0-9]{12}(?![0-9])")
# Windows 绝对路径（含盘符）；跨机不稳定的部分是「盘符 + 用户名」，
# 剥到「路径尾两段」——既消灭用户名/盘符，又保留错误里最有信息量的文件名。
#
# ⚠ 字符类**必须容忍 `<` `>`**（0-4 审计 D1 实测）：本模块的占位符形态是
# `<uuid>`/`<hash>`/`<agent>`/`<id8>`，它们**内含尖括号**；而原来的类把
# `<>` 排除了 ⇒ 路径在占位符处被截断、匹配回退 ⇒ **"剥到尾两段"这个不变式
# 在含占位符的绝对路径上不成立**，表现为盘符/用户名段回流：
#   `D:\Temp\<id8>\out.txt` 旧行为 → `D:/Temp/<id8>/out.txt`（盘符回流）。
# 这是 `468bf79` 起就存在的洞（`<uuid>`/`<hash>` 同样踩），0-4 把触发面扩大到
# agent 短号与 8 位 id 后一并收口。
_WIN_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/](?:[^\\/:*?\"|\r\n]+[\\/])*[^\\/:*?\"|\r\n]+"
)
# UNIX 路径同样：段字符类里补 `<>`，否则绝对 unix 路径上的占位符会截断匹配。
_UNIX_PATH_RE = re.compile(r"(?<![\w.@])/(?:[\w.@+-<>]+/)*[\w.@+-<>]+")

# ── 0-4（2026-09-16，实测驱动）：再剥两类「平台自产的标识形状」 ──────────
#
# 为什么必须补：`468bf79` 剥了 uuid/时间戳/hash/路径之后，**同一根因跨 agent
# 仍被判成不同身份** —— 全量重放 `scripts/replay_failure_signatures.py` 实测
# 58 项目：144 条失败 → 85 个签名，其中 **3 组同根因被拆成多个签名**，现场就是：
#   · `命令指向 worktree A075/A076/A077（不是你所在的树）` → 3 个签名
#   · `merging main into hw/A074|A076|A077/work would conflict` → 3 个签名
#   · `.hiveweave/reports/<8位id>` → 每个 task 一个签名
# 这三类里的 `A0xx` 与 8 位十六进制**都是平台自己生成的标识**，
# 与"根因"正交 ⇒ 必须从身份里拿掉。
#
# ⚠ 这是**剥标识形状**，不是"补词表"：判据是「平台会不会生成这个形状」
# （agent 短号 = `A` + 3 位数字，见 `_SHORT_ID_RE`；8 位十六进制 = task id
# 前 8 位，见 `_TASK_BRANCH_RE` 的 `t-([0-9a-fA-F]{8})`），与措辞/语言无关。
# 措辞本身**不剥** —— 两条 stdout 不同的 pwsh 失败是不同的根因，
# 合并它们等于把共享条目变成大杂烩（本仓明写「错解比无解更贵」）。
_AGENT_SHORT_ID_RE = re.compile(r"(?<![A-Za-z0-9])A\d{3}(?:-[a-d])?(?![0-9A-Za-z])")
# 批 C（2026-09-18，#5 应剥未剥）：短号含 worktree 重定位后缀 ——
# `A075-b`/`A075-c` 是**同一个逻辑 agent** 重定位后的形态（§8.8 实测
# 发生 10/9 次），后缀不剥会把同根因**拆成多条**。正则吞掉 `-b..-d` 后缀，
# 与裸短号同归 `<agent>`。
# 8 位十六进制：**恰好 8 个**十六进制字符（前后不得再有十六进制字符）。
# ⚠ 为什么**不**要求"至少含一个 a-f"：task id 是 uuid 前 8 位，**纯数字是合法
# 取值**（概率约 2%）。曾按"含字母"收窄，实测立刻漏掉一条
# `hw/<agent>/t-91765492`（纯数字 task id）⇒ 同根因又被拆开。
# 实测（审计逐 token 查上下文）：58/59 被咬的 23+27 个 token **全部**是
# uuid 前缀（`attestation_id=` / `taskId=` / `.hiveweave/reports/<id>`…），
# 零误咬；两类纯数字的（`91765492`/`51861384`）也确是真 task id。
#
# ⚠ **取舍已显式接受**：`[0-9a-fA-F]{8}` 含纯十进制 ⇒ 恰好 8 位的十进制量
# （`expected 32774618 bytes`）与紧凑日期（`20260916`）会被替成 `<id8>`。
# 判定理由是代价不对称：一个 8 位量被测成"同一条"只损失一点精度，
# 而 task id 漏替会让同一根因**永久**拆成多条。此取舍由
# `test_eight_digit_decimal_is_intentionally_eaten` 钉住（不是口头承诺）。
# 注：7 位与 40 位十六进制**不**替 —— 前者是 git 短 sha 的常见形态、
# 后者由既有用例声明为「内容稳定标识，不归并」；长度差异是有意的。
_TASK_ID8_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}(?![0-9a-fA-F])")
# 占位符（用于"信息量"判定：占位符不计入有效长度）。
_PLACEHOLDER_RE = re.compile(r"<[a-z0-9]+>")

# ── 批 C（2026-09-18，#5 应剥未剥的其余结构化形状）────────────────
# ⚠ 全部是「平台/运行时自产的变化量」形状，与措辞正交 —— 与上面同一判据，
# 不是往词表里堆词。**登记在案不补的**：非十六进制随机 id（无稳定形状可
# 判）；随机 PID/10 位 epoch 秒（无稳定形状）。⚠ 冒号挂接的端口/PID
# （`localhost:8000` / `pid:12345`）由 _LINE_NO_RE **连带覆盖**（同归
# :<ln>）—— 行为方向一致（都是运行时变化量），但口径上是连带非显式
# （批 C 审计 LOW 订正）。
# 行号/列号：`file.py:123` / `file.py:123:45` —— 测试失败定位是高频噪声。
# 时间 "12:34:56" 会被部分吞掉 —— 那本就是易变量，方向一致。
_LINE_NO_RE = re.compile(r"(?<=\w):\d{1,5}(?!\d)")
# 时长 / 容量 / token 数：`1.2s` / `345ms` / `2 min` / `12.3 MB` / `1234 tokens`。
# ⚠ 只剥**数字**保留单位（审计 LOW：容量上限常是配置值——"exceeded
# 512 KB limit" 与 "exceeded 5 MB limit" 可能是不同根因，合并 = 错解温床）；
# CJK 分支不用 \b（\b 落不到 CJK 与数字之间，「等待30秒」会漏——审计 LOW）。
_DURATION_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)(\s?(?:ms|s|sec|secs|min|mins|KB|kB|MB|GB))\b|"
    r"(\d+(?:\.\d+)?)(\s?(?:分钟|秒))(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_TOKEN_COUNT_RE = re.compile(r"\b\d+(?:\.\d+)?\s?tokens?\b", re.IGNORECASE)
# 临时目录随机名：mkdtemp 真实形态 = `tmp` + **恰好 8 位**小写/数字/下划线
# （审计 LOW：{6,}+大小写不敏感会误吃 `tmpDirectory` 这类驼峰标识符）。
_TMP_DIR_RE = re.compile(r"\btmp[a-z0-9_]{8}\b")

# ── 批29 N5（2026-10-09）：attestation 包装的失败，指纹取内层 ──────────
# 病灶（s24/d90 实测）：5 个不同 agent 撞「同一堵墙」（签名
# `[ATTESTATION] … Command exited with code 1`），实为 5 个工程师**各自不同**
# 的真实单测失败（TAP not ok 各不相同）——test_run 凭证的横幅
# `[ATTESTATION] attestation_id=<id> kind=<kind>` 被算进签名头部，_MAX_SIG_LEN
# 窗口被「横幅 + 统一 exit 文案」占满，异质失败折进同一签名 → 同桶，
# 误导协调者做「封路」级决策。修法：剥掉包装前缀后对剩余正文（真实命令
# 输出/TAP 差异）做归一化签名——不同失败签名各异（不再同桶），真正的
# 「同一测试同一失败」仍聚。兼容：已有 memories 行不改；只影响新签名生成
# （旧横幅签名条目对带横幅的新失败不再精确命中 —— 算法变更搁浅口径，
# 与既有先例同律，见 signature_of docstring 的搁浅说明）。
_ATTESTATION_BANNER_RE = re.compile(
    r"^\[ATTESTATION\] attestation_id=\S+ kind=\S+[^\n]*\n?"
)


def strip_attestation_wrapper(error: str) -> str:
    """剥掉 test_run 凭证的包装横幅首行（无横幅原样返回，剥后可能为空）。

    横幅由 ``tools/bash._combine_attestation_output`` 前置在失败 error 的
    **首行**（``[ATTESTATION] attestation_id=<id> kind=<kind>``），与根因
    正交 —— 平台自产标识，与 uuid/时间戳同一判据（剥形状，不剥措辞）。
    尾部 footer（``[attestation_id=… exit=N]``）**不剥**：其 id 已被 uuid/id8
    归一、exit 码稳定，对聚合语义无害。
    """
    return _ATTESTATION_BANNER_RE.sub("", (error or "").strip(), count=1)


def _dur_sub(m: "re.Match[str]") -> str:
    return "<n>" + (m.group(2) or m.group(4) or "")


def _keep_path_tail(match: re.Match) -> str:
    """绝对路径 → 尾两段（文件名 + 直接父目录）。"""
    parts = re.split(r"[\\/]", match.group(0))
    return "/".join(parts[-2:])


def structured_signature_of(
    tool_name: str,
    *,
    exception_type: str | None = None,
    is_platform_bug: bool | None = None,
    # 独立审计 P3：runner_failed 维度**当前无生产调用方**（executor 的 F10
    # 钩子尚未传 fact_kind，异常出口只带 exception 位）—— 参数预留，接线
    # 时勿改身份词表（改了 = 库里既有条目失配，同 signature_of 的搁浅语义）。
    fact_kind: str | None = None,
    dialect_failed: bool | None = None,
) -> str | None:
    """结构化签名身份：tool + 事实位组合（批 D 第 2 步任务 6 最小版）。

    **裁决（对照上游与本仓登记的死结）**：

    - 本仓 ``signature_of`` docstring 原话（现测 services/failure_signature.py，
      HEAD ab2bcc2 + 本批）：「彻底的做法是改用**结构化身份**（tool + 事实位），
      但那要求事实位先可用 —— …… 现在就切会把身份塌成"只剩 tool"，
      属于过度合并」——批 D 任务 1 落位（``run_steps.exception_type`` /
      ``is_platform_bug``）后，该死结的**前提已解除**，本函数即其兑现。
    - 上游机制原话（DSH ``docs/defensive-patterns.md:7-9``，HEAD 477b4f420）：
      「Report orthogonal outcomes independently」—— 事实各落各位；
      以及 ``packages/core/session/src/repair.ts:16-21`` 的**具名恢复码**
      （TOOL_NOT_STARTED / TOOL_OUTCOME_UNKNOWN）：按**事实**（调用生命周期）
      给闭合枚举身份，不读错误措辞。本函数同构：身份 = 闭合词表的
      ``<维度>::<tool>[::<子维>]`` 组合。
    - pi（2b0a123de）``cache-stats.ts:56-90`` detectMiss 的归因四列
      （missedTokens/missedCost/idleMs/modelChanged）同纪律：归因维度
      **各自成列**，不嵌套文本推断（idleMs 已由批 G 落）。

    维度设计（**可采纳/不适用**的边界）：

    - ``is_platform_bug=1`` → ``platform_bug::<tool>::<exception_type>``。
      平台 bug 的错误文案差异（属性名/路径/uuid）与根因**正交**；同 tool +
      同异常类 = 同一堵墙（73 项目 38 条 ``_ConfinedDevProc`` AttributeError
      即此形态 —— 文本签名下它们是几十条互异条目，distinct_hitters 攒不到
      阈值 → R7 空转）。
    - ``fact_kind="runner_failed"`` → ``runner_failed::<tool>``（dialect_failed
      细分为 ``runner_failed::dialect::<tool>``）—— 命令从未执行，根因在
      平台/环境侧（方言/权限/执行器），文案几乎不带增量信息。
    - 其余（command_failed / bad_args / 事实位缺失）→ ``None``：业务失败的
      错误内容**本身就是区分信息**，合并会把共享条目变成大杂烩（本仓明写
      「错解比无解更贵」）⇒ 调用方回落文本签名。

    结构化签名**跳过 ``_MIN_SIG_LEN`` 门槛**：门槛防的是「文本信息量不足」；
    结构化身份是闭合词表组合，语义来自组合本身而非长度。仍受
    ``_MAX_SIG_LEN`` 截断（防超长工具名）。
    """
    tool = (tool_name or "").strip() or "?"
    if is_platform_bug and exception_type:
        return f"platform_bug::{tool}::{exception_type}"[:_MAX_SIG_LEN]
    if fact_kind == "runner_failed":
        if dialect_failed:
            return f"runner_failed::dialect::{tool}"[:_MAX_SIG_LEN]
        return f"runner_failed::{tool}"[:_MAX_SIG_LEN]
    return None


def signature_of(error: str | None, root: str | None = None) -> str | None:
    """规范化失败签名：剥噪声（uuid/时间戳/哈希/路径/**平台标识**）+ 空白归一 + 截断。

    ``root`` 给定时，项目根前缀的路径先归一为 ``./`` 相对形态（#5 采纳的
    收窄方向：**直接项目根相对**，不要"相对→绝对→根相对"三步）；随后剩余
    绝对路径剥到尾两段。``root`` 不给（或解析失败）时只做通用剥离 —— 两次
    调用只要同参就同结果，写侧与查侧必须传同样的 root 才能对上签名。

    返回 None = 无有效信息（不广播）。

    ⚠ **仍是"文本判据"的一份**（如实登记，别读成已清干净）：身份由错误原文
    归一而成，只是把**平台自产、与根因正交的标识形状**拿掉了
    （uuid / 时间戳 / 32 位与 8 位十六进制 / agent 短号 / 绝对路径里的
    用户名盘符）。**措辞本身不剥** —— 两条 stdout 不同的 pwsh 失败是不同的
    根因，合并它们会让共享条目变大杂烩（本仓明写「错解比无解更贵」）。
    因此「同一根因」的判定精度受限于措辞差异：换了说法/换了语言的同一根因
    仍会算成两个身份。彻底的做法是改用**结构化身份**（tool + 事实位），
    但那要求事实位先可用 —— 当前 144 条失败里绝大多数位是 `unclassified`
    （= #15 残余 E19 那条），现在就切会把身份塌成"只剩 tool"，属于过度合并。

    ⚠ **算法一旦改动，库里既有条目的签名即失配** —— 但**不是"全部不再命中"**
    （0-4 审计实测订正了这条：初稿写的是"老条目不再被新查询命中"，与实现相反）：
    定位判据是 ``f"| {sig}" in first_line or sig[:48] in first_line`` ——
    **前缀支``sig[:48]``仍会命中相当一部分老条目**（实测 58 = 21 例 / 59 = 31 例
    是"整串不等但前缀命中"），这也正是 59 里 6/7 条「已验证解法」得以存活的原因。
    真正搁浅的是**两个判据都命中不了**的那批：它们的解法行再也读不到、
    `known_signature_hint` 对它恒返回 None —— 实测 59 = **1/7**。
    ⇒ 失配集中在两处**静默**出口（`known_signature_hint` 与
    `note_distinct_hitter` 未命中即 return，无日志）；本函数无法在单点解决，
    处置落在：① 本节如实写明口径；② `scripts/replay_failure_signatures.py`
    报出"库里签名已被算法变更搁浅的条目数"；③ 不改用"兼容旧签名"的方式绕
    （那会变成两份判据）。
    """
    if not error or not error.strip():
        return None
    sig = error.strip()
    # 批29 N5：attestation 包装的失败，指纹取内层正文（剥横幅首行）——
    # 横幅是平台自产标识，占满签名窗口会把异质测试失败折成同桶。
    sig = strip_attestation_wrapper(sig)
    if not sig:
        # 整条 error 只有横幅（无内层正文）⇒ 无有效信息，不广播。
        return None
    if root:
        escaped = re.escape(root.rstrip("\\/"))
        sig = re.sub(
            # (?![\w-])：不吃兄弟目录前缀（root="D:\w\proj1" 不得匹配
            # "D:\w\proj1-archive\..."）—— Windows 盘符大小写不敏感
            escaped + r"(?![\w-])", ".", sig, flags=re.IGNORECASE
        )
    sig = _ISO_TS_RE.sub("<ts>", sig)
    sig = _EPOCH_MS_RE.sub("<ts>", sig)
    sig = _UUID_RE.sub("<uuid>", sig)
    sig = _HEX32_RE.sub("<hash>", sig)
    # 0-4：平台自产标识形状（agent 短号 / 8 位十六进制 id）——
    # 顺序在 uuid/hex32 **之后**：32 位十六进制已被上面吃掉，这里不会再咬它。
    sig = _AGENT_SHORT_ID_RE.sub("<agent>", sig)
    sig = _TASK_ID8_RE.sub("<id8>", sig)
    sig = _WIN_PATH_RE.sub(_keep_path_tail, sig)
    sig = _UNIX_PATH_RE.sub(_keep_path_tail, sig)
    # 批 C（2026-09-18）：在路径归一**之后**应用 —— 路径规则把
    # `D:\x\file.py:123` 收成 `x/file.py:123`（含行号尾巴），行号规则再吃掉
    # `:123`；时长/容量/token 数与临时目录随机名随后。
    sig = _LINE_NO_RE.sub(":<ln>", sig)
    sig = _TOKEN_COUNT_RE.sub("<tok>", sig)
    sig = _DURATION_RE.sub(_dur_sub, sig)
    sig = _TMP_DIR_RE.sub("<tmp>", sig)
    sig = _WS_RE.sub(" ", sig)
    if len(sig) < _MIN_SIG_LEN:
        return None
    # 0-4（审计 D4）：**占位符不计信息量**。
    # 门槛原本只看总长，而归一化会把标识**换成长度不同的占位符**
    # （`A075`(4) → `<agent>`(7)）⇒ `"A075 A076 A077 A078"` 这种**信息量为零**
    # 的输入会被膨胀到 31 字符而**开始广播**（旧实现正确地返回 None）。
    # 反向也可能：`<id8>`(6) 比 8 位原文短 ⇒ 真实签名跌破门槛而**不再广播**。
    # 故门槛落在"剥掉占位符后仍有多少内容"上。实测 58/59 真实语料影响 **0 条**。
    if len(_PLACEHOLDER_RE.sub("", sig)) < _MIN_SIG_LEN:
        return None
    return sig[:_MAX_SIG_LEN]


def _deep_key_sort(value: Any) -> Any:
    """递归按 key 排序 dict（list 保序，元素递归排序）。

    只做**键顺序**归一，不做任何值归一 —— 顺序不同不得洗白（批次 4 纪律）。
    """
    if isinstance(value, dict):
        return {
            k: _deep_key_sort(value[k])
            for k in sorted(value.keys(), key=lambda x: str(x))
        }
    if isinstance(value, list):
        return [_deep_key_sort(v) for v in value]
    return value


def canonicalize(args: Any) -> str:
    """参数规范化：深 key-sort 后 JSON stringify（无空白）。

    与 DSH ``canonicalize`` 同义：**只有键顺序被归一**，值本身（含字符串内
    空白、大小写、等价但不相同的写法）一律保留 —— 顺序不同不得洗白。
    ``None`` / 非 dict 输入按自身 stringify（``default=str`` 兜底）。
    """
    try:
        return json.dumps(
            _deep_key_sort(args if args is not None else {}),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except Exception:  # noqa: BLE001 — 不可序列化对象降级为 str 快照
        return str(args)


def call_identity(tool_name: str, args: Any) -> str:
    """**调用身份** —— 待回填问题的身份键（批次 4 #11）。

    ``tool_name::{canonicalize(args)}``。绑定的是**操作身份**，不是"工具"：
    ``(agent_id, tool_name)`` 会把「工具的下一次成功」当成「同一个问题的解」
    ——实测 ``read_file docs/spec.md``（不存在）回填到 ``{filePath:
    scripts/main.gd, offset: 440}``，条目从"镜子"恶化成"错解"。

    硬性不变式（入口）：
    1. pending 键必须含本函数返回值 —— 不许退化为 ``(agent_id, tool_name)``；
    2. 判定与存储用**同一个** ``canonicalize``（顺序不同 = 不同调用，不洗白）；
    3. 一次失败只对应一个身份，回填必须在同身份的成功上兑现。
    """
    return f"{(tool_name or '').strip()}::{canonicalize(args)}"


def make_module_id(project_id: str, sig: str, tool_name: str | None = None) -> str:
    """memories.module_id —— 按 (project, sig, tool) 稳定，upsert 保证去重。

    把 project_id 纳入哈希，防止不同项目撞同一签名文本时跨项目去重
    （save_memory 的 upsert 键是 (agent_id, scope, module_id)）。

    批 C / F9-A（2026-09-18）：**tool_name 纳入 module_id** —— 此前按
    (project, sig) 两元组，同一签名文本由工具 B 再次撞到时会 upsert
    **覆盖**工具 A 的那一行（首行 tool= 被改写，此后 A 的解法回填因
    首行 tool 失配恒 `backfill_no_entry`）。三元组后不同工具**并存为
    多行**。⚠ 数据级后果（批 C 独立提交的理由）：存量行的 module_id
    不含 tool ⇒ 新写入视为新条目，旧行从此搁浅（解法行读不到）——
    这是**已拍板接受**的代价（搁浅量由 replay 脚本报出），不做兼容
    双判据（那会变成两份判据）。
    """
    tool_part = (tool_name or "").strip()
    return (
        f"failure_sig::{project_id}::"
        f"{hashlib.sha256(f'{tool_part}|{sig}'.encode('utf-8', errors='replace')).hexdigest()[:16]}"
    )


#: 失败签名行使用固定写入方 —— save_memory 的 upsert 键是
#: (agent_id, scope, module_id)。若用真实 agent_id，同签名被 Agent B
#: 再次撞到时会因 upsert 键不同而**再插一行**（跨 agent 去重失效，且放大
#: 共享空间膨胀）。固定写入方使 upsert 键 (fixed, project, sig) 对全项目
#: 稳定 —— 同签名只存一行，首个撞到的 agent 记在 source_agent_id 字段。
_SIGNATURE_WRITER = "__failure_signature_pool__"

#: 签名条目保留上限（P2 复审 2026-08-30）：签名单调累积，compaction/
#: archive 只碰 scope='agent'，永不清理签名行。get_project_memories
#: LIMIT 100，签名逼近上限会物理挤掉合法 constitution 条目。写入时
#: 顺带裁剪到该上限（只删最老签名行，best-effort）。
_SIGNATURE_MAX_ROWS = 50


async def _trim_signature_rows(project_id: str) -> None:
    """删最老签名行到 _SIGNATURE_MAX_ROWS 以内（幂等 best-effort）。"""
    try:
        from hiveweave.db import project as project_db
        from hiveweave.services.memory import get_workspace_write_lock
        from hiveweave.db import meta as meta_db

        workspace = await meta_db.get_project_workspace(project_id)
        if not workspace:
            return
        lock = await get_workspace_write_lock(workspace)
        async with lock:
            conn = await project_db.ensure_project_db(workspace)
            try:
                await conn.execute("BEGIN IMMEDIATE")
                cur = await conn.execute(
                    "SELECT COUNT(*) AS n FROM memories "
                    "WHERE scope = 'project' AND type = 'failure_signature'"
                )
                row = await cur.fetchone()
                await cur.close()
                total = int(row["n"] or 0) if row else 0
                excess = total - _SIGNATURE_MAX_ROWS
                if excess > 0:
                    cur = await conn.execute(
                        "SELECT id FROM memories "
                        "WHERE scope = 'project' AND type = 'failure_signature' "
                        "ORDER BY created_at ASC, rowid ASC LIMIT ?",
                        [excess],
                    )
                    ids = [r["id"] for r in await cur.fetchall()]
                    await cur.close()
                    if ids:
                        ph = ",".join("?" * len(ids))
                        await conn.execute(
                            f"DELETE FROM memories WHERE id IN ({ph})", ids
                        )
                await conn.commit()
                # P3（边界审计 2026-08-30）：trim 删行后失效 project 记忆
                # 缓存 —— 否则 get_project_memories 30s 快照仍含已删签名，
                # known_signature_hint 30s 内对已删签名仍返回 shared-fix。
                try:
                    from hiveweave.services.memory import MemoryService

                    MemoryService.invalidate(
                        project_id, scope="project"
                    )
                except Exception:
                    pass
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise
    except Exception as e:
        log.warning("failure_signature.trim_failed", error=str(e))


async def _project_root_of(project_id: str) -> str | None:
    """项目根路径（给 ``signature_of`` 的路径归一用；best-effort ⇒ None）。

    ⚠ **写侧（``record_failure_signature``）与查侧（``known_signature_hint``）
    必须经由同一个解析函数** ⇒ 同一 project_id 永远得到同一 root（或同
    None），两次 ``signature_of`` 才能对上签名 —— 一侧带 root 一侧不带
    就是新的「同一事实两处判」。
    """
    try:
        from hiveweave.db import meta as meta_db

        return await meta_db.get_project_workspace(project_id)
    except Exception:
        return None


async def _project_id_of_agent(agent_id: str) -> str | None:
    """agent → project_id（异常出口写入侧用；best-effort ⇒ None）。"""
    try:
        from hiveweave.db import meta as meta_db

        return await meta_db.get_agent_project_id(agent_id)
    except Exception:
        return None


async def record_exception_failure_signature(
    *,
    agent_id: str,
    tool_name: str,
    exc: BaseException,
    fact_flags: dict | None = None,
) -> dict:
    """异常出口 → 共享失败签名（批 D 第 2 步任务 6 写入侧；由
    ``llm/streamer/tool_exec.py`` 的异常分支调用）。

    为什么必须独立成口：异常路径**不经过** executor 的 F10 钩子
    （``record_failure_signature`` 只在工具返回失败回执时跑）⇒ 73 项目
    38 条 ``_ConfinedDevProc`` AttributeError 这类平台 bug 对签名池全盲，
    distinct_hitters 攒不到阈值 → R7 组织升级空转。

    身份 = **结构化签名**（``structured_signature_of``：tool + 事实位组合
    —— 任务 1 的 ``exception_type`` / ``is_platform_bug`` 落位后才可用）；
    事实位判不出（表外异常）时回落文本签名（``signature_of``），保留
    fallback 语义。best-effort：任何失败只记日志。
    """
    flags = fact_flags or {}
    exception_type = str(
        flags.get("exception_type") or type(exc).__name__ or ""
    ).strip()
    is_bug = flags.get("is_platform_bug")
    structured = structured_signature_of(
        tool_name,
        exception_type=exception_type or None,
        is_platform_bug=is_bug if isinstance(is_bug, bool) else None,
    )
    error = f"{type(exc).__name__}: {exc}"
    attribution = (
        (
            f"platform_bug: 工具抛平台侧异常（{exception_type}）—— 平台责"
            "任，不是参数错；不要原样重试同一调用"
        )
        if structured
        else ""
    )
    project_id = await _project_id_of_agent(agent_id)
    rec = await record_failure_signature(
        project_id=project_id,
        agent_id=agent_id,
        tool_name=tool_name,
        error=error,
        attribution=attribution,
        sig_override=structured,
    )
    if rec.get("written"):
        log.info(
            "failure_signature.exception_recorded",
            agent_id=agent_id[:12],
            tool=tool_name,
            exception_type=exception_type,
            is_platform_bug=is_bug,
            sig=(rec.get("sig") or "")[:60],
        )
        # P1-2（独立审计）：喂 distinct_hitters。``note_distinct_hitter``
        # 的唯一既有调用点在 executor 的 **dict-回执** 路径 —— 工具 raise
        # 不经过它 ⇒ 异常类平台 bug（38 条 AttributeError 各自踩）永不
        # 聚人，3/5/8 组织升级梯度对 R7 的动机案例失灵。写入成功后对同一
        # 签名补喂（幂等：同 agent 重复并入被集合去重）；命中梯度时走
        # executor 同款 deliver_notice 通道投递组织级信号。
        if project_id:
            try:
                org_text = await note_distinct_hitter(
                    project_id=project_id,
                    signature_key=str(rec.get("sig") or ""),
                    tool_name=tool_name,
                    agent_id=agent_id,
                )
                if org_text:
                    from hiveweave.services.health_notice import (
                        KIND_ORG_ESCALATION,
                        deliver_notice,
                    )

                    await deliver_notice(
                        agent_id,
                        org_text,
                        kind=KIND_ORG_ESCALATION,
                        project_id=project_id,
                        wake=False,
                    )
            except Exception as e:  # noqa: BLE001 — 聚人/升级是旁支
                log.debug(
                    "failure_signature.exception_hitter_failed",
                    error=str(e),
                )
    return rec


#: 读侧注入上限（批 D 任务 6：限条数，别造推荐系统）。
_FAILURE_HINT_MAX_ENTRIES = 3
#: 读侧注入新鲜度窗口（24h）—— 更旧的签名条目由 hint 工具按需查。
_FAILURE_HINT_FRESHNESS_MS = 24 * 3600 * 1000


async def recent_failure_memories_hint(
    agent_id: str,
    project_id: str | None,
    *,
    limit: int = _FAILURE_HINT_MAX_ENTRIES,
    freshness_ms: int = _FAILURE_HINT_FRESHNESS_MS,
) -> str:
    """记忆读侧自动注入（批 D 第 2 步任务 6，读写比 1:15 的最小修法）。

    病灶：failure_signature 只写不读 —— 条目进入共享空间后要等 agent
    **主动**撞到同签名（``known_signature_hint`` 按错误文本精确匹配）才被
    读到，读写比约 1:15（R7 审计）。本函数在**上下文装配**时反查：本
    agent 最近的失败工具（run_steps，status ∈ failed/error，新鲜窗口内）
    命中哪些共享签名条目 → 有解法的条目自动注入（带解法原文），不再等
    主动检索。

    最小实现边界（**没做的**，如实登记）：不做相关性排序/推荐系统 ——
    只按「工具名命中 + 有解法优先 + 最近优先」取 top N；无解法的纯镜子
    条目**不注入**（TEST_DSH_70 P2-1 定案：空态广播是 token 噪声，注入
    同理）；无最近失败时零注入零查询开销（只有一次 run_steps 小查询）。

    Returns 注入文案（空串 = 不注入）。best-effort：任何失败返回 ""。
    """
    if not project_id or not agent_id:
        return ""
    try:
        from hiveweave.db import project as project_db
        from hiveweave.services.memory import MemoryService

        cutoff = int(time.time() * 1000) - int(freshness_ms)
        rows = await project_db.query(
            agent_id,
            "SELECT tool_name, MAX(ended_at) AS last_at FROM run_steps "
            "WHERE status IN ('failed', 'error') "
            "AND tool_name IS NOT NULL "
            "AND started_at >= ? "
            "AND run_id IN (SELECT id FROM agent_runs WHERE agent_id = ?) "
            "GROUP BY tool_name ORDER BY last_at DESC LIMIT 10",
            [cutoff, agent_id],
        )
        failed_tools = {
            str(r["tool_name"] or "").strip() for r in rows or []
        } - {""}
        if not failed_tools:
            return ""
        mems = await MemoryService().get_project_memories(project_id)
        candidates: list[tuple[int, dict]] = []
        now_ms = int(time.time() * 1000)
        for m in mems or []:
            if m.get("type") != "failure_signature":
                continue
            meta = m.get("metadata") or {}
            # P1-10（批22）：voided 条目（证实为环境噪声）不再注入。
            if _is_voided(meta):
                continue
            if str(meta.get("tool_name") or "").strip() not in failed_tools:
                continue
            updated = int(m.get("updated_at") or m.get("created_at") or 0)
            if updated and now_ms - updated > freshness_ms:
                continue
            content = m.get("content") or ""
            # 有解法优先：verified 解法行 > 同参重试回声 > 无解法（不注入）。
            status = _content_derived_status(content)
            rank = 2 if status == SOLUTION_STATUS_VERIFIED else (
                1 if status == SOLUTION_STATUS_RETRIED_OK else 0
            )
            if rank == 0:
                continue  # 纯镜子条目 = 噪声，不注入（P2-1 同判据）
            candidates.append((rank, m))
        if not candidates:
            return ""
        # 有解法优先，其次最近更新。
        candidates.sort(
            key=lambda rm: (
                rm[0],
                int(rm[1].get("updated_at") or rm[1].get("created_at") or 0),
            ),
            reverse=True,
        )
        lines = [
            "[团队失败记忆] 你最近失败的这些工具，团队已有记录的解法"
            "（勿原样重试同一写法）："
        ]
        for _rank, m in candidates[: max(1, limit)]:
            content = m.get("content") or ""
            meta = m.get("metadata") or {}
            solution_line = ""
            is_echo = False
            for ln in content.splitlines():
                if ln.startswith(_SOLUTION_LINE_PREFIX) and ln.split(":", 1)[-1].strip():
                    solution_line = ln.split(":", 1)[1].strip()
                    break
                if ln.startswith(_RETRY_ECHO_LINE_PREFIX):
                    solution_line = "同参重试曾成功（环境/代码已变化）"
                    is_echo = True
                    break
            sig = str(meta.get("signature") or "")[:48]
            tool = str(meta.get("tool_name") or "?")
            # P1-10（批22）：注入文案带「已知解法:…」—— 告诉 agent「已知
            # 怎么解」而不只是「你将撞什么」。回声行**不冒充解法**（ TEST_
            # DSH_64 #2-3 同判据），保持中性述实；其余兜底按签名本身。
            if solution_line and not is_echo:
                detail = f"已知解法: {solution_line}"
            elif solution_line:
                detail = solution_line
            else:
                detail = f"已知撞点: {sig}"
            lines.append(f"- tool={tool}: {detail}")
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — 读侧注入绝不阻断回合
        log.debug("failure_signature.inject_failed", error=str(e))
        return ""


async def record_failure_signature(
    *,
    project_id: str | None,
    agent_id: str,
    tool_name: str,
    error: str | None,
    attribution: str = "",
    sig_override: str | None = None,
) -> dict:
    """把新失败签名写入项目共享空间（R7 → 0 的可机检支撑）。

    ``sig_override``（批 D 第 2 步任务 6）：**结构化签名**（
    ``structured_signature_of`` 的返回值）—— 给定时取代文本归一化直接作为
    条目身份（module_id / metadata.signature / 首行全部同源，仍是**单一
    判据**的两种输入形态，不是两份判据）。None 时回落文本签名（原行为）。

    Returns ``{"written": bool, "preexisting": bool, "preexisting_source":
    str|None, "sig": str|None, "module_id": str|None}``：``preexisting``=该
    签名条目在本次失败**之前**已存在（39 审计 P1-3：首撞者不该收"先读它"
    自指提示——executor 据此门控 hint）；``preexisting_source``=首撞者；
    ``sig``=**写侧实际使用的规范化签名**（带 root 归一）；``module_id``=
    本次条目的记忆键（TEST_DSH_64 #2：executor 存进 pending，backfill 靠它
    直接定位条目）。executor 侧的 pending/自指去重/组织升级必须**复用这个
    sig**，不得自己再调 ``signature_of(error)`` —— 那会算出不带 root 的
    另一份签名，与写侧记忆行失配（同一事实两处判）。best-effort。
    """
    if not project_id:
        return {
            "written": False,
            "preexisting": False,
            "preexisting_source": None,
            "sig": None,
            "module_id": None,
        }
    sig = sig_override or signature_of(
        error, root=await _project_root_of(project_id)
    )
    if sig is None:
        return {
            "written": False,
            "preexisting": False,
            "preexisting_source": None,
            "sig": None,
            "module_id": None,
        }
    try:
        from hiveweave.services.memory import MemoryService

        memory_service = MemoryService()
        # 39 审计 P1-3（签名自指 8 连发）：首撞者不该收到"先读它"提示——
        # 条目内容就是自己 2 秒前写的错误原文。先查签名是否**早已存在**及
        # 其首撞者，调用方（executor）据此门控 hint：只给"别人的坑"发提示。
        preexisting = False
        preexisting_source: str | None = None
        # 件1（回填处置 2026-09-05）：rehit 时旧条目若已回填「已验证解法:」行，
        # 原样携带到新内容 —— 否则本次覆写会把刚回填的解法冲掉（回填白做，
        # hint 恢复也随之失效）。TEST_DSH_64 #2-3：「同参重试:」回声行同样
        # 携带（它是条目的事实记录，覆写冲掉 = 同参重试曾成功的信息丢失）。
        carried_solution_line: str | None = None
        carried_retry_line: str | None = None
        prev_meta: dict = {}
        try:
            for m in (await memory_service.get_project_memories(project_id)) or []:
                if m.get("type") != "failure_signature":
                    continue
                fl = (m.get("content") or "").split("\n", 1)[0]
                # TEST_DSH_64 #2 修法第 1/5 步（2026-09-19）：定位判据从
                # ``sig[:48]`` 前缀子串探测改为 metadata ``(signature,
                # tool_name)`` 元组精确等值 —— 前缀塌缩（两条不同错误共享
                # 前 48 字符）会把别条当成 rehit；携带门 ``_first_line_
                # matches_tool`` 改施于**条目首行 fl**（此前错施在解法行上，
                # 解法行无 ``tool=`` 段 ⇒ 恒放行，等于没门）。工具门在此
                # 已由元组等值承载，fl 门是防御纵深。
                if _entry_matches(sig, tool_name, m.get("metadata")) and (
                    _first_line_matches_tool(fl, tool_name)
                ):
                    preexisting = True
                    preexisting_source = (
                        str((m.get("metadata") or {}).get("source_agent_id") or "")
                        or None
                    )
                    prev_meta = m.get("metadata") or {}
                    # 批 C 审计 MEDIUM（2026-09-18）：解法行携带**按 tool 门控**
                    # —— F9-A 后不同工具并存为独立行，工具 B 撞到工具 A 的同
                    # 签名时不再覆盖 A 的行，但如果把 A 的「已验证解法」原样
                    # 携带进 B 的新行，B 自己后续的真实解法回填会因
                    # _has_verified_solution_line 被幂等跳过 —— 等于从写入侧
                    # 把「错解」种进 B 的行。
                    # ⚠ 2026-09-19 订正（TEST_DSH_64 #2）：元组精确等值取代
                    # 签名级前缀匹配后，preexisting/hit_count 也随之**按行**
                    # （即按 (sig, tool) 条目）——「同签名文本但异工具」不再算
                    # rehit（那是另一条目，批 C 设计如此），P1-3 自指门语义
                    # 不变（门只看 preexisting 布尔）。行内解法必属同工具 ——
                    # 携带不再逐行门控（原逐行门施在解法行上恒放行，是死代码）。
                    for _line in (m.get("content") or "").splitlines():
                        if (
                            carried_solution_line is None
                            and _line.startswith(_SOLUTION_LINE_PREFIX)
                        ):
                            carried_solution_line = _line
                        elif (
                            carried_retry_line is None
                            and _line.startswith(_RETRY_ECHO_LINE_PREFIX)
                        ):
                            carried_retry_line = _line
                    break
        except Exception:  # noqa: BLE001 — 前查失败按"新签名"处理
            pass
        content = (
            f"[失败签名] tool={tool_name or '?'} | {sig}\n"
            f"根因提示: {attribution or '见错误原文'}\n"
            f"原文尾(含等价写法/修复线索): {(error or '').strip()[-320:]}\n"
            f"首个撞到的 Agent: {agent_id}"
            f"（撞到该签名后请先检索本项目共享空间是否已有解法）"
        )
        if carried_solution_line or carried_retry_line:
            _lines = content.split("\n")
            _at = len(_lines)  # 兜底：找不到根因行则追加末尾（绝不插首行前，
            # 否则破坏 [失败签名] 首行匹配）
            for _i, _ln in enumerate(_lines):
                if _ln.startswith("根因提示:"):
                    _at = _i + 1
                    break
            # 插入顺序：已验证解法在前、同参重试回声在后（解法权威性更高）。
            # 同一下标依次 insert 会让后插者排前面，故按下标偏移追加。
            for _offset, _carried in enumerate(
                filter(None, (carried_solution_line, carried_retry_line))
            ):
                _lines.insert(_at + _offset, _carried)
            content = "\n".join(_lines)
        now_ms = int(time.time() * 1000)
        module_id = make_module_id(project_id, sig, tool_name)
        metadata = {
            "kind": "failure_signature",
            "signature": sig,
            "tool_name": (tool_name or "").strip(),
            "first_hit_at_ms": now_ms,
        }
        if preexisting:
            # 回填溯源字段随 rehit 保留（solved_at/solution_tool + 状态位）——
            # 批 C 审计 MEDIUM：**仅当有行被携带**（解法行或回声行）时才继
            # 承状态位 —— 否则会出现「状态位=verified/retried_ok 但对应行
            # 没了」的分叉，违反下方的机检不变式（只是反方向）。
            if carried_solution_line or carried_retry_line:
                for _k in (
                    "solved_at_ms",
                    "retried_at_ms",
                    "solution_tool",
                    "solution_status",
                ):
                    if _k in (prev_meta or {}):
                        metadata[_k] = prev_meta[_k]
            # TEST_DSH_62 P7 断链4（2026-09-18）：组织升级梯度状态也必须继承
            # —— 此前重建只留 solved_* 三键 + hit_count + source_agent_id，
            # rehit 一次就把 distinct_hitters / 已发档位抹回零（3/5/8 梯度
            # 失灵，distinct_hitters 永远只剩当前撞到者）。键名与
            # note_distinct_hitter 写侧同一组常量（单一事实源）。
            for _k in (
                _HITTERS_KEY,
                _HITTERS_OVERFLOW_KEY,
                _ORG_ESCALATED_AT_KEY,
                _ORG_ESCALATED_TIERS_KEY,
                # P1-10（批22）：void 事实位同样跨 rehit 继承 —— 作废是人工
                # 判定（环境噪声），同签名复撞不得把条目复活。
                _VOIDED_AT_KEY,
                _VOIDED_REASON_KEY,
            ):
                if _k in (prev_meta or {}):
                    metadata[_k] = prev_meta[_k]
            metadata["hit_count"] = int((prev_meta or {}).get("hit_count") or 1) + 1
            # preexisting 分支同样显式落状态位（与下方 else 新签分支同语义，
            # P7 断链4：此前该分支可 INSERT 完全缺 solution_status 的新行 ——
            # 实测 19 条 missing 的来源）。携带了什么行 ⇒ 什么状态（机检不变
            # 式：行与状态位不许分叉；TEST_DSH_64 #2-3 增补回声行支）；
            # 未携带 ⇒ none。
            metadata.setdefault(
                "solution_status",
                SOLUTION_STATUS_VERIFIED
                if carried_solution_line
                else (
                    SOLUTION_STATUS_RETRIED_OK
                    if carried_retry_line
                    else SOLUTION_STATUS_NONE
                ),
            )
            # TEST_DSH_70 P2-1 verified 回填：状态位以**正文行**为权威。
            # 历史分叉条目（有「已验证解法:」行但状态位停在 none —— prev 继承
            # 会把 stale 的 none 压住上面的 setdefault）在 rehit 时就地修复，
            # hint 随后才能按 verified 广播解法而不是空态。单一判据 =
            # _content_derived_status（与 hint 读侧同一函数）。
            _derived_status = _content_derived_status(
                (m.get("content") or "") if isinstance(m, dict) else ""
            )
            if _derived_status:
                metadata["solution_status"] = _derived_status
        else:
            # #16-② 状态位显式落 ``none``：机检口径是
            # ``content LIKE '%已验证解法:%' AND solution_status != 'verified'``
            # 必须为 0（「有解法行」与「状态位」不许分叉）。新条目没有解法行，
            # 但写 ``none`` 让"该字段存在且语义明确"可被断言，而不是靠"字段
            # 缺失"推断 —— 缺失既可能是"还没回填"，也可能是"写入方忘了写"。
            metadata["hit_count"] = 1
            metadata.setdefault("solution_status", SOLUTION_STATUS_NONE)
        # 首撞者写入 metadata（自指抑制门的读取源）：此前只在列里存最新
        # 撞到者、metadata 不落 → 首撞者信息在 rehit 后丢失，门退化为
        # 永远放行（hint 又指回自己刚写的条目）。首撞者须跨 rehit 稳定。
        metadata["source_agent_id"] = (
            (prev_meta or {}).get("source_agent_id") if preexisting else None
        ) or agent_id
        # scope='project' 是团队共享层 —— 全员可见（Project Constitution 注入）。
        # agent_id 用固定写入方：跨 agent 去重（同一签名全项目只存一行）。
        mem_id = await memory_service.save_memory(
            agent_id=_SIGNATURE_WRITER,
            project_id=project_id,
            scope="project",
            content=content,
            type="failure_signature",
            module_id=module_id,
            source_agent_id=agent_id,
            metadata=metadata,
        )
        log.info(
            "failure_signature.broadcast",
            project_id=project_id,
            agent_id=agent_id[:12],
            tool=tool_name,
            sig=sig[:60],
            mem_id=mem_id,
        )
        # P2 复审：写入顺带裁剪最老签名行到上限（防单调累积挤掉合法
        # constitution；best-effort 不阻断）。
        try:
            await _trim_signature_rows(project_id)
        except Exception as trim_err:  # noqa: BLE001 — 裁剪 best-effort
            log.warning("failure_signature.trim_failed", error=str(trim_err))
        return {
            "written": True,
            "preexisting": preexisting,
            "preexisting_source": preexisting_source,
            "sig": sig,
            # TEST_DSH_64 #2 修法第 2 步：回传本次条目的 module_id ——
            # executor 的 pending 存它，backfill 靠它直接定位条目
            # （取代 sig[:48] 前缀扫描定位）。早退分支同形状返回 None。
            "module_id": module_id,
        }
    except Exception as e:
        log.warning("failure_signature.broadcast_failed", error=str(e))
        return {
            "written": False,
            "preexisting": False,
            "preexisting_source": None,
            "sig": None,
            "module_id": None,
        }


def _first_matching_entry(
    mems: list[dict] | None, sig: str, tool: str
) -> dict | None:
    """按 (signature, tool_name) 精确等值定位**首个**命中条目。

    P1-3（TEST_DSH_93，2026-11-03）抽出：known_signature_notice 与
    signature_echo_verified_at 共用同一扫描（定位判据 `_entry_matches`
    本就单源；此前扫描骨架双写，是「清单双写必漂移」的苗头）。
    """
    for m in mems or []:
        if m.get("type") != "failure_signature":
            continue
        if _entry_matches(sig, tool, m.get("metadata")):
            return m
    return None


async def signature_echo_verified_at(
    project_id: str | None,
    error: str | None,
    *,
    agent_id: str | None = None,
    tool_name: str | None = None,
) -> int | None:
    """P1-3：同签名最近一次「验证成功」的证据时刻（ms）。

    相反处方同批到达时按它排序（repair-plan 第 4 批）：共享回声「同参重试
    曾成功」的成功时刻 vs 本轮连撞首撞时刻 —— 成功晚于首撞 ⇒ 墙可能已清
    （「可先重试一次」的时序依据）；早于首撞 ⇒ 回声证据过期，换路优先。

    **证据位 = metadata.solved_at_ms / retried_at_ms**（``backfill_solution``
    成功回填时写入的唯一时间戳），**不是记忆行 updated_at** —— 后者每次
    失败命中都会被 ``record_failure_signature`` 的 save_memory 刷新，语义
    等于「这次失败的时刻」；拿它当成功证据会让「成功晚于首撞」几乎恒真，
    稳定吐出「可再试一次」的反向处方（2026-11-03 第 4 批复核实测：本函数
    原先读 updated_at，时序用例当场转红）。

    与 known_signature_notice 同一定位/档位判据（含正文推导）；
    无条目 / 无成功时间戳 / 缺工具名 / 查询失败 ⇒ None（证据不明，不猜）。
    """
    if not project_id:
        return None
    sig = signature_of(error, root=await _project_root_of(project_id))
    if sig is None:
        return None
    tool = (tool_name or "").strip()
    if not tool:
        return None
    try:
        from hiveweave.services.memory import MemoryService

        mems = await MemoryService().get_project_memories(project_id)
        m = _first_matching_entry(mems, sig, tool)
        if m is None:
            return None
        meta = m.get("metadata") or {}
        status = _content_derived_status(m.get("content") or "") or str(
            meta.get("solution_status") or SOLUTION_STATUS_NONE
        )
        if status == SOLUTION_STATUS_VERIFIED:
            raw = meta.get("solved_at_ms")
        elif status == SOLUTION_STATUS_RETRIED_OK:
            raw = meta.get("retried_at_ms")
        else:
            # 该条目从未成功过（只有失败命中）⇒ 无成功证据可用。
            return None
        return int(raw) if raw else None
    except Exception as e:  # noqa: BLE001 — 读侧查询绝不阻断处方消解
        log.debug("failure_signature.echo_verified_at_failed", error=str(e))
        return None


async def known_signature_notice(
    project_id: str | None,
    error: str | None,
    agent_id: str | None = None,
    tool_name: str | None = None,
) -> tuple[str, str] | None:
    """同项目共享空间里是否已有该失败签名的**可广播提示**。

    Returns ``(提示文案, 广播档位)`` 或 None（未命中/无解法/不可用/缺工具名）。
    档位 ∈ ``NOTICE_TIER_SOLUTION``（verified，拼解法原文）/
    ``NOTICE_TIER_RETRIED_OK``（retried_ok，中性提示）。

    **TEST_DSH_70 P2-1（R7 广播空态定案）行为变更**：
    - **无解法时不广播** —— ``solution_status == none`` 的条目（纯镜子，
      47/50）返回 None，不再广播「暂无已验证解法」空态（41 条空态广播 =
      token 噪声，"你刚撞过 + 换路"已由 SELF REPEAT 提示覆盖）。
    - **有已验证解法时回填** —— 定位判据除 metadata 状态位外，用
      ``_content_derived_status`` 从**正文行**推导权威档位：历史分叉条目
      （有解法行、状态位 none）不再被空态吞掉。
    - verified ⇒ 解法原文直接拼进提示（P7 断链1：签名池对 Agent 不可达，
      指路去"读共享空间"是发不出去的指令）；retried_ok ⇒ 中性提示
      （回声不冒充已验证解法）。

    **定位判据（TEST_DSH_64 #2，2026-09-19）**：metadata ``(signature,
    tool_name)`` 元组精确等值（``_entry_matches``）。``tool_name`` 缺失时
    **直接不广播**（无法构成条目身份，宁可沉默也不按子串乱串）。

    best-effort —— 查询失败仅返回 None，绝不阻断工具执行。
    """
    if not project_id:
        return None
    sig = signature_of(error, root=await _project_root_of(project_id))
    if sig is None:
        return None
    tool = (tool_name or "").strip()
    if not tool:
        # 二元组门（#2-5）：没有工具名就无法构成 (signature, tool_name) 条目
        # 身份 —— 宁可不广播，也不退回「按签名子串匹配」（54 轮已定位的
        # 串投缺陷形态）。
        log.debug(
            "failure_signature.hint_missing_tool_name",
            agent_id=(agent_id or "")[:12],
            sig=sig[:60],
        )
        return None
    try:
        from hiveweave.services.memory import MemoryService

        memory_service = MemoryService()
        mems = await memory_service.get_project_memories(project_id)
        # P1-3：扫描骨架收口到 _first_matching_entry（定位判据不变 ——
        # 首个 (signature, tool_name) 精确命中条目即返回）。
        m = _first_matching_entry(mems, sig, tool)
        if m is not None:
            if _is_voided(m.get("metadata")):
                # P1-10（批22）：voided 条目（证实为环境噪声/平台自管提示
                # 文本）不再广播 —— 语义同「无解法不广播」，留 debug 痕迹。
                log.debug(
                    "failure_signature.hint_voided_skip",
                    agent_id=(agent_id or "")[:12],
                    sig=sig[:60],
                )
                return None
            content = m.get("content") or ""
            # 解法携带按 metadata.solution_status 门控（TEST_DSH_62 P7 断链1
            # / TEST_DSH_64 #2-3），**但正文行推导优先**（P2-1）：历史分叉
            # 条目（有解法行、状态位 none/缺失）按正文拿到应有档位，不再
            # 广播空态。单一判据 = _content_derived_status（与 record 写侧
            # 同一函数，分叉在写侧 rehit 时就地修复，读侧兜底）。
            status = _content_derived_status(content) or str(
                (m.get("metadata") or {}).get("solution_status")
                or SOLUTION_STATUS_NONE
            )
            if status == SOLUTION_STATUS_VERIFIED:
                for _ln in content.splitlines():
                    if not _ln.startswith(_SOLUTION_LINE_PREFIX):
                        continue
                    _sol = _ln.split(":", 1)[1].strip()
                    if _sol:
                        return (
                            "[shared fix] 团队已有该失败签名的已验证解法: "
                            f"{_sol}\n"
                            "（同写法原样重试无效，按上行解法换路执行。）",
                            NOTICE_TIER_SOLUTION,
                        )
                # verified 但解法行缺失/为空（分叉脏数据）→ 落到空态分支。
            elif status == SOLUTION_STATUS_RETRIED_OK:
                return (
                    "[shared fix] 同参重试曾成功：此前有 Agent 以完全相同参数"
                    "重试成功（说明环境/代码已变化，非参数问题）—— 可先原样"
                    "重试一次；若再失败请换路执行。",
                    NOTICE_TIER_RETRY_ECHO,
                )
            # 其余（none / verified 但解法行缺失）＝ 无解法 ⇒ 不广播
            # （P2-1：空态广播是 token 噪声，不再发）。
            log.debug(
                "failure_signature.hint_no_verified_solution",
                agent_id=(agent_id or "")[:12],
                sig=sig[:60],
                solution_status=status,
            )
            return None
        # 0-4（审计 M2）：未命中此前**完全静默** —— 而"算法变更导致老条目不可达"
        # 与"这个失败确实是新的"在日志上长得一样，无从分辨。
        # 这里只在**项目里确实存在签名条目**时留痕，并降到 debug：
        # hint 是每次工具调用前都会跑的路径，"未命中"是常态 ⇒ 用 info 会刷屏，
        # 反而让真正要看的东西被淹掉（口径与 `git_hardening_degraded` 一致）。
        n_entries = sum(
            1 for _m in (mems or []) if _m.get("type") == "failure_signature"
        )
        if n_entries:
            log.debug(
                "failure_signature.hint_no_match",
                n_entries=n_entries,
                sig_prefix=sig[:48],
                note="no entry matched — if the signature algorithm changed, "
                "older entries may have become unreachable",
            )
        return None
    except Exception:
        return None


async def known_signature_hint(
    project_id: str | None,
    error: str | None,
    agent_id: str | None = None,
    tool_name: str | None = None,
) -> str | None:
    """只取提示文案的薄包装（身份/档位契约见 ``known_signature_notice``）。"""
    notice = await known_signature_notice(
        project_id, error, agent_id=agent_id, tool_name=tool_name
    )
    return notice[0] if notice else None


def attribution_of(result: dict) -> str:
    """从工具回执推导一句话归因（供共享签名条目使用）。

    判定顺序按「信息量从具体到笼统」——s3-clone_06 P0-3：方言不兼容必须先
    于 blocked 判定，否则"bash 写法在受限 shell 不认"会被报成"平台护栏拒绝
    （权限/沙箱/安全）"，把撞坑 Agent 指向错误的排查方向（DSH postmortem
    0004：宽泛签名 → 误归因，同构缺陷）。

    ⚠ 位的**读取与优先级**由 ``tools/fact_positions.fact_from_bits()`` **单一
    实现**（#15，2026-09-14：判据只许有一份，免得两处各自演化成"哪份才是漏的"）。
    本函数只负责把事实位翻成**给人看的一句话**（含方言专项文案）。
    """
    try:
        # 延迟 import：`services` → `tools` 的方向只在调用期发生，避免模块级环。
        from hiveweave.tools.fact_positions import fact_from_bits

        kind = fact_from_bits(result)
        if kind == "runner_failed":
            if result.get("dialect_failed"):
                return (
                    "runner_failed: shell 方言不兼容 —— 命令从未执行。"
                    "改写为 pwsh 写法（见错误原文的等价表）或直接调 pwsh 工具；"
                    "不要用不同的 unix flag 重试"
                )
            return "runner_failed: 命令未执行（执行器/方言/权限/审批）"
        if kind == "command_failed":
            return "command_failed: 命令执行了但失败（业务/测试未过）"
        # #15：`bad_args` 被 L6 从 blocked 改判出来后（保留端口等）**没有对应文案**
        # ⇒ 归因退回空串，撞坑 Agent 拿不到方向。补上它。
        # 判据读**事实位**而非文本：位是声明出来的状态，与措辞/语言无关
        # （``bad_args`` 不会出现在布尔位里 —— 布尔位只有 dialect/runner/command，
        # 故这里直接读 ``fact``）。
        if str(result.get("fact") or "") == "bad_args" or kind == "bad_args":
            return (
                "bad_args: 调用方参数错（平台无责）—— 换个参数即可通过，"
                "别用同一组参数重试"
            )
        if result.get("blocked"):
            return "blocked: 平台护栏拒绝（权限/沙箱/安全）"
    except Exception:  # noqa: BLE001 — 归因是旁支，绝不能因它挂掉工具回执
        return ""
    return ""


# ``record_failure_signature`` 写入根因提示时的占位值 —— 表示「没有可用根因，
# 去看错误原文」。条目停留在占位状态 = 它只是错误原文的副本（自指镜子）。
_ROOT_CAUSE_PLACEHOLDER = "见错误原文"


def _signature_has_solution(content: str) -> bool:
    """签名条目是否携带超出错误原文的信息（可指导下一步动作）。

    判定看两处：①「已验证解法:」行（backfill_solution 回填，非空即有解，
    hint 恢复广播）；②「根因提示:」行：缺失 / 空 / 等于占位值 → 无信息量。
    未来若新增结构化解法字段，应在此一并纳入判定。

    ⚠ TEST_DSH_64 #2-3（2026-09-19）同步调整：「同参重试:」回声行
    （``_RETRY_ECHO_LINE_PREFIX``）**不**算解法 —— 同参重试成功是构造性
    事实（环境/代码变了），不是被验证的解法；独立前缀使其天然落在本函数
    判定之外（回声条目不该恢复「有解」广播）。hint 的解法携带自本次收口
    起改按 ``metadata.solution_status == "verified"`` 门控，不再走本函数。
    """
    has_root_cause = False
    for line in (content or "").splitlines():
        if line.startswith(_SOLUTION_LINE_PREFIX):
            if line.split(":", 1)[1].strip():
                return True
            continue
        if line.startswith("根因提示:"):
            value = line.split(":", 1)[1].strip()
            has_root_cause = bool(value) and value != _ROOT_CAUSE_PLACEHOLDER
    return has_root_cause


# ── 解法回填（42 轮实测处置 2026-09-05）──────────────────
# 18/18 hint 无效的根因：条目常由失败者自己刚写（first_hit 晚 0.008-30s），
# 且只有错误原文没有解法。本节提供「问题解决 → 回填」的写回通道：
# executor 在失败时记 pending，同 agent 同工具随后一次成功即回填成功参数
# 摘要作为解法（纯机械，无 LLM 总结）。

#: 已验证解法行前缀 —— backfill_solution 追加、_signature_has_solution 认可。
_SOLUTION_LINE_PREFIX = "已验证解法:"

#: 同参重试回声行前缀（TEST_DSH_64 #2-3，2026-09-19）——
#: ``_f10_pending_success_backfill`` 的回声**专用**前缀。⚠ **不**复用
#: 「已验证解法:」：机检不变式是「有『已验证解法:』行 ⇒ status 必须
#: verified」，回声行的 status 是 ``retried_ok``，沿用旧前缀会直接击穿它；
#: 且 ``_signature_has_solution`` / hint 携带门只认「已验证解法:」，
#: 独立前缀让回声行天然被排除在「已验证解法」广播之外。
_RETRY_ECHO_LINE_PREFIX = "同参重试:"

#: 解法状态位（#16-②）—— 条目 metadata 上的唯一权威判定：
#: ``none`` = 无已验证解法（占位根因，镜子条目）；``verified`` = 已被
#: backfill_solution 回填并经身份校验。机检口径：
#: ``content LIKE '%已验证解法:%' AND solution_status != 'verified'`` 必须为 0
#: —— 即「有解法行」与「状态位」不允许分叉。
SOLUTION_STATUS_NONE = "none"
SOLUTION_STATUS_VERIFIED = "verified"
# TEST_DSH_64 #2-3（2026-09-19）回声语义降级：**同参重试成功**是构造性事实
# （success args ≡ 失败 args ⇒ 只是环境/代码变了，不是「参数问题的解法」），
# 不许标 ``verified`` —— 旧实现把它当「已验证解法」广播给全员，是范畴错误
# （环境变了 ≠ 有人验证过这个参数序列能解这个问题）。``retried_ok`` 条目
# 在 hint 里只给中性提示（同参重试曾成功），不进「已验证解法」广播。
SOLUTION_STATUS_RETRIED_OK = "retried_ok"
_SOLUTION_STATUSES = frozenset({
    SOLUTION_STATUS_NONE,
    SOLUTION_STATUS_VERIFIED,
    SOLUTION_STATUS_RETRIED_OK,
})

# ── P1-10（批22，2026-10-03）：void 事实位 —— 签名作废通道 ─────────────
# 病灶（三轮在册，R7 s21=53 条签名）：签名条目一旦写入只能单调累积，被证实
# 为**环境噪声**的签名（如 qoder 报告的「平台自管提示文本」被当成 agent 可
# 行动的失败）会永久占坑并持续注入/广播。修法 = 条目 metadata 打上
# ``voided_at``（ms）/ ``voided_reason``，读侧（hint 注入 / notice 广播 /
# lessons 挂接 / 解法回填）一律跳过。
#
# ⚠ 存储口径（如实登记）：本模块的「签名表」= memories 行
# （scope='project', type='failure_signature'），**没有**独立表 —— 任务书
# 的「加列 solution TEXT + voided_at INTEGER」按本模块既有字段扩展模式
# （solution_status 同款）落在 metadata 上；解法文本继续以正文
# 「已验证解法:」行为单一权威（另立一份 solution 列 = 同一事实两处判，
# 正是 _content_derived_status 要消灭的分叉形态）。
_VOIDED_AT_KEY = "voided_at"
_VOIDED_REASON_KEY = "voided_reason"


def _is_voided(meta: dict | None) -> bool:
    """条目 metadata 是否已打 void 事实位（缺字段/脏值 = 未作废，老库兼容）。"""
    m = meta or {}
    try:
        return int(m.get(_VOIDED_AT_KEY) or 0) > 0
    except (TypeError, ValueError):
        return False

#: 解法文本长度下限 —— 低于此阈值视为无实质内容，不回填（防噪音）。
_MIN_SOLUTION_LEN = 8


def _is_substantive_solution(solution: str | None) -> bool:
    """只接受实质解法：非空、达长度阈值、且非占位文案。

    占位判定语义与 _signature_has_solution 一致 —— 防把「见错误原文」
    当解法回填（回填了等于没回填，还会让 hint 误恢复广播）。
    """
    value = (solution or "").strip()
    if not value or len(value) < _MIN_SOLUTION_LEN:
        return False
    return value != _ROOT_CAUSE_PLACEHOLDER


def _has_verified_solution_line(content: str) -> bool:
    """条目是否已含「已验证解法:」行（幂等回填判定用）。"""
    for line in (content or "").splitlines():
        if line.startswith(_SOLUTION_LINE_PREFIX):
            return True
    return False


def _has_retry_echo_line(content: str) -> bool:
    """条目是否已含「同参重试:」回声行（回声幂等判定，TEST_DSH_64 #2-3）。"""
    for line in (content or "").splitlines():
        if line.startswith(_RETRY_ECHO_LINE_PREFIX):
            return True
    return False


# ── TEST_DSH_70 P2-1（R7 签名广播空态）：正文推导状态 + 广播档位 ──────────
#
# 病（三线定案 2026-09-25）：50 条签名 none 47 / retried_ok 3 / verified 0，
# hint 只在 verified 时拼解法 ⇒ 广播出去的是「暂无已验证解法」空态（41 条、
# 29 条砸向一人）。定案修法：**无解法时不广播** + **有已验证解法时回填
# solution_status**（别再广播空态）+ 显式幂等键 + 节流。
#
# 「有已验证解法」的判定必须**单一权威**：机检不变式「有『已验证解法:』行
# ⇒ 状态位 verified」在旧写入路径下会分叉（历史条目有解法行、状态位停在
# none —— 47 条 none 里就有这种），分叉条目读侧若只信 metadata 就会继续
# 广播空态。故读写两侧统一用本函数**从正文行推导**权威状态，分叉就地修复。


def _content_derived_status(content: str) -> str | None:
    """从条目**正文行**推导解法状态（verified 回填的单一判据）。

    优先级：「已验证解法:」行（非空）⇒ ``verified``；否则「同参重试:」
    回声行 ⇒ ``retried_ok``；都没有 ⇒ ``None``（调用方落到 none）。
    record 写侧与 hint 读侧**必须共用本函数**（同一事实两处判是本仓一等
    缺陷）—— 写侧用它修复分叉条目的状态位，读侧用它决定广播档位。
    """
    saw_echo = False
    for line in (content or "").splitlines():
        if line.startswith(_SOLUTION_LINE_PREFIX):
            if line.split(":", 1)[1].strip():
                return SOLUTION_STATUS_VERIFIED
            continue
        if line.startswith(_RETRY_ECHO_LINE_PREFIX):
            saw_echo = True
    return SOLUTION_STATUS_RETRIED_OK if saw_echo else None


#: 广播档位 —— 节流键的组成部分（executor 侧显式幂等键用）。
#: 同 (接收人, 签名, 工具, 档位) 未变 ⇒ 不重复广播（inbox 幂等键去重）；
#: 档位升级（none → retried_ok → verified）⇒ 新键 ⇒ 允许把升级后的解法
#: 再广播一次。档位不进键会让「先拿到回声提示的人永远看不到后来的真解法」。
NOTICE_TIER_SOLUTION = "solution"
NOTICE_TIER_RETRY_ECHO = "retry-echo"


def _first_line_matches_tool(first_line: str, tool_name: str) -> bool:
    """首行 ``[失败签名] tool=<name> | <sig>`` 是否属于该工具（#11-(c)）。

    同签名不同工具**必须能区分**：``signature_of`` 会截断长错误文本，
    两条不同错误可能落到同一签名；此时按签名定位会先把解法填进「不是它的」
    条目（错解比无解更贵 —— ``_signature_has_solution`` 会认它并对全员
    广播「先读它」）。``tool_name`` 为空时**不做二次筛选**（调用方没给出
    可供筛选的身份，此时按签名定位是唯一可选行为；不假装做了校验）。
    解析失败（首行没有 ``tool=`` 段）同样放行 —— 历史条目可能早于该格式。

    ⚠ TEST_DSH_64 #2（2026-09-19）定位收口后本函数**只剩防御纵深职责**：
    record/hint/backfill 的主定位判据已改为 metadata 元组/module_id 精确
    等值（见 ``_entry_matches``），它不再承担「同签名跨工具行会串投」的
    主防线 —— 但 record 携带门仍要求它施于**条目首行 fl**（此前错施在
    「已验证解法:」解法行上，解法行没有 ``tool=`` 段 ⇒ ``idx < 0`` 恒放行，
    等于没门）。
    """
    name = (tool_name or "").strip()
    if not name:
        return True
    head = (first_line or "").split("|", 1)[0]
    marker = "tool="
    idx = head.find(marker)
    if idx < 0:
        return True
    got = head[idx + len(marker):].strip()
    return got == name


# ── TEST_DSH_64 #2（2026-09-19）：条目身份 = metadata 元组精确等值 ──────────
#
# ``sig[:48]`` 前缀子串探测曾在**四个**位点使用：record 预存扫描、hint 命中、
# backfill 定位、hitter 计数。前缀是「同族墙」语义，只该给组织升级计数
# （``note_distinct_hitter``，**保留前缀不动** —— 深挖定谳防 R7 倒退）；
# 定位与广播必须走**全签名 + 工具名**的精确等值 —— 两条不同错误共享前缀时
# （截断 + 归一完全可能造出这种塌缩），前缀匹配会把 A 的解法广播给 B、把
# 回填落进别条（「错解比无解更贵」）。旧行缺 metadata 字段即视为不匹配
# （批 C 已拍板接受搁浅，不做兼容双判据 —— 那会变成两份判据）。
#
# 为什么元组等值 ⇔ module_id 等值：``make_module_id(project, tool, sig)`` 是
# (project, tool, sig) 的确定性哈希 —— 同一项目内，``(signature, tool_name)``
# 元组唯一决定 module_id（写侧同一函数产出），故 backfill 按 module_id 直接
# 定位与元组精确等值是同一判据的两种形态，不是两份判据。

def _entry_signature_key(meta: dict | None) -> tuple[str, str]:
    """条目身份键：``(metadata.signature, metadata.tool_name)``（缺字段 = 空串）。"""
    m = meta or {}
    return (
        str(m.get("signature") or ""),
        str(m.get("tool_name") or "").strip(),
    )


def _entry_matches(sig: str, tool_name: str, meta: dict | None) -> bool:
    """条目 metadata 是否**精确等于** ``(sig, tool_name)`` —— 缺字段 = 不匹配。

    这是 record 预存扫描与 hint 命中的唯一定位判据（TEST_DSH_64 #2 修法
    第 1 步：结构化精确匹配取代 ``sig[:48]`` 前缀子串探测）。
    """
    return _entry_signature_key(meta) == (sig or "", (tool_name or "").strip())


async def repair_solution_status(project_id: str) -> int:
    """把「已有解法行但状态位没跟上」的历史条目**补齐**状态位（#16-②）。

    这条路径独立于 ``backfill_solution`` 存在，因为后者有两条合法早退：
    ① 传入的解法不实质（``_is_substantive_solution`` 拒）→ 直接 return；
    ② 条目已有解法行 → 幂等跳过。
    只有 ② 会补状态位，而**最需要补的那批条目恰恰是「已有解法行」的**——
    它们多数由旧代码写入，回填当时还没有状态位字段。若只能靠"再回填一次
    实质解法"触发，那已经被占位拒绝的条目永远补不上，机检口径
    ``content LIKE '%已验证解法:%' AND solution_status != 'verified'``
    会长期非零而无从修复。

    Returns 补齐的条目数。best-effort：任何异常只记日志返回 0。
    """
    if not project_id:
        return 0
    fixed = 0
    try:
        from hiveweave.services.memory import MemoryService

        memory_service = MemoryService()
        for m in (await memory_service.get_project_memories(project_id)) or []:
            if m.get("type") != "failure_signature":
                continue
            content = m.get("content") or ""
            if not _has_verified_solution_line(content):
                continue
            metadata = dict(m.get("metadata") or {})
            if metadata.get("solution_status") == SOLUTION_STATUS_VERIFIED:
                continue
            if not m.get("module_id"):
                continue
            metadata["solution_status"] = SOLUTION_STATUS_VERIFIED
            await memory_service.save_memory(
                agent_id=_SIGNATURE_WRITER,
                project_id=project_id,
                scope="project",
                content=content,
                type="failure_signature",
                module_id=m.get("module_id"),
                source_agent_id=m.get("source_agent_id"),
                metadata=metadata,
            )
            fixed += 1
        if fixed:
            log.info("failure_signature.solution_status_repaired", count=fixed)
    except Exception as e:  # noqa: BLE001 — 补齐 best-effort，不阻断任何主流程
        log.warning("failure_signature.status_repair_failed", error=str(e))
    return fixed


async def backfill_solution(
    signature_key: str,
    tool_name: str,
    solution: str,
    *,
    project_id: str | None = None,
    module_id: str | None = None,
    status: str = SOLUTION_STATUS_VERIFIED,
) -> bool:
    """问题解决后把解法/回声回填进既有失败签名条目（R7 恶化项处置）。

    ``signature_key`` = 规范化失败签名（``signature_of`` 的返回值；executor
    在失败时存入 pending，同 agent **同调用身份**随后一次成功后原样带回
    —— 身份由 ``call_identity`` 定义，见其 docstring 的三条不变式）。
    ``project_id`` 定位 per-project DB（executor 在失败/成功两侧都拿得到，
    随 pending 传递；keyword-only 以保持三参位置调用契约）。

    **定位 = module_id 精确等值（TEST_DSH_64 #2 修法第 2 步，2026-09-19）**：
    优先用 ``module_id``（pending 随 ``record_failure_signature`` 回传值携带
    的本次条目键）；缺省按 ``(project_id, tool_name, sig)`` 三元组**重算**
    （``make_module_id``，与写侧同一函数 —— 元组等值的哈希形态，非两份判据）。
    ⚠ 旧的 ``sig[:48]`` 前缀扫描 + 最老行优先定位路径**已删除**：两条不同
    错误共享前缀时它会「落错行」，把回填写进别条（错解比无解更贵）。
    旧行 module_id 缺失 / 不含 tool（批 C 前形态）即不匹配 —— 搁浅已拍板
    接受，不做兼容双判据。

    ``status``（#2-3 回声语义降级）：``verified``（默认，人验证过的解法）⇒
    写「已验证解法:」行 + ``solution_status=verified``；``retried_ok``（同参
    重试成功的构造性事实）⇒ 写「同参重试:」回声行 + ``solution_status=
    retried_ok`` —— **不**冒充已验证解法（hint 的携带门只认 verified）。

    只接受实质解法（``_is_substantive_solution``）。幂等：已有「已验证解法:」
    行 ⇒ 跳过（verified 回填补写状态位；retried_ok 回声不动 —— 真解法权威
    性高于回声）；已有「同参重试:」行时 verified 回声可升级写入、retried_ok
    回声跳过不重复。best-effort：任何失败只记日志返回 False，绝不影响工具
    执行。
    """
    sig = (signature_key or "").strip()
    if not sig or not project_id:
        return False
    if not _is_substantive_solution(solution):
        log.info(
            "failure_signature.backfill_rejected_non_solution",
            tool=tool_name,
            sig=sig[:60],
        )
        return False
    if status not in (SOLUTION_STATUS_VERIFIED, SOLUTION_STATUS_RETRIED_OK):
        # 防御：未知状态按 verified 处理会让脏状态进机检口径，直接拒绝。
        log.warning(
            "failure_signature.backfill_bad_status",
            status=str(status),
        )
        return False
    try:
        from hiveweave.services.memory import MemoryService

        memory_service = MemoryService()
        # TEST_DSH_64 #2：module_id 直接定位（取代前缀扫描）。携带键与重算键
        # 同源（make_module_id(project, tool, sig)），等值 ⇔ (sig, tool) 元组
        # 等值 —— 单一判据。
        expected_mid = module_id or make_module_id(project_id, sig, tool_name)
        target = None
        for m in (await memory_service.get_project_memories(project_id)) or []:
            if m.get("type") != "failure_signature":
                continue
            if (m.get("module_id") or "") == expected_mid:
                target = m
                break
        if target is None:
            log.info(
                "failure_signature.backfill_no_entry",
                sig=sig[:60],
                tool=tool_name,
                by_module_id=True,
            )
            return False
        if not target.get("module_id"):
            # save_memory 的 upsert 键依赖 module_id —— 缺失会 INSERT 成新行
            log.warning("failure_signature.backfill_missing_module_id")
            return False
        content = target.get("content") or ""
        metadata = dict(target.get("metadata") or {})
        if _has_verified_solution_line(content):
            # 已有真解法行：幂等跳过，不重复追加、不被回声降级；verified
            # 回补状态位（历史条目可能只有解法行没有 solution_status ——
            # 机检口径要求两者不许分叉）。
            if status == SOLUTION_STATUS_VERIFIED and (
                metadata.get("solution_status") != SOLUTION_STATUS_VERIFIED
            ):
                metadata["solution_status"] = SOLUTION_STATUS_VERIFIED
                await memory_service.save_memory(
                    agent_id=_SIGNATURE_WRITER,
                    project_id=project_id,
                    scope="project",
                    content=content,
                    type="failure_signature",
                    module_id=target.get("module_id"),
                    source_agent_id=target.get("source_agent_id"),
                    metadata=metadata,
                )
            return True
        if status == SOLUTION_STATUS_RETRIED_OK and _has_retry_echo_line(content):
            # 回声幂等：同参重试事实已在条目上，不重复追加。
            return True
        lines = content.splitlines()
        if status == SOLUTION_STATUS_RETRIED_OK:
            solution_line = f"{_RETRY_ECHO_LINE_PREFIX} {solution.strip()}"
            metadata["retried_at_ms"] = int(time.time() * 1000)
            metadata["solution_tool"] = tool_name or ""
            metadata["solution_status"] = SOLUTION_STATUS_RETRIED_OK
        else:
            solution_line = f"{_SOLUTION_LINE_PREFIX} {solution.strip()}"
            metadata["solved_at_ms"] = int(time.time() * 1000)
            metadata["solution_tool"] = tool_name or ""
            metadata["solution_status"] = SOLUTION_STATUS_VERIFIED
        insert_at = None
        for i, line in enumerate(lines):
            if line.startswith("根因提示:"):
                insert_at = i + 1
                break
        if insert_at is None:
            lines.append(solution_line)
        else:
            lines.insert(insert_at, solution_line)
        await memory_service.save_memory(
            agent_id=_SIGNATURE_WRITER,
            project_id=project_id,
            scope="project",
            content="\n".join(lines),
            type="failure_signature",
            module_id=target.get("module_id"),
            source_agent_id=target.get("source_agent_id"),
            metadata=metadata,
        )
        log.info(
            "failure_signature.solution_backfilled",
            project_id=project_id,
            tool=tool_name,
            sig=sig[:60],
            solution_status=status,
        )
        return True
    except Exception as e:
        log.warning("failure_signature.backfill_failed", error=str(e))
        return False


# ── P1-10（批22，2026-10-03）：void 通道 + 公开解法回填 API + lessons 挂接 ──
# 读侧只告知「你将撞什么」不告知「已知怎么解」的闭环收口：解法写入的既有
# 通道（executor pending 回填 / backfill_solution）之外，补 ① 人工作废通道
# （环境噪声签名退场）；② 按 module_id 的公开回填 API；③ lessons 归档时
# 按签名（前缀）自动挂接 —— R7 s21=53 条签名「只记错不记解」的最小闭环。


async def void_failure_signature(
    project_id: str,
    signature_key: str,
    tool_name: str,
    *,
    reason: str = "",
    module_id: str | None = None,
) -> bool:
    """作废通道（P1-10 d）：签名被证实为环境噪声 ⇒ 打 ``metadata.voided_at``。

    典型场景：qoder 报告的「平台自管提示文本」被当成 agent 可行动的失败
    广播 —— 这类条目对读侧（hint 注入 / notice 广播 / lessons 挂接 /
    ``record_failure_solution``）从此不可见，但行保留（审计可溯源）。
    幂等：已 voided ⇒ 原样返回 True（reason 不覆盖）。

    定位 = ``module_id`` 或按 ``(project, tool, sig)`` 重算（与
    ``backfill_solution`` 同一判据，非前缀猜测）。best-effort：失败只记
    日志返回 False。
    """
    sig = (signature_key or "").strip()
    if not project_id or not sig:
        return False
    try:
        from hiveweave.services.memory import MemoryService

        memory_service = MemoryService()
        expected_mid = (module_id or "").strip() or make_module_id(
            project_id, sig, tool_name
        )
        target = None
        for m in (await memory_service.get_project_memories(project_id)) or []:
            if m.get("type") != "failure_signature":
                continue
            if (m.get("module_id") or "") == expected_mid:
                target = m
                break
        if target is None or not target.get("module_id"):
            log.info(
                "failure_signature.void_no_entry",
                sig=sig[:60],
                tool=tool_name,
            )
            return False
        metadata = dict(target.get("metadata") or {})
        if _is_voided(metadata):
            return True
        metadata[_VOIDED_AT_KEY] = int(time.time() * 1000)
        if (reason or "").strip():
            metadata[_VOIDED_REASON_KEY] = reason.strip()[:200]
        await memory_service.save_memory(
            agent_id=_SIGNATURE_WRITER,
            project_id=project_id,
            scope="project",
            content=target.get("content") or "",
            type="failure_signature",
            module_id=target.get("module_id"),
            source_agent_id=target.get("source_agent_id"),
            metadata=metadata,
        )
        log.info(
            "failure_signature.voided",
            project_id=project_id,
            sig=sig[:60],
            reason=reason[:80],
        )
        return True
    except Exception as e:  # noqa: BLE001 — 作废 best-effort
        log.warning("failure_signature.void_failed", error=str(e))
        return False


async def record_failure_solution(
    project_id: str,
    signature_id: str,
    solution: str,
    *,
    status: str = SOLUTION_STATUS_VERIFIED,
) -> bool:
    """公开 API（P1-10 b）：按条目 id（``module_id``）回填解法。

    ``signature_id`` = ``record_failure_signature`` 回传的 ``module_id``；
    签名/工具名从条目 metadata 反查 —— 调用方只需持有条目 id（典型调用方：
    lessons 归档、平台管理通道）。voided 条目拒绝回填（作废即冻结）。
    幂等/实质门/best-effort 语义同 ``backfill_solution``。
    """
    mid = (signature_id or "").strip()
    if not project_id or not mid or not _is_substantive_solution(solution):
        return False
    try:
        from hiveweave.services.memory import MemoryService

        memory_service = MemoryService()
        target = None
        for m in (await memory_service.get_project_memories(project_id)) or []:
            if m.get("type") != "failure_signature":
                continue
            if (m.get("module_id") or "") == mid:
                target = m
                break
        if target is None:
            log.info(
                "failure_signature.solution_no_entry",
                signature_id=mid[:40],
            )
            return False
        meta = target.get("metadata") or {}
        if _is_voided(meta):
            log.info(
                "failure_signature.solution_rejected_voided",
                signature_id=mid[:40],
            )
            return False
        return await backfill_solution(
            str(meta.get("signature") or ""),
            str(meta.get("tool_name") or ""),
            solution,
            project_id=project_id,
            module_id=mid,
            status=status,
        )
    except Exception as e:  # noqa: BLE001 — 回填 best-effort
        log.warning("failure_signature.solution_record_failed", error=str(e))
        return False


async def attach_lesson_to_signatures(
    project_id: str,
    lesson_text: str,
    *,
    root_cause: str = "",
    fix: str = "",
) -> int:
    """lessons 归档 → 失败签名挂接（P1-10 b：lessons 内容含签名前缀时自动挂接）。

    lesson 文本（正文 + root_cause + fix 拼接）引用了项目里某条失败签名的
    **全签名**（``metadata.signature`` 原文子串）或其前缀（``sig[:48]``，
    须 ≥ ``_MIN_SIG_LEN`` 且**全项目唯一** —— 前缀塌缩会把解法挂进别条，
    本仓明写「错解比无解更贵」）⇒ 把 ``fix`` 按 verified 语义回填进该条目
    （``backfill_solution`` 幂等：已有「已验证解法:」行则跳过）。voided
    条目不挂。``root_cause`` 是「为什么」不是「怎么解」，不冒充解法回填
    （fix 缺省 = 不挂）。

    Returns 挂接成功的条目数（0 = 无引用 / 命中 ≥2 条歧义 / 无 fix /
    幂等跳过）。调用方保证 best-effort（lessons 归档旁支，绝不阻断归档）。
    """
    text = "\n".join(
        part
        for part in (
            (lesson_text or "").strip(),
            (root_cause or "").strip(),
            (fix or "").strip(),
        )
        if part
    )
    if not project_id or not text:
        return 0
    try:
        from hiveweave.services.memory import MemoryService

        memory_service = MemoryService()
        entries: list[tuple[str, dict]] = []
        for m in (await memory_service.get_project_memories(project_id)) or []:
            if m.get("type") != "failure_signature":
                continue
            meta = m.get("metadata") or {}
            if _is_voided(meta):
                continue
            sig = str(meta.get("signature") or "").strip()
            if not sig:
                continue
            entries.append((sig, m))
        if not entries:
            return 0
        matched: list[tuple[str, dict]] = []
        for sig, m in entries:
            if sig in text:
                matched.append((sig, m))
                continue
            prefix = sig[:48]
            if len(prefix) >= _MIN_SIG_LEN and prefix in text:
                matched.append((sig, m))
        if not matched:
            return 0
        # 歧义守卫：≥2 条命中（前缀塌缩 / 一课多签）⇒ 不猜，全不挂。
        if len(matched) > 1:
            log.info(
                "failure_signature.lesson_attach_ambiguous",
                project_id=project_id,
                matched=len(matched),
            )
            return 0
        sig, target = matched[0]
        solution = (fix or "").strip()
        if not solution:
            log.debug(
                "failure_signature.lesson_attach_no_fix",
                project_id=project_id,
                sig=sig[:60],
            )
            return 0
        meta = dict(target.get("metadata") or {})
        ok = await backfill_solution(
            sig,
            str(meta.get("tool_name") or ""),
            solution,
            project_id=project_id,
            module_id=target.get("module_id") or None,
            status=SOLUTION_STATUS_VERIFIED,
        )
        if ok:
            log.info(
                "failure_signature.lesson_attached",
                project_id=project_id,
                sig=sig[:60],
            )
            return 1
        return 0
    except Exception as e:  # noqa: BLE001 — 挂接旁支
        log.warning("failure_signature.lesson_attach_failed", error=str(e))
        return 0

# ══════════════════════════════════════════════════════════════════
# #16-③ · 组织级升级（distinct_hitters 梯度）
# ══════════════════════════════════════════════════════════════════
#
# **病因**：`metadata.hit_count` 计的是**次数**不是**不同 agent 数**，且
# **无论撞几次只更新条目、从不通知** ⇒ 「N 人各撞一遍」在数据可见、行为
# 无反应 —— R7 = 50:17 / 51:11 就是后果。
#
# **判据来源（重要）**：DSH 的 `repeat-tool-reminder` chain 是
# **per-agent、会话内、WeakMap**，README 明写 "chains stay isolated per
# agent" ⇒ **它不做跨 agent，是因为它的 agents 不共享工作区与任务池**
# （那是它的边界，不是它的判断）。
# 我们有 **CEO → 中层 → 叶子** 的编制 + 共享一个项目与任务池 ⇒
# 「同一堵墙被 N 个不同 agent 各撞一遍」是**真实且可行动的组织级信号**。
#
# **可借用 / 不可借用**：
# - 梯度**形状**可借用（DSH 通用消息设计）：升序阈值数组、首档轻推不点名、
#   后档详细、**只在精确命中阈值时发、越顶静默**、幂等。
# - **聚合维度与受众必须自研**：计数维度 = `distinct_hitters`（不同 agent
#   集合，不是"同 agent 连续重复"）；受众 = 本项目全员 + CEO/上级。
#
# **投递**：走 `health_notice.deliver_notice` 的 platform-reserved 通道 ——
# 绝不 `result["error"] +=`（见 health_notice 模块 docstring 的三问）。

#: 组织级升级阈值（**升序**，必须保持升序 —— 有结构化断言守）。
#: 只在 ``distinct_hitters`` **精确等于**某一档时发；越过最高档静默。
DISTINCT_HITTERS_THRESHOLDS: tuple[int, ...] = (3, 5, 8)

#: `distinct_hitters` 集合上限（有界 —— 防 metadata 无界膨胀）。
#: 到顶后**不再新增**，但计数继续（`distinct_hitter_count` 记真实数）。
_MAX_DISTINCT_HITTERS = 32

#: metadata 里 distinct_hitters 的键名。
_HITTERS_KEY = "distinct_hitters"
_HITTERS_OVERFLOW_KEY = "distinct_hitter_count"
_ORG_ESCALATED_AT_KEY = "org_escalated_at_ms"
_ORG_ESCALATED_TIERS_KEY = "org_escalated_tiers"


def _assert_thresholds_ascending() -> None:
    """结构化断言：阈值必须升序且互不相同（import 期执行）。

    梯度靠"精确等于某档"判定；非升序会让"越顶静默"失去意义（后一档先于
    前一档触发），且 `==` 判定会跳过中间档。这条断言是**唯一**能阻止有人
    把 `(3, 5, 8)` 改成 `(5, 3, 8)` 的机制。
    """
    ts = DISTINCT_HITTERS_THRESHOLDS
    assert ts, "organization escalation thresholds must not be empty"
    assert all(isinstance(t, int) and t > 0 for t in ts), ts
    assert list(ts) == sorted(ts), f"thresholds must be ascending: {ts}"
    assert len(set(ts)) == len(ts), f"thresholds must be distinct: {ts}"


_assert_thresholds_ascending()


def merge_distinct_hitters(prev_meta: dict, agent_id: str) -> tuple[list[str], int]:
    """把本次撞到者并入 `distinct_hitters`；返回 ``(集合, 真实总数)``。

    集合**有界**（`_MAX_DISTINCT_HITTERS`）：到顶后不再新增，但真实总数
    记在第二个返回值里（`distinct_hitter_count`），阈值判定用真实数 ——
    这样"集合被截断"不会被误读成"撞的人变少了"。
    """
    raw = prev_meta.get(_HITTERS_KEY) or []
    hitters: list[str] = [str(h) for h in raw if str(h or "").strip()]
    overflow = int(prev_meta.get(_HITTERS_OVERFLOW_KEY) or 0)
    aid = (agent_id or "").strip()
    if aid and aid not in hitters:
        if len(hitters) < _MAX_DISTINCT_HITTERS:
            hitters.append(aid)
        else:
            overflow += 1
    # 真实总数 = 集合大小 + 被截断溢出的数量（去重后不可知，故只作为下界）
    return hitters, len(hitters) + overflow


def escalation_tier(distinct_count: int) -> int | None:
    """``distinct_hitters`` 精确命中哪一档；未命中返回 ``None``。

    **只在精确相等时返回** —— 这是"越顶静默"的实现：从 5 跳到 8 时，
    ``distinct_count==5`` 已发过，``==6/7`` 不命中，``==8`` 再发一次。
    """
    ts = DISTINCT_HITTERS_THRESHOLDS
    for idx, t in enumerate(ts):
        if distinct_count == t:
            return idx
    return None


def build_org_escalation_text(
    *,
    sig: str,
    tool_name: str,
    tier_idx: int,
    distinct_count: int,
    entry_hint: str = "",
) -> str:
    """构造组织级升级正文。

    **首档轻推不点名**（对齐 DSH 的 gentle 档：只说"有人在重复撞同一堵墙、
    先分析上次结果"），后档 detailed（点名工具、人数、并指向共享条目）。
    点名是个有代价的动作 —— 首档就点名会让叶子把平台提示读成"点名批评"，
    进而不读；后档人数已经说明这不是个人问题，点名才不伤信任。
    """
    ts = DISTINCT_HITTERS_THRESHOLDS
    if tier_idx == 0:
        return (
            f"【组织级信号】本项目的 agent 们正在重复撞同一堵墙 —— "
            f"已有 {distinct_count} 个不同 agent 撞到同一个失败。"
            "（这是**团队的**问题，不是某个人的。）"
            "在重试之前，先分析上一次的结果：同一写法原样重试不会通过。"
        )
    tail = f" 共享条目: {entry_hint}" if entry_hint else ""
    if tier_idx == len(ts) - 1:
        head = (
            f"【组织级信号 · 最高档】{distinct_count} 个不同 agent 反复撞同一堵墙"
        )
    else:
        head = f"【组织级信号】{distinct_count} 个不同 agent 撞同一堵墙"
    return (
        f"{head}（工具 {tool_name}，签名 {sig[:60]}）。"
        "这已不是个别 agent 的写法问题 —— 需要有人（协调者/CEO）决定"
        "是修平台、改流程，还是把这条路彻底封掉。"
        f"单靠各自换路重试已证明无效。{tail}"
    )


async def note_distinct_hitter(
    *,
    project_id: str | None,
    signature_key: str,
    tool_name: str,
    agent_id: str,
    entry_hint: str = "",
) -> str:
    """把撞到者并入条目的 `distinct_hitters`，命中梯度则返回**升级正文**。

    返回 ``""`` 表示本次不发（首撞/未命中档/已发过该档/条目不存在）。
    升级只改 metadata，**不改动条目正文** —— 它是通知，不是内容变更。

    幂等：``metadata.org_escalated_tiers`` 记录已发过的档位（列表），
    同档只发一次（进程重启后仍成立 —— 状态在 metadata 里，不在内存）。

    best-effort：任何异常只记日志返回 ""（绝不阻断工具执行）。
    """
    sig = (signature_key or "").strip()
    aid = (agent_id or "").strip()
    if not project_id or not sig or not aid:
        return ""
    try:
        from hiveweave.services.memory import MemoryService

        memory_service = MemoryService()
        mems = await memory_service.get_project_memories(project_id)
        target = None
        for m in mems or []:
            if m.get("type") != "failure_signature":
                continue
            fl = (m.get("content") or "").split("\n", 1)[0]
            if fl.startswith("[失败签名]") and (
                f"| {sig}" in fl or sig[:48] in fl
            ):
                if not _first_line_matches_tool(fl, tool_name):
                    continue
                target = m
                break
        if target is None or not target.get("module_id"):
            # 0-4（审计 M2）：这条也是静默出口 —— 与 `known_signature_hint` 同理，
            # 未命中 = 「新签名」与「算法变更后老条目不可达」在日志上同形。
            # 只在项目里存在签名条目时留痕，且用 debug（调用频次高）。
            if target is None:
                n_entries = sum(
                    1 for _m in (mems or [])
                    if _m.get("type") == "failure_signature"
                )
                if n_entries:
                    log.debug(
                        "failure_signature.hitter_no_match",
                        n_entries=n_entries,
                        sig_prefix=sig[:48],
                    )
            return ""

        prev_meta = dict(target.get("metadata") or {})
        hitters, distinct_count = merge_distinct_hitters(prev_meta, aid)
        tier_idx = escalation_tier(distinct_count)
        already = [int(t) for t in (prev_meta.get(_ORG_ESCALATED_TIERS_KEY) or [])]
        fire = tier_idx is not None and tier_idx not in already

        metadata = dict(prev_meta)
        metadata[_HITTERS_KEY] = hitters
        metadata[_HITTERS_OVERFLOW_KEY] = max(0, distinct_count - len(hitters))
        if fire:
            metadata[_ORG_ESCALATED_TIERS_KEY] = already + [tier_idx]
            if not metadata.get(_ORG_ESCALATED_AT_KEY):
                metadata[_ORG_ESCALATED_AT_KEY] = int(time.time() * 1000)

        # 只在**有必要**时写库：撞到者已在集合里且没有新档要打 → 免写。
        _changed = (aid not in (prev_meta.get(_HITTERS_KEY) or [])) or fire
        if _changed:
            await memory_service.save_memory(
                agent_id=_SIGNATURE_WRITER,
                project_id=project_id,
                scope="project",
                content=target.get("content") or "",
                type="failure_signature",
                module_id=target.get("module_id"),
                source_agent_id=target.get("source_agent_id"),
                metadata=metadata,
            )

        if not fire or tier_idx is None:
            return ""
        log.info(
            "failure_signature.org_escalated",
            project_id=project_id,
            sig=sig[:60],
            tool=tool_name,
            tier=tier_idx,
            distinct=distinct_count,
        )
        return build_org_escalation_text(
            sig=sig,
            tool_name=tool_name,
            tier_idx=tier_idx,
            distinct_count=distinct_count,
            entry_hint=entry_hint,
        )
    except Exception as e:  # noqa: BLE001 — 升级通知 best-effort
        log.warning("failure_signature.org_escalation_failed", error=str(e))
        return ""
