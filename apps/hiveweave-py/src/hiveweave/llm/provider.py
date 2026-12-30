"""Provider factory — multi-format LLM provider support.

契约 01: LLM 流式调用 — Provider 工厂
- openai → /chat/completions + Bearer auth + SSE (data: lines)
- openai-responses → /responses + `input` + SSE response.* (protocol field; Base URL is /v1 prefix)
- anthropic → /v1/messages + x-api-key + SSE (event: + data: lines)
- google → /v1beta/models/{model}:streamGenerateContent + x-goog-api-key + SSE
- openai-compatible → same as openai (DeepSeek, Groq, TogetherAI, ...)

Architecture:
- FormatHandler (ABC) — one per API format; owns URL/headers/body/SSE parsing
- ProviderConfig — wraps a FormatHandler + model-specific settings
- ProviderFactory — creates ProviderConfig from model DB records with auto-detection

Inspired by OpenCode's Protocol/Endpoint/Auth/Framing separation
(apps/opencode/packages/llm/src/route/).
"""

from __future__ import annotations

import inspect
import json
import os
import uuid
from abc import ABC, abstractmethod
from enum import Enum
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog

from hiveweave import __version__
from hiveweave.llm.thinking import (
    apply_anthropic_thinking,
    apply_chat_thinking,
    apply_gemini_thinking,
    resolve_effort,
    resolve_thinking_format,
    thinking_enabled,
)
from hiveweave.llm.wire_endpoint import (
    PROTOCOL_ANTHROPIC,
    PROTOCOL_RESPONSES,
    split_wire_endpoint,
)

log = structlog.get_logger(__name__)

# ── API Format Enum ───────────────────────────────────────────


class ApiFormat(str, Enum):
    """Supported LLM API formats."""
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GOOGLE = "google"
    OPENAI_COMPATIBLE = "openai-compatible"
    OPENAI_RESPONSES = "openai-responses"


# ── Provider type (legacy, mapped to ApiFormat) ────────────────
ProviderType = str  # "openai" | "anthropic" | "google" | "openai-compatible" | "openai-responses"


def _api_format_to_provider_type(fmt: ApiFormat) -> ProviderType:
    """Map ApiFormat to legacy ProviderType string."""
    return fmt.value


# ── Timeout constants (contract 01) ────────────────────────────
CONNECT_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 95.0   # <= FIRST_CHUNK_TIMEOUT_S (90s) + buffer; lets httpx native timeout fire first
# Unused by build_timeout() — stream envelope lives in streamer.TOTAL_TIMEOUT_S
# (env HIVEWEAVE_STREAM_TOTAL_TIMEOUT_S). Kept only to avoid import breakages.
TOTAL_TIMEOUT_S = 300.0  # DEPRECATED: not wired into httpx; see streamer.TOTAL_TIMEOUT_S
WRITE_TIMEOUT_S = 10.0
POOL_TIMEOUT_S = 10.0


def build_timeout() -> httpx.Timeout:
    """Build three-tier timeout config."""
    return httpx.Timeout(
        connect=CONNECT_TIMEOUT_S,
        read=READ_TIMEOUT_S,
        write=WRITE_TIMEOUT_S,
        pool=POOL_TIMEOUT_S,
    )


# ── opencode Go 网关会话头 ─────────────────────────────────────
# opencode Go 网关（base_url host 为 opencode.ai，如 muse-spark 的
# https://opencode.ai/zen/go/v1）自 2026-09-07 起强制校验 x-opencode-session：
# 缺失即 400 MissingSessionID（上游灰度生效——同一配置当日上午仍 200，
# 12:21 起全量 400，TEST_DSH_47 实锤）。官方契约：每个会话带稳定 id，
# 供网关做路由与提示缓存优化（https://opencode.ai/docs/go）。
# 会话键：agent 主对话流传 agent_id（长会话稳定）；压缩/审计/视觉/探针等
# 平台一次性调用无会话主，退化为进程级稳定 UUID（重启换新，可接受）。
# 顺带按文档建议带自定义 User-Agent——通用 python-httpx UA 是其
# problem client 判定特征之一。

_OPENCODE_SESSION_HEADER = "x-opencode-session"
# 进程级兜底会话键：一次性调用共用一个稳定键，不按请求换（换太勤
# 等于告诉网关全是新会话，路由/缓存亲和全废）。
_opencode_fallback_session = str(uuid.uuid4())


def _is_opencode_gateway(base_url: str | None) -> bool:
    if not base_url:
        return False
    host = (urlparse(base_url).hostname or "").lower()
    return host == "opencode.ai" or host.endswith(".opencode.ai")


def _apply_opencode_gateway_headers(
    headers: dict[str, str], base_url: str | None, session_id: str | None
) -> None:
    """opencode Go 网关请求补会话头 + 自定义 UA；其他网关 no-op。"""
    if not _is_opencode_gateway(base_url):
        return
    headers.setdefault("User-Agent", f"hiveweave/{__version__}")
    headers[_OPENCODE_SESSION_HEADER] = (
        (session_id or "").strip() or _opencode_fallback_session
    )


# ── cache_control 断点长 TTL（批 G P1-7①，2026-09-26）─────────────
# 上游机制（pi `packages/ai/src/api/anthropic-messages.ts:70-84`，HEAD
# 2b0a123de）：``PI_CACHE_RETENTION=long`` ⇒ cache_control 带 ``ttl: "1h"``
# （原话：``cacheControl: { type: "ephemeral", ...(ttl && { ttl }) }``）。
# 本仓无 per-model compat 门控（pi 还有 ``supportsLongCacheRetention``），
# 退化为全局开关：默认开；网关对 ttl 字段不兼容时
# ``HIVEWEAVE_CACHE_CONTROL_LONG_TTL=0`` 一键回退为无 ttl 的 5min 断点。
def _anthropic_cache_control() -> dict[str, str]:
    """Anthropic cache_control 断点值（三处写入点共用，勿散写字面量）。"""
    from hiveweave.config import settings

    if getattr(settings, "cache_control_long_ttl", True):
        # 1h TTL：写入按 2× 输入价计费（Anthropic 官方口径），换
        # 「唤醒间隔 > 5min 缓存窗口」场景的前缀命中（P1-7 实测
        # >60min 命中 0.25%）。
        return {"type": "ephemeral", "ttl": "1h"}
    return {"type": "ephemeral"}


# ── Format Handler (Strategy Pattern) ──────────────────────────


class FormatHandler(ABC):
    """Abstract handler for a provider's native API format.

    Each concrete class implements the HTTP-level protocol for one
    API family (OpenAI Chat, Anthropic Messages, Google Gemini).
    Provider-level customizations (headers, fetch wrapping, model
    selection) are separate from format-level protocol differences.

    Inspired by OpenCode's Protocol abstraction.
    """

    @abstractmethod
    def build_url(self, base_url: str, model_id: str) -> str:
        """Build the full endpoint URL for a streaming request."""
        ...

    @abstractmethod
    def build_headers(self, api_key: str, model_config: dict | None = None) -> dict[str, str]:
        """Build HTTP request headers including auth."""
        ...

    @abstractmethod
    def build_body(
        self,
        messages: list[dict],
        model_id: str,
        *,
        stream: bool = True,
        temperature: float = 0.7,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int = 8192,
        tools: list[dict] | None = None,
        include_usage: bool = True,
        extra: dict[str, Any] | None = None,
        supports_thinking: bool = False,
        reasoning_effort: str | None = None,
        thinking_format: str | None = None,
        supports_prompt_cache: bool = False,
        supports_images: bool = True,
        prompt_cache_key: str | None = None,
    ) -> dict[str, Any]:
        """Build the provider-native request body.

        supports_prompt_cache: 若 True，handler 可在请求体中添加缓存断点
        （如 Anthropic 的 cache_control: {type: ephemeral}）。
        thinking_format: 思考方言；空/None 时由 supports_thinking + 协议推断。
        top_p/top_k: 可选采样参数；None = 不发（模型配置未设置时行为不变）。
        """
        ...

    @abstractmethod
    def parse_stream_chunk(self, raw_json: dict) -> list[dict]:
        """Parse a single SSE data JSON object into canonical chunks.

        Returns a list of dicts with keys like:
          {type: "text", content: str}
          {type: "reasoning", content: str}
          {type: "tool_call_delta", tool_call: {index, id, name, arguments}}
          {type: "finish", reason: str}
          {type: "error", content: str}
        """
        ...

    def normalize_tools(self, tools: list[dict]) -> list[dict]:
        """Convert OpenAI-format tools to provider-native format.

        Default: pass-through (OpenAI-compatible).
        """
        return tools

    @staticmethod
    def extract_usage(chunk: dict) -> dict | None:
        """Extract usage/token counts from a chunk. Returns None if not present."""
        return None

    @staticmethod
    def map_finish_reason(reason: str) -> str:
        """Map provider-specific finish reason → canonical."""
        return reason

    def get_default_headers(self) -> dict[str, str]:
        """Provider-specific default headers (e.g., anthropic-version)."""
        return {}

    def get_timeout(self) -> httpx.Timeout:
        """Get per-format HTTP timeout config."""
        return build_timeout()


