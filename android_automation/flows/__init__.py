"""Flow engine — composable, AI-authorable automation flows.

A flow is a YAML document with semantic steps (labels, not coordinates),
variables, control flow (repeat / if / retry / wait_until), composition
(use another flow), and on_error handling. Flows drive real UI automation
on a connected Android device via the same resolver used by tap_text.

Public surface (from MCP tools in tools.py):
- run_flow(path_or_name, inputs, artifacts_dir)
- list_flows()
- validate_flow(path)
- new_flow(name, goal)
"""

from .models import FlowDef, StepOutcome, FlowResult
from .parser import parse_flow, parse_flow_file
from .engine import run_flow
from .library import (
    flow_search_dirs, discover_flows, load_flow, validate_flow_file, new_flow,
)

__all__ = [
    "FlowDef", "StepOutcome", "FlowResult",
    "parse_flow", "parse_flow_file",
    "run_flow",
    "flow_search_dirs", "discover_flows", "load_flow", "validate_flow_file",
    "new_flow",
]
