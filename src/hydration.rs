//! Zero-copy model hydration (AGENTS.md I-2).
//!
//! Builds Pydantic model instances by writing `__dict__` and required Pydantic slots directly,
//! without calling `BaseModel.__init__`. The authoritative list of slots the Rust core
//! initializes is [`HANDLED_BASEMODEL_SLOTS`]; an import-time guard
//! (`verify_pydantic_slot_abi`) refuses to load if the installed pydantic's `BaseModel.__slots__`
//! contains anything not in that list.

use crate::state::{RustValue, object_setattr};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PySet, PyString};
use std::collections::HashMap;

/// Every `BaseModel.__slots__` entry the zero-copy hydrator accounts for.
///
/// Single source of truth for the hydration ABI (FF-G G1): the import-time
/// guard (`verify_pydantic_slot_abi`) diffs live `BaseModel.__slots__`
/// against this list, and `init_handled_slots` iterates it to initialize
/// each slot — the guard and the hydrator cannot drift apart because they
/// read the same const. A slot pydantic adds fails the guard at import; a
/// slot added here without a matching initializer arm fails loudly on the
/// first hydrate.
pub(crate) const HANDLED_BASEMODEL_SLOTS: &[&str] = &[
    "__dict__",
    "__pydantic_fields_set__",
    "__pydantic_extra__",
    "__pydantic_private__",
];

/// The one per-field conversion hydration applies to a non-null decoded value.
///
/// A column is written straight into the instance dict (I-2), so a field
/// whose declared type is not what the database hands back (an enum, a
/// `SecretStr` / `SecretBytes`) is converted here, by one mechanism for every
/// kind: `convert` is called on the value, and a rejection names the field
/// with `kind` ("Failed to hydrate enum field Model.col: ...").
#[derive(Clone)]
pub struct FieldConverter<'py> {
    /// What the field is, for the rejection message: `enum`, `secret`.
    pub kind: String,
    /// The Python callable applied to each non-null decoded value.
    pub convert: Bound<'py, PyAny>,
    /// An enum field's `_value2member_map_`, read once per fetch: a stored
    /// value that names a member is that member, with no call to the class.
    members: Option<Bound<'py, PyDict>>,
}

impl<'py> FieldConverter<'py> {
    /// Convert one non-null decoded value. An enum value is looked up in its
    /// members first; a miss, or a value the map cannot hash, calls the class,
    /// so `_missing_` still runs and a value with no member still raises.
    fn apply(&self, value: Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        if let Some(members) = &self.members
            && let Ok(Some(member)) = members.get_item(&value)
        {
            return Ok(member);
        }
        self.convert.call1((value,))
    }
}

/// The rejection of a decoded value its converter does not accept: real data
/// corruption, which must surface rather than pass through (FF-C C4, I-6).
fn conversion_error(kind: &str, model: &str, column: &str, err: &PyErr) -> PyErr {
    pyo3::exceptions::PyValueError::new_err(format!(
        "Failed to hydrate {kind} field {model}.{column}: {err}"
    ))
}

/// Field name → its [`FieldConverter`], plus the facts about the class a
/// fetch reads once rather than once per row.
///
/// Dereferences to the converter map. `order` maps a field name to its
/// position in `cls.model_fields`, so a hydrated `__dict__` lists fields the
/// way a constructed instance does (I-2) whatever order the columns arrive in.
/// Empty for a class that is not a Ferro model (a projected `Row`).
#[derive(Default, Clone)]
pub struct FieldConverters<'py> {
    by_field: HashMap<String, FieldConverter<'py>>,
    order: HashMap<String, usize>,
    /// Whether the class sets `__pydantic_post_init__` (a private attribute
    /// or an overridden `model_post_init`), read once per fetch so a model
    /// without one pays nothing per row.
    post_init: bool,
    /// Whether the class's `model_config["extra"]` is `"allow"`, which gives
    /// each instance an empty `__pydantic_extra__` dict rather than `None`.
    extra_allow: bool,
}

impl<'py> FieldConverters<'py> {
    pub fn new() -> Self {
        Self::default()
    }

    /// Read `cls`'s extra policy into these converters: a record class's,
    /// whose converters come from the models its columns belong to.
    ///
    /// # Errors
    /// Any `PyErr` reading `cls.model_config`.
    pub fn with_extra_policy_of(mut self, cls: &Bound<'py, PyAny>) -> PyResult<Self> {
        self.extra_allow = extra_allowed(cls)?;
        Ok(self)
    }
}

/// Whether `cls.model_config["extra"]` is `"allow"`.
fn extra_allowed(cls: &Bound<'_, PyAny>) -> PyResult<bool> {
    let py = cls.py();
    cls.getattr(pyo3::intern!(py, "model_config"))?
        .call_method1(
            pyo3::intern!(py, "get"),
            (pyo3::intern!(py, "extra"), pyo3::intern!(py, "ignore")),
        )?
        .eq(pyo3::intern!(py, "allow"))
}

/// Run `model_post_init(None)` on a complete instance when `post_init` is
/// set, as Pydantic's `__init__` and `model_construct` do: it fills each
/// private attribute's default (while `__pydantic_private__` is `None`) and
/// runs the model's own hook. An exception the hook raises fails the fetch.
fn run_post_init(post_init: bool, instance: &Bound<'_, PyAny>) -> PyResult<()> {
    if post_init {
        let py = instance.py();
        instance.call_method1(pyo3::intern!(py, "model_post_init"), (py.None(),))?;
    }
    Ok(())
}

