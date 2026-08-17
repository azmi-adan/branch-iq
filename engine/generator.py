"""generator.py — Deterministic pytest test generation for BranchIQ.

Consumes the structured output of ``analyzer.py`` and writes an actual
pytest file to disk. Every generated test is derived from concrete static
analysis facts (parameter annotations/defaults, branch conditions, raised
exceptions) rather than invented — where the analysis genuinely can't tell
us what a "valid" or "triggering" value looks like, the generated test is
an explicit ``@pytest.mark.skip`` scaffold instead of a guess.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from analyzer import (
    BranchInfo,
    ClassAnalysis,
    FunctionAnalysis,
    ModuleAnalysis,
    ParameterInfo,
    RaisedExceptionInfo,
)

_INDENT = "    "
_NO_RESULT = object()  # sentinel: "could not safely compute an exact result"

# Matches simple comparisons like "x < 0", "n == 0".
_COMPARISON_RE = re.compile(
    r"^\s*(?P<lhs>[A-Za-z_][A-Za-z0-9_]*)\s*"
    r"(?P<op>==|!=|<=|>=|<|>)\s*"
    r"(?P<rhs>-?[\w.]+)\s*$"
)

# Matches a bare falsy/truthy check like "not username".
_NOT_RE = re.compile(r"^\s*not\s+([A-Za-z_][A-Za-z0-9_]*)\s*$")

# Matches "len(<param>) <op> <int>", e.g. "len(username) < 3", "len(values) == 0".
_LEN_RE = re.compile(
    r"^\s*len\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*(==|!=|<=|>=|<|>)\s*(\d+)\s*$"
)

# Only attempt exact-result evaluation for expressions built from names,
# numbers, strings, whitespace, and basic arithmetic/grouping — anything
# else (attribute access, calls, comprehensions, ...) is left alone.
_SAFE_EXPRESSION_RE = re.compile(r"^[A-Za-z0-9_ \t\.\+\-\*/%()\"',]+$")


# --------------------------------------------------------------------------
# Result types
# --------------------------------------------------------------------------


@dataclass
class GenerationStats:
    functions_considered: int = 0
    functions_tested: int = 0
    functions_skipped: int = 0
    tests_generated: int = 0
    branch_cases_generated: int = 0
    exception_cases_generated: int = 0
    duplicate_tests_skipped: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class GenerationResult:
    success: bool
    output_path: Optional[Path] = None
    stats: GenerationStats = field(default_factory=GenerationStats)
    error_message: Optional[str] = None


class TestFileAlreadyExistsError(Exception):
    """Raised when the target test file exists and overwrite was not permitted."""


# --------------------------------------------------------------------------
# Argument-value inference
# --------------------------------------------------------------------------


def _generic_value_for_annotation(annotation: Optional[str]) -> tuple[str, bool]:
    """Best-effort placeholder value for a parameter, based on its type
    annotation alone. Returns (literal_source, is_confident).
    """
    if annotation is None:
        return "None", False

    lowered = annotation.strip().lower()

    if lowered in {"int"}:
        return "1", True
    if lowered in {"float"}:
        return "1.0", True
    if lowered in {"str"}:
        return '"test"', True
    if lowered in {"bool"}:
        return "True", True
    if lowered.startswith("list") or lowered.startswith("sequence"):
        return "[1, 2, 3]", True
    if lowered.startswith("dict") or lowered.startswith("mapping"):
        return '{"key": "value"}', True
    if lowered.startswith("tuple"):
        return "(1, 2, 3)", True
    if lowered.startswith("set"):
        return "{1, 2, 3}", True
    if lowered.startswith("optional"):
        return "None", True

    return "None", False


def _falsy_value_for_annotation(annotation: Optional[str]) -> tuple[str, bool]:
    """A value that makes ``not <param>`` true, based on its annotation."""
    lowered = (annotation or "").strip().lower()

    if lowered == "str":
        return '""', True
    if lowered.startswith("list") or lowered.startswith("sequence"):
        return "[]", True
    if lowered.startswith("dict") or lowered.startswith("mapping"):
        return "{}", True
    if lowered.startswith("tuple"):
        return "()", True
    if lowered.startswith("set"):
        return "set()", True
    if lowered == "int":
        return "0", True
    if lowered == "float":
        return "0.0", True
    if lowered == "bool":
        return "False", True

    return "None", False


def _truthy_value_for_annotation(annotation: Optional[str]) -> tuple[str, bool]:
    """A value that makes ``not <param>`` false (i.e. the param is truthy)."""
    return _generic_value_for_annotation(annotation)


def _sized_value_for_annotation(annotation: Optional[str], length: int) -> Optional[str]:
    """Build a literal of a known container/string type with exactly
    ``length`` elements/characters. Returns None if the annotation isn't a
    type we know how to size (e.g. missing, or a custom class).
    """
    length = max(length, 0)
    lowered = (annotation or "").strip().lower()

    if lowered == "str":
        return '"' + ("a" * length) + '"'
    if lowered.startswith("list") or lowered.startswith("sequence"):
        return "[" + ", ".join(["1"] * length) + "]"
    if lowered.startswith("tuple"):
        if length == 0:
            return "()"
        if length == 1:
            return "(1,)"
        return "(" + ", ".join(["1"] * length) + ")"
    if lowered.startswith("set"):
        if length == 0:
            return "set()"
        return "{" + ", ".join(str(i) for i in range(length)) + "}"

    return None


def _default_argument(param: ParameterInfo) -> tuple[str, bool]:
    """Pick a baseline value for a parameter: prefer its declared default,
    then its annotation, then fall back to an honest placeholder.
    """
    if param.has_default and param.default is not None:
        return param.default, True
    return _generic_value_for_annotation(param.annotation)


def _parse_comparison(condition: str) -> Optional[tuple[str, str, str]]:
    match = _COMPARISON_RE.match(condition)
    if not match:
        return None
    return match.group("lhs"), match.group("op"), match.group("rhs")


def _value_satisfying(op: str, rhs: str) -> Optional[str]:
    """A concrete value that makes ``lhs OP rhs`` true, when rhs is a
    simple numeric literal.
    """
    try:
        rhs_num = float(rhs)
    except ValueError:
        if op == "==":
            return rhs  # e.g. comparing against a string/constant literal
        return None

    is_int = rhs_num == int(rhs_num) and "." not in rhs

    def fmt(value: float) -> str:
        return str(int(value)) if is_int else str(value)

    if op == "==":
        return fmt(rhs_num)
    if op == "!=":
        return fmt(rhs_num + 1)
    if op == "<":
        return fmt(rhs_num - 1)
    if op == "<=":
        return fmt(rhs_num)
    if op == ">":
        return fmt(rhs_num + 1)
    if op == ">=":
        return fmt(rhs_num)
    return None


def _value_violating(op: str, rhs: str) -> Optional[str]:
    inverse = {"==": "!=", "!=": "==", "<": ">=", "<=": ">", ">": "<=", ">=": "<"}
    inv_op = inverse.get(op)
    if inv_op is None:
        return None
    return _value_satisfying(inv_op, rhs)


def _param_by_name(parameters: list[ParameterInfo], name: str) -> Optional[ParameterInfo]:
    for param in parameters:
        if param.name == name:
            return param
    return None


def _condition_override_for_branch(
    branch: BranchInfo, parameters: list[ParameterInfo], want_true: bool
) -> Optional[dict[str, str]]:
    """Try to derive a single-parameter override that steers execution into
    (``want_true=True``) or away from (``want_true=False``) this branch.

    Supports three deterministic, non-symbolic patterns:
      - a direct comparison against a bare parameter name: ``x < 0``
      - a falsy/truthy check on a bare parameter name: ``not username``
      - a length comparison on a bare parameter name: ``len(values) == 0``

    Returns None if the condition doesn't match any of these shapes.
    """
    condition = branch.condition
    param_names = {p.name for p in parameters}

    parsed = _parse_comparison(condition)
    if parsed is not None:
        lhs, op, rhs = parsed
        if lhs in param_names:
            value = _value_satisfying(op, rhs) if want_true else _value_violating(op, rhs)
            if value is not None:
                return {lhs: value}

    not_match = _NOT_RE.match(condition)
    if not_match is not None:
        name = not_match.group(1)
        if name in param_names:
            param = _param_by_name(parameters, name)
            annotation = param.annotation if param else None
            value, _confident = (
                _falsy_value_for_annotation(annotation)
                if want_true
                else _truthy_value_for_annotation(annotation)
            )
            return {name: value}

    len_match = _LEN_RE.match(condition)
    if len_match is not None:
        name, op, rhs = len_match.group(1), len_match.group(2), len_match.group(3)
        if name in param_names:
            target = _value_satisfying(op, rhs) if want_true else _value_violating(op, rhs)
            if target is not None:
                try:
                    length = int(float(target))
                except ValueError:
                    length = None
                if length is not None:
                    param = _param_by_name(parameters, name)
                    sized = _sized_value_for_annotation(param.annotation if param else None, length)
                    if sized is not None:
                        return {name: sized}

    return None


def _build_arguments(
    parameters: list[ParameterInfo],
    overrides: dict[str, str],
) -> tuple[str, list[str], dict[str, str]]:
    """Render a call's argument list, applying any per-parameter overrides.

    Returns (rendered_args_source, warnings, value_map). ``value_map`` maps
    each named (non-vararg/kwarg) parameter to the literal source used for
    it, so callers can reason about — or exactly reproduce — the inputs.
    """
    warnings: list[str] = []
    parts: list[str] = []
    value_map: dict[str, str] = {}

    for param in parameters:
        if param.kind == "vararg":
            continue  # *args — safe to simply omit in a baseline call
        if param.kind == "kwarg":
            continue  # **kwargs — safe to simply omit in a baseline call

        if param.name in overrides:
            value = overrides[param.name]
        else:
            value, confident = _default_argument(param)
            if not confident:
                warnings.append(param.name)

        value_map[param.name] = value

        if param.kind == "keyword_only":
            parts.append(f"{param.name}={value}")
        else:
            parts.append(value)

    return ", ".join(parts), warnings, value_map


# --------------------------------------------------------------------------
# Exact-result inference (Issue 5)
# --------------------------------------------------------------------------


def _try_compute_exact_result(func: FunctionAnalysis, value_map: dict[str, str]):
    """For a function with no branches/loops/handlers/raises and a single
    ``return <expr>`` statement built only from its own parameters and
    literals, evaluate ``<expr>`` against the concrete argument values
    already chosen for the call, using an empty builtins namespace.

    This deliberately does NOT attempt anything beyond that: no branching,
    no calls to other functions, no attribute access. If anything about the
    expression or evaluation is uncertain, it returns ``_NO_RESULT`` rather
    than guess.
    """
    if func.branches or func.loops or func.exception_handlers or func.raised_exceptions:
        return _NO_RESULT
    if len(func.returns) != 1:
        return _NO_RESULT

    expression = func.returns[0].expression
    if not expression or not _SAFE_EXPRESSION_RE.match(expression):
        return _NO_RESULT

    try:
        namespace = {
            name: eval(literal, {"__builtins__": {}})  # noqa: S307 - trusted, generated locally
            for name, literal in value_map.items()
        }
        result = eval(expression, {"__builtins__": {}}, namespace)  # noqa: S307
    except Exception:
        return _NO_RESULT

    try:
        repr(result)
    except Exception:
        return _NO_RESULT

    return result


# --------------------------------------------------------------------------
# Test body generation
# --------------------------------------------------------------------------


def _call_expression(func: FunctionAnalysis, module_alias: str, args_src: str) -> str:
    if func.is_method:
        class_name = func.qualified_name.split(".", 1)[0]
        instance = f"{class_name.lower()}_instance"
        if func.is_static_method or func.is_class_method:
            return f"{module_alias}.{func.qualified_name}({args_src})"
        return f"{instance}.{func.name}({args_src})"
    return f"{module_alias}.{func.name}({args_src})"


def _generate_baseline_test(
    func: FunctionAnalysis, module_alias: str, warnings: list[str]
) -> tuple[str, tuple]:
    """Returns (test_source, dedup_signature)."""
    args_src, unresolved, value_map = _build_arguments(func.parameters, overrides={})
    warnings.extend(f"{func.qualified_name}: could not infer a value for '{p}'" for p in unresolved)

    call = _call_expression(func, module_alias, args_src)
    signature = (func.qualified_name, "baseline", tuple(sorted(value_map.items())))

    lines = [f"def test_{func.name}_baseline():"]
    lines.append(f'{_INDENT}"""Smoke test: {func.name} runs with typical, well-formed input."""')

    if func.raises_unconditionally:
        # An unconditional raise means the "happy path" call above would
        # always fail — this baseline test isn't safe to assert success on.
        exc_name = func.raises_unconditionally[0].exception_type or "Exception"
        lines.append(f"{_INDENT}with pytest.raises({exc_name}):")
        lines.append(f"{_INDENT * 2}{call}")
        return "\n".join(lines), signature

    exact_result = _try_compute_exact_result(func, value_map)
    if exact_result is not _NO_RESULT:
        lines.append(f"{_INDENT}assert {call} == {exact_result!r}")
        return "\n".join(lines), signature

    if func.return_annotation and func.return_annotation.strip().lower() != "none":
        lines.append(f"{_INDENT}result = {call}")
        lines.append(f"{_INDENT}# TODO: replace with the exact expected value for these inputs.")
        lines.append(f"{_INDENT}assert result is not None")
    else:
        lines.append(f"{_INDENT}{call}  # should not raise")
    return "\n".join(lines), signature


def _guarding_branch_for_raise(
    raise_info: RaisedExceptionInfo, branches: list[BranchInfo]
) -> Optional[BranchInfo]:
    """Find the nearest branch condition above a raise's line number — a
    reasonable static-analysis proxy for "which branch guards this raise".
    """
    candidate: Optional[BranchInfo] = None
    for branch in sorted(branches, key=lambda b: b.line_number, reverse=True):
        if branch.line_number <= raise_info.line_number:
            candidate = branch
            break
    return candidate


def _build_raise_guard_map(func: FunctionAnalysis) -> dict[int, RaisedExceptionInfo]:
    """Map a guarding branch's line number to the (first) conditional raise
    it protects, so branch-coverage generation and exception-coverage
    generation stay in sync instead of producing contradictory tests.
    """
    mapping: dict[int, RaisedExceptionInfo] = {}
    for raise_info in func.raised_exceptions:
        if not raise_info.is_conditional:
            continue
        branch = _guarding_branch_for_raise(raise_info, func.branches)
        if branch is not None and branch.line_number not in mapping:
            mapping[branch.line_number] = raise_info
    return mapping


def _generate_branch_test(
    func: FunctionAnalysis,
    module_alias: str,
    branch: BranchInfo,
    index: int,
    warnings: list[str],
    guard_raise: Optional[RaisedExceptionInfo] = None,
) -> Optional[tuple[str, tuple]]:
    """Generate a test that steers execution into ``branch``.

    If ``guard_raise`` is given, taking this branch is known (from static
    analysis) to raise an exception — so the generated test asserts the
    raise, rather than asserting a return value that will never happen.
    Returns (test_source, dedup_signature), or None if the condition can't
    be solved deterministically.
    """
    overrides = _condition_override_for_branch(branch, func.parameters, want_true=True)
    if overrides is None:
        return None

    args_src, unresolved, value_map = _build_arguments(func.parameters, overrides)
    warnings.extend(f"{func.qualified_name}: could not infer a value for '{p}'" for p in unresolved)
    call = _call_expression(func, module_alias, args_src)
    signature = (
        func.qualified_name,
        "raise" if guard_raise is not None else "branch",
        tuple(sorted(value_map.items())),
    )

    test_name = f"test_{func.name}_branch_{index}_line{branch.line_number}"
    lines = [f"def {test_name}():"]

    if guard_raise is not None:
        exc_name = guard_raise.exception_type or "Exception"
        lines.append(
            f'{_INDENT}"""Covers the `{branch.condition}` branch at line '
            f'{branch.line_number}, which raises {exc_name}."""'
        )
        lines.append(f"{_INDENT}with pytest.raises({exc_name}):")
        lines.append(f"{_INDENT * 2}{call}")
        return "\n".join(lines), signature

    lines.append(
        f'{_INDENT}"""Covers the `{branch.condition}` branch at line {branch.line_number}."""'
    )
    lines.append(f"{_INDENT}result = {call}")
    lines.append(f"{_INDENT}# TODO: replace with the exact expected value for this branch.")
    lines.append(f"{_INDENT}assert result is not None")
    return "\n".join(lines), signature


