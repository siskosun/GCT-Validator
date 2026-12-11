"""CLI with stable exit codes and structured diagnostics."""
import argparse
import csv
import json
import sys
from pathlib import Path
from .documents import propose
from .engine import validate
from .infer import infer
from .model import Table, Template, load_template, save_template

def output_json(data, path=None, force=False):
    text = json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n"
    if path:
        with path.open("w" if force else "x", encoding="utf-8", newline="\n") as f:
            f.write(text)
    else:
        print(text, end="")

def parser():
    p = argparse.ArgumentParser(prog="gct")
    sub = p.add_subparsers(dest="command", required=True)
    i = sub.add_parser("infer", help="infer unconfirmed sample rules")
    i.add_argument("files", nargs="*", help="paths relative to root")
    i.add_argument("--layout", type=Path)
    i.add_argument("--root", type=Path, default=Path("."))
    i.add_argument("--sheet")
    i.add_argument("--header-row", type=int, default=1)
    i.add_argument("--data-start-row", type=int)
    i.add_argument("--type-row", type=int)
    i.add_argument("--limit", type=int, default=1000)
    i.add_argument("--out", required=True, type=Path)
    i.add_argument("--force", action="store_true")
    d = sub.add_parser("propose-doc", help="merge document rules as candidates")
    d.add_argument("--template", required=True, type=Path)
    d.add_argument("--table", required=True)
    d.add_argument("--doc", required=True, type=Path)
    d.add_argument("--ai-model", help="opt-in: sends document and field names to OpenAI API")
    d.add_argument("--out", required=True, type=Path)
    d.add_argument("--force", action="store_true")
    r = sub.add_parser("review", help="export rule inventory to CSV")
    r.add_argument("--template", required=True, type=Path)
    r.add_argument("--out", required=True, type=Path)
    r.add_argument("--force", action="store_true")
    v = sub.add_parser("validate", help="deterministic validation without AI")
    v.add_argument("--template", required=True, type=Path)
    v.add_argument("--root", type=Path, default=Path("."))
    v.add_argument("--report", type=Path)
    v.add_argument("--require-confirmed", action="store_true",
                   help="reject templates without at least one confirmed rule in each table")
    v.add_argument("--force", action="store_true")
    return p

def infer_layout(args):
    if bool(args.layout) == bool(args.files):
        raise ValueError("provide exactly one of --layout or files")
    if args.layout:
        return load_template(args.layout)
    tables = {}
    for filename in args.files:
        name = Path(filename).stem
        if name in tables:
            raise ValueError("duplicate table name; use explicit layout")
        tables[name] = Table(file=filename, sheet=args.sheet, header_row=args.header_row,
                             data_start_row=args.data_start_row, type_row=args.type_row)
    return Template(tables=tables)

def export_review(template, out, force=False):
    with out.open("w" if force else "x", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["table", "rule", "kind", "parameters", "source", "evidence", "confirmed"])
        def cell(v):
            s = str(v)
            return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s
        for name, table in template.tables.items():
            entries = [(f"{field}[{i}]", rule) for field, rules in table.fields.items()
                       for i, rule in enumerate(rules)]
            entries += [(f"table_checks[{i}]", rule) for i, rule in enumerate(table.table_checks)]
            for rid, rule in entries:
                params = rule.model_dump(exclude={"kind", "source", "evidence", "confirmed"},
                                         exclude_none=True, exclude_unset=True)
                writer.writerow([cell(name), cell(rid), rule.kind, json.dumps(params, ensure_ascii=False),
                                 rule.source, cell(rule.evidence), str(rule.confirmed).lower()])

def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "infer":
            save_template(infer(infer_layout(args), args.root, args.limit), args.out, args.force)
            return 0
        if args.command == "propose-doc":
            save_template(propose(load_template(args.template), args.table, args.doc, args.ai_model),
                          args.out, args.force)
            return 0
        if args.command == "review":
            export_review(load_template(args.template), args.out, args.force)
            return 0
        report = validate(load_template(args.template), args.root)
        output_json(report.to_dict(), args.report, args.force)
        if report.operational_failure or (args.require_confirmed and report.unconfirmed_tables):
            return 2
        return 1 if any(i.severity == "error" for i in report.issues) else 0
    except Exception as exc:
        print(f"gct: {exc}", file=sys.stderr)
        return 2
