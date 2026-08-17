"""main.py — CLI entry point for the BranchIQ engine.

Usage:

    python engine/main.py <path/to/source_file.py> [--out DIR] [--overwrite]

This is designed to be invoked as a subprocess by the BranchIQ VS Code
extension (src/extension.ts), so:

  * All user-facing output goes to stdout/stderr as plain text.
  * Exit codes are meaningful and stable (see below) so the extension can
    branch on them without scraping text.
  * There is no interactive prompting — every decision is driven by flags.

Exit codes:
    0  Success — tests were generated.
    1  Invalid usage (bad arguments) or target file not found.
    2  The target file could not be parsed (syntax error) or read.
    3  Test generation failed (e.g. output file exists and --overwrite
       was not passed, or a write error occurred).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from analyzer import AnalysisResult, ModuleAnalysis, analyze_file
from generator import GenerationResult, TestFileAlreadyExistsError, generate_tests

EXIT_OK = 0
EXIT_BAD_USAGE = 1
EXIT_ANALYSIS_FAILED = 2
EXIT_GENERATION_FAILED = 3


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="branchiq",
        description="Analyze a Python file and generate a pytest test suite for it.",
    )
    parser.add_argument("source_file", type=str, help="Path to the Python file to analyze.")
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help=(
            "Directory to write the generated test file into. Defaults to a "
            "'tests' directory next to the analyzed source file "
            "(e.g. examples/tests/ for examples/calculator.py)."
        ),
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the generated test file if it already exists.",
    )
    return parser.parse_args(argv)


def _print_analysis_summary(module: ModuleAnalysis) -> None:
    total_functions = len(module.all_functions)
    total_branches = sum(len(f.branches) for f in module.all_functions)
    total_loops = sum(len(f.loops) for f in module.all_functions)
    total_handlers = sum(len(f.exception_handlers) for f in module.all_functions)
    total_raises = sum(len(f.raised_exceptions) for f in module.all_functions)

    print(f"Analyzed: {module.file_path}")
    print(f"  Top-level functions : {len(module.functions)}")
    print(f"  Classes             : {len(module.classes)}")
    print(f"  Methods (in classes): {total_functions - len(module.functions)}")
    print(f"  Branches detected   : {total_branches}")
    print(f"  Loops detected      : {total_loops}")
    print(f"  Except handlers     : {total_handlers}")
    print(f"  Raise statements    : {total_raises}")

    for func in module.all_functions:
        flags = []
        if func.has_branches:
            flags.append(f"{len(func.branches)} branch(es)")
        if func.has_loops:
            flags.append(f"{len(func.loops)} loop(s)")
        if func.raised_exceptions:
            flags.append(f"{len(func.raised_exceptions)} raise(s)")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        print(f"    - {func.qualified_name}(...) complexity={func.complexity_score}{flag_str}")


def _print_generation_summary(result: GenerationResult) -> None:
    stats = result.stats
    print(f"Generated: {result.output_path}")
    print(f"  Functions considered : {stats.functions_considered}")
    print(f"  Functions tested     : {stats.functions_tested}")
    print(f"  Functions skipped    : {stats.functions_skipped}")
    print(f"  Tests generated      : {stats.tests_generated}")
    print(f"    baseline + branch  : {stats.branch_cases_generated}")
    print(f"    exception cases    : {stats.exception_cases_generated}")
    if stats.duplicate_tests_skipped:
        print(f"  Duplicate tests skipped: {stats.duplicate_tests_skipped}")
    if stats.warnings:
        print(f"  Warnings ({len(stats.warnings)}):")
        for warning in stats.warnings:
            print(f"    - {warning}")


def run(argv: list[str]) -> int:
    try:
        args = _parse_args(argv)
    except SystemExit as exc:
        # argparse already printed usage/errors; normalize the exit code.
        return EXIT_BAD_USAGE if exc.code not in (0,) else EXIT_OK

    source_path = Path(args.source_file)
    if not source_path.exists():
        print(f"error: file not found: {source_path}", file=sys.stderr)
        return EXIT_BAD_USAGE
    if source_path.suffix != ".py":
        print(f"error: not a Python file: {source_path}", file=sys.stderr)
        return EXIT_BAD_USAGE

    print("=" * 60)
    print("BranchIQ — static analysis")
    print("=" * 60)

    analysis: AnalysisResult = analyze_file(source_path)
    if not analysis.success or analysis.module is None:
        location = f" (line {analysis.error_line})" if analysis.error_line else ""
        print(f"error: analysis failed{location}: {analysis.error_message}", file=sys.stderr)
        return EXIT_ANALYSIS_FAILED

    _print_analysis_summary(analysis.module)

    print()
    print("=" * 60)
    print("BranchIQ — test generation")
    print("=" * 60)

    try:
        generation: GenerationResult = generate_tests(
            analysis.module,
            output_dir=Path(args.out) if args.out else None,
            overwrite=args.overwrite,
        )
    except TestFileAlreadyExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_GENERATION_FAILED

    if not generation.success:
        print(f"error: generation failed: {generation.error_message}", file=sys.stderr)
        return EXIT_GENERATION_FAILED

    _print_generation_summary(generation)
    return EXIT_OK


def main() -> None:
    exit_code = run(sys.argv[1:])
    sys.exit(exit_code)


if __name__ == "__main__":
    main()