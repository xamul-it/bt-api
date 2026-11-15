from datetime import datetime, timezone
from types import SimpleNamespace

from flask import Flask

from app import live


def test_portfolio_returns_sip_trade_and_handles_missing_trade(monkeypatch):
    class Model:
        def __init__(self, **data):
            self.data = data

        def dict(self):
            return dict(self.data)

    class Trading:
        def get_account(self):
            return Model(equity='100')

        def get_all_positions(self):
            return [Model(symbol='AMD'), Model(symbol='MU')]

    class Market:
        def get_stock_latest_trade(self, request):
            assert set(request.symbol_or_symbols) == {'AMD', 'MU'}
            assert request.feed.value == 'sip'
            return {'AMD': SimpleNamespace(price=95.5, timestamp=datetime(2026, 11, 14, tzinfo=timezone.utc))}

    monkeypatch.setattr(live, '_trading_clients', lambda key: (Trading(), Market(), key))
    app = Flask(__name__)
    app.register_blueprint(live.al_bp, url_prefix='/al')
    data = app.test_client().get('/al/portfolio?portfolio_key_id=p').get_json()
    assert data['positions'][0]['market_trade_price'] == 95.5
    assert data['positions'][0]['market_trade_at'] == '2026-11-14T00:00:00+00:00'
    assert data['positions'][1]['market_trade_price'] is None


def test_portfolio_preserves_account_when_market_data_fails(monkeypatch):
    class Trading:
        def get_account(self):
            return SimpleNamespace(dict=lambda: {'equity': '100'})

        def get_all_positions(self):
            return [SimpleNamespace(dict=lambda: {'symbol': 'AMD'})]

    class Market:
        def get_stock_latest_trade(self, request):
            raise RuntimeError('offline')

    monkeypatch.setattr(live, '_trading_clients', lambda key: (Trading(), Market(), key))
    app = Flask(__name__)
    app.register_blueprint(live.al_bp, url_prefix='/al')
    response = app.test_client().get('/al/portfolio?portfolio_key_id=p')
    assert response.status_code == 200
    assert response.json['account']['equity'] == '100'
    assert response.json['positions'][0]['market_trade_price'] is None
