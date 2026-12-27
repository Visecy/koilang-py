from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Dict, List, Optional, Protocol, TypeAlias, Union

from ..core import AstCommand, Parser, SourceLocation
from ..types import StrPathLike


@dataclass(frozen=True)
class Stepped:
    """Executed one command (or control-flow step); more commands may remain."""


@dataclass(frozen=True)
class Yielded:
    """Execution suspended at a yield point carrying `value`."""

    value: Any = None


@dataclass(frozen=True)
class Finished:
    """Execution reached the end of the call stack and closed its lifecycle session."""


StepOutcome: TypeAlias = Stepped | Yielded | Finished

STEPPED = Stepped()
FINISHED = Finished()


@dataclass(frozen=True)
class FrameSnapshot:
    """Serializable snapshot of a single execution frame on the script call stack."""

    source_id: str
    next_pos: int

    def to_dict(self) -> Dict[str, Any]:
        return {"source_id": self.source_id, "next_pos": self.next_pos}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> FrameSnapshot:
        return cls(
            source_id=str(data["source_id"]),
            next_pos=int(data["next_pos"]),
        )


@dataclass(frozen=True)
class ExecutionSnapshot:
    """Lightweight serializable snapshot of an active script call stack."""

    frames: List[FrameSnapshot] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"frames": [f.to_dict() for f in self.frames]}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ExecutionSnapshot:
        return cls(
            frames=[FrameSnapshot.from_dict(f) for f in data.get("frames", [])]
        )


@dataclass(frozen=True)
class CallFrameInfo:
    """Read-only snapshot of an active execution frame for diagnostics."""

    source_id: Optional[str]
    display_name: str
    position: Optional[int]
    location: Optional[SourceLocation] = None

    def __str__(self) -> str:
        if self.location is not None:
            return f"{self.display_name}:{self.location.lineno}:{self.location.column}"
        if self.position is not None:
            return f"{self.display_name}@{self.position}"
        return self.display_name


class SourceResolver(Protocol):
    """Two-step pluggable source resolver."""

    def resolve_id(
        self, target: StrPathLike, current: Optional[str]
    ) -> str:
        """Resolve `target` relative to `current` into a canonical source ID."""
        ...

    def open(self, source_id: str) -> Union[StrPathLike, IO[str]]:
        """Open a file path or IO[str] for the given canonical source ID."""
        ...


class FileSourceResolver:
    """Default local filesystem resolver supporting relative paths."""

    def resolve_id(
        self, target: StrPathLike, current: Optional[str]
    ) -> str:
        target_path = Path(target)
        if target_path.is_absolute():
            combined = target_path
        elif current is not None:
            combined = Path(current).parent / target_path
        else:
            combined = Path.cwd() / target_path

        if combined.exists():
            return str(combined.resolve())
        return os.path.normpath(os.path.abspath(combined))

    def open(self, source_id: str) -> Union[StrPathLike, IO[str]]:
        if not os.path.exists(source_id):
            raise FileNotFoundError(f"Source file not found: {source_id}")
        return source_id


# Internal unit storage key: canonical `str` for cached named sources, or `int` for anonymous/transient units.
_UnitKey: TypeAlias = Union[str, int]


@dataclass
class _ScriptUnit:
    key: _UnitKey
    source_id: Optional[str]
    display_name: str
    parser: Optional[Parser]
    commands: List[AstCommand] = field(default_factory=list)
    labels: Dict[str, int] = field(default_factory=dict)
    labels_scanned_up_to: int = 0
    eof_reached: bool = False
    persistent: bool = False


@dataclass
class _CallFrame:
    unit_key: _UnitKey
    next_pos: int = 0
    current_pos: Optional[int] = None
    current_location: Optional[SourceLocation] = None
