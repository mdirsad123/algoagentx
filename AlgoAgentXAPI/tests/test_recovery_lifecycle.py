"""Real Redis Lua integration; isolated UUID keys, no trading/market fixtures."""
import os
import time
from uuid import uuid4

import pytest
import redis

from app.services.live.recovery_lifecycle import (
    claim, finish, keys, release_owned, worker_lost, MAX_ATTEMPTS, exception_reason,
)
from app.services.live.verified_recovery import recovery_status_blocks


@pytest.fixture
def client():
    url = os.environ.get('RECOVERY_TEST_REDIS_URL')
    if not url:
        pytest.skip('Explicit isolated Redis test URL required')
    r = redis.Redis.from_url(url, decode_responses=True)
    yield r
    r.close()


@pytest.fixture
def dep(client):
    value = 'test-recovery-' + str(uuid4())
    yield value
    client.delete(*keys(value))


def test_duplicate_delivery_does_not_overwrite_or_release(client, dep):
    token, n = claim(client, dep, 'task-a', 'missing', 'target')
    assert n == 1
    before = client.hgetall(keys(dep)[2])
    assert claim(client, dep, 'task-a', 'missing', 'target')[0] is None
    assert claim(client, dep, 'task-b', 'missing', 'target')[0] is None
    assert not finish(client, dep, 'task-b', 'wrong', stage='RECOVERED', reason='wrong', retry_at=0)
    assert client.hgetall(keys(dep)[2]) == before
    assert client.get(keys(dep)[0]) == token


def test_expired_owner_cannot_delete_successor(client, dep):
    old, _ = claim(client, dep, 'old', 'missing', 'target')
    client.pexpire(keys(dep)[0], 1)
    client.pexpire(keys(dep)[1], 1)
    time.sleep(.02)
    new, n = claim(client, dep, 'new', 'missing', 'target')
    assert n == 2 and new != old
    assert not release_owned(client, keys(dep)[0], old)
    assert not worker_lost(client, dep, 'old', 'missing', 'WORKER_LOST_SIGKILL')
    assert not finish(client, dep, 'old', old, stage='RECOVERED', reason='late', retry_at=0)
    assert client.get(keys(dep)[0]) == new


def test_worker_crashes_bounded_and_cleanup_owned(client, dep):
    for n in range(1, MAX_ATTEMPTS + 1):
        token, attempt = claim(client, dep, f'task-{n}', 'missing', 'target')
        assert token and attempt == n
        assert worker_lost(client, dep, f'task-{n}', 'missing', 'WORKER_LOST_SIGKILL')
        assert not client.exists(keys(dep)[0], keys(dep)[1])
        state = client.hgetall(keys(dep)[2])
        assert recovery_status_blocks(state, now=time.time())
        if n < MAX_ATTEMPTS:
            assert state['status'] == 'RETRYABLE'
            assert not recovery_status_blocks(state, now=float(state['retry_at']))
            client.hset(keys(dep)[2], 'retry_at', 0)
        else:
            assert state['status'] == 'REQUIRES_ATTENTION'
            assert recovery_status_blocks(state, now=99999999999)
    assert claim(client, dep, 'over-budget', 'missing', 'target')[0] is None


def test_queue_cleanup_checks_owner(client, dep):
    key = keys(dep)[1]
    client.set(key, 'new-task')
    assert not release_owned(client, key, 'old-task')
    assert client.get(key) == 'new-task'
    assert release_owned(client, key, 'new-task')


def test_success_is_not_replayed(client, dep):
    token, _ = claim(client, dep, 'task', 'missing', 'target')
    assert finish(client, dep, 'task', token, stage='RECOVERED', reason='RECOVERY_VALIDATED', retry_at=0)
    assert not client.exists(keys(dep)[0], keys(dep)[1])
    assert not worker_lost(client, dep, 'task', 'missing', 'WORKER_LOST')
    assert claim(client, dep, 'duplicate', 'missing', 'target')[0] is None


def test_legacy_worker_loss_gets_one_bounded_new_policy_cycle(client, dep):
    client.hset(keys(dep)[2], mapping={'status': 'REQUIRES_ATTENTION', 'reason': 'WORKER_LOST_SIGKILL',
                                     'attempts': 10, 'missing_open': 'missing', 'started_at': 1})
    assert not recovery_status_blocks(client.hgetall(keys(dep)[2]), now=99999)
    token, n = claim(client, dep, 'new', 'missing', 'target')
    assert token and n == 1
    assert client.hget(keys(dep)[2], 'attempts') == '11'


def test_http_classification_does_not_leak_detail():
    from fastapi import HTTPException
    assert exception_reason(HTTPException(503, 'private response')) == 'HTTP_503'
    assert exception_reason(HTTPException(400, 'private response')) == 'HTTP_400'
    assert recovery_status_blocks({'status': 'REQUIRES_ATTENTION', 'reason': 'HTTP_400'}, now=99999)


def test_failure_is_deployment_scoped(client, dep):
    other = dep + '-other'
    try:
        assert claim(client, dep, 'one', 'missing', 'target')[0]
        assert claim(client, other, 'two', 'missing', 'target')[0]
    finally:
        client.delete(*keys(other))