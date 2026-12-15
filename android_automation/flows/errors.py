from __future__ import annotations


class StepFailed(RuntimeError):
    """Raised when an action cannot be completed (engine may retry / on_error)."""


class ScreenUnreadable(StepFailed):
    """The UI tree could not be read (device gone, uiautomator error).

    Raised by every screen condition instead of reporting "absent", so negative
    conditions can never pass on a dead device.
    """

    def __init__(self, detail: str = ""):
        msg = "screen could not be read"
        super().__init__(f"{msg}: {detail}" if detail else msg)


class UnresolvedVar(StepFailed):
    """A ``${var}`` reference names a variable that is not defined.

    Never self-healed or retried: the flow text is wrong, not the screen.
    """

    def __init__(self, name: str, where: str = ""):
        self.var = name
        self.where = where
        loc = f" in {where}" if where else ""
        super().__init__(
            f"unresolved variable ${{{name}}}{loc} (declare it under vars:/inputs:, "
            f"capture it in an earlier step, or write $${{ for a literal ${{)")
