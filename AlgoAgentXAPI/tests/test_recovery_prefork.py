"""Actual SIGKILL and hard-timeout integration through the recovery task."""
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import pytest
import redis
from celery import Celery
from app.services.live.recovery_lifecycle import keys


@pytest.mark.parametrize('fault', ['crash', 'timeout'])
def test_real_prefork_parent_cleans_lost_child(tmp_path, fault):
    if sys.platform != 'linux' or not Path('/app/scripts/recovery_fault_worker.py').exists():
        # Celery prefork + SIGKILL semantics, and the worker script path, exist only in the
        # Linux API image. Run it there with the source mounted and RECOVERY_TEST_REDIS_URL set.
        pytest.skip('Linux API container only (Celery prefork, SIGKILL, /app path)')
    url = os.environ.get('RECOVERY_TEST_REDIS_URL')
    if not url or not url.endswith('/15'):
        pytest.skip('Explicit isolated Redis DB 15 required')
    dep = 'test-recovery-' + str(uuid4())
    queue = dep
    r = redis.Redis.from_url(url, decode_responses=True)
    app = Celery('fault-client', broker=url, backend=url)
    env = dict(os.environ, REDIS_URL=url, REDIS_DB='15', RECOVERY_FAULT_TEST='1', RECOVERY_FAULT_QUEUE=queue)
    log = (tmp_path / 'worker.log').open('w')
    worker = subprocess.Popen(['python', '/app/scripts/recovery_fault_worker.py'], env=env, stdout=log, stderr=log)
    try:
        task = app.send_task('app.tasks.verified_gap_reseed_task', args=[dep, 'missing', fault],
                             queue=queue, time_limit=2 if fault == 'timeout' else 20,
                             soft_time_limit=0)
        deadline = time.monotonic() + 100
        state = {}
        while time.monotonic() < deadline:
            state = r.hgetall(keys(dep)[2])
            if state.get('status') == 'RETRYABLE':
                break
            time.sleep(.2)
        assert state.get('status') == 'RETRYABLE', (state, (tmp_path / 'worker.log').read_text())
        assert state['reason'] == ('WORKER_LOST_SIGKILL' if fault == 'crash' else 'TimeLimitExceeded')
        assert state['cycle_attempts'] == '1'
        assert not r.exists(keys(dep)[0], keys(dep)[1])
        time.sleep(1)
        assert r.hget(keys(dep)[2], 'cycle_attempts') == '1'
        assert r.llen(queue) == 0
    finally:
        worker.terminate()
        worker.wait(timeout=15)
        log.close()
        r.delete(*keys(dep), queue)
        r.close()
        app.close()