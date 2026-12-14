"""An OOM-killed backtest must stop with a clear reason instead of crashing through every retry."""
import json
import socket

import pytest

from app.services import backtest_jobs


@pytest.fixture
def kills(tmp_path, monkeypatch):
    monkeypatch.setattr(backtest_jobs, "CGROUP_ROOT", tmp_path)

    def write(count):
        (tmp_path / "memory.events").write_text(f"low 0\nhigh 0\nmax 9\noom 9\noom_kill {count}\noom_group_kill 0\n")
    return write


def job(**overrides):
    return {"status": "running", "attempts": 1, "owner": f"{socket.gethostname()}:7:abc",
            "telemetry": {"oom_kills": 2}, **overrides}


def test_kill_counter_is_recorded_with_memory_metrics(kills):
    kills(2)
    assert backtest_jobs.memory_metrics()["oom_kills"] == 2


def test_counter_increase_since_the_attempt_means_out_of_memory(kills):
    kills(3)
    assert backtest_jobs.killed_by_memory_limit(job())
    assert backtest_jobs.killed_by_memory_limit(job(telemetry=json.dumps({"oom_kills": 2})))


@pytest.mark.parametrize("overrides", [
    {"telemetry": {"oom_kills": 3}},          # crash for another reason
    {"telemetry": {"oom_kills": 5}},          # container restarted, counter reset
    {"telemetry": {}}, {"telemetry": None},   # attempt predates the counter
    {"owner": "another-host:7:abc"}, {"owner": None},
    {"status": "queued"},                     # transient error requeued by the worker itself
    {"attempts": 0},
])
def test_without_evidence_the_normal_retry_applies(kills, overrides):
    kills(3)
    assert not backtest_jobs.killed_by_memory_limit(job(**overrides))


def test_missing_cgroup_file_is_not_an_error(kills):
    assert backtest_jobs.oom_kill_count() is None
    assert not backtest_jobs.killed_by_memory_limit(job())
