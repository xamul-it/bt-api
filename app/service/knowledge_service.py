"""Load the workspace service shared with MCP and CLI without importing PoC scripts."""
from pathlib import Path
import sys

SERVICE_ROOT = Path(__file__).resolve().parents[3] / 'bt-knowledge'
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from bt_knowledge.service import KnowledgeService
from bt_knowledge.engine import SourceConflict, SourceNotFound
from bt_knowledge.lifecycle import ServiceUnavailable
