"""TradeLocker REST broker adapter. Independent of cTrader and MT5.

TradeLocker POST/DELETE acknowledgements are not fill confirmations. The caller
must reconcile with broker positions/orders before marking a local trade filled.
"""
from __future__ import annotations

import asyncio
import os
import time
import logging
import hashlib
import math
import json
import random
import re
from email.utils import parsedate_to_datetime
from weakref import WeakKeyDictionary
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
import httpx

from ...utils.credential_crypto import decrypt_credential
from .base import BrokerAdapter, BrokerConnectionResult, BrokerOrderRequest, BrokerOrderResult
from .request_context import order_request_context, broker_read_context, sync_read_memo, check_order_deadline, mark_order_submission
from .shared_cache import cached as shared_cached, invalidate_secret, invalidate_cache
from ...core.redis_manager import redis_manager

logger = logging.getLogger(__name__)

# Adapter instances are deliberately short-lived (API, runner, sync workers).
# Reusing JWT and stable account schema INSIDE one process avoids a fresh auth
# and configuration request for every independent deployment/copy evaluation.
# Account credentials and selected account must never share a cache entry.
_SESSION_CACHE: dict[str, dict[str, Any]] = {}
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}
_RATE_LIMIT_UNTIL: dict[str, float] = {}
_HTTP_CLIENTS: WeakKeyDictionary = WeakKeyDictionary()
_METADATA_LOCKS: dict[str, asyncio.Lock] = {}
_CONFIG_LOCKS: dict[str, asyncio.Lock] = {}
_LOCAL_REQUEST_SLOTS: dict[str, float] = {}
_LOCAL_REQUEST_LOCKS: dict[str, asyncio.Lock] = {}
# In-flight closed-trade history walks (same account + window) shared by concurrent callers in one
# process. Never a cache: the entry is removed as soon as the walk finishes or fails.
_HISTORY_INFLIGHT: dict[tuple, asyncio.Future] = {}


class TradeLockerSchemaMismatch(RuntimeError):
    """Broker row layout no longer matches cached /trade/config metadata."""



def _account_key(environment: str, email: str, server: str, account_id: str, password: str) -> str:
    data = "\0".join((environment, email, server, account_id, password))
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def _retry_after_seconds(value: str | None) -> float:
    try:
        # Never shorten a broker's cooldown. HTTP-date is valid Retry-After too.
        return max(0.0, float(value)) if value else 10.0
    except (ValueError, TypeError):
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return 10.0


def _bounded_429_cooldown(retry_after: str | None) -> float:
    """Rate-limit responses with Retry-After: 0 still require shared backoff.

    This is intentionally conservative; it is NOT a broker-published quota.
    Never shorten a positive Retry-After value provided by TradeLocker.
    """
    try:
        minimum = max(1.0, min(60.0, float(os.getenv('TRADELOCKER_429_MIN_COOLDOWN_SECONDS', '8'))))
    except (ValueError, TypeError):
        minimum = 8.0
    return max(minimum, _retry_after_seconds(retry_after))


def _number(value):
    try:
        return Decimal(str(value)) if value is not None else None
    except (ValueError, ArithmeticError):
        return None


