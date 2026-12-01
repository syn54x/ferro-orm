# A relation is never inherited

```python
class Veteran(Player):
    team: Relation[Team] = Forward("team_id")
    tags: Relation[list[Tag]] = ManyToMany(through="veteran_tags")
```

A subclass of a model is a second table with every inherited column. It inherits no relation: a relation belongs to the class whose body declares it, and a subclass declares each one again, a many-to-many with a join table of its own. A class that would inherit a relation from a model or from a mixin without declaring it is refused at class definition, with the lines to add. A reverse relation on a model base cannot be declared again as it is written, because no column points at the subclass's table, so that refusal says what to do in words. The subclass may declare a reverse relation of its own under the name, over a column that points at it.

The relation's name is free in the subclass. A body that declares it, as a relation or as a column (`team: str = "x"`), has inherited nothing: the class is defined, and nothing of the base's relation acts on the subclass's `team`. The rule is one reading of the resolution order: a name belongs to the nearest class whose body declares it, the class being defined first, and it is an inherited relation only when that nearest declaration is a relation on a base. So `class Rookie(Veteran): pass` under that `Veteran` inherits the column `team` and is defined, and of two bases the first in the resolution order owns the name.

Decided 2026-11-30 (Taylor): "Refuse". The mixin case was added by proxy in the same decision. The free name was added by proxy the same day, when review of the build found that "declares it again" read two ways.

Rejected alternative:

- **Rebuild the parent's relations for the subclass.** A forward relation could be rebuilt with no schema change. A reverse relation could not, since nothing points at the subclass. A many-to-many would need a join table under a name nobody wrote, where a join table is named by its `through=` alone, and a project that already had such a subclass would get a new table in its next migration. Two of the three kinds end in a refusal either way, so one rule covers all three.

Consequences:

- Before this, the subclass was defined and failed on use: a forward relation raised `KeyError`, and a reverse or a many-to-many read or wrote the parent table's rows.
- `inherited_relation_refusal` in `ferro.relations` raises every case, swept in `tests/test_declaration_fixes.py`.
- Python inheritance still hands a subclass the attributes a base's relation is made of: its descriptor, the placeholder before relations resolve, and the assignment hook. One reading, `own_relation` in `ferro.relations.descriptors`, says whether a relation acts for a class, by that class's own relation records, and each of those attributes asks it for a class read and for an instance read. On a subclass that declares the name as a column, the read falls through to the column: its value, or `InstanceNotLoaded` on an unloaded instance. `tests/test_relation_inheritance.py` holds such a column to a control model with no relation-holding base, at every entry.
- No DDL changes: the subclass's columns, foreign keys and indexes are what they were.
