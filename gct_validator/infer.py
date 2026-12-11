"""Sample-based candidates. Do not infer hard bounds or enum from observations."""
from pathlib import Path
import re
from .engine import coerce, micro
from .model import Check, Micro, Rule, Template
from .readers import blank, read_table

TYPE_ALIASES = {"int": "int", "int32": "int", "int64": "int", "integer": "int",
                "float": "number", "double": "number", "number": "number",
                "string": "str", "str": "str", "bool": "bool", "boolean": "bool",
                "array": "list", "list": "list", "dict": "map", "map": "map",
                "整数": "int", "字符串": "str", "布尔": "bool", "浮点": "number"}

def guess_type(values):
    # A textual identifier with leading zeroes must not be inferred as a number.
    # Explicitly documented numeric types still remain available for review.
    if values and all(isinstance(v, str) for v in values) and any(
        re.fullmatch(r"[+-]?0[0-9]+", v.strip()) for v in values
    ):
        return "str"
    for typ in ("bool", "int", "number", "str", "list", "map"):
        try:
            for v in values:
                coerce(v, typ)
        except (ValueError, TypeError, OverflowError):
            continue
        return typ
    return None

def guess_micro(values):
    if not values or not all(isinstance(v, str) for v in values):
        return None
    for sep in ("|", ",", ";"):
        if not any(sep in v for v in values):
            continue
        parts = [p.strip() for v in values for p in v.split(sep)]
        if any(not p for p in parts):
            continue
        if all(p.count(":") == 1 for p in parts):
            pairs = [p.split(":") for p in parts]
            k = guess_type([p[0].strip() for p in pairs])
            v = guess_type([p[1].strip() for p in pairs])
            if k in ("int", "number") and v in ("int", "number"):
                return Micro(sep=sep, pair_sep=":", key_type=k, val_type=v).model_dump(exclude_none=True, exclude_defaults=True)
        typ = guess_type(parts)
        if typ in ("int", "number"):
            return Micro(sep=sep, item_type=typ).model_dump(exclude_none=True, exclude_defaults=True)
    return None

def append_candidate(rules, rule):
    signature = rule.model_dump(exclude={"source", "evidence", "confirmed"})
    if any(r.model_dump(exclude={"source", "evidence", "confirmed"}) == signature and
           r.source == rule.source and r.evidence == rule.evidence for r in rules):
        return
    rules.append(rule)

def infer(template: Template, root: Path, limit=1000):
    if limit < 1:
        raise ValueError("sample limit must be positive")
    out = template.model_copy(deep=True)
    for name, table in out.tables.items():
        data = read_table(root, table)
        if any(code == "CELL_ERROR" for code, _, _ in data.issues):
            raise ValueError(f"{name}: resolve Excel error cells before inference")
        rows = data.rows[:limit]
        for field in data.fields:
            rules = table.fields.setdefault(field, [])
            values = [r.values.get(field) for r in rows if not blank(r.values.get(field))]
            evidence = f"{table.file}; {len(values)} nonempty values in {len(rows)} sampled records"
            declared = TYPE_ALIASES.get(str(data.declared_types.get(field, "")).strip().lower())
            if declared:
                append_candidate(rules, Rule(kind="type", value=declared, source="sample",
                                             evidence=f"{table.file} type_row={table.type_row} field={field}"))
            if not values:
                continue
            typ = guess_type(values)
            if typ:
                append_candidate(rules, Rule(kind="type", value=typ, source="sample", evidence=evidence))
            if len(values) == len(rows):
                append_candidate(rules, Rule(kind="required", source="sample", evidence=evidence))
            spec = guess_micro(values)
            if spec:
                try:
                    for v in values:
                        micro(v, Micro.model_validate(spec))
                except ValueError:
                    pass
                else:
                    append_candidate(rules, Rule(kind="micro", value=spec, source="sample", evidence=evidence))
            if (field.lower() == "id" or field.lower().endswith("_id")) and typ in ("int", "str") and len(values) == len(rows):
                normalized = [coerce(v, typ) for v in values]
                if len(set(normalized)) == len(rows) and rows and not any(c.kind == "unique" and c.fields == [field] for c in table.table_checks):
                    table.table_checks.append(Check(kind="unique", fields=[field], source="sample", evidence=evidence))
    # Include default-valued containers modified in place, without irrelevant
    # operator parameters. Pydantic's exclude_unset drops such containers.
    payload = {"version": out.version, "tables": {}}
    for n, t in out.tables.items():
        d = t.model_dump(exclude={"fields", "table_checks"}, exclude_unset=True)
        d["fields"] = {f: [r.model_dump(exclude_unset=True) for r in rs] for f, rs in t.fields.items()}
        d["table_checks"] = [c.model_dump(exclude_unset=True) for c in t.table_checks]
        payload["tables"][n] = d
    return Template.model_validate(payload)
