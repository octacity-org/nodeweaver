"""NodeWeaver's own data contract: the graph of a project.

The analysis backend (codebase-memory-mcp, see docs/adr/0001-analysis-backend.md)
is mapped to this model. The scan command prints it, the report and the LLM
layer read it. Rules:

- Paths are relative to the scanned folder and use "/" on every operating
  system. Absolute paths never appear.
- Line numbers are 1-based.
- Nothing in the output depends on the run or the machine (no timestamps, no
  project names derived from absolute paths, no internal ids).
- The output is sorted, so two runs on the same project give the same JSON:
  files by path, nodes by id, edges by (source, kind, target, line).
- Node ids: a file node uses its relative path, a symbol uses
  "<relative file>::<qualname>" (for example "models.py::Item.save"), and a
  symbol outside the project uses "external::<qualname>".
- Every edge points to nodes that exist in the graph.

`ProjectGraph.build` sorts the lists before validating; the validators reject
lists that are not sorted.
"""

import re
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "0.1"
EXTERNAL_PREFIX = "external::"

Line = Annotated[int, Field(ge=1)]  # 1-based
Name = Annotated[str, Field(min_length=1)]

NodeKind = Literal["file", "class", "function", "method", "external"]
EdgeKind = Literal["imports", "calls", "defines", "inherits"]
FileStatus = Literal["ok", "partial", "failed"]


def check_relative_path(value: str) -> str:
    if "\\" in value:
        raise ValueError("use '/' as the path separator")
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError("the path must be relative to the scanned folder")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError("the path must not contain empty, '.' or '..' parts")
    return value


def _require_sorted_unique(values: list, label: str) -> None:
    for before, after in zip(values, values[1:]):
        if before == after:
            raise ValueError(f"{label} contain a duplicate: {before!r}")
        if before > after:
            raise ValueError(f"{label} must be sorted: {after!r} comes after {before!r}")


class GraphModel(BaseModel):
    """Base class: unknown fields are rejected, so typos are caught early."""

    model_config = ConfigDict(extra="forbid")


class BackendInfo(GraphModel):
    """Which analysis backend produced the graph."""

    name: Name
    version: Name


class FileEntry(GraphModel):
    """A file of the project. `status` tells how well the backend could read it."""

    path: Name
    status: FileStatus = "ok"

    @field_validator("path")
    @classmethod
    def _relative_path(cls, value: str) -> str:
        return check_relative_path(value)


class Node(GraphModel):
    """A file, a class, a function, a method, or a symbol outside the project."""

    id: Name
    kind: NodeKind
    name: Name
    qualname: Name
    file: str | None = None
    line: Line | None = None

    @field_validator("file")
    @classmethod
    def _relative_file(cls, value: str | None) -> str | None:
        return None if value is None else check_relative_path(value)

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if "::" in self.qualname and self.kind != "file":
            raise ValueError("a qualname must not contain '::'")
        if self.kind == "external":
            if self.file is not None or self.line is not None:
                raise ValueError("an external node has no file and no line")
            if self.id != EXTERNAL_PREFIX + self.qualname:
                raise ValueError(f"the id of an external node must be {EXTERNAL_PREFIX}<qualname>")
            if self.name != self.qualname.rsplit(".", 1)[-1]:
                raise ValueError("name must be the last part of the qualname")
        elif self.kind == "file":
            if self.file is None:
                raise ValueError("a file node needs a file")
            if self.line is not None:
                raise ValueError("a file node has no line")
            if self.id != self.file or self.qualname != self.file:
                raise ValueError("for a file node, id and qualname must be the file path")
            if self.name != self.file.rsplit("/", 1)[-1]:
                raise ValueError("for a file node, name must be the last part of the path")
        else:
            if self.file is None or self.line is None:
                raise ValueError("a class, function or method needs a file and a line")
            if self.id != f"{self.file}::{self.qualname}":
                raise ValueError("the id must be <file>::<qualname>")
            if self.name != self.qualname.rsplit(".", 1)[-1]:
                raise ValueError("name must be the last part of the qualname")
            if self.kind == "method" and "." not in self.qualname:
                raise ValueError("a method qualname looks like Class.method")
        return self


class Edge(GraphModel):
    """A relation between two nodes.

    `confidence` (0 to 1) is given by the backend for calls it had to guess;
    it is empty for the other kinds.
    """

    source: Name
    target: Name
    kind: EdgeKind
    line: Line | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)


def file_key(entry: FileEntry) -> str:
    return entry.path


def node_key(node: Node) -> str:
    return node.id


def edge_key(edge: Edge) -> tuple[str, str, str, int]:
    return (edge.source, edge.kind, edge.target, edge.line or 0)


class ProjectGraph(GraphModel):
    schema_version: str = SCHEMA_VERSION
    backend: BackendInfo
    files: list[FileEntry] = Field(default_factory=list)
    nodes: list[Node] = Field(default_factory=list)
    edges: list[Edge] = Field(default_factory=list)

    @classmethod
    def build(
        cls,
        *,
        backend: BackendInfo,
        files: list[FileEntry],
        nodes: list[Node],
        edges: list[Edge],
    ) -> Self:
        """Sort the lists the way the contract wants, then validate."""
        return cls(
            backend=backend,
            files=sorted(files, key=file_key),
            nodes=sorted(nodes, key=node_key),
            edges=sorted(edges, key=edge_key),
        )

    @model_validator(mode="after")
    def _check_graph(self) -> Self:
        paths = [file_key(f) for f in self.files]
        ids = [node_key(n) for n in self.nodes]
        _require_sorted_unique(paths, "files")
        _require_sorted_unique(ids, "nodes")
        _require_sorted_unique([edge_key(e) for e in self.edges], "edges")

        known_paths = set(paths)
        for node in self.nodes:
            if node.file is not None and node.file not in known_paths:
                raise ValueError(f"node {node.id!r} refers to a file that is not in files")
        known_ids = set(ids)
        for edge in self.edges:
            for end in (edge.source, edge.target):
                if end not in known_ids:
                    raise ValueError(f"an edge refers to an unknown node: {end!r}")
        return self