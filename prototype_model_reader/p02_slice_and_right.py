"""Q2 and Q3: the slice itself, its SQL, and its dump against the full row's, column by column."""

import asyncio
import warnings

from shared import RUNS, Article, article, connect, tap

import ferro
from ferro.raw import execute, fetch_all


def dump(fn):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            value = fn()
        except Exception as error:  # noqa: BLE001
            return f"RAISES {type(error).__name__}: {str(error).splitlines()[0][:70]}", ""
    return value, (" +warning" if caught else "")


async def main():
    backend = await connect()
    sql = tap()
    async with ferro.engines.session():
        built = article()
        await built.save()
        pk = built.id
        # A stored value longer than the field's max_length=5.
        await execute(f"UPDATE article SET title = 'much longer than five' WHERE id = {pk}")
    print(f"== backend: {backend}; validator runs while building: {RUNS['after_validator']}")
    RUNS.clear()

    print("\n== Q2 spellings")
    for label, make in (
        ("Article.slice(Article.avatar)", lambda: Article.slice(Article.avatar)),
        ("Article.slice(lambda article: (article.id, article.avatar))",
         lambda: Article.slice(lambda article: (article.id, article.avatar))),
        ('Article.slice("id", "avatar")', lambda: Article.slice("id", "avatar")),
    ):
        try:
            cls = make()
            print(f"{label}\n   -> {cls.__name__} of={cls.__ferro_of__.__name__} "
                  f"columns={cls.__ferro_reader_columns__} mro={[c.__name__ for c in cls.__mro__[:3]]}")
        except Exception as error:  # noqa: BLE001
            print(f"{label}\n   -> {type(error).__name__}: {error}")

    Read = Article.slice(lambda article: (article.id, article.avatar, article.title))
    print("\n== Q2 field definitions carried from the model")
    for name in Read.model_fields:
        print(f"   {name}: slice={Read.model_fields[name]!r}")
        print(f"   {' ' * len(name)}  model={Article.model_fields[name]!r}")

    print("\n== Q2 SQL: full row, then the slice")
    sql.lines.clear()
    async with ferro.engines.session():
        full = await Article.get(pk)
    print("   full :", sql.lines[-1])
    sql.lines.clear()
    async with ferro.engines.session():
        row = await Read.get(pk)
        rows = await Read.where(lambda article: article.views > 1).all()
    for line in sql.lines:
        print("   slice:", line)
    async with ferro.engines.session():
        print("   .all.sql():", await Read.where(lambda article: article.views > 1).all.sql())
    print("   type:", type(row).__name__, "| isinstance ModelReader:", isinstance(row, ferro.ModelReader),
          "| isinstance Model:", isinstance(row, ferro.Model))
    print("   __dict__:", row.__dict__)
    print("   __pydantic_extra__:", row.__pydantic_extra__, "| fields_set:", sorted(row.__pydantic_fields_set__))
    print("   where().all() ->", [type(r).__name__ for r in rows], "| filter on a column outside the slice works")
    print("   validator runs during the fetches above:", RUNS["after_validator"])

    print("\n== Q3 column by column: slice row dump vs full row dump(include=)")
    async with ferro.engines.session():
        stored = (await fetch_all(f"SELECT * FROM article WHERE id = {pk}"))[0]
    print(f"{'column':8} | {'stored (raw)':38} | {'full row holds':12} | {'slice holds':12} | "
          f"{'full dump(include)':34} | {'slice dump':34} | verdict")
    for column in Article.model_fields:
        if column in ("id", "author_id"):
            continue
        want, w1 = dump(lambda: full.model_dump(mode="json", include={column})[column])
        try:
            One = Article.slice(lambda article, c=column: (article.id, getattr(article, c)))
            async with ferro.engines.session():
                one = await One.get(pk)
            held = type(one.__dict__[column]).__name__
            got, w2 = dump(lambda: one.model_dump(mode="json")[column])
        except Exception as error:  # noqa: BLE001
            held, got, w2 = "-", f"REFUSED/RAISED {type(error).__name__}: {str(error)[:60]}", ""
        verdict = "EQUAL" if want == got else "DIFFER"
        raw = stored[column] if isinstance(stored, dict) else getattr(stored, column, "?")
        print(f"{column:8} | {str(raw)[:38]!s:38} | {type(full.__dict__[column]).__name__:12} | {held:12} | "
              f"{str(want)[:34] + w1:34} | {str(got)[:34] + w2:34} | {verdict}")
    print("   validator runs during Q3:", RUNS["after_validator"])

    print("\n== Q3 all columns in one slice")
    names = [c for c in Article.model_fields]
    Whole = Article.slice(*names)
    async with ferro.engines.session():
        whole = await Whole.get(pk)
    a, w1 = dump(lambda: whole.model_dump(mode="json"))
    b, w2 = dump(lambda: full.model_dump(mode="json"))
    print("   equal to full.model_dump(mode='json'):", a == b, w1, w2)
    print("   key order equal:", isinstance(a, dict) and isinstance(b, dict) and list(a) == list(b))
    a, _ = dump(lambda: whole.model_dump_json())
    b, _ = dump(lambda: full.model_dump_json())
    print("   model_dump_json equal:", a == b)


asyncio.run(main())
