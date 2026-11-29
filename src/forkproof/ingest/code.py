"""Layer C: control-flow graphs from Python and TypeScript source.

Each function becomes ``Function -[:ENTRY_BLOCK]-> BasicBlock`` with
statement-level ``FLOWS_TO`` edges (SEQ, TRUE, FALSE, EXC, LOOP, RETURN,
RAISE). Blocks are annotated with what they do: authorization checks,
state mutations, raw SQL or shell sinks, swallowed errors, and constructs
static analysis cannot see through (``OpaqueRegion``).

Express-style routes (``router.post('/x', requireAuth, handler)``) and
Python route decorators (``@app.post``) become ``HttpRoute`` nodes.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import tree_sitter_python as _tsp
import tree_sitter_typescript as _tst
from tree_sitter import Language, Node, Parser

from ..graph import Batch

PY = Language(_tsp.language())
TS = Language(_tst.language_typescript())

DEFAULT_POLICY: Dict[str, Any] = {
    "auth_guards": [
        "require_auth", "login_required", "requires_auth", "require_role", "require_admin",
        "check_permission", "has_permission", "authorize", "requireAuth", "requireRole",
        "isAuthenticated", "ensureAuthenticated", "verify_token", "permission_required",
    ],
    "mutation_calls": {
        "payment": [r"stripe\.\w+\.create", r"\bcharges?\.create", r"\brefunds?\.create", r"\bcharge\(", r"\brefund\("],
        "db_write": [r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE)\b"],
        "orm_write": [r"\.(save|delete|destroy|update|create|bulk_create|insert)\(", r"prisma\.\w+\.(create|update|delete|upsert)"],
        "notify": [r"send_email\(", r"sendEmail\("],
    },
    "route_mutating_methods": ["post", "put", "patch", "delete"],
}

_SQL_CALL = re.compile(r"\.(execute|executemany|query|raw|run)\s*\(")
_SHELL_CALL = re.compile(r"\b(os\.system|subprocess\.(run|call|Popen|check_output)|child_process\.exec|execSync)\s*\(")
_OPAQUE_CALL = re.compile(r"(?<![\w.])(eval|exec|compile|__import__|new Function|Function)\s*\(|importlib\.import_module\s*\(|Reflect\.apply\s*\(")
_GETATTR_DYNAMIC = re.compile(r"\bgetattr\s*\(\s*[^,]+,\s*(?![\s\"'])")
_ROUTE_DECORATOR = re.compile(r"^@?\s*\w+\.(get|post|put|patch|delete|route)\s*\(\s*[\"']([^\"']+)[\"']", re.S)


@dataclass
class Block:
    idx: int
    kind: str
    start_line: int
    end_line: int
    text: str
    cond: str = ""
    calls: List[str] = field(default_factory=list)
    node: Optional[Node] = None
    scan: Optional[Node] = None


@dataclass
class FunctionCFG:
    qualname: str
    start_line: int
    end_line: int
    text: str
    decorators: List[str]
    blocks: List[Block] = field(default_factory=list)
    edges: List[Tuple[int, int, str]] = field(default_factory=list)
    route: Optional[Dict[str, Any]] = None
    lang: str = "python"

    def new_block(self, kind: str, node: Optional[Node], text: str = "", cond: str = "",
                  scan: Optional[Node] = None, scan_self: bool = True) -> int:
        idx = len(self.blocks)
        start = node.start_point[0] + 1 if node is not None else self.start_line
        end = node.end_point[0] + 1 if node is not None else self.start_line
        body = text or (node.text.decode("utf-8", "replace") if node is not None else "")
        target = scan if scan is not None else (node if scan_self else None)
        self.blocks.append(Block(idx, kind, start, end, body.strip()[:400], cond, [], node, target))
        return idx

    def link(self, preds: Sequence[Tuple[int, str]], dst: int) -> None:
        for src, kind in preds:
            self.edges.append((src, dst, kind))


_LANG_NODES = {
    "python": {
        "if": "if_statement", "for": {"for_statement"}, "while": {"while_statement"},
        "try": "try_statement", "return": "return_statement", "raise": "raise_statement",
        "with": "with_statement", "block": "block", "func": {"function_definition"},
    },
    "typescript": {
        "if": "if_statement", "for": {"for_statement", "for_in_statement"}, "while": {"while_statement", "do_statement"},
        "try": "try_statement", "return": "return_statement", "raise": "throw_statement",
        "with": "__none__", "block": "statement_block",
        "func": {"function_declaration", "arrow_function", "function_expression", "method_definition", "function"},
    },
}


def _text(node: Optional[Node]) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _body_statements(node: Optional[Node], lang: str) -> List[Node]:
    if node is None:
        return []
    if node.type == _LANG_NODES[lang]["block"]:
        return [c for c in node.named_children if c.type != "comment"]
    return [node]


class CFGBuilder:
    def __init__(self, fn: FunctionCFG, lang: str):
        self.fn = fn
        self.lang = lang
        self.nt = _LANG_NODES[lang]
        self.exit_idx = -1
        self.handlers: List[List[int]] = []

    def build(self, body: Optional[Node]) -> None:
        entry = self.fn.new_block("ENTRY", None, text=f"enter {self.fn.qualname}")
        self.exit_idx = -1
        exits = self.seq(_body_statements(body, self.lang), [(entry, "SEQ")])
        self.exit_idx = self.fn.new_block("EXIT", None, text=f"exit {self.fn.qualname}")
        self.fn.blocks[self.exit_idx].start_line = self.fn.end_line
        self.fn.blocks[self.exit_idx].end_line = self.fn.end_line
        self.fn.link(exits, self.exit_idx)
        for i, (src, dst, kind) in enumerate(self.fn.edges):
            if dst == -1:
                self.fn.edges[i] = (src, self.exit_idx, kind)

    def seq(self, stmts: List[Node], preds: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
        for stmt in stmts:
            if not preds:
                break
            preds = self.stmt(stmt, preds)
        return preds

    def _exc_edges(self, idx: int) -> None:
        if self.handlers:
            for h in self.handlers[-1]:
                self.fn.edges.append((idx, h, "EXC"))

    def stmt(self, node: Node, preds: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
        t = node.type
        nt = self.nt
        if t in nt["func"] or t in {"class_definition", "decorated_definition"} and self.lang == "python":
            idx = self.fn.new_block("STMT", node, text=_text(node).split("\n")[0], scan_self=False)
            self.fn.link(preds, idx)
            return [(idx, "SEQ")]
        if t == nt["if"]:
            cond = node.child_by_field_name("condition")
            idx = self.fn.new_block("BRANCH", cond or node, text=f"if {_text(cond)}", cond=_text(cond))
            self.fn.link(preds, idx)
            self._exc_edges(idx)
            exits = self.seq(_body_statements(node.child_by_field_name("consequence"), self.lang), [(idx, "TRUE")])
            false_preds: List[Tuple[int, str]] = [(idx, "FALSE")]
            alternatives = [c for i, c in enumerate(node.children) if node.field_name_for_child(i) == "alternative"]
            if not alternatives:
                return exits + false_preds
            for alt in alternatives:
                if alt.type == "elif_clause":
                    acond = alt.child_by_field_name("condition")
                    aidx = self.fn.new_block("BRANCH", acond or alt, text=f"elif {_text(acond)}", cond=_text(acond))
                    self.fn.link(false_preds, aidx)
                    exits += self.seq(_body_statements(alt.child_by_field_name("consequence"), self.lang), [(aidx, "TRUE")])
                    false_preds = [(aidx, "FALSE")]
                else:
                    inner = alt.child_by_field_name("body") or next((c for c in alt.named_children), None)
                    if inner is not None and inner.type == nt["if"]:
                        exits += self.stmt(inner, false_preds)
                    else:
                        exits += self.seq(_body_statements(inner, self.lang), false_preds)
                    false_preds = []
            return exits + false_preds
        if t in nt["for"] or t in nt["while"]:
            head_text = _text(node).split("\n")[0][:200]
            cond = node.child_by_field_name("condition") or node.child_by_field_name("right")
            idx = self.fn.new_block("LOOP", node, text=head_text, cond=_text(cond), scan=cond, scan_self=False)
            self.fn.blocks[idx].end_line = self.fn.blocks[idx].start_line
            self.fn.link(preds, idx)
            body = node.child_by_field_name("body")
            back = self.seq(_body_statements(body, self.lang), [(idx, "TRUE")])
            for src, _ in back:
                self.fn.edges.append((src, idx, "LOOP"))
            return [(idx, "FALSE")]
        if t == nt["try"]:
            return self._try(node, preds)
        if t == nt["return"]:
            idx = self.fn.new_block("RETURN", node)
            self.fn.link(preds, idx)
            self._exc_edges(idx)
            self.fn.edges.append((idx, -1, "RETURN"))
            return []
        if t == nt["raise"]:
            idx = self.fn.new_block("RAISE", node)
            self.fn.link(preds, idx)
            if self.handlers:
                self._exc_edges(idx)
            else:
                self.fn.edges.append((idx, -1, "RAISE"))
            return []
        if t == nt["with"]:
            header = _text(node).split("\n")[0]
            clause = next((c for c in node.named_children if c.type == "with_clause"), None)
            idx = self.fn.new_block("STMT", node, text=header, scan=clause, scan_self=False)
            self.fn.blocks[idx].end_line = self.fn.blocks[idx].start_line
            self.fn.link(preds, idx)
            self._exc_edges(idx)
            body = node.child_by_field_name("body")
            return self.seq(_body_statements(body, self.lang), [(idx, "SEQ")])
        idx = self.fn.new_block("STMT", node)
        self.fn.link(preds, idx)
        self._exc_edges(idx)
        return [(idx, "SEQ")]

    def _try(self, node: Node, preds: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
        handler_nodes = [c for c in node.named_children if c.type in {"except_clause", "catch_clause"}]
        finally_node = next((c for c in node.named_children if c.type in {"finally_clause"}), None)
        if finally_node is None:
            finally_node = node.child_by_field_name("finalizer")
        handler_heads = []
        for h in handler_nodes:
            first = _text(h).split("\n")[0][:200]
            hidx = self.fn.new_block("EXCEPT", h, text=first, scan_self=False)
            self.fn.blocks[hidx].end_line = self.fn.blocks[hidx].start_line
            handler_heads.append((hidx, h))
        self.handlers.append([h for h, _ in handler_heads])
        try_idx = self.fn.new_block("TRY", node, text="try", scan_self=False)
        self.fn.blocks[try_idx].end_line = self.fn.blocks[try_idx].start_line
        self.fn.link(preds, try_idx)
        body = node.child_by_field_name("body")
        exits = self.seq(_body_statements(body, self.lang), [(try_idx, "SEQ")])
        self.handlers.pop()
        for hidx, h in handler_heads:
            hbody = h.child_by_field_name("body")
            if hbody is None:
                hbody = next((c for c in h.named_children if c.type == self.nt["block"]), None)
            exits += self.seq(_body_statements(hbody, self.lang), [(hidx, "SEQ")])
        if finally_node is not None:
            fbody = finally_node.child_by_field_name("body") or next(
                (c for c in finally_node.named_children if c.type == self.nt["block"]), None)
            exits = self.seq(_body_statements(fbody, self.lang), exits)
        return exits


def _call_names(node: Node, lang: str) -> List[str]:
    call_type = "call" if lang == "python" else "call_expression"
    out = []
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type in _LANG_NODES[lang]["func"] and n is not node:
            continue
        if n.type == call_type:
            fnode = n.child_by_field_name("function")
            out.append(_text(fnode))
        stack.extend(n.children)
    return out


def _string_args_interpolated(node: Node, lang: str) -> bool:
    """True when a SQL/shell call argument is built from runtime values."""
    stack = [node]
    while stack:
        n = stack.pop()
        if lang == "python":
            if n.type == "string" and any(c.type == "interpolation" for c in n.children):
                return True
            if n.type == "binary_operator" and any(c.type == "string" for c in n.children):
                return True
            if n.type == "call" and _text(n.child_by_field_name("function")).endswith(".format"):
                return True
        else:
            if n.type == "template_string" and any(c.type == "template_substitution" for c in n.children):
                return True
            if n.type == "binary_expression" and any(c.type == "string" for c in n.children):
                return True
        stack.extend(n.children)
    return False


def _guard_names(policy: Dict[str, Any]) -> List[str]:
    return list(policy.get("auth_guards", []))


def _matches_guard(call_or_text: str, guards: Sequence[str]) -> Optional[str]:
    for g in guards:
        if re.search(rf"(?<![\w]){re.escape(g)}(?![\w])", call_or_text):
            return g
    return None


def _mutation_kind(text: str, policy: Dict[str, Any]) -> Optional[str]:
    for kind, patterns in policy.get("mutation_calls", {}).items():
        for pat in patterns:
            if kind == "db_write":
                if _SQL_CALL.search(text) and re.search(pat, text, re.I):
                    return kind
            elif re.search(pat, text):
                return kind
    return None


def _mutation_call(calls: Sequence[str], kind: str, policy: Dict[str, Any]) -> str:
    for c in calls:
        if kind == "db_write":
            if re.search(r"(execute|executemany|query|raw|run)$", c):
                return c
        elif any(re.search(p, c + "(") for p in policy.get("mutation_calls", {}).get(kind, [])):
            return c
    return calls[0] if calls else ""


def _sql_target(text: str) -> str:
    m = re.search(r"\b(?:INTO|UPDATE|FROM|TABLE)\s+[\"`]?([A-Za-z_][\w]*)", text, re.I)
    return m.group(1) if m else ""


def _swallows(handler: Node, lang: str) -> bool:
    raise_type = _LANG_NODES[lang]["raise"]
    stack = list(handler.children)
    while stack:
        n = stack.pop()
        if n.type == raise_type:
            return False
        if n.type in {"call", "call_expression"}:
            fn = _text(n.child_by_field_name("function"))
            if fn.split(".")[-1] in {"next"} and lang == "typescript":
                return False
        stack.extend(n.children)
    return True


def _decorators(def_node: Node) -> List[str]:
    parent = def_node.parent
    if parent is not None and parent.type == "decorated_definition":
        return [_text(c) for c in parent.children if c.type == "decorator"]
    return []


def _collect_python_functions(root: Node) -> List[Tuple[str, Node]]:
    out = []

    def visit(node: Node, prefix: str) -> None:
        for child in node.named_children:
            target = child.child_by_field_name("definition") if child.type == "decorated_definition" else child
            if target is None:
                continue
            if target.type == "function_definition":
                name = _text(target.child_by_field_name("name"))
                out.append((f"{prefix}{name}", target))
            elif target.type == "class_definition":
                name = _text(target.child_by_field_name("name"))
                body = target.child_by_field_name("body")
                if body is not None:
                    visit(body, f"{prefix}{name}.")

    visit(root, "")
    return out


def _collect_ts_functions(root: Node, policy: Dict[str, Any]) -> Tuple[List[Tuple[str, Node]], List[Dict[str, Any]]]:
    funcs: List[Tuple[str, Node]] = []
    routes: List[Dict[str, Any]] = []
    stack = [root]
    anon = 0
    while stack:
        n = stack.pop()
        if n.type == "function_declaration":
            funcs.append((_text(n.child_by_field_name("name")), n))
        elif n.type == "variable_declarator":
            val = n.child_by_field_name("value")
            if val is not None and val.type in {"arrow_function", "function_expression", "function"}:
                funcs.append((_text(n.child_by_field_name("name")), val))
        elif n.type == "call_expression":
            fnode = n.child_by_field_name("function")
            if fnode is not None and fnode.type == "member_expression":
                method = _text(fnode.child_by_field_name("property")).lower()
                if method in {"get", "post", "put", "patch", "delete"}:
                    args = [a for a in (n.child_by_field_name("arguments").named_children if n.child_by_field_name("arguments") else [])]
                    if args and args[0].type in {"string", "template_string"}:
                        path = _text(args[0]).strip("'\"`")
                        middleware, handler = [], None
                        for a in args[1:]:
                            if a.type in {"arrow_function", "function_expression", "function"}:
                                anon += 1
                                name = f"{method.upper()} {path}"
                                funcs.append((name, a))
                                handler = name
                            elif a.type == "identifier":
                                middleware.append(_text(a))
                            elif a.type == "call_expression":
                                middleware.append(_text(a))
                        if handler is None and middleware:
                            handler = middleware.pop()
                        routes.append({"method": method, "path": path, "middleware": middleware, "handler": handler,
                                       "line": n.start_point[0] + 1})
        stack.extend(reversed(n.children))
    return funcs, routes


def parse_functions(path: str, source: str, policy: Optional[Dict[str, Any]] = None) -> Tuple[List[FunctionCFG], List[Dict[str, Any]], List[str]]:
    policy = {**DEFAULT_POLICY, **(policy or {})}
    lang = "typescript" if path.endswith((".ts", ".tsx", ".js", ".mjs")) else "python"
    parser = Parser(PY if lang == "python" else TS)
    tree = parser.parse(source.encode("utf-8"))
    errors = []
    if tree.root_node.has_error:
        errors.append(f"SYNTAX_ERROR:{path}")
    routes: List[Dict[str, Any]] = []
    if lang == "python":
        found = _collect_python_functions(tree.root_node)
    else:
        found, routes = _collect_ts_functions(tree.root_node, policy)
    out = []
    for qualname, node in found:
        fn = FunctionCFG(
            qualname=qualname,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            text=_text(node.parent if node.parent is not None and node.parent.type == "decorated_definition" else node),
            decorators=_decorators(node) if lang == "python" else [],
            lang=lang,
        )
        if lang == "python":
            for dec in fn.decorators:
                m = _ROUTE_DECORATOR.match(dec)
                if m:
                    method = m.group(1).lower()
                    if method == "route":
                        mm = re.search(r"methods\s*=\s*\[([^\]]*)\]", dec)
                        methods = [x.strip(" '\"").lower() for x in mm.group(1).split(",")] if mm else ["get"]
                        method = next((x for x in methods if x in policy["route_mutating_methods"]), methods[0])
                    fn.route = {"method": method, "path": m.group(2), "middleware": [], "line": fn.start_line}
        body = node.child_by_field_name("body")
        CFGBuilder(fn, lang).build(body)
        for blk in fn.blocks:
            if blk.scan is not None:
                blk.calls = _call_names(blk.scan, lang)
        out.append(fn)
    for r in routes:
        for fn in out:
            if fn.qualname == r["handler"]:
                fn.route = r
    return out, routes, errors


def _sha(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text).encode("utf-8")).hexdigest()[:16]


def code_batch(files: Dict[str, str], policy: Optional[Dict[str, Any]] = None, rev: str = "base",
               external_functions: Optional[Dict[str, str]] = None) -> Tuple[Batch, Dict[str, Any]]:
    """``external_functions`` maps symbol -> uid for functions outside ``files``
    (the unchanged base code), so calls from changed files into them resolve."""
    policy = {**DEFAULT_POLICY, **(policy or {})}
    guards = _guard_names(policy)
    prefix = "" if rev == "base" else f"{rev}|"
    batch = Batch()
    coverage = {"files": 0, "functions": 0, "syntax_errors": [], "opaque": []}
    fn_index: Dict[str, str] = {}
    pending_calls: List[Tuple[str, str]] = []
    for path, source in sorted(files.items()):
        fns, routes, errors = parse_functions(path, source, policy)
        coverage["files"] += 1
        coverage["syntax_errors"].extend(errors)
        f_uid = batch.node(f"{prefix}file:{path}", "SourceFile", path=path, rev=rev, source_sha=_sha(source),
                           syntax_error=bool(errors),
                           lines=source.count("\n") + 1, text=source if len(source) < 200_000 else "")
        for fn in fns:
            coverage["functions"] += 1
            fn_uid = f"{prefix}fn:{path}#{fn.qualname}"
            fn_index[fn.qualname.split(".")[-1]] = fn_uid
            batch.node(fn_uid, "Function", symbol=fn.qualname.split(".")[-1], qualname=fn.qualname, file_path=path,
                       start_line=fn.start_line, end_line=fn.end_line, rev=rev, lang=fn.lang,
                       ast_sha256=_sha(fn.text), decorators=fn.decorators)
            batch.rel(f_uid, "DECLARES", fn_uid)
            block_uids = []
            for blk in fn.blocks:
                b_uid = f"{prefix}bb:{path}#{fn.qualname}:{blk.idx}"
                block_uids.append(b_uid)
                batch.node(b_uid, "BasicBlock", fn_uid=fn_uid, idx=blk.idx, kind=blk.kind, start_line=blk.start_line,
                           end_line=blk.end_line, op_summary=blk.text[:160], cond=blk.cond, rev=rev, file_path=path)
            batch.rel(fn_uid, "ENTRY_BLOCK", block_uids[0])
            for src, dst, kind in fn.edges:
                batch.rel(block_uids[src], "FLOWS_TO", block_uids[dst], edge_kind=kind)

            entry_guards = []
            for dec in fn.decorators:
                g = _matches_guard(dec, guards)
                if g:
                    entry_guards.append((g, "decorator"))
            if fn.route and fn.route.get("middleware"):
                for mw in fn.route["middleware"]:
                    g = _matches_guard(mw, guards)
                    if g:
                        entry_guards.append((g, "middleware"))
            for k, (gname, source) in enumerate(entry_guards):
                g_uid = batch.node(f"{prefix}guard:{path}#{fn.qualname}:entry{k}", "AuthGuard", name=gname,
                                   scope="function", source=source, rev=rev)
                batch.rel(block_uids[0], "GUARDED_BY", g_uid, dominator_verified=True)

            if fn.route:
                mutating = fn.route["method"] in policy["route_mutating_methods"]
                r_uid = batch.node(f"{prefix}route:{fn.route['method'].upper()} {fn.route['path']}", "HttpRoute",
                                   method=fn.route["method"].upper(), path=fn.route["path"], mutating=mutating,
                                   middleware=fn.route.get("middleware", []), rev=rev, file_path=path,
                                   line=fn.route.get("line", fn.start_line))
                batch.rel(r_uid, "HANDLED_BY", fn_uid)

            for blk, b_uid in zip(fn.blocks, block_uids):
                text = blk.text
                calls = blk.calls
                guard = None
                for c in calls:
                    guard = _matches_guard(c, guards) or guard
                if guard and blk.kind in {"STMT", "BRANCH"}:
                    g_uid = batch.node(f"{prefix}guard:{path}#{fn.qualname}:{blk.idx}", "AuthGuard", name=guard,
                                       scope="statement", source="call", rev=rev)
                    batch.rel(b_uid, "GUARDED_BY", g_uid, dominator_verified=False)
                if blk.scan is not None:
                    kind = _mutation_kind(text, policy)
                    if kind:
                        call = _mutation_call(calls, kind, policy)
                        target = _sql_target(text) if kind == "db_write" else call
                        sig = f"{fn.qualname}|{kind}|{target or call}"
                        m_uid = batch.node(f"{prefix}mut:{path}#{fn.qualname}:{blk.idx}", "StateMutation", kind=kind,
                                           call=call, target=target, sig=sig, rev=rev, effect=f"{kind}|{target or call}",
                                           requires_auth=bool(fn.route and fn.route["method"] in policy["route_mutating_methods"]) or kind in {"payment", "db_write"})
                        batch.rel(b_uid, "MUTATES", m_uid)
                    if (_SQL_CALL.search(text) or _SHELL_CALL.search(text)) and _string_args_interpolated(blk.scan, fn.lang):
                        sink_kind = "SHELL" if _SHELL_CALL.search(text) else "RAW_SQL"
                        s_uid = batch.node(f"{prefix}sink:{path}#{fn.qualname}:{blk.idx}", "Sink", kind=sink_kind,
                                           tainted=True, sig=f"{fn.qualname}|{sink_kind}", rev=rev)
                        batch.rel(b_uid, "CALLS_SINK", s_uid)
                    if _OPAQUE_CALL.search(text) or _GETATTR_DYNAMIC.search(text):
                        m = _OPAQUE_CALL.search(text) or _GETATTR_DYNAMIC.search(text)
                        okind = "DYNAMIC_EVAL" if m and "getattr" not in m.group(0) else "DYNAMIC_ATTRIBUTE"
                        if m and "import" in m.group(0):
                            okind = "DYNAMIC_IMPORT"
                        o_uid = batch.node(f"{prefix}opaque:{path}#{fn.qualname}:{blk.idx}", "OpaqueRegion",
                                           opaque_kind=okind, source_span=f"{path}:{blk.start_line}-{blk.end_line}",
                                           reason=f"{m.group(0).strip() if m else 'dynamic code'} hides control flow from static analysis",
                                           rev=rev)
                        batch.rel(b_uid, "HAS_OPAQUE", o_uid)
                        coverage["opaque"].append(f"{path}:{blk.start_line}")
                for c in calls:
                    pending_calls.append((b_uid, c.split(".")[-1]))
                if blk.kind == "EXCEPT" and blk.node is not None and _swallows(blk.node, fn.lang):
                    e_uid = batch.node(f"{prefix}sink_err:{path}#{fn.qualname}:{blk.idx}", "ErrorSink", swallows_error=True,
                                       sig=f"{fn.qualname}|swallow", source_span=f"{path}:{blk.start_line}", rev=rev)
                    batch.rel(b_uid, "SINKS_TO", e_uid)
    for b_uid, callee in pending_calls:
        target = fn_index.get(callee) or (external_functions or {}).get(callee)
        if target and not b_uid.startswith(target.replace("fn:", "bb:") + ":"):
            batch.rel(b_uid, "CALLS", target)
    return batch, coverage
