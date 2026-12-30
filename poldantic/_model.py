"""Preserve original column names on models generated from Polars schemas."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Type

from pydantic import BaseModel, ConfigDict, model_serializer

_internal_names = ContextVar("poldantic_internal_names", default=False)


@contextmanager
def _dump_options(kwargs: Dict[str, Any]) -> Iterator[None]:
    # Older serializers see False for both an omitted by_alias and explicit False.
    # Preserve the explicit opt-out through nested direct dumps.
    token = _internal_names.set(kwargs.get("by_alias") is False)
    try:
        yield
    finally:
        _internal_names.reset(token)


class _PolarsModel(BaseModel):
    # Pydantic 2.0 reserves all model_* names, even ordinary columns like model_id.
    # The builder aliases actual collisions with the model's attributes.
    model_config = ConfigDict(protected_namespaces=())

    if "serialize_by_alias" in ConfigDict.__annotations__:
        model_config["serialize_by_alias"] = True  # type: ignore[typeddict-unknown-key]
    else:
        # Before 2.11, a wrap serializer also covers TypeAdapter and parent models,
        # which don't call model_dump on the generated row.
        @model_serializer(mode="wrap")
        def _serialize_columns(self, handler: Any, info: Any):
            data = handler(self)
            if info.by_alias or _internal_names.get():
                return data
            return {column_name(type(self), key): value for key, value in data.items()}

        def model_dump(self, **kwargs: Any) -> Dict[str, Any]:
            with _dump_options(kwargs):
                return super().model_dump(**kwargs)

        def model_dump_json(self, **kwargs: Any) -> str:
            with _dump_options(kwargs):
                return super().model_dump_json(**kwargs)


def column_name(model: Type[BaseModel], name: str) -> str:
    """Only generated models use column aliases for forward inference."""
    if issubclass(model, _PolarsModel):
        alias = model.model_fields[name].alias
        if alias is not None:
            return alias
    return name
