def optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None
