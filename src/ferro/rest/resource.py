"""How one model is served over HTTP, with no web framework in it."""

from collections.abc import Callable, Collection, Mapping, Sequence
import difflib
from typing import Any, Generic, NamedTuple, TypeVar

from pydantic import TypeAdapter

from ferro._core import connection_backend, refuse_deferred_write_root
from ferro.base import ManyToManyRelation, ReverseRelation
from ferro.columns import secret_class_from_annotation
from ferro.dto import Read, _listed_names, add_column_fix
from ferro.exceptions import FerroError, ForeignKeyViolationError, ModelDoesNotExist
from ferro.model_input import _ModelBody, _ModelBodyMeta
from ferro.models import _field_eq, transaction
from ferro.query.builder import Query
from ferro.query.nodes import Predicate, _row_name, _snake
from ferro.reader import ModelReader
from ferro.relations import _key_columns_to, _resolve_target, reverse_line
from ferro.rest._page import Page, decode_page_cursor, encode_page_cursor
from ferro.rest._problems import (
    Problem,
    _key_target,
    dangling_key,
    invalid_value,
    not_found,
    problem_for,
)
from ferro.session import current_session
from ferro.state import resolve_operation_scope

R = TypeVar("R", bound=ModelReader[Any])

MAX_LIMIT = 100
"""The most rows one page answers."""

LIST_PARAMETERS = ("sort", "limit", "after")
"""The keywords of `Resource.page` besides `filters`, which its unknown-filter refusal names."""

INVALID_SORT = "https://ferro-orm.x54.sh/reference/problems/invalid-sort/"
"""The type of the problem a `sort=` the list does not sort by answers."""

UNKNOWN_QUERY_PARAMETER = (
    "https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/"
)
"""The type of the problem a query parameter the list does not read answers."""


CONTEXT_ARGUMENT = "ferro_context"
"""The handler argument a router hands the context in, and its Litestar dependency key."""

CHILD_CONTEXT_ARGUMENT = "ferro_child_context"
"""The handler argument a sub-route hands the child router's context in, and its Litestar dependency key."""

ROUTES = ("page", "get", "create", "update", "delete")
"""The names of the routes a resource can serve, as `routes=` lists them."""


def _joined(names: Sequence[str]) -> str:
    """The names as a sentence lists them: `likes, published_at and id`."""
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} and {names[-1]}"


def context_refusal(router: str, resource: "Resource[Any]", recipe: str) -> str:
    """The refusal of a router over a resource that reads request values, built without `context=`.

    `recipe` is the framework's one-line context function, `{keys}` standing
    for the dict it returns.
    """
    keys = sorted(resource.context_keys)
    returned = "{" + ", ".join(f'"{key}": ...' for key in keys) + "}"
    return (
        f"{router} cannot serve the {resource.model.__name__} resource without "
        f"context=: it reads {_joined([repr(key) for key in keys])} from the "
        f"request context. Fix it: pass context=, "
        f"{recipe.format(keys=returned)}."
    )


class ListParameter(NamedTuple):
    """One query parameter a list handler reads."""

    name: str
    """The query parameter, as a client sends it."""
    annotation: Any
    """The type the framework parses its value as."""
    default: Any
    """Its value when the request does not send it."""
    bounds: dict[str, int]
    """The framework's `ge` and `le` for it, or none."""


def list_parameters(resource: "Resource[Any]") -> dict[str, ListParameter]:
    """Each argument of a resource's list handler, mapped to the query parameter it reads.

    The one source of a list's query names, from which both frameworks bind
    their list handlers: `filter[<column>]` for each column `filters=`
    lists, in its order and typed as the model types the column, then a
    bare `sort`, `page[limit]` (1 to 100, default 50) and `page[after]`.
    Each argument is named `ferro_...`, so it shares no name with an
    argument of the app's own dependencies, since Litestar hands two
    arguments of one name one value.
    """
    fields = resource.model.model_fields
    return {
        **{
            f"ferro_filter_{column}": ListParameter(
                f"filter[{column}]", fields[column].annotation | None, None, {}
            )
            for column in resource.filter_columns
        },
        "ferro_sort": ListParameter("sort", str | None, None, {}),
        "ferro_page_limit": ListParameter(
            "page[limit]", int, 50, {"ge": 1, "le": MAX_LIMIT}
        ),
        "ferro_page_after": ListParameter("page[after]", str | None, None, {}),
    }


def unknown_query_parameter(name: str, reads: Sequence[str], fix: str) -> Problem:
    """The unknown-query-parameter problem for `name`, naming the parameters `reads` and the fix."""
    return Problem(
        UNKNOWN_QUERY_PARAMETER,
        "Unknown query parameter",
        422,
        f"The query parameter {name} is not one this list reads; it reads "
        f"{_joined(reads)}.{fix}",
    )


def page_options(
    resource: "Resource[Any]", query: Mapping[str, str], values: Mapping[str, Any]
) -> dict[str, Any]:
    """The keywords a list handler hands `page`, from the values the framework parsed.

    `query` is the request's query parameters, and `values` the handler's
    arguments, as `list_parameters` names them. A list claims
    every bracketed name and, as bare names, its filter columns, `limit`
    and `after`, refusing one it does not read; every other bare name is
    the app's and is never looked at. A handler calls it before any
    statement is sent, inside its session, so the unknown-query-parameter
    problem it raises is answered as `page`'s would be.
    """
    reads = [parameter.name for parameter in list_parameters(resource).values()]
    # A filter column named `sort` is `filter[sort]`: bare `sort` is the sort.
    habits = {
        **{column: f"filter[{column}]" for column in resource.filter_columns},
        "limit": "page[limit]",
        "after": "page[after]",
    }
    habits.pop("sort", None)
    for name in dict.fromkeys(query):
        if "[" in name and name not in reads:
            raise unknown_query_parameter(
                name,
                reads,
                f" A list claims every query parameter whose name holds a "
                f"bracket: if the app reads {name} itself, rename it without "
                f"brackets.",
            )
        if name in habits:
            raise unknown_query_parameter(
                name,
                reads,
                f" Send it as {habits[name]}; if the app reads {name} itself, "
                f"rename it, since a list claims its filter columns, limit and "
                f"after as bare names.",
            )
    return {
        "sort": values["ferro_sort"],
        "filters": {
            column: values[f"ferro_filter_{column}"]
            for column in resource.filter_columns
        },
        "limit": values["ferro_page_limit"],
        "after": values["ferro_page_after"],
    }


def _many_to_many(model: type[Any]) -> dict[str, Any]:
    """Each many-to-many relation of a model, mapped to its target model.

    A relation the model declares with `ManyToMany` counts, and so does a
    `Reverse` over one the other model declares. A target not yet defined is
    `None`.
    """
    found: dict[str, Any] = {}
    for name, relation in getattr(model, "__ferro_relations__", {}).items():
        if isinstance(relation, ManyToManyRelation):
            found[name] = _resolve_target(relation.to, final=False)
        elif isinstance(relation, ReverseRelation):
            other = _resolve_target(relation.to, final=False)
            declared = getattr(other, "__ferro_relations__", {})
            if isinstance(declared.get(relation.attribute), ManyToManyRelation):
                found[name] = other
    return found


def _many_to_many_listed(model: type[Any]) -> str:
    """A model's many-to-many relations and their targets, as a refusal lists them."""
    relations = _many_to_many(model)
    if not relations:
        return f"{model.__name__} declares none"
    listed = [
        f"{name} (to {getattr(target, '__name__', target)})"
        for name, target in relations.items()
    ]
    return f"{model.__name__}'s many-to-many relations are {_joined(listed)}"


