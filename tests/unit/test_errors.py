"""The exception hierarchy, and errors as values (pickling, copying)."""

from __future__ import annotations

import copy
import pickle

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
