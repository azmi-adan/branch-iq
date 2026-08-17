"""analyzer.py — Static analysis engine for BranchIQ.

This module performs deterministic, AST-based static analysis of a Python
source file. It does not use regular expressions to parse code, and it does
not rely on any LLM or external service — every insight is derived from
Python's built-in ``ast`` module.

The output is a tree of dataclasses (``ModuleAnalysis`` -> ``ClassAnalysis`` /
``FunctionAnalysis`` -> ``BranchInfo`` / ``LoopInfo`` / etc.) that is easy to
serialize, easy to feed into ``generator.py``, and structured so that a
future control-flow-graph visualizer could walk it directly: each function
already exposes its branches (with true/false path information via
``has_else``), its loops, its exception handlers, and the exceptions it
raises, as discrete records rather than opaque text.

This is V1: static-analysis-driven, deterministic, rule-based intelligence.
It does not claim to "understand" code the way a language model would.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

# A small set of node types that introduce a new lexical scope. Anything
# below one of these (relative to the function currently being analyzed)
# belongs to a *different* function and must not be folded into the
# enclosing function's branch/loop/exception data.
_SCOPE_BOUNDARY_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)

FunctionDefNode = Union[ast.FunctionDef, ast.AsyncFunctionDef]


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class ParameterInfo:
    """A single parameter of a function or method."""

    name: str
    annotation: Optional[str] = None
    default: Optional[str] = None
    has_default: bool = False
    kind: str = "positional"  # positional | keyword_only | vararg | kwarg


@dataclass
class BranchInfo:
    """A single decision point (``if`` or ``elif``) in a function body.

    ``has_else`` marks whether this branch's chain terminates in an
    ``else:`` block, i.e. whether a "false path" with its own body exists.
    This shape maps directly onto a future CFG node:
    Branch -> {True path, False path}.
    """

    line_number: int
    condition: str
    branch_kind: str  # "if" | "elif"
    has_else: bool
    condition_variables: list[str] = field(default_factory=list)


@dataclass
class LoopInfo:
    """A ``for`` or ``while`` loop within a function body."""

    line_number: int
    loop_kind: str  # "for" | "while"
    iterates_over: Optional[str] = None  # the iterable/condition expression


@dataclass
class ExceptionHandlerInfo:
    """A single ``except`` clause of a ``try`` block."""

    line_number: int
    exception_types: list[str] = field(default_factory=list)
    is_bare_except: bool = False


@dataclass
class RaisedExceptionInfo:
    """A ``raise`` statement found within a function."""

    line_number: int
    exception_type: Optional[str]  # None for a bare `raise` (re-raise)
    is_conditional: bool = False  # True if nested inside if/for/while/try


@dataclass
class ReturnInfo:
    """A ``return`` statement found within a function."""

    line_number: int
    expression: Optional[str]  # None for a bare `return`
    is_conditional: bool = False


@dataclass
class FunctionAnalysis:
    """Structured metadata describing a single function or method."""

    name: str
    qualified_name: str
    line_number: int
    parameters: list[ParameterInfo] = field(default_factory=list)
    return_annotation: Optional[str] = None
    docstring: Optional[str] = None
    is_method: bool = False
    is_static_method: bool = False
    is_class_method: bool = False
    is_async: bool = False
    branches: list[BranchInfo] = field(default_factory=list)
    loops: list[LoopInfo] = field(default_factory=list)
    exception_handlers: list[ExceptionHandlerInfo] = field(default_factory=list)
    raised_exceptions: list[RaisedExceptionInfo] = field(default_factory=list)
    returns: list[ReturnInfo] = field(default_factory=list)
    complexity_score: int = 1

    @property
    def has_branches(self) -> bool:
        return bool(self.branches)

    @property
    def has_loops(self) -> bool:
        return bool(self.loops)

    @property
    def raises_unconditionally(self) -> list[RaisedExceptionInfo]:
        """Exceptions raised regardless of control flow (always fire)."""
        return [r for r in self.raised_exceptions if not r.is_conditional]


@dataclass
class ClassAnalysis:
    """Structured metadata describing a class and its methods."""

    name: str
    line_number: int
    base_classes: list[str] = field(default_factory=list)
    docstring: Optional[str] = None
    methods: list[FunctionAnalysis] = field(default_factory=list)
    has_trivial_constructor: bool = True  # no __init__, or __init__(self) only

    @property
    def public_methods(self) -> list[FunctionAnalysis]:
        return [m for m in self.methods if not m.name.startswith("_")]


@dataclass
class ModuleAnalysis:
    """Top-level structured analysis result for a source file."""

    file_path: Path
    module_name: str
    docstring: Optional[str] = None
    functions: list[FunctionAnalysis] = field(default_factory=list)
    classes: list[ClassAnalysis] = field(default_factory=list)

    @property
    def all_functions(self) -> list[FunctionAnalysis]:
        """Top-level functions plus every method on every class."""
        result = list(self.functions)
        for cls in self.classes:
            result.extend(cls.methods)
        return result


@dataclass
class AnalysisResult:
    """Outcome of analyzing a file: either a module analysis or an error."""

    success: bool
    file_path: Path
    module: Optional[ModuleAnalysis] = None
    error_message: Optional[str] = None
    error_line: Optional[int] = None


# --------------------------------------------------------------------------
# Internal helpers
# --------------------------------------------------------------------------


def _annotate_parents(tree: ast.AST) -> None:
    """Attach a ``.parent`` reference to every node in the tree.

    This lets us answer "is this node nested inside a branch/loop/try of
    THIS function, and not some other nested function?" without writing a
    bespoke recursive visitor for every node type we care about.
    """
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            child.parent = node  # type: ignore[attr-defined]


def _in_own_scope(node: ast.AST, func_node: FunctionDefNode) -> bool:
    """True if ``node`` lives directly inside ``func_node``'s body/control
    flow, i.e. no nested function, lambda, or class definition sits between
    them.
    """
    current: Optional[ast.AST] = node
    while True:
        parent = getattr(current, "parent", None)
        if parent is None:
            return False
        if parent is func_node:
            return True
        if isinstance(parent, _SCOPE_BOUNDARY_NODES):
            return False
        current = parent


def _is_conditional(node: ast.AST, func_node: FunctionDefNode) -> bool:
    """True if ``node`` sits beneath an if/for/while/try/except relative to
    the function root, i.e. it does not execute unconditionally.
    """
    current: Optional[ast.AST] = node
    while True:
        parent = getattr(current, "parent", None)
        if parent is None or parent is func_node:
            return False
        if isinstance(parent, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.ExceptHandler)):
            return True
        current = parent


def _safe_unparse(node: Optional[ast.AST]) -> Optional[str]:
    if node is None:
        return None
    try:
        return ast.unparse(node)
    except Exception:
        return "<unrepresentable expression>"


def _extract_variable_names(node: ast.AST) -> list[str]:
    """Collect every plain identifier referenced within an expression."""
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    return sorted(names)


def _own_nodes_of_type(func_node: FunctionDefNode, node_types: tuple) -> list[ast.AST]:
    """All descendant nodes of ``func_node`` matching ``node_types`` that
    belong to this function's own scope (not a nested def/lambda/class).
    """
    return [
        n
        for n in ast.walk(func_node)
        if isinstance(n, node_types) and n is not func_node and _in_own_scope(n, func_node)
    ]


def _extract_parameters(node: FunctionDefNode) -> list[ParameterInfo]:
    params: list[ParameterInfo] = []
    args = node.args

    positional = list(args.posonlyargs) + list(args.args)
    defaults = list(args.defaults)
    # Right-align defaults against the tail of the positional argument list.
    padded_defaults: list[Optional[ast.expr]] = [None] * (len(positional) - len(defaults)) + list(defaults)

    for arg, default in zip(positional, padded_defaults):
        if arg.arg == "self" or arg.arg == "cls":
            continue
        params.append(
            ParameterInfo(
                name=arg.arg,
                annotation=_safe_unparse(arg.annotation),
                default=_safe_unparse(default) if default is not None else None,
                has_default=default is not None,
                kind="positional",
            )
        )

    if args.vararg is not None:
        params.append(
            ParameterInfo(
                name=args.vararg.arg,
                annotation=_safe_unparse(args.vararg.annotation),
                kind="vararg",
            )
        )

    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        params.append(
            ParameterInfo(
                name=arg.arg,
                annotation=_safe_unparse(arg.annotation),
                default=_safe_unparse(default) if default is not None else None,
                has_default=default is not None,
                kind="keyword_only",
            )
        )

    if args.kwarg is not None:
        params.append(
            ParameterInfo(
                name=args.kwarg.arg,
                annotation=_safe_unparse(args.kwarg.annotation),
                kind="kwarg",
            )
        )

    return params


def _extract_branches(func_node: FunctionDefNode) -> list[BranchInfo]:
    """Walk the function's own ``if`` statements, correctly distinguishing
    ``elif`` chains (represented in the AST as a nested ``If`` in
    ``orelse``) from a genuine terminal ``else:``.
    """
    branches: list[BranchInfo] = []
    visited_ids: set[int] = set()

    all_if_nodes = [n for n in _own_nodes_of_type(func_node, (ast.If,))]

    for node in all_if_nodes:
        if id(node) in visited_ids:
            continue

        chain: list[tuple[ast.If, str]] = []
        current: ast.If = node
        kind = "if"
        while True:
            visited_ids.add(id(current))
            chain.append((current, kind))
            if len(current.orelse) == 1 and isinstance(current.orelse[0], ast.If):
                current = current.orelse[0]
                kind = "elif"
            else:
                break

        for index, (if_node, branch_kind) in enumerate(chain):
            is_last = index == len(chain) - 1
            has_else = is_last and bool(if_node.orelse)
            branches.append(
                BranchInfo(
                    line_number=if_node.lineno,
                    condition=_safe_unparse(if_node.test) or "<condition>",
                    branch_kind=branch_kind,
                    has_else=has_else,
                    condition_variables=_extract_variable_names(if_node.test),
                )
            )

    branches.sort(key=lambda b: b.line_number)
    return branches


def _extract_loops(func_node: FunctionDefNode) -> list[LoopInfo]:
    loops: list[LoopInfo] = []
    for node in _own_nodes_of_type(func_node, (ast.For, ast.AsyncFor)):
        loops.append(
            LoopInfo(line_number=node.lineno, loop_kind="for", iterates_over=_safe_unparse(node.iter))
        )
    for node in _own_nodes_of_type(func_node, (ast.While,)):
        loops.append(
            LoopInfo(line_number=node.lineno, loop_kind="while", iterates_over=_safe_unparse(node.test))
        )
    loops.sort(key=lambda l: l.line_number)
    return loops


def _handler_exception_types(handler: ast.ExceptHandler) -> tuple[list[str], bool]:
    if handler.type is None:
        return [], True
    if isinstance(handler.type, ast.Tuple):
        return [_safe_unparse(elt) or "Exception" for elt in handler.type.elts], False
    return [_safe_unparse(handler.type) or "Exception"], False


def _extract_exception_handlers(func_node: FunctionDefNode) -> list[ExceptionHandlerInfo]:
    handlers: list[ExceptionHandlerInfo] = []
    for node in _own_nodes_of_type(func_node, (ast.ExceptHandler,)):
        types, is_bare = _handler_exception_types(node)
        handlers.append(
            ExceptionHandlerInfo(line_number=node.lineno, exception_types=types, is_bare_except=is_bare)
        )
    handlers.sort(key=lambda h: h.line_number)
    return handlers


def _raised_exception_type(raise_node: ast.Raise) -> Optional[str]:
    if raise_node.exc is None:
        return None  # bare `raise` (re-raise of active exception)
    if isinstance(raise_node.exc, ast.Call):
        return _safe_unparse(raise_node.exc.func)
    return _safe_unparse(raise_node.exc)


def _extract_raised_exceptions(func_node: FunctionDefNode) -> list[RaisedExceptionInfo]:
    raises: list[RaisedExceptionInfo] = []
    for node in _own_nodes_of_type(func_node, (ast.Raise,)):
        raises.append(
            RaisedExceptionInfo(
                line_number=node.lineno,
                exception_type=_raised_exception_type(node),
                is_conditional=_is_conditional(node, func_node),
            )
        )
    raises.sort(key=lambda r: r.line_number)
    return raises


def _extract_returns(func_node: FunctionDefNode) -> list[ReturnInfo]:
    returns: list[ReturnInfo] = []
    for node in _own_nodes_of_type(func_node, (ast.Return,)):
        returns.append(
            ReturnInfo(
                line_number=node.lineno,
                expression=_safe_unparse(node.value),
                is_conditional=_is_conditional(node, func_node),
            )
        )
    returns.sort(key=lambda r: r.line_number)
    return returns


def _decorator_names(node: FunctionDefNode) -> list[str]:
    names = []
    for dec in node.decorator_list:
        unparsed = _safe_unparse(dec)
        if unparsed:
            names.append(unparsed)
    return names


def _compute_complexity(branches: list[BranchInfo], loops: list[LoopInfo], handlers: list[ExceptionHandlerInfo]) -> int:
    """A simplified, deterministic cyclomatic-complexity-style score:
    one base path, plus one for every branch/loop/except handler.
    This is intentionally not a full McCabe implementation — it's a rough
    signal for how thoroughly a function likely needs to be tested.
    """
    return 1 + len(branches) + len(loops) + len(handlers)


def _analyze_function(
    node: FunctionDefNode,
    *,
    is_method: bool,
    class_name: Optional[str],
) -> FunctionAnalysis:
    decorators = _decorator_names(node)
    branches = _extract_branches(node)
    loops = _extract_loops(node)
    handlers = _extract_exception_handlers(node)

    qualified_name = f"{class_name}.{node.name}" if class_name else node.name

    return FunctionAnalysis(
        name=node.name,
        qualified_name=qualified_name,
        line_number=node.lineno,
        parameters=_extract_parameters(node),
        return_annotation=_safe_unparse(node.returns),
        docstring=ast.get_docstring(node),
        is_method=is_method,
        is_static_method=is_method and "staticmethod" in decorators,
        is_class_method=is_method and "classmethod" in decorators,
        is_async=isinstance(node, ast.AsyncFunctionDef),
        branches=branches,
        loops=loops,
        exception_handlers=handlers,
        raised_exceptions=_extract_raised_exceptions(node),
        returns=_extract_returns(node),
        complexity_score=_compute_complexity(branches, loops, handlers),
    )


def _has_trivial_constructor(class_node: ast.ClassDef) -> bool:
    for item in class_node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init__":
            params = _extract_parameters(item)
            return len(params) == 0
    return True  # no __init__ defined at all -> trivially constructible


def _analyze_class(class_node: ast.ClassDef) -> ClassAnalysis:
    methods: list[FunctionAnalysis] = []
    for item in class_node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods.append(_analyze_function(item, is_method=True, class_name=class_node.name))

    return ClassAnalysis(
        name=class_node.name,
        line_number=class_node.lineno,
        base_classes=[_safe_unparse(base) or "object" for base in class_node.bases],
        docstring=ast.get_docstring(class_node),
        methods=methods,
        has_trivial_constructor=_has_trivial_constructor(class_node),
    )


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def analyze_source(source: str, file_path: Path) -> AnalysisResult:
    """Analyze Python source text already read into memory.

    Kept separate from :func:`analyze_file` so callers (or tests) that
    already have source text in hand don't need to round-trip through disk.
    """
    try:
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError as exc:
        return AnalysisResult(
            success=False,
            file_path=file_path,
            error_message=f"Syntax error: {exc.msg}",
            error_line=exc.lineno,
        )
    except ValueError as exc:
        # e.g. source contains null bytes
        return AnalysisResult(success=False, file_path=file_path, error_message=str(exc))

    _annotate_parents(tree)

    functions: list[FunctionAnalysis] = []
    classes: list[ClassAnalysis] = []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(_analyze_function(node, is_method=False, class_name=None))
        elif isinstance(node, ast.ClassDef):
            classes.append(_analyze_class(node))

    module = ModuleAnalysis(
        file_path=file_path,
        module_name=file_path.stem,
        docstring=ast.get_docstring(tree),
        functions=functions,
        classes=classes,
    )

    return AnalysisResult(success=True, file_path=file_path, module=module)


def analyze_file(file_path: Path) -> AnalysisResult:
    """Read and statically analyze a Python source file.

    Handles missing files, unreadable files, and syntax errors gracefully —
    every failure mode returns an ``AnalysisResult`` with ``success=False``
    rather than raising, so callers (like ``main.py``) can decide how to
    present the problem to the user.
    """
    file_path = Path(file_path)

    if not file_path.exists():
        return AnalysisResult(success=False, file_path=file_path, error_message=f"File not found: {file_path}")
    if not file_path.is_file():
        return AnalysisResult(success=False, file_path=file_path, error_message=f"Not a file: {file_path}")

    try:
        source = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return AnalysisResult(success=False, file_path=file_path, error_message=f"Could not read file: {exc}")

    return analyze_source(source, file_path)