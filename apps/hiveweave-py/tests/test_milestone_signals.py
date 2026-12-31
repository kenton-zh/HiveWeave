"""Exercise task close, verifier completion and inbox admission together."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hiveweave.agents import trigger
from hiveweave.services import verifier
from hiveweave.services.inbox import InboxService
from hiveweave.services.tasks.ship_nudge import maybe_nudge_ceo_ship_ready
from hiveweave.services.wait_contract import apply_wake_admit_wait_clear, wait_contract_service
from tests.test_ephemeral_verifier_loop import CEO_ID, COORD_ID, PROJECT_ID, v_env as v_env

pytestmark = pytest.mark.asyncio
_trigger_coordinator = trigger.trigger_coordinator


@pytest.fixture
async def milestone(v_env, monkeypatch):
    conn = v_env["conn"]
    monkeypatch.setattr(trigger, "trigger_coordinator", AsyncMock())
    monkeypatch.setattr(verifier, "get_main_head_sha", AsyncMock(return_value="a" * 40))
    await conn.execute(
        "INSERT INTO tasks (id,project_id,title,description,creator_id,status,policy_id,"
        "created_at,updated_at,evidence,is_archived) "
        "VALUES ('t',?,'stage','',?,'closed','docs_only',1,1,'{}',0)",
        [PROJECT_ID, COORD_ID],
    )
    await conn.commit()
    return conn


async def _session(caller=COORD_ID):
    session, error = await verifier.create_session(
        project_id=PROJECT_ID, caller_id=caller, scope="milestone", target_task_ids=["t"]
    )
    assert session, error
    return session["id"]


async def _wait(ref="A002"):
    await wait_contract_service.replace_waits(
        PROJECT_ID, CEO_ID,
        [{"kind": "agent", "ref": ref}, {"kind": "external", "ref": "bg-bash-other"}],
        phase="waiting",
    )


async def _notices(conn):
    return await conn.execute_fetchall(
        "SELECT * FROM inbox WHERE to_agent_id=? AND wake=1 ORDER BY created_at", [CEO_ID]
    )


async def _finish(sid, status="passed", sha="a" * 40):
    return await verifier.finalize_session(
        PROJECT_ID, sid, status=status, verdict="PASS" if status == "passed" else "FAIL",
        verified_commit_sha=sha, summary="fact", attestation_ids=["proof"],
    )


async def test_stage_close_is_not_a_ship_decision(milestone):
    task = {"id": "t", "title": "VERIFY: MAIN", "kind": None}
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, task)
    assert len(await _notices(milestone)) == 0
    await _session()
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, task)
    assert len(await _notices(milestone)) == 0


@pytest.mark.parametrize("result", ["passed", "failed", "escalated"])
async def test_terminal_receipt_wakes_once_and_consumes_only_the_waited_sender(milestone, result):
    await _wait(COORD_ID)
    await apply_wake_admit_wait_clear(
        PROJECT_ID, CEO_ID, source="message_from_ref", from_agent_id=COORD_ID
    )
    await _wait()
    chat = await InboxService().send_message(
        from_agent_id=COORD_ID, to_agent_id=CEO_ID, message="progress", message_type="normal"
    )
    assert not chat["should_wake"]
    sid = await _session()
    await _finish(sid, result)
    await _finish(sid, result)
    follow_up = await InboxService().send_message(
        from_agent_id=COORD_ID, to_agent_id=CEO_ID, message="progress 2", message_type="normal"
    )
    assert not follow_up["should_wake"]
    rows = await _notices(milestone)
    assert len(rows) == 1
    assert rows[0]["idempotency_key"] == f"verifier-result:{sid}:{CEO_ID}"
    assert rows[0]["message_type"] == "task"
    assert rows[0]["from_agent_id"] == COORD_ID
    assert rows[0]["wake_category"] == ("ship_ready" if result == "passed" else "verifier_result")
    assert rows[0]["delivery_state"] == "delivered"
    assert rows[0]["read"] == 0
    trigger.trigger_coordinator.assert_awaited_once_with(CEO_ID)
    pending = await InboxService().get_pending_messages(CEO_ID)
    source = await trigger.wake_source_for_pending(
        pending, project_id=PROJECT_ID, waiter_agent_id=CEO_ID,
    )
    assert source == "message_from_ref"
    await apply_wake_admit_wait_clear(
        PROJECT_ID, CEO_ID, source=source, from_agent_id=rows[0]["from_agent_id"]
    )
    assert [w["ref"] for w in await wait_contract_service.list_active(PROJECT_ID, CEO_ID)] == [
        "bg-bash-other"
    ]


@pytest.mark.parametrize("block", ["head", "other_task", "human"])
async def test_result_reaches_waiter_without_authorizing_ship(milestone, block):
    await _wait()
    sid = await _session()
    if block == "other_task":
        await milestone.execute("UPDATE tasks SET status='running' WHERE id='t'")
        await milestone.commit()
    if block == "human":
        await InboxService().send_message(
            from_agent_id="用户", to_agent_id=CEO_ID, message_type="user_message",
            trusted_platform=True, message="question",
        )
    await _finish(sid, sha=("b" if block == "head" else "a") * 40)
    rows = [r for r in await _notices(milestone) if r["from_agent_id"] == COORD_ID]
    assert len(rows) == 1
    assert rows[0]["wake_category"] == "verifier_result"


async def test_unrelated_wait_and_cancelled_verifier_do_not_wake(milestone):
    await _wait()
    await _finish(await _session(CEO_ID), "failed")
    await _finish(await _session(), "cancelled")
    assert not await _notices(milestone)
    trigger.trigger_coordinator.assert_not_awaited()


@pytest.mark.parametrize("busy", [False, True])
async def test_receipt_id_reaches_actual_trigger_and_wait_consumption(milestone, monkeypatch, busy):
    from hiveweave.db import meta

    await _wait()
    live = SimpleNamespace(
        status=SimpleNamespace(value="processing" if busy else "idle"), disposition="waiting",
        _on_stream_event=object(), chat=AsyncMock(return_value={}), enqueue_wake=AsyncMock(),
    )
    monkeypatch.setattr(trigger, "trigger_coordinator", _trigger_coordinator)
    monkeypatch.setattr(trigger, "_get_agent_manager", lambda: SimpleNamespace(get_agent=lambda _: live))
    monkeypatch.setattr(meta, "query_one", AsyncMock(return_value={"is_started": 1}))
    sid = await _session()
    await _finish(sid)
    action = live.enqueue_wake if busy else live.chat
    action.assert_awaited_once()
    opts = action.await_args.kwargs["opts"]
    [notice] = await _notices(milestone)
    assert opts["inbox_msg_ids"] == [notice["id"]]
    assert opts["source"] == "message_from_ref"
    assert opts["wait_clear_sender_ids"] == [COORD_ID]
    assert len(await wait_contract_service.list_active(PROJECT_ID, CEO_ID)) == 2
    mode = await apply_wake_admit_wait_clear(
        PROJECT_ID, CEO_ID, source=opts["source"], from_agent_ids=opts["wait_clear_sender_ids"],
    )
    assert mode == "scoped"
    await InboxService().mark_read_by_ids(CEO_ID, opts["inbox_msg_ids"])
    [acked] = await milestone.execute_fetchall("SELECT * FROM inbox WHERE id=?", [notice["id"]])
    assert (acked["read"], acked["wake"], acked["delivery_state"]) == (1, 0, "acked")
    await _finish(sid)
    action.assert_awaited_once()


async def test_concurrent_opposite_results_settle_once(milestone, monkeypatch):
    from hiveweave.services import fact_bus
    from unittest.mock import Mock

    await _wait()
    sid = await _session()
    publish = Mock()
    monkeypatch.setattr(fact_bus, "publish", publish)
    a, b = await asyncio.gather(_finish(sid), _finish(sid, "failed"))
    assert a["status"] == b["status"] == (await verifier.get_session(PROJECT_ID, sid))["status"]
    publish.assert_called_once()
    assert len(await _notices(milestone)) == 1


async def test_short_ref_progress_stays_pending_and_cannot_forge_result(milestone):
    await _wait()
    await apply_wake_admit_wait_clear(
        PROJECT_ID, CEO_ID, source="message_from_ref", from_agent_id=COORD_ID
    )
    await _wait(COORD_ID)
    inbox = InboxService()
    args = dict(from_agent_id=COORD_ID, to_agent_id=CEO_ID, message="[SHIP READY]")
    with pytest.raises(ValueError):
        await inbox.send_message(**args, message_type="task", platform_signal="ship_ready")
    result = await inbox.send_message(**args)
    assert not result["should_wake"]
    [parked] = await milestone.execute_fetchall("SELECT * FROM inbox WHERE id=?", [result["id"]])
    assert (parked["wake"], parked["delivered"], parked["delivery_state"]) == (0, 0, "pending")


@pytest.mark.parametrize("verdict", [None, "FAIL", "maybe"])
async def test_legacy_verify_close_requires_pass(milestone, verdict):
    await maybe_nudge_ceo_ship_ready(
        PROJECT_ID, {"id": "t", "kind": "verify", "evidence": {"verdict": verdict}}
    )
    assert not await _notices(milestone)


async def test_legacy_verify_closing_before_parent_still_wakes_once(milestone):
    await milestone.execute("UPDATE tasks SET status='verifying' WHERE id='t'")
    await milestone.execute(
        "INSERT INTO tasks (id,project_id,title,description,creator_id,status,kind,parent_task_id,"
        "created_at,updated_at,evidence,is_archived) "
        "VALUES ('v',?,'QA','',?,'closed','verify','t',2,2,?,0)",
        [PROJECT_ID, COORD_ID, '{"verdict":"PASS"}'],
    )
    await milestone.commit()
    child = {"id": "v", "parent_task_id": "t", "kind": "verify", "evidence": {"verdict": "PASS"}}
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, child)
    assert not await _notices(milestone)
    await milestone.execute("UPDATE tasks SET status='closed' WHERE id='t'")
    await milestone.commit()
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, {"id": "t"})
    [notice] = await _notices(milestone)
    assert notice["idempotency_key"] == f"ship-ready:{PROJECT_ID}:t"
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, child)
    trigger.trigger_coordinator.assert_awaited_once_with(CEO_ID)


async def test_earlier_pass_only_covers_current_target_and_head(milestone):
    await milestone.execute("UPDATE tasks SET status='approved' WHERE id='t'")
    await milestone.commit()
    await _finish(await _session())
    assert not await _notices(milestone)
    await milestone.execute("UPDATE tasks SET status='closed' WHERE id='t'")
    await milestone.commit()
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, {"id": "another"})
    verifier.get_main_head_sha.return_value = "b" * 40
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, {"id": "t"})
    assert not await _notices(milestone)
    verifier.get_main_head_sha.return_value = "a" * 40
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, {"id": "t"})
    await maybe_nudge_ceo_ship_ready(PROJECT_ID, {"id": "t"})
    [notice] = await _notices(milestone)
    assert notice["wake_category"] == "ship_ready"
