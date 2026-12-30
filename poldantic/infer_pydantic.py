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
from typing import Any, Dict, List, Mapping, Optional, Tuple, Type, Union

import polars as pl
from pydantic import AfterValidator, BaseModel, Field, create_model
from typing_extensions import Annotated

from ._decimal import validate_decimal
from ._model import _PolarsModel
from .exceptions import InvalidSchemaError, UnsupportedTypeError, conversion_context, field_path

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


def _struct_fields(dtype: pl.Struct, path: str) -> Dict[str, Any]:
    fields: Dict[str, Any] = {}
    for field in dtype.fields:
        if isinstance(field, tuple) and len(field) == 2:
            name, inner = field
        elif isinstance(field, pl.Field):
            name, inner = field.name, field.dtype
        else:
            raise InvalidSchemaError("Expected a Polars Field or (name, dtype) pair", path, field)
        if not isinstance(name, str):
            raise InvalidSchemaError("Struct field names must be strings", path, type(name))
        if name in fields:
            raise InvalidSchemaError("Duplicate struct field", field_path(path, name), inner)
        fields[name] = inner
    return fields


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


class _ModelBuilder:
    """Keep settings and the nested model cache local to one schema conversion."""

    def __init__(self, model_name: str, force_optional: bool, strict: bool):
        self.model_name = model_name
        self.force_optional = force_optional
        self.strict = strict
        self.cache: Dict[Any, Type[BaseModel]] = {}
        self.config = get_settings()
        self.decimal_type: Any = None

    def build(
        self, schema: Mapping[str, Any], path: Optional[str] = None, active: Tuple[int, ...] = ()
    ) -> Type[BaseModel]:
        fields: Dict[str, Tuple[Any, Any]] = {}
        shape = []
        for name, dtype in schema.items():
            if not isinstance(name, str):
                raise InvalidSchemaError("Column names must be strings", path, type(name))
            column = field_path(path, name)
            with conversion_context("Could not infer Pydantic field", column, dtype):
                annotation = self.resolve(dtype, column, active)
                shape.append((name, annotation))
                default: Any = ...
                if self.force_optional:
                    annotation = Optional[annotation]
                    default = None

                # Reserve real column names before generating aliases.
                key = name
                if name.startswith("_") or hasattr(_PolarsModel, name):
                    key = f"column_{len(fields)}"
                    while key in schema or key in fields:
                        key += "_"
                    default = Field(default, alias=name)
                fields[key] = (annotation, default)

        if path is None:
            return create_model(self.model_name, __base__=_PolarsModel, **fields)
        # Cache only after validating every field. Raw dtypes can be cyclic or unhashable.
        cache_key = tuple(shape)
        if cache_key not in self.cache:
            self.cache[cache_key] = create_model(
                f"{self.model_name}Struct", __base__=_PolarsModel, **fields
            )
        return self.cache[cache_key]

    def resolve(self, dtype: Any, path: str, active: Tuple[int, ...]) -> Any:
        if isinstance(dtype, (pl.List, pl.Struct)):
            if id(dtype) in active:
                raise InvalidSchemaError("Recursive Polars dtype", path, type(dtype))
            active = active + (id(dtype),)
            if isinstance(dtype, pl.List):
                inner = self.resolve(dtype.inner, f"{path}[]", active)
                return List[Optional[inner]] if self.force_optional else List[inner]
            return self.build(_struct_fields(dtype, path), path, active)

        base = dtype if isinstance(dtype, type) else type(dtype)
        if base is pl.DataType or not issubclass(base, pl.DataType):
            raise InvalidSchemaError("Expected a Polars dtype class or instance", path, dtype)
        if base in (pl.List, pl.Struct):
            raise InvalidSchemaError("List and Struct require an inner schema", path, dtype)
        if base is pl.Duration:
            return _dt.timedelta if self.config.durations_as_timedelta else int
        if base in (pl.Enum, pl.Categorical):
            return str if self.config.treat_enum_as_str else Any
        if base is pl.Decimal and dtype is not pl.Decimal:
            # Older Polars versions allow unspecified precision.
            precision = 38 if dtype.precision is None else dtype.precision
            validate_decimal(precision, dtype.scale, path, dtype)
        if dtype is pl.Decimal:
            validate_decimal(self.config.decimal_precision, self.config.decimal_scale, path, dtype)
            # Reuse the same validator so identical struct shapes compare equal.
            if self.decimal_type is None:
                self.decimal_type = _decimal_annotation(
                    self.config.decimal_precision, self.config.decimal_scale
                )
            return self.decimal_type
        if base in _POLARS_TO_PYTHON:
            return _POLARS_TO_PYTHON[base]
        if self.strict:
            raise UnsupportedTypeError(dtype, path)
        return Any


# ------------------------- Public API -------------------------


def to_pydantic_model(
    schema: Mapping[str, Union[Type[pl.DataType], pl.DataType]],
    model_name: str = "PolarsModel",
    force_optional: bool = True,
    *,
    strict: bool = False,
) -> Type[BaseModel]:
    """
    Create a Pydantic model from a Polars schema dictionary.

    This inspects a mapping of field names to Polars dtypes and constructs a
    new `pydantic.BaseModel` subclass with matching field names and types.
    Nested `pl.Struct` and `pl.List` types are resolved recursively into
    nested Pydantic models and typed lists.

    Parameters
    ----------
    schema : mapping
        Field name to Polars dtype mapping. Dtypes may be specified as either
        Polars dtype *classes* (e.g. `pl.Int64`) or dtype *instances*
        (e.g. `pl.Int64()`).
    model_name : str, default="PolarsModel"
        The name assigned to the generated Pydantic model class.
    force_optional : bool, default=True
        If True, wraps all field types in `Optional[...]` to reflect Polars'
        nullable-by-default semantics. If False, all fields are required.
    strict : bool, default=False
        Raise UnsupportedTypeError for unmapped Polars dtypes instead of using Any.
        Invalid schema entries raise InvalidSchemaError in either mode.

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
    if not isinstance(schema, Mapping):
        raise InvalidSchemaError("Expected a mapping from column names to Polars dtypes")
    if not isinstance(model_name, str) or not model_name.strip():
        raise InvalidSchemaError("Expected a non-empty model name")
    with conversion_context("Could not create Pydantic model", None, None):
        return _ModelBuilder(model_name, force_optional, strict).build(schema)
