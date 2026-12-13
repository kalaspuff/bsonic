# Web applications

How a web application puts bsonic to work: a client for the whole process, models that serialize to
JSON and GraphQL, list endpoints whose filters and sort orders come from the request, and pages.
The examples use [FastAPI](https://fastapi.tiangolo.com) and [Strawberry](https://strawberry.rocks);
the ideas carry over to any ASGI framework.

The blocks of this page that use FastAPI are not run by CI (it is not a dependency of bsonic); the
ones with bsonic's own parts and Strawberry's are, on the in-memory MongoDB. Install what you use
yourself: `uv add fastapi 'bsonic[pydantic,strawberry]'`.

The models of the page:

<!-- check -->
```python
from datetime import datetime
from typing import Annotated

import bsonic
from bsonic import Attr, field
from pydantic import BaseModel, Field


class Author(bsonic.PydanticModel, collection="authors"):
    name: Annotated[str, bsonic.Unique()] = Field(min_length=1)
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None


class Post(bsonic.PydanticModel, collection="posts"):
    title: str = Field(min_length=1)
    author_id: bsonic.ObjectId
    views: int = Field(default=0, ge=0)
    tags: list[str] = Field(default_factory=list)
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None


class Article(bsonic.Model, collection="articles"):
    title: Attr[str] = field(min_length=1)
    author: Attr[str]
    views: Attr[int] = field(default=0, ge=0)
    created_at: Attr[datetime] = bsonic.created_at()


class PostIn(BaseModel):  # what a request may set: no id, no created_at
    title: str = Field(min_length=1)
    author_id: bsonic.ObjectId
    tags: list[str] = Field(default_factory=list)
```

## One client per process

`bsonic.Client` holds the connection pool and the background monitoring of the deployment: make one
for the process, keep it for its life, and close it at shutdown. Creating it sends nothing, so the
lifespan can create it before the server accepts requests; the first operation waits for a server
(`server_selection_timeout`, 30 s). FastAPI's lifespan is the place; the client goes on
`app.state`, and a dependency hands it to handlers:

```python
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request

import bsonic


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    async with bsonic.Client(os.environ["MONGODB_URI"]) as client:  # closed at shutdown
        await client.ensure_indexes(Author, Post)  # or in a deployment step: see Deployment
        app.state.client = client
        yield


app = FastAPI(lifespan=lifespan)


def get_client(request: Request) -> bsonic.Client:
    client: bsonic.Client = request.app.state.client
    return client


@app.get("/posts/{post_id}", response_model=Post)
async def read_post(post_id: bsonic.ObjectId, client: Annotated[bsonic.Client, Depends(get_client)]) -> Post:
    post = await Post.get(client, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="no such post")
    return post
```

Passing the client explicitly is the primary form of bsonic's API, and the one to prefer where an
application has more than one client. When it has one, a default client saves the dependency in
every handler, service and repository: call `bsonic.set_default_client(client)` in the lifespan, and
clear it before the client closes ([without passing the
client](repositories.md#without-passing-the-client)):

```python
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    async with bsonic.Client(os.environ["MONGODB_URI"]) as client:
        bsonic.set_default_client(client)  # any task, thread or event loop of the process
        try:
            yield
        finally:
            bsonic.set_default_client(None)  # no call uses a closing client


@app.get("/posts/{post_id}", response_model=Post)
async def read_post(post_id: bsonic.ObjectId) -> Post:
    post = await Post.get(post_id)  # through the default client
    if post is None:
        raise HTTPException(status_code=404, detail="no such post")
    return post
```

A `with bsonic.use(client):` block in the lifespan does **not** reach the handlers: `use()` is a
context variable, a request runs in a task of its own, and a task sees the blocks that were open
when it was created. Either use the process-wide default, or open the block per request, as a
middleware does (which also lets each request choose its client, for example one per tenant that
has its own deployment):

```python
@app.middleware("http")
async def current_client(request: Request, call_next):
    with bsonic.use(request.app.state.client):
        return await call_next(request)
```

Handlers that run a transaction, a batch or a query of a collection of dicts need the client
itself: `bsonic.current_client()` returns the one of the innermost block, else the default.

### Trying it without a server

To run the service on a machine without MongoDB (a first try, a demo, a laptop on a train), make
the lifespan's client one of the in-memory MongoDB when no connection string is set.
`bsonic.testing.memory_client()` is part of the package, not only of its tests, and returns a
`bsonic.Client` like any other:

```python
import bsonic.testing


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    uri = os.environ.get("MONGODB_URI")
    client = bsonic.Client(uri) if uri else bsonic.testing.memory_client(default_database="blog")
    async with client:
        await client.ensure_indexes(Author, Post)
        app.state.client = client
        yield
```

The in-memory MongoDB answers as a MongoDB 8.0 replica set (7.0 with `server_version="7.0"`), so
transactions and change streams work. Its limits are those of a process: nothing is kept when it
stops, and each process (each worker of `uvicorn --workers 4`) has a deployment of its own. What it
does not implement (`$text` search, `near()`, collations; [the list](testing.md#what-it-refuses))
it refuses with `bsonic.UnsupportedFeatureError`. The next step is a server on the same machine:
a single-node replica set (`mongod --replSet rs0 --dbpath data`, then `rs.initiate()` in
`mongosh`) has transactions and change streams too, which a standalone `mongod` has not.

## Models in responses

A [`bsonic.PydanticModel`](pydantic.md) is a pydantic model, so FastAPI validates and serializes it
as any other: use it as the `response_model` or the return type. Its values come out as JSON the
usual pydantic way: a `bsonic.ObjectId` is its 24 hexadecimal digits (and validates back from
them, so it works as a path parameter), a `datetime` is ISO 8601 text, and a `Decimal` follows
pydantic's setting. `model_dump()` gives Python values, `model_dump(mode="json")` JSON-ready
ones, and `model_dump_json()` the text:

<!-- check-setup
author = await Author.create(client, name="Ada")
post = await Post.create(client, title="Hello", author_id=author.id)
bsonic.set_default_client(client)  # for the calls of the blocks below that pass no client
-->
<!-- check -->
```python
post.model_dump()  # {"id": ObjectId(...), "title": "Hello", ..., "created_at": datetime(...)}
post.model_dump(mode="json")  # {"id": "6b14...", ..., "created_at": "2026-12-05T13:53:58.853000Z"}
post.model_dump(mode="json", exclude={"author_id"})  # leave out what a client may not see
```

Three things to decide for a response:

- **Show only what clients may see.** A model that holds more than the response needs (internal
  flags, a password hash) gets a response model of its own, or `response_model_exclude`: do not
  return the stored model of a collection that grows fields, since a new field is in every
  response from the day it is added.
- **Take request bodies in a model of their own** (`PostIn` above), with the fields clients may
  set. A body validated straight into the stored model can set `created_at`, `version` and the id
  ([Pydantic models](pydantic.md#performance)). Build the stored model from the body's values:
  `Post.create(client, **body.model_dump())`.
- **Native models** (`bsonic.Model`) are not pydantic models: convert them in the handler to a
  response model, or to a dict, field by field. Applications that serialize models to JSON
  everywhere choose `PydanticModel` for it.
- **Read only what the response shows.** `Post.find(...).project(PostOut).all()` reads only the
  fields of a smaller pydantic `BaseModel` (or `bsonic.Document`) and returns its instances, so a
  list endpoint neither reads nor decodes the rest; `distinct(Post.tags)` gives a filter's
  choices without reading the documents
  ([partial and shaped reads](repositories.md#partial-and-shaped-reads)).

<!-- check -->
```python
async def create_post(body: PostIn) -> Post:
    return await Post.create(**body.model_dump())  # the body's fields, validated again by the model


class ArticleOut(BaseModel):
    id: bsonic.ObjectId
    title: str
    views: int


def article_out(article: Article) -> ArticleOut:
    return ArticleOut(id=article.id, title=article.title, views=article.views)
```

Errors map to responses in one place: `app.exception_handler`. A `bsonic.UniqueConstraintError` is a
409, a `bsonic.ValidationError` (a write's check, a value the document cannot store) or a
`pydantic.ValidationError` (constructing or assigning a `PydanticModel`) a 422, a
`bsonic.DocumentTooLargeError` (a `bsonic.ValidationError` too, which FastAPI hands to its own,
more specific handler) a 413, `bsonic.DocumentNotFoundError` a 404, and a
`bsonic.VersionConflictError` or `ConditionalCheckFailedError` a 409 or 412 (see [Constraints and
concurrency](constraints-and-concurrency.md)). bsonic's messages never quote values; pydantic's `str(error)` does (`input_value=`), so
the handler builds the answer from `error.errors()` and leaves `input` out. Every `bsonic.ValidationError`
lists its problems in `.errors`, one `FieldError` (a path and a message, no value) for each: the
fields of a model that failed its checks, or the one problem an `InvalidDocumentError` (a `dict`
key that starts with `$`, documents nested too deep, an integer over 64 bits) or a
`DocumentTooLargeError` names, at `"__model__"` when it is the whole document's.

```python
import pydantic
from fastapi.responses import JSONResponse


@app.exception_handler(bsonic.UniqueConstraintError)
async def taken(request: Request, error: bsonic.UniqueConstraintError) -> JSONResponse:
    return JSONResponse({"detail": f"{error.field} is taken"}, status_code=409)


@app.exception_handler(pydantic.ValidationError)  # construction and assignment of a PydanticModel
async def invalid_model(request: Request, error: pydantic.ValidationError) -> JSONResponse:
    problems = [{"path": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in error.errors()]  # not e["input"]
    return JSONResponse({"detail": problems}, status_code=422)


@app.exception_handler(bsonic.ValidationError)
async def invalid(request: Request, error: bsonic.ValidationError) -> JSONResponse:
    problems = [{"path": e.path, "message": e.message} for e in error.errors]  # never the values
    return JSONResponse({"detail": problems}, status_code=422)


@app.exception_handler(bsonic.DocumentTooLargeError)  # over 16 MiB: store the large value elsewhere
async def too_large(request: Request, error: bsonic.DocumentTooLargeError) -> JSONResponse:
    return JSONResponse({"detail": "the request is too large to store"}, status_code=413)
```

## GraphQL with Strawberry

Strawberry's [pydantic integration](https://strawberry.rocks/docs/integrations/pydantic) turns a
pydantic model into a GraphQL type, and it works on a `PydanticModel`:
`strawberry.experimental.pydantic.type(model=...)` with `strawberry.auto` fields, and
`from_pydantic()` on the instances a read returned. (The integration is Strawberry's experimental
one: check its documentation for the version you use.) It cannot read two kinds of fields by
itself, and `bsonic.strawberry` (`uv add 'bsonic[strawberry]'`, Strawberry 0.345 or later) does: its
`type()` and `input()` take Strawberry's arguments, and a `strawberry.auto` field of an `ObjectId`
or of a `Ref[...]` is a GraphQL `ID` (an `ObjectId` is not a type GraphQL knows, and Strawberry
fails when the schema is built on a `Ref`, whose type argument is a model). A reference is its
target's id here, as it is in JSON; the object it points to is a resolver, below. So `ID` fields,
lists and optional ones of them need no annotation, and `from_pydantic()` fills them with the ids.
A `datetime` field is a GraphQL `DateTime` too: a `PydanticModel` declares its plain `datetime`
fields pydantic's `AwareDatetime` (naive values are refused), which Strawberry alone does not know,
and an input's `to_pydantic()` still refuses a naive one. A field of an input type whose model
default comes from a factory (the id, a timestamp of `datetime.now`) is optional in the schema
(`id: ID`), with no default shown: each input left without one (or given `null`) takes a new value
from the factory. Strawberry alone shows the factory's value of when the schema was built, which
GraphQL then gives every request, so that every new document got the same id. A factory of an
empty container (`list`) keeps its default (`tags: [String!]! = []`).

<!-- check -->
```python
import strawberry

import bsonic.strawberry as bsonic_strawberry


@bsonic_strawberry.type(model=Author)
class AuthorType:
    id: strawberry.auto  # the ObjectId, as an ID: 24 hexadecimal digits
    name: strawberry.auto


@bsonic_strawberry.type(model=Post)
class PostType:
    id: strawberry.auto
    title: strawberry.auto
    views: strawberry.auto
    created_at: strawberry.auto
    author_id: strawberry.Private[bsonic.ObjectId]  # for the resolver below, not in the schema

    @strawberry.field
    async def author(self, info: strawberry.Info) -> AuthorType | None:
        return await info.context["authors"].load(self.author_id)  # see N+1 below


@strawberry.type
class Query:
    @strawberry.field
    async def posts(self, limit: int = 20) -> list[PostType]:
        found = await Post.find().sort(bsonic.attr(Post.created_at).desc()).limit(min(limit, 100)).all()
        return [PostType.from_pydantic(post) for post in found]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    @strawberry.field
    async def post(self, id: strawberry.ID) -> PostType | None:
        try:
            post = await Post.get(bsonic.ObjectId(id))
        except ValueError:  # not 24 hexadecimal digits
            return None
        return None if post is None else PostType.from_pydantic(post)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


schema = strawberry.Schema(Query)
```

`strawberry.experimental.pydantic.type` itself does the same for everything else, and a field you
annotate yourself (`id: strawberry.ID`) is left as you declared it, so a page of types can mix both.
Models with more than plain fields need a few more lines, which Strawberry's integration asks
for (checked with Strawberry 0.345 on a model that has all of them):

- **A stored computed field** is not among the fields `strawberry.auto` reads (pydantic keeps
  computed fields out of `model_fields`): declare it with its type, `total_cents: int`.
- **GraphQL has no `Literal`**: declare a `Literal["draft", "sent"]` field as `str` (or make the
  model's field an `enum.Enum`, which becomes a GraphQL enum), and the `kind` tag of an embedded
  model as `str`. A `strawberry.auto` field of a `Literal`, written in the model or behind a
  `type Status = Literal[...]` alias, alone, in an optional or a list, or beside another type
  (`datetime | Literal["never"]`), is refused by `bsonic.strawberry.type()` and `input()` when the
  class is declared, with this advice. Beside another type, the advice differs: a GraphQL union holds
  object types only, so neither `str` nor an enum can stand beside a `datetime`. Declare such a field
  with a resolver of its own, or split the model's field in two.
- **Types GraphQL has no scalar of**: a `timedelta`, `bytes`, `set[...]`, `dict[...]`, `Any` or
  `bsonic.JsonValue` field as `strawberry.auto` fails when the schema is built (`Unexpected type`).
  Declare such a field yourself: `tags: list[str]` for a set, `strawberry.scalars.JSON` for a dict,
  `Any` or `JsonValue`; a `timedelta` or `bytes` field as `strawberry.Private[...]`, with a resolver
  that gives the client what it reads (seconds, base64 text). Or give the schema a scalar of the
  type (`strawberry.Schema(..., scalar_overrides=...)`).
- **A union of tagged embedded models** is a GraphQL union of their types, each made with
  `strawberry.experimental.pydantic.type` like the model's own, and a list of embedded models is
  `strawberry.auto` once its type is declared:

  ```python
  @strawberry.experimental.pydantic.type(model=Card)  # Card(BaseModel): kind: Literal["card"], last4: str
  class CardType:
      kind: str
      last4: strawberry.auto


  @strawberry.experimental.pydantic.type(model=Transfer)
  class TransferType:
      kind: str
      iban: strawberry.auto


  PaymentType = Annotated[CardType | TransferType, strawberry.union("Payment")]
  ```

  and `payment: PaymentType | None` on the type of the model that holds it.
- **`from __future__ import annotations`** works with `bsonic.strawberry.type()` and `input()`,
  which read the annotations as text and evaluate them (in the module, then the scope of the
  class): `strawberry.auto` and `strawberry.Private[...]` must name what exists when the class is
  created, so import them at the top of the module, not under `TYPE_CHECKING`, and declare what
  a `Private` annotation names before the class (otherwise a `TypeError` says which annotation).
  Strawberry's own `strawberry.experimental.pydantic.type` does not read text: use bsonic's.
- **Type checkers** see a class that `bsonic.strawberry.type()` or `input()` decorates as the class
  you wrote, so its name works in annotations (a resolver's `-> AuthorType | None`) with pyright,
  mypy, pyrefly and ty alike, and `AuthorType(name=...)` takes the fields the class declares, by
  keyword (to them, a declared field stays required where the model gives it a default, and a class
  of `all_fields=True` takes no arguments). None of them sees the `from_pydantic()` and
  `to_pydantic()` that the decorator adds when the class is created (Strawberry's mypy plugin,
  `plugins = ["strawberry.ext.mypy_plugin"]`, knows only Strawberry's own decorators): the blocks
  here mark `from_pydantic` `# type: ignore[attr-defined]` (mypy's code, which pyright and pyrefly
  honour too) and `# ty: ignore[missing-attribute]` (ty honours only its own codes). What it returns
  is then untyped, so `to_pydantic()` on it needs no mark.

The resolvers call models without a client (the default client of the lifespan, or a request's
`use()` block): Strawberry runs resolvers in the task of the request, so both reach them. To pass
the client explicitly, put it in the context: `info.context["client"]`.

Check each resolver's reads like any handler's: ids from arguments are checked by the id field's
type before anything is sent (a malformed one raises, as above), and an argument never reaches a
filter except through a typed condition.

### Avoiding N+1 reads

A list of 20 posts whose `author` is resolved one by one reads 20 authors: 21 requests. Two ways
to read them in one:

- **Read ahead in the parent resolver**: when the field is always asked for, read the authors of
  the page in one `batch_get()` and attach them. `batch_get(ids)` sends one query with `$in`,
  returns the documents in the order of the ids given and leaves out those that are missing.
- **A DataLoader** collects the ids that resolvers ask for during one pass of the event loop and
  calls one function with all of them. Strawberry ships one (`strawberry.dataloader.DataLoader`);
  its load function is `batch_get()` and a lookup:

<!-- check -->
```python
from strawberry.dataloader import DataLoader


def authors_loader(client: bsonic.Client) -> DataLoader[bsonic.ObjectId, AuthorType | None]:
    async def load_authors(ids: list[bsonic.ObjectId]) -> list[AuthorType | None]:
        found = {author.id: author for author in await client.model(Author).batch_get(ids)}  # one query
        return [AuthorType.from_pydantic(found[i]) if i in found else None for i in ids]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    return DataLoader(load_fn=load_authors)


def context() -> dict[str, object]:
    return {"authors": authors_loader(bsonic.current_client())}  # one loader per request: it caches
```

Make the loader per request (Strawberry's FastAPI router takes a `context_getter`): a loader
caches what it loaded, and a cache shared between requests would show one user another's data.
`batch_get()` is a method of the repository (`client.model(Author)`), not of the model class.

`batch_get()` reads each distinct id once, however often it is given, and returns a document for
every id that exists, in the order the ids came (a repeated id repeats its document); ids with no
document are left out, so match results to ids by `id`, as `load_authors` does, rather than by
position. It sends one query for every thousand ids.

<!-- check -->
```python
authors = await client.model(Author).batch_get([author.id, bsonic.ObjectId(), author.id])
assert [a.id for a in authors] == [author.id, author.id]  # the unknown id is left out
```

<!-- check-setup
await Post.create(client, title="Hello", author_id=author.id)
-->
<!-- check -->
```python
result = await schema.execute("{ posts { title author { name } } }", context_value={"authors": authors_loader(client)})
assert result.errors is None
assert result.data is not None
assert {post["author"]["name"] for post in result.data["posts"]} == {author.name}
```

### With references

A field of references ([References between models](modeling.md#references-between-models)) does
the matching itself: `bsonic.fetch_refs()` reads what the references of a page point to, with one
query for each model, keeps each document on its reference (`ref.value`, `None` when it is gone)
and returns a dict from reference to document. Reading ahead in the parent resolver is one call:

<!-- check-setup
writer = await Author.create(client, name="Writer of comments")
for text in ("First", "Second", "Third"):
    await Comment.create(client, text=text, author=bsonic.Ref(writer))
-->
<!-- check -->
```python
class Comment(bsonic.PydanticModel, collection="comments"):
    text: str
    author: bsonic.Ref[Author]   # stored as the author's id


comments = await Comment.find(client).limit(20).all()
await bsonic.fetch_refs(comments, bsonic.attr(Comment.author))  # one query for the page's authors
names = [c.author.value.name if c.author.value else "(deleted)" for c in comments]  # no more reads
```

In GraphQL a reference is a field of its own kind twice over: the id (`ID`, what a client sends to
set it and what it can show without asking for the object), and the object, which a resolver
reads. `bsonic.strawberry.ref_loader()` is the DataLoader for the second: its load function is
`fetch_refs()`, which takes the references the resolvers asked for and answers each of them
(references are hashable, by model and id, so they are the loader's keys), with one query for
each model. `convert` makes of each document what the resolver returns. A page of 20 comments of
the same author reads that author once, and a reference whose document is gone loads `None`:

<!-- check -->
```python
@bsonic_strawberry.type(model=Comment)
class CommentType:
    id: strawberry.auto
    text: strawberry.auto
    author: strawberry.Private[bsonic.Ref[Author]]  # the reference, kept for the resolvers: not in the schema

    @strawberry.field(name="authorId")
    def author_id(self) -> strawberry.ID:  # what a client can show without asking for the object
        return strawberry.ID(str(self.author.id))

    @strawberry.field(name="author")
    async def author_object(self, info: strawberry.Info) -> AuthorType | None:
        return await info.context["authors"].load(self.author)  # one query for the request's authors


@strawberry.type
class CommentQuery:
    @strawberry.field
    async def comments(self, limit: int = 20) -> list[CommentType]:
        found = await Comment.find().limit(min(limit, 100)).all()
        return [CommentType.from_pydantic(comment) for comment in found]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


comment_schema = strawberry.Schema(CommentQuery)
loader = bsonic_strawberry.ref_loader(AuthorType.from_pydantic, client=client)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]  # one per request
result = await comment_schema.execute(
    "{ comments { text authorId author { name } } }", context_value={"authors": loader}
)
assert result.errors is None
assert result.data is not None
assert [c["author"]["name"] for c in result.data["comments"]] == ["Writer of comments"] * 3
```

Name the resolver differently from the private field and give it the GraphQL name with
`name="author"`, as `author_object` does: a resolver with the same Python name as the private field
fails with `PrivateStrawberryFieldError: Field author on type CommentType cannot be both private and
a strawberry.field`.

`refs=` writes that resolver for you: it maps reference fields declared `strawberry.auto` to the
Strawberry types of their targets, and each becomes the object, read through the request's
`ref_loader()`. The loaders are made when a field first needs one and kept in the request's
context (a dict, as Strawberry's FastAPI router gives, or an object that takes attributes; a
`client` in it reads, else the client that read the instance), so a request reads each model's
documents with one query whatever the number of fields and objects. The field is as nullable as
the model's: a required `Ref[Author]` is `AuthorType!`, an optional `Ref[Author] | None` is
`AuthorType` (`null` when there is none, or when the author was deleted), and a list of references
a list without the deleted ones; references that `fetch()` loaded with the read need no query at
all. When the author of a required reference was deleted, the field fails with a
`bsonic.DocumentNotFoundError` that names the model, and the id when it is an `ObjectId`
(`Comment.author refers to an Author that does not exist (id ...)`; another id, which may be
personal data, stays in its `.id`), and GraphQL nulls the nearest nullable field above it, as for any
non-null field that fails: [delete rules](modeling.md#delete-rules)
keep references from outliving their documents, or declare the reference optional where its target
may go. The field keeps the GraphQL name and description it has without `refs=`
(its pydantic alias, unless `use_pydantic_alias=False`), so a public schema keeps its field names.
Without `refs=`, a reference stays its `ID`:

<!-- check -->
```python
@bsonic_strawberry.type(model=Comment, name="CommentWithAuthor", refs={"author": AuthorType})
class CommentWithAuthorType:
    text: strawberry.auto
    author: strawberry.auto  # AuthorType, read by the request's loader


@strawberry.type
class CommentObjectsQuery:
    @strawberry.field
    async def comments(self, limit: int = 20) -> list[CommentWithAuthorType]:
        found = await Comment.find().limit(min(limit, 100)).all()
        return [CommentWithAuthorType.from_pydantic(comment) for comment in found]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


objects_schema = strawberry.Schema(CommentObjectsQuery)
assert "author: AuthorType!\n" in str(objects_schema)  # required in the model, so non-null
with bsonic.collect() as calls:
    result = await objects_schema.execute("{ comments { text author { name } } }", context_value={})
assert result.errors is None
assert result.data is not None
assert [c["author"]["name"] for c in result.data["comments"]] == ["Writer of comments"] * 3
assert len(calls.records) == 2  # the comments, and their authors with one query
```

A target that is a native model (`bsonic.Model`) has no type of `bsonic.strawberry.type()`, which
takes `PydanticModel`s: give `refs=` a Strawberry type of it written by hand and the function that
builds one from its document, `refs={"editor": (EditorType, EditorType.of)}`. The field reads its
documents through the request's loaders as for a pydantic target, and the function builds what it
returns:

<!-- check -->
```python
class Editor(bsonic.Model, collection="editors"):  # a native model
    name: Attr[str]


class Review(bsonic.PydanticModel, collection="reviews"):
    text: str
    editor: bsonic.Ref[Editor]


@strawberry.type
class EditorType:  # written by hand
    name: str

    @staticmethod
    def of(editor: Editor) -> "EditorType":  # what refs= builds from each document
        return EditorType(name=editor.name)


@bsonic_strawberry.type(model=Review, refs={"editor": (EditorType, EditorType.of)})
class ReviewType:
    text: strawberry.auto
    editor: strawberry.auto  # EditorType, read by the request's loader and built by EditorType.of


@strawberry.type
class ReviewQuery:
    @strawberry.field
    async def reviews(self) -> list[ReviewType]:
        found = await Review.find().all()
        return [ReviewType.from_pydantic(review) for review in found]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


ed = await Editor.create(client, name="Ed")
await Review.create(client, text="Fine", editor=bsonic.Ref(ed))
result = await strawberry.Schema(ReviewQuery).execute("{ reviews { text editor { name } } }", context_value={})
assert result.errors is None
assert result.data == {"reviews": [{"text": "Fine", "editor": {"name": "Ed"}}]}
```

The function takes the target's document and may build any object type; a type of
`bsonic.strawberry.type()` and its own function (`(AuthorType, author_type)`) work too. A reference
can also stay a `strawberry.Private` field with a resolver of its own, as in the `CommentType`
example above.

A [union of references](modeling.md#a-reference-to-one-of-several-models) (`Ref[Author] |
Ref[Note]`, optional, or a list of them) takes one Strawberry type per model, in the union's order
(a native model's as a `(type, function)` pair), and becomes a GraphQL union of those types, which
Strawberry names after them (`AuthorTypeNoteType`). Each reference is read through the loader of
the model it names, so a request still reads each model's documents with one query, and a query
asks for each type's fields with `... on`:

<!-- check -->
```python
class Note(bsonic.PydanticModel, collection="notes"):
    text: str


class Bookmark(bsonic.PydanticModel, collection="bookmarks"):
    label: str
    target: bsonic.Ref[Author] | bsonic.Ref[Note]


@bsonic_strawberry.type(model=Note)
class NoteType:
    text: strawberry.auto


@bsonic_strawberry.type(model=Bookmark, refs={"target": (AuthorType, NoteType)})
class BookmarkType:
    label: strawberry.auto
    target: strawberry.auto  # AuthorType | NoteType, read by the loader of the model each names


@strawberry.type
class BookmarkQuery:
    @strawberry.field
    async def bookmarks(self) -> list[BookmarkType]:
        found = await Bookmark.find().sort(bsonic.attr(Bookmark.label)).all()
        return [BookmarkType.from_pydantic(bookmark) for bookmark in found]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


note = await Note.create(client, text="Read later")
author = await Author.create(client, name="Bookmarked")
await Bookmark.create(client, label="a", target=bsonic.Ref(note))
await Bookmark.create(client, label="b", target=bsonic.Ref(author))
bookmark_schema = strawberry.Schema(BookmarkQuery)
assert "union AuthorTypeNoteType = AuthorType | NoteType" in str(bookmark_schema)
result = await bookmark_schema.execute(
    "{ bookmarks { label target { ... on NoteType { text } ... on AuthorType { name } } } }", context_value={}
)
assert result.errors is None
assert result.data is not None
assert [b["target"] for b in result.data["bookmarks"]] == [{"text": "Read later"}, {"name": "Bookmarked"}]
```

Without `refs=`, such a field declared `strawberry.auto` is refused, since an id alone does not say
which model it is of: give it `refs=`, or keep it a `strawberry.Private` field with a resolver of
its own.

The type of a target must be declared before the type that refers to it. `refs=` is for object
types: an input type (`bsonic_strawberry.input()`) takes the ids, which `to_pydantic()` turns
into references.

`to_pydantic()` of an object made by `from_pydantic()` of an instance that was read or written
returns that instance, with the object's values that differ assigned to it (checked as the model
checks them; a value it refuses changes nothing, and a change to a frozen field, or to any field of
a frozen model, is refused as assignment refuses it), so a mutation that edits the object saves the
document it came from, and `save()` writes the changed fields alone. A new instance is made only
for an instance that was never stored, as Strawberry makes it:

<!-- check -->
```python
before = await Author.create(client, name="Before")
shown = AuthorType.from_pydantic(before)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
edited = shown.to_pydantic(name="After")  # or a field of shown, changed
assert edited is before  # the instance read: save() updates its document
assert bsonic.changed(edited) == {"name"}
await edited.save()
assert await client.model(Author).find(bsonic.attr(Author.name) == "After").count() == 1
```

Without the object, a `strawberry.auto` field of the reference is the id alone (`author:
strawberry.auto` is `author: ID!`), and an input type (`bsonic_strawberry.input(model=Comment)`)
takes the id from a client, which `to_pydantic()` validates as it validates one in a request body.
A reference whose target's id is an `int` or a string is an `ID` too: GraphQL writes every ID as
text.

A `Ref` field never takes a whole document in the place of an id. A document of the target, as an
older export embedded it, is refused (`expected Ref[Author] ... got a document`): a reference is the
id alone, and a field that accepted a document would read from a request body what is not an id,
and could look like it updates the referenced document. Take the `_id` first, in the code that
imports the old data (the request still names ids only):

<!-- check -->
```python
from typing import Any

import pydantic


def comment_from_export(old: dict[str, Any]) -> Comment:
    author = old["author"]  # an old export embedded the author's whole document
    return Comment.model_validate({**old, "author": author["_id"] if isinstance(author, dict) else author})


old = {"text": "Imported", "author": {"_id": writer.id, "name": writer.name}}
try:
    Comment.model_validate(old)
except pydantic.ValidationError:
    pass  # a document is not an id: take its _id, as the function does
else:
    raise AssertionError("a document was taken for an id")
assert comment_from_export(old).author == bsonic.Ref(writer)
```

## A list endpoint with a filter grammar

Clients of a list endpoint filter with query parameters: `age_gte=18`, `name_contains=ada`,
`role_in=admin,editor`. The rule that keeps such an endpoint safe is the one of every bsonic
query: a value from the request never becomes an operator or a field path. Three parts do it:

1. **The names of fields are chosen from an allowed set**, with `bsonic.path(Model, name, allow=...)`:
   it returns the path of the allowed field of that name, and raises `ValueError` for any other,
   `secret=True` fields included.
2. **The values are converted to the field's type** and checked by its path when the condition is
   built (`Article.views >= "ten"` raises `ValidationError`; `{"$ne": None}` as a value is refused too).
3. **"Contains" is `contains_text()`**: it matches the text, escaped, as a regular expression
   would not (`.` and `*` in the request are characters, not patterns). `ignore_case=True` makes it
   case insensitive.

<!-- check-setup
from datetime import datetime

from bsonic import Attr, field


class Article(bsonic.Model, collection="articles"):
    title: Attr[str] = field(min_length=1)
    author: Attr[str]
    views: Attr[int] = field(default=0, ge=0)
    created_at: Attr[datetime] = bsonic.created_at()
-->
<!-- check: alone, strict -->
```python
from collections.abc import Callable
from typing import Any

# What an API client may filter on, and how a text parameter becomes the field's value (object, not
# Any: mypy types a comparison with an Any operand as Any, and --strict refuses returning it).
FILTERS: dict[str, tuple[bsonic.Path[Any], Callable[[str], object]]] = {
    "title": (Article.title, str),
    "author": (Article.author, str),
    "views": (Article.views, int),
    "created_at": (Article.created_at, datetime.fromisoformat),
}
OPERATORS = ("ne", "gte", "gt", "lte", "lt", "in", "contains")  # _gte before _gt: the longest suffix first


def condition(key: str, text: str) -> bsonic.Condition:
    """``views_gte=10`` -> ``Article.views >= 10``; raises ValueError for what the grammar refuses."""
    name, operator = key, "eq"
    for suffix in OPERATORS:
        if key.endswith(f"_{suffix}"):
            name, operator = key[: -len(suffix) - 1], suffix
            break
    path = bsonic.path(Article, name, allow=[p for p, _ in FILTERS.values()])  # ValueError: not allowed
    convert = FILTERS[name][1]
    match operator:
        case "eq":
            return path == convert(text)
        case "ne":
            return path != convert(text)
        case "gt":
            return path > convert(text)
        case "gte":
            return path >= convert(text)
        case "lt":
            return path < convert(text)
        case "lte":
            return path <= convert(text)
        case "in":
            return path.is_in([convert(part) for part in text.split(",")])
        case _:
            return path.contains_text(text, ignore_case=True)  # only for str fields: TypeError otherwise
```

`condition()` takes `key` and `text` apart from the request, so a parameter such as `views_gte` or
`title_contains` is one call each. Each of the refusals comes before any I/O: `ValueError` (a name
that is not allowed, an integer that is not one), `TypeError` (`views_contains`: `contains_text()` is
for text fields), `bsonic.ValidationError` (a value the field refuses). A handler turns them into a
422:

```python
from fastapi import HTTPException, Request


@app.get("/articles")
async def list_articles(request: Request, sort: str = "-created_at") -> list[ArticleOut]:
    try:
        conditions = [condition(key, text) for key, text in request.query_params.items() if key != "sort"]
        query = Article.find(*conditions).sort(sort_key(sort)).limit(50)
    except (ValueError, TypeError, bsonic.ValidationError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return [article_out(article) for article in await query.all()]
```

Take unknown parameters as errors rather than ignoring them: a client that misspells `views_gte`
would silently get everything. Conditions given to `find()` are combined with AND; for an
endpoint with alternatives, `bsonic.or_(*conditions)` combines them the other way.

<!-- check-setup
bsonic.set_default_client(client)
await Article.create(client, title="Ada's engine", author="ada", views=30)
await Article.create(client, title="Notes on the Analytical Engine", author="bo", views=3)
-->
<!-- check: continues -->
```python
found = await Article.find(condition("title_contains", "ENGINE"), condition("views_gte", "10")).all()
assert [a.author for a in found] == ["ada"]

for key, text in (("password", "x"), ("views_gte", "ten"), ("views_contains", "1")):
    try:
        condition(key, text)
    except (ValueError, TypeError):
        pass  # not allowed, not an integer, not a text field
    else:
        raise AssertionError(key)

none = await Article.find(condition("title", '{"$ne": null}')).all()  # a string is a string, not a filter
assert none == []
```

On a `PydanticModel`, type checkers see the class attribute as the field's value, not as a path:
`bsonic.attr()` types it. `FILTERS` and `SORTABLE` of a `PydanticModel` hold `bsonic.attr(Post.views)`
where the native `Article` above holds `Article.views`, and `bsonic.path(Post, name, allow=...)`
takes them the same way. A stored computed field (`@bsonic.stored`) is a path already:

<!-- check-setup
from collections.abc import Callable
from typing import Any
-->
<!-- check -->
```python
POST_FILTERS: dict[str, tuple[bsonic.Path[Any], Callable[[str], object]]] = {
    "title": (bsonic.attr(Post.title), str),
    "views": (bsonic.attr(Post.views), int),
    "author_id": (bsonic.attr(Post.author_id), bsonic.ObjectId),
}

views = bsonic.path(Post, "views", allow=[path for path, _ in POST_FILTERS.values()])
assert await Post.find(views >= 10).count() == 0
```

### Sorting by a field the client chooses

A sort parameter (`sort=-views`) is a field name too: pick it from an allowed set with
`bsonic.path()`, and give it a direction. Only fields whose values MongoDB sorts one way can sort a
page; the `secret=True` fields never can.

<!-- check -->
```python
SORTABLE = (Article.title, Article.views, Article.created_at)


def sort_key(sort: str) -> bsonic.SortKey:
    """``"-views"`` -> ``Article.views.desc()``, ``"title"`` -> ``Article.title.asc()``."""
    path = bsonic.path(Article, sort.removeprefix("-"), allow=SORTABLE)  # ValueError: not allowed
    return path.desc() if sort.startswith("-") else path.asc()


newest_first = await Article.find().sort(sort_key("-views"), Article.id).limit(10).all()
```

End the sort with a field that is unique (`Article.id`) when the first ones can tie: a page boundary
or a `skip()` over ties may show a document twice or not at all otherwise (keyset pages, below, add
the id themselves).

## Paging

Two kinds of pages, for two kinds of clients:

| | Offset (`skip()` and `limit()`) | Keyset (`page_size()`, `page()`, `after()`) |
| --- | --- | --- |
| Client sends | `page=3&per_page=20` | an opaque `cursor` it got with the last page |
| Can jump to page N | yes | no: next page only |
| Cost of a page | the server walks every skipped document: page 500 reads 10,000 to show 20 | the same on every page: an index seek |
| Stable while data changes | no: an insert before the page repeats a document on the next one | yes: nothing skipped or repeated |
| Total count | `await query.count()` (a second query) | not provided |
| Use for | small collections, admin screens that number their pages | feeds, infinite scroll, exports, the default of an API |

Offset paging, with the page size capped:

<!-- check -->
```python
async def articles_page(number: int, per_page: int = 20) -> tuple[list[Article], int]:
    per_page = max(1, min(per_page, 100))  # never more than the API promises
    query = Article.find().sort(Article.created_at.desc(), Article.id)
    items = await query.skip((max(number, 1) - 1) * per_page).limit(per_page).all()
    return items, await query.count()
```

Keyset paging: the cursor is the text `page.cursor` holds (`None` on the last page), which the client
hands back. `page()` reads one page of the order you gave, with the id added to it as a tie-breaker, and
`after(cursor)` continues after the page's last document; `skip()` and `limit()` are refused (`ValueError`) because they would apply to
every page:

<!-- check -->
```python
async def articles_after(cursor: str | None) -> tuple[list[Article], str | None]:
    query = Article.find().sort(Article.created_at.desc()).page_size(20)
    page = await (query.after(cursor) if cursor else query).page()
    return page.items, page.cursor  # send the cursor with the items; None says: the last page
```

A cursor is text bsonic wrote that holds the sort values of the page's last document: it can move the
page, never change the filter, but it is **not signed**: do not use one to authorize anything, and
do not give one to a client that may not see the sort field's values (it shows them). A cursor that
bsonic did not write, or one of another order, raises `bsonic.InvalidCursorError` (a `ValueError`; the message never holds the
cursor), from `after()` or from the read (a crafted cursor too deep for the query's filter), which a handler answers with a 400
or a 422:

<!-- check -->
```python
async def articles_after_checked(cursor: str | None) -> tuple[list[Article], str | None]:
    query = Article.find().sort(Article.created_at.desc()).page_size(20)
    try:
        page = await query.after(cursor).page()  # after(None) starts from the first page
    except bsonic.InvalidCursorError:
        raise LookupError("bad cursor") from None  # in FastAPI: raise HTTPException(400, "bad cursor")
    return page.items, page.cursor
```

`page()` also refuses sorts on `secret=True` fields and on fields whose
values MongoDB sorts across types (`str | int`, `Any`).

Do not offer `skip()` that a client can set without a bound: `skip=10_000_000` is a request that
makes the server walk ten million documents. Cap `page * per_page` or choose keyset paging.

See [Reading and writing models](repositories.md#pages) for what a page reads and [Queries and
updates](queries.md#values-from-user-input) for why values never become operators.

## Testing the application

The plugin's `bsonic_client` is a fresh in-memory MongoDB for each test, so the test points the app at it
and calls the app with `httpx.ASGITransport`, which does **not** run the lifespan: put the client on `app.state` yourself
(the `app` of "One client per process" above, imported from your module). The handlers then run in the test's own task, where `bsonic_use`
is active: a test passes even where the application forgot to pass or set a client, so the
application passes it explicitly (or sets the default client in the lifespan) as above:

```python
from collections.abc import AsyncIterator

import httpx
import pytest

import bsonic
from myapp.main import app  # the FastAPI object of the section above


@pytest.fixture
async def api(bsonic_client: bsonic.Client) -> AsyncIterator[httpx.AsyncClient]:
    app.state.client = bsonic_client  # ASGITransport does not run the lifespan
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http
```

## Checklist

- One client per process, in the lifespan; `set_default_client()` there (cleared at shutdown) or a
  dependency or middleware, never a `use()` block around the lifespan's `yield`.
- Response models are `PydanticModel`s or models of their own; request bodies are models of their
  own.
- Names the client chooses (`filter`, `sort`) go through `bsonic.path(..., allow=...)`, values through
  typed conditions, text search through `contains_text()`.
- Lists have a cap (`limit(...)`, `page_size(...)`) and no unbounded `skip()`.
- Resolvers read in batches (`batch_get()`, `bsonic.fetch_refs()`, a DataLoader per request), not one document per row.
- Errors map to responses in one place; messages carry no values.
