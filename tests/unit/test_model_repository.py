"""The ``repository=`` class keyword: which repository class ``client.model()`` builds for a model."""

from __future__ import annotations

from typing import Any

import pytest

import bsonic
from bsonic import Attr

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


class SoftRepository(bsonic.Repository["Soft"]):
    """Written before its model: the model is named as a string."""


class Soft(bsonic.Model, collection="soft", repository=SoftRepository):
    name: Attr[str]


class Child(Soft, entity="child"):
    pass


class OwnRepository(bsonic.Repository[Any]):
    pass


class Grandchild(Child, entity="grandchild", repository=OwnRepository):
    pass


class Plain(bsonic.Model, collection="plain"):
    name: Attr[str]


class AnyRepository[M: bsonic.Model](bsonic.Repository[M]):
    """A repository of any model: it needs no model of its own."""


class Shared(bsonic.Model, abstract=True, repository=AnyRepository):
    name: Attr[str]


class Concrete(Shared, collection="concrete"):
    pass


class Validated(bsonic.PydanticModel, collection="validated", repository=AnyRepository):
    name: str


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client(URI)


def test_client_model_builds_the_repository_class_of_the_model(client: bsonic.Client) -> None:
    soft = client.model(Soft)
    assert type(soft) is SoftRepository
    assert soft.model_class is Soft
    assert client.model(Soft) is soft  # one per client, as ever
    assert type(client.model(Plain)) is bsonic.Repository


def test_subclasses_inherit_the_repository_unless_they_give_their_own(client: bsonic.Client) -> None:
    assert type(client.model(Child)) is SoftRepository
    assert client.model(Child).model_class is Child
    assert type(client.model(Grandchild)) is OwnRepository
    assert type(client.model(Concrete)) is AnyRepository  # an abstract base declares it for its models
    assert client.model(Concrete).model_class is Concrete


def test_a_session_builds_it_too(client: bsonic.Client) -> None:
    session = client.start_session()
    assert type(session.model(Soft)) is SoftRepository
    assert session.model(Soft).session is session
    assert type(session.model(Grandchild)) is OwnRepository


def test_a_pydantic_model_takes_the_keyword_too(client: bsonic.Client) -> None:
    assert type(client.model(Validated)) is AnyRepository


def test_the_keyword_is_checked_when_the_class_is_created() -> None:
    with pytest.raises(TypeError, match=r"Bad: repository must be a subclass of bsonic\.Repository"):

        class Bad(bsonic.Model, collection="bad", repository=dict):  # type: ignore[arg-type]
            name: Attr[str]

    with pytest.raises(
        TypeError, match=r"Bad2: repository must be a subclass of bsonic\.Repository.*got 'SoftRepository'"
    ):

        class Bad2(bsonic.Model, collection="bad", repository="SoftRepository"):  # type: ignore[arg-type]
            name: Attr[str]

    with pytest.raises(TypeError, match=r"Bad3: repository must be a subclass of bsonic\.Repository.*got <"):

        class Bad3(bsonic.Model, collection="bad", repository=AnyRepository(bsonic.Client(URI), Plain)):  # type: ignore[arg-type]
            name: Attr[str]

    with pytest.raises(TypeError, match=r"Embedded: repository= is for models"):

        class Embedded(bsonic.Document, repository=SoftRepository):  # type: ignore[call-arg]
            name: Attr[str]


def test_a_repository_of_another_model_is_refused() -> None:
    class PlainRepository(bsonic.Repository[Plain]):
        pass

    with pytest.raises(TypeError, match=r"Other: repository PlainRepository is the repository of Plain, which Other"):

        class Other(bsonic.Model, collection="other", repository=PlainRepository):
            name: Attr[str]

    class Sub(Plain, entity="sub", repository=PlainRepository):  # of a base: fine
        pass

    assert type(bsonic.Client(URI).model(Sub)) is PlainRepository


def test_a_subclass_refused_for_its_repository_is_no_subclass_of_its_base(client: bsonic.Client) -> None:
    class PlainRepository(bsonic.Repository[Plain]):
        pass

    with pytest.raises(TypeError, match="does not extend") as caught:  # holds the refused class

        class Refused(Soft, entity="refused", repository=PlainRepository):
            pass

    assert caught.value is not None
    from bsonic._schema import subclasses

    assert {klass.__name__ for klass in subclasses(Soft)} == {"Child", "Grandchild"}
    assert "refused" not in str(client.model(Soft)._scope)


def test_a_refused_pydantic_subclass_is_no_subclass_of_its_base() -> None:
    class Base(bsonic.PydanticModel, collection="pbase", type_attribute="kind"):
        name: str

    class PlainRepository(bsonic.Repository[Plain]):
        pass

    with pytest.raises(TypeError, match="does not extend") as caught:

        class Refused(Base, entity="refused", repository=PlainRepository):
            pass

    assert caught.value is not None
    from bsonic._schema import subclasses

    assert subclasses(Base) == []
