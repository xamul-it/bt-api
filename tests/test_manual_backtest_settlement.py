from datetime import date
from flask import Flask


def test_manual_settlement_routes(monkeypatch):
    import app.watchtower as watchtower
    from watchtower_runtime import WatchtowerRepository

    class Repo:
        def available(self): return True
        def close_manual_backtest_settlement(self, profile, settlement_id, exit_date, price, comment):
            WatchtowerRepository._manual_settlement_comment(comment)
            assert (profile, settlement_id, exit_date, price, comment) == ('live', 42, date(2026, 11, 11), 172.8, 'motivo')
            return {'id': settlement_id}
        def cancel_manual_backtest_settlement(self, profile, settlement_id, comment):
            WatchtowerRepository._manual_settlement_comment(comment)
            assert (profile, settlement_id, comment) == ('live', 42, 'motivo')
            return {'id': settlement_id}

    monkeypatch.setattr(watchtower, 'repo', Repo())
    app = Flask(__name__)
    app.register_blueprint(watchtower.obs_bp, url_prefix='/dyn/obs')
    client = app.test_client()
    base = '/dyn/obs/watchtower/cron/live/backtest-settlements/42/'
    payload = {'exit_date': '2026-11-11', 'exit_price': 172.8}
    assert client.post(base + 'close', json=payload).status_code == 400
    assert client.post(base + 'close', json={**payload, 'comment': 'motivo'}).status_code == 200
    assert client.post(base + 'cancel', json={'comment': '  '}).status_code == 400
    assert client.post(base + 'cancel', json={'comment': 'motivo'}).status_code == 200
