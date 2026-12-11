"""Test doubles shared across the suite."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

Responder = Callable[[list[str]], "subprocess.CompletedProcess[str] | BaseException"]


@dataclass
class FakeRunner:
    """Records `run_cmd` invocations and answers them from prefix-matched rules."""

    rules: list[tuple[tuple[str, ...], Responder]] = field(default_factory=list)
    calls: list[list[str]] = field(default_factory=list)
    kwargs: list[dict[str, Any]] = field(default_factory=list)

    def on(
        self,
        *prefix: str,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        raises: BaseException | None = None,
    ) -> FakeRunner:
        def responder(cmd: list[str]) -> subprocess.CompletedProcess[str] | BaseException:
            if raises is not None:
                return raises
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

        # Most recently registered rules win, so tests can override defaults.
        self.rules.insert(0, (prefix, responder))
        return self

    def commands(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if tuple(c[: len(prefix)]) == prefix]

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(cmd))
        self.kwargs.append(kwargs)
        for prefix, responder in self.rules:
            if tuple(cmd[: len(prefix)]) == prefix:
                result = responder(cmd)
                if isinstance(result, BaseException):
                    raise result
                return result
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
