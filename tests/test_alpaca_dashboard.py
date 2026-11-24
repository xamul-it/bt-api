from flask import Flask
import pytest
from app import live


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(live.al_bp, url_prefix='/al')
    monkeypatch.setattr(live, 'ENABLE_ORIGIN_CHECK', False)
    return app.test_client()


def test_contexts_never_expose_credentials(client, monkeypatch):
    monkeypatch.setattr(live.repo, 'available', lambda: True)
    monkeypatch.setattr(live.repo, 'list_alpaca_portfolios', lambda active_only: [dict(
        portfolio_key_id='p1', display_name='Mirror', paper=True,
        alpaca_api_key='secret-key', alpaca_secret_key='secret-secret', metadata={'secret': 'private'})])
    monkeypatch.setattr(live.repo, 'list_assigned_portfolios', lambda: [dict(portfolio_key_id='p1', assigned_profile='mirror')])
    response = client.get('/al/contexts')
    assert response.status_code == 200
    assert response.json == [dict(portfolio_key_id='p1', display_name='Mirror', paper=True, profile='mirror')]
    assert b'secret' not in response.data


def test_archive_only_returns_cached_or_empty_without_broker(client, monkeypatch, tmp_path):
    monkeypatch.setattr(live, 'ALPACA_CACHE_DIR', tmp_path)
    monkeypatch.setattr(live, '_resolve_portfolio_credentials', lambda key: ('key', 'secret', True, key, 'Account'))
    monkeypatch.setattr(live, '_alpaca_get', lambda *a, **k: pytest.fail('Archive must not call Alpaca'))
    url = '/al/portfolio-history?portfolio_key_id=p&timeframe=5Min&archive_only=true&start=2026-01-01T00:00:00Z&end=2026-02-01T00:00:00Z'
    response = client.get(url)
    assert response.status_code == 200 and response.json['points'] == []
    path = live._portfolio_history_cache_path('p', '5Min', 'market_hours')
    live._store_history(path, [{'timestamp': '2026-01-02T00:00:00Z', 'equity': 100}], '5Min', 'market_hours', 100)
    response = client.get(url)
    assert response.json['points'][0]['equity'] == 100
    assert response.json['cache']['mode'] == 'local'


def test_scheduled_archive_keeps_existing_history_and_all_sessions(monkeypatch, tmp_path):
    monkeypatch.setattr(live, 'ALPACA_CACHE_DIR', tmp_path)
    monkeypatch.setattr(live.repo, 'available', lambda: True)
    monkeypatch.setattr(live.repo, 'list_alpaca_portfolios', lambda active_only: [{'portfolio_key_id': 'p'}])
    calls = []
    def fetch(path, params, portfolio_key_id):
        calls.append(params['intraday_reporting'])
        return {'timestamp': [1767225600], 'equity': [123], 'timeframe': '5Min'}, None
    monkeypatch.setattr(live, '_alpaca_get', fetch)
    cache = live._portfolio_history_cache_path('p', '5Min', 'market_hours')
    live._store_history(cache, [{'timestamp': '2025-01-01T00:00:00Z', 'equity': 100}], '5Min', 'market_hours', 100)
    live.archive_portfolio_history()
    assert calls == ['market_hours', 'extended_hours', 'continuous']
    assert len(live._load_json(cache, {})['points']) == 2


def test_trading_calendar_uses_local_holidays_early_close_and_reports_missing(client, monkeypatch, tmp_path):
    import json
    monkeypatch.setattr(live, 'SHARED_CONFIG_PATH', tmp_path)
    (tmp_path / 'cache').mkdir()
    (tmp_path / 'cache' / 'alpaca_calendar_cache.json').write_text(json.dumps({'months': {
        '2026-11': {'days': {'2026-11-27': {'open': '2026-11-27T09:30:00', 'close': '2026-11-27T13:00:00'}}}
    }}))
    response = client.get('/al/trading-calendar?start=2026-11-26&end=2026-12-01')
    assert response.status_code == 200
    assert response.json['covered_months'] == ['2026-11']
    assert response.json['missing_months'] == ['2026-12']
    assert '2026-11-26' not in response.json['days']
    session = response.json['days']['2026-11-27']
    assert session['ah'] == 1795802400  # 18:00 UTC, 13:00 New York
    assert session['close'] - session['ah'] == 4 * 3600