class TradeLockerAdapter(BrokerAdapter):
    def __init__(self, account):
        self.account = account
        # Capture the SQLAlchemy primary key while the account is loaded.
        # The auto runner rolls back its AsyncSession before broker metadata
        # requests; rollback expires mapped attributes. Never re-read an
        # expired ORM attribute in the synchronous HTTP audit logger, or an
        # otherwise successful request can raise sqlalchemy MissingGreenlet.
        account_pk = getattr(account, 'id', None)
        self.broker_account_db_id = str(account_pk) if account_pk is not None else None
        self.meta = account.metadata_json or {}
        self.environment = str(self.meta.get('tradelocker_environment') or 'demo').lower()
        if self.environment not in ('demo', 'live'):
            raise ValueError('TradeLocker environment must be demo or live')
        self.base = f'https://{self.environment}.tradelocker.com/backend-api'
        self.email = str(account.login_id or '').strip()
        self.password = decrypt_credential(account.encrypted_password) or ''
        self.server = str(account.server_name or '').strip()
        self.account_id = str(self.meta.get('tradelocker_account_id') or '').strip()
        self.acc_num = self.meta.get('tradelocker_acc_num')
        self._access_token = None
        self._access_expiry = 0.0
        self._instrument_cache = None
        self._config_cache = None
        self._config_expires = 0.0
        self._session_key = _account_key(self.environment, self.email, self.server, self.account_id, self.password)
        self._session_key = hashlib.sha256(f'{self._session_key}:{self.acc_num}'.encode()).hexdigest()
        # JWT is login-scoped; instruments/selected-account metadata are not.
        self._login_key = _account_key(self.environment, self.email, self.server, '', self.password)

    def _token_cache_key(self):
        return f'tradelocker:session:v2:{getattr(self, "_login_key", self._session_key)}'

    async def _yield_background(self):
        client = redis_manager.client
        context = order_request_context.get()
        key = f'tradelocker:entry-priority:{self.environment}'
        if client is not None:
            if context is not None:
                await client.set(key, '1', px=15000)
            elif await client.exists(key):
                raise RuntimeError('TradeLocker background read deferred for order-critical requests')

    def _http_client(self):
        # Connection pools must never cross event loops or credential/account scopes.
        clients = _HTTP_CLIENTS.setdefault(asyncio.get_running_loop(), {})
        key = getattr(self, '_session_key', self.base)
        client = clients.get(key)
        if client is None or client.is_closed:
            client = clients[key] = httpx.AsyncClient(timeout=20.0, follow_redirects=False)
        return client

    async def _cooldown(self, wait=None):
        # An IP-wide/environment cooldown is deliberately conservative: workers
        # behind the same Docker egress must not independently hammer a 429.
        key = f'tradelocker:cooldown:{self.environment}'
        if wait is not None:
            _RATE_LIMIT_UNTIL[key] = max(_RATE_LIMIT_UNTIL.get(key, 0), time.monotonic() + wait)
        client = redis_manager.client
        if client is not None:
            try:
                if wait is not None:
                    await client.eval("if redis.call('pttl',KEYS[1]) < tonumber(ARGV[1]) then redis.call('psetex',KEYS[1],ARGV[1],'1') end return 1",
                                      1, key, max(1, math.ceil(wait * 1000)))
                return max(0, (await client.pttl(key)) / 1000,
                           _RATE_LIMIT_UNTIL.get(key, 0) - time.monotonic())
            except Exception:
                # A broken distributed limiter must not result in an API storm.
                raise RuntimeError('TradeLocker shared request coordinator unavailable') from None
        return max(0, _RATE_LIMIT_UNTIL.get(key, 0) - time.monotonic())

    async def _pace_request(self, deadline: float, *, defer_background=True) -> None:
        """Conservatively space ALL TradeLocker calls across Docker workers.

        A broker cooldown is reactive; independent services were previously
        able to burst together *before* the first 429.  A Redis NX + PX lease
        coordinates account reads/writes on the same demo/live endpoint.
        This configurable interval is a local safety throttle, NOT a claim
        about the broker's undocumented actual request quota.
        """
        try:
            spacing_ms = max(0, min(5000, int(os.environ.get(
                'TRADELOCKER_SHARED_REQUEST_SPACING_MS', '600'))))
        except ValueError:
            spacing_ms = 600
        if spacing_ms == 0:
            return
        key = f'tradelocker:request-slot:{self.environment}'
        redis = redis_manager.client
        started = time.monotonic()
        if redis is None:
            # Dev/isolated tests may not have Redis. The local fallback cannot
            # coordinate *other* Docker workers, so it is not a live substitute.
            lock = _LOCAL_REQUEST_LOCKS.setdefault(key, asyncio.Lock())
            async with lock:
                remaining = _LOCAL_REQUEST_SLOTS.get(key, 0) - time.monotonic()
                if remaining > 0:
                    if time.time() + remaining >= deadline:
                        raise RuntimeError('TradeLocker request pacing exceeds request budget')
                    await asyncio.sleep(remaining)
                _LOCAL_REQUEST_SLOTS[key] = time.monotonic() + spacing_ms / 1000
        else:
            while True:
                if defer_background:
                    await self._yield_background()
                cooldown = await self._cooldown()
                if cooldown:
                    if order_request_context.get() is None or time.time() + cooldown >= deadline:
                        raise RuntimeError('TradeLocker API rate limit cooldown exceeds request budget')
                    await asyncio.sleep(cooldown)
                try:
                    claimed = await redis.set(key, '1', nx=True, px=spacing_ms)
                    if claimed:
                        break
                    remaining_ms = await redis.pttl(key)
                except Exception as exc:
                    raise RuntimeError('TradeLocker shared request coordinator unavailable') from exc
                wait = min(0.5, max(0.01, remaining_ms / 1000 if remaining_ms > 0 else 0.02))
                if time.time() + wait >= deadline:
                    raise RuntimeError('TradeLocker shared request pacing exceeds request budget')
                await asyncio.sleep(wait)
        context = order_request_context.get()
        if context:
            context.metrics['request_pacing_wait_ms'] = round(
                context.metrics.get('request_pacing_wait_ms', 0) +
                (time.monotonic() - started) * 1000, 3)

    async def _request(self, method: str, path: str, *, params=None, body=None, auth=True):
        headers = {'Accept': 'application/json'}
        check_order_deadline()
        context = order_request_context.get()
        if method.upper() == 'GET' or context is not None:
            await self._yield_background()
        if auth:
            headers['Authorization'] = f'Bearer {await self._token()}'
        if self.acc_num is not None:
            headers['accNum'] = str(self.acc_num)
        developer_key = os.environ.get('TRADELOCKER_DEVELOPER_API_KEY', '').strip()
        if developer_key:
            headers['tl-developer-api-key'] = developer_key
        # Order-context reads may need to wait behind a shared 429 cooldown.
        # Keep strict per-request budget but do not throw away the entire
        # remaining copy execution window after only fifteen seconds.
        priority_budget = max(15, min(60, int(os.getenv('TRADELOCKER_PRIORITY_REQUEST_BUDGET_SECONDS', '30'))))
        deadline = min(time.time() + (priority_budget if context else 15),
                       context.deadline if context else float('inf'))
        safe_read = method.upper() == 'GET' or path == '/auth/jwt/token'
        response = None
        for attempt in range(3):
            check_order_deadline()
            wait = await self._cooldown()
            if wait:
                if not context or time.time() + wait >= deadline:
                    raise RuntimeError('TradeLocker API rate limit cooldown exceeds request budget')
                await asyncio.sleep(wait)
            check_order_deadline()
            while True:
                await self._pace_request(deadline, defer_background=safe_read)
                await self._pace_route(method, path, deadline)
                # Another worker may have received 429 while this task was queued. Order-critical work
                # waits the cooldown out (nothing was sent yet); background work gives way.
                wait = await self._cooldown()
                if not wait:
                    break
                if not context or time.time() + wait >= deadline:
                    raise RuntimeError('TradeLocker API rate limit cooldown exceeds request budget')
                await asyncio.sleep(wait)
            check_order_deadline()
            if method == 'POST' and path.endswith('/orders'):
                mark_order_submission()
            started = time.monotonic()
            try:
                response = await asyncio.wait_for(
                    self._http_client().request(method, self.base + path, headers=headers, params=params, json=body),
                    timeout=max(0.001, deadline - time.time()))
            except TimeoutError:
                if not safe_read:
                    raise httpx.TransportError('TradeLocker submission deadline elapsed after send; reconcile before retry') from None
                raise
            except httpx.TransportError:
                if not safe_read or attempt == 2 or time.time() + 2 ** attempt >= deadline:
                    raise
                await asyncio.sleep(2 ** attempt)
                continue
            logger.info('TRADELOCKER_REQUEST account=%s method=%s path=%s status=%s attempt=%s duration_ms=%.3f',
                        self.account_id, method, path, response.status_code, attempt + 1,
                        (time.monotonic() - started) * 1000)
            audit = broker_read_context.get() or {}
            logger.log(logging.WARNING if response.status_code >= 400 else logging.INFO,
                       'TRADELOCKER_OUTCOME deployment=%s account=%s endpoint=%s status=%s attempt=%s outcome=%s',
                       (context.metrics.get('deployment_id') if context else audit.get('deployment_id')),
                       context.account_id if context else (self.broker_account_db_id or self.account_id),
                       path, response.status_code, attempt + 1, 'http_ack' if response.status_code < 400 else 'http_rejected')
            if context:
                context.metrics['http_requests'] = context.metrics.get('http_requests', 0) + 1
                context.metrics['retry_attempts'] = context.metrics.get('retry_attempts', 0) + int(attempt > 0)
                context.metrics['http_429_count'] = context.metrics.get('http_429_count', 0) + int(response.status_code == 429)
            if response.status_code == 429:
                wait = _bounded_429_cooldown(response.headers.get('Retry-After'))
                await self._cooldown(wait)
                logger.warning('TRADELOCKER_COOLDOWN account=%s endpoint=%s status=429 attempt=%s cooldown_s=%s', self.account_id, path, attempt + 1, wait)
            elif response.status_code == 401 and auth:
                await invalidate_secret(self._token_cache_key(), headers['Authorization'][7:])
                self._access_token, self._access_expiry = None, 0
                if method.upper() == 'GET' and attempt == 0 and time.time() < deadline:
                    headers['Authorization'] = f'Bearer {await self._token()}'
                    continue
                break  # Never replay a write after an authentication error.
            elif response.status_code >= 500:
                if not safe_read:
                    raise httpx.TransportError('TradeLocker submission returned ambiguous gateway error; reconcile before retry')
                if response.status_code not in (502, 503, 504):
                    break
                wait = max(2 ** attempt, _retry_after_seconds(response.headers['Retry-After']) if 'Retry-After' in response.headers else 0)
            else:
                break
            # Do not automatically retry writes, even on an HTTP rejection.
            if not safe_read or (response.status_code == 429 and context is None and wait > 0) or attempt == 2 or time.time() + wait >= deadline:
                raise RuntimeError(f'TradeLocker HTTP {response.status_code}; bounded request budget exhausted')
            await asyncio.sleep(wait + random.uniform(0, min(0.25, wait * 0.1)))
        if response.status_code >= 400:
            if response.status_code in (401, 403):
                _SESSION_CACHE.pop(getattr(self, '_session_key', None), None)
                self._access_token, self._access_expiry = None, 0
            raise RuntimeError(f'TradeLocker {method} {path} returned HTTP {response.status_code}. Check credentials, account and trading rules.')
        if response.status_code == 204 or not response.content:
            return {'s': 'ok'}
        try:
            data = response.json()
        except ValueError:
            if not safe_read:
                raise httpx.TransportError('TradeLocker returned malformed submission acknowledgement; reconcile before retry') from None
            raise
        if not isinstance(data, dict):
            if not safe_read:
                raise httpx.TransportError('TradeLocker returned invalid submission acknowledgement; reconcile before retry')
            raise RuntimeError('TradeLocker returned an invalid read response')
        if data.get('s') not in (None, 'ok') and not (path == '/trade/history' and data.get('s') == 'no_data'):
            raise RuntimeError(f'TradeLocker API returned status {data.get("s")!r}')
        return data

    # /trade/reports/close-trades-history is not in the broker's advertised rateLimits (verified against
    # a live /trade/config: only GET_ACCOUNTS..QUOTES_HISTORY are published). Use an advertised rule if
    # the broker ever publishes one under these names; otherwise a conservative interval shared by every
    # worker and login on the environment, since the broker's real report quota is unknown.
    _REPORT_ROUTE = 'CLOSE_TRADES_HISTORY'
    _REPORT_RATE_LIMIT_TYPES = ('CLOSE_TRADES_HISTORY', 'GET_CLOSE_TRADES_HISTORY', 'REPORTS', 'GET_REPORTS',
                                'TRADES_HISTORY', 'GET_TRADES_HISTORY')

    @staticmethod
    def _route_for(method, path):
        routes = {'accounts': 'GET_ACCOUNTS', 'state': 'GET_ACCOUNTS_STATE',
                  'positions': 'GET_POSITIONS', 'instruments': 'GET_INSTRUMENTS',
                  'ordersHistory': 'GET_ORDERS_HISTORY', 'quotes': 'QUOTES',
                  'history': 'QUOTES_HISTORY', 'orders': 'GET_ORDERS' if method == 'GET' else 'PLACE_ORDER',
                  'close-trades-history': TradeLockerAdapter._REPORT_ROUTE}
        route = routes.get(path.split('?', 1)[0].rsplit('/', 1)[-1])
        if '/trade/positions/' in path and method == 'PATCH':
            route = 'MODIFY_POSITION'
        elif '/trade/orders/' in path and method == 'PATCH':
            route = 'MODIFY_ORDER'
        return route

    @classmethod
    def _route_spacing_ms(cls, route, config):
        """(spacing_ms, shared_across_logins) for a route; (0, False) when the route is not paced."""
        names = cls._REPORT_RATE_LIMIT_TYPES if route == cls._REPORT_ROUTE else (route,)
        spacing = 0
        for rule in (config or {}).get('rateLimits') or []:
            if rule.get('rateLimitType') not in names:
                continue
            try:
                seconds = {'SECONDS': 1, 'MINUTES': 60}[rule['measure']]
                spacing = max(spacing, math.ceil(1100 * seconds * float(rule['intervalNum']) / float(rule['limit'])))
            except (KeyError, ValueError, TypeError, ZeroDivisionError):
                raise RuntimeError('TradeLocker invalid broker rate-limit configuration') from None
        if spacing or route != cls._REPORT_ROUTE:
            return spacing, False
        try:
            # Observed on DEMO (2026-12-10): two report pages 2 s apart succeed, the third is HTTP 429.
            fallback = int(os.environ.get('TRADELOCKER_REPORTS_SPACING_MS', '5000'))
        except ValueError:
            fallback = 5000
        return max(1100, min(10000, fallback)), True

    async def _pace_route(self, method, path, deadline):
        """Use broker-advertised route quotas; share allowance across login accounts."""
        route = self._route_for(method, path)
        if not route:
            return
        config = getattr(self, '_config_cache', None) or {}
        spacing, shared = self._route_spacing_ms(route, config)
        if not spacing:
            return  # Global conservative pacing still applies during bootstrap.
        scope = 'shared' if shared else getattr(self, "_login_key", self._session_key)
        key = f'tradelocker:route:{self.environment}:{scope}:{route}'
        # A paginated report walk must wait for its slot (bounded by the request deadline) rather than
        # abandon the walk half way; other background reads keep deferring to order work as before.
        waits = order_request_context.get() is not None or route == self._REPORT_ROUTE
        redis = redis_manager.client
        if redis is None:
            if route != self._REPORT_ROUTE:
                return  # Isolated/offline fallback is covered by global pacing.
            lock = _LOCAL_REQUEST_LOCKS.setdefault(key, asyncio.Lock())
            async with lock:
                remaining = _LOCAL_REQUEST_SLOTS.get(key, 0) - time.monotonic()
                if remaining > 0:
                    if time.time() + remaining >= deadline:
                        raise RuntimeError('TradeLocker route allowance unavailable within request budget')
                    await asyncio.sleep(remaining)
                _LOCAL_REQUEST_SLOTS[key] = time.monotonic() + spacing / 1000
            return
        while time.time() < deadline:
            if method == 'GET':
                await self._yield_background()
            cooldown = await self._cooldown()
            if cooldown:
                if order_request_context.get() is None or time.time() + cooldown >= deadline:
                    raise RuntimeError('TradeLocker API rate limit cooldown exceeds request budget')
                await asyncio.sleep(cooldown)
                continue
            if await redis.set(key, '1', nx=True, px=spacing):
                return
            wait = max(0.01, (await redis.pttl(key)) / 1000)
            if not waits or time.time() + wait >= deadline:
                raise RuntimeError('TradeLocker route allowance unavailable within request budget')
            await asyncio.sleep(min(wait, 0.25))
        raise TimeoutError('TradeLocker route pacing exceeds request budget')

    async def _token(self):
        if not all((self.email, self.password, self.server)):
            raise ValueError('TradeLocker email, password and server are required')
        context = order_request_context.get()
        async def load():
            token = await self._refresh_token(None)
            return {'token': token, 'expires_at': time.time() + max(0, self._access_expiry - time.monotonic())}
        key = self._token_cache_key()
        info = await shared_cached(key, 570, load, secret=True, deadline=context.deadline if context else None)
        if info['expires_at'] <= time.time():
            await invalidate_secret(key, info['token'])
            info = await shared_cached(key, 570, load, secret=True, deadline=context.deadline if context else None)
        self._access_token = info['token']
        return self._access_token

    async def _refresh_token(self, key):
        payload = await self._request('POST', '/auth/jwt/token', body={
            'email': self.email, 'password': self.password, 'server': self.server,
        }, auth=False)
        info = payload.get('d', payload)
        self._access_token = info.get('accessToken') or info.get('access_token')
        if not self._access_token:
            raise RuntimeError('TradeLocker authentication did not return accessToken')
        self._access_expiry = time.monotonic() + max(1, min(int(info.get('expiresIn') or 600), 600) - 30)
        if key:
            cached = _SESSION_CACHE.setdefault(key, {})
            cached['token'], cached['expiry'] = self._access_token, self._access_expiry
        return self._access_token

    async def get_available_accounts(self):
        # No accNum header is required for the JWT account-list endpoint.
        data = await self._request('GET', '/auth/jwt/all-accounts')
        payload = data.get('d', data)
        accounts = payload.get('accounts', []) if isinstance(payload, dict) else payload
        if not isinstance(accounts, list):
            raise RuntimeError('TradeLocker account listing has an unexpected response shape')
        return [{'id': str(x['id']), 'accNum': int(x['accNum']),
                 'name': str(x.get('name') or x['id'])}
                for x in accounts if isinstance(x, dict) and x.get('id') is not None and x.get('accNum') is not None]

    def _mapped_details(self, config, state):
        field_config = config.get('accountDetailsConfig') or {}
        columns = field_config.get('columns') or []
        names = [(col.get('id') or col.get('name')) if isinstance(col, dict) else str(col) for col in columns]
        values = state.get('accountDetailsData') or []
        if not names or len(names) != len(values):
            logger.error(
                'TRADELOCKER_ACCOUNT_STATE_SCHEMA_MISMATCH account_suffix=%s config_columns=%s state_values=%s state_keys=%s',
                str(self.account_id)[-4:],
                len(names), len(values) if isinstance(values, list) else 'not-list',
                sorted(str(key) for key in state.keys())[:20] if isinstance(state, dict) else [],
            )
            raise TradeLockerSchemaMismatch(
                f'TradeLocker account-details configuration mismatch: {len(names)} columns vs '
                f'{len(values) if isinstance(values, list) else "non-list"} state values'
            )
        return dict(zip(names, values))

    @staticmethod
    def _account_value(details, *names):
        normalized = {''.join(ch for ch in str(k).lower() if ch.isalnum()): v for k, v in details.items()}
        for key in names:
            value = normalized.get(''.join(ch for ch in key.lower() if ch.isalnum()))
            if value is not None:
                return _number(value)
        return None

    def _require_selected(self):
        if not self.account_id or self.acc_num is None:
            raise ValueError('Select a TradeLocker accountId and accNum in broker setup before syncing or trading.')

    async def _config(self):
        if getattr(self, '_config_expires', float('inf')) < time.monotonic():
            self._config_cache = None
        if self._config_cache is None:
            key = getattr(self, '_session_key', None)
            cached = _SESSION_CACHE.get(key, {}) if key else {}
            if cached.get('config') and time.monotonic() < cached.get('config_expiry', 0):
                self._config_cache = cached['config']
            else:
                # Process-local caches did not help API/runner/reconciler running
                # in different Docker containers. Share only stable broker
                # schema, never credentials or live position/equity snapshots.
                client = redis_manager.client
                shared_key = f'tradelocker:metadata:{key}:config' if key else None
                shared = await client.get(shared_key) if client is not None and shared_key else None
                if shared:
                    try:
                        data = json.loads(shared)
                    except (TypeError, ValueError):
                        data = None
                    if isinstance(data, dict) and data:
                        self._config_cache = data
                if self._config_cache is None:
                    async def load_config():
                        return (await self._request('GET', '/trade/config')).get('d') or {}
                    self._config_cache = await shared_cached(f'tradelocker:config:v2:{key}', 1800, load_config) if key else await load_config()
                    if not isinstance(self._config_cache, dict):
                        raise RuntimeError('TradeLocker configuration schema invalid')
                    if client is not None and shared_key and self._config_cache:
                        await client.set(shared_key, json.dumps(self._config_cache), ex=1800)
                if key and self._config_cache:
                    _SESSION_CACHE.setdefault(key, {}).update(config=self._config_cache, config_expiry=time.monotonic() + 1800)
            self._config_expires = time.monotonic() + 1800
        return self._config_cache

    async def _refresh_config_metadata(self):
        """Force one fresh /trade/config read after the broker row layout disagrees with cache."""
        key = getattr(self, '_session_key', None)
        if not key:
            raise RuntimeError('TradeLocker selected-account cache key is unavailable')
        lock = _CONFIG_LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            self._config_cache = None
            self._config_expires = 0.0
            cached_session = _SESSION_CACHE.get(key)
            if cached_session is not None:
                cached_session.pop('config', None)
                cached_session.pop('config_expiry', None)
            client = redis_manager.client
            redis_metadata_key = f'tradelocker:metadata:{key}:config'
            shared_cache_key = f'tradelocker:config:v2:{key}'
            if client is not None:
                await client.delete(redis_metadata_key)
            await invalidate_cache(shared_cache_key)
            raw = await self._request('GET', '/trade/config')
            config = raw.get('d') if isinstance(raw, dict) else None
            if not isinstance(config, dict) or not config:
                raise RuntimeError('TradeLocker refreshed /trade/config response is missing a valid schema object')
            self._config_cache = config
            self._config_expires = time.monotonic() + 1800
            _SESSION_CACHE.setdefault(key, {}).update(config=config, config_expiry=time.monotonic() + 1800)
            if client is not None:
                await client.set(redis_metadata_key, json.dumps(config), ex=1800)
            logger.info('TRADELOCKER_CONFIG_METADATA_REFRESHED account_suffix=%s tables=%s account_columns=%s',
                        str(self.account_id)[-4:],
                        sorted(k for k in config if k.endswith('Config'))[:20],
                        len(((config.get('accountDetailsConfig') or {}).get('columns') or [])))
            return config

    async def get_account_info(self):
        self._require_selected()
        memo = sync_read_memo.get() if order_request_context.get() is None else None
        if memo is None:
            return await self._read_account_info()
        slot = (str(self.account_id), 'state')  # first read after positions/orders, like every sync
        if slot not in memo:
            memo[slot] = await self._read_account_info()
        return dict(memo[slot])

    async def _read_account_info(self):
        selected = await self._selected_account_metadata()
        last_mismatch = None
        for attempt in range(2):
            config = await self._config() if attempt == 0 else await self._refresh_config_metadata()
            state_response = await self._request('GET', f'/trade/accounts/{self.account_id}/state')
            state = state_response.get('d') if isinstance(state_response, dict) else None
            if not isinstance(state, dict):
                raise RuntimeError('TradeLocker account state response is not an object; refusing financial snapshot')
            try:
                details = self._mapped_details(config, state)
            except TradeLockerSchemaMismatch as exc:
                last_mismatch = exc
                logger.warning('TRADELOCKER_ACCOUNT_DETAILS_SCHEMA_RETRY account_suffix=%s attempt=%s error=%s',
                               str(self.account_id)[-4:], attempt + 1, str(exc))
                if attempt == 0:
                    continue
                raise
            break
        else:
            raise last_mismatch or RuntimeError('TradeLocker account state could not be mapped')
        return {
            'connected': True,
            'message': 'TradeLocker account state refreshed.',
            'account_login': self.account_id,
            'server': self.server,
            'currency': selected.get('currency'),
            'balance': self._account_value(details, 'balance', 'accountBalance'),
            # Unchanged risk input: TradeLocker's accountDetailsConfig has no
            # 'equity' column, so this stays None and capital sizing keeps
            # using balance exactly as before.
            'equity': self._account_value(details, 'equity', 'accountEquity'),
            'free_margin': self._account_value(details, 'freeMargin', 'availableFunds', 'marginAvailable'),
            'unrealized_pnl': self._account_value(details, 'unrealizedPl', 'unrealizedPnl'),
            **self.financial_snapshot(details),
            'snapshot_at': datetime.now(timezone.utc).isoformat(),
            'account': selected, 'state': details,
            'account_id': self.account_id, 'acc_num': self.acc_num,
        }

    @classmethod
    def financial_snapshot(cls, details: dict) -> dict:
        """Verified TradeLocker /state fields (observed in stored broker responses).

        projectedBalance == balance + openGrossPnL (verified on a live DEMO
        account), i.e. the account equity. todayNet == todayGross - todayFees
        is realized for the broker's own trading day and already includes
        commissions/fees, so Today PnL = todayNet + openGrossPnL counts each
        fee once (openNetPnL would subtract open-position fees a second time).
        Swap is not exposed as a separate /state column.
        """
        value = lambda *names: cls._account_value(details, *names)  # noqa: E731
        account_equity = value('projectedBalance')
        today_net = value('todayNet')
        open_gross = value('openGrossPnL')
        return {
            'account_equity': account_equity,
            'account_equity_source': 'TRADELOCKER_PROJECTED_BALANCE' if account_equity is not None else None,
            'open_gross_pnl': open_gross,
            'open_net_pnl': value('openNetPnL'),
            'today_net_pnl': today_net,
            'today_gross_pnl': value('todayGross'),
            'today_fees': value('todayFees'),
            'today_trades_count': value('todayTradesCount'),
            'positions_count': value('positionsCount'),
            'today_pnl': (today_net + open_gross) if today_net is not None and open_gross is not None else None,
            'pnl_day_boundary': 'BROKER_TRADING_DAY',
        }

    async def _selected_account_metadata(self):
        key = getattr(self, '_session_key', None)
        cache_key = f'{key}:metadata'
        async with _METADATA_LOCKS.setdefault(cache_key, asyncio.Lock()):
            cached = _SESSION_CACHE.get(key, {}) if key else {}
            hit = bool(cached.get('selected_account') and time.monotonic() < cached.get('account_expiry', 0))
            context = order_request_context.get()
            if context:
                context.metrics['account_metadata_cache_hit'] = hit
            if hit:
                return dict(cached['selected_account'])
            redis = redis_manager.client
            redis_key = f'tradelocker:account-metadata:{key}'
            if key and redis is not None:
                shared = await redis.get(redis_key)
                if shared:
                    selected = json.loads(shared)
                    if str(selected.get('id')) == self.account_id and str(selected.get('accNum')) == str(self.acc_num):
                        _SESSION_CACHE.setdefault(key, {}).update(selected_account=selected, account_expiry=time.monotonic() + 60)
                        if context:
                            context.metrics['account_metadata_cache_hit'] = True
                        return dict(selected)
            async def load_accounts():
                rows = (await self._request('GET', '/trade/accounts')).get('d')
                if not isinstance(rows, list):
                    raise ValueError('TradeLocker account list unavailable')
                return [{k: row[k] for k in ('id', 'accNum', 'name', 'currency') if k in row}
                        for row in rows if isinstance(row, dict)]
            # /trade/accounts is selected by accNum (not the login-wide list).
            accounts = await shared_cached(f'tradelocker:accounts:v2:{key}', 3600, load_accounts) if key else await load_accounts()
            if not isinstance(accounts, list):
                raise ValueError('TradeLocker account list unavailable; account validation failed closed')
            selected = next((x for x in accounts if isinstance(x, dict) and str(x.get('id')) == self.account_id), None)
            if not selected or (selected.get('accNum') is not None and str(selected['accNum']) != str(self.acc_num)):
                raise ValueError('TradeLocker selected accountId/accNum is not available for these credentials')
            # Retain stable identity only; equity/balance ALWAYS come from /state.
            selected = {k: selected[k] for k in ('id', 'accNum', 'name', 'currency') if k in selected}
            if key:
                _SESSION_CACHE.setdefault(key, {}).update(selected_account=selected, account_expiry=time.monotonic() + 3600)
                if redis is not None:
                    await redis.set(redis_key, json.dumps(selected), ex=3600)
            return dict(selected)


    async def test_connection(self):
        try:
            info = await self.get_account_info()
            account = info['account']
            return BrokerConnectionResult(True, 'TradeLocker authenticated and selected trading account verified.',
                account_login=self.account_id, server=self.server, currency=account.get('currency'),
                balance=info['balance'],
                equity=info['equity'],
                raw={'environment': self.environment, 'account': account, 'state': info['state'],
                     'account_id': self.account_id, 'acc_num': self.acc_num})
        except Exception as exc:
            return BrokerConnectionResult(False, str(exc), account_login=self.account_id or self.email,
                server=self.server, raw={'provider': 'TRADELOCKER'})

    async def _instruments(self):
        self._require_selected()
        if self._instrument_cache is None:
            key = getattr(self, '_session_key', None)
            cached = _SESSION_CACHE.get(key, {}) if key else {}
            if cached.get('instruments') and time.monotonic() < cached.get('instruments_expiry', 0):
                self._instrument_cache = cached['instruments']
            else:
                client = redis_manager.client
                shared_key = f'tradelocker:metadata:{key}:instruments' if key else None
                shared = await client.get(shared_key) if client is not None and shared_key else None
                if shared:
                    try:
                        data = json.loads(shared)
                    except (TypeError, ValueError):
                        data = None
                    if isinstance(data, list):
                        self._instrument_cache = data
                if self._instrument_cache is None:
                    async def load_instruments():
                        result = await self._request('GET', f'/trade/accounts/{self.account_id}/instruments')
                        data = result.get('d') or {}
                        if not isinstance(data, dict) or not isinstance(data.get('instruments'), list):
                            raise RuntimeError('TradeLocker instruments response missing valid instruments list')
                        return data['instruments']
                    self._instrument_cache = await shared_cached(f'tradelocker:instruments:v2:{key}', 1800, load_instruments) if key else await load_instruments()
                    if client is not None and shared_key:
                        await client.set(shared_key, json.dumps(self._instrument_cache), ex=1800)
                if key:
                    _SESSION_CACHE.setdefault(key, {}).update(instruments=self._instrument_cache, instruments_expiry=time.monotonic() + 1800)
        return self._instrument_cache

    async def get_symbols(self, query=None, limit=200):
        data = []
        for inst in await self._instruments():
            symbol = str(inst.get('name') or inst.get('symbol') or '').strip()
            if not symbol or (query and query.upper() not in symbol.upper()):
                continue
            routes = inst.get('routes') or []
            data.append({'symbol': symbol, 'symbol_name': symbol, 'trading_symbol': symbol,
                'instrument_key': str(inst.get('tradableInstrumentId') or ''),
                'tradableInstrumentId': inst.get('tradableInstrumentId'), 'routes': routes,
                'description': inst.get('description'), 'metadata_json': inst})
            if len(data) >= limit:
                break
        return data

    async def _instrument(self, symbol):
        target = ''.join(c for c in symbol.upper() if c.isalnum())
        for inst in await self._instruments():
            name = str(inst.get('name') or inst.get('symbol') or '')
            if name.upper() == symbol.upper():
                return inst
        matches = [x for x in await self._instruments() if ''.join(c for c in str(x.get('name') or x.get('symbol') or '').upper() if c.isalnum()) == target]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(f'TradeLocker symbol {symbol!r} maps to multiple broker instruments; select an exact symbol.')
        # Canonical symbol plus this broker's suffix: NAS100 -> NAS100.X, US30 -> US30.X (never US300.X).
        suffixed = [x for x in await self._instruments()
                    if re.split(r'[^A-Z0-9]', str(x.get('name') or x.get('symbol') or '').upper(), maxsplit=1)[0] == target]
        if target and len(suffixed) == 1:
            return suffixed[0]
        if target and len(suffixed) > 1:
            raise ValueError(f'TradeLocker symbol {symbol!r} has multiple suffixed matches; select exact broker symbol.')
        # Allow a canonical six-letter FX/metal symbol to resolve to a single
        # account-specific suffix (XAUUSD -> XAUUSD.X). Never guess if ambiguous.
        if len(target) == 6 and target.isalpha():
            suffix_matches = [inst for inst in await self._instruments()
                              if ''.join(c for c in str(inst.get('name') or inst.get('symbol') or '').upper()
                                         if c.isalnum()).startswith(target)]
            if len(suffix_matches) == 1:
                return suffix_matches[0]
            if len(suffix_matches) > 1:
                raise ValueError(f'TradeLocker symbol {symbol!r} has multiple suffixed matches; select exact broker symbol.')
        raise ValueError(f'TradeLocker symbol {symbol!r} not found or ambiguous. Choose the exact broker symbol.')

    async def get_instrument_details(self, symbol):
        """Read-only GET /trade/instruments/{id}?routeId=<TRADE> for ONE account (specs differ per
        account/broker). Stable metadata: cached 6 hours and warmed by the funded background sync, so the
        funded contract-specification check does not need a broker request while an order waits."""
        self._require_selected()
        inst = await self._instrument(symbol)
        iid, route = inst['tradableInstrumentId'], self._route(inst, 'TRADE')
        key = getattr(self, '_session_key', None)

        async def load():
            data = (await self._request('GET', f'/trade/instruments/{iid}', params={'routeId': route})).get('d')
            if not isinstance(data, dict):
                raise RuntimeError('TradeLocker instrument details response invalid')
            return data
        details = await shared_cached(f'tradelocker:instrument-details:v1:{key}:{iid}:{route}', 21600, load) if key else await load()
        return {**details, 'name': inst.get('name') or inst.get('symbol'), 'tradableInstrumentId': iid}

    @staticmethod
    def _route(inst, route_type):
        routes = inst.get('routes') or []
        for route in routes:
            if isinstance(route, dict) and str(route.get('type') or route.get('routeType') or route.get('name') or '').upper() == route_type:
                return route.get('id') or route.get('routeId')
        raise ValueError(f'TradeLocker {route_type} route unavailable for selected instrument; refusing order.')

    async def get_quote(self, symbol):
        await self._config()
        inst = await self._instrument(symbol)
        # Alerts and position management may poll the same account/instrument.
        # Do not return a cached quote as fresh; the winning worker publishes it
        # on the existing account-scoped quote bus for both consumers.
        redis = redis_manager.client
        if redis is not None and order_request_context.get() is None:
            await self._yield_background()
            if await self._cooldown():
                raise RuntimeError('TradeLocker quote polling deferred during broker cooldown')
            key = f'tradelocker:quote-poll:{self._session_key}:{inst["tradableInstrumentId"]}'
            if not await redis.set(key, '1', nx=True, px=2000):
                raise RuntimeError('TradeLocker quote already polled by another worker')
        result = await self._request('GET', '/trade/quotes', params={'routeId': self._route(inst, 'INFO'), 'tradableInstrumentId': inst['tradableInstrumentId']})
        q = result.get('d') or {}
        return {'symbol': symbol, 'bid': q.get('bp'), 'ask': q.get('ap'), 'raw': q}

    async def place_market_order(self, order_request: BrokerOrderRequest):
        # Feature flag deliberately defaults to OFF, including demo accounts.
        if os.environ.get('TRADELOCKER_ORDER_EXECUTION_ENABLED', 'false').lower() != 'true':
            return BrokerOrderResult(False, 'REJECTED', 'TradeLocker order execution is disabled until demo reconciliation is validated.')
        if self.environment == 'live' and os.environ.get('TRADELOCKER_LIVE_EXECUTION_ENABLED', 'false').lower() != 'true':
            return BrokerOrderResult(False, 'REJECTED', 'TradeLocker live order execution is not enabled.')
        try:
            self._require_selected()
            inst = await self._instrument(order_request.symbol)
            if order_request.qty <= 0:
                raise ValueError('Order quantity must be positive')
            side = order_request.side.lower()
            if side not in ('buy', 'sell'):
                raise ValueError('Order side must be BUY or SELL')
            if order_request.order_type.upper() != 'MARKET':
                raise ValueError('This adapter currently supports MARKET execution only')
            body = {'qty': float(order_request.qty), 'routeId': self._route(inst, 'TRADE'),
                'side': side, 'validity': 'IOC', 'type': 'market', 'price': 0,
                'tradableInstrumentId': inst['tradableInstrumentId']}
            if order_request.stop_loss is not None:
                body.update(stopLoss=float(order_request.stop_loss), stopLossType='absolute')
            if order_request.target is not None:
                body.update(takeProfit=float(order_request.target), takeProfitType='absolute')
            if order_request.idempotency_key:
                body['strategyId'] = 'AX-' + hashlib.sha256(str(order_request.idempotency_key).encode()).hexdigest()[:28]
            result = await self._request('POST', f'/trade/accounts/{self.account_id}/orders', body=body)
            acknowledgement = result.get('d')
            if not isinstance(acknowledgement, dict):
                raise httpx.TransportError('TradeLocker order response has invalid data; reconcile before retrying')
            order_id = str(acknowledgement.get('orderId') or '')
            if not order_id:
                raise httpx.TransportError('TradeLocker order response has no orderId; reconcile before retrying')
            context = order_request_context.get()
            logger.info('TRADELOCKER_ORDER deployment=%s account=%s order_id=%s outcome=ack_pending_fill',
                        context.metrics.get('deployment_id') if context else None,
                        context.account_id if context else self.account_id, order_id)
            return BrokerOrderResult(True, 'PLACED', 'TradeLocker order accepted; broker fill confirmation pending.', broker_order_id=order_id,
                raw_response={'orderId': order_id, 'requires_reconciliation': True,
                              'resolved_symbol': str(inst.get('name') or inst.get('symbol') or order_request.symbol),
                              'tradableInstrumentId': inst['tradableInstrumentId']})
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            # A POST may reach the broker before the response is lost. Never
            # permit automatic duplicate sending for this same signal.
            return BrokerOrderResult(False, 'UNCERTAIN', f'TradeLocker entry outcome unknown; reconcile manually before retry: {exc}',
                                     raw_response={'requires_reconciliation': True, 'order_outcome_unknown': True})
        except TimeoutError as exc:
            # Raised only before the request is sent: an expiry after the send is a TransportError above.
            return BrokerOrderResult(False, 'SKIPPED', f'Signal expired before TradeLocker submission: {exc}')
        except Exception as exc:
            return BrokerOrderResult(False, 'ERROR', str(exc))

    def protection_execution_enabled(self):
        """Same safety gates as close_position/place_market_order."""
        return not (os.environ.get('TRADELOCKER_ORDER_EXECUTION_ENABLED', 'false').lower() != 'true' or (self.environment == 'live' and os.environ.get('TRADELOCKER_LIVE_EXECUTION_ENABLED', 'false').lower() != 'true'))

    async def cancel_order(self, order_id):
        """Cancel ONE pending order: DELETE /trade/orders/{orderId} (TradeLocker public API v2.11).

        Documented only for orders not yet executed; the response for an already-final order is not
        documented, so the caller must always reconcile with a fresh /orders read and never assume
        the outcome. Never retried here (writes are never retried by _request).
        """
        if not self.protection_execution_enabled():
            return BrokerOrderResult(False, 'REJECTED', 'TradeLocker order cancellation disabled by safety gate.')
        if not str(order_id).isdigit():
            return BrokerOrderResult(False, 'REJECTED', 'TradeLocker cancel requires a numeric order ID.')
        try:
            await self._request('DELETE', f'/trade/orders/{order_id}')
            return BrokerOrderResult(True, 'PLACED', 'Cancel requested; reconcile actual order state.', broker_order_id=str(order_id), raw_response={'requires_reconciliation': True})
        except httpx.TransportError as exc:
            return BrokerOrderResult(False, 'UNCERTAIN', f'TradeLocker cancel outcome unknown: {exc}')
        except RuntimeError as exc:
            # HTTP rejection or a pre-send rate-limit refusal: not cancelled by this request.
            return BrokerOrderResult(False, 'REJECTED', f'TradeLocker cancel rejected: {exc}')
        except Exception as exc:
            return BrokerOrderResult(False, 'UNCERTAIN', f'TradeLocker cancel outcome unknown: {exc}')

    async def close_position(self, position_id_or_symbol, side, qty):
        if not self.protection_execution_enabled():
            return BrokerOrderResult(False, 'REJECTED', 'TradeLocker position closing disabled by safety gate.')
        if not str(position_id_or_symbol).isdigit():
            return BrokerOrderResult(False, 'REJECTED', 'TradeLocker close requires numeric position ID, never a symbol.')
        try:
            if qty < 0:
                raise ValueError('Close quantity cannot be negative')
            await self._request('DELETE', f'/trade/positions/{position_id_or_symbol}', body={'qty': float(qty)})
            return BrokerOrderResult(True, 'PLACED', 'Close requested; reconcile actual position quantity.', broker_order_id=str(position_id_or_symbol), raw_response={'requires_reconciliation': True})
        except Exception as exc:
            # A timeout/transport failure can occur AFTER the broker accepted the
            # DELETE. Never retry a partial close blindly; reconcile first.
            return BrokerOrderResult(False, 'UNCERTAIN', f'TradeLocker close outcome unknown: {exc}')

    @staticmethod
    def _map_table_rows(key, config_key, rows, config):
        fields = config.get(config_key) or []
        if isinstance(fields, dict):
            fields = fields.get('columns') or fields.get('fields') or []
        columns = [str(c.get('name') or c.get('id')) if isinstance(c, dict) else str(c) for c in fields]
        if not columns:
            raise TradeLockerSchemaMismatch(f'TradeLocker {config_key} column metadata unavailable')
        mapped = []
        for index, row in enumerate(rows):
            if isinstance(row, list):
                if len(row) != len(columns):
                    raise TradeLockerSchemaMismatch(
                        f'TradeLocker {key} row/schema length mismatch at row {index}: '
                        f'{len(columns)} columns vs {len(row)} values'
                    )
                mapped.append(dict(zip(columns, row)))
            elif isinstance(row, dict):
                mapped.append(row)
            else:
                raise RuntimeError(f'TradeLocker {key} returned an unexpected row shape at row {index} ({type(row).__name__})')
        return mapped

    async def _table(self, key, config_key, *, params=None):
        self._require_selected()
        memo = sync_read_memo.get() if order_request_context.get() is None else None
        if memo is None:
            return await self._read_table(key, config_key, params=params)
        slot = (str(self.account_id), key)
        if slot not in memo:
            memo[slot] = await self._read_table(key, config_key, params=params)
        return [dict(row) for row in memo[slot]]

    async def _read_table(self, key, config_key, *, params=None):
        last_mismatch = None
        for attempt in range(2):
            config = await self._config() if attempt == 0 else await self._refresh_config_metadata()
            response = await self._request('GET', f'/trade/accounts/{self.account_id}/{key}', params=params)
            payload = response.get('d') if isinstance(response, dict) else None
            if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
                response_keys = sorted(str(name) for name in payload.keys())[:20] if isinstance(payload, dict) else []
                logger.error(
                    'TRADELOCKER_TABLE_SCHEMA_MISMATCH account_suffix=%s table=%s payload_type=%s payload_keys=%s rows_type=%s',
                    str(self.account_id)[-4:], key, type(payload).__name__, response_keys,
                    type(payload.get(key)).__name__ if isinstance(payload, dict) else 'unavailable',
                )
                raise RuntimeError(
                    f'TradeLocker {key} response schema mismatch: payload={type(payload).__name__}, '
                    f'keys={response_keys}, rows={type(payload.get(key)).__name__ if isinstance(payload, dict) else "unavailable"}; '
                    'cannot infer zero open positions'
                )
            try:
                mapped = self._map_table_rows(key, config_key, payload[key], config)
                if attempt:
                    logger.info('TRADELOCKER_TABLE_SCHEMA_RECOVERED account_suffix=%s table=%s retry=1 rows=%s',
                                str(self.account_id)[-4:], key, len(mapped))
                return mapped
            except TradeLockerSchemaMismatch as exc:
                last_mismatch = exc
                logger.warning('TRADELOCKER_TABLE_SCHEMA_RETRY account_suffix=%s table=%s attempt=%s error=%s',
                               str(self.account_id)[-4:], key, attempt + 1, str(exc))
                if attempt == 0:
                    continue
                raise
        raise last_mismatch or RuntimeError(f'TradeLocker {key} schema cannot be verified')

    async def get_positions(self, symbol=None):
        positions = await self._table('positions', 'positionsConfig')
        protection_orders = []
        if positions:
            try:
                protection_orders = await self.get_orders()
            except Exception as exc:
                logger.warning('TRADELOCKER_PROTECTION account=%s outcome=unverified error_type=%s', self.account_id, type(exc).__name__)
        instruments = await self._instruments()
        by_id = {str(inst.get('tradableInstrumentId')): inst for inst in instruments
                 if inst.get('tradableInstrumentId') is not None}
        selected_id = None
        if symbol:
            selected_id = str((await self._instrument(symbol))['tradableInstrumentId'])
        normalized = []
        for raw in positions:
            instrument_id = str(raw.get('tradableInstrumentId') or '')
            if selected_id is not None and instrument_id != selected_id:
                continue
            if not raw.get('id') or not instrument_id or raw.get('qty') is None:
                raise RuntimeError('TradeLocker position missing id, instrument id or quantity; refusing unsafe sync')
            inst = by_id.get(instrument_id)
            if inst is None:
                # Broker truth must still count an instrument that this cached
                # catalogue cannot name; never silently hide an open position.
                name = f'TRADELOCKER_INSTRUMENT_{instrument_id}'
            else:
                name = str(inst.get('name') or inst.get('symbol') or '').strip()
                if not name:
                    raise RuntimeError('TradeLocker instrument has no symbol; refusing unsafe sync')
            from .tradelocker_protection import verify_protection
            protection = verify_protection(raw, protection_orders)
            protection['checked_at'] = datetime.now(timezone.utc).isoformat()
            normalized.append({**raw, 'symbol': name, 'broker_position_id': str(raw['id']), 'protection': protection})
            if protection['status'] != 'VERIFIED':
                logger.warning('TRADELOCKER_PROTECTION account=%s position=%s outcome=unverified', self.account_id, raw['id'])
        return normalized

    async def get_orders(self):
        # Non-final orders only; final fills are fetched selectively when the
        # DB still has a PLACED/UNCONFIRMED entry.
        return await self._table('orders', 'ordersConfig')

    async def get_order_history(self, broker_order_ids, *, strategy_ids=(), position_ids=()):
        ids = {str(x) for x in broker_order_ids if x is not None}
        strategies = {str(x) for x in strategy_ids if x}
        position_set = {str(x) for x in position_ids if x}
        if not ids and not strategies and not position_set:
            return []
        now_ms = int(time.time() * 1000)
        final = await self._table('ordersHistory', 'ordersHistoryConfig',
                                  params={'from': now_ms - 2 * 86400000, 'to': now_ms})
        return [order for order in final if str(order.get('id') or '') in ids
                or str(order.get('strategyId') or '') in strategies
                or str(order.get('positionId') or '') in position_set]

    async def get_open_positions_raw(self):
        """Read-only open positions exactly as configured by positionsConfig (includes openDate)."""
        return await self._table('positions', 'positionsConfig')

    _CLOSED_TRADES_PAGE_CAP = 250  # 20 rows/page => 5,000 closes; more is reported as incomplete

    async def get_closed_trades_history(self, *, max_pages=None, since_ms=None):
        """Complete closed-trade report (read-only GET), newest first, cursor-paginated by lastTradeId.

        Verified on a DEMO account (2026-12-10): every row carries profit, commission, swap and
        netProfit (= profit + commission + swap, so fees are counted exactly once), open/close epoch
        milliseconds and positionId. A day's netProfit sum equals /state todayNet and its commission
        sum equals todayFees. Returns {'rows', 'complete', 'pages'}; complete=False when the page cap
        stopped the walk, so callers can fail closed instead of using partial history. With since_ms the
        walk stops once a page reaches closes older than since_ms (rows are newest first), which is
        complete for every close at/after since_ms.
        """
        self._require_selected()
        cap = int(max_pages or self._CLOSED_TRADES_PAGE_CAP)
        key = (id(asyncio.get_running_loop()), getattr(self, 'environment', None), getattr(self, '_session_key', None),
               str(self.account_id), str(self.acc_num), since_ms, cap)
        running = _HISTORY_INFLIGHT.get(key)
        if running is None:
            running = asyncio.ensure_future(self._walk_closed_trades_history(cap, since_ms))
            _HISTORY_INFLIGHT[key] = running
            running.add_done_callback(lambda _f, k=key: _HISTORY_INFLIGHT.pop(k, None))
        result = await asyncio.shield(running)
        return {**result, 'rows': list(result['rows'])}

    async def _close_history_page(self, params, budget_until):
        """One report page. On a broker 429/cooldown, wait out the shared cooldown and retry THIS page
        (the walk keeps its progress) until the walk budget ends; then fail closed (never partial)."""
        while True:
            try:
                return await self._request('GET', '/trade/reports/close-trades-history', params=params or None)
            except RuntimeError as exc:
                text = str(exc).lower()
                if '429' not in text and 'rate limit' not in text and 'allowance' not in text and 'pacing' not in text \
                        and 'deferred' not in text:
                    raise
                wait = max(5.0, float(await self._cooldown() or 0)) + random.uniform(0, 1)
                if time.time() + wait >= budget_until:
                    raise RuntimeError(f'TradeLocker close-trades-history rate limited (HTTP 429) beyond the walk budget; '
                                       f'history cannot be trusted: {exc}') from None
                logger.warning('TRADELOCKER_HISTORY_PAGE_RETRY account=%s wait_s=%.1f reason=%s', self.account_id, wait, text[:120])
                await asyncio.sleep(wait)

    async def _walk_closed_trades_history(self, cap, since_ms):
        await self._config()
        try:
            budget = max(30, min(300, int(os.environ.get('TRADELOCKER_HISTORY_WALK_BUDGET_SECONDS', '150'))))
        except ValueError:
            budget = 150
        budget_until = time.time() + budget
        rows, seen, params = [], set(), {}
        for page_no in range(1, cap + 1):
            data = await self._close_history_page(params, budget_until)
            page = data.get('data') if isinstance(data, dict) else None
            if not isinstance(page, list):
                response_keys = sorted(str(name) for name in data.keys())[:20] if isinstance(data, dict) else []
                logger.error(
                    'TRADELOCKER_CLOSE_HISTORY_SCHEMA_MISMATCH account_suffix=%s page=%s response_type=%s response_keys=%s data_type=%s',
                    str(self.account_id)[-4:], page_no, type(data).__name__, response_keys, type(page).__name__,
                )
                raise RuntimeError(
                    f'TradeLocker close-trades-history response schema mismatch on page {page_no}: '
                    f'response={type(data).__name__}, keys={response_keys}, data={type(page).__name__}'
                )
            for row_index, row in enumerate(page):
                if not isinstance(row, dict) or not row.get('closeTradeId'):
                    row_keys = sorted(str(name) for name in row.keys())[:20] if isinstance(row, dict) else []
                    logger.error(
                        'TRADELOCKER_CLOSE_HISTORY_ROW_INVALID account_suffix=%s page=%s row_index=%s row_type=%s row_keys=%s',
                        str(self.account_id)[-4:], page_no, row_index, type(row).__name__, row_keys,
                    )
                    raise RuntimeError(
                        f'TradeLocker close-trades-history row {row_index} on page {page_no} is missing closeTradeId '
                        f'(row={type(row).__name__}, keys={row_keys})'
                    )
                key = str(row['closeTradeId'])
                if key not in seen:
                    seen.add(key)
                    rows.append(row)
            if since_ms is not None and page and any(int(r.get('closeMilliseconds') or 0) < int(since_ms) for r in page):
                return {'rows': rows, 'complete': True, 'pages': page_no}
            cursor = (((data.get('links') or {}).get('next') or {}).get('params') or {}).get('lastTradeId')
            if not page or not cursor:
                return {'rows': rows, 'complete': True, 'pages': page_no}
            if str(cursor) == str(params.get('lastTradeId')):
                logger.error(
                    'TRADELOCKER_CLOSE_HISTORY_CURSOR_STALLED account_suffix=%s page=%s cursor_present=%s',
                    str(self.account_id)[-4:], page_no, bool(cursor),
                )
                raise RuntimeError(
                    f'TradeLocker close-trades-history pagination cursor stalled on page {page_no}; history is incomplete'
                )
            params = {'lastTradeId': str(cursor)}
        return {'rows': rows, 'complete': False, 'pages': cap}

    # Broker candles are independent from the MT5/cTrader data and order paths.
    # TradeLocker /trade/history is a date-range API, not a count-based one.
    _HISTORY_RESOLUTIONS = {
        'm1': ('1m', 60), '1m': ('1m', 60),
        'm5': ('5m', 300), '5m': ('5m', 300),
        'm15': ('15m', 900), '15m': ('15m', 900),
        'm30': ('30m', 1800), '30m': ('30m', 1800),
        'h1': ('1H', 3600), '1h': ('1H', 3600),
        'h4': ('4H', 14400), '4h': ('4H', 14400),
        'd1': ('1D', 86400), '1d': ('1D', 86400),
    }

    @classmethod
    def _history_resolution(cls, timeframe):
        result = cls._HISTORY_RESOLUTIONS.get(str(timeframe).strip().lower())
        if result is None:
            raise ValueError(f'Unsupported TradeLocker timeframe: {timeframe}')
        return result

    @staticmethod
    def _normalize_history_bars(raw_bars, *, symbol, before_ms=None):
        """Only accept complete, correctly ordered, finite OHLC candles.

        An M5 candle whose close equals its low is valid and MUST NOT be
        rejected merely for that equality. Preserve raw REST OHLC for audits.
        """
        if not isinstance(raw_bars, list):
            raise ValueError('TradeLocker history barDetails must be a list')
        by_timestamp = {}
        for bar in raw_bars:
            if not isinstance(bar, dict) or any(k not in bar or bar[k] is None for k in ('t', 'o', 'h', 'l', 'c')):
                logger.warning('Skipping incomplete TradeLocker history bar')
                continue
            try:
                timestamp_ms = int(bar['t'])
                open_, high, low, close = (float(bar[k]) for k in ('o', 'h', 'l', 'c'))
                volume = float(bar['v']) if bar.get('v') is not None else None
                valid = (
                    timestamp_ms > 1_000_000_000_000
                    and (before_ms is None or timestamp_ms < before_ms)
                    and all(math.isfinite(x) and x > 0 for x in (open_, high, low, close))
                    and low <= min(open_, close) <= high
                    and low <= max(open_, close) <= high
                    and (volume is None or (math.isfinite(volume) and volume >= 0))
                )
                if not valid:
                    raise ValueError('invalid timestamp or OHLC range')
                timestamp = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
            except (ValueError, TypeError, OverflowError, OSError):
                logger.warning('Skipping invalid TradeLocker history OHLC/timestamp')
                continue
            by_timestamp[timestamp_ms] = {
                'symbol': symbol, 'candle_time': timestamp,
                'open': open_, 'high': high, 'low': low, 'close': close,
                'volume': volume,
                'raw_payload': {'provider': 'TRADELOCKER', 't': timestamp_ms,
                                'o': bar['o'], 'h': bar['h'], 'l': bar['l'],
                                'c': bar['c'], 'v': bar.get('v')},
            }
        return [by_timestamp[k] for k in sorted(by_timestamp)]

    async def _history_page(self, instrument, resolution, start_ms, end_ms, symbol, *, before_ms=None):
        response = await self._request('GET', '/trade/history', params={
            'routeId': self._route(instrument, 'INFO'),
            'tradableInstrumentId': instrument['tradableInstrumentId'],
            'resolution': resolution, 'from': start_ms, 'to': end_ms,
        })
        if response.get('s') == 'no_data':
            return [], (response.get('d') or {}).get('nb') or response.get('nb')
        payload = response.get('d') or {}
        return self._normalize_history_bars(payload.get('barDetails') or [], symbol=symbol, before_ms=before_ms), None

    async def get_rates(self, symbol, timeframe, count=300):
        """Keep the original single REST request for short live refreshes."""
        inst = await self._instrument(symbol)
        resolution, bar_seconds = self._history_resolution(timeframe)
        requested = max(1, int(count))
        end_ms = int(time.time() * 1000)
        # Short current-candle refresh remains unchanged. TradeLocker rejects
        # API windows that exceed 20,000 bars, hence the existing 6k cap.
        start_ms = end_ms - (max(1, min(requested, 6000)) * 2 + 10) * bar_seconds * 1000
        rows, _ = await self._history_page(inst, resolution, start_ms, end_ms, symbol)
        return rows[-requested:]

    async def get_rates_history(self, symbol, timeframe, count=300, *, before=None):
        """Background ONLY: cursor-based TradeLocker historical warmup.

        Runs on live_history_worker, not the strategy worker or every M5 tick.
        Every request is bounded below TradeLocker's 20k-bars/window limit;
        cursor uses the oldest returned *open timestamp*, never wall time.
        """
        inst = await self._instrument(symbol)
        resolution, bar_seconds = self._history_resolution(timeframe)
        required = max(1, min(int(count), 30_000))
        if before is None:
            end_ms = int(time.time() * 1000)
        elif isinstance(before, datetime):
            if before.tzinfo is None:
                raise ValueError('History before cursor must have UTC timezone')
            end_ms = int(before.timestamp() * 1000) - 1  # exclusive cursor
        else:
            raise ValueError('History before cursor must be a datetime')

        collected = {}
        page_bars = 1500
        # 20k M5 bars generally spans many weeks. Limit iteration and stop if
        # the broker repeatedly returns the same candles or no older data.
        max_pages = max(3, min(80, (required + page_bars - 1) // page_bars + 15))
        for _ in range(max_pages):
            remaining = required - len(collected)
            if remaining <= 0:
                break
            wanted = min(page_bars, remaining)
            # ~3x for overnight/weekend gaps. Always <20k nominal bars/API call.
            window_bars = min(19_000, wanted * 3 + 120)
            start_ms = end_ms - window_bars * bar_seconds * 1000
            rows, earlier_available = await self._history_page(
                inst, resolution, start_ms, end_ms, symbol, before_ms=end_ms + 1,
            )
            if not rows:
                # API may provide 'nb' pointing to the next available older bar.
                try:
                    older_ms = int(earlier_available)
                except (ValueError, TypeError):
                    break
                if not 1_000_000_000_000 < older_ms < start_ms:
                    break
                end_ms = older_ms
                continue
            # Keep newest requested bars in the page, then advance before the
            # OLDEST selected bar so an overlapping server page never loops.
            selected = rows[-wanted:]
            for row in selected:
                ms = int(row['candle_time'].timestamp() * 1000)
                collected[ms] = row
            oldest_ms = int(selected[0]['candle_time'].timestamp() * 1000)
            if oldest_ms >= end_ms:
                break
            end_ms = oldest_ms - 1
            if len(rows) < wanted and oldest_ms <= start_ms + bar_seconds * 1000:
                # Full requested time window was scanned, continue backwards.
                continue
        return [collected[k] for k in sorted(collected)][-required:]