def _generate_unresolved_exception_test(
    func: FunctionAnalysis, raise_info: RaisedExceptionInfo, index: int, warnings: list[str]
) -> str:
    """A conditional raise whose triggering input BranchIQ could not derive
    from a supported pattern. Rather than emit a call BranchIQ can't back
    with a concrete, valid input, this is generated as a syntactically
    valid, explicitly skipped test — never a bare/undefined call, and never
    an executable `...` placeholder.
    """
    exc_name = raise_info.exception_type or "Exception"
    warnings.append(
        f"{func.qualified_name}: could not infer which input triggers "
        f"{exc_name} at line {raise_info.line_number} — filled in as a skipped scaffold."
    )
    test_name = f"test_{func.name}_raises_{exc_name.lower()}_{index}"
    reason = (
        f"BranchIQ could not infer a safe input that triggers {exc_name} "
        f"at line {raise_info.line_number}."
    )
    lines = [
        f'@pytest.mark.skip(reason="{reason}")',
        f"def {test_name}():",
        f"{_INDENT}pass",
    ]
    return "\n".join(lines)


def _generate_tests_for_function(
    func: FunctionAnalysis,
    module_alias: str,
    stats: GenerationStats,
    seen_signatures: set[tuple],
) -> list[str]:
    if func.is_method and not func.is_static_method and not func.is_class_method:
        # Skipping instance methods in V1: safely instantiating an arbitrary
        # class requires constructor-argument inference we don't yet do
        # with confidence. Static/class methods don't need an instance, so
        # they're still covered.
        stats.functions_skipped += 1
        stats.warnings.append(
            f"{func.qualified_name}: skipped (instance methods need a constructed "
            f"instance; not yet supported)."
        )
        return []
    if func.name.startswith("_") and not (func.is_static_method or func.is_class_method):
        stats.functions_skipped += 1
        return []

    stats.functions_considered += 1
    local_warnings: list[str] = []
    blocks: list[str] = []

    baseline_src, baseline_sig = _generate_baseline_test(func, module_alias, local_warnings)
    if baseline_sig not in seen_signatures:
        seen_signatures.add(baseline_sig)
        blocks.append(baseline_src)
        stats.tests_generated += 1
    else:
        stats.duplicate_tests_skipped += 1

    raise_guard_map = _build_raise_guard_map(func)
    handled_raise_lines: set[int] = set()

    for index, branch in enumerate(func.branches, start=1):
        guard_raise = raise_guard_map.get(branch.line_number)
        generated = _generate_branch_test(
            func, module_alias, branch, index, local_warnings, guard_raise=guard_raise
        )
        if generated is None:
            continue
        block, signature = generated
        if signature in seen_signatures:
            stats.duplicate_tests_skipped += 1
            if guard_raise is not None:
                handled_raise_lines.add(guard_raise.line_number)
            continue
        seen_signatures.add(signature)
        blocks.append(block)
        stats.tests_generated += 1
        if guard_raise is not None:
            stats.exception_cases_generated += 1
            handled_raise_lines.add(guard_raise.line_number)
        else:
            stats.branch_cases_generated += 1

    # Conditional raises whose guarding branch wasn't a solvable pattern
    # still get a scaffolded test — an explicit skip, so it documents
    # intent without asserting behavior BranchIQ can't back with an input.
    remaining_raises = [
        r for r in func.raised_exceptions if r.is_conditional and r.line_number not in handled_raise_lines
    ]
    for index, raise_info in enumerate(remaining_raises, start=1):
        block = _generate_unresolved_exception_test(func, raise_info, index, local_warnings)
        blocks.append(block)
        stats.tests_generated += 1
        stats.exception_cases_generated += 1

    stats.functions_tested += 1
    stats.warnings.extend(local_warnings)
    return blocks


