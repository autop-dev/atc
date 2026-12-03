"""Private rollout switch for unified comment intake (spec 074).

US14 removes this hold after every routing and recovery story is integrated.
This is deliberately code-owned rather than an operator configuration surface.
"""

_ENABLED = True


def enabled() -> bool:
    return _ENABLED