def members_descriptor(
    where: str, model: type[Any], owner: type[Any], relation: str
) -> Any:
    """The descriptor of `owner`'s many-to-many relation whose target is `model`.

    Args:
        where: The call the refusal names, as `"page(member_of=...)"`.
        model: The model whose rows are the members.
        owner: The model that holds the relation.
        relation: The relation's name on `owner`.

    Returns:
        The relation's descriptor, holding its join table and columns.

    Raises:
        TypeError: `relation` is not a many-to-many relation of `owner`, or
            its target is not `model`, naming `owner`'s many-to-many
            relations and their targets.
    """
    owner_name = getattr(owner, "__name__", repr(owner))
    target = _many_to_many(owner).get(relation, False)
    if target is False:
        raise TypeError(
            f"{where}: {owner_name}.{relation} is not a many-to-many relation, "
            f"and {_many_to_many_listed(owner)}. Fix it: name a many-to-many "
            f"relation of {owner_name} that relates {model.__name__}."
        )
    if target is not model:
        related = getattr(target, "__name__", target)
        raise TypeError(
            f"{where}: {owner_name}.{relation} relates {related}, and the rows "
            f"paged are {model.__name__}; {_many_to_many_listed(owner)}. Fix it: "
            f"name a many-to-many relation that relates {model.__name__}, or "
            f"page {related} rows with it."
        )
    return getattr(owner, relation)


def member_parameter(child: "Resource[Any]") -> str:
    """The path parameter naming one member of a many-to-many relation, as `player_id`.

    It is the member model's name in snake case and its primary-key field,
    so it reads apart from the owner's own key parameter.
    """
    return f"{_snake(child.model.__name__)}_{child.model.__ferro_pk__}"


def sub_route_column(
    router: type, parent: "Resource[Any]", name: str, child: Any, *, using: str | None
) -> str | None:
    """The key column a `children=` entry fixes, refusing an entry the parent router cannot serve.

    Args:
        router: The router class, `FastAPIRouter` or `LitestarRouter`.
        parent: The parent router's resource.
        name: The entry's name, a reverse or many-to-many relation of the
            parent's model.
        child: The entry's value, a router of the same class.
        using: The parent router's `using=`. When both routers name a
            connection, the child router's `using=` must equal it, since one
            sub-route request runs in one session; a router with no `using=`
            names none, and the sub-route runs on the other's.

    Returns:
        The column of the child's model that points back at the parent, or
            `None` for a many-to-many relation, whose membership is served.

    Raises:
        TypeError: `child` is not a `router`; both routers name a
            connection with using= and the two differ; `name` is not a reverse or
            many-to-many relation of the parent's model, naming its reverse
            and many-to-many relations and the declaration to add; the child
            router serves another model than the relation's; the child's
            resource fills the key column through `scope=` or
            `server_values=`; the child's `within=` names another resource
            than `parent` for the key column; the child serves `create` with
            a write DTO that lists the key column, naming `within=` too when
            the parent hides rows and the child has no parent rule for the
            key; the parent hides rows with `scope=`, `where=`, `within=` or
            its model's row security, the child has no parent rule for the
            key, and its update DTO, or a write DTO it does not serve
            `create` from, lists the key column, so a client could set it to
            a parent the parent resource hides; or,
            for a many-to-many relation whose membership writes are served,
            the parent's primary key has the name of the member's path
            parameter. Each names its fix.
    """
    cls, model = router.__name__, parent.model
    where = f"{cls}(children={{{name!r}: ...}})"
    many = _many_to_many(model)
    reverse = {
        field: relation
        for field, relation in getattr(model, "__ferro_relations__", {}).items()
        if isinstance(relation, ReverseRelation) and field not in many
    }
    relation = reverse.get(name)
    target = (
        many.get(name)
        if relation is None
        else _resolve_target(relation.to, final=False)
    )
    if not isinstance(child, router):
        related = "the related model" if target is None else target.__name__
        raise TypeError(
            f"{where} maps {name} to a {type(child).__name__}, which is not a "
            f"{cls}: a sub-route carries the related model's router, its checks "
            f"and its context. Fix it: pass the {cls} that serves {related}."
        )
    served = child.resource.model
    if None not in (using, child.using) and child.using != using:
        raise TypeError(
            f"{where}: this router names the connection {using!r} and the {name} "
            f"router names {child.using!r}, and a sub-route runs in one session, "
            f"on one connection. Fix it: give both routers the same using=, leave "
            f"using= unset on one of them, or leave {name!r} out of children=."
        )
    if name in many:
        related = getattr(target, "__name__", target)
        if target is not served:
            raise TypeError(
                f"{where}: {model.__name__}.{name} relates {related}, and the "
                f"router given serves {served.__name__}. Fix it: pass the {cls} "
                f"that serves {related}."
            )
        key, member = model.__ferro_pk__, member_parameter(child.resource)
        if "update" in parent.routes and key == member:
            raise TypeError(
                f"{where}: {model.__name__}'s primary key {key} has the name of "
                f"the path parameter that names one of its {name}, so "
                f"/{{{key}}}/{name}/{{{member}}} would read one parameter twice. "
                f"Fix it: rename {model.__name__}.{key}, or leave {name!r} out of "
                f"children=."
            )
        return None
    if relation is None:
        found = [
            *(
                [f"its reverse relations are {_joined(list(reverse))}"]
                if reverse
                else []
            ),
            *([_many_to_many_listed(model)] if many else []),
        ]
        listed = ", and ".join(found) or "it declares none"
        columns = _key_columns_to(served, model)
        line = reverse_line(
            name, served.__name__, columns[0] if columns else "<that column>", None
        )
        declare = (
            f"declare {line} on {model.__name__}"
            if columns
            else f"give {served.__name__} a foreign-key column to "
            f"{model.__name__}, then declare {line} on {model.__name__}"
        )
        raise TypeError(
            f"{where}: {model.__name__} has no reverse or many-to-many relation "
            f"named {name}, and {listed}. Fix it: "
            f"{'name one of them, or ' if found else ''}{declare}."
        )
    related = getattr(target, "__name__", str(relation.to))
    if target is not served:
        raise TypeError(
            f"{where}: {model.__name__}.{name} reads {related} rows, and the "
            f"router given serves {served.__name__}. Fix it: pass the {cls} "
            f"that serves {related}."
        )
    column = relation.attribute
    child.resource._refuse_server_filled_twice(
        column,
        f"the {name} sub-route fills it from the path key {model.__ferro_pk__!r}",
        f"{name!r} out of children=",
    )
    declare = (
        f"within={{{column!r}: <the {model.__name__} resource this router "
        f"serves>}} on Resource({served.__name__})"
    )
    named = child.resource.within.get(column, parent)
    if named is not parent:
        # One parent resource per key: the sub-route reads the parent through
        # this router's resource, so the child's own routes must too.
        raise TypeError(
            f"{where}: Resource({served.__name__}) declares "
            f"within={{{column!r}: Resource({model.__name__})}} with another "
            f"{model.__name__} resource than this router serves, so its own "
            f"routes would check {column} under other rules than the {name} "
            f"sub-route reads each {model.__name__} through. "
            f"Fix it: declare {declare}."
        )
    hides = [
        option
        for option, given in (
            ("scope=", parent.scope),
            ("where=", parent.where is not None),
            ("within=", parent.within),
            # Postgres row security hides rows no scope declares.
            ("row security", model.__ferro_rls__ is not None),
        )
        if given
    ]
    unchecked = bool(hides) and column not in child.resource.within
    create, update = child.resource.create_dto, child.resource.update_dto
    if "create" in child.resource.routes and create is not None:
        # The path's key is one more server-filled column of the child's create.
        Resource._refuse_server_filled(
            create,
            {column: model.__ferro_pk__},
            from_path=name,
            declare=declare if unchecked else None,
        )
    for dto in (create, update) if unchecked else ():
        if dto is not None and column in dto.dto_columns:
            raise TypeError(
                f"{where}: {dto.__name__} lists {column}, so a client could set "
                f"it to a {model.__name__} the parent resource hides with its "
                f"{_joined(hides)}, and Resource({served.__name__}) declares no "
                f"parent rule for {column}. Fix it: declare {declare}, or leave "
                f"{column} out of {dto.__name__}."
            )
    return column


