"""SCIM bulk delete planning with dependency order and atomic apply.

A bulk document is a list of delete operations: method, target path, bulk
identifier and up to three dependencies.  Identifiers are unique, dependencies
must name other operations of the same document, and the plan order keeps every
dependency before its dependent while independent operations stay in document
order.  Cyclic documents are refused before anything is removed, a missing
target answers not found and does not stop later operations, and a refusal
leaves the directory exactly as it arrived.  A request walks parse,
dependencies, order, apply and response.
"""

from __future__ import annotations

import re

ERROR = "invalid bulk request"
STAGES = ("parse", "dependencies", "order", "apply", "response")
MAX_OPERATIONS = 10
MAX_DEPENDENCIES = 3
PATH_PATTERN = re.compile(r"/(Users|Groups)/[0-9]{1,6}")
BULK_PATTERN = re.compile(r"[a-z0-9]{2,8}")
OP_FIELDS = ("op", "path", "bulkId", "dependsOn")


def _text(value, limit):
    try:
        text = str(value).encode("ascii").decode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(ERROR) from exc
    if not 1 <= len(text) <= limit:
        raise ValueError(ERROR)
    return text


def parse_bulk(text):
    """Read one bulk document into an ordered tuple of operations."""
    lines = _text(text, 8000).split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    operations = []
    for line in lines:
        if not line or line != line.strip():
            raise ValueError(ERROR)
        fields = {}
        for segment in line.split("|"):
            if "=" not in segment:
                raise ValueError(ERROR)
            key, _, value = segment.partition("=")
            if key not in OP_FIELDS or key in fields:
                raise ValueError(ERROR)
            fields[key] = value
        if set(fields) - {"dependsOn"} != {"op", "path", "bulkId"}:
            raise ValueError(ERROR)
        if fields["op"] != "delete":
            raise ValueError(ERROR)
        if not PATH_PATTERN.fullmatch(fields["path"]):
            raise ValueError(ERROR)
        if not BULK_PATTERN.fullmatch(fields["bulkId"]):
            raise ValueError(ERROR)
        dependencies = ()
        if "dependsOn" in fields:
            parts = fields["dependsOn"].split(",")
            if not 1 <= len(parts) <= MAX_DEPENDENCIES:
                raise ValueError(ERROR)
            for part in parts:
                if not BULK_PATTERN.fullmatch(part):
                    raise ValueError(ERROR)
            dependencies = tuple(parts)
        operations.append({
            "op": "delete",
            "path": fields["path"],
            "bulkId": fields["bulkId"],
            "dependsOn": dependencies,
        })
    if not 1 <= len(operations) <= MAX_OPERATIONS:
        raise ValueError(ERROR)
    identifiers = [op["bulkId"] for op in operations]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError(ERROR)
    return tuple(operations)


def resolve_dependencies(ops):
    """Check every dependency names another operation of the same document."""
    result = {"state": "rejected", "reason": "", "edges": {}}
    if not isinstance(ops, (list, tuple)) or not ops:
        result["reason"] = "malformed_operations"
        return result
    known = {op["bulkId"] for op in ops}
    edges = {}
    for op in ops:
        for dependency in op["dependsOn"]:
            if dependency not in known:
                result["reason"] = "unknown_dependency"
                return result
            if dependency == op["bulkId"]:
                result["reason"] = "self_dependency"
                return result
        edges[op["bulkId"]] = tuple(op["dependsOn"])
    result.update(state="ok", edges=edges)
    return result


def plan_order(ops):
    """Order operations so that dependencies come first."""
    if not isinstance(ops, (list, tuple)) or not ops:
        raise ValueError(ERROR)
    index = {op["bulkId"]: pos for pos, op in enumerate(ops)}
    for op in ops:
        for dependency in op["dependsOn"]:
            if dependency not in index or dependency == op["bulkId"]:
                raise ValueError(ERROR)
    children = {bulk: [] for bulk in index}
    degree = {bulk: 0 for bulk in index}
    for op in ops:
        for dependency in op["dependsOn"]:
            degree[op["bulkId"]] += 1
            children[dependency].append(op["bulkId"])
    ready = sorted((bulk for bulk, count in degree.items() if count == 0),
                   key=lambda bulk: index[bulk])
    order = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for child in children[current]:
            degree[child] -= 1
            if degree[child] == 0:
                ready.append(child)
        ready.sort(key=lambda bulk: index[bulk])
    if len(order) != len(ops):
        raise ValueError(ERROR)
    by_id = {op["bulkId"]: op for op in ops}
    return [by_id[bulk] for bulk in order]


def apply_delete(op, directory):
    """Delete one target from the directory."""
    result = {"bulkId": op["bulkId"], "path": op["path"], "status": 204}
    if not isinstance(directory, dict) or op["path"] not in directory:
        result["status"] = 404
        return result
    del directory[op["path"]]
    return result


def execute_bulk(plan, directory):
    """Apply every planned operation, reporting each target once."""
    results = []
    for op in plan:
        results.append(apply_delete(op, directory))
    return results


def bulk_response(results):
    """Summarise per operation outcomes in plan order."""
    done = 0
    failed = 0
    identifiers = []
    for item in results:
        identifiers.append(item["bulkId"])
        if item["status"] == 204:
            done += 1
        else:
            failed += 1
    return {"done": done, "failed": failed, "ids": tuple(identifiers)}


def _reject(result, stage, reason):
    result["state"] = "rejected"
    result["stage"] = stage
    result["reason"] = reason
    result["stages"] = list(STAGES[: STAGES.index(stage) + 1])
    result["applied"] = ()
    result["skipped"] = ()
    return result


def run_bulk(text, directory):
    """Walk parse, dependencies, order, apply and response."""
    result = {
        "state": "rejected",
        "stage": "parse",
        "reason": "",
        "stages": [],
        "applied": (),
        "skipped": (),
        "done": 0,
        "failed": 0,
    }
    try:
        operations = parse_bulk(text)
    except (TypeError, ValueError):
        return _reject(result, "parse", "malformed_bulk")
    graph = resolve_dependencies(operations)
    if graph["state"] != "ok":
        return _reject(result, "dependencies", graph["reason"])
    try:
        ordered = plan_order(operations)
    except (TypeError, ValueError):
        return _reject(result, "order", "unresolvable_order")
    results = execute_bulk(ordered, directory)
    summary = bulk_response(results)
    applied = tuple(item["bulkId"] for item in results if item["status"] == 204)
    skipped = tuple(item["bulkId"] for item in results if item["status"] != 204)
    result.update(
        state="accepted",
        stage="response",
        stages=list(STAGES),
        applied=applied,
        skipped=skipped,
        done=summary["done"],
        failed=summary["failed"],
    )
    return result
