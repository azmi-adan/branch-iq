"""calculator.py — sample source file used to demonstrate BranchIQ.

Deliberately includes a spread of control-flow shapes (simple arithmetic,
if/else, multi-branch if/elif/else, nested conditions, raised exceptions,
loops, and edge cases like empty/zero/negative input) so that BranchIQ's
analyzer and generator have something meaningful to work with.
"""

from __future__ import annotations


def add(a: float, b: float) -> float:
    """Return the sum of two numbers. No branching — a pure baseline case."""
    return a + b


def divide(a: float, b: float) -> float:
    """Divide ``a`` by ``b``, raising an explicit error on a zero divisor."""
    if b == 0:
        raise ZeroDivisionError("Cannot divide by zero")
    return a / b


def classify_number(n: int) -> str:
    """Classify an integer as positive, negative, or zero (if/elif/else)."""
    if n > 0:
        return "positive"
    elif n < 0:
        return "negative"
    else:
        return "zero"


def calculate_discount(price: float, is_member: bool) -> float:
    """Apply a tiered discount based on membership status and price.

    Demonstrates nested branching: an outer if/else on ``is_member``, with
    an inner if/elif/else tier structure on the member path.
    """
    if price < 0:
        raise ValueError("Price cannot be negative")

    if is_member:
        if price > 100:
            return price * 0.80
        elif price > 50:
            return price * 0.90
        else:
            return price
    else:
        return price


def validate_username(username: str) -> bool:
    """Validate a username, raising on the empty-string and too-short edge cases."""
    if not username:
        raise ValueError("Username cannot be empty")
    if len(username) < 3:
        raise ValueError("Username must be at least 3 characters long")
    return True


def average(numbers: list[float]) -> float:
    """Compute the average of a list, guarding the empty-input edge case."""
    if not numbers:
        raise ValueError("Cannot compute the average of an empty list")
    return sum(numbers) / len(numbers)


def sum_positive(numbers: list[int]) -> int:
    """Sum only the positive values in a list — demonstrates a loop with an
    internal branch, and naturally handles the empty-list edge case (0).
    """
    total = 0
    for number in numbers:
        if number > 0:
            total += number
    return total