"""generator.py — Deterministic pytest test generation for BranchIQ.

Consumes the structured output of ``analyzer.py`` and writes an actual
pytest file to disk. Every generated test is derived from concrete static
analysis facts (parameter annotations/defaults, branch conditions, raised
exceptions) rather than invented — where the analysis genuinely can't tell
us what a "valid" or "triggering" value looks like, the generated test says
so explicitly with a ``# TODO`` comment instead of guessing.
"""

from __future__ import annotations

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

# Matches simple comparisons like "x < 0", "n == 0", "len(items) == 0".
_COMPARISON_RE = re.compile(
    r"^\s*(?P<lhs>[A-Za-z_][A-Za-z0-9_.\[\]]*(?:\([^)]*\))?)\s*"
    r"(?P<op>==|!=|<=|>=|<|>)\s*"
    r"(?P<rhs>-?[\w.]+)\s*$"
)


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

    normalized = annotation.strip()
    lowered = normalized.lower()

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
    """A concrete value for the LHS variable that makes ``lhs OP rhs`` true,
    when rhs is a simple numeric literal.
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


def _build_arguments(
    parameters: list[ParameterInfo],
    overrides: dict[str, str],
) -> tuple[str, list[str]]:
    """Render a call's argument list, applying any per-parameter overrides.
    Returns the rendered argument source and a list of warnings for
    parameters we couldn't confidently infer a value for.
    """
    warnings: list[str] = []
    parts: list[str] = []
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

        if param.kind == "keyword_only":
            parts.append(f"{param.name}={value}")
        else:
            parts.append(value)

    return ", ".join(parts), warnings


# --------------------------------------------------------------------------
# Test body generation
# --------------------------------------------------------------------------


def _call_expression(func: FunctionAnalysis, module_alias: str, args_src: str) -> str:
    if func.is_method:
        class_name = func.qualified_name.split(".", 1)[0]
        instance = f"{class_name.lower()}_instance"
        if func.is_static_method:
            return f"{module_alias}.{func.qualified_name}({args_src})"
        if func.is_class_method:
            return f"{module_alias}.{func.qualified_name}({args_src})"
        prefix = f"{args_src}" if not args_src else args_src
        return f"{instance}.{func.name}({prefix})"
    return f"{module_alias}.{func.name}({args_src})"


def _generate_baseline_test(
    func: FunctionAnalysis, module_alias: str, warnings: list[str]
) -> str:
    args_src, unresolved = _build_arguments(func.parameters, overrides={})
    warnings.extend(f"{func.qualified_name}: could not infer a value for '{p}'" for p in unresolved)

    call = _call_expression(func, module_alias, args_src)
    lines = [f"def test_{func.name}_baseline():"]
    lines.append(f'{_INDENT}"""Smoke test: {func.name} runs with typical, well-formed input."""')
    if func.raises_unconditionally:
        # An unconditional raise means the "happy path" call above would
        # always fail — this baseline test isn't safe to assert success on.
        exc_name = func.raises_unconditionally[0].exception_type or "Exception"
        lines.append(f"{_INDENT}with pytest.raises({exc_name}):")
        lines.append(f"{_INDENT * 2}{call}")
        return "\n".join(lines)

    if func.return_annotation and func.return_annotation.strip().lower() != "none":
        lines.append(f"{_INDENT}result = {call}")
        lines.append(f"{_INDENT}# TODO: replace with the exact expected value for these inputs.")
        lines.append(f"{_INDENT}assert result is not None")
    else:
        lines.append(f"{_INDENT}{call}  # should not raise")
    return "\n".join(lines)


def _condition_override_for_branch(
    branch: BranchInfo, parameters: list[ParameterInfo], want_true: bool
) -> Optional[dict[str, str]]:
    """Try to derive a single-parameter override that steers execution into
    (``want_true=True``) or away from (``want_true=False``) this branch.
    Returns None if the condition isn't a simple comparison we can solve.
    """
    parsed = _parse_comparison(branch.condition)
    if parsed is None:
        return None
    lhs, op, rhs = parsed

    param_names = {p.name for p in parameters}
    if lhs not in param_names:
        return None

    value = _value_satisfying(op, rhs) if want_true else _value_violating(op, rhs)
    if value is None:
        return None
    return {lhs: value}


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
    generation can stay in sync instead of producing contradictory tests.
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
) -> Optional[str]:
    """Generate a test that steers execution into ``branch``.

    If ``guard_raise`` is given, taking this branch is known (from static
    analysis) to raise an exception — so the generated test asserts the
    raise, rather than asserting a return value that will never happen.
    """
    overrides = _condition_override_for_branch(branch, func.parameters, want_true=True)
    if overrides is None:
        return None  # condition too complex to solve deterministically

    args_src, unresolved = _build_arguments(func.parameters, overrides)
    warnings.extend(f"{func.qualified_name}: could not infer a value for '{p}'" for p in unresolved)
    call = _call_expression(func, module_alias, args_src)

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
        return "\n".join(lines)

    lines.append(
        f'{_INDENT}"""Covers the `{branch.condition}` branch at line {branch.line_number}."""'
    )
    lines.append(f"{_INDENT}result = {call}")
    lines.append(f"{_INDENT}# TODO: replace with the exact expected value for this branch.")
    lines.append(f"{_INDENT}assert result is not None")
    return "\n".join(lines)


def _generate_unresolved_exception_test(
    func: FunctionAnalysis, raise_info: RaisedExceptionInfo, index: int, warnings: list[str]
) -> str:
    """A conditional raise whose triggering input BranchIQ could not derive
    from a simple comparison. Rather than assert behavior we can't back
    with a concrete input (which would just be a guaranteed-failing test),
    this scaffold is generated as an explicit skip with a TODO.
    """
    exc_name = raise_info.exception_type or "Exception"
    warnings.append(
        f"{func.qualified_name}: could not infer which input triggers "
        f"{exc_name} at line {raise_info.line_number} — filled in as a skipped scaffold."
    )
    test_name = f"test_{func.name}_raises_{exc_name.lower()}_{index}"
    lines = [f"def {test_name}():"]
    lines.append(
        f'{_INDENT}"""Expects {exc_name} to be raised (line {raise_info.line_number})."""'
    )
    lines.append(
        f"{_INDENT}pytest.skip("
        f'"TODO: BranchIQ could not infer an input that triggers this exception. '
        f'Provide one and remove this skip.")'
    )
    lines.append(f"{_INDENT}with pytest.raises({exc_name}):")
    lines.append(f"{_INDENT * 2}{func.name}(...)  # TODO: call with a triggering input")
    return "\n".join(lines)


def _generate_tests_for_function(
    func: FunctionAnalysis, module_alias: str, stats: GenerationStats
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
    blocks: list[str] = [_generate_baseline_test(func, module_alias, local_warnings)]
    stats.tests_generated += 1

    raise_guard_map = _build_raise_guard_map(func)
    handled_raise_lines: set[int] = set()

    for index, branch in enumerate(func.branches, start=1):
        guard_raise = raise_guard_map.get(branch.line_number)
        block = _generate_branch_test(
            func, module_alias, branch, index, local_warnings, guard_raise=guard_raise
        )
        if block:
            blocks.append(block)
            stats.tests_generated += 1
            if guard_raise is not None:
                stats.exception_cases_generated += 1
                handled_raise_lines.add(guard_raise.line_number)
            else:
                stats.branch_cases_generated += 1

    # Conditional raises whose guarding branch wasn't a simple, solvable
    # comparison (e.g. `if not username:`) still get a scaffolded test —
    # generated as a skip so it documents intent without failing outright.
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


def _render_class_instantiation_note(cls: ClassAnalysis) -> list[str]:
    if cls.has_trivial_constructor:
        return [f"{cls.name.lower()}_instance = module.{cls.name}()"]
    return [
        f"# TODO: {cls.name} requires constructor arguments BranchIQ could not "
        f"infer.",
        f"# {cls.name.lower()}_instance = module.{cls.name}(...)",
    ]


# --------------------------------------------------------------------------
# File assembly
# --------------------------------------------------------------------------


def _build_file_header(module: ModuleAnalysis, module_alias: str) -> str:
    source_dir = str(module.file_path.resolve().parent)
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
        f"# Make the analyzed module importable regardless of how pytest is invoked.\n"
        f"sys.path.insert(0, r\"{source_dir}\")\n"
        f"import {module.module_name} as {module_alias}\n"
    )


def generate_tests(
    module: ModuleAnalysis,
    output_dir: Path = Path("tests"),
    overwrite: bool = False,
) -> GenerationResult:
    """Generate a pytest file for ``module`` and write it to ``output_dir``.

    Raises :class:`TestFileAlreadyExistsError` if the target file exists and
    ``overwrite`` is False — callers should catch this and ask the user
    before proceeding, rather than silently clobbering hand-edited tests.
    """
    stats = GenerationStats()
    module_alias = module.module_name

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"test_{module.module_name}.py"

    if output_path.exists() and not overwrite:
        raise TestFileAlreadyExistsError(
            f"{output_path} already exists. Pass overwrite=True (or --overwrite on "
            f"the CLI) to regenerate it."
        )

    sections: list[str] = [_build_file_header(module, module_alias)]

    for func in module.functions:
        blocks = _generate_tests_for_function(func, module_alias, stats)
        sections.extend(blocks)

    for cls in module.classes:
        class_blocks: list[str] = []
        for method in cls.methods:
            method_blocks = _generate_tests_for_function(method, module_alias, stats)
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