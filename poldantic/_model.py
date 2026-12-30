"""Preserve original column names on models generated from Polars schemas."""

from __future__ import annotations

from typing import Any, Dict, Type

from pydantic import BaseModel, ConfigDict


class _PolarsModel(BaseModel):
    # Pydantic 2.0 reserves all model_* names, even ordinary columns like model_id.
    # The builder aliases actual collisions with the model's attributes.
    model_config = ConfigDict(protected_namespaces=())

    # Pydantic versions before 2.11 lack the serialize_by_alias config option.
    def model_dump(self, **kwargs: Any) -> Dict[str, Any]:
        kwargs.setdefault("by_alias", True)
        return super().model_dump(**kwargs)

    def model_dump_json(self, **kwargs: Any) -> str:
        kwargs.setdefault("by_alias", True)
        return super().model_dump_json(**kwargs)


def column_name(model: Type[BaseModel], name: str) -> str:
    """Only generated models use column aliases for forward inference."""
    if issubclass(model, _PolarsModel):
        alias = model.model_fields[name].alias
        if alias is not None:
            return alias
    return name
