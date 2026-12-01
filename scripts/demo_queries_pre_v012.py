# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pydantic>=2.12",
#     "ferro-orm",
#     "rich",
# ]
#
# [tool.uv.sources]
# ferro-orm = { path = "..", editable = true }
# ///
"""Ferro query demo for releases before v0.12 (operator predicates, ambient routing).

Run: uv run scripts/demo_queries_pre_v012.py
"""

import os
from datetime import datetime, timezone
from typing import Annotated

from pydantic import Field as PydanticField
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax

from ferro import (
    FerroField,
    Forward,
    ManyToMany,
    Model,
    Relation,
    Reverse,
    connect,
    transaction,
)

console = Console()


def show_step(title: str, code: str):
    """Utility to display a code snippet and its title."""
    console.print(f"\n[bold blue]>>> {title}[/bold blue]")
    syntax = Syntax(code, "python", theme="monokai", line_numbers=False)
    console.print(Panel(syntax, expand=False, border_style="dim"))


class Category(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    name: str
    products: Relation[list["Product"]] = Reverse("category_id")


class Product(Model):
    id: Annotated[int | None, FerroField(primary_key=True, autoincrement=True)] = None
    name: Annotated[str, FerroField(index=True)]
    price: float
    category_id: Annotated[int, FerroField(foreign_key=Category, on_delete="CASCADE")]
    category: Relation[Category] = Forward("category_id")
    in_stock: bool
    sku: Annotated[str | None, FerroField(unique=True)] = None
    created_at: datetime = PydanticField(
        default_factory=lambda: datetime.now(timezone.utc)
    )


class Actor(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    name: str
    movies: Relation[list["Movie"]] = ManyToMany(through="actor_movies")


class Movie(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    title: str
    actors: Relation[list[Actor]] = Reverse("movies")


async def run_demo():
    db_file = "demo_pre_v012.db"
    if os.path.exists(db_file):
        os.remove(db_file)

    console.print(
        Panel.fit(
            "[bold green]🚀 Ferro ORM Demo (pre-v0.12 patterns)[/bold green]",
            border_style="bold green",
        )
    )

    console.print(f"🚀 Connecting to Ferro Engine ({db_file})...")
    await connect(f"sqlite:{db_file}?mode=rwc", auto_migrate=True)

    console.print("📦 Seeding initial data...")

    electronics = await Category.create(name="Electronics")
    appliances = await Category.create(name="Appliances")
    furniture = await Category.create(name="Furniture")

    data = [
        ("Laptop", 1200.0, electronics, True, "LPT-001"),
        ("Smartphone", 800.0, electronics, True, "PHN-001"),
        ("Headphones", 150.0, electronics, True, "HDP-001"),
        ("Monitor", 300.0, electronics, False, "MON-001"),
        ("Coffee Maker", 80.0, appliances, True, "COF-001"),
        ("Toaster", 30.0, appliances, True, "TST-001"),
        ("Desk Chair", 250.0, furniture, True, "CHR-001"),
        ("Bookshelf", 120.0, furniture, True, "BSH-001"),
        ("Mechanical Keyboard", 120.0, electronics, True, "KBD-001"),
        ("Gaming Mouse", 60.0, electronics, True, "MSE-001"),
    ]

    for name, price, cat, stock, sku in data:
        await Product(
            name=name, price=price, category_id=cat.id, in_stock=stock, sku=sku
        ).save()

    console.print("\n[bold yellow]--- 🔍 Running Fluent Queries ---[/bold yellow]")

    show_step(
        "Filter by Relationship ID",
        "results = await Product.where(Product.category_id == electronics.id).all()",
    )
    electronics_products = await Product.where(
        Product.category_id == electronics.id
    ).all()
    console.print(
        f"✅ Found [bold green]{len(electronics_products)}[/bold green] Electronics products."
    )

    show_step(
        "Range Queries (>=)",
        "expensive = await Product.where(Product.price >= 500).all()",
    )
    expensive = await Product.where(Product.price >= 500).all()
    console.print(
        f"💰 Expensive items (>= 500): [cyan]{[p.name for p in expensive]}[/cyan]"
    )

    show_step(
        "Pagination & Ordering",
        'ordered = await Product.select().order_by(Product.price, "desc").limit(3).all()',
    )
    top_3 = await Product.select().order_by(Product.price, "desc").limit(3).all()
    for p in top_3:
        console.print(f"🔝 [cyan]{p.name}[/cyan]: ${p.price}")

    console.print("\n[bold yellow]--- 🔗 Relationship Features ---[/bold yellow]")

    show_step(
        "Lazy Loading (Forward)",
        'laptop = await Product.where(Product.name == "Laptop").first()\n'
        "category = await laptop.category.load()  # Fetched on demand",
    )
    laptop = await Product.where(Product.name == "Laptop").first()
    category = await laptop.category.load()
    console.print(f"💻 Laptop Category: [bold green]{category.name}[/bold green]")

    show_step(
        "Reverse Lookup (Zero-Boilerplate)",
        'cat = await Category.where(Category.name == "Appliances").first()\n'
        "products = await cat.products.all()  # .products returns a Query object!",
    )
    app_cat = await Category.where(Category.name == "Appliances").first()
    app_products = await app_cat.products.all()
    console.print(f"🏠 Appliances found: [cyan]{[p.name for p in app_products]}[/cyan]")

    show_step(
        "Reverse Lookup with Filtering",
        "electronics_in_stock = await electronics.products.where(Product.in_stock == True).all()",
    )
    stock_electronics = await electronics.products.where(Product.in_stock == True).all()  # noqa: E712
    console.print(
        f"📱 In-stock Electronics: [bold green]{len(stock_electronics)}[/bold green]"
    )

    console.print("\n[bold yellow]--- 🤝 Many-to-Many Relationships ---[/bold yellow]")

    show_step(
        "M2M Setup & Mutation",
        'keanu = await Actor.create(name="Keanu Reeves")\n'
        'laurence = await Actor.create(name="Laurence Fishburne")\n'
        'matrix = await Movie.create(title="The Matrix")\n'
        "await keanu.movies.add(matrix)\n"
        "await laurence.movies.add(matrix)",
    )

    keanu = await Actor.create(name="Keanu Reeves")
    laurence = await Actor.create(name="Laurence Fishburne")
    matrix = await Movie.create(title="The Matrix")

    await keanu.movies.add(matrix)
    await laurence.movies.add(matrix)

    show_step(
        "M2M Querying (Bi-directional)",
        "keanu_movies = await keanu.movies.all()\n"
        "matrix_actors = await matrix.actors.all()",
    )

    keanu_movies = await keanu.movies.all()
    matrix_actors = await matrix.actors.all()

    console.print(f"🎬 Keanu's Movies: [cyan]{[m.title for m in keanu_movies]}[/cyan]")
    console.print(f"👥 Matrix Actors: [cyan]{[a.name for a in matrix_actors]}[/cyan]")

    console.print("\n[bold yellow]--- ⚛️ Transaction Support ---[/bold yellow]")

    show_step(
        "Atomic Transaction",
        "async with transaction():\n"
        '    new_cat = await Category.create(name="Gaming")\n'
        '    await Product.create(name="RTX 5090", category_id=new_cat.id, ...)',
    )

    async with transaction():
        new_cat = await Category.create(name="Gaming")
        await Product.create(
            name="RTX 5090",
            price=1999.99,
            category_id=new_cat.id,
            in_stock=True,
            sku="GPU-5090",
        )

    gpu = await Product.where(Product.name == "RTX 5090").first()
    gpu_cat = await gpu.category.load()
    console.print(
        f"✅ Transaction Committed: [bold green]{gpu.name}[/bold green] in "
        f"[bold green]{gpu_cat.name}[/bold green]"
    )

    console.print("\n[bold yellow]--- 🔄 Instance Refreshing ---[/bold yellow]")
    show_step(
        "Refreshing an instance",
        "await Product.where(Product.id == laptop.id).update(price=50.0)\n"
        "await laptop.refresh()",
    )

    await Product.where(Product.id == laptop.id).update(price=50.0)
    await laptop.refresh()
    console.print(
        f"🔄 Laptop price after refresh: [bold green]${laptop.price}[/bold green]"
    )

    console.print("\n[bold green]🏁 Demo Complete![/bold green]")


if __name__ == "__main__":
    import asyncio

    asyncio.run(run_demo())
