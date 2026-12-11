"""Deterministic validation; no AI calls, SQL generation or script execution."""
from __future__ import annotations
import json
import math
import operator
import re
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from jsonschema import Draft202012Validator
from .model import Micro, Template
from .readers import Location, blank, read_table

INT = re.compile(r"[+-]?(?:0|[1-9][0-9]*)\Z")
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
SCHEMA_TYPES = {"int": "integer", "number": "number", "str": "string", "bool": "boolean",
                "list": "array", "map": "object"}

def coerce(v, kind):
    if kind == "int":
        if type(v) is int:
            return v
        if type(v) is float and math.isfinite(v) and v.is_integer():
            return int(v)
        if isinstance(v, str) and INT.fullmatch(v.strip()):
            return int(v)
    elif kind == "number":
        if type(v) in (int, float) and (type(v) is int or math.isfinite(v)):
            return v
        if isinstance(v, str) and NUMBER.fullmatch(v.strip()):
            value = float(v)
            if math.isfinite(value):
                return value
    elif kind == "bool":
        if type(v) is bool:
            return v
        if isinstance(v, str) and v.lower() in ("true", "false"):
            return v.lower() == "true"
    elif kind == "str" and isinstance(v, str):
        return v
    elif kind == "list" and isinstance(v, list):
        return v
    elif kind == "map" and isinstance(v, dict):
        return v
    raise ValueError(f"expected {kind}, got {v!r}")

def numeric(v):
    if type(v) not in (int, float, str) or (isinstance(v, str) and not NUMBER.fullmatch(v.strip())):
        raise ValueError("expected finite number")
    try:
        n = Decimal(str(v))
    except InvalidOperation as exc:
        raise ValueError("expected finite number") from exc
    if not n.is_finite():
        raise ValueError("expected finite number")
    return n

def micro(v, spec):
    if not isinstance(v, str):
        raise ValueError("micro format expects string")
    parts = v.split(spec.sep)
    if any(not p.strip() for p in parts):
        raise ValueError("empty micro component")
    if spec.pair_sep is None:
        return [coerce(p.strip(), spec.item_type) for p in parts]
    result = []
    for p in parts:
        pair = p.split(spec.pair_sep)
        if len(pair) != 2 or any(not x.strip() for x in pair):
            raise ValueError("expected one key/value pair")
        result.append({"key": coerce(pair[0].strip(), spec.key_type),
                       "val": coerce(pair[1].strip(), spec.val_type)})
    return result

def schema_for(r):
    if r.kind == "type":
        return {"type": SCHEMA_TYPES[r.value]}
    if r.kind == "enum":
        return {"enum": r.value}
    if r.kind == "pattern":
        return {"type": "string", "pattern": r.value}
    return None

@lru_cache(maxsize=4096)
def validator(serialized):
    schema = json.loads(serialized)
    # Keep regex semantics stable across optional engines.
    if "pattern" not in schema:
        try:
            from jsonschema_rs import Draft202012Validator as RustValidator
        except ImportError:
            pass
        else:
            return RustValidator(schema)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)

def confirmed_type(table, field):
    return next((r.value for r in table.fields.get(field, [])
                 if r.kind == "type" and r.path == "value" and r.confirmed), None)

def comparable(v, kind=None):
    if blank(v):
        raise ValueError("missing check input")
    # Preserve numeric precision for keys; no float conversion of numeric text.
    if kind == "number":
        return ("number", numeric(v))
    v = coerce(v, kind) if kind else v
    if type(v) in (int, float):
        return ("number", numeric(v))
    if isinstance(v, str):
        return ("str", v)
    if type(v) is bool:
        return ("bool", v)
    raise ValueError("key must be scalar")

@dataclass
class Issue:
    severity: str
    code: str
    table: str
    rule: str
    message: str
    location: Location
    source: str = "manual"
    evidence: str = ""

    def to_dict(self):
        d = asdict(self)
        d["position"] = str(self.location)
        return d

@dataclass
class Report:
    issues: list[Issue]
    confirmed_rules: int
    candidate_rules: int
    rows: dict[str, int]
    unconfirmed_tables: list[str]
    operational_failure: bool = False

    def to_dict(self):
        errors = sum(i.severity == "error" for i in self.issues)
        warnings = sum(i.severity == "warning" for i in self.issues)
        status = ("incomplete" if self.operational_failure else "failed" if errors else
                  "draft" if self.unconfirmed_tables else
                  "passed_with_warnings" if warnings else "passed")
        return {"status": status, "errors": errors, "warnings": warnings,
                "confirmed_rules": self.confirmed_rules, "candidate_rules": self.candidate_rules,
                "rows": self.rows, "unconfirmed_tables": self.unconfirmed_tables,
                "issues": [i.to_dict() for i in self.issues]}

