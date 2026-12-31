from __future__ import annotations

import re

from .errors import UnresolvedVar

# `$${` is the escape for a literal `${`; otherwise `${name}` is a reference.
TEMPLATE_RE = re.compile(r"\$\$\{|\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class FlowContext:
    """Variable scope + ${var} templating for a single flow run.

    Vars come from flow defaults and run-time inputs. Any step can add
    captures. All string values in steps are rendered through this before use.
    """

    def __init__(self, base: dict | None = None, source_path: str = ""):
        self.vars: dict[str, str] = dict(base or {})
        # Path of the flow file being run; a relative `use` target resolves from its folder.
        self.source_path = source_path
        # One-line step notes (label tiebreaks) raised during the current step;
        # the engine drains them onto that step's outcome.
        self.notes: list[str] = []
        # The UI tree the last screen condition dumped. Any action clears it; only
        # starts_on reuses it (so A.ends_on -> B.starts_on costs no extra dump).
        self.last_tree: str | None = None
        # The tree the last step failed on, while nothing has run since.
        self.failed_tree: str | None = None
        # Label of the step being run ("step 2 (use:login)"), named as a caller.
        self.step_label: str = ""
        # Device time the run started (`assert_log` reads lines from there on).
        self.log_since: str | None = None

    def __getitem__(self, name: str) -> str:
        return self.vars.get(name, "")

    def get(self, name: str, default: str = "") -> str:
        return self.vars.get(name, default)

    def set(self, name: str, value) -> None:
        self.vars[name] = str(value)

    def has(self, name: str) -> bool:
        return name in self.vars

    def render(self, value, where: str = "") -> str:
        """Replace ${var} references in a string (or the string form of anything).

        An undefined variable raises UnresolvedVar (never typed literally);
        ``$${`` renders as a literal ``${``. Rendering is a single pass, so a
        variable's value is never re-interpreted.
        """
        if value is None:
            return ""
        s = str(value)

        def _sub(m: re.Match) -> str:
            name = m.group(1)
            if name is None:
                return "${"
            if name not in self.vars:
                raise UnresolvedVar(name, where)
            return str(self.vars[name])

        return TEMPLATE_RE.sub(_sub, s)

    def render_dict(self, data: dict, where: str = "") -> dict:
        """Render all string leaves of a nested dict (returns a copy)."""
        out: dict = {}
        for k, v in data.items():
            out[k] = self._render_any(v, f"{where}.{k}" if where else str(k))
        return out

    def _render_any(self, v, where: str):
        if isinstance(v, dict):
            return self.render_dict(v, where)
        if isinstance(v, list):
            return [self._render_any(x, f"{where}[{i}]") for i, x in enumerate(v)]
        if isinstance(v, str):
            return self.render(v, where)
        return v