# supports_images=False（text-only 模型）时替换图像注入的说明文案。
# 背景（TEST_YLGY 潮汐事故）：截图无条件注入主对话模型，模型只支持文本时
# 网关 400「Model only support text input」→ 连续 LLM 错误 → agent 死亡螺旋。
# 网关没有结构化「不支持图像」字段，文案匹配仍是猜 —— 剥图防死亡螺旋，
# 不点名 look_at_image / assert_visual，用哪个工具由模型自己判断。
_IMAGES_OMITTED_NOTE = (
    "[平台提示] 本回合有 {n} 张截图未注入：当前对话模型不支持图像输入"
    "（已自动降级，仅发文字）。截图文件路径仍在相关工具结果文本里。"
)

# 用户上传图（非工具截图）的未注入说明（审计 P2-3）：用户图无文件路径、
# agent 无法重截 —— 「截图路径仍在」语义不成立，user 分支按来源分流文案。
_USER_IMAGES_OMITTED_NOTE = (
    "[平台提示] 用户消息附带的 {n} 张图片因上下文预算未注入"
    "（当前对话模型不支持图像输入，已自动降级，仅发文字）；"
    "如需像素请让用户重发。"
)

# ── 图像能力负缓存（让模型自己决定）────────────────────────────
# 不再依赖人工勾选 supports_images：默认按放行，模型/网关真正返回
# 「图像不支持」类 400 时，由 streamer 标记负缓存并剥图重试一次。
# key 用真实部署身份 (base_url, model_id) 而非 DB 行 id —— 切换模型行
# 或改 model_id 时 key 变化自动重新探测，不被旧缓存锁死；同模型无论
# 用于何种用途，视觉能力都是一样的，故按模型身份键控正确。
# 进程内易失：后端重启即清空重新探测（换模型/网关异常不会永久锁死）。
_image_unsupported_cache: set[tuple[str, str]] = set()


def mark_image_unsupported(base_url: str, model_id: str) -> None:
    """记录一个模型实际不支持图像输入（首次 400 后由 streamer 调用）。"""
    _image_unsupported_cache.add((_norm_image_key(base_url), model_id))


def is_image_supported(base_url: str | None, model_id: str) -> bool:
    """默认放行；仅当(真实身份)已被 400 证明不支持图像时才返回 False。"""
    if not base_url:
        return True
    return (_norm_image_key(base_url), model_id) not in _image_unsupported_cache


def _norm_image_key(base_url: str) -> str:
    """探测与标记统一归一化 base_url，避免与 ProviderConfig 的 rstrip 不一致
    （带尾斜杠的 base_url 若不归一，负缓存永远不命中 → 每轮重复 400+剥图）。"""
    return base_url.strip().rstrip("/")


# 能力拒绝（模型不能读图），不是载荷错误（坏 base64 / 超大图 / 非法 image_url）。
# 宁漏剥、不把多模态模型打成纯文本。无结构化字段，这仍是高精短语匹配。
_IMAGE_CAPABILITY_DENIAL_PHRASES: tuple[str, ...] = (
    "only support text input",
    "only supports text input",
    "supports text only",
    "support text input only",
    "text-only model",
    "text only model",
    "does not support images",
    "doesn't support images",
    "does not support image input",
    "doesn't support image input",
    "image input is not supported",
    "does not support vision",
    "doesn't support vision",
    "not a multimodal",
    "not multimodal",
    "no image support",
)


def _looks_like_image_unsupported_error(text: str) -> bool:
    """True only for capability-denial 400 copy, not arbitrary image errors."""
    low = (text or "").lower()
    return any(p in low for p in _IMAGE_CAPABILITY_DENIAL_PHRASES)


# ── OpenAI Chat Handler ────────────────────────────────────────


