"""Errors raised while converting schemas, before any row validation."""

from contextlib import contextmanager
from typing import Any, Iterator, Optional


class PoldanticError(Exception):
    """Base exception for all Poldantic errors."""


class SchemaConversionError(PoldanticError):
    """A conversion failed at a field or at the schema root."""

    def __init__(self, message: str, field_name: Optional[str] = None, field_type: Any = None):
        self.field_name = field_name
        self.field_type = field_type
        if field_name is not None:
            message = f"Field '{field_name}': {message}"
        if field_type is not None:
            # Malformed or recursive Polars dtypes may fail to format themselves.
            try:
                label = str(field_type)
            except Exception:
                label = type(field_type).__name__
            message = f"{message} (type: {label})"
        super().__init__(message)


class UnsupportedTypeError(SchemaConversionError):
    """Strict conversion encountered a type that would need a fallback."""

    def __init__(self, field_type: Any, field_name: Optional[str] = None):
        super().__init__("Unsupported type for conversion", field_name, field_type)


class InvalidSchemaError(SchemaConversionError):
    """The input model or Polars schema is invalid or malformed."""


class RecursiveModelError(SchemaConversionError):
    """An active Pydantic model appeared again while expanding a struct."""


@contextmanager
def conversion_context(message: str, path: Optional[str], field_type: Any) -> Iterator[None]:
    """Preserve the most specific field path and chain underlying library errors."""
    try:
        yield
    except PoldanticError:
        raise
    except Exception as exc:
        raise SchemaConversionError(f"{message}: {exc}", path, field_type) from exc


def field_path(parent: Optional[str], name: str) -> str:
    return name if parent is None else f"{parent}.{name}"
