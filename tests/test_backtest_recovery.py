from datetime import date
from unittest.mock import Mock

import pytest
from flask import Flask


def test_day_recovery_route_accepts_a_missing_run_without_a_position(monkeypatch):
    import app.watchtower as watchtower
    from watchtower_runtime import WatchtowerRepository
    repo = Mock()
    repo.available.return_value = True
    service = Mock()
    def enqueue(profile, payload):
        WatchtowerRepository._manual_settlement_comment(payload.get('comment'))
        assert (profile, payload['trading_date']) == ('example', '2020-01-03')
        return {'id': 'job-1', 'status': 'queued'}
    service.enqueue_backtest_recovery.side_effect = enqueue
    monkeypatch.setattr(watchtower, 'repo', repo)
    monkeypatch.setattr(watchtower, 'calculation_service', service)
    app = Flask(__name__)
    app.register_blueprint(watchtower.obs_bp, url_prefix='/dyn/obs')
    client = app.test_client()
    url = '/dyn/obs/watchtower/cron/example/backtest-reruns'
    assert client.post(url, json={'comment': ' '}).status_code == 400
    result = client.post(url, json={'comment': 'recupero dopo fermo', 'trading_date': '2020-01-03', 'cash': 1000})
    assert result.status_code == 202
    assert result.json['id'] == 'job-1'
    repo.list_scheduled_entry_settlements.assert_not_called()


def test_recovery_requires_explicit_cash_only_when_unrecorded(monkeypatch):
    import app.service.calculation_job_service as module
    from app.service.calculation_job_service import CalculationJobService
    repo = Mock()
    repo.list_scheduled_entry_decisions.return_value = []
    service = CalculationJobService(Mock(), repo)
    monkeypatch.setattr(module.pbl, 'load_profile_env', lambda profile: {'STRAT': 'any.Strategy'})
    monkeypatch.setattr(service, 'create_job', lambda **kwargs: kwargs)
    payload = {'trading_date': '2020-01-03', 'comment': ' recupero '}
    with pytest.raises(ValueError, match='capitale'):
        service.enqueue_backtest_recovery('example', payload)
    job = service.enqueue_backtest_recovery('example', dict(payload, cash=1000))
    assert job['snapshot']['cash'] == 1000
    assert job['snapshot']['comment'] == 'recupero'
    assert job['snapshot']['previous_receipt'] is None
    assert job['kind'] == 'backtest_recovery'
    repo.list_scheduled_entry_decisions.return_value = [{
        'source': 'backtest', 'trading_date': '2020-01-03', 'payload': {'entry': {'sizing_capital': 2000}}}]
    assert service.enqueue_backtest_recovery('example', payload)['snapshot']['cash'] == 2000
    assert service.enqueue_backtest_recovery('example', dict(payload, cash=3000))['snapshot']['cash'] == 3000
    with pytest.raises(ValueError):
        service.enqueue_backtest_recovery('example', dict(payload, trading_date='2999-01-01', cash=1000))