/// One model's columns in one fetch, worked out from the statement's first
/// row: each column's interned Python name, converter and place in
/// declaration order. The root and each `include()` hop get their own.
///
/// Every row of one statement carries the same columns in the same order, so
/// each row is written by position, with no lookup by name and no sort. Each
/// row's column names are still compared with the plan's before anything is
/// written: a row that does not fit raises a `RuntimeError` naming the model
/// and the column, rather than writing one column's value under another's
/// name.
pub struct ColumnPlan<'py> {
    /// The model's name, for a rejection.
    model: String,
    /// Each column, by its position in the row.
    columns: Vec<PlannedColumn<'py>>,
    /// Positions in `model_fields` order; a column outside `model_fields`
    /// keeps its place after the declared ones.
    order: Vec<usize>,
    post_init: bool,
    extra_allow: bool,
}

/// One column of a [`ColumnPlan`].
struct PlannedColumn<'py> {
    name: String,
    py_name: Bound<'py, PyString>,
    converter: Option<FieldConverter<'py>>,
}

impl<'py> ColumnPlan<'py> {
    /// The plan for `cls` over the columns `first_row` carries.
    ///
    /// # Errors
    /// Any `PyErr` reading the class's name.
    pub fn new(
        cls: &Bound<'py, PyAny>,
        first_row: &[(String, RustValue)],
        converters: &FieldConverters<'py>,
    ) -> PyResult<Self> {
        let py = cls.py();
        let columns: Vec<PlannedColumn<'py>> = first_row
            .iter()
            .map(|(name, _)| PlannedColumn {
                name: name.clone(),
                py_name: PyString::intern(py, name),
                converter: converters.get(name).cloned(),
            })
            .collect();
        let mut order: Vec<usize> = (0..columns.len()).collect();
        order.sort_by_key(|&position| {
            converters
                .order
                .get(&columns[position].name)
                .copied()
                .unwrap_or(usize::MAX)
        });
        Ok(Self {
            model: cls.getattr(pyo3::intern!(py, "__name__"))?.extract()?,
            columns,
            order,
            post_init: converters.post_init,
            extra_allow: converters.extra_allow,
        })
    }

    /// Write a row's decoded values into `dict` in declaration order and
    /// record each in `fields_set`.
    ///
    /// # Errors
    /// `PyRuntimeError` when the row's columns are not the plan's; the
    /// `PyValueError` of a value its converter rejects; any conversion or
    /// dict write error.
    fn write_fields(
        &self,
        dict: &Bound<'py, PyDict>,
        fields_set: &Bound<'py, PySet>,
        fields: Vec<(String, RustValue)>,
    ) -> PyResult<()> {
        let py = dict.py();
        if let Some(column) = misfit_column(
            self.columns.iter().map(|column| column.name.as_str()),
            fields.iter().map(|(name, _)| name.as_str()),
        ) {
            return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
                "A fetched {} row departs from the first row of its statement at \
                 column {column:?}, so no instance was built from it. Every row of \
                 one statement must carry the same columns in the same order; report \
                 the query that produced it.",
                self.model
            )));
        }
        // The check above makes `values` as long as `columns`, and `order` is
        // a permutation of its positions, so every index below is in range.
        let mut values: Vec<RustValue> = fields.into_iter().map(|(_, value)| value).collect();
        for &position in &self.order {
            let column = &self.columns[position];
            let value = std::mem::replace(&mut values[position], RustValue::None);
            let mut py_val = value.into_py_any(py)?;
            if let Some(converter) = &column.converter
                && !py_val.is_none()
            {
                py_val = converter.apply(py_val).map_err(|err| {
                    conversion_error(&converter.kind, &self.model, &column.name, &err)
                })?;
            }
            dict.set_item(&column.py_name, py_val)?;
            fields_set.add(&column.py_name)?;
        }
        Ok(())
    }
}

/// The first column where `row` departs from `planned`, position by
/// position: the row's column, or the plan's when the row runs short.
/// `None` when the two list the same names in the same order.
fn misfit_column<'a>(
    planned: impl IntoIterator<Item = &'a str>,
    row: impl IntoIterator<Item = &'a str>,
) -> Option<&'a str> {
    let (mut planned, mut row) = (planned.into_iter(), row.into_iter());
    loop {
        match (planned.next(), row.next()) {
            (None, None) => return None,
            (Some(expected), Some(found)) if expected == found => {}
            (_, Some(found)) => return Some(found),
            (Some(expected), None) => return Some(expected),
        }
    }
}

impl<'py> std::ops::Deref for FieldConverters<'py> {
    type Target = HashMap<String, FieldConverter<'py>>;
    fn deref(&self) -> &Self::Target {
        &self.by_field
    }
}

impl std::ops::DerefMut for FieldConverters<'_> {
    fn deref_mut(&mut self) -> &mut Self::Target {
        &mut self.by_field
    }
}

