"""Dispatch marked GitHub package leaves to the Solo forge."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any


def local(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Answer from the local forge when the function's client is one."""
    name = f"{fn.__module__.rsplit('.', 1)[-1]}.{fn.__name__}"
    client_index = list(inspect.signature(fn).parameters).index("client")

    @functools.wraps(fn)
    def call(*args: Any, **kwargs: Any) -> Any:
        client = kwargs["client"] if "client" in kwargs else args[client_index]
        forge = getattr(client, "local_forge", None)
        if forge is not client:
            return fn(*args, **kwargs)
        return forge.call(name, *args, **kwargs)

    call.local_name = name  # type: ignore[attr-defined]
    return call