def _listed_columns(model: type[Any], option: str, columns: Any) -> tuple[str, ...]:
    """The model columns an option's lambda lists, refusing anything else with the fix."""
    if columns is None:
        return ()
    if not callable(columns):
        row = _snake(model.__name__)
        raise TypeError(
            f"Resource({model.__name__}, {option}={columns!r}) needs a lambda that "
            f"lists columns: pass one, as {option}=lambda {row}: ({row}.id,)"
        )
    row = _row_name(columns, model)
    where = f"Resource({model.__name__}, {option}=...)"
    names = _listed_names(where, Read(columns), row)
    for name in names:
        if name in model.model_fields:
            continue
        relation = getattr(model, "__ferro_relations__", {}).get(name)
        foreign_key = getattr(relation, "fk_column", None)
        close = difflib.get_close_matches(name, list(model.model_fields), n=1)
        if foreign_key:
            fix = f"list its foreign-key column {row}.{foreign_key} instead"
        elif close:
            fix = f"list {row}.{close[0]} if you meant it, or drop {row}.{name}"
        else:
            fix = f"drop {row}.{name}"
        raise TypeError(
            f"{where} lists {row}.{name}, which is not a column of "
            f"{model.__name__}: {fix} from {option}=."
        )
    return tuple(names)


def _sort_columns(model: type[Any], read: type[Any], sorts: Any) -> tuple[str, ...]:
    """The columns `sorts=` lists, refusing one the read DTO does not list, naming the line to add."""
    row = _row_name(sorts, model)
    names = _listed_columns(model, "sorts", sorts)
    for name in names:
        if name not in read.dto_columns:
            raise TypeError(
                f"Resource({model.__name__}, sorts=...) lists {row}.{name}, which "
                f"{read.__name__} does not list, and a page cursor reads its "
                f"position from the columns {read.__name__} fetches. Fix it: "
                f"{add_column_fix(read, name)}, or drop {row}.{name} from sorts=."
            )
    return names


def _filter_columns(model: type[Any], filters: Any) -> tuple[str, ...]:
    """The columns `filters=` lists, refusing a secret one."""
    row = _row_name(filters, model)
    where = f"Resource({model.__name__}, filters=...)"
    names = _listed_columns(model, "filters", filters)
    for name in names:
        if secret_class_from_annotation(model.model_fields[name].annotation):
            raise TypeError(
                f"{where} lists {row}.{name}, a secret column, whose value a "
                f"client could find one request at a time by filtering on it: "
                f"drop {row}.{name} from filters=."
            )
    return names


def _scope_columns(model: type[Any], scope: Mapping[str, str] | None) -> dict[str, str]:
    """The scope's column-to-key mapping, refusing a column the model does not have."""
    scope = dict(scope or {})
    for column, key in scope.items():
        if column not in model.model_fields:
            raise TypeError(
                f"Resource({model.__name__}, scope={{{column!r}: {key!r}}}) names "
                f"{column}, which is not a column of {model.__name__}. Map one of "
                f"its columns to the context key instead: "
                f"{_joined(list(model.model_fields))}."
            )
    return scope


def _server_value_columns(
    model: type[Any], server_values: Mapping[str, str] | None, scope: Mapping[str, str]
) -> dict[str, str]:
    """The server values' column-to-key mapping, refusing a column the model lacks or the scope fills."""
    server_values = dict(server_values or {})
    for column, key in server_values.items():
        where = f"Resource({model.__name__}, server_values={{{column!r}: {key!r}}})"
        if column not in model.model_fields:
            raise TypeError(
                f"{where} names {column}, which is not a column of "
                f"{model.__name__}. Map one of its columns to the context key "
                f"instead: {_joined(list(model.model_fields))}."
            )
        if column in scope:
            raise TypeError(
                f"{where} names {column}, which scope= already fills on every "
                f"row the resource creates. Fix it: leave {column} out of "
                f"server_values=."
            )
    return server_values


_INPUTS = {
    "create": ("write", "ModelInput", "a write DTO, which builds a new row"),
    "update": ("update", "ModelUpdate", "an update DTO, which changes a saved row"),
}
"""Per option: the model input kind it takes, the class to declare one on, and what one of the other kind is."""


def _is_input(dto: Any, model: type[Any], kind: str) -> bool:
    """Whether a value is a model input class of the model and kind, declared or made."""
    return (
        isinstance(dto, _ModelBodyMeta)
        and "__ferro_dto__" in dto.__dict__
        and dto.dto_kind == kind
        and dto.dto_model is model
    )


def _refuse_input(model: type[Any], option: str, dto: Any) -> None:
    """Refuse a `create=` or `update=` that is not a model input of the model and kind, naming the fix."""
    kind, form, _ = _INPUTS[option]
    if dto is None or _is_input(dto, model, kind):
        return
    name = getattr(dto, "__name__", repr(dto))
    article = "an" if kind == "update" else "a"
    if isinstance(dto, _ModelBodyMeta) and "__ferro_dto__" in dto.__dict__:
        other = next(o for o, (k, _, _) in _INPUTS.items() if k == dto.dto_kind)
        what = (
            f"{name} is {_INPUTS[other][2]}"
            if dto.dto_kind != kind
            else f"{name} is {article} {kind} DTO of {dto.dto_model.__name__}"
        )
    elif _is_read_dto(dto):
        what = f"{name} is a read DTO, which answers rows"
    else:
        what = f"{name} is not a model input"
    names = [
        dto_name
        for dto_name, declared in model.dtos().items()
        if _is_input(declared, model, kind)
    ]
    listed = ", ".join(names) if names else "none"
    raise TypeError(
        f"Resource({model.__name__}, {option}={name}): {what}. Fix it: pass "
        f"{article} {kind} DTO of {model.__name__}, one it declares ({listed}) or a "
        f"class declared on {form}[{model.__name__}]."
    )


def _chosen_routes(
    model: type[Any], routes: Collection[str] | None, create: Any, update: Any
) -> frozenset[str]:
    """The routes a resource serves: those `routes=` names, or the DTOs' default."""
    if routes is None:
        written = {
            *(("create", "delete") if create is not None else ()),
            *(("update", "delete") if update is not None else ()),
        }
        return frozenset({"page", "get", *written})
    chosen = frozenset(routes)
    where = f"Resource({model.__name__}, routes=...)"
    for name in sorted(chosen):
        if name not in ROUTES:
            raise TypeError(
                f"{where} names {name!r}, which is not a route a resource serves. "
                f"Fix it: name only {_joined([repr(route) for route in ROUTES])}."
            )
    if "create" in chosen and create is None:
        raise TypeError(
            f"{where} names 'create', and the resource has no write DTO to build "
            f"a row from. Fix it: pass create=, a class declared on "
            f"ModelInput[{model.__name__}], or drop 'create' from routes=."
        )
    if "update" in chosen and update is None:
        raise TypeError(
            f"{where} names 'update', and the resource has no update DTO to change "
            f"a row with. Fix it: pass update=, a class declared on "
            f"ModelUpdate[{model.__name__}], or drop 'update' from routes=."
        )
    return chosen


