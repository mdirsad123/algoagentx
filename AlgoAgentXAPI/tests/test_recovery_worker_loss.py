"""Offline regression checks for SIGKILL recovery handling (no broker/DB)."""
import ast
from pathlib import Path
import importlib.util

HERE = Path(__file__).resolve().parent.parent
HELPER = HERE / 'app/services/live/recovery_worker_loss.py'
TASKS = HERE / 'app/tasks.py'

spec = importlib.util.spec_from_file_location('recovery_worker_loss_under_test', HELPER)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def test_sigkill_identification_is_not_oom_claim():
    assert helper.worker_loss_reason('Worker exited: signal 9 (SIGKILL)') == 'WORKER_LOST_SIGKILL'
    assert helper.worker_loss_reason('Worker exited with signal 15') == 'WORKER_LOST'


def test_memory_diagnostics_missing_cgroup_fails_safe(monkeypatch):
    def inaccessible(*_args, **_kwargs):
        raise OSError('not available')
    monkeypatch.setattr(Path, 'read_text', inaccessible)
    assert helper.worker_loss_cgroup_memory_events() == 'unavailable'


def test_memory_events_format_and_limit(monkeypatch):
    monkeypatch.setattr(Path, 'read_text', lambda *_args, **_kwargs: 'oom 3\noom_kill 2\n')
    assert helper.worker_loss_cgroup_memory_events() == 'oom 3 oom_kill 2'


def test_recovery_only_disables_redelivery_on_worker_loss():
    tree = ast.parse(TASKS.read_text(encoding='utf-8'))
    task_function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                         and node.name == 'verified_gap_reseed_task')
    decorator = task_function.decorator_list[0]
    kwargs = {item.arg: item.value for item in decorator.keywords}
    assert ast.literal_eval(kwargs['reject_on_worker_lost']) is False
    assert ast.literal_eval(kwargs['acks_late']) is True
    assert ast.literal_eval(kwargs['time_limit']) == 2400


def test_worker_lost_signal_fences_current_task_only():
    tree = ast.parse(TASKS.read_text(encoding='utf-8'))
    handler = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                   and node.name == '_hold_lost_verified_gap_reseed')
    source = (HERE / 'app/services/live/recovery_lifecycle.py').read_text(encoding='utf-8')
    assert "'task_id') ~= ARGV[1]" in source
    assert "'missing_open') ~= ARGV[2]" in source
    assert "'status') ~= 'RUNNING'" in source
    assert "'REQUIRES_ATTENTION'" in source
    assert 'broker_order' not in source
