import sys
from decimal import Decimal
from typing import Any, Dict, Generic, List, Optional, Set, Tuple, TypeVar, Union

import polars as pl
import pytest
from pydantic import BaseModel, PydanticSchemaGenerationError, ValidationError
from typing_extensions import Self

from poldantic import (
    InvalidSchemaError,
    PoldanticError,
    RecursiveModelError,
    SchemaConversionError,
    UnsupportedTypeError,
    infer_pydantic,
    to_polars_schema,
    to_pydantic_model,
)
from poldantic.infer_polars import infer_polars_dtype, infer_polars_schema


class Detail(BaseModel):
    attributes: Dict[str, int]


class Event(BaseModel):
    id: int
    details: Optional[List[Detail]]
    payload: List[Union[int, str]]
    scores: List[int]


def test_object_fallback_is_per_column_and_preserves_real_values():
    schema = to_polars_schema(Event)
    assert schema == {
        "id": pl.Int64,
        "details": pl.Object,
        "payload": pl.Object,
        "scores": pl.List(pl.Int64),
    }
    row = Event(id=1, details=[{"attributes": {"n": 2}}], payload=[1, "two"], scores=[5])
    data = row.model_dump()
    frame = pl.DataFrame({k: [v] for k, v in data.items()}, schema=schema)
    assert frame.to_dicts() == [data]
    generated = to_pydantic_model(frame.schema)
    assert generated.model_validate(frame.to_dicts()[0]).model_dump() == data
    assert infer_polars_schema(Detail) == pl.Object
    assert infer_polars_dtype(Detail) == pl.Object


@pytest.mark.parametrize(
    "annotation",
    [List[List[Any]], Set[Union[int, str]], Tuple[Detail, ...], Tuple[Detail, Detail]],
)
def test_object_fallback_propagates_through_homogeneous_containers(annotation):
    assert infer_polars_dtype(annotation) == pl.Object


def test_strict_conversion_reports_the_unsupported_leaf():
    with pytest.raises(UnsupportedTypeError) as error:
        to_polars_schema(Event, strict=True)
    assert isinstance(error.value, SchemaConversionError)
    assert isinstance(error.value, PoldanticError)
    assert error.value.field_name == "details[].attributes"
    assert error.value.field_type == Dict[str, int]
    assert "details[].attributes" in str(error.value)
    with pytest.raises(UnsupportedTypeError):
        infer_polars_schema(Detail, strict=True)
    with pytest.raises(UnsupportedTypeError):
        infer_polars_dtype(Union[int, str], strict=True)


def test_reverse_fallback_keeps_supported_structure_and_validation():
    dtype = pl.Struct([pl.Field("id", pl.Int64), pl.Field("_data", pl.Object)])
    schema = {"rows": pl.List(dtype)}
    model = to_pydantic_model(schema)
    row = {"rows": [{"id": 1, "_data": {"nested": [1, "x"]}}]}
    assert model.model_validate(row).model_dump() == row
    with pytest.raises(ValidationError):
        model(rows=[{"id": "not a number"}])
    with pytest.raises(UnsupportedTypeError) as error:
        to_pydantic_model(schema, strict=True)
    assert error.value.field_name == "rows[]._data"
    assert error.value.field_type == pl.Object


@pytest.mark.parametrize("convert", [to_polars_schema, infer_polars_schema, infer_polars_dtype])
def test_direct_recursion_raises_a_conversion_error(convert):
    class Node(BaseModel):
        parent: Optional["Node"] = None

    with pytest.raises(RecursiveModelError, match="Node -> Node") as error:
        convert(Node)
    assert isinstance(error.value, SchemaConversionError)
    assert error.value.field_name == "parent"
    assert error.value.field_type is Node


def test_self_annotation_is_recursive():
    try:

        class Node(BaseModel):
            children: List[Self]
    except PydanticSchemaGenerationError:
        pytest.skip("This Pydantic version cannot build models with Self annotations")

    with pytest.raises(RecursiveModelError) as error:
        to_polars_schema(Node)
    assert error.value.field_name == "children[]"


def test_recursive_generic_model():
    T = TypeVar("T")

    class Node(BaseModel, Generic[T]):
        child: Optional["Node[T]"]

    with pytest.raises(RecursiveModelError) as error:
        to_polars_schema(Node[int])
    assert error.value.field_name == "child"


def test_mutual_recursion_through_lists_reports_the_entire_path():
    class Parent(BaseModel):
        children: List["Child"]

    class Child(BaseModel):
        parent: Optional[Parent]

    Parent.model_rebuild()

    class Tree(BaseModel):
        root: Parent

    with pytest.raises(RecursiveModelError, match="Parent -> Child -> Parent") as error:
        to_polars_schema(Tree, strict=True)
    assert error.value.field_name == "root.children[].parent"


