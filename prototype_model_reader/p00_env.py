import os
import sys

import pydantic
from pydantic import Base64Bytes

import ferro
from ferro import Field, Model

print(sys.version.split()[0], "pydantic", pydantic.VERSION, ferro.__file__)
print("FERRO_POSTGRES_URL set:", bool(os.environ.get("FERRO_POSTGRES_URL")))


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    avatar: Base64Bytes
    title: str = "x"


for n in ("avatar", "title", "id"):
    try:
        print(n, repr(getattr(Article, n)))
    except Exception as e:
        print(n, type(e).__name__, e)
print(repr(Article.model_fields["avatar"]))
print(type(Field(max_length=3)))
for mod in ("fastapi", "litestar", "httpx"):
    m = __import__(mod)
    print(mod, getattr(m, "__version__", "?"))
