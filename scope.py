from __future__ import annotations

"""Token scope for IQW data (ADR-006 D-P6-4, CF-SCOPE).

Every case, document, analysis, dashboard and knowledge query is limited to the platform token's ``scope.nodes``
through this one module. The rule is the Python twin of packages/authz ``isWithinScope``: a record is visible when its
hierarchy node equals a token node or descends from one (``node == p or node.startswith(p + ".")``).

Where a record's node comes from:
- a police station carries ``police_stations.node_path``, filled from the committed mapping
  ``data/iqw-station-nodes.json`` ({station id: ap.* node path}); a station missing from the mapping gets the tenant
  root ``ap``, so only state-level tokens see it (R-P6-2);
- a case sits at its station's node (no station: ``ap``);
- documents, analyses, tasks and plans sit at their case's node;
- a parse record (analysis history) carries ``parse_records.node_path``: its case's node when linked, else the node of
  the officer who uploaded it.

A token with no nodes sees nothing (fail closed). Roles never widen scope; they only narrow it further.
"""

import json
import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Optional

import sqlalchemy as sa

logger = logging.getLogger(__name__)

TENANT_ROOT = "ap"
NODE_PATH_RE = re.compile(r"^ap(\.[A-Za-z0-9_-]+)*$")
STATION_NODES_FILE = Path(__file__).resolve().parent / "data" / "iqw-station-nodes.json"


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------

def scope_nodes(principal: Any) -> list[str]:
    """The token's scope.nodes from a principal dict (platform_token.build_principal); [] when absent or malformed."""
    if not isinstance(principal, dict):
        return []
    scope = principal.get("scope")
    if not isinstance(scope, dict):
        return []
    nodes = scope.get("nodes")
    if not isinstance(nodes, (list, tuple)):
        return []
    return [n for n in nodes if isinstance(n, str) and n]


def _nodes(scope: Any) -> list[str]:
    """Accept a node list or a principal dict."""
    if isinstance(scope, dict):
        return scope_nodes(scope)
    if isinstance(scope, str):
        return [scope] if scope else []
    if isinstance(scope, Iterable):
        return [n for n in scope if isinstance(n, str) and n]
    return []


def is_within_scope(node_path: Optional[str], scope_nodes_or_principal: Any) -> bool:
    """True when ``node_path`` equals or descends from one of the scope nodes. No nodes, or no node path: False."""
    if not isinstance(node_path, str) or not node_path:
        return False
    for p in _nodes(scope_nodes_or_principal):
        if node_path == p or node_path.startswith(p + "."):
            return True
    return False


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def scope_clause(column: Any, scope_nodes_or_principal: Any) -> Any:
    """SQLAlchemy condition: ``column`` equals or descends from a scope node. No nodes: a condition that is never true.

    LIKE wildcards in the node (``_`` and ``%``) are escaped, so ``ap.d_1`` never matches ``ap.dx1``."""
    nodes = _nodes(scope_nodes_or_principal)
    if not nodes:
        return sa.false()
    terms = []
    for p in nodes:
        terms.append(column == p)
        terms.append(column.like(_escape_like(p) + ".%", escape="\\"))
    return sa.or_(*terms)


# ---------------------------------------------------------------------------
# Record nodes
# ---------------------------------------------------------------------------

def home_node(principal: Any) -> str:
    """The node a record created by this caller lives at: the caller's most specific scope node (tenant root if none)."""
    nodes = [n for n in scope_nodes(principal) if NODE_PATH_RE.match(n)]
    if not nodes:
        return TENANT_ROOT
    return max(nodes, key=lambda n: n.count("."))


def node_or_root(node_path: Optional[str]) -> str:
    return node_path if isinstance(node_path, str) and node_path else TENANT_ROOT


@lru_cache(maxsize=1)
def station_node_mapping() -> dict[str, str]:
    """The committed {station id: node path} mapping; entries that are not ap.* node paths are ignored."""
    path = Path(os.getenv("IQW_STATION_NODES_FILE") or STATION_NODES_FILE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.warning("station node mapping %s missing: every station maps to the tenant root", path.name)
        return {}
    except ValueError:
        logger.error("station node mapping %s is not valid JSON: every station maps to the tenant root", path.name)
        return {}
    mapping = data.get("stations", data) if isinstance(data, dict) else {}
    if not isinstance(mapping, dict):
        return {}
    return {str(k): v for k, v in mapping.items() if isinstance(v, str) and NODE_PATH_RE.match(v)}


def station_node_path(station_id: Optional[str]) -> str:
    """Node path of a station from the committed mapping; an unmapped (or missing) station is the tenant root."""
    if not station_id:
        return TENANT_ROOT
    return station_node_mapping().get(str(station_id), TENANT_ROOT)


def case_node_expr() -> Any:
    """SQL expression for a case's node path: its station's node_path, else the tenant root."""
    from models import Case, PoliceStation

    station_node = (
        sa.select(PoliceStation.node_path)
        .where(PoliceStation.id == Case.police_station_id)
        .correlate(Case)
        .scalar_subquery()
    )
    return sa.func.coalesce(station_node, TENANT_ROOT)


def case_scope_clause(principal: Any) -> Any:
    """Condition on ``Case`` rows: the case's node is within the caller's scope."""
    return scope_clause(case_node_expr(), principal)


def scoped_case_ids_select(principal: Any) -> Any:
    """SELECT of the ids of cases within the caller's scope (for ``X.case_id.in_(...)`` filters)."""
    from models import Case

    return sa.select(Case.id).where(case_scope_clause(principal))


async def case_node_path(case: Any, db: Any) -> str:
    """Node path of a loaded case (its station's node, else the tenant root)."""
    from models import PoliceStation

    station_id = getattr(case, "police_station_id", None)
    if not station_id:
        return TENANT_ROOT
    station = await db.get(PoliceStation, station_id)
    return node_or_root(getattr(station, "node_path", None)) if station is not None else TENANT_ROOT


async def case_node_path_by_id(case_id: Optional[str], db: Any) -> Optional[str]:
    """Node path of the case with this id, or None when there is no such case."""
    from models import Case

    if not case_id:
        return None
    case = await db.get(Case, case_id)
    if case is None:
        return None
    return await case_node_path(case, db)
