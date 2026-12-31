"""Safe use of caller-supplied ids in the path of an API URL."""
from typing import Any
from urllib.parse import quote


def path_segment(value: Any, param_name: str) -> str:
    """Percent-encode an id so it stays one URL path segment, or raise ValueError.

    Ids in tool calls come from chat text. HTTP clients collapse "..", so a raw
    f-string lets job_id="../variables?x=" turn a job-log read into a read of the
    project's CI/CD variables, with the user's saved token.
    """
    text = str(value).strip()
    if text in ('', '.', '..'):
        raise ValueError(f"Invalid {param_name}: {text!r}")
    return quote(text, safe='')