/// Resolve a model's converted fields to their [`FieldConverter`]s.
///
/// Built once per fetch (not per row) from `cls._hydration_converters`
/// (field → `(kind, convert)`), which the metaclass populates from the
/// column specs, from `cls.model_fields` for the field order and from
/// `cls.__pydantic_post_init__` for the post-init hook. The model class itself is the registry holding the
/// converters (FF-C C4), so no Python object ever enters static Rust state.
///
/// # Errors
/// Returns a `PyErr` when `_hydration_converters` is not a dict of
/// `str → (str, callable)`: a malformed registry must surface, never be
/// skipped field by field.
pub fn field_converters_for<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
) -> PyResult<FieldConverters<'py>> {
    let mut out = FieldConverters::new();
    let Ok(registry) = cls.getattr(pyo3::intern!(py, "_hydration_converters")) else {
        // A class that is not a Ferro model (a projected `Row`) converts nothing.
        return Ok(out);
    };
    let dict = registry.cast::<PyDict>()?;
    for (field_name, entry) in dict.iter() {
        let field_name = field_name.extract::<String>()?;
        let (kind, convert) = entry.extract::<(String, Bound<'py, PyAny>)>()?;
        let members = if kind == "enum" {
            Some(
                convert
                    .getattr(pyo3::intern!(py, "_value2member_map_"))?
                    .cast_into::<PyDict>()?,
            )
        } else {
            None
        };
        out.insert(
            field_name,
            FieldConverter {
                kind,
                convert,
                members,
            },
        );
    }
    for (position, name) in cls
        .getattr(pyo3::intern!(py, "model_fields"))?
        .try_iter()?
        .enumerate()
    {
        out.order.insert(name?.extract::<String>()?, position);
    }
    out.post_init = cls
        .getattr(pyo3::intern!(py, "__pydantic_post_init__"))?
        .is_truthy()?;
    out.extra_allow = extra_allowed(cls)?;
    Ok(out)
}

/// Initialize every slot in [`HANDLED_BASEMODEL_SLOTS`] on a freshly
/// allocated instance, mirroring `BaseModel.__init__` slot assignment:
/// `__dict__` becomes `dict`, built beforehand, and every slot is written
/// with `object.__setattr__`, as `model_construct` writes them, so no
/// `__setattr__` of the model runs for them.
///
/// Driven by the const so the list and the initializers cannot drift: a
/// listed slot with no match arm is a loud error, never a silent skip.
fn init_handled_slots<'py>(
    instance: &Bound<'py, PyAny>,
    dict: &Bound<'py, PyDict>,
    fields_set: &Bound<'py, PySet>,
    extra_allow: bool,
) -> PyResult<()> {
    let py = instance.py();
    for slot in HANDLED_BASEMODEL_SLOTS {
        match *slot {
            "__dict__" => {
                object_setattr(instance, pyo3::intern!(py, "__dict__"), dict)?;
            }
            "__pydantic_fields_set__" => {
                object_setattr(
                    instance,
                    pyo3::intern!(py, "__pydantic_fields_set__"),
                    fields_set,
                )?;
            }
            "__pydantic_extra__" => {
                let extra_slot = if extra_allow {
                    PyDict::new(py).into_any()
                } else {
                    py.None().into_bound(py)
                };
                object_setattr(
                    instance,
                    pyo3::intern!(py, "__pydantic_extra__"),
                    &extra_slot,
                )?;
            }
            "__pydantic_private__" => {
                object_setattr(
                    instance,
                    pyo3::intern!(py, "__pydantic_private__"),
                    &py.None().into_bound(py),
                )?;
            }
            other => {
                return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
                    "HANDLED_BASEMODEL_SLOTS lists '{other}' but init_handled_slots has no \
                     initializer for it — add a match arm"
                )));
            }
        }
    }
    Ok(())
}

/// Hydrate a model instance from pre-decoded column values.
///
/// Allocates via `cls.__new__(cls)`, builds a fresh `__dict__` (the fields
/// in `model_fields` order, then `__ferro_connection_name` and the
/// `__ferro_persisted` marker) and assigns it once, initializes the Pydantic
/// slots, then runs `model_post_init(None)` when the class sets
/// `__pydantic_post_init__`, as `model_construct` does.
///
/// # Arguments
/// * `py` — Active Python interpreter token.
/// * `cls` — Model class object (e.g. `User`).
/// * `connection_name` — Registered connection name stored on the instance for routing.
/// * `fields` — `(column_name, decoded_value)` pairs, in the plan's column order.
/// * `plan` — The fetch's [`ColumnPlan`] for `cls`: each column's interned
///   name and conversion (non-null values of enum fields hydrate as enum
///   members, FF-C C4, and of secret fields as `SecretStr` / `SecretBytes`).
///
/// # Returns
/// A bound model instance with `__pydantic_fields_set__` populated for assigned columns.
///
/// # Errors
/// Returns `PyErr` if `__new__`, dict/slot assignment, or `RustValue` → Python conversion
/// fails, if the row's columns are not the plan's, or if a converted column
/// holds a value its converter does not accept.
pub fn hydrate_model_instance<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    connection_name: &str,
    fields: Vec<(String, RustValue)>,
    plan: &ColumnPlan<'py>,
) -> PyResult<Bound<'py, PyAny>> {
    let instance = cls.call_method1(pyo3::intern!(py, "__new__"), (cls,))?;
    let dict = PyDict::new(py);
    let fields_set = PySet::empty(py)?;
    plan.write_fields(&dict, &fields_set, fields)?;
    finish_persisted_instance(
        py,
        &instance,
        &dict,
        &fields_set,
        Some(connection_name),
        plan.extra_allow,
    )?;
    run_post_init(plan.post_init, &instance)?;
    Ok(instance)
}