# --------------------------------------------------------------------------
# File assembly
# --------------------------------------------------------------------------


def _default_output_dir(source_path: Path) -> Path:
    """``<source_directory>/tests`` — tests live next to the code they
    cover, not inside BranchIQ's own project root.
    """
    return source_path.resolve().parent / "tests"


def _import_path_expression(source_dir: Path, output_dir: Path) -> str:
    """Build a portable (relative, no machine-specific absolute path)
    Python expression that resolves to ``source_dir`` at test-run time,
    computed relative to the generated test file's own location.
    """
    try:
        relative = os.path.relpath(source_dir, start=output_dir)
    except ValueError:
        # Different drives on Windows — relpath can't bridge them. Fall
        # back to an explicit, clearly-labeled TODO rather than silently
        # embedding a machine-specific path.
        return (
            'Path(__file__).resolve().parent  # TODO: source file is on a different '
            'drive than the tests directory; set this path manually'
        )

    relative_posix = Path(relative).as_posix()
    if relative_posix in (".", ""):
        return "Path(__file__).resolve().parent"
    return f'(Path(__file__).resolve().parent / "{relative_posix}").resolve()'


def _build_file_header(module: ModuleAnalysis, module_alias: str, output_dir: Path) -> str:
    source_dir = module.file_path.resolve().parent
    path_expression = _import_path_expression(source_dir, output_dir.resolve())

    return (
        f'"""Auto-generated pytest suite for `{module.file_path.name}`.\n\n'
        f"Generated by BranchIQ — deterministic, AST-based static analysis.\n"
        f"Review every `# TODO` before trusting these tests: BranchIQ infers\n"
        f"plausible inputs from parameter types, defaults, and branch\n"
        f"conditions, but it does not invent exact expected return values.\n"
        f'"""\n\n'
        f"import sys\n"
        f"from pathlib import Path\n\n"
        f"import pytest\n\n"
        f"# Make the analyzed module importable no matter where pytest is run from.\n"
        f"# Computed relative to this file's own location — portable across machines\n"
        f"# and operating systems.\n"
        f"sys.path.insert(0, str({path_expression}))\n"
        f"import {module.module_name} as {module_alias}\n"
    )