@pytest.mark.parametrize('available,exception,status', [(False, None, 503), (True, ValueError('unknown'), 404), (True, RuntimeError('offline'), 503)])
def test_explicit_context_never_falls_back_to_environment(client, monkeypatch, available, exception, status):
    monkeypatch.setattr(live.repo, 'available', lambda: available)
    def resolve(_):
        raise exception
    monkeypatch.setattr(live.repo, 'resolve_alpaca_portfolio', resolve)
    monkeypatch.setattr(live.requests, 'get', lambda *a, **k: pytest.fail('Must not contact fallback account'))
    response = client.get('/al/orders?portfolio_key_id=unknown')
    assert response.status_code == status


@pytest.mark.parametrize('paper,host', [(True, 'https://paper-api.alpaca.markets'), (False, 'https://api.alpaca.markets')])
def test_selected_account_controls_host_and_credentials(client, monkeypatch, paper, host):
    monkeypatch.setattr(live, '_resolve_portfolio_credentials', lambda key: ('chosen', 'secret', paper, key, 'Account'))
    seen = []
    class Response:
        status_code = 200
        def json(self):
            return [{'id': 'order1'}]
    def get(url, **kwargs):
        seen.append((url, kwargs))
        return Response()
    monkeypatch.setattr(live.requests, 'get', get)
    response = client.get('/al/orders?portfolio_key_id=p1&after=2026-10-20T00:00:00Z')
    assert response.status_code == 200
    assert response.json['orders'] == [{'id': 'order1'}]
    assert seen[0][0] == f'{host}/v2/orders'
    assert seen[0][1]['headers']['APCA-API-KEY-ID'] == 'chosen'
    assert seen[0][1]['params']['after'] == '2026-10-20T00:00:00Z'


def test_orders_reject_invalid_filters_before_contacting_broker(client, monkeypatch):
    monkeypatch.setattr(live, '_alpaca_get', lambda *a, **k: pytest.fail('Invalid request reached broker'))
    for query in ('', '?portfolio_key_id=p&status=bad', '?portfolio_key_id=p&after=bad'):
        assert client.get('/al/orders' + query).status_code == 400


def test_order_limit_is_explicit(client, monkeypatch):
    monkeypatch.setattr(live, '_alpaca_get', lambda *a, **k: ([{'id': str(i)} for i in range(500)], None))
    response = client.get('/al/orders?portfolio_key_id=p')
    assert response.json['truncated'] is True


@pytest.mark.parametrize('candidate,allowed,expected', [
    ('https://bt-dash.ilz.it/dash/#/Alpaca', 'https://bt-dash.ilz.it', True),
    ('https://bt-dash.ilz.it:443/dash/', 'https://bt-dash.ilz.it', True),
    ('https://bt-dash.ilz.it.evil.test/dash/', 'https://bt-dash.ilz.it', False),
    ('http://bt-dash.ilz.it/dash/', 'https://bt-dash.ilz.it', False),
    ('https://ilz.duckdns.org:1443/dash/', 'https://ilz.duckdns.org:1443', True),
    ('https://ilz.duckdns.org/dash/#/Alpaca', 'https://ilz.duckdns.org', True),
    ('https://ilz.duckdns.org:443/dash/', 'https://ilz.duckdns.org', True),
    ('https://ilz.duckdns.org:1443/dash/', 'https://ilz.duckdns.org', False),
    ('https://ilz.duckdns.org:1443/dash/', 'https://ilz.duckdns.org:*', True),
    ('http://ilz.duckdns.org:1443/dash/', 'https://ilz.duckdns.org:*', False),
    ('https://ilz.duckdns.org.evil.test/dash/', 'https://ilz.duckdns.org:*', False),
    ('https://ilz.duckdns.org@evil.test/dash/', 'https://ilz.duckdns.org:*', False),
    ('https://ilz.duckdns.org:bad/dash/', 'https://ilz.duckdns.org:*', False),
    ('null', 'https://ilz.duckdns.org', False),
])
def test_origin_comparison(candidate, allowed, expected):
    assert live._origin_matches(candidate, allowed) is expected