/// Mark a freshly allocated instance as a row's and set its Pydantic slots,
/// `dict` becoming its `__dict__`: the tail every instance the hydrator
/// builds shares, complete or unloaded.
fn finish_persisted_instance<'py>(
    py: Python<'py>,
    instance: &Bound<'py, PyAny>,
    dict: &Bound<'py, PyDict>,
    fields_set: &Bound<'py, PySet>,
    connection_name: Option<&str>,
    extra_allow: bool,
) -> PyResult<()> {
    if let Some(connection_name) = connection_name {
        dict.set_item(
            pyo3::intern!(py, "__ferro_connection_name"),
            connection_name,
        )?;
    }
    // Hydrated instances are persistent by definition: `Model.save()` reads
    // this marker to choose UPDATE ... WHERE pk = ? over INSERT (FF-A A4).
    dict.set_item(pyo3::intern!(py, "__ferro_persisted"), true)?;
    init_handled_slots(instance, dict, fields_set, extra_allow)
}

/// The `__dict__` key marking an unloaded instance (ADR-0063). Its value is
/// `(model, path, found_no_row)`: the model and relation path it was first
/// read through (`("Player", "team")`), and whether an include looked for
/// its row and found none. On the Python side `ferro._unloaded` alone reads
/// it; a refresh of the instance from a fetched row removes it.
pub const UNLOADED_MARKER: &str = "__ferro_unloaded";

/// Where an unloaded instance was first read, for its refusal message.
pub struct UnloadedOrigin<'a> {
    /// The model whose relation was read (`"Player"`).
    pub model: &'a str,
    /// The relation path from that model (`"team"`, `"account.owner"`).
    pub path: &'a str,
    /// Whether an include looked for the row and found none.
    pub found_no_row: bool,
}

/// Build an unloaded instance: a real instance of `cls` holding only its
/// primary key (ADR-0063, I-2).
///
/// Built as every hydrated instance is (`cls.__new__`, the key written into
/// `__dict__`, the Pydantic slots set, the connection and persisted markers,
/// since the key vouches for the row) plus [`UNLOADED_MARKER`]. It holds
/// each private attribute's default but never runs the model's own
/// `model_post_init`, which would read a column it does not hold; filling
/// it runs the hook ([`refresh_model_instance`]).
///
/// # Errors
/// `PyRuntimeError` when `cls` declares no primary key; any `PyErr` from
/// allocation or slot assignment.
pub fn hydrate_unloaded_instance<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    connection_name: Option<&str>,
    pk: &Bound<'py, PyAny>,
    origin: &UnloadedOrigin<'_>,
) -> PyResult<Bound<'py, PyAny>> {
    let pk_col: String = cls
        .getattr(pyo3::intern!(py, "__ferro_pk__"))?
        .extract::<Option<String>>()?
        .ok_or_else(|| {
            pyo3::exceptions::PyRuntimeError::new_err(format!(
                "{}.{} points at a model with no primary key, so the relation \
                 has no key to hold",
                origin.model, origin.path
            ))
        })?;
    let instance = cls.call_method1(pyo3::intern!(py, "__new__"), (cls,))?;
    let dict = PyDict::new(py);
    let fields_set = PySet::empty(py)?;
    let pk_name = PyString::new(py, &pk_col);
    dict.set_item(&pk_name, pk)?;
    fields_set.add(&pk_name)?;
    finish_persisted_instance(
        py,
        &instance,
        &dict,
        &fields_set,
        connection_name,
        extra_allowed(cls)?,
    )?;
    init_private_defaults(py, cls, &instance)?;
    mark_unloaded(py, &instance, origin)?;
    Ok(instance)
}

/// Give `instance` each private attribute's default through Pydantic's own
/// `init_private_attributes`, and nothing else. A class with no private
/// attribute keeps `__pydantic_private__ = None`, as a constructed one does.
fn init_private_defaults<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    instance: &Bound<'py, PyAny>,
) -> PyResult<()> {
    if cls
        .getattr(pyo3::intern!(py, "__private_attributes__"))?
        .is_truthy()?
    {
        py.import(pyo3::intern!(py, "pydantic._internal._model_construction"))?
            .getattr(pyo3::intern!(py, "init_private_attributes"))?
            .call1((instance, py.None()))?;
    }
    Ok(())
}

/// Whether `instance` is unloaded (carries [`UNLOADED_MARKER`]).
///
/// # Errors
/// Any `PyErr` reading the instance's `__dict__`.
pub fn is_unloaded(py: Python<'_>, instance: &Bound<'_, PyAny>) -> PyResult<bool> {
    let dict_attr = instance.getattr(pyo3::intern!(py, "__dict__"))?;
    dict_attr
        .cast::<pyo3::types::PyDict>()?
        .contains(UNLOADED_MARKER)
}

/// Set or replace [`UNLOADED_MARKER`] on an unloaded instance.
///
/// # Errors
/// Any `PyErr` writing the instance's `__dict__`.
pub fn mark_unloaded(
    py: Python<'_>,
    instance: &Bound<'_, PyAny>,
    origin: &UnloadedOrigin<'_>,
) -> PyResult<()> {
    let dict_attr = instance.getattr(pyo3::intern!(py, "__dict__"))?;
    dict_attr.cast::<pyo3::types::PyDict>()?.set_item(
        UNLOADED_MARKER,
        (origin.model, origin.path, origin.found_no_row),
    )
}