def test_repeated_siblings_are_not_recursive_and_reuse_struct_models():
    class Point(BaseModel):
        x: int

    class Segment(BaseModel):
        start: Point
        end: Point
        stops: List[Point]

    schema = to_polars_schema(Segment, strict=True)
    assert isinstance(schema["start"], pl.Struct)
    assert schema["start"] == schema["end"] == schema["stops"].inner
    model = to_pydantic_model(schema, force_optional=False, strict=True)
    result = model(start={"x": 1}, end={"x": 2}, stops=[{"x": 3}])
    assert type(result.start) is type(result.end) is type(result.stops[0])


def test_repeated_decimal_structs_share_a_model():
    price = pl.Struct([pl.Field("amount", pl.Decimal)])
    model = to_pydantic_model({"min": price, "max": price}, force_optional=False)
    assert model.model_fields["min"].annotation is model.model_fields["max"].annotation


def test_unresolved_annotation_is_not_silently_lost():
    class Incomplete(BaseModel):
        value: "MissingModel"  # noqa: F821 - intentionally unresolved

    with pytest.raises(InvalidSchemaError, match="model_rebuild") as error:
        to_polars_schema(Incomplete)
    assert error.value.field_name == "value"


@pytest.mark.parametrize("model", [None, BaseModel, dict, Detail(attributes={})])
def test_invalid_model(model):
    for convert in (to_polars_schema, infer_polars_schema):
        with pytest.raises(InvalidSchemaError):
            convert(model)


@pytest.mark.parametrize(
    "schema", [None, [], {1: pl.Int64}, {"x": None}, {"x": int}, {"x": pl.List}, {"x": pl.Struct}]
)
def test_invalid_schema(schema):
    with pytest.raises(InvalidSchemaError):
        to_pydantic_model(schema)


def test_invalid_nested_schema_and_duplicate_names():
    bad = pl.Struct([("label", "Int64")])
    with pytest.raises(InvalidSchemaError) as error:
        to_pydantic_model({"items": pl.List(bad)})
    assert error.value.field_name == "items[].label"
    assert error.value.field_type == "Int64"

    duplicate = pl.Struct([pl.Field("x", pl.Int64), pl.Field("x", pl.Utf8)])
    with pytest.raises(InvalidSchemaError, match="Duplicate") as error:
        to_pydantic_model({"location": duplicate})
    assert error.value.field_name == "location.x"


def test_cyclic_polars_list_is_rejected():
    dtype = pl.List(pl.Int64)
    dtype.inner = dtype
    with pytest.raises(InvalidSchemaError, match="Recursive") as error:
        to_pydantic_model({"items": dtype})
    assert error.value.field_name == "items[]"


def test_backend_failures_preserve_nested_context_and_cause(monkeypatch):
    class Price(BaseModel):
        amount: Decimal

    class Order(BaseModel):
        items: List[Price]

    failure = ValueError("backend failed")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(pl, "Decimal", fail)
    with pytest.raises(SchemaConversionError) as error:
        to_polars_schema(Order)
    assert error.value.__cause__ is failure
    assert error.value.field_name == "items[].amount"
    assert error.value.field_type is Decimal

    monkeypatch.setattr(infer_pydantic, "create_model", fail)
    with pytest.raises(SchemaConversionError) as error:
        to_pydantic_model({"price": pl.Struct([pl.Field("value", pl.Int64)])})
    assert error.value.__cause__ is failure
    assert error.value.field_name == "price"


def test_unconstrained_model_preserves_serialized_subclass():
    from pydantic import SerializeAsAny

    class Customer(BaseModel):
        name: str

    class Envelope(BaseModel):
        payload: SerializeAsAny[BaseModel]

    row = Envelope(payload=Customer(name="Ada")).model_dump()
    schema = to_polars_schema(Envelope)
    assert schema["payload"] == pl.Object
    assert pl.DataFrame({"payload": [row["payload"]]}, schema=schema).to_dicts() == [row]
    with pytest.raises(UnsupportedTypeError) as error:
        to_polars_schema(Envelope, strict=True)
    assert error.value.field_name == "payload"
    assert error.value.field_type is BaseModel


@pytest.mark.skipif(sys.version_info < (3, 9), reason="Built-in generics require Python 3.9")
def test_rebuilt_builtin_generics_resolve_before_cycle_detection():
    class Parent(BaseModel):
        children: list["Child"]

    class Child(BaseModel):
        parent: Optional[Parent]

    Parent.model_rebuild()
    for strict in (False, True):
        with pytest.raises(RecursiveModelError) as error:
            to_polars_schema(Parent, strict=strict)
        assert error.value.field_name == "children[].parent"


