"""Tool executor layer (contract 02).

Exports:
    ToolExecutor — main dispatcher with permission gating + output truncation
    Tool functions for direct invocation (used by ToolExecutor internally):
        execute_bash, execute_run_command
        read_file, write_file, list_files
        apply_patch
        execute_grep
        execute_websearch
        execute_review (run_code_review / run_security_audit /
                        run_test_review / run_perf_audit / run_full_review)
        execute_question
        execute_todowrite
"""

from hiveweave.tools.bash import (
    execute_bash,
    execute_run_command,
    check_self_destructive,
)
from hiveweave.tools.executor import ToolExecutor
from hiveweave.tools.file import read_file, write_file, list_files
from hiveweave.tools.grep import execute_grep
from hiveweave.tools.patch import apply_patch
from hiveweave.tools.question import (
    execute_question,
    resolve_question,
)
from hiveweave.tools.review import (
    execute_review,
    run_code_review,
    run_security_audit,
    run_test_review,
    run_perf_audit,
    run_full_review,
    ReviewLLMCallback,
)
from hiveweave.tools.todowrite import execute_todowrite
from hiveweave.tools.websearch import execute_websearch
from hiveweave.tools.calculator import execute_calculate

# Import tool registration modules to trigger @tool decorators
import hiveweave.tools.file_mgmt  # noqa: F401 — registers delete_file, move_file, etc.
import hiveweave.tools.orchestration_tools  # noqa: F401 — registers messaging, charter, memory, alarm
import hiveweave.tools.org_tools  # noqa: F401 — registers hire_agent, dismiss_agent, skills, etc.
import hiveweave.tools.task_tools  # noqa: F401 — registers dispatch/submit/waive/cancel/…
import hiveweave.tools.misc_tools  # noqa: F401 — registers git_worktree, legacy tasks, webfetch, etc.
import hiveweave.tools.patch_delivery  # noqa: F401 — registers deliver_patch (F12 cross-repo channel)
import hiveweave.tools.turn_tools  # noqa: F401 — commit_turn, defer_task_advance, ask/notify
import hiveweave.tools.wait_tools  # noqa: F401 — T16 auto: wait_on（唯一合法中途挂起；legacy 执行面拒绝）
import hiveweave.tools.dev_server_tools  # noqa: F401 — start/stop/lookup_dev_server
import hiveweave.tools.browse_tools  # noqa: F401 — browse (agent-browser Chromium CLI)
import hiveweave.tools.game_qa_tools  # noqa: F401 — game_run_case (H5 harness)
import hiveweave.tools.vision_tools  # noqa: F401 — look_at_image (帮你看图片)
import hiveweave.tools.image_gen_tools  # noqa: F401 — generate_image (Seedream)
import hiveweave.tools.subagent  # noqa: F401 — registers spawn_subagent
import hiveweave.tools.job_tools  # noqa: F401 — registers job_kill
import hiveweave.tools.code_audit  # noqa: F401 — registers request_code_audit
import hiveweave.tools.python_script  # noqa: F401 — registers python_script (E11)
import hiveweave.tools.smoke_tools  # noqa: F401 — registers run_smoke (交付级冒烟预跑通道)
import hiveweave.tools.acceptance_tools  # noqa: F401
import hiveweave.tools.workspace_policy_tools  # noqa: F401
import hiveweave.tools.workspace_files  # noqa: F401
import hiveweave.tools.meeting_tools  # noqa: F401 — registers start_team_meeting/speak_in_meeting/continue/conclude
import hiveweave.tools.expert  # noqa: F401 — registers consult_expert (P4 expert tier escalation)
import hiveweave.tools.verifier_tools  # noqa: F401 — registers run_verifier / reply_verifier (MAIN ephemeral verifier)
from hiveweave.tools.base import _TOOL_REGISTRY, list_tool_names  # noqa: F401
from hiveweave.tools.pipeline import ToolContext  # noqa: F401

__all__ = [
    # Executor
    "ToolExecutor",
    # Bash
    "execute_bash",
    "execute_run_command",
    "check_self_destructive",
    # File
    "read_file",
    "write_file",
    "list_files",
    # Patch
    "apply_patch",
    # Grep
    "execute_grep",
    # Websearch
    "execute_websearch",
    # Calculator
    "execute_calculate",
    # Review
    "execute_review",
    "run_code_review",
    "run_security_audit",
    "run_test_review",
    "run_perf_audit",
    "run_full_review",
    "ReviewLLMCallback",
    # Question
    "execute_question",
    "resolve_question",
    # TodoWrite
    "execute_todowrite",
]