/// Hydrate a projected record (`Row`, or a model reader's row) from
/// pre-decoded column values (#279).
///
/// The record flavor of [`hydrate_model_instance`]: same allocation via
/// `cls.__new__(cls)`, same decoded-field write path
/// ([`apply_decoded_fields`]), no `BaseModel.__init__`, no pydantic-core
/// validation (I-2). Differences, per ADR-0007:
///
/// - For a `Row`, decoded fields land in `__pydantic_extra__`, not
///   `__dict__`: a `Row` declares no static fields, and pydantic
///   serializes/dumps extras (its `model_config` is `extra="allow"`), so
///   `model_dump()` sees exactly the projected columns in selection order.
///   A model reader declares its fields (ADR-0070), so they land in
///   `__dict__` and its slots are set by [`init_handled_slots`], as a model
///   instance's are.
/// - NO persistence identity: no `__ferro_connection_name`, no
///   `__ferro_persisted` marker — a record can never masquerade as a row,
///   and it never enters the identity map (callers must not insert it).
///
/// Slot initialization is driven by [`HANDLED_BASEMODEL_SLOTS`] like
/// [`init_handled_slots`], so the record path fails as loudly as the model
/// path if pydantic grows a slot this build does not handle.
///
/// # Errors
/// Returns `PyErr` on allocation/slot failure, `RustValue` conversion
/// failure, or a converted column value its converter rejects.
pub fn hydrate_record_instance<'py>(
    py: Python<'py>,
    record_cls: &Bound<'py, PyAny>,
    fields: Vec<(String, RustValue)>,
    py_col_names: &HashMap<String, pyo3::Py<pyo3::types::PyString>>,
    converters: &FieldConverters<'py>,
) -> PyResult<Bound<'py, PyAny>> {
    let instance = record_cls.call_method1(pyo3::intern!(py, "__new__"), (record_cls,))?;
    let fields_set = PySet::empty(py)?;

    // A model reader declares its fields: its values go into `__dict__` and
    // its slots are set as a model instance's are, still with no persistence
    // identity. A `Row` declares none and keeps its values as extras.
    if !record_cls
        .getattr(pyo3::intern!(py, "__pydantic_fields__"))?
        .is_empty()?
    {
        let dict = &PyDict::new(py);
        let nested = nested_readers(py, record_cls)?;
        if nested.is_empty() {
            apply_decoded_fields(
                py,
                record_cls,
                dict,
                &fields_set,
                fields,
                py_col_names,
                converters,
            )?;
            init_handled_slots(&instance, dict, &fields_set, converters.extra_allow)?;
            return Ok(instance);
        }
        // A nested reader's row arrives in the same row, under names that
        // hold positions and never its relation's or columns' names, since
        // Postgres cuts an alias at 63 bytes: whether the joined row exists as
        // `<i>` (its key `IS NOT NULL`, never the key's value), its `j`th
        // column as `<i>.<j>`, and, over a nullable foreign key, whether that
        // key is set as `<i>.key`.
        // No field name is a number, so the reader's own columns never match.
        let mut own = Vec::with_capacity(fields.len());
        let mut rows: Vec<NestedRow<'py>> = nested
            .iter()
            .map(|reader| NestedRow::new(reader.extra_allow))
            .collect();
        for (name, value) in fields {
            let Some((index, position)) = nested_position(&name) else {
                own.push((name, value));
                continue;
            };
            let unknown = || {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "reader row received result column {name:?}, which names no \
                     nested reader column."
                ))
            };
            let (NestedReader { columns, .. }, row) = nested
                .get(index)
                .zip(rows.get_mut(index))
                .ok_or_else(unknown)?;
            let position = match position {
                NestedColumn::Present => {
                    row.present = matches!(value, RustValue::Bool(true));
                    continue;
                }
                NestedColumn::KeySet => {
                    row.key_set = matches!(value, RustValue::Bool(true));
                    continue;
                }
                NestedColumn::Column(position) => position,
            };
            let column = columns.get(position).ok_or_else(unknown)?;
            if let Some(converter) = converters.get(&name) {
                row.converters.insert(column.clone(), converter.clone());
            }
            row.fields.push((column.clone(), value));
        }
        apply_decoded_fields(
            py,
            record_cls,
            dict,
            &fields_set,
            own,
            py_col_names,
            converters,
        )?;
        for (
            NestedReader {
                relation, reader, ..
            },
            row,
        ) in nested.iter().zip(rows)
        {
            let value = if row.present {
                hydrate_record_instance(py, reader, row.fields, py_col_names, &row.converters)?
            } else if row.key_set {
                // A set key that found no row: deleted, or hidden by row
                // security. `None` would break the field's type.
                let message = py
                    .import(pyo3::intern!(py, "ferro.reader"))?
                    .getattr(pyo3::intern!(py, "unseen_row_refusal"))?
                    .call1((record_cls, relation, dict))?
                    .extract::<String>()?;
                return Err(crate::errors::data_error(&message));
            } else {
                py.None().into_bound(py)
            };
            dict.set_item(relation, value)?;
            fields_set.add(relation)?;
        }
        init_handled_slots(&instance, dict, &fields_set, converters.extra_allow)?;
        return Ok(instance);
    }

    let extra = PyDict::new(py);
    apply_decoded_fields(
        py,
        record_cls,
        &extra,
        &fields_set,
        fields,
        py_col_names,
        converters,
    )?;

    for slot in HANDLED_BASEMODEL_SLOTS {
        match *slot {
            // A Row's own __dict__ stays empty: projected values are pydantic
            // extras, not declared fields.
            "__dict__" => {}
            "__pydantic_fields_set__" => {
                object_setattr(
                    &instance,
                    pyo3::intern!(py, "__pydantic_fields_set__"),
                    &fields_set,
                )?;
            }
            "__pydantic_extra__" => {
                object_setattr(&instance, pyo3::intern!(py, "__pydantic_extra__"), &extra)?;
            }
            "__pydantic_private__" => {
                object_setattr(
                    &instance,
                    pyo3::intern!(py, "__pydantic_private__"),
                    &py.None().into_bound(py),
                )?;
            }
            other => {
                return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
                    "HANDLED_BASEMODEL_SLOTS lists '{other}' but hydrate_record_instance has \
                     no initializer for it — add a match arm"
                )));
            }
        }
    }
    Ok(instance)
}

