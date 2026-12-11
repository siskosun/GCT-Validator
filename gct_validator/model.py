"""Strict, reviewable YAML contract. Each rule has independent provenance."""
from __future__ import annotations
import math
import re
from pathlib import Path
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from ruamel.yaml import YAML

TYPES = ("int", "number", "str", "bool", "list", "map")

class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

class Micro(Contract):
    sep: str
    pair_sep: str | None = None
    item_type: Literal["int", "number", "str", "bool"] = "str"
    key_type: Literal["int", "number", "str", "bool"] = "str"
    val_type: Literal["int", "number", "str", "bool"] = "str"

    @model_validator(mode="after")
    def separators(self):
        if not self.sep or self.pair_sep == "" or (
            self.pair_sep is not None and
            (self.sep in self.pair_sep or self.pair_sep in self.sep)
        ):
            raise ValueError("micro separators must be nonempty and distinct")
        return self

class Provenance(Contract):
    source: Literal["sample", "doc", "ai_inferred", "manual"] = "manual"
    evidence: str = ""
    confirmed: bool = False

    @model_validator(mode="after")
    def evidence_required(self):
        if self.source != "manual" and not self.evidence.strip():
            raise ValueError("non-manual rules require evidence")
        return self

def finite_number(v):
    return type(v) in (int, float) and (type(v) is int or math.isfinite(v))

class Rule(Provenance):
    kind: Literal["type", "required", "min", "max", "enum", "pattern", "micro", "ref"]
    path: Literal["value", "item", "key", "val"] = "value"
    value: Any = None
    target_table: str | None = None
    target_field: str | None = None

    @model_validator(mode="after")
    def valid_rule(self):
        k, v = self.kind, self.value
        if k == "type" and v not in TYPES:
            raise ValueError("unknown field type")
        if k in ("min", "max") and not finite_number(v):
            raise ValueError("bounds must be finite numbers")
        if k == "required" and (v is not None or self.path != "value"):
            raise ValueError("required takes no value and applies to whole field")
        if k == "enum" and (not isinstance(v, list) or not v or
                            any(not isinstance(x, (str, bool)) and not finite_number(x) for x in v)):
            raise ValueError("enum requires nonempty scalar list")
        if k == "pattern":
            if not isinstance(v, str):
                raise ValueError("pattern must be a string")
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(str(exc)) from exc
        if k == "micro":
            if self.path != "value":
                raise ValueError("micro applies to whole field")
            Micro.model_validate(v)
        if k == "ref":
            if v is not None or not self.target_table or not self.target_field:
                raise ValueError("ref requires target_table and target_field")
        elif self.target_table is not None or self.target_field is not None:
            raise ValueError("target only allowed for ref")
        return self

class Check(Provenance):
    kind: Literal["unique", "group_sum", "expr"]
    fields: list[str] = Field(default_factory=list)
    group_by: list[str] = Field(default_factory=list)
    target: str | None = None
    equals: int | float | None = None
    tolerance: int | float = 0
    left: str | None = None
    right: str | None = None
    op: Literal["eq", "ne", "lt", "le", "gt", "ge"] | None = None

    @model_validator(mode="after")
    def parameters(self):
        allowed = {"unique": {"fields"}, "group_sum": {"group_by", "target", "equals", "tolerance"},
                   "expr": {"left", "right", "op"}}[self.kind]
        if self.model_fields_set - {"kind", "source", "evidence", "confirmed"} - allowed:
            raise ValueError("irrelevant check parameters")
        if self.kind == "unique" and (not self.fields or len(set(self.fields)) != len(self.fields)):
            raise ValueError("unique requires distinct fields")
        if self.kind == "group_sum" and (not self.target or not finite_number(self.equals)
                or not finite_number(self.tolerance) or self.tolerance < 0
                or len(set(self.group_by)) != len(self.group_by)):
            raise ValueError("group_sum requires target, finite equals, nonnegative tolerance")
        if self.kind == "expr" and (not self.left or not self.right or not self.op):
            raise ValueError("expr requires left, right and op")
        return self

    def referenced_fields(self):
        if self.kind == "unique":
            return self.fields
        if self.kind == "group_sum":
            return self.group_by + [self.target]
        return [self.left, self.right]

class Table(Contract):
    file: str
    sheet: str | None = None
    header_row: int = Field(default=1, ge=1)
    data_start_row: int | None = Field(default=None, ge=2)
    type_row: int | None = Field(default=None, ge=1)
    encoding: str = "utf-8-sig"
    record_path: list[str | int] = Field(default_factory=list)
    key_field: str | None = None
    allow_empty: bool = False
    fields: dict[str, list[Rule]] = Field(default_factory=dict)
    table_checks: list[Check] = Field(default_factory=list)

    @property
    def first_data_row(self):
        return self.data_start_row or self.header_row + 1

    @model_validator(mode="after")
    def layout_rules(self):
        if not self.file or self.first_data_row <= self.header_row:
            raise ValueError("invalid file or header/data row layout")
        if self.type_row is not None and (self.type_row == self.header_row or self.type_row >= self.first_data_row):
            raise ValueError("type row must precede data and differ from header")
        for name, rules in self.fields.items():
            if not name.strip():
                raise ValueError("empty field name")
            active = [r for r in rules if r.confirmed]
            for path in ("value", "item", "key", "val"):
                rs = [r for r in active if r.path == path]
                for k in ("type", "micro"):
                    if sum(r.kind == k for r in rs) > 1:
                        raise ValueError(f"{name}: multiple confirmed {k} rules")
                mins = [r.value for r in rs if r.kind == "min"]
                maxs = [r.value for r in rs if r.kind == "max"]
                if mins and maxs and max(mins) > min(maxs):
                    raise ValueError(f"{name}: conflicting confirmed bounds")
            codecs = [r for r in active if r.kind == "micro"]
            for rule in active:
                if rule.path != "value":
                    if not codecs:
                        raise ValueError(f"{name}: confirmed component rule needs confirmed micro")
                    if (rule.path == "item") == bool(Micro.model_validate(codecs[0].value).pair_sep):
                        raise ValueError(f"{name}: component path incompatible with micro")
        for c in self.table_checks:
            if any(f not in self.fields for f in c.referenced_fields()):
                raise ValueError("table check references undeclared field")
        return self

class Template(Contract):
    version: Literal[1] = 1
    tables: dict[str, Table]

    @model_validator(mode="after")
    def references(self):
        if not self.tables or any(not n.strip() for n in self.tables):
            raise ValueError("at least one named table required")
        for t in self.tables.values():
            for rules in t.fields.values():
                for r in rules:
                    if r.kind == "ref" and r.confirmed:
                        target = self.tables.get(r.target_table)
                        if target is None or r.target_field not in target.fields:
                            raise ValueError("confirmed reference target is undeclared")
        return self

def load_template(path: Path):
    yaml = YAML(typ="safe")
    yaml.allow_duplicate_keys = False
    return Template.model_validate(yaml.load(path.read_text(encoding="utf-8-sig")))

def save_template(template: Template, path: Path, force=False):
    yaml = YAML()
    yaml.default_flow_style = False
    # Do not overwrite a reviewed template unless explicitly requested.
    with path.open("w" if force else "x", encoding="utf-8", newline="\n") as f:
        yaml.dump(template.model_dump(exclude_none=True, exclude_unset=True), f)
