# 014: The OpenAPI description of a route that reads `DataTablesParams`

This is the record of how `DATATABLES_OPENAPI_RESPONSES` and `DATATABLES_OPENAPI_REQUEST` describe the adapter's route
(issue #295, found in the first adoption, #236). The requirement is PRD-A13. Nothing here is a requirement.

## The problem

`parse_datatables_request` reads the raw `Request` (PRD-A9), so FastAPI sees no body parameter on the route. Its OpenAPI
document then shows no request body and no 422. The 422 the dependency sends is `{"detail": {"message": ...,
"draw": ...}}`, an object, not FastAPI's default `HTTPValidationError`, a list. A client generated from the document, or
a committed snapshot of it, gets a missing contract for the request and the error path.

## What was decided, and by whom

- The answers are documented through a mapping a route passes as `responses=` (owner, 2026-11-29; name
  `DATATABLES_OPENAPI_RESPONSES`). The 200 is `DTResponse`, which under a route annotated `-> dict[str, Any]`, as the
  README writes it, replaces FastAPI's untyped object. The 422's `detail` is the typed dict the dependency builds it
  from, so the documented shape and the sent one have one source; the 400's `detail` is its text. Their components are named
  `DataTablesMalformedRequest`, `DataTablesMalformedRequestDetail` and `DataTablesDisconnected` (owner, 2026-11-29):
  FastAPI names a component after its class, and a client generator turns the name into a type name.
- The request is documented too, through a mapping passed as `openapi_extra=` (owner, 2026-11-29, on the
  recommendation below; name `DATATABLES_OPENAPI_REQUEST`). FastAPI's own documentation gives `openapi_extra` for a
  route that reads the raw request.
  - The JSON body is `DTParams`' own schema, field by field.
  - A form, urlencoded or multipart, is an object of text fields with a description of DataTables' bracketed keys.
  - The query string is named in the description only.
- Responses only was the first proposal. The owner asked whether that was the best available and what other projects
  do; the answers are below.

## What others do, and what OpenAPI allows (READ 2026-11-29)

- The DataTables server libraries looked at (the PHP and Laravel servers, django-rest-framework-datatables, the
  Express tutorials) publish no OpenAPI description of the request. No ready-made schema was found.
- OpenAPI 3.2.0, the current release, says of `deepObject`: "The representation of array or object properties is not
  defined". DataTables' form keys (`columns[0][search][value]`) are exactly that. A swagger-js maintainer called nested
  `deepObject` deliberately out of scope (OAI/OpenAPI-Specification#1706), and Swagger UI encodes `deepObject` fields
  of a form body wrongly (swagger-api/swagger-ui#7734). A typed form schema would describe a request no client sends,
  so the form stays untyped: permissive, never false.
- OpenAPI 3.1, which FastAPI writes, has no parameter for a whole query string (3.2 adds `in: querystring`), so a GET
  route gets no request description.

## The schema holds no reference

`openapi_extra` is merged into the operation as it is and cannot add components. `DTParams`' schema refers to its
`$defs`, and a `#/$defs/...` pointer inside an operation resolves against the document's root, where there is none.
So every reference is inlined. The one recursion, a SearchBuilder group inside a group (`BuilderGroup` → `SearchNode`
→ `BuilderGroup`), is cut at its second occurrence into an untyped object with a description: `DTParams` sets no depth
limit, so no fixed depth would be true. An embedded `$id`, which JSON Schema 2020-12 allows for a self-contained
schema, was not used: support for it in OpenAPI tools varies (INFERRED, not measured), and the inlined form needs none.
The test walks the whole document and fails on any reference that does not resolve.
