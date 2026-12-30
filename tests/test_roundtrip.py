import json
from contextvars import copy_context
from datetime import datetime
from decimal import Decimal, localcontext
from typing import List, Optional

import polars as pl
import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from poldantic import infer_polars, infer_pydantic, to_polars_schema, to_pydantic_model


@pytest.mark.parametrize(
    ("dtype", "expected"),
    [
        (pl.Decimal, Decimal),
        (pl.Decimal(10, 2), Decimal),
        (pl.Datetime("ns"), datetime),
        (pl.Datetime("us", "UTC"), datetime),
        (pl.Categorical, str),
        (pl.Categorical(), str),
        (pl.Enum, str),
        (pl.Enum(["red", "blue"]), str),
    ],
)
def test_reverse_inference_validates_parameterized_types(dtype, expected):
    model = to_pydantic_model({"value": dtype}, force_optional=False)
    assert model.model_fields["value"].annotation is expected
    with pytest.raises(ValidationError):
        model(value={"bad": "value"})


def test_parameterized_types_inside_list_of_structs():
    entry = pl.Struct(
        [pl.Field("amount", pl.Decimal(10, 2)), pl.Field("color", pl.Enum(["red", "blue"]))]
    )
    model = to_pydantic_model({"items": pl.List(entry)})
    row = model(items=[{"amount": "1.23", "color": "red"}])
    assert row.items[0].amount == Decimal("1.23")
    with pytest.raises(ValidationError):
        model(items=[{"color": ["red"]}])


def test_enum_setting_applies_to_new_models_only():
    def make_model():
        infer_pydantic.settings.treat_enum_as_str = False
        return to_pydantic_model({"color": pl.Enum(["red"]), "category": pl.Categorical})

    model = copy_context().run(make_model)
    assert model(color=1, category=2).model_dump() == {"color": 1, "category": 2}
    with pytest.raises(ValidationError):
        to_pydantic_model({"color": pl.Enum(["red"])})(color=1)


def test_decimal_settings_are_read_in_the_calling_context():
    class Price(BaseModel):
        amount: Decimal
        discounts: List[Optional[Decimal]]

    def custom_schema():
        infer_polars.set_settings(infer_polars.Settings(decimal_precision=10, decimal_scale=2))
        assert to_polars_schema(Price) == {
            "amount": pl.Decimal(10, 2),
            "discounts": pl.List(pl.Decimal(10, 2)),
        }
        infer_polars.settings.decimal_scale = 4
        return to_polars_schema(Price)

    assert copy_context().run(custom_schema)["amount"] == pl.Decimal(10, 4)
    assert to_polars_schema(Price)["amount"] == pl.Decimal(38, 18)


def test_bare_decimal_uses_reverse_defaults_at_model_creation():
    def make_model():
        infer_pydantic.set_settings(infer_pydantic.Settings(decimal_precision=5, decimal_scale=2))
        return to_pydantic_model({"amount": pl.Decimal, "explicit": pl.Decimal(10, 4)})

    model = copy_context().run(make_model)
    assert model(amount="123.45", explicit="1.2345").explicit == Decimal("1.2345")
    for value in ("1234.56", "1.234"):
        with pytest.raises(ValidationError):
            model(amount=value)
    assert to_pydantic_model({"amount": pl.Decimal})(amount="1.234").amount == Decimal("1.234")


@pytest.mark.parametrize("optional", [True, False])
def test_dataframe_roundtrip_preserves_column_names(optional):
    frame = pl.DataFrame(
        {
            "_id": [7],
            "column_0": [8],
            "model_dump": ["hello"],
            "model_config": [42],
            "model_id": [99],
            "__base__": ["base"],
            "details": [{"_tag": "blue", "qty": 2}],
            "entries": [[{"_key": "x", "schema": 3}]],
        }
    )
    row = frame.to_dicts()[0]
    model = to_pydantic_model(frame.schema, force_optional=optional)
    instance = model.model_validate(row)
    assert instance.model_id == 99
    assert instance.model_dump() == row
    assert json.loads(instance.model_dump_json()) == row
    assert instance.model_dump(by_alias=False)["column_0"] == 8
    assert list(to_polars_schema(model)) == frame.columns
    restored = pl.DataFrame([instance.model_dump()], schema=to_polars_schema(model))
    assert restored.to_dicts() == [row]
    with pytest.raises(ValidationError):
        model.model_validate({**row, "_id": "invalid"})
    if optional:
        assert model().model_dump() == dict.fromkeys(row)
    else:
        with pytest.raises(ValidationError):
            model.model_validate({k: v for k, v in row.items() if k != "_id"})


def test_reserved_columns_survive_batch_and_enclosing_model_serialization():
    Row = to_pydantic_model({"schema": pl.Int64, "details": pl.Struct([pl.Field("_id", pl.Int64)])})
    values = {"schema": 123, "details": {"_id": 7}}
    row = Row(**values)
    adapter = TypeAdapter(List[Row])
    assert adapter.dump_python([row]) == [values]
    payload = adapter.dump_json([row])
    assert json.loads(payload) == [values]
    assert adapter.validate_json(payload)[0].model_dump() == values

    class Envelope(BaseModel):
        item: Row

    envelope = Envelope(item=row)
    assert envelope.model_dump() == {"item": values}
    assert Envelope.model_validate_json(envelope.model_dump_json()).item.model_dump() == values
    internal = {"column_0": 123, "details": {"column_0": 7}}
    assert row.model_dump(by_alias=False) == internal
    assert json.loads(row.model_dump_json(by_alias=False)) == internal
    assert row.model_dump(exclude_none=True) == values


@pytest.mark.parametrize("precision", [28, 40])
def test_bare_decimal_checks_exact_value_independently_of_context(precision):
    model = to_pydantic_model({"amount": pl.Decimal})
    maximum = "9" * 20 + "." + "9" * 18
    with localcontext() as context:
        context.prec = precision
        for value in (maximum, maximum + "00", "1e-18", "0e-100", "-1.23000000000000000000"):
            assert model(amount=value).amount == Decimal(value)
        for value in (maximum + "1", "12345678901234567890.1234567890123456789", "1e20", "1e-19"):
            with pytest.raises(ValidationError):
                model(amount=value)


def test_nullable_list_elements_retain_validation():
    schema = {"values": pl.List(pl.Decimal(10, 2))}
    row = {"values": [Decimal("1.23"), None]}
    # Polars 0.20.0 cannot construct decimal lists, but accepts their schema.
    if hasattr(pl, "Schema"):
        frame = pl.DataFrame([row], schema=schema)
        schema = frame.schema
        row = frame.to_dicts()[0]
    optional = to_pydantic_model(schema)
    assert optional.model_validate(row).model_dump() == row
    with pytest.raises(ValidationError):
        optional(values=[None, "invalid"])
    required = to_pydantic_model(schema, force_optional=False)
    with pytest.raises(ValidationError):
        required.model_validate(row)
    assert required(values=["1.23"]).values == [Decimal("1.23")]


def test_nullable_list_elements_work_recursively():
    frame = pl.DataFrame({"values": [[[1, None], None]]})
    row = frame.to_dicts()[0]
    assert to_pydantic_model(frame.schema).model_validate(row).model_dump() == row
    with pytest.raises(ValidationError):
        to_pydantic_model(frame.schema, force_optional=False).model_validate(row)
