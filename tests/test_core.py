from pathlib import Path
import json
import pytest
from openpyxl import Workbook
from gct_validator.cli import main
from gct_validator.documents import propose
from gct_validator.engine import validate, coerce
from gct_validator.infer import infer
from gct_validator.model import Rule, Table, Template, load_template, save_template
from gct_validator.readers import read_table

EX = Path(__file__).resolve().parents[1] / "examples"

def test_example_pass_and_fail():
    template = load_template(EX / "confirmed.yaml")
    assert validate(template, EX / "data").to_dict()["status"] == "passed"
    report = validate(template, EX / "bad")
    assert report.to_dict()["status"] == "failed"
    codes = {i.code for i in report.issues}
    assert {"REF", "MIN", "MAX", "DUPLICATE", "GROUP_SUM", "EXPR"} <= codes
    assert any(i.code == "REF" and i.location.line == 2 and i.location.column == 4
               for i in report.issues)

def test_infer_roundtrip_and_docs(tmp_path):
    draft = infer(load_template(EX / "layout.yaml"), EX / "data")
    assert draft.tables["Item"].fields
    assert any(r.kind == "micro" for r in draft.tables["DropPool"].fields["rewards"])
    path = tmp_path / "draft.yaml"
    save_template(draft, path)
    draft = load_template(path)
    assert validate(draft, EX / "data").to_dict()["status"] == "draft"
    assert all(not r.confirmed for t in draft.tables.values() for rs in t.fields.values() for r in rs)
    merged = propose(draft, "DropPool", EX / "fields.md")
    rule = next(r for r in merged.tables["DropPool"].fields["prob"] if r.kind == "max")
    assert rule.value == 10000 and rule.source == "doc" and not rule.confirmed
    assert "prob" in rule.evidence
    report = validate(merged, EX / "bad")
    assert any(i.code == "MAX" and i.severity == "warning" for i in report.issues)
    assert report.to_dict()["errors"] == 0

def test_cli_exit_codes(tmp_path):
    common = ["validate", "--template", str(EX / "confirmed.yaml")]
    assert main(common + ["--root", str(EX / "data")]) == 0
    out = tmp_path / "bad.json"
    assert main(common + ["--root", str(EX / "bad"), "--report", str(out)]) == 1
    assert json.loads(out.read_text(encoding="utf-8"))["errors"] > 0
    assert main(common + ["--root", str(tmp_path)]) == 2
    draft = tmp_path / "draft.yaml"
    assert main(["infer", "--layout", str(EX / "layout.yaml"), "--root", str(EX / "data"),
                 "--out", str(draft)]) == 0
    assert main(["validate", "--template", str(draft), "--root", str(EX / "data"), "--require-confirmed"]) == 2
    review = tmp_path / "review.csv"
    assert main(["review", "--template", str(draft), "--out", str(review)]) == 0
    assert "confirmed" in review.read_text(encoding="utf-8-sig")

def test_xlsx_coordinates_and_formula(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Drop"
    ws.append([None, "编号", "概率", "公式"])
    ws.append([None, "id", "prob", "formula"])
    ws.append([None, "int", "int", "int"])
    ws.append([None, "C/S", "C/S", "C/S"])
    ws.append([None, 1, 12000, "=1+1"])
    wb.save(tmp_path / "drop.xlsx")
    table = Table(file="drop.xlsx", sheet="Drop", header_row=2, data_start_row=5, type_row=3,
                  fields={"prob": [Rule(kind="max", value=10000, confirmed=True)]})
    report = validate(Template(tables={"drop": table}), tmp_path)
    assert any(i.code == "MAX" and i.location.cell == "C5" for i in report.issues)
    assert any(i.code == "FORMULA_NO_CACHE" and i.location.cell == "D5" for i in report.issues)
    assert read_table(tmp_path, table).declared_types["prob"] == "int"

def test_python_static_and_location(tmp_path):
    p = tmp_path / "data.py"
    p.write_text("CONFIG = [\n    {'id': 1, 'prob': 20},\n]\n")
    t = Table(file=p.name, fields={"prob": [Rule(kind="max", value=10, confirmed=True)]})
    report = validate(Template(tables={"data": t}), tmp_path)
    assert any(i.code == "MAX" and i.location.line == 2 for i in report.issues)
    p.write_text("CONFIG = __import__('os').system('echo should-not-run')")
    assert validate(Template(tables={"data": t}), tmp_path).operational_failure

def test_yaml_and_keyed_json(tmp_path):
    p = tmp_path / "data.yaml"
    p.write_text("rows:\n  - id: 1\n    amount: 99\n")
    t = Table(file=p.name, record_path=["rows"], fields={"amount": [Rule(kind="max", value=10, confirmed=True)]})
    report = validate(Template(tables={"data": t}), tmp_path)
    assert any(i.code == "MAX" and i.location.line == 3 for i in report.issues)
    j = tmp_path / "data.json"
    j.write_text('{"a": {"value": 10}, "b": {"value": 20}}')
    rows = read_table(tmp_path, Table(file=j.name, key_field="id")).rows
    assert rows[1].values == {"id": "b", "value": 20}
    j.write_text('{"a": {"value": 10, "value": 20}}')
    with pytest.raises(ValueError, match="duplicate"):
        read_table(tmp_path, Table(file=j.name, key_field="id"))

def test_safety_and_review_gate(tmp_path):
    with pytest.raises(ValueError):
        coerce("001", "int")
    with pytest.raises(ValueError):
        Table(file="x.csv", fields={"r": [Rule(kind="min", path="val", value=1, confirmed=True)]})
    with pytest.raises(ValueError):
        Table(file="x.csv", fields={"x": [Rule(kind="min", value=5, confirmed=True),
                                         Rule(kind="max", value=4, confirmed=True)]})
    with pytest.raises(ValueError):
        Rule(kind="min", value=1, source="sample")
    t = Template(tables={"x": Table(file="../outside.csv")})
    assert validate(t, tmp_path).operational_failure

def test_no_sample_bounds_or_auto_approval(tmp_path):
    (tmp_path / "codes.csv").write_text("id,value\n001,10\n002,20\n")
    out = infer(Template(tables={"codes": Table(file="codes.csv")}), tmp_path)
    id_rules = out.tables["codes"].fields["id"]
    assert [r.value for r in id_rules if r.kind == "type"] == ["str"]
    assert any(c.kind == "unique" and c.fields == ["id"] for c in out.tables["codes"].table_checks)
    rs = out.tables["codes"].fields["value"]
    assert all(r.kind not in ("min", "max", "enum") and not r.confirmed for r in rs)
    assert not any(r.confirmed for r in out.tables["codes"].table_checks)

@pytest.mark.parametrize("name,source,bad", [
    ("config.lua", "return {\n  {id=1, prob=120},\n}", "return {{id=os.execute('bad')}}"),
    ("config.js", "export default [\n  {id:1, prob:120},\n];", "export default [{id: fetch('bad')}];"),
])
def test_optional_script_adapter(tmp_path, name, source, bad):
    pytest.importorskip("tree_sitter")
    pytest.importorskip("tree_sitter_lua" if name.endswith(".lua") else "tree_sitter_javascript")
    p = tmp_path / name
    p.write_text(source)
    t = Table(file=name, fields={"prob": [Rule(kind="max", value=100, confirmed=True)]})
    r = validate(Template(tables={"data": t}), tmp_path)
    assert not r.operational_failure, r.to_dict()
    assert any(i.code == "MAX" and i.location.line == 2 for i in r.issues)
    p.write_text(bad)
    assert validate(Template(tables={"data": t}), tmp_path).operational_failure
