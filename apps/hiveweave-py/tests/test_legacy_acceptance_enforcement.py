"""The legacy contract must not promote unexecuted machine checks to a pass."""
from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock

import pytest

from hiveweave.services.task_contract import run_machine_acceptance, validate_contract
from hiveweave.services.task import TaskService


DATA = b"\x00artifact\xff"
HASH = hashlib.sha256(DATA).hexdigest()


def _contract(*clauses):
    return {"id": "acceptance", "acceptance": list(clauses)}


@pytest.mark.parametrize("kind", ["test_command", "json_schema"])
def test_unimplemented_machine_clause_blocks_new_and_stored_contracts(tmp_path, kind):
    contract = _contract({"id": "gate", "type": kind})
    error = validate_contract(contract)
    assert error
    outcome = run_machine_acceptance(contract, workspace_root=tmp_path)
    assert not outcome.passed
    failure, = outcome.blocking_failures()
    assert (failure.id, failure.type) == ("gate", kind)
    assert failure.message


@pytest.mark.parametrize("params", [
    {"path": "artifact.bin"},
    {"sha256": HASH},
    {"path": "../artifact.bin", "sha256": HASH},
    {"path": ".hiveweave/data.db", "sha256": HASH},
    {"path": "artifact.bin", "sha256": "not-a-digest"},
])
def test_unusable_hash_clause_fails_before_and_after_storage(tmp_path, params):
    (tmp_path / "artifact.bin").write_bytes(DATA)
    contract = _contract({"type": "hash_match", **params})
    assert validate_contract(contract)
    outcome = run_machine_acceptance(contract, workspace_root=tmp_path)
    assert not outcome.passed and len(outcome.blocking_failures()) == 1


def test_hash_binds_file_bytes_and_preserves_independent_review(tmp_path):
    clause = {"id": "payload", "type": "hash_match", "path": "artifact.bin", "sha256": HASH}
    contract = _contract(clause, {"type": "manual_review", "id": "prose"})
    assert validate_contract(contract) is None
    artifact = tmp_path / "artifact.bin"
    assert not run_machine_acceptance(contract, workspace_root=tmp_path).passed
    artifact.write_bytes(DATA)
    result = run_machine_acceptance(contract, workspace_root=tmp_path)
    assert result.passed
    matched, review = result.results
    assert matched.passed and not matched.deferred
    assert matched.evidence == HASH
    assert review.deferred
    artifact.write_bytes(DATA + b"!")
    result = run_machine_acceptance(contract, workspace_root=tmp_path)
    assert not result.passed
    failure, = result.blocking_failures()
    assert failure.id == "payload"
    assert failure.evidence == hashlib.sha256(artifact.read_bytes()).hexdigest()


def test_two_unnamed_hash_clauses_are_evaluated_independently(tmp_path):
    (tmp_path / "artifact.bin").write_bytes(DATA)
    contract = _contract(
        {"type": "hash_match", "path": "artifact.bin", "sha256": "0" * 64},
        {"type": "hash_match", "path": "artifact.bin", "sha256": HASH},
    )
    result = run_machine_acceptance(contract, workspace_root=tmp_path)
    assert not result.passed
    assert [r.passed for r in result.results] == [False, True]


async def test_submit_rechecks_hash_in_actual_workspace(tmp_path, monkeypatch):
    pid = "acceptance-legacy-test"
    monkeypatch.setattr("hiveweave.db.meta.get_project_workspace", AsyncMock(return_value=str(tmp_path)))
    monkeypatch.setattr("hiveweave.services.org.OrgService.get_agent", AsyncMock(return_value=None))
    service = TaskService()
    tid = await service.create_task(
        pid, "Verify delivery", "", creator_id="manager", assignee_id="author",
        contract_json=_contract({"type": "hash_match", "path": "artifact.bin", "sha256": HASH}),
    )
    await service.start_task(pid, tid)
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(DATA + b"!")
    with pytest.raises(ValueError):
        await service.submit_task(pid, tid, {"tests_passed": True})
    task = await service.get_task(pid, tid)
    assert task["status"] == "running"
    assert task["contract_json"]["machine_pre_run"]["passed"] is False
    artifact.write_bytes(DATA)
    await service.submit_task(pid, tid, {"commit": "v1"})
    task = await service.get_task(pid, tid)
    assert task["status"] == "submitted"
    assert task["contract_json"]["machine_pre_run"]["passed"] is True
    artifact.write_bytes(DATA + b"!")
    with pytest.raises(ValueError):
        await service.submit_task(pid, tid, {"commit": "v2"})
    assert (await service.get_task(pid, tid))["evidence"]["commit"] == "v1"
    await service.start_review(pid, tid, "manager")
    with pytest.raises(ValueError):
        await service.review_task(pid, tid, "approve", reviewer_id="manager")
    assert (await service.get_task(pid, tid))["status"] == "reviewing"
