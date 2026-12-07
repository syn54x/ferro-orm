"""Prototype for #1103: a FastAPI route body from a model input, one import.

Throwaway. `body(model_input)` is a dependency that documents the body from
`model_input.json_schema()` (nested definitions hoisted into components as
`<Name>-In`), hands `accept` the raw bytes, and answers a refusal, from the
key check or from the model, as FastAPI's own 422 at ("body", ...).
"""


from typing import Annotated, Any

from fastapi import Body, Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from pydantic_core import core_schema as cs


def _walk(node: Any, fix) -> Any:
    if isinstance(node, dict):
        return {key: _walk(fix(key, value), fix) for key, value in node.items()}
    if isinstance(node, list):
        return [_walk(value, fix) for value in node]
    return node


def _doc_type(name: str, schema: dict[str, Any]) -> type:
    defs = schema.pop("$defs", {})

    def literal(body: dict[str, Any], title: str | None = None):
        def js(_core: Any, handler: Any) -> dict[str, Any]:
            refs = {
                f"#/$defs/{d}": handler(cs.definition_reference_schema(f"{d}-In"))["$ref"]
                for d in defs
            }

            def fix(key: str, value: Any) -> Any:
                if key == "$ref" and value in refs:
                    return refs[value]
                if key == "mapping":
                    return {k: refs.get(v, v) for k, v in value.items()}
                return value

            out = _walk(body, fix)
            if title:
                out["title"] = title
            return out

        return js

    class _Doc:
        @classmethod
        def __get_pydantic_core_schema__(cls, _source: Any, _handler: Any) -> Any:
            keep = {"ferro_body_definition": True}  # a ref with metadata is never inlined
            return cs.definitions_schema(
                cs.union_schema(
                    [cs.any_schema()]
                    + [cs.definition_reference_schema(f"{d}-In", metadata=keep) for d in defs],
                    ref=name,
                    metadata={"pydantic_js_functions": [literal(schema)]},
                ),
                [
                    cs.any_schema(
                        ref=f"{d}-In",
                        metadata={"pydantic_js_functions": [literal(b, f"{d}-In")]},
                    )
                    for d, b in defs.items()
                ],
            )

    return _Doc


def _at_body(error: ValidationError) -> RequestValidationError:
    return RequestValidationError(
        [{**e, "loc": ("body", *e["loc"])} for e in error.errors(include_url=False)]
    )


def body(model_input: Any) -> Any:
    doc = _doc_type(model_input.name, model_input.json_schema())

    async def dependency(request: Request, _body: Annotated[doc, Body()]):
        try:
            data = model_input.accept(await request.body())
        except ValidationError as error:
            raise _at_body(error) from None
        for method in ("create_instance", "update_instance"):
            bound = getattr(data, method)

            def wrapped(*args: Any, _bound=bound, **kwargs: Any) -> Any:
                try:
                    return _bound(*args, **kwargs)
                except ValidationError as error:
                    raise _at_body(error) from None

            setattr(data, method, wrapped)
        return data

    return Depends(dependency)
