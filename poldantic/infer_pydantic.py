"""
Polars schema ➜ Pydantic model inference.

- Accepts dtype classes (pl.Int64) or instances (pl.Int64()) interchangeably.
- Lists and Structs resolve recursively.
- Fields are Optional[...] by default, mirroring Polars' nullable-by-default semantics.
"""

from __future__ import annotations

import datetime as _dt
import sys
from contextvars import ContextVar
from dataclasses import dataclass, replace
from decimal import Decimal as _Decimal
from typing import Any, Dict, List, Optional, Tuple, Type

import polars as pl
from pydantic import AfterValidator, BaseModel, Field, create_model
from typing_extensions import Annotated

from ._model import _PolarsModel

__all__ = ["to_pydantic_model", "Settings", "settings", "get_settings", "set_settings"]


# ------------------------- Settings -------------------------


if sys.version_info >= (3, 10):

    @dataclass(frozen=True, slots=True)
    class Settings:
        """
        Tunable knobs for reverse inference behavior.

        Settings are immutable and thread-safe using contextvars.
        To change settings, create a new Settings instance and use set_settings().
        """

        decimal_precision: int = 38
        decimal_scale: int = 18
        durations_as_timedelta: bool = True
        treat_enum_as_str: bool = True  # Polars Enum/Categorical ➜ str in Pydantic

        def copy(self, **changes: Any) -> Settings:
            """Create a copy of settings with specified changes."""
            return replace(self, **changes)

else:

    @dataclass(frozen=True)
    class Settings:
        """
        Tunable knobs for reverse inference behavior.

        Settings are immutable and thread-safe using contextvars.
        To change settings, create a new Settings instance and use set_settings().
        """

        decimal_precision: int = 38
        decimal_scale: int = 18
        durations_as_timedelta: bool = True
        treat_enum_as_str: bool = True  # Polars Enum/Categorical ➜ str in Pydantic

        def copy(self, **changes: Any) -> Settings:
            """Create a copy of settings with specified changes."""
            return replace(self, **changes)


# Global default settings
_DEFAULT_SETTINGS = Settings()

# Context-local settings (for thread/async safety)
_settings_context: ContextVar[Optional[Settings]] = ContextVar(
    "poldantic_pydantic_settings", default=None
)


def get_settings() -> Settings:
    """Get current settings (context-aware)."""
    ctx_settings = _settings_context.get()
    return ctx_settings if ctx_settings is not None else _DEFAULT_SETTINGS


def set_settings(new_settings: Settings) -> None:
    """Set settings for current context."""
    _settings_context.set(new_settings)