def validate(template: Template, root: Path) -> Report:
    issues, datasets, indexes = [], {}, {}
    all_rules = {n: [r for rs in t.fields.values() for r in rs] + t.table_checks
                 for n, t in template.tables.items()}
    active = sum(r.confirmed for rs in all_rules.values() for r in rs)
    pending = sum(not r.confirmed for rs in all_rules.values() for r in rs)
    draft = [n for n, rs in all_rules.items() if not any(r.confirmed for r in rs)]
    incomplete = False

    def emit(t, rid, code, msg, loc, rule=None, severity=None):
        issues.append(Issue(severity or ("error" if rule is None or rule.confirmed else "warning"),
                            code, t, rid, msg, loc, rule.source if rule else "manual",
                            rule.evidence if rule else ""))

    for n, table in template.tables.items():
        try:
            data = read_table(root, table)
        except Exception as exc:
            incomplete = True
            emit(n, "load", "LOAD_ERROR", str(exc), Location(table.file))
            continue
        datasets[n] = data
        for code, msg, loc in data.issues:
            emit(n, "load", code, msg, loc, severity="error" if code == "CELL_ERROR" else "warning")
        if not data.rows and not table.allow_empty:
            emit(n, "load", "EMPTY_TABLE", "no data rows", data.location)
        for f, rules in table.fields.items():
            if f not in data.fields and data.rows:
                for j, r in enumerate(rules):
                    if r.kind == "required":
                        emit(n, f"{f}[{j}]", "MISSING_FIELD", f"field {f!r} is absent", data.location, r)

    def reference_keys(t, f):
        k = (t, f)
        if k not in indexes:
            if t not in datasets or f not in datasets[t].fields:
                raise ValueError(f"reference target {t}.{f} unavailable")
            target = template.tables[t]
            indexes[k] = {comparable(row.values.get(f), confirmed_type(target, f))
                          for row in datasets[t].rows}
        return indexes[k]

    for n, data in datasets.items():
        table = template.tables[n]
        for row in data.rows:
            for name, rules in table.fields.items():
                raw, loc = row.values.get(name), row.loc(name)
                codecs = [r for r in rules if r.kind == "micro"]
                codec = next((r for r in codecs if r.confirmed), None)
                if codec is None and len(codecs) == 1:
                    codec = codecs[0]
                for j, r in enumerate(rules):
                    rid = f"{name}[{j}]"
                    try:
                        if r.kind == "required":
                            if blank(raw):
                                raise ValueError("required value missing")
                            continue
                        if blank(raw):
                            continue
                        if r.kind == "micro":
                            micro(raw, Micro.model_validate(r.value))
                            continue
                        if r.path == "value":
                            targets = [(raw, "")]
                        else:
                            if codec is None:
                                raise ValueError("no unambiguous micro decoder")
                            decoded = micro(raw, Micro.model_validate(codec.value))
                            targets = [(v if r.path == "item" else v[r.path], f"[{i}].{r.path}")
                                       for i, v in enumerate(decoded)]
                        for v, component in targets:
                            try:
                                if r.kind == "ref":
                                    keys = reference_keys(r.target_table, r.target_field)
                                    typ = confirmed_type(template.tables[r.target_table], r.target_field)
                                    if comparable(v, typ) not in keys:
                                        raise ValueError(f"reference {v!r} not in {r.target_table}.{r.target_field}")
                                elif r.kind in ("min", "max"):
                                    number, bound = numeric(v), numeric(r.value)
                                    if (r.kind == "min" and number < bound) or (r.kind == "max" and number > bound):
                                        raise ValueError(f"{number} violates {r.kind}={bound}")
                                else:
                                    typ = r.value if r.kind == "type" else (
                                        confirmed_type(table, name) if r.path == "value" else None)
                                    value = coerce(v, typ) if typ else v
                                    schema = schema_for(r)
                                    if schema is None or not validator(json.dumps(schema, sort_keys=True)).is_valid(value):
                                        raise ValueError(f"{v!r} violates {r.kind}={r.value!r}")
                            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                                emit(n, rid, r.kind.upper(), f"{component} {exc}".strip(), loc, r)
                    except (ValueError, TypeError, KeyError, OverflowError) as exc:
                        emit(n, rid, r.kind.upper(), str(exc), loc, r)
        for j, check in enumerate(table.table_checks):
            rid, fields = f"table_checks[{j}]", check.referenced_fields()
            missing = [f for f in fields if f not in data.fields]
            if missing:
                emit(n, rid, "CHECK_INPUT", f"missing check fields: {missing}", data.location, check)
                continue
            seen, groups = {}, {}
            ops = {"eq": operator.eq, "ne": operator.ne, "lt": operator.lt,
                   "le": operator.le, "gt": operator.gt, "ge": operator.ge}
            for row in data.rows:
                def key(f):
                    return comparable(row.values.get(f), confirmed_type(table, f))
                try:
                    if check.kind == "unique":
                        k = tuple(key(f) for f in check.fields)
                        if k in seen:
                            emit(n, rid, "DUPLICATE", f"duplicate key; first at {seen[k]}",
                                 row.loc(check.fields[0]), check)
                        else:
                            seen[k] = row.loc(check.fields[0])
                    elif check.kind == "group_sum":
                        k = tuple(key(f) for f in check.group_by)
                        val = numeric(row.values.get(check.target))
                        total, first = groups.get(k, (Decimal(0), row.loc(check.target)))
                        groups[k] = (total + val, first)
                    else:
                        if check.op in ("eq", "ne"):
                            left, right = key(check.left), key(check.right)
                        else:
                            left, right = numeric(row.values.get(check.left)), numeric(row.values.get(check.right))
                        if not ops[check.op](left, right):
                            emit(n, rid, "EXPR", f"{check.left} {check.op} {check.right} is false",
                                 row.loc(check.left), check)
                except (ValueError, TypeError, InvalidOperation, OverflowError) as exc:
                    emit(n, rid, "CHECK_INPUT", str(exc), row.loc(fields[0]), check)
            if check.kind == "group_sum":
                for k, (total, loc) in groups.items():
                    if abs(total - numeric(check.equals)) > numeric(check.tolerance):
                        emit(n, rid, "GROUP_SUM", f"group {k}: sum={total}, expected {check.equals}", loc, check)
    return Report(issues, active, pending, {n: len(d.rows) for n, d in datasets.items()}, draft, incomplete)