@pytest.mark.skipif(sys.version_info < (3, 9), reason="Built-in generics require Python 3.9")
def test_builtin_generics_report_missing_types_and_support_rebuilding():
    class Order(BaseModel):
        items: list["LineItem"]

    for strict in (False, True):
        with pytest.raises(InvalidSchemaError, match="model_rebuild") as error:
            to_polars_schema(Order, strict=strict)
        assert error.value.field_name == "items"

    class LineItem(BaseModel):
        quantity: int

    Order.model_rebuild()
    assert to_polars_schema(Order, strict=True)["items"] == pl.List(
        pl.Struct([pl.Field("quantity", pl.Int64)])
    )


@pytest.mark.parametrize("precision,scale", [(0, 0), (39, 2), (2, -1), (10, 18)])
def test_invalid_decimal_limits_fail_in_both_directions(precision, scale):
    from contextvars import copy_context

    from poldantic import infer_polars

    class Invoice(BaseModel):
        amounts: List[Decimal]

    def check():
        for module in (infer_polars, infer_pydantic):
            module.set_settings(module.Settings(decimal_precision=precision, decimal_scale=scale))
        with pytest.raises(InvalidSchemaError) as forward:
            to_polars_schema(Invoice)
        assert forward.value.field_name == "amounts[]"
        with pytest.raises(InvalidSchemaError) as reverse:
            to_pydantic_model({"amounts": pl.List(pl.Decimal)}, strict=True)
        assert reverse.value.field_name == "amounts[]"
        assert to_pydantic_model({"value": pl.Decimal(10, 2)})(value="1.25").value == Decimal(
            "1.25"
        )

    copy_context().run(check)
    with pytest.raises(InvalidSchemaError) as explicit:
        to_pydantic_model({"amount": pl.Decimal(precision, scale)})
    assert explicit.value.field_name == "amount"


@pytest.mark.parametrize("precision,scale", [(1, 0), (1, 1), (38, 38)])
def test_decimal_schema_boundaries(precision, scale):
    model = to_pydantic_model({"amount": pl.Decimal(precision, scale)}, strict=True)
    assert model(amount="0").amount == Decimal(0)


def test_serialize_as_any_preserves_concrete_subclass_fields():
    from pydantic import SerializeAsAny

    class Person(BaseModel):
        name: str

    class Employee(Person):
        department: str

    class Envelope(BaseModel):
        person: SerializeAsAny[Person]
        team: List[SerializeAsAny[Person]]
        manager: Person

    employee = Employee(name="Ada", department="Sales")
    row = Envelope(person=employee, team=[employee], manager=employee).model_dump()
    schema = to_polars_schema(Envelope)
    assert schema["person"] == schema["team"] == pl.Object
    assert isinstance(schema["manager"], pl.Struct)
    frame = pl.DataFrame({k: [v] for k, v in row.items()}, schema=schema)
    assert frame.to_dicts()[0]["person"]["department"] == "Sales"
    assert frame.to_dicts()[0]["team"][0]["department"] == "Sales"
    with pytest.raises(UnsupportedTypeError) as error:
        to_polars_schema(Envelope, strict=True)
    assert error.value.field_name == "person"
    assert error.value.field_type is Person


@pytest.mark.skipif(sys.version_info < (3, 9), reason="Built-in generics require Python 3.9")
def test_compiled_references_follow_field_identity_not_class_name():
    class Legacy:
        class User(BaseModel):
            id: int

    class Customer(BaseModel):
        name: str

    User = Customer

    class Batch(BaseModel):
        people: list["User"]
        owner: Legacy.User
        customers: Optional[list[list["User"]]]

    row = Batch(people=[{"name": "Ada"}], owner={"id": 1}, customers=[[{"name": "Lin"}]])
    schema = to_polars_schema(Batch, strict=True)
    assert schema["people"].inner == pl.Struct([pl.Field("name", pl.Utf8)])
    assert schema["customers"].inner == schema["people"]
    assert schema["owner"] == pl.Struct([pl.Field("id", pl.Int64)])
    data = row.model_dump()
    frame = pl.DataFrame({k: [v] for k, v in data.items()}, schema=schema)
    assert frame.to_dicts() == [data]


@pytest.mark.skipif(sys.version_info < (3, 9), reason="Built-in generics require Python 3.9")
def test_quoted_primitives_and_qualified_model_references():
    class Models:
        class User(BaseModel):
            name: str

    class Values(BaseModel):
        numbers: list["int"]
        users: list["Models.User"]

    schema = to_polars_schema(Values, strict=True)
    assert schema["numbers"] == pl.List(pl.Int64)
    assert schema["users"] == pl.List(pl.Struct([pl.Field("name", pl.Utf8)]))