class OpenAIHandler(FormatHandler):
    """OpenAI /chat/completions format.

    Used by: OpenAI, and (via OpenAICompatibleHandler) DeepSeek,
    Groq, TogetherAI, Cerebras, Fireworks, DeepInfra, xAI, etc.
    """

    def build_url(self, base_url: str, model_id: str) -> str:
        # Prefix only — leftover /chat/completions (or /responses) is stripped.
        prefix, _ = split_wire_endpoint(base_url)
        return f"{prefix}/chat/completions"

    def build_headers(self, api_key: str, model_config: dict | None = None) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

    def build_body(
        self,
        messages: list[dict],
        model_id: str,
        *,
        stream: bool = True,
        temperature: float = 0.7,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int = 8192,
        tools: list[dict] | None = None,
        include_usage: bool = True,
        extra: dict[str, Any] | None = None,
        supports_thinking: bool = False,
        reasoning_effort: str | None = None,
        thinking_format: str | None = None,
        supports_prompt_cache: bool = False,
        supports_images: bool = True,
        prompt_cache_key: str | None = None,
    ) -> dict[str, Any]:
        # OpenAI 用隐式 prefix caching，不接受 inline cache_control markers。
        # supports_prompt_cache 参数在此为 no-op，仅为统一接口签名。
        # Expand internal ``images`` payloads into multimodal content parts —
        # tool role cannot carry images on OpenAI, so we append a user turn.
        # supports_images=False 时改为文字占位（见 _IMAGES_OMITTED_NOTE）。
        normalized = self._normalize_messages_with_images(
            messages, supports_images=supports_images
        )
        fmt = resolve_thinking_format(
            thinking_format,
            supports_thinking=supports_thinking,
            protocol="openai-compatible",
        )
        effort = resolve_effort(reasoning_effort, fmt)
        body: dict[str, Any] = {
            "model": model_id,
            "messages": normalized,
            "stream": stream,
            "temperature": temperature,
        }
        if top_p is not None:
            body["top_p"] = top_p
        if top_k is not None:
            # 兼容网关（OpenRouter/国产系）普遍认 top_k；官方 OpenAI 不认
            # 会显式 400 —— 用户显式配置即随用户，不设不发。
            body["top_k"] = top_k

        # max_tokens: reasoning models use full cap, others capped at 32k.
        # P1-3: hard cap at 128K for ALL models — many API endpoints reject
        # values above this (e.g. "expected <= 128000, but got 384000").
        # Model configs may store theoretical maximums (384K) that exceed
        # the actual endpoint limit; we cap here to prevent first-turn 400s.
        global_cap = 32_000
        _MAX_OUTPUT_HARD_CAP = 128_000
        if thinking_enabled(fmt) and max_tokens > 0:
            body["max_tokens"] = min(max_tokens, _MAX_OUTPUT_HARD_CAP)
        else:
            body["max_tokens"] = min(max_tokens or global_cap, global_cap)

        if stream and include_usage:
            body["stream_options"] = {"include_usage": True}

        apply_chat_thinking(body, fmt, effort, max_tokens=int(body["max_tokens"]))

        if tools:
            body["tools"] = tools

        if (
            prompt_cache_key
            and os.environ.get("HIVEWEAVE_PROMPT_CACHE_KEY", "1").strip().lower()
            not in ("0", "false", "off")
        ):
            body["prompt_cache_key"] = str(prompt_cache_key).strip()

        if extra:
            body.update(extra)

        return body

    def parse_stream_chunk(self, raw_json: dict) -> list[dict]:
        """Parse OpenAI-format SSE chunk into canonical chunks."""
        # Check for __done__ sentinel (set by parse_sse)
        if raw_json.get("__done__"):
            return []

        # Error response
        if "error" in raw_json and isinstance(raw_json["error"], dict):
            msg = raw_json["error"].get("message") or str(raw_json["error"])
            return [{"type": "error", "content": msg}]

        choices = raw_json.get("choices")
        if not choices or not isinstance(choices, list):
            return []

        choice = choices[0]
        if not isinstance(choice, dict):
            return []

        delta = choice.get("delta") or {}
        finish_reason = choice.get("finish_reason")

        chunks: list[dict] = []

        # Reasoning content
        reasoning_text = _extract_reasoning(delta)
        if reasoning_text:
            chunks.append({"type": "reasoning", "content": reasoning_text})

        # Text content
        text_content = _extract_text_content(delta.get("content"))
        if text_content:
            chunks.append({"type": "text", "content": text_content})

        # Tool calls
        tool_calls_raw = delta.get("tool_calls")
        if isinstance(tool_calls_raw, list) and tool_calls_raw:
            for tc in tool_calls_raw:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                chunks.append({
                    "type": "tool_call_delta",
                    "tool_call": {
                        "index": tc.get("index", 0),
                        "id": tc.get("id"),
                        "name": fn.get("name") or tc.get("name"),
                        "arguments": fn.get("arguments") or tc.get("arguments") or "",
                    },
                })

        # Finish reason
        if finish_reason is not None and finish_reason != "null":
            chunks.append({"type": "finish", "reason": finish_reason})

        return chunks

    @staticmethod
    def _normalize_messages_with_images(
        messages: list[dict], *, supports_images: bool = True
    ) -> list[dict]:
        """Convert HiveWeave ``images`` fields into OpenAI multimodal parts.

        - user + images → content array (text + image_url)
        - tool + images → tool text only during the contiguous tool block;
          **one** trailing user turn with all collected images is appended
          after the block (never interrupt ``assistant → tool → tool`` pairing —
          inserting user mid-block causes Ark/OpenAI 400s).
        - ``supports_images=False``（text-only 模型）：剥离全部图像，
          改写为 _IMAGES_OMITTED_NOTE 文字指引，避免网关 400 死亡螺旋。
        """
        from hiveweave.services.vision import openai_image_parts

        out: list[dict] = []
        pending_images: list[dict] = []

        def _flush_tool_images() -> None:
            if not pending_images:
                return
            if not supports_images:
                dropped = len(pending_images)
                pending_images.clear()
                out.append({
                    "role": "user",
                    "content": _IMAGES_OMITTED_NOTE.format(n=dropped),
                })
                return
            img_parts = openai_image_parts(pending_images)
            pending_images.clear()
            if not img_parts:
                return
            out.append({
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "[Screenshot pixels attached.]",
                    },
                    *img_parts,
                ],
            })

        for msg in messages:
            if not isinstance(msg, dict):
                _flush_tool_images()
                out.append(msg)
                continue
            images = msg.get("images") or []
            role = msg.get("role", "")

            if role == "tool":
                # 白名单键（F8 复审 2026-08-30）：tool_msg 组包时携带的
                # blocked/runner_failed/command_failed 只是 tool_loop 内部
                # 归因的侧信道（_round_fact_flags 用），**绝不能进 LLM
                # 请求体** —— 严格网关对 tool 消息 schema 校验，未知键可能
                # 整包 400（gateway-tool-id-400 先例）。只保留 OpenAI 兼容
                # 通道要求的角色契约三键；images 在下方转 pending。
                cleaned = {
                    "role": role,
                    "content": msg.get("content", ""),
                    "tool_call_id": msg.get("tool_call_id", ""),
                }
                out.append(cleaned)
                if isinstance(images, list):
                    for img in images:
                        if isinstance(img, dict) and img.get("data"):
                            pending_images.append(img)
                continue

            # Non-tool: close any open tool block before emitting
            _flush_tool_images()

            if not images:
                if "images" in msg:
                    cleaned = {k: v for k, v in msg.items() if k != "images"}
                    out.append(cleaned)
                else:
                    out.append(msg)
                continue

            if role == "user" and not supports_images:
                # text-only 模型：剥图留文 + 指引（非 user 角色走下方静默剥图）。
                # 用户上传图无文件路径、无法重截 → 用 user 专属文案（审计 P2-3）。
                cleaned = {k: v for k, v in msg.items() if k != "images"}
                note = _USER_IMAGES_OMITTED_NOTE.format(n=len(images))
                text = msg.get("content") or ""
                if isinstance(text, str):
                    cleaned["content"] = (text + "\n\n" + note) if text else note
                out.append(cleaned)
                continue

            img_parts = openai_image_parts(
                images if isinstance(images, list) else []
            )
            if role == "user":
                text = msg.get("content") or ""
                parts: list[dict] = []
                if isinstance(text, list):
                    parts.extend(text)
                elif text:
                    parts.append({"type": "text", "text": str(text)})
                parts.extend(img_parts)
                if not parts:
                    parts.append({"type": "text", "text": ""})
                cleaned = {
                    k: v for k, v in msg.items()
                    if k not in ("images", "content")
                }
                cleaned["content"] = parts
                out.append(cleaned)
            else:
                cleaned = {k: v for k, v in msg.items() if k != "images"}
                out.append(cleaned)

        _flush_tool_images()
        return out

    @staticmethod
    def extract_usage(chunk: dict) -> dict | None:
        u = chunk.get("usage")
        if not u:
            return None
        from hiveweave.llm.util import openai_wire_cache_read, usage_int

        if not isinstance(u, dict):
            return None
        # Omit absent keys so a later sparse usage chunk cannot wipe cache/input.
        out: dict = {}
        if "prompt_tokens" in u:
            out["input"] = usage_int(u.get("prompt_tokens"))
        if "completion_tokens" in u:
            out["output"] = usage_int(u.get("completion_tokens"))
        if "input" in out or "output" in out:
            out["total"] = out.get("input", 0) + out.get("output", 0)
        details = u.get("prompt_tokens_details")
        has_cache = (
            (isinstance(details, dict) and "cached_tokens" in details)
            or "prompt_cache_hit_tokens" in u
            or "cache_read" in u
            or "cached" in u
        )
        if has_cache:
            cache_read = openai_wire_cache_read(u)
            out["cache_read"] = cache_read
            out["prompt_cache_hit_tokens"] = cache_read
        if "prompt_cache_miss_tokens" in u:
            miss = usage_int(u.get("prompt_cache_miss_tokens"))
            out["prompt_cache_miss_tokens"] = miss
            # P1-1c (m03, ref pi openai-completions.ts & cache-stats.ts):
            # DeepSeek prompt_cache_miss_tokens is the uncached input bucket
            # (prompt = hit + miss), NOT a separate Anthropic-style
            # cache_creation write bucket. normalize_usage maps ds_miss into
            # input_tokens; duplicating it into cache_creation double-counted
            # 88,420 tokens across verifier rows and masked creation_unreported=1.
        return out or None


def _anthropic_usage_fields(u: dict) -> dict:
    """Map Anthropic usage JSON to canonical keys; omit wire-absent fields.

    message_delta often sends output-only usage. Defaulting missing cache/input
    to 0 would wipe values merged from message_start.
    """
    from hiveweave.llm.util import usage_int

    if not isinstance(u, dict):
        return {}
    out: dict = {}
    if "input_tokens" in u:
        out["input"] = usage_int(u.get("input_tokens"))
    if "output_tokens" in u:
        out["output"] = usage_int(u.get("output_tokens"))
    if "cache_creation_input_tokens" in u:
        out["cache_creation"] = usage_int(u.get("cache_creation_input_tokens"))
    if "cache_read_input_tokens" in u:
        out["cache_read"] = usage_int(u.get("cache_read_input_tokens"))
    if "input" in out or "output" in out:
        out["total"] = out.get("input", 0) + out.get("output", 0)
    return out


