"""Read-only document API, protected by the application's session auth guard."""
from functools import wraps
import logging

from flask import Blueprint, jsonify, request

from app.service.knowledge_service import KnowledgeService, SourceConflict, SourceNotFound, ServiceUnavailable

knowledge_bp = Blueprint('knowledge', __name__)
logger = logging.getLogger(__name__)


def service():
    return KnowledgeService()


def guarded(function):
    @wraps(function)
    def handle(*args, **kwargs):
        try:
            return jsonify(function(*args, **kwargs))
        except SourceNotFound as exc:
            return jsonify(error=str(exc), code='source_not_found'), 404
        except SourceConflict as exc:
            return jsonify(error=str(exc), code='source_changed'), 409
        except ValueError as exc:
            return jsonify(error=str(exc), code='invalid_request'), 400
        except ServiceUnavailable as exc:
            logger.warning('Knowledge unavailable: %s', exc)
            return jsonify(error=str(exc), code='knowledge_unavailable'), 503
        except (OSError, RuntimeError, KeyError, TypeError) as exc:
            logger.exception('Knowledge service failure')
            return jsonify(error='Catalogo temporaneamente non disponibile', code='knowledge_unavailable'), 503
    return handle


def integer(name, default):
    value = request.args.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f'Parametro {name} non valido') from None


@knowledge_bp.get('/status')
@guarded
def status():
    return service().status()


@knowledge_bp.get('/catalog')
@guarded
def catalog():
    from bt_knowledge.engine import FIELDS
    filters = {key: value for key, value in request.args.items() if key in FIELDS}
    unknown = set(request.args) - FIELDS - {'offset', 'limit', 'q'}
    if unknown:
        raise ValueError('Filtri catalogo non supportati')
    return service().catalog(filters, integer('offset', 0), integer('limit', 30), request.args.get('q', ''))


@knowledge_bp.get('/studies')
@guarded
def studies():
    return service().studies()


@knowledge_bp.get('/study')
@guarded
def study():
    return service().study(request.args.get('id', ''))


@knowledge_bp.get('/source')
@guarded
def source():
    return service().open_source(request.args.get('path', ''), integer('start_line', 1), integer('line_count', 100))


@knowledge_bp.post('/search')
@guarded
def search():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) - {'query', 'filters', 'limit', 'mode'}:
        raise ValueError('Richiesta di ricerca non valida')
    return service().search(data.get('query'), data.get('filters'), data.get('limit', 5), data.get('mode', 'hybrid'))


@knowledge_bp.get('/document')
@guarded
def document():
    return service().open_document(request.args.get('path', ''))


@knowledge_bp.get('/runs')
@guarded
def runs():
    import json
    filters = json.loads(request.args.get('filters', '{}'))
    return service().find_runs(filters, request.args.get('q', ''), request.args.get('mode', 'keyword'), integer('limit', 30), integer('offset', 0))


@knowledge_bp.get('/run')
@guarded
def run():
    return service().run(request.args.get('id', ''))


@knowledge_bp.route('/runs/refresh', methods=['GET','POST'])
@guarded
def refresh_runs():
    return service().refresh_runs() if request.method=='POST' else service().run_refresh_status()