def _refuse_where(model: type[Any], where: Any) -> None:
    """Refuse a `where=` that is not a lambda predicate, naming the lambda form."""
    if where is not None and not callable(where):
        row = _snake(model.__name__)
        raise TypeError(
            f"Resource({model.__name__}, where={where!r}) needs a lambda predicate "
            f"over the model: pass one, as where=lambda {row}: {row}.<column> == "
            "<value>."
        )


def _is_read_dto(read: Any) -> bool:
    """Whether a value is a read DTO class, as `create_dto` or a class statement makes one."""
    return (
        isinstance(read, type)
        and issubclass(read, ModelReader)
        and "__ferro_dto__" in read.__dict__
    )


def _refuse_read(model: type, read: Any) -> None:
    """Refuse a read DTO the resource cannot serve, naming the fix."""
    if not _is_read_dto(read) or read.dto_model is not model:
        names = [
            name
            for name, dto in model.dtos().items()  # ty: ignore[unresolved-attribute]
            if _is_read_dto(dto)
        ]
        listed = ", ".join(names) if names else "none"
        what = (
            f"{read.__name__} is a read DTO of {read.dto_model.__name__}, not of "
            f"{model.__name__}"
            if _is_read_dto(read)
            else f"{getattr(read, '__name__', repr(read))} is not a read DTO"
        )
        raise TypeError(
            f"Resource({model.__name__}, read={getattr(read, '__name__', read)}): "
            f"{what}. Pass a read DTO of {model.__name__}: one it declares "
            f"({listed}), or a class declared on ModelReader[{model.__name__}]."
        )
    key = model.__ferro_pk__
    if key not in read.dto_columns:
        row = _snake(model.__name__)
        raise TypeError(
            f"Resource({model.__name__}, read={read.__name__}): {read.__name__} does "
            f"not list {model.__name__}'s primary key, so a page of its rows has no "
            f"position to resume from. List it: add {row}.{key} to its Read lambda, "
            f"or declare the {key} field on its class."
        )


def _within_parents(
    model: type[Any], within: Mapping[str, Any] | None
) -> dict[str, "Resource[Any]"]:
    """The parent rules' column-to-resource mapping, refusing a key or a parent that cannot be one."""
    within = dict(within or {})
    keys = [
        name
        for name, options in getattr(model, "__ferro_fields__", {}).items()
        if options.foreign_key is not None
    ]
    instead = (
        f"key it by one of {model.__name__}'s foreign-key columns instead: "
        f"{_joined(keys)}."
        if keys
        else f"{model.__name__} has no foreign-key column, so declare one with "
        f"Field(foreign_key=<the parent model>), or leave within= out."
    )
    for column, parent in within.items():
        shown = (
            f"Resource({parent.model.__name__})"
            if isinstance(parent, Resource)
            else getattr(parent, "__name__", repr(parent))
        )
        where = f"Resource({model.__name__}, within={{{column!r}: {shown}}})"
        if column not in model.model_fields:
            raise TypeError(
                f"{where} names {column}, which is not a column of "
                f"{model.__name__}. Fix it: {instead}"
            )
        if column not in keys:
            raise TypeError(
                f"{where} names {column}, which is not a foreign key of "
                f"{model.__name__}. Fix it: {instead}"
            )
        target = _key_target(model, column)
        target_name = (
            target.__name__
            if target is not None
            else str(model.__ferro_fields__[column].foreign_key)
        )
        if not isinstance(parent, Resource):
            raise TypeError(
                f"{where} maps {column} to {shown}, which is not a Resource. Fix "
                f"it: map {column} to the resource that serves {target_name}, as "
                f"within={{{column!r}: Resource({target_name}, read=...)}}."
            )
        if parent.model is not target:
            raise TypeError(
                f"{where}: {column} points at {target_name}, and the resource "
                f"given serves "
                f"{parent.model.__name__}. Fix it: map {column} to a resource "
                f"of {target_name}."
            )
    return within


def _parent_rule(
    column: str, parent: "Resource[Any]", context: Mapping[str, Any]
) -> Predicate[Any]:
    """The parent rule of one `within=` entry: `column` is null, or the parent resource reaches its row.

    The parent's reachable rows (its scope, its `where` and its own parent
    rules) become one existence test correlated on the parent's primary key,
    through the query layer's private `_exists_for`, so a parent `where` over
    any relation keeps its meaning and the rule needs no index of its own.
    """
    parents = parent._reachable_rows(context)
    return lambda row: (
        (getattr(row, column) == None)  # noqa: E711
        # Friend contract: the parent rule is `_exists_for`'s one caller.
        | parents._exists_for(getattr(row, column))
    )