/// One nested reader's share of a fetched row, gathered before it is built.
struct NestedRow<'py> {
    /// Whether the joined row exists: its key is not NULL.
    present: bool,
    /// Whether the foreign key the relation reads is set. A key that does
    /// not allow NULL selects no flag and is always set.
    key_set: bool,
    /// Its columns, under the nested reader's field names.
    fields: Vec<(String, RustValue)>,
    /// The related model's converters, under the same names.
    converters: FieldConverters<'py>,
}

impl NestedRow<'_> {
    /// An empty share, under a nested reader whose `extra` policy is
    /// `extra_allow`.
    fn new(extra_allow: bool) -> Self {
        Self {
            present: false,
            key_set: true,
            fields: Vec::new(),
            converters: FieldConverters {
                extra_allow,
                ..FieldConverters::default()
            },
        }
    }
}

/// Which part of a nested reader's row a result column holds.
#[derive(Debug, PartialEq, Eq)]
enum NestedColumn {
    /// `<i>`: whether the joined row exists.
    Present,
    /// `<i>.key`: whether the nullable foreign key is set.
    KeySet,
    /// `<i>.<j>`: the nested reader's `j`th column.
    Column(usize),
}

/// One entry of a model reader's `__ferro_nested__`.
struct NestedReader<'py> {
    /// The forward relation the nested row is loaded through.
    relation: String,
    /// The reader class the nested row is built as.
    reader: Bound<'py, PyAny>,
    /// That reader's columns, in the order the query projects them.
    columns: Vec<String>,
    /// Whether that reader's `model_config["extra"]` is `"allow"`.
    extra_allow: bool,
}

/// A model reader's nested readers, from its `__ferro_nested__`, in order.
/// Empty for a reader that nests nothing.
///
/// # Errors
/// Any `PyErr` reading the mapping, or an entry that is not a
/// `str → class` pair whose class lists its `dto_columns`.
fn nested_readers<'py>(
    py: Python<'py>,
    record_cls: &Bound<'py, PyAny>,
) -> PyResult<Vec<NestedReader<'py>>> {
    let Some(nested) = record_cls.getattr_opt(pyo3::intern!(py, "__ferro_nested__"))? else {
        return Ok(Vec::new());
    };
    if nested.is_empty()? {
        return Ok(Vec::new());
    }
    nested
        .call_method0(pyo3::intern!(py, "items"))?
        .try_iter()?
        .map(|item| {
            let (relation, reader) = item?.extract::<(String, Bound<'py, PyAny>)>()?;
            let columns = reader
                .getattr(pyo3::intern!(py, "dto_columns"))?
                .extract::<Vec<String>>()?;
            Ok(NestedReader {
                relation,
                extra_allow: extra_allowed(&reader)?,
                reader,
                columns,
            })
        })
        .collect()
}

/// Read a nested reader's result column name: `<i>` is whether the `i`th
/// nested reader's row exists, `<i>.key` whether its foreign key is set and
/// `<i>.<j>` its `j`th column. `None` for any other name, which is one of
/// the reader's own columns.
fn nested_position(name: &str) -> Option<(usize, NestedColumn)> {
    match name.split_once('.') {
        Some((index, "key")) => Some((index.parse().ok()?, NestedColumn::KeySet)),
        Some((index, position)) => Some((
            index.parse().ok()?,
            NestedColumn::Column(position.parse().ok()?),
        )),
        None => Some((name.parse().ok()?, NestedColumn::Present)),
    }
}

/// Write a projected record's decoded column values into `dict`, in the
/// order they arrive, and record them in `fields_set`.
///
/// A model instance, fresh or refreshed, is written by its fetch's
/// [`ColumnPlan`] instead; both convert a value through the same
/// [`FieldConverter::apply`] and reject it with the same message.
fn apply_decoded_fields<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    dict: &Bound<'py, PyDict>,
    fields_set: &Bound<'py, PySet>,
    fields: Vec<(String, RustValue)>,
    py_col_names: &HashMap<String, pyo3::Py<PyString>>,
    converters: &FieldConverters<'py>,
) -> PyResult<()> {
    for (col_name, val) in fields {
        let mut py_val = val.into_py_any(py)?;
        if let Some(converter) = converters.get(&col_name)
            && !py_val.is_none()
        {
            py_val = converter.apply(py_val).map_err(|err| {
                let model = cls
                    .getattr(pyo3::intern!(py, "__name__"))
                    .and_then(|n| n.extract::<String>())
                    .unwrap_or_else(|_| "<model>".to_string());
                conversion_error(&converter.kind, &model, &col_name, &err)
            })?;
        }
        if let Some(py_name) = py_col_names.get(&col_name) {
            let py_name = py_name.bind(py);
            dict.set_item(py_name, py_val)?;
            fields_set.add(py_name)?;
        } else {
            let py_name = pyo3::types::PyString::new(py, &col_name);
            dict.set_item(&py_name, py_val)?;
            fields_set.add(&py_name)?;
        }
    }
    Ok(())
}

