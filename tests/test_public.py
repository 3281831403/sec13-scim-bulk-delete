"""Public smoke tests for SCIM bulk delete."""

from __future__ import annotations

import pytest

from scimbulk import (
    STAGES,
    apply_delete,
    bulk_response,
    execute_bulk,
    parse_bulk,
    plan_order,
    resolve_dependencies,
    run_bulk,
)

DOC = (
    "op=delete|path=/Users/101|bulkId=d1\n"
    "op=delete|path=/Users/102|bulkId=d2\n"
    "op=delete|path=/Groups/201|bulkId=d3|dependsOn=d1\n"
)
REVERSED = (
    "op=delete|path=/Groups/201|bulkId=d3|dependsOn=d1\n"
    "op=delete|path=/Users/101|bulkId=d1\n"
)
CYCLE = (
    "op=delete|path=/Users/101|bulkId=d1|dependsOn=d2\n"
    "op=delete|path=/Users/102|bulkId=d2|dependsOn=d1\n"
)


def _directory():
    return {"/Users/101": {"id": 101}, "/Users/102": {"id": 102},
            "/Groups/201": {"id": 201}}


def test_document_shape_and_identifiers() -> None:
    operations = parse_bulk(DOC)
    assert [op["bulkId"] for op in operations] == ["d1", "d2", "d3"]
    assert operations[2]["dependsOn"] == ("d1",)
    with pytest.raises(ValueError):
        parse_bulk(DOC + "op=delete|path=/Users/103|bulkId=d1\n")
    with pytest.raises(ValueError):
        parse_bulk("op=patch|path=/Users/101|bulkId=d1\n")
    with pytest.raises(ValueError):
        parse_bulk("op=delete|path=/Devices/1|bulkId=d1\n")
    with pytest.raises(ValueError):
        parse_bulk("op=delete|path=/Users/101|bulkId=D1\n")
    with pytest.raises(ValueError):
        parse_bulk("op=delete|path=/Users/101|bulkId=d1|dependsOn=d2,d3,d4,d5\n")
    with pytest.raises(ValueError):
        parse_bulk("".join(
            "op=delete|path=/Users/%d|bulkId=d%d\n" % (index, index)
            for index in range(11)
        ))


def test_dependencies_and_plan_order() -> None:
    operations = parse_bulk(DOC)
    graph = resolve_dependencies(operations)
    assert graph["state"] == "ok"
    assert graph["edges"] == {"d1": (), "d2": (), "d3": ("d1",)}
    assert resolve_dependencies(parse_bulk(
        "op=delete|path=/Users/101|bulkId=d1|dependsOn=d9\n"))["reason"] == (
        "unknown_dependency"
    )
    assert resolve_dependencies(parse_bulk(
        "op=delete|path=/Users/101|bulkId=d1|dependsOn=d1\n"))["reason"] == (
        "self_dependency"
    )
    assert [op["bulkId"] for op in plan_order(parse_bulk(REVERSED))] == ["d1", "d3"]
    assert [op["bulkId"] for op in plan_order(operations)] == ["d1", "d2", "d3"]
    with pytest.raises(ValueError):
        plan_order(parse_bulk(CYCLE))


def test_apply_and_partial_failure() -> None:
    directory = _directory()
    first = apply_delete(parse_bulk(DOC)[0], directory)
    assert first["status"] == 204
    assert "/Users/101" not in directory
    missing = apply_delete(parse_bulk(DOC)[1], directory)
    assert missing["status"] == 204
    absent = apply_delete({"bulkId": "d9", "path": "/Users/999"}, directory)
    assert absent["status"] == 404
    assert "/Users/999" not in directory
    fresh = _directory()
    results = execute_bulk(parse_bulk(
        "op=delete|path=/Users/999|bulkId=d1\n"
        "op=delete|path=/Users/101|bulkId=d2\n"
    ), fresh)
    assert [item["status"] for item in results] == [404, 204]
    assert "/Users/101" not in fresh
    assert bulk_response(results) == {"done": 1, "failed": 1, "ids": ("d1", "d2")}


def test_failed_plan_leaves_directory_alone() -> None:
    directory = _directory()
    before = dict(directory)
    rejected = run_bulk(CYCLE, directory)
    assert rejected["state"] == "rejected"
    assert rejected["stage"] == "order"
    assert rejected["stages"] == ["parse", "dependencies", "order"]
    assert rejected["reason"] == "unresolvable_order"
    assert directory == before
    assert rejected["applied"] == ()
    assert rejected["skipped"] == ()
    assert rejected["done"] == 0
    assert rejected["failed"] == 0


def test_full_walk_summary_and_rollback() -> None:
    directory = _directory()
    accepted = run_bulk(DOC, directory)
    assert accepted["state"] == "accepted"
    assert accepted["stage"] == "response"
    assert accepted["stages"] == list(STAGES)
    assert accepted["applied"] == ("d1", "d2", "d3")
    assert accepted["skipped"] == ()
    assert accepted["done"] == 3
    assert accepted["failed"] == 0
    assert directory == {}
    duplicate = run_bulk(DOC + "op=delete|path=/Users/103|bulkId=d1\n", _directory())
    assert duplicate["stage"] == "parse"
    assert duplicate["reason"] == "malformed_bulk"
    assert duplicate["applied"] == ()
    other = _directory()
    absent = run_bulk(
        "op=delete|path=/Users/999|bulkId=d1\n"
        "op=delete|path=/Users/101|bulkId=d2\n",
        other,
    )
    assert absent["state"] == "accepted"
    assert absent["applied"] == ("d2",)
    assert absent["skipped"] == ("d1",)
    assert absent["done"] == 1
    assert absent["failed"] == 1