class Resource(Generic[R]):
    """How one model is served over HTTP: its DTOs, the rows it reaches and its routes.

    A resource holds no web framework. A framework router,
    [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or
    [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], serves the routes
    `routes` names, and a route you write calls
    [`page`][ferro.rest.Resource.page], [`get`][ferro.rest.Resource.get],
    [`create`][ferro.rest.Resource.create],
    [`update`][ferro.rest.Resource.update] and
    [`delete`][ferro.rest.Resource.delete] the way the router does, and
    [`count`][ferro.rest.Resource.count]. Each reaches only the rows its
    `scope`, `where` and `within` reach. The
    [REST router guide](../guide/rest-router.md) shows a whole app.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Read, create_dto
        from ferro.rest import Resource

        PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
        posts = Resource(Post, read=PostCard)
        card = await posts.get({}, 2)
        assert card.title == "The Education of a Computer"
        ```
    """

    model: type[Any]
    """The model whose rows the resource serves."""
    read: type[R]
    """The read DTO every answer is made of."""
    filter_columns: tuple[str, ...]
    """The columns a list may be filtered on by equality, as `filters=` lists them."""
    sort_columns: tuple[str, ...]
    """The columns a list may be sorted by, as `sorts=` lists them; the primary key is always allowed too."""
    scope: Mapping[str, str]
    """Each column every row the resource reads must match, mapped to the context key holding its value; empty when none."""
    where: Predicate[Any] | None
    """The lambda predicate every row the resource reads must meet, or `None`."""
    within: dict[str, "Resource[Any]"]
    """Each foreign-key column mapped to the resource that must reach the row it names, its parent rule; empty when none."""
    context_keys: frozenset[str]
    """The keys of the request context the resource reads: the scope's, the server values' and every `within` parent's."""
    create_dto: type[_ModelBody[Any]] | None
    """The write DTO a created row is built from, or `None` for a resource that creates none."""
    update_dto: type[_ModelBody[Any]] | None
    """The update DTO a row is changed with, or `None` for a resource that changes none."""
    server_values: Mapping[str, str]
    """Each column every created row is filled with, mapped to the context key holding its value; empty when none."""
    routes: frozenset[str]
    """The names of the routes a router serves, from `page`, `get`, `create`, `update` and `delete`."""

    def __init__(
        self,
        model: type[Any],
        *,
        read: type[R],
        create: type[_ModelBody[Any]] | None = None,
        update: type[_ModelBody[Any]] | None = None,
        filters: Callable[[Any], tuple[Any, ...]] | None = None,
        sorts: Callable[[Any], tuple[Any, ...]] | None = None,
        scope: Mapping[str, str] | None = None,
        server_values: Mapping[str, str] | None = None,
        where: Predicate[Any] | None = None,
        within: Mapping[str, "Resource[Any]"] | None = None,
        routes: Collection[str] | None = None,
    ) -> None:
        """Describe how a model is served.

        Args:
            model: The model whose rows the resource serves.
            read: One of the model's read DTOs, which every answer is made
                of. It lists the primary key, since a page resumes from its
                last row's key.
            create: A write DTO of the model, a class declared on
                `ModelInput[<model>]` or one the model's `__ferro_dtos__`
                makes from a `Write`, that a created row is built from. It
                may not list a column `scope` or `server_values` fills.
                Defaults to `None`: the resource creates no row.
            update: An update DTO of the model, a class declared on
                `ModelUpdate[<model>]` or one the model's `__ferro_dtos__`
                makes from an `Update`, that a row is changed with. It may
                not list a column `scope` or `server_values` fills. Defaults
                to `None`: the resource changes no row.
            filters: A lambda over the model, its parameter named after the
                model, returning a tuple of the columns a list may be
                filtered on by equality, as
                `lambda article: (article.status, article.author_id)`.
                Defaults to `None`, no filter.
            sorts: A lambda over the model, as `filters`, returning a tuple
                of the columns a list may be sorted by, each one `read`
                lists. Defaults to `None`, the primary key alone.
            scope: A mapping from a column of the model to a key of the
                request context, as `{"author_id": "author_id"}`: every row
                the resource reads has that column equal to the context's
                value, and every row it creates is filled with it. The column
                need not be one `read` lists. Defaults to `None`, no scope.
            server_values: A mapping from a column of the model to a key of
                the request context, as `{"owner_id": "user_id"}`: every row
                the resource creates has that column filled with the
                context's value. A column `scope` fills is left out. Defaults
                to `None`, none.
            where: A lambda predicate over the model, its parameter named
                after the model, that every row the resource reads must meet,
                combined with the scope by `AND`, as
                `lambda article: article.is_draft == False`. Defaults to
                `None`.
            within: A mapping from a foreign-key column of the model to the
                resource of the model it points at, its parent rule, as
                `{"team_id": teams}`: every row the resource reads has a
                parent that resource reaches under the same request context,
                through its scope, its `where` and its own `within`, or a
                null key. A hidden parent's rows answer as rows that do not
                exist. The model needs no relation for the column, and the
                resource reads the parents' context keys too. Defaults to
                `None`, no parent rule.
            routes: The names of the routes a router serves, from `"page"`,
                `"get"`, `"create"`, `"update"` and `"delete"`. Defaults to
                `None`: `page` and `get`, `create` when `create` is given,
                `update` when `update` is given, and `delete` when either is.

        Raises:
            TypeError: `read` is not a read DTO of `model`, naming the
                model's read DTOs, or it does not list the primary key or a
                column `sorts` lists, naming the column to add; or `filters`
                lists a secret column or one named `sort`, `limit` or
                `after`, naming the column to drop; or either lambda lists
                anything but a tuple of the model's columns; or `scope`
                names a column the model does not have, naming its columns;
                or `where` is not callable, naming the lambda form. Or
                `create` is not a write DTO of `model`, or `update` not an
                update DTO of it, naming the model's own; `server_values`
                names a column the model does not have, or one `scope`
                fills; `create` or `update` lists a column `scope` or
                `server_values` fills; `routes` names a route that is not
                one of the five, or `"create"` without `create`, or
                `"update"` without `update`. Or `within` names a column the
                model does not have, or one that is not a foreign key, naming
                the model's foreign-key columns; maps a column to a resource
                of a model other than the one its `foreign_key=` names, naming
                both; or maps it to something that is not a `Resource`,
                naming the resource form.
        """
        _refuse_read(model, read)
        self.scope = _scope_columns(model, scope)
        _refuse_where(model, where)
        _refuse_input(model, "create", create)
        _refuse_input(model, "update", update)
        self.server_values = _server_value_columns(model, server_values, self.scope)
        for dto in (create, update):
            if dto is not None:
                Resource._refuse_server_filled(
                    dto, {**self.scope, **self.server_values}
                )
        self.routes = _chosen_routes(model, routes, create, update)
        self.create_dto = create
        self.update_dto = update
        self.where = where
        self.within = _within_parents(model, within)
        self.context_keys = frozenset(
            [
                *self.scope.values(),
                *self.server_values.values(),
                *(
                    key
                    for parent in self.within.values()
                    for key in parent.context_keys
                ),
            ]
        )
        self.model = model
        self.read = read
        self._key: str = model.__ferro_pk__
        self.filter_columns = _filter_columns(model, filters)
        self.sort_columns = _sort_columns(model, read, sorts)
        self._sortable = (
            self.sort_columns
            if self._key in self.sort_columns
            else (*self.sort_columns, self._key)
        )

    @staticmethod
    def _refuse_server_filled(
        dto: type[_ModelBody[Any]],
        server_filled: Mapping[str, str],
        *,
        from_path: str | None = None,
        declare: str | None = None,
    ) -> None:
        """Refuse a write or update DTO that lists a column the server fills.

        A column `scope=` or `server_values=` fills comes from the request
        context, and a sub-route's key column from its path, so a client
        that could send it could set it.

        Args:
            dto: The write or update DTO class.
            server_filled: Each column the server fills, mapped to the
                context key holding its value, or to the path key when
                `from_path` is given.
            from_path: The `children=` entry whose sub-route fills the
                columns from its path, as `"players"`. Defaults to `None`:
                the request context fills them.
            declare: The parent rule leaving `from_path` out of `children=`
                needs beside it, as `within={'team_id': <the Team resource>}
                on Resource(Player)`, when the parent resource hides rows the
                child does not check. Defaults to `None`: none is needed.

        Raises:
            TypeError: `dto` lists a column of `server_filled`, naming the
                column, what fills it and both fixes.
        """
        for column in dto.dto_columns:
            if column not in server_filled:
                continue
            key, name = server_filled[column], dto.__name__
            if from_path is not None:
                # Without the entry, the child's own create still takes the key.
                rule = "" if declare is None else f" and declare {declare}"
                raise TypeError(
                    f"{name} lists {column}, which the {from_path} sub-route "
                    f"fills from the path key {key!r}, so a client could set "
                    f"it. Fix it: leave {column} out of {name}, or leave "
                    f"{from_path!r} out of children={rule}."
                )
            raise TypeError(
                f"{name} lists {column}, which the resource fills from the "
                f"request context key {key!r}, so a client could set it. Fix "
                f"it: leave {column} out of {name}, or out of server_values= or "
                f"scope=, whichever fills it."
            )

    def _refuse_server_filled_twice(self, column: str, other: str, fix: str) -> None:
        """Refuse a second filler of a column `scope=` or `server_values=` fills.

        Args:
            column: The column something else fills too.
            other: What else fills it, as "the players sub-route fills it
                from the path key 'id'".
            fix: What to leave out instead, as "'players' out of children=".

        Raises:
            TypeError: `scope=` or `server_values=` fills `column`, naming
                both fillers and both fixes.
        """
        option = next(
            (
                name
                for name in ("scope", "server_values")
                if column in getattr(self, name)
            ),
            None,
        )
        if option is None:
            return
        key = getattr(self, option)[column]
        raise TypeError(
            f"Resource({self.model.__name__}, {option}={{{column!r}: {key!r}}}) "
            f"fills {column} from the request context key {key!r}, and {other}, "
            f"so one would overwrite the other. Fix it: leave {column} out of "
            f"{option}=, or leave {fix}."
        )

    def _refuse_unfiltered_on(self, using: str | None) -> None:
        """Refuse to serve on SQLite rows that row security would hide on Postgres.

        SQLite applies no row policy, so a model with row security and no
        scope, or one the read DTO nests, would answer every row.

        Args:
            using: The connection the resource reads on, `None` for the
                default one.

        Raises:
            TypeError: The connection is SQLite and the model declares row
                security with no scope, or the read DTO nests a model that
                declares it; it names the fixes.
        """
        if connection_backend(using) != "sqlite":
            return
        for parent in self.within.values():
            parent._refuse_unfiltered_on(using)
        model = self.model.__name__
        if self.model.__ferro_rls__ is not None and not self.scope:
            raise TypeError(
                f"Resource({model}) serves {model}, which declares row security, "
                f"on SQLite, which does not apply row security, so it would answer "
                f"every {model} row. Fix it: declare scope= on the resource, "
                f"mapping the column its row policies compare to the request "
                f"context key holding its value, or serve {model} on Postgres."
            )
        for field, reader in self.read.__ferro_nested__.items():
            nested = reader.dto_model
            if nested.__ferro_rls__ is not None:
                name = f"{self.read.__name__}.{field}"
                raise TypeError(
                    f"{name} nests {nested.__name__}, which declares row "
                    f"security, on SQLite, which does not apply row security, so "
                    f"it would answer {nested.__name__} rows its policies hide. "
                    f"Fix it: drop the nesting of {field} from "
                    f"{self.read.__name__} and serve {nested.__name__} through its "
                    f"own router, or serve on Postgres."
                )

    def _reachable_rows(self, context: Mapping[str, Any]) -> Query[Any]:
        """The query of the rows a context may reach, under the scope, the `where` and the parent rule.

        Every method starts its statements from it, chaining a condition or
        a terminal (`all`, `first`, `count`, `exists`, `for_update`,
        `delete`), or projecting it to the read DTO. A resource with no scope
        and no `where` answers the model's whole query, with no condition.

        Args:
            context: The request's values.

        Returns:
            A query of the model's rows, filtered by the scope's columns, the
                `where` and each `within` parent's reachable rows; nothing
                runs until a terminal is awaited.

        Raises:
            ValueError: `context` has no value, or `None`, for a key the
                resource reads, its scope's, its server values' or a parent's.
            TypeError: The current session runs on SQLite, which does not
                apply the row security the model, a nested one or a parent's
                declares.
        """
        for key in sorted(self.context_keys):
            if context.get(key) is None:
                found = "holds None for" if key in context else "has no value for"
                raise ValueError(
                    f"The request context {found} the key {key!r}, which the "
                    f"{self.model.__name__} resource reads. Fix it: return "
                    f"{key!r} from the router's context= function, with a value "
                    f"that is not None."
                )
        query = self.model.select()
        for column, key in self.scope.items():
            query = query.where(_field_eq(column, context[key]))
        session = current_session()
        self._refuse_unfiltered_on(None if session is None else session.connection_name)
        if self.where is not None:
            query = query.where(self.where)
        for column, parent in self.within.items():
            query = query.where(_parent_rule(column, parent, context))
        return query

    def _invalid_sort(self, detail: str) -> Problem:
        """The invalid-sort problem, its detail naming what this list sorts by."""
        return Problem(
            INVALID_SORT,
            "Invalid sort",
            422,
            f"{detail}; it sorts by {_joined(self._sortable)}.",
        )

    def _order(self, sort: str | None) -> tuple[str, ...]:
        """The sort a `sort=` text asks for, the primary key last, or the invalid-sort problem."""
        if sort is None:
            return (self._key,)
        order: list[str] = []
        for item in sort.split(","):
            name = item.removeprefix("-")
            if not name:
                raise self._invalid_sort("The sort= text has an empty column")
            if name not in self._sortable:
                raise self._invalid_sort(
                    f"The sort= column {name} is not one this list sorts by"
                )
            if any(named.removeprefix("-") == name for named in order):
                raise self._invalid_sort(
                    f"The sort= column {name} is named more than once"
                )
            order.append(item)
        if not any(named.removeprefix("-") == self._key for named in order):
            order.append(self._key)
        return tuple(order)

    async def page(
        self,
        context: Mapping[str, Any],
        *,
        sort: str | None = None,
        filters: Mapping[str, Any] | None = None,
        limit: int = 50,
        after: str | None = None,
        fixed: Mapping[str, Any] | None = None,
        member_of: tuple["Resource[Any]", str, Any] | None = None,
    ) -> Page[R]:
        """Answer one page of rows, in the order `sort` asks for.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource with no scope.
            sort: The `sort=` text: comma-separated column names, each one
                `sorts=` lists or the primary key, a leading `-` for
                descending, as `-likes,published_at`. The primary key is
                appended unless named. Defaults to `None`, the primary key
                ascending.
            filters: A mapping from each column `filters=` lists to the
                value it must equal. An entry whose value is `None` is
                skipped. Defaults to `None`, no filter.
            limit: The most rows to answer, from 1 to 100. Defaults to 50.
            after: The page cursor a previous page gave as `next_cursor`,
                under the same `sort`. Defaults to `None`, the first page.
            fixed: A mapping from a column of the model to the value every
                row must hold, on top of the scope, the `where`, the parent
                rule and `filters`, as `{"team_id": 3}` for one team's players. The
                column need not be one `filters=` lists. Defaults to
                `None`, none.
            member_of: The resource that serves the parent rows, the name
                of a many-to-many relation of its model whose target is this
                resource's model, and a parent's key, as
                `(tournaments, "players", 5)` for the players linked to
                tournament 5. The parent is read first through its resource
                under `context`, so one that resource hides or that does not
                exist answers its not-found problem (404) before any member
                is read. Only rows linked to the parent through that
                relation are paged, on top of the scope, the `where`,
                `filters` and `fixed`, each once. Defaults to `None`, every
                row.

        Returns:
            The page's rows, and the cursor of the next page, or `None` on
                the last page.

        Raises:
            ValueError: `limit` is not from 1 to 100, or `context` has no
                value, or `None`, for a key the resource reads.
            TypeError: The session runs on SQLite and the model, or one the
                read DTO nests, declares row security the resource does not
                scope; it names the fixes. Or `member_of` starts with a
                model or anything else that is not a `Resource`, naming the
                resource form; or it names a relation that is not a
                many-to-many relation of the parent resource's model, or one
                whose target is not this resource's model, naming that
                model's many-to-many relations and their targets. Each is
                raised before any statement is sent.
            Problem: The unknown-query-parameter problem (422), for a
                `filters` name `filters=` does not list; the invalid-sort
                problem (422), for a `sort` this list does not sort by; or
                the invalid-cursor problem (422), for an `after` this list
                did not give out under `sort`. Each is raised before any
                statement is sent. Or the not-found problem (404), for a
                `member_of` parent its resource does not answer under
                `context`, hidden or missing alike.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto
            from ferro.rest import Resource

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            posts = Resource(Post, read=PostCard, sorts=lambda post: (post.title,))
            first = await posts.page({}, sort="-title", limit=1)
            rest = await posts.page({}, sort="-title", limit=1, after=first.next_cursor)
            assert [card.id for card in first.items + rest.items] == [2, 1]
            assert rest.next_cursor is None
            ```
        """
        return await self._page(
            context,
            sort=sort,
            filters=filters,
            limit=limit,
            after=after,
            fixed=fixed,
            member_of=member_of,
            read_parent=True,
        )

    async def _page(
        self,
        context: Mapping[str, Any],
        *,
        sort: str | None = None,
        filters: Mapping[str, Any] | None = None,
        limit: int = 50,
        after: str | None = None,
        fixed: Mapping[str, Any] | None = None,
        member_of: tuple["Resource[Any]", str, Any] | None = None,
        read_parent: bool,
    ) -> Page[R]:
        """`page`, reading a `member_of` parent first only when `read_parent` is set.

        A membership sub-route has already read the parent under its own
        router's context, which may hold other keys than `context`, so it
        passes `read_parent=False`.
        """
        reachable = self._reachable_rows(context)
        for column, value in (fixed or {}).items():
            reachable = reachable.where(_field_eq(column, value))
        if member_of is not None:
            parent, relation, parent_pk = member_of
            where = f"Resource({self.model.__name__}).page(member_of=...)"
            if not isinstance(parent, Resource):
                model = getattr(parent, "__name__", None)
                served = model or "the parent rows"
                raise TypeError(
                    f"{where}: the first item is {model or repr(parent)}, and "
                    f"member_of= takes the Resource that serves the parent rows, "
                    f"so the parent is read under its scope. Fix it: pass the "
                    f"Resource that serves {served} in its place, as "
                    f"member_of=(<resource>, {relation!r}, {parent_pk!r})."
                )
            linked = members_descriptor(where, self.model, parent.model, relation)
            # The relation's join table, joined to the rows the page reads.
            reachable = reachable._m2m(
                linked.join_table,
                linked.source_col,
                linked.target_col,
                parent_pk,
                owner=parent.model.__name__,
                relation=relation,
            )
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(
                f"limit must be from 1 to {MAX_LIMIT}, got {limit}: a page answers "
                f"at least one row and at most {MAX_LIMIT}"
            )
        filters = filters or {}
        for name in filters:
            if name not in self.filter_columns:
                raise unknown_query_parameter(
                    name, [*self.filter_columns, *LIST_PARAMETERS], ""
                )
        order = self._order(sort)
        query = self.read._query(source=reachable)
        for name, value in filters.items():
            if value is not None:
                query = query.where(_field_eq(name, value))
        for item in order:
            descending = item.startswith("-")
            query = query.order_by(
                item.removeprefix("-"), "desc" if descending else "asc"
            )
        if after is not None:
            query = query.after(decode_page_cursor(after, sort=order, reader=self.read))
        if member_of is not None and read_parent:
            # A parent the resource hides answers 404, as a missing one does.
            await member_of[0].get(context, member_of[2])
        # One row past the page says whether a next page exists.
        rows = await query.limit(limit + 1).all()
        items = rows[:limit]
        next_cursor = (
            encode_page_cursor(order, query.position_of(items[-1]))
            if len(rows) > limit
            else None
        )
        # Built without validation: each row is answered as the reader filled it.
        page = Page[self.read]  # ty: ignore[invalid-type-form]
        return page.model_construct(items=items, next_cursor=next_cursor)

    async def get(self, context: Mapping[str, Any], pk: Any) -> R:
        """Answer the row whose primary key is `pk`, when the context may reach it.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource with no scope.
            pk: The primary key to look up.

        Returns:
            The read DTO row.

        Raises:
            Problem: The not-found problem (404), when no row has `pk`, or
                the row is outside the scope, the `where` or the parent rule:
                a client cannot tell the two apart.
            ValueError: `context` has no value, or `None`, for a key the
                resource reads.
            TypeError: The session runs on SQLite and the model, or one the
                read DTO nests, declares row security the resource does not
                scope; it names the fixes.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto
            from ferro.rest import Problem, Resource

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            try:
                await Resource(Post, read=PostCard).get({}, 99)
            except Problem as missing:
                assert missing.status == 404
            else:
                raise AssertionError("expected Problem")
            ```
        """
        query = self.read._query(source=self._reachable_rows(context))
        row = await query.where(_field_eq(self._key, pk)).first()
        if row is None:
            raise not_found(ModelDoesNotExist(self.model, pk))
        return row

    async def create(
        self,
        context: Mapping[str, Any],
        body: _ModelBody[Any] | Mapping[str, Any],
        *,
        fixed: Mapping[str, Any] | None = None,
    ) -> R:
        """Create a row from a client's body, filling the server's columns from the context.

        The row is built with the body's `create_instance`, its `scope` and
        `server_values` columns filled from `context`, then saved and read
        back through the read DTO in one `transaction(immediate=True)`, a
        savepoint inside one already open. Each `within` parent it names is
        checked first, through the parent's resource, so a parent that does
        not exist and one the parent resource hides get the same conflict
        before any statement writes. The answer is what a later `get` of the
        row answers. On SQLite, a transaction your app opened around the
        call of a resource with `within` must be opened with
        `transaction(immediate=True)`, as for `update`.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource that reads none.
            body: An instance of the `create` DTO, or a mapping of what the
                client sent, built into one first so its keys are checked.
            fixed: A mapping from a column of the model to the value the new
                row is filled with, beside the `scope` and `server_values`
                columns, as `{"team_id": 3}` for a player of one team. The
                `create` DTO may not list the column, and `scope` and
                `server_values` may not fill it. Defaults to `None`, none.

        Returns:
            The new row, read back through the read DTO.

        Raises:
            TypeError: The resource was built without `create`; `fixed`
                names a column `scope` or `server_values` fills; or the
                session runs on SQLite and the model, or one the read DTO
                nests, declares row security the resource does not scope.
            ValueError: `context` has no value, or `None`, for a key the
                resource reads. Nothing is saved.
            ValidationError: The body has a key the `create` DTO does not
                list, or the model refused a value. Nothing is saved.
            RuntimeError: On SQLite, the resource has `within` and the call
                runs inside a transaction that was not opened with
                `transaction(immediate=True)`, naming it. Nothing is read or
                saved.
            Problem: The conflict problem (409), for a repeated unique value
                or a foreign key to a row that does not exist or whose parent
                the resource's parent rule hides; or the
                invalid-value problem (422), for a value the database
                refuses, or a new row outside the `where`. Nothing is saved.

        Examples:
            ```python {test=compile reason="needs a resource built with create= and an open session"}
            card = await articles.create(
                {"tenant_id": 7, "user_id": 3},
                {"title": "Hello", "slug": "hello", "author_id": 1},
            )
            assert card.owner_id == 3
            ```
        """
        create = self.create_dto
        if create is None:
            raise TypeError(
                f"Resource({self.model.__name__}) has no write DTO to build a row "
                f"from. Fix it: pass create=, a class declared on "
                f"ModelInput[{self.model.__name__}], when you build the resource."
            )
        for column in fixed or {}:
            self._refuse_server_filled_twice(
                column, "create(fixed=) gives it a value", "it out of fixed="
            )
        reachable = self._reachable_rows(context)
        accepted: _ModelBody[Any] = (
            body
            if isinstance(body, _ModelBody) and isinstance(body, create)
            else TypeAdapter(create).validate_python(body)
        )
        filled = {**self.scope, **self.server_values}
        row = accepted.create_instance(
            **{
                **{column: context[key] for column, key in filled.items()},
                **(fixed or {}),
            }
        )
        if self.within:
            # The parent check reads before the save writes, so the write lock
            # must be held from the start: a savepoint under a deferred SQLite
            # root takes none, and its lock upgrade can fail.
            refuse_deferred_write_root(
                resolve_operation_scope(using=None, session=None),
                f"Resource({self.model.__name__}).create() on SQLite reads each "
                "within= parent before it saves, under",
                "another transaction could write first and the save fail with "
                "`database is locked`",
            )
        written: FerroError | None = None
        try:
            async with transaction(immediate=True):
                await self._refuse_hidden_parents(context, row, self.within)
                try:
                    await row.save()
                except FerroError as error:
                    written = error
                    raise
                query = self.read._query(source=reachable)
                pk = getattr(row, self._key)
                created = await query.where(_field_eq(self._key, pk)).first()
                if created is None:
                    raise invalid_value(
                        f"The new {self.model.__name__} is outside the rows this "
                        "resource serves."
                    )
                return created
        except FerroError as error:
            if error is not written:
                raise
            problem = await self._write_problem(error, row)
            if problem is None:
                raise
            raise problem from error

    async def update(
        self,
        context: Mapping[str, Any],
        pk: Any,
        sent: _ModelBody[Any] | Mapping[str, Any],
    ) -> R:
        """Change the row whose primary key is `pk` under a row lock, when the context may reach it.

        In one `transaction(immediate=True)`, a savepoint inside one already
        open, the row is fetched with a lock under the scope, the `where`
        and the parent rule, changed with the body's `update_instance`,
        saved with only the columns that changed, and read back through the
        read DTO. Each `within` key the body changes is checked first,
        through the parent's resource, so a parent that does not exist and
        one the parent resource hides get the same conflict before any
        statement writes. A second
        update of the row waits for the first and is applied to the row the
        first stored. An empty body saves nothing and answers the row. On
        SQLite, a transaction your app opened around the call must be opened
        with `transaction(immediate=True)`.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource that reads none.
            pk: The primary key of the row to change.
            sent: An instance of the `update` DTO, or a mapping of what the
                client sent, built into one first so its keys are checked.

        Returns:
            The changed row, read back through the read DTO.

        Raises:
            TypeError: The resource was built without `update`, or the
                session runs on SQLite and the model, or one the read DTO
                nests, declares row security the resource does not scope.
            ValueError: `context` has no value, or `None`, for a key the
                resource reads. Nothing is saved.
            ValidationError: `sent` has a key the `update` DTO does not
                list, raised before any statement, or the model refused a
                value. Nothing is saved.
            RuntimeError: On SQLite, the call runs inside a transaction that
                was not opened with `transaction(immediate=True)`, naming
                it. Nothing is read or saved.
            Problem: The not-found problem (404), when no row has `pk`, or
                the row is outside the scope, the `where` or the parent rule,
                as `get` answers; the conflict problem (409), for a repeated unique
                value or a foreign key to a row that does not exist or whose
                parent the resource's parent rule hides; or the
                invalid-value problem (422), for a value the database
                refuses, or a change that moves the row outside the
                `where`. Nothing is saved.

        Examples:
            ```python {test=compile reason="needs a resource built with update= and an open session"}
            card = await articles.update({"tenant_id": 7}, 1, {"title": "Notes on the engine"})
            assert card.title == "Notes on the engine"
            ```
        """
        update = self.update_dto
        if update is None:
            raise TypeError(
                f"Resource({self.model.__name__}) has no update DTO to change a row "
                f"with. Fix it: pass update=, a class declared on "
                f"ModelUpdate[{self.model.__name__}], when you build the resource."
            )
        reachable = self._reachable_rows(context)
        accepted: _ModelBody[Any] = (
            sent
            if isinstance(sent, _ModelBody) and isinstance(sent, update)
            else TypeAdapter(update).validate_python(sent)
        )
        written: FerroError | None = None
        row: Any = None
        try:
            async with transaction(immediate=True):
                locked = reachable.where(_field_eq(self._key, pk)).for_update()
                row = await locked.first()
                if row is None:
                    raise not_found(ModelDoesNotExist(self.model, pk))
                changed = accepted.update_instance(row)
                await self._refuse_hidden_parents(
                    context, row, {c: p for c, p in self.within.items() if c in changed}
                )
                if changed:
                    try:
                        await row.save(only=changed)
                    except FerroError as error:
                        written = error
                        raise
                query = self.read._query(source=reachable)
                updated = await query.where(_field_eq(self._key, pk)).first()
                if updated is None:
                    raise invalid_value(
                        f"The changed {self.model.__name__} is outside the rows this "
                        "resource serves."
                    )
                return updated
        except FerroError as error:
            if error is not written:
                raise
            problem = await self._write_problem(error, row)
            if problem is None:
                raise
            raise problem from error

    async def _refuse_hidden_parents(
        self,
        context: Mapping[str, Any],
        row: Any,
        parents: Mapping[str, "Resource[Any]"],
    ) -> None:
        """Raise the conflict problem of a missing row for a `within` key whose parent the parent resource does not answer."""
        for column, parent in parents.items():
            value = getattr(row, column, None)
            if value is None:
                continue
            found = parent._reachable_rows(context).where(
                _field_eq(parent.model.__ferro_pk__, value)
            )
            if not await found.exists():
                raise dangling_key(column, parent.model)

    async def _write_problem(self, error: FerroError, row: Any) -> Problem | None:
        """The problem a save of `row` raised `error` answers as, its dangling key found on SQLite."""
        field = None
        if isinstance(error, ForeignKeyViolationError) and error.constraint is None:
            field = await self._dangling_key(row)
        return problem_for(error, model=self.model, field=field)

    async def _dangling_key(self, row: Any) -> str | None:
        """The first foreign-key field of `row` whose value no row has, when the database names none."""
        for name, spec in self.model.__ferro_columns__.items():
            value = getattr(row, name, None)
            target = None if spec.foreign_key is None else _key_target(self.model, name)
            if value is None or target is None:
                continue
            found = target.select().where(_field_eq(target.__ferro_pk__, value))
            if not await found.exists():
                return name
        return None

    async def delete(self, context: Mapping[str, Any], pk: Any) -> None:
        """Delete the row whose primary key is `pk`, when the context may reach it.

        One statement, in one transaction, a savepoint inside one already
        open, deletes the row when the scope, the `where` and the parent rule
        `get` reads through still reach it. Each is a condition on the
        deleted row itself, and a `where` that reads a related model's
        column, like the parent rule, is a subquery correlated on that row,
        so it serves a delete too. No other column is
        read and no row locked, and on Postgres a delete that waits on a row
        another transaction changes checks the row as that transaction left
        it.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource that reads none.
            pk: The primary key of the row to delete.

        Raises:
            Problem: The not-found problem (404), when no row has `pk`, or
                the row is outside the scope, the `where` or the parent rule,
                as `get` answers; or the conflict problem (409), when another row's
                foreign key blocks the delete. Nothing is deleted.
            ValueError: `context` has no value, or `None`, for a key the
                resource reads.
            TypeError: The session runs on SQLite and the model, or one the
                read DTO nests, declares row security the resource does not
                scope; it names the fixes.

        Examples:
            ```python {test=compile reason="needs a resource built with create= and an open session"}
            await articles.delete({"tenant_id": 7, "user_id": 3}, 1)
            ```
        """
        reachable = self._reachable_rows(context).where(_field_eq(self._key, pk))
        try:
            async with transaction():
                deleted = await reachable._delete_reading_relations()
        except FerroError as error:
            problem = problem_for(error, model=self.model, from_delete=True)
            if problem is None:
                raise
            raise problem from error
        if deleted == 0:
            raise not_found(ModelDoesNotExist(self.model, pk))

    async def count(self, context: Mapping[str, Any]) -> int:
        """Count the rows the context may reach, under the scope, the `where` and the parent rule.

        No route serves it; a route you write calls it.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource with no scope.

        Returns:
            The number of rows.

        Raises:
            ValueError: `context` has no value, or `None`, for a key the
                resource reads.
            TypeError: The session runs on SQLite and the model, or one the
                read DTO nests, declares row security the resource does not
                scope; it names the fixes.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto
            from ferro.rest import Resource

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            popular = Resource(Post, read=PostCard, where=lambda post: post.views > 1000)
            assert await popular.count({}) == 1
            ```
        """
        return await self._reachable_rows(context).count()