/// Refresh a live cached instance from a freshly decoded row (FF-D D1b).
///
/// Overwrites every decoded field and resets `__pydantic_fields_set__` to
/// match a fresh hydration; an unloaded instance is filled through
/// [`fill_unloaded`] and then runs `model_post_init(None)` once, when its
/// class sets `__pydantic_post_init__`. Ferro markers
/// (`__ferro_connection_name`, `__ferro_persisted`) and pydantic
/// extra/private slots are already present on the instance and are left
/// untouched, so a complete instance keeps its private state and runs
/// nothing.
///
/// # Precondition
/// `fields` must be a FULL row decode — every persisted column, not a
/// projected subset. The one current caller (`fetch_filtered` in
/// `src/operations.rs`) decodes `SELECT table.*`, so this
/// holds today. A future caller that passes a partial-column decode would
/// silently corrupt the cached instance: columns absent from `fields` keep
/// their stale `__dict__` values, and `__pydantic_fields_set__` is reset to
/// only the decoded subset, understating which fields are actually set. This
/// function has no way to detect a partial decode from its arguments alone —
/// any partial-refresh caller must be rejected at the call site, not here.
pub fn refresh_model_instance<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    instance: &Bound<'py, PyAny>,
    fields: Vec<(String, RustValue)>,
    plan: &ColumnPlan<'py>,
) -> PyResult<()> {
    let dict_attr = instance.getattr(pyo3::intern!(py, "__dict__"))?;
    let dict = dict_attr.cast::<PyDict>()?;
    let fields_set = PySet::empty(py)?;
    let was_unloaded = dict.contains(UNLOADED_MARKER)?;
    if was_unloaded {
        fill_unloaded(py, dict, &fields_set, fields, plan)?;
    } else {
        plan.write_fields(dict, &fields_set, fields)?;
    }
    object_setattr(
        instance,
        pyo3::intern!(py, "__pydantic_fields_set__"),
        &fields_set,
    )?;
    prune_stale_loaded_relations(py, cls, dict)?;
    if was_unloaded {
        run_post_init(plan.post_init, instance)?;
    }
    Ok(())
}

/// Fill an unloaded instance's `__dict__` from a full row, completing it.
///
/// An unloaded `__dict__` holds the key, then the markers; overwriting it in
/// place would keep the key first. It is rebuilt as
/// [`hydrate_model_instance`] lays one out (the fields in declaration
/// order, then the connection and persisted markers), so a filled instance
/// dumps the same shape as a fetched one (I-2). [`UNLOADED_MARKER`] goes.
/// A row that fails to decode changes nothing.
fn fill_unloaded<'py>(
    py: Python<'py>,
    dict: &Bound<'py, PyDict>,
    fields_set: &Bound<'py, PySet>,
    fields: Vec<(String, RustValue)>,
    plan: &ColumnPlan<'py>,
) -> PyResult<()> {
    // Decoded into a new dict first: a value its converter rejects raises
    // here and leaves the instance unloaded, exactly as it was.
    let filled = PyDict::new(py);
    plan.write_fields(&filled, fields_set, fields)?;
    for (name, value) in dict.iter() {
        if !filled.contains(&name)? && !name.eq(UNLOADED_MARKER)? {
            filled.set_item(name, value)?;
        }
    }
    dict.clear();
    dict.update(filled.as_mapping())
}

/// The refresh rule for loaded relations (#287, ADR-0008): keep each
/// loaded relation iff it is still true.
///
/// After a refresh overwrites the decoded columns, every loaded relation
/// (a `__dict__` entry under a relation field name) is checked against the
/// freshly decoded foreign-key column: the loaded relation survives iff the FK still
/// equals the loaded instance's primary key (a loaded `None` survives
/// iff the FK is still NULL) — so loaded relations accumulate across a session's
/// queries. An unloaded instance cached under the relation follows the same
/// rule. An FK that changed or went NULL drops the entry: the next read
/// finds or builds the instance the new key names (ADR-0063) — never
/// silently wrong.
fn prune_stale_loaded_relations<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    dict: &Bound<'py, pyo3::types::PyDict>,
) -> PyResult<()> {
    let Ok(specs) = cls.getattr(pyo3::intern!(py, "__ferro_relation_specs__")) else {
        return Ok(());
    };
    let Ok(specs) = specs.cast::<pyo3::types::PyDict>() else {
        return Ok(());
    };
    for (relation, spec) in specs.iter() {
        let Some(loaded) = dict.get_item(&relation)? else {
            continue; // unloaded: nothing to check
        };
        let fk_column = spec.getattr(pyo3::intern!(py, "fk_column"))?;
        let new_fk = dict.get_item(&fk_column)?;
        let keep = match (&new_fk, loaded.is_none()) {
            // Loaded `None` stays truthful while the FK stays NULL.
            (Some(fk), true) => fk.is_none(),
            // A live loaded relation survives iff the fresh FK equals its PK.
            // The target class's own primary-key field, not the engine's
            // registration: a key assigned before `connect()` runs this too.
            (Some(fk), false) if !fk.is_none() => {
                let target = spec.getattr(pyo3::intern!(py, "target"))?;
                let pk_field = target.getattr(pyo3::intern!(py, "__ferro_pk__"))?;
                if pk_field.is_none() {
                    return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
                        "loaded relation target '{}' has no primary key; cannot \
                         evaluate the refresh rule",
                        crate::state::model_identity(&target)?
                    )));
                }
                let pk_val = loaded.getattr(pk_field.cast::<pyo3::types::PyString>()?)?;
                fk.eq(pk_val)?
            }
            // FK went NULL under a live loaded relation, or the foreign-key column is
            // missing from the refreshed row (cannot happen on a full-row
            // decode — the refresh precondition): drop, never guess.
            _ => false,
        };
        if !keep {
            dict.del_item(&relation)?;
        }
    }
    Ok(())
}

