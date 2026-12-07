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
from abc import ABCMeta
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Generic, TypeVar, dataclass_transform, get_args, get_origin

from pydantic import AliasChoices, AliasPath, GetCoreSchemaHandler
from pydantic import GetJsonSchemaHandler, ValidationError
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


# The editor reads a declared DTO's annotations as its constructor's keywords.
@dataclass_transform(kw_only_default=True)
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
    __slots__ = ("_values",)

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

    def create_instance(self, **server_values: Any) -> M:
        """Build an unsaved row: the model validates client and server values once."""
        model = type(self).__ferro_model__
        server = {_validation_key(model, n): v for n, v in server_values.items()}
        try:
            return model.model_validate({**self._values, **server})
        except ValidationError as error:
            setattr(error, "_ferro_model_input", type(self))  # read by refused_by_model_input
            error.add_note(
                f"{type(self).__name__} refused this body. To answer it as the "
                "framework's validation response, call ferro.rest.fastapi.install(app) "
                "on FastAPI, or add FerroPlugin() from ferro.rest.litestar to your "
                "Litestar app."
            )
            raise

    # Hidden from the type checker, or every misspelt attribute would read as Any.
    if not TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any:
            # Called only when normal lookup fails; reads class state only, so copy
            # and pickle (which probe attributes before _values is set) are safe.
            cls = type(self)
            if name in cls.__dict__.get("__ferro_dto_columns__", ()):
                raise AttributeError(
                    f"{cls.__name__}.{name} is not validated yet. Read body[{name!r}] "
                    f"for the value sent, or body.create_instance().{name} for the "
                    "validated one.".replace("'", '"'),
                    name=name,
                    obj=self,
                )
            raise AttributeError(
                f"{cls.__name__!r} object has no attribute {name!r}", name=name, obj=self
            )

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._values!r})"


def refused_by_model_input(error: BaseException) -> type[ModelInput[Any]] | None:
    """The model input whose body the model refused, or None for any other error."""
    return getattr(error, "_ferro_model_input", None)