def generate_tests(
    module: ModuleAnalysis,
    output_dir: Optional[Path] = None,
    overwrite: bool = False,
) -> GenerationResult:
    """Generate a pytest file for ``module`` and write it to ``output_dir``.

    When ``output_dir`` is omitted, tests are written to
    ``<source_directory>/tests/test_<module>.py`` — next to the analyzed
    source file, not into BranchIQ's own working directory.

    Raises :class:`TestFileAlreadyExistsError` if the target file exists and
    ``overwrite`` is False — callers should catch this and ask the user
    before proceeding, rather than silently clobbering hand-edited tests.
    """
    stats = GenerationStats()
    module_alias = module.module_name

    if output_dir is None:
        output_dir = _default_output_dir(module.file_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"test_{module.module_name}.py"

    if output_path.exists() and not overwrite:
        raise TestFileAlreadyExistsError(
            f"{output_path} already exists. Pass overwrite=True (or --overwrite on "
            f"the CLI) to regenerate it."
        )

    sections: list[str] = [_build_file_header(module, module_alias, output_dir)]
    seen_signatures: set[tuple] = set()

    for func in module.functions:
        blocks = _generate_tests_for_function(func, module_alias, stats, seen_signatures)
        sections.extend(blocks)

    for cls in module.classes:
        class_blocks: list[str] = []
        for method in cls.methods:
            method_blocks = _generate_tests_for_function(method, module_alias, stats, seen_signatures)
            class_blocks.extend(method_blocks)
        if class_blocks:
            sections.append(f"# --- {cls.name} ---")
            sections.extend(class_blocks)

    if stats.tests_generated == 0:
        sections.append(
            "# BranchIQ found no functions it could confidently generate tests for."
        )

    content = "\n\n\n".join(sections) + "\n"

    try:
        output_path.write_text(content, encoding="utf-8")
    except OSError as exc:
        return GenerationResult(success=False, error_message=f"Could not write test file: {exc}", stats=stats)

    return GenerationResult(success=True, output_path=output_path, stats=stats)