# ── Anthropic Messages Handler ─────────────────────────────────


class AnthropicHandler(FormatHandler):
    """Anthropic /v1/messages format.

    Key differences from OpenAI:
    - Endpoint: POST /v1/messages (not /chat/completions)
    - Auth: x-api-key header (not Bearer)
    - Body: system as top-level array, messages with content blocks,
      tools with input_schema (not function.parameters)
    - SSE: Named event types (event: message_start, event: content_block_delta, ...)
    - Finish reasons: end_turn/stop_sequence → stop, max_tokens → length,
      tool_use → tool-calls
    """

    def build_url(self, base_url: str, model_id: str) -> str:
        prefix, _ = split_wire_endpoint(base_url)
        base = prefix.rstrip("/")
        if base.endswith("/v1"):
            return f"{base}/messages"
        return f"{base}/v1/messages"

    def build_headers(self, api_key: str, model_config: dict | None = None) -> dict[str, str]:
        # LongCat and most Anthropic-compatible proxies use Bearer auth.
        # Official Anthropic API uses x-api-key; we include both for max compatibility.
        return {
            "Authorization": f"Bearer {api_key}",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

    def get_default_headers(self) -> dict[str, str]:
        """Anthropic-specific default headers (applied on top of auth headers)."""
        return {
            "anthropic-version": "2023-06-01",
        }

    def build_body(
        self,
        messages: list[dict],
        model_id: str,
        *,
        stream: bool = True,
        temperature: float = 0.7,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int = 8192,
        tools: list[dict] | None = None,
        include_usage: bool = True,
        extra: dict[str, Any] | None = None,
        supports_thinking: bool = False,
        reasoning_effort: str | None = None,
        thinking_format: str | None = None,
        supports_prompt_cache: bool = False,
        supports_images: bool = True,
        prompt_cache_key: str | None = None,
    ) -> dict[str, Any]:
        """Build Anthropic-format request body.

        Converts OpenAI-format messages to Anthropic content blocks:
        - system messages → top-level "system" array
        - user messages → role: "user" with content blocks
        - assistant messages → role: "assistant" with content blocks + tool_use
        - tool messages → role: "user" with tool_result blocks

        Prompt caching (supports_prompt_cache=True):
        参考 opencode cache-policy.ts 的 auto 策略，在 3 个位置注入
        cache_control: {type: "ephemeral"} 断点：
        1. 最后一个 tool 定义（缓存 tools schema）
        2. 最后一个 system block（缓存 system prompt）
        3. 最后一条 user 消息的最后一个 text block（缓存到当前轮次前缀）

        Anthropic 最多 4 个断点，3 个 auto 断点在安全范围内。
        tool loop 中前缀不变，每轮都能命中缓存，显著降低 token 成本和延迟。
        """
        system_blocks: list[dict] = []
        anthropic_messages: list[dict] = []

        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")

            if role == "system":
                system_blocks.append({"type": "text", "text": str(content)})
            elif role == "user":
                blocks = self._user_content_blocks(msg, supports_images=supports_images)
                anthropic_messages.append({"role": "user", "content": blocks})
            elif role == "assistant":
                blocks = self._assistant_content_blocks(msg)
                anthropic_messages.append({"role": "assistant", "content": blocks})
            elif role == "tool":
                # Tool results → role: "user" with tool_result block.
                # When images are present, put text+image inside tool_result
                # content (Anthropic multimodal tool_result) so the model
                # sees screenshot pixels in the same turn.
                tool_call_id = msg.get("tool_call_id", "")
                result_content = str(content)
                images = msg.get("images") or []
                img_blocks: list[dict] = []
                if supports_images:
                    from hiveweave.services.vision import anthropic_image_blocks

                    img_blocks = anthropic_image_blocks(
                        images if isinstance(images, list) else []
                    )
                elif images:
                    # text-only 模型：剥图，tool_result 文本中补指引。
                    result_content += "\n\n" + _IMAGES_OMITTED_NOTE.format(n=len(images))
                if img_blocks:
                    tool_content: str | list = [
                        {"type": "text", "text": result_content},
                        *img_blocks,
                    ]
                else:
                    tool_content = result_content
                anthropic_messages.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": tool_call_id,
                        "content": tool_content,
                    }],
                })

        # Prompt cache 断点注入（参考 opencode cache-policy.ts auto 策略）
        # 仅标记 system_blocks 和 anthropic_messages；tools 在 normalize_tools 后单独标记
        if supports_prompt_cache:
            self._apply_cache_breakpoints(system_blocks, anthropic_messages)

        body: dict[str, Any] = {
            "model": model_id,
            "messages": anthropic_messages,
            "stream": stream,
            "max_tokens": max_tokens,
        }

        if system_blocks:
            body["system"] = system_blocks

        if temperature is not None:
            body["temperature"] = temperature
        if top_p is not None:
            body["top_p"] = top_p
        if top_k is not None:
            # 扩展思考激活时由 apply_anthropic_thinking 统一剥离（互斥约束）。
            body["top_k"] = top_k

        if tools:
            body["tools"] = self.normalize_tools(tools)
            # 标记最后一个 tool 的 cache_control（缓存 tools schema）
            if supports_prompt_cache and body["tools"]:
                body["tools"][-1]["cache_control"] = _anthropic_cache_control()

        # Thinking support — dialect first-class; empty effort still enables
        # (ModelConfigPage used to omit effort and this branch never fired).
        fmt = resolve_thinking_format(
            thinking_format,
            supports_thinking=supports_thinking,
            protocol="anthropic",
        )
        apply_anthropic_thinking(
            body, fmt, resolve_effort(reasoning_effort, fmt),
            max_tokens=max_tokens,
        )

        if extra:
            body.update(extra)

        return body

    def _user_content_blocks(
        self, msg: dict, *, supports_images: bool = True
    ) -> list[dict]:
        """Build Anthropic content blocks for a user message."""
        content = msg.get("content", "")
        blocks: list[dict] = []

        # Images (if present; text-only 模型剥图并补文字指引)
        raw_images = msg.get("images") or []
        images = raw_images if supports_images else []
        if raw_images and not supports_images:
            # 用户上传图 → user 专属文案（无路径/无法重截，审计 P2-3）。
            blocks.append({
                "type": "text",
                "text": _USER_IMAGES_OMITTED_NOTE.format(n=len(raw_images)),
            })
        for img in images:
            if isinstance(img, dict):
                blocks.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img.get("media_type", "image/png"),
                        "data": img.get("data", ""),
                    },
                })

        # Text content
        if content:
            blocks.append({"type": "text", "text": str(content)})

        if not blocks:
            blocks.append({"type": "text", "text": ""})
        return blocks

    def _assistant_content_blocks(self, msg: dict) -> list[dict]:
        """Build Anthropic content blocks for an assistant message."""
        blocks: list[dict] = []
        content = msg.get("content", "")

        # Text content
        if content:
            blocks.append({"type": "text", "text": str(content)})

        # Reasoning/thinking (if present)
        reasoning = msg.get("reasoning_content") or msg.get("thinking")
        if reasoning:
            blocks.append({"type": "thinking", "thinking": str(reasoning)})

        # Tool calls
        tool_calls = msg.get("tool_calls") or []
        for tc in tool_calls:
            fn = tc.get("function") or {}
            blocks.append({
                "type": "tool_use",
                "id": tc.get("id", ""),
                "name": fn.get("name", tc.get("name", "")),
                "input": _parse_json_args(fn.get("arguments", tc.get("arguments", "{}"))),
            })

        if not blocks:
            blocks.append({"type": "text", "text": ""})
        return blocks

    @staticmethod
    def _apply_cache_breakpoints(
        system_blocks: list[dict],
        anthropic_messages: list[dict],
    ) -> None:
        """注入 prompt cache 断点（参考 opencode cache-policy.ts auto 策略）。

        在 2 个位置标记 cache_control: {type: "ephemeral"}：
        1. 最后一个 system block — 缓存 system prompt（身份/上下文/技能摘要）
        2. 最后一条 user 消息的最后一个 text block — 缓存到当前轮次前缀

        tools 的断点在 build_body 中 normalize_tools 后单独标记（第 3 个断点）。
        共 3 个断点，在 Anthropic 4 断点上限内。

        设计依据：HiveWeave tool loop 中，每轮 LLM 请求的前缀（system +
        history + 最新 user）不变，只有尾部追加 assistant+tool_result。
        缓存这个前缀让每轮都命中 cache_read，大幅降低 token 成本和延迟。
        """
        # 断点 1: 最后一个 system block
        if system_blocks:
            last_system = system_blocks[-1]
            if "cache_control" not in last_system:
                last_system["cache_control"] = _anthropic_cache_control()

        # 断点 2: 最后一条 user 消息的最后一个 text block
        # 逆序找最后一条 user 消息
        for msg in reversed(anthropic_messages):
            if msg.get("role") != "user":
                continue
            blocks = msg.get("content")
            if not isinstance(blocks, list) or not blocks:
                break
            # 优先标记最后一个 text block，没有则标记最后一个 block
            text_idx = -1
            for i in range(len(blocks) - 1, -1, -1):
                if isinstance(blocks[i], dict) and blocks[i].get("type") == "text":
                    text_idx = i
                    break
            mark_idx = text_idx if text_idx >= 0 else len(blocks) - 1
            target = blocks[mark_idx]
            if isinstance(target, dict) and "cache_control" not in target:
                target["cache_control"] = _anthropic_cache_control()
            break  # 只标记最后一条 user 消息

    def normalize_tools(self, tools: list[dict]) -> list[dict]:
        """Convert OpenAI tool format to Anthropic tool format.

        OpenAI: {type: "function", function: {name, description, parameters, strict?}}
        Anthropic: {name, description, input_schema, strict?}
        """
        result = []
        for tool in tools:
            fn = tool.get("function") or tool
            item: dict[str, Any] = {
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
            }
            strict_val = fn.get("strict") if fn.get("strict") is not None else tool.get("strict")
            if strict_val is not None:
                item["strict"] = strict_val
            result.append(item)
        return result

    def parse_stream_chunk(self, raw_json: dict) -> list[dict]:
        """Parse Anthropic-format SSE event into canonical chunks.

        Anthropic SSE uses typed events:
        - message_start → extract initial usage
        - content_block_start → detect block type (text/tool_use/thinking)
        - content_block_delta → extract text_delta/thinking_delta/input_json_delta
        - content_block_stop → end of content block
        - message_delta → extract stop_reason + final usage
        - message_stop → stream complete
        - error → error event
        """
        event_type = raw_json.get("type", "")
        chunks: list[dict] = []

        if event_type == "message_start":
            # Initial usage estimate
            msg = raw_json.get("message", {})
            u = msg.get("usage", {})
            fields = _anthropic_usage_fields(u)
            if fields:
                chunks.append({"type": "usage", "usage": fields})

        elif event_type == "content_block_start":
            block = raw_json.get("content_block", {})
            block_type = block.get("type", "")
            idx = raw_json.get("index", 0)

            if block_type == "tool_use":
                chunks.append({
                    "type": "tool_call_start",
                    "tool_call": {
                        "index": idx,
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "arguments": "",
                    },
                })
            elif block_type == "thinking":
                chunks.append({
                    "type": "thinking_start",
                    "index": idx,
                })
            elif block_type == "server_tool_use":
                chunks.append({
                    "type": "tool_call_delta",
                    "tool_call": {
                        "index": idx,
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                    },
                })
            elif block_type == "text":
                # text block start — nothing to emit, deltas will follow
                pass

        elif event_type == "content_block_delta":
            delta = raw_json.get("delta", {})
            delta_type = delta.get("type", "")
            idx = raw_json.get("index", 0)

            if delta_type == "text_delta":
                text = delta.get("text", "")
                if text:
                    chunks.append({"type": "text", "content": text})
            elif delta_type == "thinking_delta":
                thinking = delta.get("thinking", "")
                if thinking:
                    chunks.append({"type": "reasoning", "content": thinking})
            elif delta_type == "signature_delta":
                # 批次 D：Anthropic thinking signature 持久化——附加到
                # reasoning chunk 元数据供保存（Claude 扩展思考+多轮
                # tool-use 要求 thinking 块+signature 原样回传验签）。
                sig = delta.get("signature", "") or delta.get("text", "")
                if sig:
                    chunks.append({
                        "type": "reasoning_signature",
                        "content": sig,
                    })
            elif delta_type == "input_json_delta":
                partial = delta.get("partial_json", "")
                if partial:
                    chunks.append({
                        "type": "tool_call_delta",
                        "tool_call": {
                            "index": idx,
                            "id": None,
                            "name": None,
                            "arguments": partial,
                        },
                    })

        elif event_type == "content_block_stop":
            idx = raw_json.get("index", 0)
            block = raw_json.get("content_block")
            is_incomplete = bool(
                raw_json.get("incomplete") is True
                or (isinstance(block, dict) and block.get("incomplete") is True)
            )
            if is_incomplete:
                # opencode 132d6f2c8: incomplete: true 块直接标记废弃，
                # 消费侧丢弃对应 index 的工具增量，不送 JSON 解析。
                chunks.append({
                    "type": "tool_call_incomplete",
                    "index": idx,
                })
            else:
                chunks.append({
                    "type": "tool_call_end",
                    "index": idx,
                })

        elif event_type == "message_delta":
            delta = raw_json.get("delta", {})
            stop_reason = delta.get("stop_reason", "")
            chunks.append({
                "type": "finish",
                "reason": self.map_finish_reason(stop_reason),
            })
            u = raw_json.get("usage", {})
            fields = _anthropic_usage_fields(u)
            if fields:
                chunks.append({"type": "usage", "usage": fields})

        elif event_type == "message_stop":
            chunks.append({"type": "message_stop"})

        elif event_type == "error":
            err = raw_json.get("error", {})
            chunks.append({
                "type": "error",
                "content": f"{err.get('type', 'unknown')}: {err.get('message', str(err))}",
            })

        elif event_type == "ping":
            # Anthropic keepalive — ignore
            pass

        return chunks

    @staticmethod
    def extract_usage(chunk: dict) -> dict | None:
        """提取 usage，含 prompt cache 命中统计。

        Anthropic 在 usage 中返回 cache 字段：
        - cache_creation_input_tokens: 写入缓存的 token 数（计费 1.25x）
        - cache_read_input_tokens: 命中缓存的 token 数（计费 0.1x）
        参考 opencode anthropic-messages.ts mapUsage。
        """
        u = chunk.get("usage")
        fields = _anthropic_usage_fields(u) if u else {}
        if fields:
            return fields
        msg = chunk.get("message") or {}
        u2 = msg.get("usage") if isinstance(msg, dict) else None
        fields = _anthropic_usage_fields(u2) if u2 else {}
        return fields or None

    @staticmethod
    def map_finish_reason(reason: str) -> str:
        mapping = {
            "end_turn": "stop",
            "stop_sequence": "stop",
            # P0-3 (opencode 132d6f2c8): pause_turn 严禁映射为 stop ——
            # 否则会误过 tool finalization 白名单并执行未完成工具调用。
            "pause_turn": "pause_turn",
            "max_tokens": "length",
            "tool_use": "tool_calls",
            "refusal": "content_filter",
            "guardrail_intervened": "content_filter",
            "schema_enforcement_failed": "schema_enforcement_failed",
        }
        return mapping.get(reason, reason)


