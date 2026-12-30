"""Shared constraints for Polars decimal schemas."""

from typing import Any, Optional

from .exceptions import InvalidSchemaError


def validate_decimal(precision: int, scale: int, path: Optional[str], dtype: Any) -> None:
    if type(precision) is not int or not 1 <= precision <= 38:
        raise InvalidSchemaError(
            f"Decimal precision must be an integer from 1 to 38, got {precision!r}", path, dtype
        )
    if type(scale) is not int or not 0 <= scale <= precision:
        raise InvalidSchemaError(
            f"Decimal scale must be an integer from 0 to {precision}, got {scale!r}", path, dtype
        )