/// Apply the refresh rule to an instance whose columns Python just replaced.
///
/// `Model.refresh()` without an identity map copies a fetched row into the
/// instance it holds; this runs [`prune_stale_loaded_relations`] on it, the rule a
/// fetch applies when it refreshes an instance in place, so the two agree.
///
/// # Errors
/// Any `PyErr` reading the instance, its class's relation specs or a
/// relation target's registration.
#[pyfunction]
pub fn prune_stale_relations(py: Python<'_>, instance: Bound<'_, PyAny>) -> PyResult<()> {
    let dict_attr = instance.getattr(pyo3::intern!(py, "__dict__"))?;
    let dict = dict_attr.cast::<pyo3::types::PyDict>()?;
    prune_stale_loaded_relations(py, &instance.get_type().into_any(), dict)
}

/// Load a forward-FK relation on a hydrated instance (#286, ADR-0008).
///
/// The loaded-relation contract: the relation field name enters the instance's
/// `__dict__`, shadowing the class-level non-data `ForwardDescriptor`, so
/// access is a plain attribute returning the complete related instance —
/// no await, no query. `value: None` is a *loaded* `None` (a nullable FK
/// with no target). `value` may also be an unloaded instance, for an include
/// whose key matched no row (ADR-0063). An instance with no entry under the
/// relation name reads the relation through the descriptor on first access.
pub fn set_loaded_relation<'py>(
    py: Python<'py>,
    instance: &Bound<'py, PyAny>,
    relation: &str,
    value: Option<&Bound<'py, PyAny>>,
) -> PyResult<()> {
    let dict_attr = instance.getattr(pyo3::intern!(py, "__dict__"))?;
    let dict = dict_attr.cast::<pyo3::types::PyDict>()?;
    match value {
        Some(obj) => dict.set_item(relation, obj)?,
        None => dict.set_item(relation, py.None())?,
    }
    Ok(())
}

/// Diff a class's `__slots__` against [`HANDLED_BASEMODEL_SLOTS`].
///
/// # Errors
/// Returns a `PyErr` naming every unknown slot and the running pydantic
/// version when the class declares a slot the hydrator does not initialize.
fn verify_slots_handled(cls: &Bound<'_, PyAny>) -> PyResult<()> {
    let py = cls.py();
    let slots: Vec<String> = cls.getattr(pyo3::intern!(py, "__slots__"))?.extract()?;
    let unknown: Vec<&str> = slots
        .iter()
        .map(String::as_str)
        .filter(|slot| !HANDLED_BASEMODEL_SLOTS.contains(slot))
        .collect();
    if unknown.is_empty() {
        return Ok(());
    }
    let version = py
        .import("pydantic")
        .and_then(|m| m.getattr("VERSION"))
        .and_then(|v| v.extract::<String>())
        .unwrap_or_else(|_| "unknown".to_string());
    Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
        "ferro's zero-copy hydration does not know how to initialize pydantic BaseModel \
         slot(s) {unknown:?} (pydantic {version}). This ferro build supports: \
         {HANDLED_BASEMODEL_SLOTS:?}. Your pydantic version is likely newer than this \
         ferro build supports — pin pydantic to a supported minor or upgrade ferro."
    )))
}

/// Import-time hydration ABI guard (FF-G G1): refuse to load `_core` when
/// pydantic's `BaseModel.__slots__` contains a slot the hydrator would leave
/// uninitialized — a loud startup error instead of silent breakage on the
/// next pydantic minor.
///
/// # Errors
/// Returns a `PyErr` if pydantic cannot be imported or declares an unknown slot.
pub(crate) fn verify_pydantic_slot_abi(py: Python<'_>) -> PyResult<()> {
    let base_model = py.import("pydantic")?.getattr("BaseModel")?;
    verify_slots_handled(&base_model)
}

/// Test-only: run the hydration ABI diff against an arbitrary class.
///
/// # Errors
/// Returns a `PyErr` when the class declares a slot the hydrator does not handle.
#[pyfunction]
pub fn _verify_hydration_abi_for_test(cls: Bound<'_, PyAny>) -> PyResult<()> {
    verify_slots_handled(&cls)
}

#[cfg(test)]
mod tests {
    use super::{NestedColumn, misfit_column, nested_position};

    #[test]
    fn a_row_fits_its_plan_only_with_the_same_columns_in_the_same_order() {
        let plan = ["id", "ref", "name"];
        assert_eq!(misfit_column(plan, ["id", "ref", "name"]), None);
        assert_eq!(misfit_column(plan, ["id", "name", "ref"]), Some("name"));
        assert_eq!(misfit_column(plan, ["id", "ref"]), Some("name"));
        assert_eq!(misfit_column(plan, ["id", "ref", "name", "x"]), Some("x"));
        assert_eq!(misfit_column([], []), None);
    }

    #[test]
    fn a_nested_name_reads_as_its_positions_and_any_other_as_the_readers_own() {
        assert_eq!(nested_position("0"), Some((0, NestedColumn::Present)));
        assert_eq!(nested_position("1.12"), Some((1, NestedColumn::Column(12))));
        assert_eq!(nested_position("2.key"), Some((2, NestedColumn::KeySet)));
        assert_eq!(nested_position("key"), None);
        assert_eq!(nested_position("title"), None);
        assert_eq!(nested_position("0.title"), None);
        assert_eq!(nested_position("author.0"), None);
    }
}
