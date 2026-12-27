from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import IO, Any, Dict, List, Literal, Optional, Protocol, Union

from ..core import AstCommand, Parser, SourceLocation
from ..types import StrPathLike


@dataclass(frozen=True)
class SourceId:
    """Unique identifier for a loaded script source."""

    kind: Literal["named", "anonymous"]
    value: Union[str, int]

    @classmethod
    def named(cls, key: str) -> SourceId:
        return cls(kind="named", value=key)

    @classmethod
    def anonymous(cls, ident: int) -> SourceId:
        return cls(kind="anonymous", value=ident)

    @property
    def is_named(self) -> bool:
        return self.kind == "named"

    def as_str(self) -> Optional[str]:
        if self.kind == "named":
            return str(self.value)
        return None

    def __str__(self) -> str:
        if self.kind == "named":
            return str(self.value)
        return f"<anon:{self.value}>"


@dataclass(frozen=True)
class EntryPoint:
    """Entry location within a target script unit."""

    kind: Literal["start", "position", "label"]
    position: Optional[int] = None
    label: Optional[str] = None

    @classmethod
    def start(cls) -> EntryPoint:
        return cls(kind="start")

    @classmethod
    def at_position(cls, position: int) -> EntryPoint:
        return cls(kind="position", position=position)

    @classmethod
    def at_label(cls, label: str) -> EntryPoint:
        return cls(kind="label", label=label)


@dataclass(frozen=True)
class StepOutcome:
    """Outcome of advancing a Runtime by a single step or running until yield."""

    kind: Literal["stepped", "yielded", "finished"]
    value: Any = None

    @classmethod
    def stepped(cls) -> StepOutcome:
        return cls(kind="stepped")

    @classmethod
    def yielded(cls, value: Any = None) -> StepOutcome:
        return cls(kind="yielded", value=value)

    @classmethod
    def finished(cls) -> StepOutcome:
        return cls(kind="finished")

    @property
    def is_stepped(self) -> bool:
        return self.kind == "stepped"

    @property
    def is_yielded(self) -> bool:
        return self.kind == "yielded"

    @property
    def is_finished(self) -> bool:
        return self.kind == "finished"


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

    source_id: SourceId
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

    def resolve_id(self, target: str, current: Optional[SourceId]) -> SourceId:
        """Resolve target relative to current into a canonical SourceId."""
        ...

    def open(self, source_id: SourceId) -> Union[StrPathLike, IO[str]]:
        """Open a file path or IO[str] for the given resolved SourceId."""
        ...


class FileSourceResolver:
    """Default local filesystem resolver supporting relative paths."""

    def resolve_id(self, target: str, current: Optional[SourceId]) -> SourceId:
        if os.path.isabs(target):
            combined = target
        elif current is not None and current.is_named:
            cur_path = current.as_str() or ""
            base = os.path.dirname(cur_path)
            combined = os.path.join(base, target) if base else target
        else:
            combined = os.path.abspath(target)

        if os.path.exists(combined):
            normalized = os.path.realpath(combined)
        else:
            normalized = os.path.normpath(os.path.abspath(combined))
        return SourceId.named(normalized)

    def open(self, source_id: SourceId) -> Union[StrPathLike, IO[str]]:
        path = source_id.as_str()
        if path is None:
            raise ValueError(
                f"FileSourceResolver cannot open anonymous source {source_id}"
            )
        if not os.path.exists(path):
            raise FileNotFoundError(f"Source file not found: {path}")
        return path


@dataclass
class _ScriptUnit:
    id: SourceId
    resolved_id: Optional[SourceId]
    display_name: str
    parser: Optional[Parser]
    commands: List[AstCommand] = field(default_factory=list)
    labels: Dict[str, int] = field(default_factory=dict)
    labels_scanned_up_to: int = 0
    eof_reached: bool = False
    persistent: bool = False


@dataclass
class _CallFrame:
    unit_id: SourceId
    next_pos: int = 0
    current_pos: Optional[int] = None
    current_location: Optional[SourceLocation] = None
