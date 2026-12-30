"""项目规范（L2）—— schema v1 + 校验器 + 三层指纹.

## 为什么需要它

平台不可能认识所有项目类型（Godot / UE / 网站 / 第 100 种）。硬编码「每类
项目一套门禁」= N 类型 × M 规则的分支爆炸。这里把「项目边界」变成**声明式
数据**，门禁只读数据：

    SKILL（软指导） → project-profile.json（声明式策略） → 平台 5 类原语（硬门禁）

## 三层状态与指纹

- **kernel**：代码与不可覆盖的不变量（写守卫 fail-closed / dismiss 先停后裁 /
  交付态终止）。版本 = ``KERNEL_VERSION``，只能随平台发布变。
- **baseline**：默认 profile（本文件 ``DEFAULT_PROFILE``）。指纹 = 规范 JSON 哈希。
- **project env**：项目仓的 ``.hiveweave/project-profile.json``。指纹 = 合并后
  有效策略的规范 JSON 哈希（``env_hash``）。

任何一次门禁判定都能回答「这条规则来自哪一层、哪个版本」——这是排查
「为什么这个项目和上个项目行为不一样」的唯一可靠依据。

## 本版做到的 / 没做的

- 做到：加载、schema 校验、路径安全、命令白名单、**产物 glob 不得命中
  git 跟踪文件**（P1 的核心安全校验）、三层指纹。
- 没做（下一刀）：CEO 的 propose/apply 工具、DB 缓存、门禁实际消费本策略。
  本模块是**纯函数 + 只读加载**，不接线，不改变任何现有行为。

## 安全口径

profile 在仓库里、agent 可能改到，因此当**不可信输入**处理：

1. 未知键只告警、不生效；类型错误一律 error；
2. 路径必须是仓库内相对路径（拒绝绝对路径、``..``）；
3. 命令只认平台登记表 ``HOOK_COMMANDS`` 的 id，绝不执行 profile 里的自由文本；
4. ``artifacts`` 命中任何 ``git ls-files`` 路径即 error —— 否则 CEO 把
   ``src/**`` 声明成「产物」就能让源码改动不进 checkpoint/merge；
   跟踪列表取不到且 artifacts 非空 ⇒ 同样 error（证明不了就不放行）。
"""
from __future__ import annotations

import copy
import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

# ── 版本 ────────────────────────────────────────────────────

#: 内核版本：门禁原语集合变化时由平台 bump（profile 不能覆盖）
KERNEL_VERSION = "2026-11-03"

#: schema 版本：字段语义变化时 bump；profile 必须显式声明
PROFILE_SCHEMA_VERSION = 1

#: profile 在项目仓内的位置（随仓版本化，可被 review）
PROFILE_RELPATH = ".hiveweave/project-profile.json"

# ── 默认 / 基线 ─────────────────────────────────────────────

DEFAULT_PROFILE: dict = {
    "schema_version": PROFILE_SCHEMA_VERSION,
    "type": "custom",
    "artifacts": [],
    "single_writer": [],
    "binary_merge_reject": [],
    "hooks": {"prewarm": [], "cleanup": []},
    "verify": [],
    "skills": [],
}

_TOP_KEYS = frozenset(DEFAULT_PROFILE)
_LIST_FIELDS = ("artifacts", "single_writer", "verify", "skills")

#: 平台登记的命令模板 —— profile 只允许引用 id，不允许自由文本。
#: ``{project}`` 由执行侧替换成项目根；执行必须走沙箱（下一刀接线）。
HOOK_COMMANDS: dict[str, str] = {
    "godot.import": "godot --headless --path {project} --import",
    "godot.check": "godot --headless --path {project} --quit",
    "node.build": "npm run build",
    "node.test": "npm test -- --run",
    "python.pytest": "python -m pytest -q",
}

#: 已知项目类型的**建议**模板（仅作为 CEO 的起点，不自动生效）。
#: 产物路径必须与 .gitignore 一致；校验器会用 git ls-files 兜底。
PROFILE_TEMPLATES: dict[str, dict] = {
    "godot": {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "type": "godot",
        "artifacts": [".godot/", "build/", "export/"],
        "single_writer": ["scenes/**", "assets/**"],
        "binary_merge_reject": [".png", ".jpg", ".ogg", ".glb"],
        "hooks": {"prewarm": ["godot.import"],
                  "cleanup": ["godot.check"]},
        "verify": ["godot.check"],
        "skills": [".hiveweave/skills/godot/SKILL.md"],
    },
    "custom": copy.deepcopy(DEFAULT_PROFILE),
}


