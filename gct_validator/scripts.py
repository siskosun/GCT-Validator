"""Optional Tree-sitter adapters: static data only, never execute code."""
import re
import json5
from .readers import Location, MAX_DEPTH, plain

def read_script(text, file, extension):
    try:
        from tree_sitter import Language, Parser
        if extension == ".lua":
            import tree_sitter_lua as grammar
        else:
            import tree_sitter_javascript as grammar
    except ImportError as exc:
        raise ValueError("install gct-validator[scripts] for Lua/JS") from exc
    lua = extension == ".lua"
    source = text.encode("utf-8")
    tree = Parser(Language(grammar.language())).parse(source)
    if tree.root_node.has_error:
        raise ValueError("script syntax error")
    locs = {}
    def raw(n):
        return source[n.start_byte:n.end_byte].decode("utf-8")
    def children(n):
        return [c for c in n.named_children if c.type != "comment"]
    def fail(n):
        raise ValueError(f"{file}:{n.start_point[0]+1}: unsupported static syntax {n.type}")
    def only(n):
        xs = children(n)
        if len(xs) != 1:
            fail(n)
        return xs[0]

    stmt = only(tree.root_node)
    if lua:
        if stmt.type != "return_statement":
            fail(stmt)
        literal = only(stmt)
        if literal.type == "expression_list":
            literal = only(literal)
    elif stmt.type == "export_statement" and raw(stmt).lstrip().startswith("export default"):
        literal = stmt.child_by_field_name("value") or only(stmt)
    elif stmt.type in ("lexical_declaration", "variable_declaration"):
        decl = only(stmt)
        name = decl.child_by_field_name("name")
        literal = decl.child_by_field_name("value")
        if decl.type != "variable_declarator" or not name or name.type != "identifier" or not literal:
            fail(decl)
    elif stmt.type == "expression_statement":
        assign = only(stmt)
        left = assign.child_by_field_name("left")
        literal = assign.child_by_field_name("right")
        if assign.type != "assignment_expression" or not left or raw(left) != "module.exports" or not literal:
            fail(assign)
    else:
        fail(stmt)

    def scalar(n):
        t, s = n.type, raw(n)
        if t == "nil":
            # Lua nil removes entries; do not misinterpret it as a JSON null.
            fail(n)
        if t == "null":
            return None
        if t in ("true", "false"):
            return t == "true"
        if t == "string":
            if lua:
                m = re.fullmatch(r"\[(=*)\[(.*?)\]\1\]", s, re.S)
                if m:
                    content = m.group(2)
                    return content[1:] if content.startswith("\n") else content
                # Lua-specific escape sequences are unsupported rather than misdecoded.
                if "\\" in s:
                    fail(n)
                if len(s) >= 2 and s[0] in ("'", '"') and s[-1] == s[0]:
                    return s[1:-1]
                fail(n)
            return json5.loads(s)
        if t in ("number", "unary_expression"):
            if not re.fullmatch(r"[+-]?(?:0[xX][0-9a-fA-F]+|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)", s):
                fail(n)
            v = json5.loads(s)
            if type(v) not in (int, float):
                fail(n)
            return plain(v)
        fail(n)

    def walk(n, p, depth=0):
        if depth > MAX_DEPTH:
            raise ValueError("maximum nesting exceeded")
        locs[p] = Location(file, n.start_point[0]+1, n.start_point[1]+1, path=p)
        if n.type == "parenthesized_expression":
            return walk(only(n), p, depth+1)
        if not lua and n.type == "array":
            expecting = True
            for c in (c for c in n.children if c.type not in ("[", "]", "comment")):
                if c.type == ",":
                    if expecting:
                        fail(c)
                    expecting = True
                else:
                    if not expecting:
                        fail(c)
                    expecting = False
            return [walk(c, p+(i,), depth+1) for i, c in enumerate(children(n))]
        if (lua and n.type == "table_constructor") or (not lua and n.type == "object"):
            pairs, anonymous = [], []
            for c in children(n):
                if lua and c.type == "field":
                    key = c.child_by_field_name("name")
                    value = c.child_by_field_name("value")
                    if value is None:
                        fail(c)
                    if key is None:
                        anonymous.append(value)
                        continue
                elif not lua and c.type == "pair":
                    key, value = c.child_by_field_name("key"), c.child_by_field_name("value")
                    if key is None or value is None:
                        fail(c)
                else:
                    fail(c)
                if key.type in ("identifier", "property_identifier") and (not lua or not raw(c).lstrip().startswith("[")):
                    k = raw(key)
                    if "\\" in k:
                        fail(key)
                elif key.type in ("string", "number"):
                    k = scalar(key)
                else:
                    fail(key)
                if type(k) not in (str, int):
                    fail(key)
                if not lua:
                    k = str(k)
                    if k == "__proto__":
                        fail(key)
                pairs.append((k, value))
            if lua and anonymous:
                if pairs:
                    raise ValueError("mixed Lua array/map requires department adapter")
                return [walk(v, p+(i,), depth+1) for i, v in enumerate(anonymous)]
            if lua and not pairs:
                return []
            result = {}
            for k, value in pairs:
                if k in result:
                    raise ValueError(f"duplicate script key: {k!r}")
                result[k] = walk(value, p+(k,), depth+1)
            return result
        return scalar(n)
    return walk(literal, ()), locs
