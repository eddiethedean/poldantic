"""
Pydantic ➜ Polars schema inference.

- Handles Optional, Annotated, containers (list/set/tuple), nested models, enums.
- Ambiguous unions (e.g., Union[int, str]) fall back to pl.Object (per project preference).
- pl.Utf8 is also available as pl.String on newer Polars releases.
"""

from __future__ import annotations

import datetime as _dt
import enum
import sys
import types as _types  # for the `|` style unions in 3.10+
from contextvars import ContextVar
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import (
    Any,
    Dict,
    ForwardRef,
    List,
    Literal,
    Optional,
    Tuple,
    Type,
    Union,
)
from uuid import UUID

import polars as pl
from pydantic import BaseModel, SerializeAsAny
from typing_extensions import Annotated, Self, get_args, get_origin

from ._decimal import validate_decimal
from ._model import column_name
from .exceptions import (
    InvalidSchemaError,
    RecursiveModelError,
    UnsupportedTypeError,
    conversion_context,
    field_path,
)

# Generic models can carry Pydantic's internal cycle marker instead of a model
# class. Keep ordinary conversions independent of this private import.
try:
    from pydantic._internal._forward_ref import PydanticRecursiveRef
except ImportError:
    _RECURSIVE_REFS: Tuple[type, ...] = ()
else:
    _RECURSIVE_REFS = (PydanticRecursiveRef,)

# UnionType is only available in Python 3.10+
if sys.version_info >= (3, 10):
    _UNION_TYPES = (Union, _types.UnionType)
else:
    _UNION_TYPES = (Union,)

__all__ = [
    "to_polars_schema",
    "infer_polars_schema",
    "infer_polars_dtype",
    "Settings",
    "settings",
    "get_settings",
    "set_settings",
]


# ------------------------- Settings -------------------------


if sys.version_info >= (3, 10):

    @dataclass(frozen=True, slots=True)
    class Settings:
        """
        Tunable knobs for inference behavior.

        Settings are immutable and thread-safe using contextvars.
        To change settings, create a new Settings instance and use set_settings().
        """

        use_pl_enum_for_string_enums: bool = True
        decimal_precision: int = 38
        decimal_scale: int = 18
        uuid_as_string: bool = True

        def copy(self, **changes: Any) -> Settings:
            """Create a copy of settings with specified changes."""
            return replace(self, **changes)

else:

    @dataclass(frozen=True)
    class Settings:
        """
        Tunable knobs for inference behavior.

        Settings are immutable and thread-safe using contextvars.
        To change settings, create a new Settings instance and use set_settings().
        """

        use_pl_enum_for_string_enums: bool = True
        decimal_precision: int = 38
        decimal_scale: int = 18
        uuid_as_string: bool = True

        def copy(self, **changes: Any) -> Settings:
            """Create a copy of settings with specified changes."""
            return replace(self, **changes)


# Global default settings
_DEFAULT_SETTINGS = Settings()

# Context-local settings (for thread/async safety)
_settings_context: ContextVar[Optional[Settings]] = ContextVar("poldantic_settings", default=None)


def get_settings() -> Settings:
    """Get current settings (context-aware)."""
    ctx_settings = _settings_context.get()
    return ctx_settings if ctx_settings is not None else _DEFAULT_SETTINGS


def set_settings(new_settings: Settings) -> None:
    """Set settings for current context."""
    _settings_context.set(new_settings)


# Backward compatibility: module-level settings object
# This acts as a proxy to get_settings() for attribute access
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


# ------------------------- Primitives -------------------------


_DType = Union[Type[pl.DataType], pl.DataType]

_PRIMITIVE_POLARS_TYPES: Dict[Type[Any], _DType] = {
    int: pl.Int64,
    float: pl.Float64,
    str: pl.Utf8,
    bool: pl.Boolean,
    bytes: pl.Binary,
    _dt.date: pl.Date,
    _dt.datetime: pl.Datetime,
    _dt.time: pl.Time,
    _dt.timedelta: pl.Duration,
}

# ------------------------- Helpers -------------------------


def _optional_inner(tp: Any) -> Tuple[Any, bool]:
    """If Optional[T], return (T, True); else (tp, False)."""
    origin = get_origin(tp)
    if origin in _UNION_TYPES:
        args = tuple(get_args(tp))
        if len(args) >= 2 and type(None) in args:
            non_none = [a for a in args if a is not type(None)]
            if len(non_none) == 1:
                return non_none[0], True
    return tp, False


