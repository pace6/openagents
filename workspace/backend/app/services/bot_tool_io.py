"""Read string inputs and format text results for bot tools."""

from typing import Optional


def text_result(t: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": t}], "isError": error}


def string_arg(args: dict, key: str) -> Optional[str]:
    v = args.get(key)
    return v if isinstance(v, str) else None
