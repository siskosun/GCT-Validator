"""Read-only data adapters with source locations."""
from __future__ import annotations
import ast
import csv
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from ruamel.yaml import YAML
from .model import Table

MAX_BYTES = 128 * 1024 * 1024
MAX_DEPTH = 100

@dataclass(frozen=True)
class Location:
    file: str
    line: int | None = None
    column: int | None = None
    sheet: str | None = None
    cell: str | None = None
    path: tuple = ()
    def __str__(self):
        if self.cell:
            return f"{self.file}:{self.sheet}!{self.cell}"
        suffix = "".join(f"[{x!r}]" for x in self.path)
        return f"{self.file}:{self.line or '?'}:{self.column or '?'}{suffix}"

@dataclass
class Row:
    values: dict[str, Any]
    location: Location
    locations: dict[str, Location] = field(default_factory=dict)
    def loc(self, name):
        return self.locations.get(name, self.location)

@dataclass
class Data:
    rows: list[Row]
    fields: list[str]
    location: Location
    issues: list[tuple[str, str, Location]] = field(default_factory=list)
    declared_types: dict[str, Any] = field(default_factory=dict)

def blank(v):
    return v is None or (isinstance(v, str) and not v.strip())

def safe_path(root: Path, filename: str):
    relative = Path(filename)
    if relative.is_absolute():
        raise ValueError("file must be relative to root")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("file escapes config root")
    if not path.is_file():
        raise ValueError(f"missing file: {filename}")
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("file too large")
    return path

def matrix_data(records, table, sheet=None):
    origin = Location(table.file, sheet=sheet)
    header, names, types, rows = None, [], {}, []
    for n, values in records:
        if n == table.type_row:
            types = dict(enumerate(values))
        if n == table.header_row:
            header = [None if blank(v) else str(v).strip() for v in values]
            names = [h for h in header if h is not None]
            if not names or len(names) != len(set(names)):
                raise ValueError(f"{origin}: missing or duplicate header at row {n}")
        if n < table.first_data_row:
            continue
        if header is None:
            raise ValueError("header row not found")
        if all(blank(v) for v in values):
            continue
        locs, data = {}, {}
        for i in range(max(len(header), len(values))):
            name = header[i] if i < len(header) else None
            value = values[i] if i < len(values) else None
            loc = Location(table.file, n, i+1, sheet,
                           f"{get_column_letter(i+1)}{n}" if sheet else None)
            if name is None:
                if not blank(value):
                    raise ValueError(f"{loc}: data under unnamed column")
                continue
            locs[name], data[name] = loc, None if value == "" else value
        rows.append(Row(data, Location(table.file, n, sheet=sheet), locs))
    if header is None:
        raise ValueError("header row not found")
    return Data(rows, names, origin, declared_types={
        name: types[i] for i, name in enumerate(header) if name is not None and i in types})

def read_csv(path, table):
    if table.sheet is not None:
        raise ValueError("CSV/TSV has no sheets")
    with path.open(encoding=table.encoding, newline="") as f:
        reader = csv.reader(f, delimiter="\t" if path.suffix.lower() == ".tsv" else ",", strict=True)
        def rows():
            while True:
                n = reader.line_num + 1
                try:
                    values = next(reader)
                except StopIteration:
                    break
                yield n, values
        return matrix_data(rows(), table)

def choose_sheet(names, requested):
    if requested is None and len(names) != 1:
        raise ValueError(f"choose a sheet explicitly: {names}")
    name = requested or names[0]
    if name not in names:
        raise ValueError(f"unknown sheet: {name}")
    return name

def read_excel(path, table):
    ext = path.suffix.lower()
    try:
        from python_calamine import CalamineWorkbook
    except ImportError:
        CalamineWorkbook = None
    if CalamineWorkbook is not None:
        book = CalamineWorkbook.from_path(str(path))
        try:
            name = choose_sheet(book.sheet_names, table.sheet)
            values = book.get_sheet_by_name(name).to_python(skip_empty_area=False)
            data = matrix_data(enumerate(values, 1), table, name)
        finally:
            book.close()
    else:
        if ext not in (".xlsx", ".xlsm"):
            raise ValueError("install gct-validator[fast] for this workbook format")
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            name = choose_sheet(book.sheetnames, table.sheet)
            data = matrix_data(enumerate(book[name].values, 1), table, name)
        finally:
            book.close()
    if ext in (".xlsx", ".xlsm"):
        formulas = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        cached = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            for raw, vals in zip(formulas[name].iter_rows(), cached[name].iter_rows()):
                for f, v in zip(raw, vals):
                    if getattr(f, "row", 0) < table.first_data_row:
                        continue
                    loc = Location(table.file, f.row, f.column, name, f.coordinate)
                    if f.data_type == "f" and v.value is None:
                        data.issues.append(("FORMULA_NO_CACHE", "formula has no cached value", loc))
                    if getattr(v, "data_type", None) == "e":
                        data.issues.append(("CELL_ERROR", f"Excel error: {v.value}", loc))
        finally:
            formulas.close()
            cached.close()
    else:
        data.issues.append(("FORMULA_UNCHECKED", "formula cache cannot be audited for this format", data.location))
    return data

