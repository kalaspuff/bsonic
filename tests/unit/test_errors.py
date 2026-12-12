"""The exception hierarchy, and errors as values (pickling, copying)."""

from __future__ import annotations

import copy
import pickle
from typing import Any

import pytest

import bsonic
from bsonic import errors


def test_every_error_derives_from_the_base_class() -> None:
    for name in errors.__all__:
        error_class = getattr(errors, name)
        if name in ("FieldError", "BatchWrite", "FailedWrite", "CancellationReason"):  # what errors list
            assert getattr(bsonic, name) is error_class
            continue
        assert issubclass(error_class, bsonic.BsonicError), name
        assert error_class.__module__ == "bsonic.errors", name
        assert getattr(bsonic, name) is error_class, name


def test_the_hierarchy_groups_errors_by_what_to_do() -> None:
    assert issubclass(errors.InvalidDocumentError, errors.ValidationError)
    assert issubclass(errors.DocumentDecodeError, errors.ValidationError)
    assert issubclass(errors.DocumentTooLargeError, errors.ValidationError)
    assert not issubclass(errors.DocumentTooLargeError, errors.ServerError)
    assert issubclass(errors.FieldNotLoadedError, AttributeError)
    assert issubclass(errors.DuplicateKeyError, errors.WriteError)
    assert issubclass(errors.BulkWriteError, errors.WriteError)
    assert issubclass(errors.WriteError, errors.ServerError)
    assert issubclass(errors.WriteConcernError, errors.ServerError)
    assert issubclass(errors.CommandError, errors.ServerError)
    assert issubclass(errors.ServerSelectionError, errors.NetworkError)
    assert not issubclass(errors.OperationTimeoutError, errors.ServerError)
    assert not issubclass(errors.BatchWriteError, errors.ServerError)  # its writes failed each for a reason
    assert issubclass(errors.FailedWrite, errors.BatchWrite)


def test_attributes_have_defaults() -> None:
    error = errors.DuplicateKeyError("duplicate")
    assert error.retryable is False
    assert error.code is None
    assert error.labels == ()
    assert error.details is None
    assert error.index is None
    assert error.index_name is None
    assert error.key_value is None
    assert errors.NetworkError("lost").retryable is True
    assert errors.OperationTimeoutError("slow").retryable is True
    bulk = errors.BulkWriteError("refused")
    assert bulk.write_errors == ()
    assert bulk.inserted == ()
    assert bulk.write_concern_error is None
    assert errors.DocumentTooLargeError("large").index is None


def make_duplicate() -> errors.DuplicateKeyError:
    error = errors.DuplicateKeyError("insert_one: duplicate key")
    error.code = 11000
    error.code_name = "DuplicateKey"
    error.index_name = "email_1"
    error.key_pattern = {"email": 1}
    error.key_value = {"email": "ada@example.com"}
    error.labels = ("NoWritesPerformed",)
    error.operation = "insert_one"
    return error


def test_errors_pickle_with_their_attributes() -> None:
    error = make_duplicate()
    restored = pickle.loads(pickle.dumps(error))
    assert type(restored) is errors.DuplicateKeyError
    assert restored.args == error.args
    assert (restored.code, restored.index_name, restored.key_value) == (11000, "email_1", {"email": "ada@example.com"})
    assert restored.labels == ("NoWritesPerformed",)


def test_errors_copy_with_their_attributes() -> None:
    error = make_duplicate()
    shallow = copy.copy(error)
    deep = copy.deepcopy(error)
    assert shallow.key_value is error.key_value
    assert deep.key_value == error.key_value
    assert deep.key_value is not error.key_value
    assert deep.index_name == "email_1"


def test_bulk_write_errors_pickle_with_their_write_errors() -> None:
    bulk = errors.BulkWriteError("insert_many: refused")
    bulk.write_errors = (make_duplicate(),)
    bulk.inserted = (0, 2)
    restored = pickle.loads(pickle.dumps(bulk))
    assert restored.inserted == (0, 2)
    assert restored.write_errors[0].index_name == "email_1"


def test_subclasses_with_their_own_constructor_pickle() -> None:
    class TenantError(errors.CommandError):
        def __init__(self, tenant: str, message: str) -> None:
            super().__init__(message)
            self.tenant = tenant

    pickle_module_name = __name__
    TenantError.__module__ = pickle_module_name
    TenantError.__qualname__ = "TenantError"
    globals()["TenantError"] = TenantError
    try:
        restored = pickle.loads(pickle.dumps(TenantError("acme", "refused")))
        assert restored.tenant == "acme"
        assert restored.args == ("refused",)
    finally:
        del globals()["TenantError"]


def test_errors_are_raised_and_caught_by_their_base_classes() -> None:
    with pytest.raises(errors.ServerError):
        raise make_duplicate()