def _enum_dtype(et: type[enum.Enum]) -> _DType:
    # Prefer pl.Enum for string-valued enums when available and enabled.
    s = get_settings()
    if not s.use_pl_enum_for_string_enums or not hasattr(pl, "Enum"):
        return pl.Utf8
    values = [e.value for e in et]
    if all(isinstance(v, str) for v in values):
        return pl.Enum(values)
    return pl.Utf8


# ------------------------- Inference -------------------------


_ModelStack = Tuple[Type[BaseModel], ...]


def _check_model(model: Type[BaseModel]) -> None:
    if not isinstance(model, type) or not issubclass(model, BaseModel) or model is BaseModel:
        raise InvalidSchemaError("Expected a Pydantic BaseModel subclass")


def _has_reference(tp: Any) -> bool:
    if isinstance(tp, ForwardRef):
        return getattr(tp, "__forward_value__", None) is None
    if isinstance(tp, str):
        return True
    origin = get_origin(tp)
    if origin is Literal:
        return False
    if origin is Annotated:
        return _has_reference(get_args(tp)[0])
    return any(_has_reference(arg) for arg in get_args(tp))


_CORE_TYPES = {
    **{tp.__name__: tp for tp in _PRIMITIVE_POLARS_TYPES},
    "decimal": Decimal,
    "uuid": UUID,
}


def _compiled_field_type(owner: Type[BaseModel], key: str, path: str, depth: int) -> Any:
    """Follow the field's exact core schema when Python retains quoted arguments."""
    definitions: Dict[str, Any] = {}

    def unwrap(node: Any) -> Any:
        while node:
            kind = node.get("type")
            if kind == "definitions":
                definitions.update((item["ref"], item) for item in node["definitions"])
                node = node["schema"]
            elif kind == "definition-ref":
                node = definitions.get(node["schema_ref"])
            elif kind in (
                "default",
                "nullable",
                "function-before",
                "function-after",
                "function-wrap",
            ):
                node = node["schema"]
            else:
                return node
        raise InvalidSchemaError("Unresolved field reference", path)

    def resolve(node: Any) -> Any:
        node = unwrap(node)
        kind = node["type"]
        if kind in ("model", "enum"):
            return node["cls"]
        if kind in ("list", "set", "tuple-variable"):
            inner = resolve(node["items_schema"])
            return List[inner]
        if kind in ("tuple", "tuple-positional"):
            items = [resolve(item) for item in node["items_schema"]]
            if items and all(item == items[0] for item in items):
                inner = items[0]
                return List[inner]
            return Any
        return _CORE_TYPES.get(kind, Any)

    model = unwrap(owner.__pydantic_core_schema__)
    fields = unwrap(model["schema"]).get("fields", {})
    if key not in fields:
        raise InvalidSchemaError("Missing compiled field", path)
    node = unwrap(fields[key]["schema"])
    for _ in range(depth):
        items = node.get("items_schema")
        if not items:
            raise InvalidSchemaError("Unresolved container element", path)
        node = unwrap(items[0] if isinstance(items, list) else items)
    return resolve(node)


def _model_fields(
    model: Type[BaseModel], path: Optional[str], stack: _ModelStack, strict: bool
) -> Dict[str, _DType]:
    # Keep only active ancestors. Sibling fields can reuse the same model.
    if model in stack:
        cycle = stack[stack.index(model) :] + (model,)
        chain = " -> ".join(cls.__name__ for cls in cycle)
        raise RecursiveModelError(f"Recursive model detected: {chain}", path, model)
    stack = stack + (model,)
    fields = {}
    for key, field in model.model_fields.items():
        name = column_name(model, key)
        column = field_path(path, name)
        annotation = field.rebuild_annotation()
        if not model.__pydantic_complete__ and _has_reference(annotation):
            raise InvalidSchemaError(
                "Unresolved annotation. Call model_rebuild() first", column, annotation
            )
        fields[name] = _infer_dtype(annotation, column, stack, strict, key)
    return fields


