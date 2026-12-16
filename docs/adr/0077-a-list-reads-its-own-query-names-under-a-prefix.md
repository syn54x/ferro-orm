# A list reads its own query names under a prefix

```text
GET /articles?filter[author_id]=1&filter[is_draft]=false&sort=-title&page[limit]=20&page[after]=eyJ...&region=east
  filter[auther_id]=1  -> 422 unknown-query-parameter, naming the names the list reads
  author_id=1          -> 422, "Send it as filter[author_id]"
  region=east          -> the app's; Ferro never looks at it
```

A list route refuses a query parameter it does not read, so a misspelt filter fails loudly instead of answering every row. Before this decision a filter was the column's bare name (`?author_id=1`, settled in #863), so a list could not tell a misspelt filter from a name the app's own code reads, and it accepted the names the route's dependencies declared, read by hand from each framework's dependency graph. Three review rounds in a row found a construct that reader missed (app-level dependencies, `APIKeyQuery`, FastAPI query parameter models), and a check that reads `request.query_params` itself can never be seen by it. A list now reads its own names under a prefix: `filter[<column>]` for each column `filters=` lists, `page[limit]` (1 to 100, default 50), `page[after]` and a bare `sort`. Every other bare name is the app's and Ferro never looks at it, so it reads no dependency graph and no startup check compares the app's names with its own. A list claims every name that holds a bracket, and refuses one it does not read (`filtr[author_id]`, `page[size]`, `filter[title]` for a column `filters=` leaves out, `ids[]`) with the unknown-query-parameter 422 naming the fix: rename the app's parameter without brackets. A dependency that reads `sort` or a bracketed name of the list, as the same type, reads the same value.

Ruled out, each for a reason that holds on its own:

- Keep reading the dependency graph: it would be the fourth patch, and a check reading `request.query_params` stays invisible.
- Read the route's OpenAPI: a route or parameter hidden from the docs, or a Litestar app with docs off, would refuse to start.
- Generate the operation with hiding forced off: it leans on framework internals and still misses a hidden parameter.
- FastAPI `extra="forbid"` on the filters: it validates every remaining query name, the dependencies' included, and Litestar has no equivalent.
- Drop the refusal: a misspelt filter would answer the whole list.
- A `strict=` switch, or "did you mean" matching: a switch or a guess.
- Route every query name through `context=`: FastAPI app-level dependencies and `request.query_params` readers stay invisible.
- The app lists its own names (`app_query=[...]`): the runner-up. It keeps bare names, but every name a dependency reads is written in two places.

Decided 2026-12-15 (Taylor) in #1181, after a prototype of the URLs on FastAPI and Litestar. Supersedes the point settled in #863 that a list's query parameter is a column name.

Consequences:

- A list also claims the bare names a client would send by habit: each filter column, `limit` and `after`. `?author_id=1` answers the unknown-query-parameter 422 with `Send it as filter[author_id]`, rather than every row, and a pager sending `after=` does not get page 1 forever. The cost: on a list route `limit`, `after` and the filter column names cannot be the app's bare names. Every other bare name stays the app's.
- A filter column may be named `sort`, `limit` or `after`: it is `filter[sort]`, so nothing clashes, and bare `sort` stays the sort.
- A dependency that reads one of the list's names as another type fails loudly in each framework's own way, with no Ferro check: FastAPI answers each request that sends the name with the dependency's 422, and Litestar refuses to start with its `ImproperlyConfiguredException` as it builds the OpenAPI document (or answers each such request with the dependency's 400 when OpenAPI is off).
- Each handler argument is named `ferro_...` (`ferro_page_limit`), since Litestar hands two arguments of one name one value, and a dependency reading bare `author_id` would otherwise get the value of `filter[author_id]`. Litestar keys its 400 by the argument, so each Litestar list handler carries its own handler of its 400, the route's closest layer, which renames each `extra` entry's `key` to the parameter the client sent (`page[limit]`) and hands the error to the handler the app's own layers pick for it. FastAPI's 422 names it in `loc` already.
- The invalid-cursor `detail` names `page[after]`. `Resource.page` keeps its Python arguments (`filters`, `limit`, `after`) and its own unknown-filter `detail`, so a hand-written route is unchanged.
- Each framework documents one `in: query` parameter per name, with the bracket in the name; Ferro does not rewrite the document into one `deepObject` parameter.
- The URL change is a hard break: a client that still sends `?author_id=1&limit=2` gets the 422 naming each new spelling.
