import json
import random

import pytest
from pydantic import ValidationError

from nodeweaver.graph import BackendInfo, Edge, FileEntry, Node, ProjectGraph

BACKEND = BackendInfo(name="codebase-memory-mcp", version="2.0.1")


def file_node(path: str) -> Node:
    return Node(id=path, kind="file", name=path.rsplit("/", 1)[-1], qualname=path, file=path)


def symbol(kind: str, file: str, qualname: str, line: int) -> Node:
    return Node(
        id=f"{file}::{qualname}",
        kind=kind,
        name=qualname.rsplit(".", 1)[-1],
        qualname=qualname,
        file=file,
        line=line,
    )


def small_graph(**changes) -> ProjectGraph:
    parts = dict(
        backend=BACKEND,
        files=[FileEntry(path="a.py"), FileEntry(path="b.py")],
        nodes=[
            file_node("a.py"),
            file_node("b.py"),
            symbol("function", "a.py", "f", 1),
            symbol("function", "b.py", "g", 3),
        ],
        edges=[
            Edge(source="a.py::f", target="b.py::g", kind="calls", line=2, confidence=0.9),
            Edge(source="a.py", target="b.py", kind="imports", line=1),
        ],
    )
    parts.update(changes)
    return ProjectGraph.build(**parts)


# --- the hand-written example ---------------------------------------------------


def test_example_validates_and_round_trips(examples_dir):
    text = (examples_dir / "project-graph-example.json").read_text(encoding="utf-8")
    graph = ProjectGraph.model_validate_json(text)
    assert graph.backend.name == "codebase-memory-mcp"
    assert ProjectGraph.model_validate_json(graph.model_dump_json()) == graph


def test_example_only_refers_to_lines_that_exist(examples_dir):
    # The example describes examples/sample_basic: every line number must be real.
    text = (examples_dir / "project-graph-example.json").read_text(encoding="utf-8")
    graph = ProjectGraph.model_validate_json(text)
    sources = {
        p.name: p.read_text(encoding="utf-8").splitlines()
        for p in (examples_dir / "sample_basic").glob("*.py")
    }
    nodes = {n.id: n for n in graph.nodes}
    for node in graph.nodes:
        if node.line is not None:
            assert node.name in sources[node.file][node.line - 1], f"{node.id} is not on line {node.line}"
    for edge in graph.edges:
        if edge.line is None:
            continue
        line = sources[nodes[edge.source].file][edge.line - 1]
        expected = nodes[edge.target].name.removesuffix(".py")
        assert expected in line, f"{edge.kind} {edge.source} -> {edge.target}: {expected!r} is not on line {edge.line}"


# --- paths ------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["a.py", "pkg/mod.py", "pkg/utils/strings.py"])
def test_valid_paths(path):
    assert FileEntry(path=path).path == path


@pytest.mark.parametrize(
    "path",
    ["pkg\\mod.py", "/abs/a.py", "C:/x/a.py", "c:\\x\\a.py", "../a.py", "a/../b.py", "./a.py", "a//b.py", ""],
)
def test_paths_must_be_relative_and_use_slashes(path):
    with pytest.raises(ValidationError):
        FileEntry(path=path)


# --- node shapes ------------------------------------------------------------------


def test_valid_nodes():
    file_node("pkg/mod.py")
    symbol("class", "pkg/mod.py", "Item", 6)
    symbol("function", "pkg/mod.py", "run", 12)
    symbol("method", "pkg/mod.py", "Item.save", 21)
    Node(id="external::os.path.join", kind="external", name="join", qualname="os.path.join")


@pytest.mark.parametrize(
    "fields",
    [
        dict(id="a.py", kind="file", name="a.py", qualname="a.py", file="a.py", line=1),  # file with a line
        dict(id="x.py", kind="file", name="a.py", qualname="a.py", file="a.py"),  # id is not the path
        dict(id="a.py", kind="file", name="b.py", qualname="a.py", file="a.py"),  # wrong name
        dict(id="a.py::f", kind="function", name="f", qualname="f", file="a.py"),  # no line
        dict(id="a.py::f", kind="function", name="f", qualname="f", line=1),  # no file
        dict(id="a.py::g", kind="function", name="f", qualname="f", file="a.py", line=1),  # id mismatch
        dict(id="a.py::C.m", kind="method", name="x", qualname="C.m", file="a.py", line=1),  # wrong name
        dict(id="a.py::m", kind="method", name="m", qualname="m", file="a.py", line=1),  # method without class
        dict(id="a.py::f", kind="function", name="f", qualname="f", file="a.py", line=0),  # lines start at 1
        dict(id="a.py::a::b", kind="function", name="a::b", qualname="a::b", file="a.py", line=1),  # '::' in qualname
        dict(id="external::p", kind="external", name="p", qualname="p", file="a.py"),  # external with a file
        dict(id="p", kind="external", name="p", qualname="p"),  # external id without prefix
        dict(id="a.py::f", kind="function", name="f", qualname="f", file="C:/a.py", line=1),  # absolute path
    ],
)
def test_invalid_nodes(fields):
    with pytest.raises(ValidationError):
        Node(**fields)