# ── 数据结构 ────────────────────────────────────────────────


@dataclass(frozen=True)
class ProfileIssue:
    level: str          # "error" | "warning"
    code: str
    field: str
    message: str


@dataclass
class ProfileValidation:
    ok: bool
    profile: dict
    errors: list[ProfileIssue] = field(default_factory=list)
    warnings: list[ProfileIssue] = field(default_factory=list)
    kernel_version: str = KERNEL_VERSION
    baseline_hash: str = ""
    env_hash: str = ""
    artifacts_verified: bool = False
    ignored_keys: list[str] = field(default_factory=list)

    @property
    def layers(self) -> dict:
        return {
            "kernel_version": self.kernel_version,
            "baseline_hash": self.baseline_hash,
            "env_hash": self.env_hash,
        }


# ── 工具函数 ────────────────────────────────────────────────


def _canonical_hash(value: object) -> str:
    raw = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


BASELINE_HASH = _canonical_hash(DEFAULT_PROFILE)


def normalize_relpath(value: object) -> str | None:
    """仓库内相对路径归一化；非法（绝对/穿越/空）返回 None。"""
    if not isinstance(value, str):
        return None
    p = value.strip().replace("\\", "/")
    if not p or p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        return None
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if not parts:
        return None
    if any(x == ".." for x in parts):
        return None
    return "/".join(parts)


def normalize_pattern(value: object) -> str | None:
    """目录语义的 glob 归一化：``src/`` ⇒ ``src/**``（否则只匹配目录名本身）。

    用户写 ``src/`` 的意图是「src 下所有文件」，归一化若把尾斜杠丢掉，
    ``src/`` 会退化成「只匹配名为 src 的文件」——P1 校验就会漏掉源码。
    """
    if not isinstance(value, str):
        return None
    is_dir = value.strip().endswith(("/", "\\"))
    rel = normalize_relpath(value)
    if rel is None:
        return None
    if is_dir and not rel.endswith("/**"):
        rel = f"{rel}/**"
    return rel


def glob_to_regex(pattern: str, *, ignore_case: bool = False) -> re.Pattern:
    """根锚定 glob → 正则（``**`` 跨目录，``*`` 不跨）。

    ⚠ 不是完整 gitignore 语义（不含斜杠的模式在这里是根锚定，gitignore 是
    任意层级）。校验侧用 ``dir_prefix`` + ``ignore_case`` 做**超集匹配**，
    保证「校验器比执行器更宽」——假阳性只是多报错，假阴性会漏掉源码。
    """
    pat = pattern.strip().replace("\\", "/")
    if pat.endswith("/"):
        pat += "**"
    out = ["^"]
    i = 0
    while i < len(pat):
        ch = pat[i]
        if ch == "*":
            if i + 1 < len(pat) and pat[i + 1] == "*":
                # `**/` 匹配零或多层目录；裸 `**` 匹配任意字符
                if i + 2 < len(pat) and pat[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out), re.IGNORECASE if ignore_case else 0)


def path_matches(
    path: str,
    patterns: list[str],
    *,
    dir_prefix: bool = False,
    ignore_case: bool = False,
) -> bool:
    """路径是否命中任一模式。

    ``dir_prefix``: 无通配符的模式同时按「目录前缀」匹配（``src`` 命中
    ``src/a.py``）。校验 P1 必须开——``git ls-files`` 只出文件，若只做整串
    匹配，``artifacts: ["src"]`` 会漏掉整棵子树。
    ``ignore_case``: 两侧统一折叠大小写。Windows 文件系统大小写不敏感，
    ``SRC/**`` 在执行侧照样命中 ``src/``，所以校验必须同样宽。
    """
    p = path.strip().replace("\\", "/")
    for pat in patterns:
        if glob_to_regex(pat, ignore_case=ignore_case).match(p):
            return True
        if dir_prefix and not any(ch in pat for ch in "*?["):
            base = pat.rstrip("/")
            cmp_p, cmp_b = (p.lower(), base.lower()) if ignore_case else (p, base)
            if cmp_p == cmp_b or cmp_p.startswith(cmp_b + "/"):
                return True
    return False


