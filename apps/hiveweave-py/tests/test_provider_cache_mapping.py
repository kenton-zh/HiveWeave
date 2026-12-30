"""P1-1c (m03): DeepSeek prompt_cache_miss_tokens must NOT double-count into cache_creation.

DeepSeek semantics: prompt_tokens = prompt_cache_hit_tokens (cache_read)
+ prompt_cache_miss_tokens (uncached input). There is no third Anthropic-style
cache_creation bucket. Mapping ds_miss into both input_tokens and
cache_creation_tokens double-counted 88,420 tokens across verifier rows in m03
and masked creation_unreported=1.
"""

from __future__ import annotations

from hiveweave.llm.provider import OpenAIHandler
from hiveweave.llm.util import normalize_usage


def test_deepseek_cache_miss_not_duplicated_into_cache_creation():
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "prompt_cache_hit_tokens": 800,
        "prompt_cache_miss_tokens": 200,
    }
    out = OpenAIHandler.extract_usage({"usage": usage})
    assert out is not None
    assert out["cache_read"] == 800
    assert out["prompt_cache_miss_tokens"] == 200
    assert "cache_creation" not in out

    norm = normalize_usage(out, "openai-compatible")
    assert norm is not None
    assert norm["input"] == 200
    assert norm["cache_read"] == 800
    assert norm["cache_creation"] == 0
    assert norm["cache_creation_reported"] == 0
    assert norm["total"] == 300
    assert norm["input"] + norm["cache_read"] + norm["cache_creation"] == 1000


def test_all_miss_stays_in_input_without_cache_creation_double_count():
    usage = {
        "prompt_tokens": 500,
        "completion_tokens": 50,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 500,
    }
    out = OpenAIHandler.extract_usage({"usage": usage})
    assert out is not None
    assert out["cache_read"] == 0
    assert out["prompt_cache_miss_tokens"] == 500
    assert "cache_creation" not in out

    norm = normalize_usage(out, "openai-compatible")
    assert norm is not None
    assert norm["input"] == 500
    assert norm["cache_creation"] == 0
    assert norm["cache_creation_reported"] == 0
    assert norm["total"] == 550


def test_absent_miss_keeps_openai_shape():
    """纯 OpenAI 形态（无 DeepSeek 字段）不受影响。"""
    usage = {
        "prompt_tokens": 300,
        "completion_tokens": 30,
        "prompt_tokens_details": {"cached_tokens": 120},
    }
    out = OpenAIHandler.extract_usage({"usage": usage})
    assert out is not None
    assert out["cache_read"] == 120
    assert "cache_creation" not in out
