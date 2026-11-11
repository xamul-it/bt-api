from contextlib import nullcontext
from unittest.mock import Mock

from flask import Flask
import pytest

from app.auth import init_auth
from app import knowledge as module
from app.service.knowledge_service import SourceConflict, SourceNotFound, ServiceUnavailable


@pytest.fixture
def knowledge_client(monkeypatch):
    service = Mock()
    service.status.return_value = {'documents': 389}
    service.catalog.return_value = {'documents': [], 'total': 0}
    service.studies.return_value = {'studies': []}
    service.search.return_value = {'hits': []}
    service.open_source.return_value = {'path': 'docs/a.md', 'lines': []}
    service.study.return_value = {'id': 'study'}
    monkeypatch.setattr(module, 'service', lambda: service)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(module.knowledge_bp, url_prefix='/dyn/knowledge')
    init_auth(app)
    app.config['SESSION_COOKIE_SECURE'] = False
    return app.test_client(), service


def test_all_document_routes_require_session_before_service_access(knowledge_client):
    client, service = knowledge_client
    for path in ['/status', '/catalog', '/studies', '/study?id=study', '/source?path=docs/a.md']:
        assert client.get('/dyn/knowledge' + path).status_code == 401
    assert client.post('/dyn/knowledge/search', json={'query': 'cooldown'}).status_code == 401
    assert service.mock_calls == []


def login(client):
    assert client.post('/auth/login', json={'password': 'testpw'}).status_code == 200


def test_search_preserves_explicit_mode_and_filters(knowledge_client):
    client, service = knowledge_client
    login(client)
    response = client.post('/dyn/knowledge/search', json={'query': 'cooldown', 'mode': 'keyword',
                           'filters': {'strategies': 'OvernightAH'}, 'limit': 10})
    assert response.status_code == 200
    service.search.assert_called_once_with('cooldown', {'strategies': 'OvernightAH'}, 10, 'keyword')


def test_source_and_catalog_bounds_and_unknown_filters(knowledge_client):
    client, service = knowledge_client
    login(client)
    assert client.get('/dyn/knowledge/source?path=docs/a.md&start_line=12&line_count=20').status_code == 200
    service.open_source.assert_called_once_with('docs/a.md', 12, 20)
    assert client.get('/dyn/knowledge/source?path=x&start_line=bad').status_code == 400
    assert client.get('/dyn/knowledge/catalog?unknown=x').status_code == 400
    assert client.get('/dyn/knowledge/catalog?study_id=study&offset=30&limit=30').status_code == 200
    service.catalog.assert_called_once_with({'study_id': 'study'}, 30, 30, '')


@pytest.mark.parametrize('error,code', [(SourceConflict('changed'), 409), (SourceNotFound('missing'), 404),
                                       (ServiceUnavailable('offline'), 503), (ValueError('invalid'), 400)])
def test_actionable_source_errors(knowledge_client, error, code):
    client, service = knowledge_client
    login(client)
    service.open_source.side_effect = error
    response = client.get('/dyn/knowledge/source?path=docs/a.md')
    assert response.status_code == code
    assert response.json['error'] == str(error)


@pytest.mark.parametrize('body', [[], 'query', None, {'query': 'x', 'endpoint': 'http://outside'}])
def test_malformed_search_body_never_calls_service(knowledge_client, body):
    client, service = knowledge_client
    login(client)
    assert client.post('/dyn/knowledge/search', json=body).status_code == 400
    service.search.assert_not_called()


def test_full_document_and_run_routes_are_authenticated(knowledge_client):
    client, service = knowledge_client
    for suffix in ['/document?path=docs/a.md', '/runs', '/run?id=run-one']:
        assert client.get('/dyn/knowledge'+suffix).status_code == 401
    login(client)
    service.open_document.return_value={'path':'docs/a.md','text':'# Full document','references':{}}
    service.find_runs.return_value={'runs':[],'total':0}
    service.run.return_value={'id':'run-one','resolved_parameters':{}}
    assert client.get('/dyn/knowledge/document?path=docs/a.md').status_code==200
    assert client.get('/dyn/knowledge/runs?mode=hybrid&q=cooldown&filters=%7B%22param.days%22%3A%7B%22gte%22%3A2%7D%7D').status_code==200
    service.find_runs.assert_called_once_with({'param.days':{'gte':2}},'cooldown','hybrid',30,0)
    assert client.get('/dyn/knowledge/run?id=run-one').status_code==200
    assert client.get('/dyn/knowledge/runs?filters=not-json').status_code==400


def test_run_refresh_requires_session_and_returns_background_state(knowledge_client):
    client, service = knowledge_client
    assert client.post('/dyn/knowledge/runs/refresh').status_code==401
    service.refresh_runs.assert_not_called()
    login(client)
    service.refresh_runs.return_value={'state':'running','pid':123}
    service.run_refresh_status.return_value={'state':'completed','runs':12739}
    assert client.post('/dyn/knowledge/runs/refresh').json['state']=='running'
    assert client.get('/dyn/knowledge/runs/refresh').json['state']=='completed'