# Backward compatibility: module-level settings object
class _SettingsProxy:
    """Proxy object that forwards attribute access to context-aware settings."""

    def __getattr__(self, name: str) -> Any:
        return getattr(get_settings(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        # For backward compatibility, update the context
        current = get_settings()
        new_settings = current.copy(**{name: value})
        set_settings(new_settings)


settings = _SettingsProxy()


# ------------------------- Helpers -------------------------


# Use dtype classes as keys so parameters such as time zone do not affect lookup.
_POLARS_TO_PYTHON: Dict[Any, Type[Any]] = {
    pl.Int8: int,
    pl.Int16: int,
    pl.Int32: int,
    pl.Int64: int,
    pl.UInt8: int,
    pl.UInt16: int,
    pl.UInt32: int,
    pl.UInt64: int,
    pl.Float32: float,
    pl.Float64: float,
    pl.Utf8: str,
    pl.Boolean: bool,
    pl.Binary: bytes,
    pl.Date: _dt.date,
    pl.Datetime: _dt.datetime,
    pl.Time: _dt.time,
    pl.Decimal: _Decimal,
}


def _build_model(
    model_name: str,
    schema: Dict[str, Any],
    model_cache: Dict[Any, Type[BaseModel]],
    force_optional: bool,
) -> Type[BaseModel]:
    fields: Dict[str, Tuple[Any, Any]] = {}
    for name, dtype in schema.items():
        annotation = _resolve_dtype(dtype, model_name, model_cache, force_optional)
        default: Any = ...
        if force_optional:
            annotation = Optional[annotation]
            default = None

        # Private names disappear in Pydantic. Other names can shadow model methods
        # or be interpreted as create_model options. Reserve all real columns first.
        key = name
        if name.startswith("_") or hasattr(_PolarsModel, name):
            key = f"column_{len(fields)}"
            while key in schema or key in fields:
                key += "_"
            default = Field(default, alias=name)
        fields[key] = (annotation, default)
    return create_model(model_name, __base__=_PolarsModel, **fields)


# ------------------------- Resolution -------------------------


def _iter_struct_fields(sf: pl.Struct):
    """Yield (name, dtype) for struct fields, accepting tuple- or Field-based representations."""
    for f in sf.fields:
        if isinstance(f, tuple):  # e.g. ("x", pl.Int64)
            yield f[0], f[1]
        else:  # polars.Field-like
            yield f.name, f.dtype


def _decimal_annotation(precision: int, scale: int) -> Any:
    def validate(value: _Decimal) -> _Decimal:
        # Decimal.normalize() rounds to the active context, which may have fewer
        # significant digits than the column. Inspect the exact coefficient.
        _, digits, exponent = value.as_tuple()
        if not isinstance(exponent, int):
            raise ValueError("Expected a finite decimal")
        if value.is_zero():
            return value
        if len(digits) + exponent > precision - scale:
            raise ValueError(f"Expected at most {precision - scale} integer digits")
        excess = -exponent - scale
        if excess > 0 and any(digits[-excess:]):
            raise ValueError(f"Expected at most {scale} decimal places")
        return value

    return Annotated[_Decimal, AfterValidator(validate)]


def _resolve_dtype(
    dtype: Any,
    model_name: str,
    model_cache: Dict[Any, Type[BaseModel]],
    force_optional: bool,
) -> Any:
    if isinstance(dtype, pl.List):
        inner = _resolve_dtype(dtype.inner, model_name, model_cache, force_optional)
        return List[Optional[inner]] if force_optional else List[inner]

    if isinstance(dtype, pl.Struct):
        struct = dict(_iter_struct_fields(dtype))
        key = tuple(struct.items())
        if key not in model_cache:
            model_cache[key] = _build_model(
                f"{model_name}Struct", struct, model_cache, force_optional
            )
        return model_cache[key]

    base = dtype if isinstance(dtype, type) else type(dtype)
    if base is pl.Duration:
        return _dt.timedelta if get_settings().durations_as_timedelta else int
    if base in (pl.Enum, pl.Categorical):
        return str if get_settings().treat_enum_as_str else Any
    if dtype is pl.Decimal:
        # A bare dtype has no parameters, so use the current context's defaults.
        config = get_settings()
        return _decimal_annotation(config.decimal_precision, config.decimal_scale)
    return _POLARS_TO_PYTHON.get(base, Any)


# ------------------------- Public API -------------------------


def to_pydantic_model(
    schema: Dict[str, pl.DataType],
    model_name: str = "PolarsModel",
    force_optional: bool = True,
) -> Type[BaseModel]:
    """
    Create a Pydantic model from a Polars schema dictionary.

    This inspects a mapping of field names to Polars dtypes and constructs a
    new `pydantic.BaseModel` subclass with matching field names and types.
    Nested `pl.Struct` and `pl.List` types are resolved recursively into
    nested Pydantic models and typed lists.

    Parameters
    ----------
    schema : dict[str, pl.DataType]
        Field name to Polars dtype mapping. Dtypes may be specified as either
        Polars dtype *classes* (e.g. `pl.Int64`) or dtype *instances*
        (e.g. `pl.Int64()`).
    model_name : str, default="PolarsModel"
        The name assigned to the generated Pydantic model class.
    force_optional : bool, default=True
        If True, wraps all field types in `Optional[...]` to reflect Polars'
        nullable-by-default semantics. If False, all fields are required.

    Returns
    -------
    Type[pydantic.BaseModel]
        A dynamically generated Pydantic model class.

    Notes
    -----
    - List elements are nullable when `force_optional=True`, including nested lists.
    - `pl.Struct([...])` maps to a nested Pydantic model.
    - Columns that conflict with Pydantic use aliases. Dumps use the original
      column names by default, including inside structs.
    - Unsupported or ambiguous dtypes map to `typing.Any`.
    - Reuses nested model definitions via an internal cache for repeated
      struct shapes.

    Examples
    --------
    >>> import polars as pl
    >>> schema = {
    ...     'id': pl.Int64,
    ...     'name': pl.Utf8,
    ...     'tags': pl.List(pl.Utf8())
    ... }
    >>> Model = to_pydantic_model(schema, model_name="UserModel")
    >>> Model(id=1, name="Alice", tags=["x", "y"])
    UserModel(id=1, name='Alice', tags=['x', 'y'])
    """
    return _build_model(model_name, schema, {}, force_optional)