# ── Google Gemini Handler ──────────────────────────────────────


class GoogleHandler(FormatHandler):
    """Google Gemini generateContent format.

    Key differences from OpenAI:
    - Endpoint: POST /v1beta/models/{model}:streamGenerateContent?alt=sse
    - Auth: x-goog-api-key header (or ?key= query param for AI Studio)
    - Body: contents[] with parts[], systemInstruction separate, generationConfig
    - SSE: Standard data: lines (like OpenAI) but no [DONE] sentinel
    - Roles: "user" and "model" (not "assistant")
    - Tool calls: functionCall/functionResponse in parts
    - Reasoning: thought: true flag on text parts
    """

    def build_url(self, base_url: str, model_id: str) -> str:
        prefix, _ = split_wire_endpoint(base_url)
        base = prefix.rstrip("/")
        return f"{base}/models/{model_id}:streamGenerateContent?alt=sse"

    def build_headers(self, api_key: str, model_config: dict | None = None) -> dict[str, str]:
        return {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

    def build_body(
        self,
        messages: list[dict],
        model_id: str,
        *,
        stream: bool = True,
        temperature: float = 0.7,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int = 8192,
        tools: list[dict] | None = None,
        include_usage: bool = True,
        extra: dict[str, Any] | None = None,
        supports_thinking: bool = False,
        reasoning_effort: str | None = None,
        thinking_format: str | None = None,
        supports_prompt_cache: bool = False,
        supports_images: bool = True,
        prompt_cache_key: str | None = None,
    ) -> dict[str, Any]:
        """Build Google Gemini-format request body.

        Converts OpenAI-format messages to Gemini contents + systemInstruction.
        Gemini 用隐式缓存 + out-of-band CachedContent，不接受 inline cache markers，
        supports_prompt_cache 参数在此为 no-op。
        """
        contents: list[dict] = []
        system_instruction: dict | None = None

        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")

            if role == "system":
                system_instruction = {
                    "parts": [{"text": str(content)}],
                }
            elif role == "user":
                parts = self._user_parts(msg, supports_images=supports_images)
                contents.append({"role": "user", "parts": parts})
            elif role == "assistant":
                parts = self._model_parts(msg)
                contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                # Tool results → functionResponse in user turn; attach
                # screenshot inlineData parts when present.
                tool_name = "unknown"
                from hiveweave.services.vision import gemini_image_parts

                parts = [{
                    "functionResponse": {
                        "name": tool_name,
                        "response": {"content": str(content)},
                    },
                }]
                images = msg.get("images") or []
                if supports_images:
                    parts.extend(
                        gemini_image_parts(images if isinstance(images, list) else [])
                    )
                elif images:
                    # text-only 模型：剥图，补文字指引。
                    parts.append({"text": _IMAGES_OMITTED_NOTE.format(n=len(images))})
                contents.append({
                    "role": "user",
                    "parts": parts,
                })

        generation_config: dict[str, Any] = {
            "maxOutputTokens": max_tokens,
            "temperature": temperature,
        }
        if top_p is not None:
            generation_config["topP"] = top_p
        if top_k is not None:
            generation_config["topK"] = top_k

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }

        if system_instruction:
            body["systemInstruction"] = system_instruction

        if tools:
            body["tools"] = self.normalize_tools(tools)

        # Thinking config
        fmt = resolve_thinking_format(
            thinking_format,
            supports_thinking=supports_thinking,
            protocol="google",
        )
        apply_gemini_thinking(
            body,
            fmt,
            resolve_effort(reasoning_effort, fmt),
            max_tokens=max_tokens,
        )

        if extra:
            body.update(extra)

        return body

    def _user_parts(
        self, msg: dict, *, supports_images: bool = True
    ) -> list[dict]:
        """Build Gemini parts for a user message."""
        content = msg.get("content", "")
        parts: list[dict] = []

        # Images（text-only 模型剥图并补文字指引）
        raw_images = msg.get("images") or []
        images = raw_images if supports_images else []
        if raw_images and not supports_images:
            # 用户上传图 → user 专属文案（无路径/无法重截，审计 P2-3）。
            parts.append({"text": _USER_IMAGES_OMITTED_NOTE.format(n=len(raw_images))})
        for img in images:
            if isinstance(img, dict):
                parts.append({
                    "inlineData": {
                        "mimeType": img.get("media_type", "image/png"),
                        "data": img.get("data", ""),
                    },
                })

        if content:
            parts.append({"text": str(content)})

        if not parts:
            parts.append({"text": ""})
        return parts

    def _model_parts(self, msg: dict) -> list[dict]:
        """Build Gemini parts for a model (assistant) message."""
        parts: list[dict] = []
        content = msg.get("content", "")

        # Text content
        if content:
            parts.append({"text": str(content)})

        # Tool calls → functionCall parts
        tool_calls = msg.get("tool_calls") or []
        for tc in tool_calls:
            fn = tc.get("function") or {}
            args = _parse_json_args(fn.get("arguments", tc.get("arguments", "{}")))
            parts.append({
                "functionCall": {
                    "name": fn.get("name", tc.get("name", "")),
                    "args": args,
                },
            })

        if not parts:
            parts.append({"text": ""})
        return parts

    def normalize_tools(self, tools: list[dict]) -> list[dict]:
        """Convert OpenAI tool format to Google Gemini format.

        OpenAI: {type: "function", function: {name, description, parameters}}
        Google: {functionDeclarations: [{name, description, parameters}]}
        """
        declarations = []
        for tool in tools:
            fn = tool.get("function") or tool
            declarations.append({
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
            })
        return [{"functionDeclarations": declarations}]

    def parse_stream_chunk(self, raw_json: dict) -> list[dict]:
        """Parse Google Gemini-format SSE chunk into canonical chunks.

        Gemini returns SSE data: lines like OpenAI, but with different JSON shape:
        {candidates: [{content: {parts: [{text, thought, functionCall}], role}, finishReason, ...}], usageMetadata: {...}}
        """
        chunks: list[dict] = []

        # Error check
        if "error" in raw_json:
            err = raw_json["error"]
            msg = err.get("message", str(err))
            return [{"type": "error", "content": msg}]

        candidates = raw_json.get("candidates") or []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue

            content = candidate.get("content") or {}
            parts = content.get("parts") or []

            for part in parts:
                if not isinstance(part, dict):
                    continue

                # Text (may have thought flag)
                text = part.get("text", "")
                if text:
                    if part.get("thought"):
                        chunks.append({"type": "reasoning", "content": text})
                    else:
                        chunks.append({"type": "text", "content": text})

                # Function call
                fn_call = part.get("functionCall")
                if fn_call:
                    chunks.append({
                        "type": "tool_call_delta",
                        "tool_call": {
                            "index": 0,
                            "id": fn_call.get("name", ""),  # Gemini doesn't have tool_call_id
                            "name": fn_call.get("name", ""),
                            "arguments": json.dumps(fn_call.get("args", {}), ensure_ascii=False),
                        },
                    })

            finish_reason = candidate.get("finishReason")
            if finish_reason:
                chunks.append({
                    "type": "finish",
                    "reason": self.map_finish_reason(finish_reason),
                })

        # Usage
        usage = raw_json.get("usageMetadata")
        if usage:
            from hiveweave.llm.util import usage_int

            usage_out = {
                "input": usage_int(usage.get("promptTokenCount")),
                "output": usage_int(usage.get("candidatesTokenCount")),
                "total": usage_int(usage.get("totalTokenCount")),
                "thoughts": usage_int(usage.get("thoughtsTokenCount")),
            }
            if "cachedContentTokenCount" in usage:
                cache_read = usage_int(usage.get("cachedContentTokenCount"))
                usage_out["cached"] = cache_read
                usage_out["cache_read"] = cache_read
            chunks.append({"type": "usage", "usage": usage_out})

        return chunks

    @staticmethod
    def extract_usage(chunk: dict) -> dict | None:
        u = chunk.get("usageMetadata")
        if not u:
            return None
        from hiveweave.llm.util import usage_int

        prompt = usage_int(u.get("promptTokenCount"))
        output = usage_int(u.get("candidatesTokenCount"))
        total = usage_int(u.get("totalTokenCount")) or (prompt + output)
        out = {
            "input": prompt,
            "output": output,
            "total": total,
        }
        if "cachedContentTokenCount" in u:
            cache_read = usage_int(u.get("cachedContentTokenCount"))
            out["cache_read"] = cache_read
            out["cached"] = cache_read
        return out

    @staticmethod
    def map_finish_reason(reason: str) -> str:
        mapping = {
            "STOP": "stop",
            "MAX_TOKENS": "length",
            "SAFETY": "content_filter",
            "RECITATION": "content_filter",
            "IMAGE_SAFETY": "content_filter",
            "BLOCKLIST": "content_filter",
            "PROHIBITED_CONTENT": "content_filter",
            "SPII": "content_filter",
            "MALFORMED_FUNCTION_CALL": "error",
        }
        return mapping.get(reason, reason)


