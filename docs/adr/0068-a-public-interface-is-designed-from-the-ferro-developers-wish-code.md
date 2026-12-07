# 0068: A public interface is designed from the Ferro developer's wish code

## Status

Accepted (2026-12-07).

## Context

Ferro's public interfaces were judged by what the implementation made easy.
The DTO design of Epic #1074 went through several rounds that way and
settled only once it was measured against the code a Pydantic and FastAPI
user would write unprompted: `body: ArticleCreate`, not
`Annotated[InputData[Article], body(article_create)]`.

## Decision

Every public interface is designed for one user, the Ferro developer,
described in `docs/solutions/patterns/ferro-developer.md`. Before proposals
are compared, the 5 to 10 lines that developer would wish to write are
written down, and each proposal is measured by its distance from them. The
page's "What they assume" list records what a Pydantic or framework user
expects; each entry is honoured or refused loudly, and the list grows with
the decisions that touch it.

## Considered

- Designing from the implementation, the practice before this record: it
  produced interfaces correct inside and foreign to callers.
- No written user, each designer picturing their own: the picture changes
  between sessions and agents.
- Recording each assumption as its own ADR: an ADR is never edited, and the
  list grows; each entry already cites the record that decided it.

## Consequences

A public-API change carries its wish code in its grill, spec or Ticket
contract, and a review reads it against the persona page. Changing who the
Ferro developer is supersedes this record.
