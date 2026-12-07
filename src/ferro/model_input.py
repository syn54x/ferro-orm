"""PROTOTYPE (throwaway, Epic #1074): a write DTO as a plain class with a core schema.

Question: can a write DTO be a plain class (not a `pydantic.BaseModel`) that
defines `__get_pydantic_core_schema__` and `__get_pydantic_json_schema__`, so
`async def create(body: ArticleCreate)` works in a FastAPI route and a
Litestar handler, with the model validating the values exactly once?

The core schema checks keys only (an unlisted key is `extra_forbidden`) and
wraps the raw mapping; `create_instance` runs the model's `model_validate`
once. Throwaway: one validation key per field, no server-value clash check,
no update half, no `-In` component naming.
"""

from __future__ import annotations

import inspect
import logging
from abc import ABCMeta
from collections.abc import Iterator, Mapping
from typing import Any, ClassVar, Generic, NoReturn, TypeVar, get_args, get_origin

from pydantic import AliasChoices, AliasPath, GetCoreSchemaHandler, ValidationError
from pydantic import GetJsonSchemaHandler
from pydantic_core import SchemaValidator, core_schema

M = TypeVar("M")


def _validation_key(model: Any, name: str) -> str:
    """The key the model's validator takes for field `name` (first choice only)."""
    field = model.model_fields[name]
    alias = field.validation_alias if field.validation_alias is not None else field.alias
    if alias is None or not model.model_config.get("validate_by_alias", True):
        return name
    if isinstance(alias, AliasChoices):
        alias = alias.choices[0]
    if isinstance(alias, AliasPath):
        return str(alias.path[0])
    return alias


def refuse_without_ferro_plugin(target_type: Any) -> NoReturn:
    """Refuse a body Litestar decodes with no FerroPlugin on its app."""
    message = (
        f"{target_type.__name__} is a Ferro model input, and this Litestar app has no "
        "FerroPlugin to decode it. Fix it: Litestar(..., plugins=[FerroPlugin()]), "
        "with FerroPlugin imported from ferro.rest.litestar."
    )
    # Litestar answers a bare 500 and logs it only in debug mode.
    logging.getLogger("ferro.rest").error(message)
    raise RuntimeError(message)  # not a ValueError: msgspec would make that a 400


def _mark(error: ValidationError, cls: type) -> None:
    """Stub of #1101: mark the model's refusal and note its fix."""
    setattr(error, "_ferro_model_input", cls)
    error.add_note(
        f"{cls.__name__} refused this body. To answer it as the framework's validation "
        "response, call ferro.rest.fastapi.install(app) on FastAPI, or add FerroPlugin() "
        "from ferro.rest.litestar to your Litestar app."
    )


def refused_by_model_input(error: BaseException) -> Any:
    """Stub of #1101: the DTO class whose body the model refused, else None."""
    return getattr(error, "_ferro_model_input", None)


class _ModelInputMeta(ABCMeta):
    @property
    def dto_columns(cls) -> tuple[str, ...]:
        """The columns a client may send, in declaration order."""
        return cls.__dict__["__ferro_dto_columns__"]


# A Mapping, because FastAPI reads a parameter as the JSON body only when its
# class is a BaseModel, Mapping, sequence or dataclass; any other class is a
# query parameter, whatever core schema it defines.
class ModelInput(Mapping[str, Any], Generic[M], metaclass=_ModelInputMeta):
    """A checked write body: the client's keys, not yet validated by the model.

    Declare one per DTO: `class ArticleCreate(ModelInput[Article]): title: str`.
    An instance is the accepted body, built by a framework from a request or by
    hand with `ArticleCreate(title="Hi")`; both run the same key check.
    """

    __ferro_model__: ClassVar[Any]
    __ferro_dto_columns__: ClassVar[tuple[str, ...]]
    __ferro_keys__: ClassVar[SchemaValidator]

    _values: dict[str, Any]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        model = next(
            get_args(base)[0]
            for base in getattr(cls, "__orig_bases__", ())
            if get_origin(base) is ModelInput
        )
        columns = tuple(inspect.get_annotations(cls))
        cls.__ferro_model__ = model
        cls.__ferro_dto_columns__ = columns
        cls.__ferro_keys__ = SchemaValidator(
            cls._keys_schema(), core_schema.CoreConfig(title=cls.__name__)
        )

    @classmethod
    def _keys_schema(cls) -> core_schema.CoreSchema:
        return core_schema.typed_dict_schema(
            {
                _validation_key(cls.__ferro_model__, column): core_schema.typed_dict_field(
                    core_schema.any_schema(), required=False
                )
                for column in cls.__ferro_dto_columns__
            },
            extra_behavior="forbid",
        )

    @classmethod
    def _bind(cls, values: dict[str, Any]) -> ModelInput[M]:
        body = cls.__new__(cls)
        body._values = values
        return body

    def __init__(self, **values: Any) -> None:
        self._values = type(self).__ferro_keys__.validate_python(values)

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls._bind,
            cls._keys_schema(),
            ref=f"{cls.__module__}.{cls.__qualname__}:{id(cls)}",
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> dict[str, Any]:
        model = cls.__ferro_model__
        whole = handler.resolve_ref_schema(handler(model.__pydantic_core_schema__))
        listed = {_validation_key(model, c) for c in cls.__ferro_dto_columns__}
        properties = {k: v for k, v in whole["properties"].items() if k in listed}
        return {
            "title": cls.__name__,
            "type": "object",
            "properties": properties,
            "required": [k for k in whole.get("required", ()) if k in listed],
            "additionalProperties": False,
        }

    # Litestar 2 reads a body type's `_decoder` before the app's type decoders
    # (litestar/_signature/model.py `_deserializer`); FerroPlugin's decoder is set
    # in its place on each class an app with the plugin serves.
    @staticmethod
    def _decoder(target_type: Any, value: Any) -> Any:
        refuse_without_ferro_plugin(target_type)

    def create_instance(self, **server_values: Any) -> M:
        """Build an unsaved row: the model validates client and server values once."""
        model = type(self).__ferro_model__
        server = {_validation_key(model, n): v for n, v in server_values.items()}
        try:
            return model.model_validate({**self._values, **server})
        except ValidationError as error:
            _mark(error, type(self))
            raise

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._values!r})"