# ── OpenAI-Compatible Handler ──────────────────────────────────


class OpenAICompatibleHandler(OpenAIHandler):
    """OpenAI-compatible format (DeepSeek, Groq, TogetherAI, etc.).

    Same as OpenAI Chat format — no changes needed.
    """

    pass


# ── Format Handler Registry ────────────────────────────────────

FORMAT_HANDLERS: dict[ApiFormat, FormatHandler] = {
    ApiFormat.OPENAI: OpenAIHandler(),
    ApiFormat.ANTHROPIC: AnthropicHandler(),
    ApiFormat.GOOGLE: GoogleHandler(),
    ApiFormat.OPENAI_COMPATIBLE: OpenAICompatibleHandler(),
}


# ── ProviderConfig ─────────────────────────────────────────────


class ProviderConfig:
    """Provider configuration wrapping a format handler + model settings.

    Encapsulates base_url, api_key, model_name + format-specific handler.
    """

    def __init__(
        self,
        api_format: ApiFormat,
        base_url: str,
        api_key: str,
        model_name: str,
        context_window: int = 128_000,
        max_output_tokens: int = 8_192,
        supports_thinking: bool = False,
        reasoning_effort: str | None = None,
        thinking_format: str | None = None,
        temperature: float = 0.7,
        top_p: float | None = None,
        top_k: int | None = None,
        handler: FormatHandler | None = None,
        extra_headers: dict[str, str] | None = None,
        supports_prompt_cache: bool = False,
        supports_images: bool = True,
    ) -> None:
        self.api_format = api_format
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_name = model_name
        self.context_window = context_window
        self.max_output_tokens = max_output_tokens
        self.supports_thinking = supports_thinking
        self.thinking_format = thinking_format or ""

        # 物理不变量 fail-fast：输出预算 >= 窗口在物理上不可能（输入零空间）。
        # 治本：非法配置在 ProviderConfig 构造时就拒绝，不让非法对象被创建出来
        # 流入 streamer。正常情况下检测层 + 存储层已拦住，这里是最后防线——
        # 一旦触发说明 DB 里有脏数据（如手动 SQL 改坏），应立即暴露而非静默运行。
        if self.max_output_tokens >= self.context_window:
            raise ValueError(
                f"Invalid ProviderConfig: max_output_tokens "
                f"({self.max_output_tokens:,}) >= context_window "
                f"({self.context_window:,}). 输出预算吃掉整个窗口，"
                f"输入零空间，物理不可能。请修复模型配置。"
            )

        self.reasoning_effort = reasoning_effort
        self.temperature = temperature
        # 可选采样参数：None = 模型配置未设置 → 请求体不带（行为不变）
        self.top_p = top_p
        self.top_k = top_k
        if handler is not None:
            self._handler = handler
        elif api_format == ApiFormat.OPENAI_RESPONSES:
            from hiveweave.llm.openai_responses import OpenAIResponsesHandler

            existing = FORMAT_HANDLERS.get(ApiFormat.OPENAI_RESPONSES)
            if existing is None:
                existing = OpenAIResponsesHandler()
                FORMAT_HANDLERS[ApiFormat.OPENAI_RESPONSES] = existing
            self._handler = existing
        else:
            self._handler = FORMAT_HANDLERS.get(
                api_format, OpenAICompatibleHandler()
            )
        self._extra_headers = extra_headers or {}
        # Prompt cache 支持：仅 Anthropic 格式有效（OpenAI/Gemini 用隐式缓存）
        # 参考 opencode RESPECTS_INLINE_HINTS = {"anthropic-messages", "bedrock-converse"}
        self.supports_prompt_cache = supports_prompt_cache and api_format == ApiFormat.ANTHROPIC
        # text-only 模型（supports_images=False）→ 请求构建时剥离截图注入，
        # 避免网关 400「Model only support text input」死亡螺旋。
        self.supports_images = supports_images

    @property
    def provider_type(self) -> str:
        return self.api_format.value

    @property
    def handler(self) -> FormatHandler:
        return self._handler

    # ── Delegated methods ──────────────────────────────────────

    def build_url(self) -> str:
        return self._handler.build_url(self.base_url, self.model_name)

    def build_headers(self, session_id: str | None = None) -> dict[str, str]:
        headers = self._handler.build_headers(self.api_key)
        # Merge in default format headers (e.g., anthropic-version)
        defaults = self._handler.get_default_headers()
        for k, v in defaults.items():
            if k not in headers:
                headers[k] = v
        # Merge in extra headers from model config
        headers.update(self._extra_headers)
        # opencode Go 网关：补 x-opencode-session + 自定义 UA（其余网关 no-op）
        _apply_opencode_gateway_headers(headers, self.base_url, session_id)
        return headers

    def build_body(
        self,
        messages: list[dict],
        *,
        stream: bool = True,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        include_usage: bool = True,
        extra: dict[str, Any] | None = None,
        prompt_cache_key: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        # P0-3 (pi 0f4cef67b): 已命中 strict-tool 拒收的会话单向闩锁降级为
        # 非 strict，避免跨轮次反复撞 400 或开关 strict 破坏 prompt cache。
        effective_tools = tools
        if effective_tools and prompt_cache_key:
            from hiveweave.llm.strict_tool_latch import (
                is_strict_tools_rejected,
                strip_strict_from_tools,
            )

            if is_strict_tools_rejected(prompt_cache_key):
                effective_tools = strip_strict_from_tools(effective_tools)
        return self._handler.build_body(
            messages=messages,
            model_id=self.model_name,
            stream=stream,
            temperature=temperature if temperature is not None else self.temperature,
            top_p=self.top_p,
            top_k=self.top_k,
            max_tokens=max_tokens if max_tokens is not None else self.max_output_tokens,
            tools=effective_tools,
            include_usage=include_usage,
            extra=extra,
            supports_thinking=self.supports_thinking,
            reasoning_effort=(
                reasoning_effort
                if reasoning_effort is not None
                else self.reasoning_effort
            ),
            thinking_format=self.thinking_format,
            supports_prompt_cache=self.supports_prompt_cache,
            supports_images=self.supports_images,
            prompt_cache_key=prompt_cache_key,
        )

    def parse_stream_chunk(self, raw_json: dict) -> list[dict]:
        """Parse a raw SSE JSON object into canonical chunks using the format handler."""
        return self._handler.parse_stream_chunk(raw_json)

    def extract_usage(self, chunk: dict) -> dict | None:
        """Extract usage (含 cache 命中统计) from a chunk using the format handler."""
        return self._handler.extract_usage(chunk)

    def build_client(self) -> httpx.AsyncClient:
        timeout = self._handler.get_timeout()
        return httpx.AsyncClient(timeout=timeout)

    def __repr__(self) -> str:
        return (
            f"ProviderConfig(format={self.api_format.value!r}, "
            f"model={self.model_name!r}, "
            f"base_url={self.base_url!r})"
        )


def build_body_compat(
    provider: Any,
    *,
    prompt_cache_key: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Call provider.build_body, forwarding prompt_cache_key only if its signature accepts it."""
    fn = provider.build_body
    if prompt_cache_key:
        try:
            params = inspect.signature(fn).parameters
            if "prompt_cache_key" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                kwargs["prompt_cache_key"] = prompt_cache_key
        except (TypeError, ValueError) as exc:
            log.debug("build_body_signature_inspect_failed", error=str(exc))
    return fn(**kwargs)


# ── ProviderFactory ────────────────────────────────────────────


def _opt_float(value: Any) -> float | None:
    """可选数值容错转换：None/空串/非法 → None（不发），不抛异常。

    与 temperature 的 or-回退防御对齐；脏数据（手工 SQL/旧客户端）不该
    让 streamer 主链路在 ProviderConfig 构造处崩掉整轮 agent 回合。
    """
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        log.warning("sampling_param_dirty_value", kind="float", value=repr(value))
        return None


def _opt_int(value: Any) -> int | None:
    """同 _opt_float，整数版。"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        log.warning("sampling_param_dirty_value", kind="int", value=repr(value))
        return None


class ProviderFactory:
    """Factory to create ProviderConfig from model DB records.

    Auto-detects API format from base_url + model_id patterns
    (inspired by OpenCode's provider type inference).
    """

    def create(self, model_config: dict) -> ProviderConfig:
        """Create a ProviderConfig from a model DB record.

        Args:
            model_config: dict from ModelService.get() with keys:
                id, name, model_id, base_url, api_key, context_window,
                max_output_tokens, supports_thinking, thinking_format,
                default_reasoning_effort,
                temperature, provider_type (optional override)

        Returns:
            ProviderConfig instance

        Raises:
            ValueError: base_url or api_key is empty
        """
        base_url = (model_config.get("base_url") or "").strip()
        api_key = model_config.get("api_key") or ""
        model_name = model_config.get("model_id") or model_config.get("model") or ""

        if not base_url or not api_key:
            raise ValueError(
                f"Invalid model config: base_url={base_url!r}, "
                f"api_key={'***' if api_key else 'empty'}, "
                f"model_name={model_name!r}"
            )

        # Detect format: explicit provider_type takes priority, then auto-detect
        api_format = self._detect_format(model_config)

        # Prompt cache: Anthropic 格式默认开启（5min cache 写 1.25x，读 0.1x，
        # 单次复用即回本）。可被 model_config.supports_prompt_cache 显式关闭。
        # 参考 opencode: undefined → auto（默认开启）
        if "supports_prompt_cache" in model_config:
            supports_cache = bool(model_config["supports_prompt_cache"])
        else:
            supports_cache = api_format == ApiFormat.ANTHROPIC

        # 对齐 opencode：不预判、不用 supports_images 配置标志剥图。
        # 默认放行所有模型带图，能不能读图由上游真实 400 + 负缓存自判定
        # （防误标纯文本时静默剥图）。负缓存按 (base_url, model_name) 键控、进程内易失。
        auto_images = is_image_supported(base_url, model_name)

        # 可选采样参数：显式 None 判断（0 也是合法值，不能用 or 短路）；
        # 容错转换防脏数据炸 streamer 主链路（见 _opt_float）
        top_p = _opt_float(model_config.get("top_p"))
        top_k = _opt_int(model_config.get("top_k"))

        return ProviderConfig(
            api_format=api_format,
            base_url=base_url,
            api_key=api_key,
            model_name=model_name,
            context_window=int(model_config.get("context_window") or 128_000),
            max_output_tokens=int(model_config.get("max_output_tokens") or 8_192),
            supports_thinking=bool(model_config.get("supports_thinking", False)),
            thinking_format=model_config.get("thinking_format") or "",
            reasoning_effort=model_config.get("default_reasoning_effort"),
            temperature=float(model_config.get("temperature") or 0.7),
            top_p=top_p,
            top_k=top_k,
            supports_prompt_cache=supports_cache,
            supports_images=auto_images,
        )

    def _detect_format(self, model_config: dict) -> ApiFormat:
        """Detect API format from model config.

        Priority:
        1. Leftover ``/responses`` / ``/messages`` on old rows, only when the
           stored label is empty or generic Chat (``openai-compatible`` /
           ``openai``). Not a model-id allowlist.
        2. Explicit ``provider_type`` / ``provider`` (empty is not explicit).
        3. base_url domain patterns
        4. model_id prefix patterns
        5. Default: openai-compatible
        """
        raw_url = model_config.get("base_url") or ""
        base_url = raw_url.lower()
        model_id = (
            model_config.get("model_id") or model_config.get("model") or ""
        ).lower()
        _, inferred = split_wire_endpoint(raw_url)
        explicit = (
            model_config.get("provider_type") or model_config.get("provider") or ""
        ).lower().strip()
        # Leftover /responses or /messages only overrides a generic Chat label
        # (old rows). Explicit anthropic/google/openai-responses wins.
        generic_chat = explicit in ("", "openai-compatible", "openai")
        if inferred == PROTOCOL_RESPONSES and generic_chat:
            return ApiFormat.OPENAI_RESPONSES
        if inferred == PROTOCOL_ANTHROPIC and generic_chat:
            return ApiFormat.ANTHROPIC

        if explicit:
            try:
                return ApiFormat(explicit)
            except ValueError:
                pass

        # 3. base_url domain patterns
        if "api.anthropic.com" in base_url or "anthropic.com/v1/messages" in base_url:
            return ApiFormat.ANTHROPIC
        if "api.longcat.chat/anthropic" in base_url:
            return ApiFormat.ANTHROPIC
        if "openrouter.ai/api/v1" in base_url and (
            "claude" in model_id or "anthropic" in model_id
        ):
            return ApiFormat.ANTHROPIC

        if "generativelanguage.googleapis.com" in base_url:
            return ApiFormat.GOOGLE
        if "aiplatform.googleapis.com" in base_url:
            return ApiFormat.GOOGLE
        if "openrouter.ai/api/v1" in base_url and "gemini" in model_id:
            return ApiFormat.GOOGLE

        if "api.openai.com" in base_url:
            return ApiFormat.OPENAI

        # 4. model_id prefix patterns
        if model_id.startswith("claude-"):
            return ApiFormat.ANTHROPIC
        if model_id.startswith("gemini-"):
            return ApiFormat.GOOGLE
        if model_id.startswith(("gpt-", "o1", "o3", "o4")):
            return ApiFormat.OPENAI

        # 5. Default: OpenAI-compatible (DeepSeek, Groq, TogetherAI, ...)
        return ApiFormat.OPENAI_COMPATIBLE

    def create_from_name(
        self,
        provider: str,
        base_url: str,
        api_key: str,
        model_name: str,
        **kwargs: Any,
    ) -> ProviderConfig:
        """Create ProviderConfig directly from parameters (for tests)."""
        try:
            api_format = ApiFormat(provider.lower().strip())
        except ValueError:
            api_format = ApiFormat.OPENAI_COMPATIBLE

        return ProviderConfig(
            api_format=api_format,
            base_url=base_url,
            api_key=api_key,
            model_name=model_name,
            **kwargs,
        )


# ── Module-level singleton ─────────────────────────────────────

provider_factory = ProviderFactory()


# ── SSE parsing helpers (reused across handlers) ───────────────


def _extract_reasoning(delta: dict) -> str | None:
    """Extract reasoning/thinking content from delta (multi-field-name compatible)."""
    for key in ("reasoning_content", "reasoning", "thinking", "thinking_content"):
        val = delta.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _extract_text_content(content: Any) -> str | None:
    """Extract text content, supporting string and array-of-blocks formats."""
    if isinstance(content, str) and content:
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text") or ""
                if t:
                    texts.append(t)
        if texts:
            return "".join(texts)
    return None


def _parse_json_args(args: Any) -> dict:
    """Parse JSON arguments, handling both string and dict inputs."""
    if isinstance(args, dict):
        return args
    if isinstance(args, str) and args.strip():
        import json as _json
        try:
            return _json.loads(args)
        except (_json.JSONDecodeError, TypeError):
            return {}
    return {}