# --- edges ------------------------------------------------------------------------


@pytest.mark.parametrize("confidence", [-0.1, 1.1])
def test_confidence_is_between_zero_and_one(confidence):
    with pytest.raises(ValidationError):
        Edge(source="a", target="b", kind="calls", confidence=confidence)


def test_edge_line_starts_at_one_and_kinds_are_known():
    with pytest.raises(ValidationError):
        Edge(source="a", target="b", kind="calls", line=0)
    with pytest.raises(ValidationError):
        Edge(source="a", target="b", kind="uses")


def test_unknown_fields_are_rejected():
    with pytest.raises(ValidationError):
        Edge(source="a", target="b", kind="calls", weight=3)
    with pytest.raises(ValidationError):
        FileEntry(path="a.py", size=10)


# --- the whole graph --------------------------------------------------------------


def test_build_sorts_and_validates():
    graph = small_graph()
    assert [n.id for n in graph.nodes] == sorted(n.id for n in graph.nodes)
    assert [(e.source, e.kind) for e in graph.edges] == [("a.py", "imports"), ("a.py::f", "calls")]


def test_output_does_not_depend_on_the_order_of_the_input():
    reference = small_graph()
    for seed in range(5):
        rng = random.Random(seed)
        files, nodes, edges = list(reference.files), list(reference.nodes), list(reference.edges)
        rng.shuffle(files), rng.shuffle(nodes), rng.shuffle(edges)
        shuffled = ProjectGraph.build(backend=BACKEND, files=files, nodes=nodes, edges=edges)
        assert shuffled.model_dump_json() == reference.model_dump_json()


def test_unsorted_lists_are_rejected_without_build():
    graph = small_graph()
    with pytest.raises(ValidationError):
        ProjectGraph(backend=BACKEND, files=graph.files, nodes=list(reversed(graph.nodes)), edges=graph.edges)
    with pytest.raises(ValidationError):
        ProjectGraph(backend=BACKEND, files=list(reversed(graph.files)), nodes=graph.nodes, edges=graph.edges)
    with pytest.raises(ValidationError):
        ProjectGraph(backend=BACKEND, files=graph.files, nodes=graph.nodes, edges=list(reversed(graph.edges)))


def test_duplicates_are_rejected():
    graph = small_graph()
    with pytest.raises(ValidationError):
        small_graph(files=graph.files + [FileEntry(path="a.py")])
    with pytest.raises(ValidationError):
        small_graph(nodes=graph.nodes + [file_node("a.py")])
    with pytest.raises(ValidationError):
        small_graph(edges=graph.edges + [graph.edges[0]])


def test_edges_must_point_to_known_nodes():
    graph = small_graph()
    dangling = Edge(source="a.py::f", target="b.py::missing", kind="calls", line=2)
    with pytest.raises(ValidationError):
        small_graph(edges=graph.edges + [dangling])
    with pytest.raises(ValidationError):
        small_graph(edges=graph.edges + [Edge(source="nope.py", target="b.py", kind="imports")])


def test_nodes_must_refer_to_known_files():
    with pytest.raises(ValidationError):
        small_graph(files=[FileEntry(path="a.py")])


def test_recursion_and_repeated_calls_are_allowed():
    graph = small_graph()
    extra = [
        Edge(source="a.py::f", target="a.py::f", kind="calls", line=5, confidence=0.9),  # recursion
        Edge(source="a.py::f", target="b.py::g", kind="calls", line=7, confidence=0.9),  # second call site
    ]
    small_graph(edges=graph.edges + extra)


def test_files_report_how_well_they_were_read():
    graph = small_graph(files=[FileEntry(path="a.py", status="partial"), FileEntry(path="b.py")])
    assert graph.files[0].status == "partial"
    with pytest.raises(ValidationError):
        FileEntry(path="a.py", status="broken")


# --- general ----------------------------------------------------------------------


def test_defaults_and_json_shape_are_stable():
    graph = ProjectGraph(backend=BACKEND)
    assert graph.schema_version == "0.1"
    assert graph.files == graph.nodes == graph.edges == []
    assert list(json.loads(graph.model_dump_json())) == ["schema_version", "backend", "files", "nodes", "edges"]
    node = json.loads(file_node("a.py").model_dump_json())
    assert list(node) == ["id", "kind", "name", "qualname", "file", "line"]
    edge = json.loads(Edge(source="a", target="b", kind="calls").model_dump_json())
    assert list(edge) == ["source", "target", "kind", "line", "confidence"]