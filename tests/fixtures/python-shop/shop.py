"""Summarize token formats for the shop's support desk. Never use these labels for access decisions."""

from collections import Counter

from jose import JWTError, jwt


def format_label(sample):
    """Read the untrusted header for display, without retaining any customer data."""
    try:
        header = jwt.get_unverified_header(sample)
    except JWTError:
        return "unreadable"
    kind = header.get("typ", "unspecified")
    algorithm = header.get("alg", "unspecified")
    if not isinstance(kind, str) or not isinstance(algorithm, str):
        return "unreadable"
    return f"{kind.upper()} / {algorithm}"


def daily_summary(samples):
    return sorted(Counter(map(format_label, samples)).items())