def _infer_dtype(
    annotation: Any,
    path: Optional[str],
    stack: _ModelStack,
    strict: bool,
    field_key: Optional[str] = None,
    depth: int = 0,
) -> _DType:
    with conversion_context("Could not infer Polars dtype", path, annotation):
        tp = annotation
        while True:
            if get_origin(tp) is Annotated:
                tp, *metadata = get_args(tp)
                if any(type(item) is SerializeAsAny for item in metadata):
                    if strict:
                        raise UnsupportedTypeError(tp, path)
                    return pl.Object
                continue
            tp, optional = _optional_inner(tp)
            if not optional:
                break
        if tp is Self and stack:
            tp = stack[-1]
        if isinstance(tp, _RECURSIVE_REFS):
            chain = " -> ".join(cls.__name__ for cls in stack)
            raise RecursiveModelError(f"Recursive generic model detected in {chain}", path, tp)
        if isinstance(tp, (str, ForwardRef)):
            if field_key is None or not stack[-1].__pydantic_complete__:
                raise InvalidSchemaError(
                    "Unresolved annotation. Call model_rebuild() first", path, tp
                )
            resolved = _compiled_field_type(stack[-1], field_key, path or field_key, depth)
            return _infer_dtype(resolved, path, stack, strict)

        if tp is Decimal:
            config = get_settings()
            validate_decimal(config.decimal_precision, config.decimal_scale, path, tp)
            return pl.Decimal(config.decimal_precision, config.decimal_scale)
        if tp is UUID:
            return pl.Utf8 if get_settings().uuid_as_string else pl.Object
        if isinstance(tp, type):
            if tp in _PRIMITIVE_POLARS_TYPES:
                return _PRIMITIVE_POLARS_TYPES[tp]
            if issubclass(tp, enum.Enum):
                return _enum_dtype(tp)
            if tp is not BaseModel and issubclass(tp, BaseModel):
                fields = _model_fields(tp, path, stack, strict)
                # Polars supports Object columns but not Object inside a container.
                if any(dtype is pl.Object for dtype in fields.values()):
                    return pl.Object
                return pl.Struct([pl.Field(name, dtype) for name, dtype in fields.items()])

        origin, args = get_origin(tp), get_args(tp)
        if origin in (list, set) or (
            origin is tuple
            and args
            and ((len(args) == 2 and args[1] is Ellipsis) or all(arg == args[0] for arg in args))
        ):
            inner = _infer_dtype(
                args[0] if args else Any, f"{path or ''}[]", stack, strict, field_key, depth + 1
            )
            return pl.Object if inner is pl.Object else pl.List(inner)

        if strict:
            raise UnsupportedTypeError(tp, path)
        return pl.Object


def infer_polars_dtype(field_type: Any, *, strict: bool = False) -> _DType:
    """Infer one dtype. Unsupported leaves promote the entire column to Object."""
    return _infer_dtype(field_type, None, (), strict)


def infer_polars_schema(model: Type[BaseModel], *, strict: bool = False) -> _DType:
    """Infer a nested Struct, or Object if any field requires an Object fallback."""
    _check_model(model)
    return infer_polars_dtype(model, strict=strict)


def to_polars_schema(model: Type[BaseModel], *, strict: bool = False) -> Dict[str, _DType]:
    """
    Infer a flat Polars schema dictionary from a Pydantic model.

    This inspects the type annotations (and nested model structure) of the
    given Pydantic model and maps each field to an appropriate Polars
    `pl.DataType`. Nested Pydantic submodels are represented as `pl.Struct`
    dtypes with their own inferred inner fields.

    Parameters
    ----------
    model : Type[pydantic.BaseModel]
        A Pydantic model class (not an instance) to inspect.
    strict : bool, default=False
        Raise UnsupportedTypeError instead of falling back to an Object column.
        Recursive models raise RecursiveModelError in either mode.

    Returns
    -------
    dict[str, pl.DataType]
        Mapping of field names to Polars dtypes suitable for use in
        `polars.DataFrame` creation or schema validation.

    Notes
    -----
    - Optional[...] annotations are unwrapped before mapping.
    - Container types (list, set, tuple) map to `pl.List(inner_dtype)` if
      homogeneous, otherwise fall back to `pl.Object()`.
    - Ambiguous unions (e.g., Union[int, str]) fall back to `pl.Object()`.
    - Object fallbacks propagate to the outermost column, leaving sibling columns typed.

    Examples
    --------
    >>> from pydantic import BaseModel
    >>> from typing import Optional, List
    >>> import polars as pl
    >>> class User(BaseModel):
    ...     id: int
    ...     name: str
    ...     tags: Optional[List[str]]
    >>> expected = {"id": pl.Int64, "name": pl.Utf8, "tags": pl.List(pl.Utf8)}
    >>> to_polars_schema(User) == expected
    True
    """
    _check_model(model)
    with conversion_context("Could not inspect Pydantic model", None, model):
        return _model_fields(model, None, (), strict)
