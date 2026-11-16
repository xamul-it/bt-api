from datetime import date
from flask import Flask


def test_manual_close_route_scopes_profile_and_validates_dates(monkeypatch):
    import app.watchtower as watchtower

    class Repo:
        def available(self): return True
        def close_manual_backtest_settlement(self, profile, settlement_id, exit_date, price):
            assert (profile, settlement_id, exit_date, price) == ('live', 42, date(2026, 11, 11), 172.8)
            return {'id': settlement_id, 'exit_price': price}

    monkeypatch.setattr(watchtower, 'repo', Repo())
    app = Flask(__name__)
    app.register_blueprint(watchtower.obs_bp, url_prefix='/dyn/obs')
    client = app.test_client()
    url = '/dyn/obs/watchtower/cron/live/backtest-settlements/42/close'
    assert client.post(url, json={'exit_date': 'invalid', 'exit_price': 172.8}).status_code == 400
    response = client.post(url, json={'exit_date': '2026-11-11', 'exit_price': 172.8})
    assert response.status_code == 200
    assert response.json['id'] == 42