# ---- .errors of every ValidationError (#600) -----------------------------------------------------


class Order(bsonic.PydanticModel, collection="orders"):
    metadata: dict[str, bsonic.JsonValue] = {}  # noqa: RUF012 - pydantic copies the default


class Note(bsonic.Model, collection="notes"):
    tags: bsonic.Attr[list[str]] = bsonic.field(default_factory=list)


def _nested(levels: int) -> object:
    value: object = "secret"
    for _ in range(levels):
        value = {"k": value}
    return value


@pytest.mark.parametrize(
    ("metadata", "path", "problem"),
    [
        ({"$set": "secret"}, "metadata", "keys must not start with '$' (MongoDB reads them as operators)"),
        ({"a.b": "secret"}, "metadata", "keys must not contain '.' (MongoDB reads them as paths)"),
        ({"k": _nested(120)}, "metadata[…][…][…][…][…]…(89 more levels)…[…][…][…][…][…]", "documents and arrays"),
        ({"k": 2**70}, "metadata[…]", "integers must fit in 64 bits"),
    ],
)
def test_an_invalid_document_lists_its_problem_in_errors(metadata: dict[str, Any], path: str, problem: str) -> None:
    with pytest.raises(errors.InvalidDocumentError) as caught:
        Order.model_construct(metadata=metadata).to_document()  # (pydantic itself refuses deep ones on Windows)
    (found,) = caught.value.errors
    assert found.path == path
    assert found.message.startswith(problem)
    assert str(caught.value) == f"Order.{found}"  # the message, without the model's name
    assert "secret" not in repr(caught.value.errors)
    assert found.value is None
    assert pickle.loads(pickle.dumps(caught.value)).errors == caught.value.errors


def test_an_invalid_value_of_a_native_model_lists_its_problem_at_its_path() -> None:
    note = Note()
    note.tags.append(1)  # type: ignore[arg-type]  # a list appended to after it was checked
    with pytest.raises(errors.InvalidDocumentError) as caught:
        note.to_document()
    assert [(problem.path, str(problem)) for problem in caught.value.errors] == [
        ("tags[0]", str(caught.value).removeprefix("Note."))
    ]


def test_validation_errors_that_name_one_problem_list_it_at_the_whole_document() -> None:
    too_large = errors.DocumentTooLargeError("insert_one: the document is too large")
    assert too_large.errors == (errors.FieldError("__model__", "insert_one: the document is too large"),)
    too_large.message = "the document is too large"  # (what the core sets: the text after the operation)
    assert too_large.errors == (errors.FieldError("__model__", "the document is too large"),)
    assert errors.ValidationError("the session has ended").errors == (
        errors.FieldError("__model__", "the session has ended"),
    )
    # Errors that set their field errors keep them, none included.
    assert errors.validation_error("Order is invalid", []).errors == ()
    assert errors.DocumentDecodeError("a document of Order does not fit").errors == ()
    listed = errors.validation_error("x", [errors.FieldError("email", "must be an email")])
    assert listed.errors == (errors.FieldError("email", "must be an email"),)
    assert copy.copy(listed).errors == listed.errors
    assert errors.ValidationError.errors == ()


def test_messages_name_a_class_with_the_article_it_is_read_with() -> None:
    # (#604: "create() of a Order")
    from bsonic._utils import with_article

    cases = {
        "Order": "an Order",
        "AuditEntry": "an AuditEntry",
        "Invoice": "an Invoice",
        "User": "a User",
        "Unit": "a Unit",
        "Update": "an Update",
        "Unique": "a Unique",
        "Union": "a Union",
        "Universe": "a Universe",
        "UnauthorizedError": "an UnauthorizedError",
        "Unexpected": "an Unexpected",
        "Unavailable": "an Unavailable",
        "Uninitialized": "an Uninitialized",
        "Unimplemented": "an Unimplemented",
        "Unordered": "an Unordered",
        "Unary": "a Unary",
        "UnaryOp": "a UnaryOp",
        "Unanimous": "a Unanimous",
        "Unidirectional": "a Unidirectional",
        "Unimodal": "a Unimodal",
        "int": "an int",
        "str": "a str",
        "ObjectId": "an ObjectId",
        "SKU": "an SKU",
        "URL": "a URL",
        "HTTPError": "an HTTPError",
    }
    assert {name: with_article(name) for name in cases} == cases

    class Order(bsonic.Model, collection="orders"):
        total: bsonic.Attr[int] = bsonic.field(default=0)

    with pytest.raises(TypeError, match=r"^copy.replace\(\) of an Order got unexpected field\(s\) bogus$"):
        Order().__replace__(bogus=1)  # pyrefly: ignore[unexpected-keyword]
