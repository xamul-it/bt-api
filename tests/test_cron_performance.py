from datetime import datetime, timezone
import pytest
from app.service.cron_performance import version_periods, period_metrics, execution_counts


def fill(day, qty=1, side='buy', intent='OPEN'):
    return dict(symbol='A', side=side, filled_qty=qty, filled_at=f'2026-10-{day:02}T15:00:00Z', intent=intent)


def version(day, params=1, commit='a'):
    return dict(effective_from_date=f'2026-10-{day:02}', strategy='S', stratargs={'period': params}, code_commit=commit)


def history(values, flows=None):
    return dict(timestamp=[datetime(2026, 10, day, 20, tzinfo=timezone.utc).timestamp() for day in range(1,len(values)+1)],
                equity=values, cashflow={} if flows is None else flows)


def test_periods_ignore_code_only_changes_and_await_first_new_entry():
    rows=[fill(2),fill(4,side='sell',intent='CLOSE')]
    periods,_=version_periods([version(1),version(3,commit='b')],rows)
    assert len(periods)==1
    periods,_=version_periods([version(1),version(3,params=2)],rows)
    assert len(periods)==2
    assert periods[1]['start'] is None
    periods,_=version_periods([version(1),version(3,params=2)],rows+[fill(5)])
    assert periods[1]['start'].startswith('2026-10-05')


def test_parameter_rollback_starts_new_period_and_no_fills_have_no_dates():
    periods,_=version_periods([version(1),version(3,2),version(5,1)], [fill(2),fill(4),fill(6)])
    assert periods[1]['start'].startswith('2026-10-06')
    assert version_periods([],[])[0]==[]


def test_equity_metrics_include_open_positions_and_neutralize_cash_deposits():
    period={'start':'2026-10-02T15:00:00Z'}
    result=period_metrics(period,history([100,110,210,189],{'CSD':[0,0,100,0]}),[fill(2)])
    assert result['total_return_pct']==pytest.approx(-1)
    assert result['max_drawdown_pct']==pytest.approx(-10)
    assert result['initial_equity']==100
    assert result['final_equity']==189
    assert result['trades']==0
    assert result['sessions']==3


def test_withdrawals_do_not_create_drawdown():
    result=period_metrics({'start':'2026-10-02T15:00:00Z'},history([100,50,55],{'CSW':[0,-50,0]}),[fill(2)])
    assert result['total_return_pct']==pytest.approx(10)
    assert result['max_drawdown_pct']==0


def test_missing_and_unclassified_flows_fail_closed():
    h=history([100,105]);h.pop('cashflow')
    assert period_metrics({'start':'2026-10-02T15:00:00Z'},h,[])['total_return_pct'] is None
    h=history([100,105],{'UNRECOGNIZED':[0,5]})
    assert period_metrics({'start':'2026-10-02T15:00:00Z'},h,[])['total_return_pct'] is None


def test_partial_history_does_not_invent_initial_capital():
    result=period_metrics({'start':'2026-09-01T15:00:00Z'},history([100,110]),[])
    assert result['observed_from'].startswith('2026-10-01')
    assert any('Copertura parziale' in message for message in result['notices'])
    assert result['total_return_pct']==pytest.approx(10)


def test_inherited_position_and_partial_closes_are_counted_once():
    fills=[fill(1,2),fill(3,1,'sell','CLOSE'),fill(4,1,'sell','CLOSE')]
    start=datetime(2026,10,2,tzinfo=timezone.utc);end=datetime(2026,10,5,tzinfo=timezone.utc)
    assert execution_counts(fills,start,end)==(1,['A'])


def test_profile_performance_uses_only_account_history_and_registered_fills():
    from contextlib import contextmanager
    from app.service import cron_performance as service
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, query, args):
            assert 'alpaca_order_cache' in query
            assert args == ('test-profile',)
        def fetchall(self):
            return [('A', 'buy', 1, datetime(2026, 10, 2, 15, tzinfo=timezone.utc), 'OPEN', 'buy_to_open')]
    class Connection:
        def cursor(self): return Cursor()
    class Repo:
        def list_assigned_portfolios(self): return [{'assigned_profile': 'test-profile', 'portfolio_key_id': 'test-account', 'paper': True}]
        def list_profile_param_versions(self, profile): return [version(1)]
        @contextmanager
        def connect(self): yield Connection()
    requests=[]
    def fetch(path, params, portfolio_key_id):
        requests.append((path, params, portfolio_key_id))
        return history([100,110]), None
    service._cache.clear()
    result=service.profile_performance(Repo(), 'test-profile', fetch)
    assert requests[0][0] == '/v2/account/portfolio/history'
    assert requests[0][2] == 'test-account'
    assert requests[0][1]['cashflow_types'] == 'ALL'
    assert result['scope'] == 'account'
    assert result['periods'][0]['total_return_pct'] == pytest.approx(10)
    service.profile_performance(Repo(), 'test-profile', fetch)
    assert len(requests) == 1


def test_duplicate_account_assignments_never_pick_one_implicitly():
    from app.service.cron_performance import profile_performance
    class Repo:
        def list_assigned_portfolios(self):
            return [{'assigned_profile': 'p', 'portfolio_key_id': 'a'}, {'assigned_profile': 'p', 'portfolio_key_id': 'b'}]
    result=profile_performance(Repo(), 'p', lambda *args, **kwargs: pytest.fail('unexpected broker request'))
    assert result['periods'] == []
    assert 'unico conto' in result['notice']


def test_profile_performance_route_passes_profile_and_repo(monkeypatch):
    from flask import Flask
    from app import watchtower, live
    from app.service import cron_performance
    calls=[]
    repository=object()
    monkeypatch.setattr(watchtower, '_require_repo', lambda: None)
    monkeypatch.setattr(watchtower, 'repo', repository)
    monkeypatch.setattr(cron_performance, 'profile_performance', lambda repo, profile, fetch: calls.append((repo, profile, fetch)) or {'profile': profile, 'periods': []})
    app=Flask(__name__)
    app.register_blueprint(watchtower.obs_bp, url_prefix='/dyn/obs')
    response=app.test_client().get('/dyn/obs/watchtower/cron/live/performance')
    assert response.status_code == 200
    assert response.json == {'profile': 'live', 'periods': []}
    assert calls == [(repository, 'live', live._alpaca_get)]