def no_duplicates(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError(f"duplicate object key: {k!r}")
        result[k] = v
    return result

def plain(v, depth=0, ancestors=frozenset()):
    if depth > MAX_DEPTH or id(v) in ancestors:
        raise ValueError("cyclic or deeply nested data")
    if isinstance(v, (list, dict)):
        ancestors = ancestors | {id(v)}
        if isinstance(v, list):
            return [plain(x, depth+1, ancestors) for x in v]
        result = {}
        for k, x in v.items():
            if not isinstance(k, (str, int)) or isinstance(k, bool):
                raise ValueError("only string/integer keys supported")
            result[k] = plain(x, depth+1, ancestors)
        return result
    if v is None or isinstance(v, (str, bool, int)):
        return v
    if isinstance(v, float) and math.isfinite(v):
        return v
    raise ValueError(f"unsupported or nonfinite literal: {type(v).__name__}")

def read_python(text, file):
    tree = ast.parse(text, filename=file)
    if len(tree.body) != 1:
        raise ValueError("Python config must contain exactly one literal or assignment")
    stmt = tree.body[0]
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        node = stmt.value
    elif isinstance(stmt, ast.Expr):
        node = stmt.value
    else:
        raise ValueError("only literal or single name assignment supported")
    locs = {}
    def walk(n, p, depth=0):
        if depth > MAX_DEPTH:
            raise ValueError("maximum nesting exceeded")
        locs[p] = Location(file, n.lineno, n.col_offset+1, path=p)
        if isinstance(n, ast.Constant):
            return plain(n.value)
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd)) and isinstance(n.operand, ast.Constant):
            v = n.operand.value
            if type(v) in (int, float):
                return plain(-v if isinstance(n.op, ast.USub) else v)
        if isinstance(n, (ast.List, ast.Tuple)):
            return [walk(v, p+(i,), depth+1) for i, v in enumerate(n.elts)]
        if isinstance(n, ast.Dict):
            result = {}
            for key, val in zip(n.keys, n.values):
                if not isinstance(key, ast.Constant) or type(key.value) not in (str, int):
                    raise ValueError("nonliteral dictionary key")
                if key.value in result:
                    raise ValueError("duplicate dictionary key")
                result[key.value] = walk(val, p+(key.value,), depth+1)
            return result
        raise ValueError(f"unsupported Python syntax {type(n).__name__} at line {n.lineno}")
    return walk(node, ()), locs

def read_yaml(text, file):
    yaml = YAML(typ="rt")
    yaml.allow_duplicate_keys = False
    v = yaml.load(text)
    locs = {}
    def walk(obj, p, line=0, col=0, depth=0, ancestors=frozenset()):
        if depth > MAX_DEPTH or id(obj) in ancestors:
            raise ValueError("cyclic or deeply nested YAML")
        locs[p] = Location(file, line+1, col+1, path=p)
        if isinstance(obj, (list, dict)):
            if getattr(obj, "merge", None) or getattr(getattr(obj, "anchor", None), "value", None):
                raise ValueError("YAML merges/anchors unsupported")
            ancestors = ancestors | {id(obj)}
            if isinstance(obj, dict):
                for k, val in obj.items():
                    l, c = obj.lc.value(k)
                    walk(val, p+(k,), l, c, depth+1, ancestors)
            else:
                for i, val in enumerate(obj):
                    l, c = obj.lc.item(i)
                    walk(val, p+(i,), l, c, depth+1, ancestors)
    walk(v, ())
    return plain(v), locs

def structured_data(value, locations, table):
    p = tuple(table.record_path)
    for part in p:
        value = value[part]
    def loc(path):
        return locations.get(path, Location(table.file, path=path))
    if isinstance(value, list):
        records = enumerate(value)
        if table.key_field:
            raise ValueError("key_field requires keyed object")
    elif isinstance(value, dict) and table.key_field:
        records = value.items()
    else:
        raise ValueError("record_path must select array of records or keyed object with key_field")
    names, rows = {}, []
    for key, record in records:
        base = p+(key,)
        if not isinstance(record, dict) or any(not isinstance(k, str) for k in record):
            raise ValueError(f"{loc(base)}: expected record with string field names")
        data = dict(record)
        if table.key_field:
            if table.key_field in data and data[table.key_field] != key:
                raise ValueError(f"{loc(base)}: conflicting record key")
            data[table.key_field] = key
        names.update(dict.fromkeys(data))
        rows.append(Row(data, loc(base), {n: loc(base+(n,)) if n in record else loc(base) for n in data}))
    return Data(rows, list(names), loc(p))

def read_structured(path, table):
    text = path.read_text(encoding=table.encoding)
    ext = path.suffix.lower()
    if ext == ".json":
        value = json.loads(text, object_pairs_hook=no_duplicates)
        locs = {}
    elif ext == ".json5":
        import json5
        value = json5.loads(text, allow_duplicate_keys=False)
        locs = {}
    elif ext in (".yaml", ".yml"):
        value, locs = read_yaml(text, table.file)
    elif ext == ".py":
        value, locs = read_python(text, table.file)
    else:
        from .scripts import read_script
        value, locs = read_script(text, table.file, ext)
    return structured_data(plain(value), locs, table)

Reader = Callable[[Path, Table], Data]
READERS: dict[str, Reader] = {
    **dict.fromkeys((".csv", ".tsv"), read_csv),
    **dict.fromkeys((".xlsx", ".xlsm", ".xls", ".xlsb", ".ods"), read_excel),
    **dict.fromkeys((".json", ".json5", ".yaml", ".yml", ".py", ".lua", ".js"), read_structured),
}

def register_reader(extension: str, reader: Reader):
    """Trusted department adapter; never import code named by a template."""
    if not extension.startswith(".") or extension.lower() in READERS:
        raise ValueError("invalid or existing reader extension")
    READERS[extension.lower()] = reader

def read_table(root: Path, table: Table):
    path = safe_path(root, table.file)
    reader = READERS.get(path.suffix.lower())
    if reader is None:
        raise ValueError(f"unsupported format: {path.suffix}")
    return reader(path, table)
