# A reverse relation is a sub-route, never nested in a read DTO

```text
GET /teams/3/players     the Players resource's page, team_id fixed to 3
GET /teams/3             TeamRead, with no players list inside it
```

A client reading a team often wants its players. The REST router serves a reverse relation as a sub-route on the parent (`children=`), which is the child resource's own page with the parent's key fixed, so the players keep their own read DTO, filters, sort, page cursor and scope. A read DTO nests only a forward relation, one level deep, in the parent's one statement, as a display card. Nested reverse lists, as Django REST Framework's nested serializers offer, lost: with no prefetch each parent row costs one query, the list has no paging, and the nested rows would be read under the parent's rules rather than their own. Nested writes are out for the same reasons; a hand-written route over the resource methods inside one `transaction()` does them.

`children=` is an option of the parent's router and names the child's router: `FastAPIRouter(teams, children={"players": players_router})`. The sub-route sits in the parent's router, so the parent's checks run, and it carries the child router's checks and context, so `require_coach` on `players_router` guards `GET /teams/3/players` as it guards `GET /players`. A many-to-many relation listed there gets its membership routes the same way. Declaring `children=` on the parent resource lost: once access checks moved to the framework routers (ADR-0073), a sub-route served from the parent's router would skip every check on the child's router, with no warning.

Decided 2026-11-07 (Taylor) in #865 of map #843, and reaffirmed 2026-12-10: a related model with its own access rules gets its own router. On 2026-12-10 Taylor moved `children=` from the resource to the router, superseding where #865 decision 3 declared it.
