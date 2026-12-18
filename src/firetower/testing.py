from unittest.mock import NonCallableMock


def as_mock(value: object) -> NonCallableMock:
    """Return a collaborator that a test replaced with a mock, typed as one."""
    if not isinstance(value, NonCallableMock):
        raise TypeError(f"Expected a mock, got {type(value).__name__}")
    return value