def test_browser_referer_without_origin_is_accepted(client, monkeypatch):
    monkeypatch.setattr(live, 'ENABLE_ORIGIN_CHECK', True)
    monkeypatch.setattr(live, 'ALLOWED_ORIGINS', 'https://ilz.duckdns.org,https://ilz.duckdns.org:1443')
    monkeypatch.setattr(live.repo, 'available', lambda: True)
    monkeypatch.setattr(live.repo, 'list_alpaca_portfolios', lambda active_only: [])
    monkeypatch.setattr(live.repo, 'list_assigned_portfolios', lambda: [])
    response = client.get('/al/contexts', headers={'Referer': 'https://ilz.duckdns.org:1443/dash/'})
    assert response.status_code == 200
    response = client.get('/al/contexts', headers={
        'Origin': 'https://evil.test', 'Referer': 'https://ilz.duckdns.org:1443/dash/'})
    assert response.status_code == 403


def test_production_dashboard_origin_and_referer(client, monkeypatch):
    monkeypatch.setattr(live, 'ENABLE_ORIGIN_CHECK', True)
    monkeypatch.setattr(live, 'ALLOWED_ORIGINS', 'https://bt-dash.ilz.it,https://ilz.duckdns.org,https://ilz.duckdns.org:1443')
    monkeypatch.setattr(live.repo, 'available', lambda: True)
    monkeypatch.setattr(live.repo, 'list_alpaca_portfolios', lambda active_only: [])
    monkeypatch.setattr(live.repo, 'list_assigned_portfolios', lambda: [])
    for headers in ({'Referer': 'https://bt-dash.ilz.it/dash/'}, {'Origin': 'https://bt-dash.ilz.it'}):
        assert client.get('/al/contexts', headers=headers).status_code == 200
    assert client.get('/al/contexts', headers={'Origin': 'https://bt-dash.ilz.it.evil.test'}).status_code == 403
    assert client.get('/al/contexts', headers={'Origin': 'http://bt-dash.ilz.it'}).status_code == 403


def test_nontrade_activities_use_broker_date(client, monkeypatch, tmp_path):
    monkeypatch.setattr(live, 'ALPACA_CACHE_DIR', tmp_path)
    monkeypatch.setattr(live, '_resolve_portfolio_credentials', lambda key: ('key', 'secret', True, key, 'Account'))
    monkeypatch.setattr(live, '_alpaca_get', lambda *a, **k: ([{
        'id': 'deposit', 'activity_type': 'CSD', 'date': '2026-10-21', 'net_amount': '1000'
    }], None))
    response = client.get('/al/activities?portfolio_key_id=p&activity_types=CSD')
    assert response.status_code == 200
    assert response.json['activities'][0]['timestamp'].startswith('2026-10-21')
    assert response.json['activities'][0]['notional'] == 1000


def test_concurrent_activity_requests_preserve_both_cache_updates(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    monkeypatch.setattr(live, 'ALPACA_CACHE_DIR', tmp_path)
    monkeypatch.setattr(live, 'ENABLE_ORIGIN_CHECK', False)
    monkeypatch.setattr(live, '_resolve_portfolio_credentials', lambda key: ('key', 'secret', True, key, 'Account'))
    barrier = Barrier(2)

    def fetch(path, params, portfolio_key_id):
        barrier.wait(timeout=5)
        activity_type = params['activity_types']
        return [{'id': activity_type, 'activity_type': activity_type, 'date': '2026-10-21'}], None

    monkeypatch.setattr(live, '_alpaca_get', fetch)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(live.al_bp, url_prefix='/al')

    def request_activity(activity_type):
        with app.test_client() as client:
            response = client.get(f'/al/activities?portfolio_key_id=p&activity_types={activity_type}')
            return response.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(request_activity, ['FILL', 'CSD'])) == [200, 200]
    cache = live._load_json(live._activities_cache_path('p'), {})
    assert {item['id'] for item in cache['activities']} == {'FILL', 'CSD'}