def load_tracked_paths(workspace_path: str) -> list[str] | None:
    """``git ls-files`` 全量列表；失败返回 None（调用方按证明不了处理）。

    #19（2026-11-05）：改走**接了信任锚**的同步入口。此前这里直接起 git，
    平台 git 会读 agent 可写的 `<wt>/.git` / `commondir`；两个静态守卫
    （spawn 漏斗 / git 落点）都把它列为违规。
    注：`_git_sync` 用 `errors="replace"` 解码并 `.strip()`，与原先的
    surrogateescape 略有差异；`-z` 的 NUL 分隔不受 strip 影响，非 UTF-8
    文件名会被替换字符代替（本函数用于路径白名单匹配，可接受）。
    """
    from hiveweave.services.git_worktree.git_cmd import _git_sync

    ok, out = _git_sync(
        ["ls-files", "-z"],
        cwd=str(workspace_path),
        project_root=str(workspace_path),
        timeout=60,
    )
    if not ok:
        return None
    return [p for p in out.split("\x00") if p]


# ── 校验 ────────────────────────────────────────────────────


def validate_profile(
    raw: object,
    *,
    tracked_paths: list[str] | None = None,
) -> ProfileValidation:
    """校验并合并 profile；返回有效策略 + 三层指纹。

    ``tracked_paths``: ``git ls-files`` 结果。``artifacts`` 非空时必须提供，
    否则 ``artifacts_verified=False`` 且记 error（证明不了就不放行）。
    """
    errors: list[ProfileIssue] = []
    warnings: list[ProfileIssue] = []
    ignored_keys: list[str] = []

    def err(code: str, field_: str, msg: str) -> None:
        errors.append(ProfileIssue("error", code, field_, msg))

    def warn(code: str, field_: str, msg: str) -> None:
        warnings.append(ProfileIssue("warning", code, field_, msg))

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        err("not_object", "", "profile 必须是 JSON object")
        raw = {}

    for key in raw:
        if key in _TOP_KEYS:
            continue
        skey = str(key)
        close = difflib.get_close_matches(
            skey, sorted(_TOP_KEYS), n=1, cutoff=0.8
        )
        if close:
            # 拼错一个字母 = 规则静默不生效，比未知键更危险（CEO 是机器写手，
            # 这是高频事件）⇒ 直接 error，不降级成警告。
            err("likely_typo", skey,
                f"未知键 {skey!r}，是否想写 {close[0]!r}？拼写错误会让该规则"
                "静默失效")
        else:
            warn("unknown_key", skey, f"未知键 {skey!r} 已忽略（不生效）")
            ignored_keys.append(skey)

    sv: object
    if "schema_version" not in raw:
        # 空 profile 用基线默认值；非空 profile 必须显式声明版本，
        # 否则「旧版本 profile 被当成新版本用」无法识别。
        if raw:
            err("schema_version", "schema_version",
                "非空 profile 必须显式声明 schema_version")
        sv = PROFILE_SCHEMA_VERSION
    else:
        sv = raw.get("schema_version")
    if sv != PROFILE_SCHEMA_VERSION:
        err("schema_version", "schema_version",
            f"不支持的 schema_version={sv!r}，当前只认 {PROFILE_SCHEMA_VERSION}")

    ptype = raw.get("type", "custom")
    ptype_norm = ptype.strip().lower() if isinstance(ptype, str) else ""
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", ptype_norm):
        err("type", "type",
            "type 必须是 1–64 位小写字母/数字/下划线/连字符")
        ptype_norm = "custom"

    merged: dict = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "type": ptype_norm,
        "artifacts": list(DEFAULT_PROFILE["artifacts"]),
        "single_writer": list(DEFAULT_PROFILE["single_writer"]),
        "binary_merge_reject": list(DEFAULT_PROFILE["binary_merge_reject"]),
        "hooks": {"prewarm": [], "cleanup": []},
        "verify": list(DEFAULT_PROFILE["verify"]),
        "skills": list(DEFAULT_PROFILE["skills"]),
    }

    for fname in _LIST_FIELDS:
        if fname not in raw:
            continue
        value = raw[fname]
        if not isinstance(value, list):
            err("not_list", fname, f"{fname} 必须是数组")
            continue
        cleaned: list[str] = []
        for item in value:
            if fname == "skills":
                rel = normalize_relpath(item)
                if rel is None:
                    err("bad_path", fname, f"skills 含非法路径: {item!r}")
                    continue
                cleaned.append(rel)
            elif fname == "verify":
                if not isinstance(item, str) or item not in HOOK_COMMANDS:
                    err("unknown_command", fname,
                        f"verify 只接受平台登记的命令 id，收到 {item!r}")
                    continue
                cleaned.append(item)
            else:
                rel = normalize_pattern(item)
                if rel is None:
                    err("bad_path", fname, f"{fname} 含非法路径: {item!r}")
                    continue
                cleaned.append(rel)
        if fname in ("artifacts", "single_writer", "skills"):
            # 顺序无语义 ⇒ 排序去重，避免同一策略两种写法产生两个 env_hash
            merged[fname] = sorted(set(cleaned))
        else:
            merged[fname] = list(dict.fromkeys(cleaned))

    # binary_merge_reject：扩展名必须带点、小写
    if "binary_merge_reject" in raw:
        raw_ext = raw["binary_merge_reject"]
        if not isinstance(raw_ext, list):
            err("not_list", "binary_merge_reject",
                "binary_merge_reject 必须是数组")
        else:
            exts: list[str] = []
            for item in raw_ext:
                if not isinstance(item, str) or not re.fullmatch(
                    r"\.[A-Za-z0-9_+-]+", item.strip()
                ):
                    err("bad_extension", "binary_merge_reject",
                        f"扩展名必须以 . 开头且只含字母数字: {item!r}")
                    continue
                exts.append(item.strip().lower())
            merged["binary_merge_reject"] = exts

    # hooks：只认注册表 id
    if "hooks" in raw:
        raw_hooks = raw["hooks"]
        if not isinstance(raw_hooks, dict):
            err("not_object", "hooks", "hooks 必须是 object")
        else:
            for phase in raw_hooks:
                if phase not in ("prewarm", "cleanup"):
                    warn("unknown_hook_phase", "hooks",
                         f"未知 hook 阶段 {phase!r} 已忽略")
                    continue
                ids = raw_hooks[phase]
                if not isinstance(ids, list):
                    err("not_list", f"hooks.{phase}",
                        f"hooks.{phase} 必须是数组")
                    continue
                valid: list[str] = []
                for cid in ids:
                    if not isinstance(cid, str) or cid not in HOOK_COMMANDS:
                        err("unknown_command", f"hooks.{phase}",
                            f"只接受平台登记的命令 id，收到 {cid!r}")
                        continue
                    valid.append(cid)
                merged["hooks"][phase] = valid

    # P1 核心校验：产物 glob 不得命中已跟踪文件
    artifacts_verified = False
    if merged["artifacts"]:
        if tracked_paths is None:
            err("tracked_unavailable", "artifacts",
                "无法读取 git ls-files，不能证明 artifacts 不含源码；"
                "先修好仓库或清空 artifacts")
        else:
            artifacts_verified = True
            hits: list[str] = []
            for path in tracked_paths:
                # 超集匹配：目录前缀 + 忽略大小写（Windows 语义）
                if path_matches(
                    path, merged["artifacts"],
                    dir_prefix=True, ignore_case=True,
                ):
                    hits.append(path)
                    if len(hits) >= 5:
                        break
            if hits:
                err("artifact_tracked", "artifacts",
                    "artifacts 命中了已跟踪文件（会把源码排除出 checkpoint/"
                    f"merge）: {', '.join(hits)}")

    ok = not errors
    # 失败时也返回合并结果，便于调用方诊断「哪条规则被拒」
    effective = merged
    return ProfileValidation(
        ok=ok,
        profile=effective,
        errors=errors,
        warnings=warnings,
        kernel_version=KERNEL_VERSION,
        baseline_hash=BASELINE_HASH,
        env_hash=_canonical_hash(effective),
        artifacts_verified=artifacts_verified,
        ignored_keys=ignored_keys,
    )


def load_profile(workspace_path: str) -> ProfileValidation:
    """从项目仓读取并校验 profile（不存在 ⇒ baseline 默认值）。"""
    path = Path(workspace_path) / PROFILE_RELPATH
    raw: object = {}
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return ProfileValidation(
            ok=False,
            profile=copy.deepcopy(DEFAULT_PROFILE),
            errors=[ProfileIssue(
                "error", "unreadable", "", f"读取 profile 失败: {exc}"
            )],
            kernel_version=KERNEL_VERSION,
            baseline_hash=BASELINE_HASH,
            env_hash=_canonical_hash(DEFAULT_PROFILE),
        )
    tracked = load_tracked_paths(workspace_path)
    return validate_profile(raw, tracked_paths=tracked)
