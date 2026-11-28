"""Multi-language symbol & import extraction, summary generation, and import-edge resolution."""
from __future__ import annotations

import ast
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from _ae_core import redact_secrets, sanitize_inline
from idx_workspace import resolve_workspace_import

_TREESITTER_BACKEND: Optional[str] = None
_TS_LANG_MAP = {
    "js": "javascript", "jsx": "javascript", "mjs": "javascript", "cjs": "javascript",
    "ts": "typescript", "mts": "typescript", "cts": "typescript", "tsx": "tsx",
    "go": "go", "rs": "rust", "java": "java", "rb": "ruby", "c": "c", "cpp": "cpp",
    "kt": "kotlin", "kts": "kotlin", "swift": "swift", "cs": "csharp", "php": "php", "scala": "scala",
}


def treesitter_backend() -> str:
    """Return installed tree-sitter backend ('tree-sitter-language-pack', 'tree-sitter-languages', or 'stdlib')."""
    global _TREESITTER_BACKEND
    if _TREESITTER_BACKEND is None:
        for mod_name, label in (
            ("tree_sitter_language_pack", "tree-sitter-language-pack"),
            ("tree_sitter_languages", "tree-sitter-languages"),
        ):
            try:
                __import__(mod_name)
                _TREESITTER_BACKEND = label
                break
            except Exception:
                continue
        if _TREESITTER_BACKEND is None:
            _TREESITTER_BACKEND = "stdlib"
    return _TREESITTER_BACKEND


def treesitter_available() -> bool:
    """Return True if optional `tree-sitter-language-pack` or `tree_sitter_languages` backend is installed."""
    return treesitter_backend() != "stdlib"


def _get_ts_parser(lang: str) -> Any:
    backend = treesitter_backend()
    ts_lang = _TS_LANG_MAP.get(lang)
    if backend == "stdlib" or not ts_lang:
        return None
    try:
        if backend == "tree-sitter-language-pack":
            from tree_sitter_language_pack import get_parser  # type: ignore[import-not-found]
        else:
            from tree_sitter_languages import get_parser  # type: ignore[import-not-found]
        return get_parser(ts_lang)
    except Exception:
        return None


def _node_text(node: Any, raw: bytes) -> str:
    return raw[node.start_byte : node.end_byte].decode("utf-8", errors="replace").strip()


def _try_treesitter_extract(text: str, lang: str) -> Optional[List[SymbolRow]]:
    """Optional tree-sitter AST symbol extractor supporting classes, methods, arrows, Go receivers & Rust impls."""
    parser = _get_ts_parser(lang)
    if parser is None:
        return None
    try:
        raw = text.encode("utf-8", errors="replace")
        tree = parser.parse(raw)
        lines = text.splitlines()
        syms: List[SymbolRow] = []

        def walk(node: Any, cls_stack: List[str]) -> None:
            ntype = node.type
            # Rust `impl [Trait for] Struct { ... }`
            if ntype == "impl_item":
                t_node = node.child_by_field_name("type")
                owner = _node_text(t_node, raw).split("<", 1)[0].split("::")[-1] if t_node else ""
                next_stack = cls_stack + [owner] if owner else cls_stack
                for ch in node.children:
                    walk(ch, next_stack)
                return
            # JS/TS `const foo = (...) => ...` / `const foo = function(...) {}`
            if ntype == "variable_declarator":
                name_node = node.child_by_field_name("name")
                val_node = node.child_by_field_name("value")
                if name_node is not None and val_node is not None and val_node.type in ("arrow_function", "function_expression", "function"):
                    name = _node_text(name_node, raw)
                    if name and name not in _CTRL_KW:
                        start_ln = node.start_point[0] + 1
                        end_ln = node.end_point[0] + 1
                        sig = redact_secrets(sanitize_inline(lines[start_ln - 1]))[:240] if 0 < start_ln <= len(lines) else name
                        syms.append((name, name, "function", start_ln, end_ln, sig, ""))
                        return
            # Go receiver method `func (s *Struct) Method(...)`
            if ntype == "method_declaration" and lang == "go":
                name_node = node.child_by_field_name("name")
                recv_node = node.child_by_field_name("receiver")
                if name_node is not None:
                    name = _node_text(name_node, raw)
                    recv_txt = _node_text(recv_node, raw) if recv_node else ""
                    m_r = re.search(r"\*?\s*([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)", recv_txt)
                    owner = m_r.group(1) if m_r else ""
                    qname = f"{owner}.{name}" if owner else name
                    start_ln, end_ln = node.start_point[0] + 1, node.end_point[0] + 1
                    sig = redact_secrets(sanitize_inline(lines[start_ln - 1]))[:240] if 0 < start_ln <= len(lines) else name
                    syms.append((name, qname, "method" if owner else "function", start_ln, end_ln, sig, ""))
                    return

            is_cls = ntype in ("class_declaration", "class_definition", "class", "struct_item", "trait_item", "interface_declaration", "enum_declaration", "type_spec", "type_alias_declaration")
            is_fn = ntype in ("function_declaration", "method_definition", "method_declaration", "function_item", "method", "function_definition")
            if is_cls or is_fn:
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    name = _node_text(name_node, raw)
                    if name and name not in _CTRL_KW:
                        start_ln = node.start_point[0] + 1
                        end_ln = node.end_point[0] + 1
                        kind = "method" if (is_fn and cls_stack) else ("class" if is_cls else "function")
                        qname = ".".join(cls_stack + [name]) if (is_fn and cls_stack) else name
                        sig = redact_secrets(sanitize_inline(lines[start_ln - 1]))[:240] if 0 < start_ln <= len(lines) else name
                        syms.append((name, qname, kind, start_ln, end_ln, sig, ""))
                        next_stack = cls_stack + [name] if is_cls else cls_stack
                        for ch in node.children:
                            walk(ch, next_stack)
                        return
            for ch in node.children:
                walk(ch, cls_stack)

        walk(tree.root_node, [])
        return syms if syms else None
    except Exception:
        return None


def _try_treesitter_calls(text: str, lang: str, syms: Sequence[SymbolRow]) -> Optional[List[CallRow]]:
    """AST-accurate call/JSX/decorator extraction when tree-sitter is installed."""
    parser = _get_ts_parser(lang)
    if parser is None:
        return None
    try:
        raw = text.encode("utf-8", errors="replace")
        tree = parser.parse(raw)
        fn_spans = [(s[0], s[1], s[3], s[4]) for s in syms if s[2] in ("function", "async_function", "method", "class")]
        fn_spans.sort(key=lambda x: (x[3] - x[2], x[2]))

        def enclosing_sym(ln: int) -> Tuple[str, str]:
            for nm, qn, lo, hi in fn_spans:
                if lo <= ln <= hi:
                    return nm, qn
            return "", "<module>"

        calls: List[CallRow] = []
        seen: Set[Tuple[str, str, int]] = set()

        def record(ln: int, callee: str) -> None:
            clean = callee.strip().rsplit(".", 1)[-1].rsplit("::", 1)[-1]
            if not clean or clean in _CALL_SKIP_KW or not re.fullmatch(r"[A-Za-z_$][\w$]*", clean):
                return
            src_nm, src_q = enclosing_sym(ln)
            if clean == src_nm:
                return
            key = (src_q, clean, ln)
            if key not in seen:
                seen.add(key)
                calls.append((src_q, clean, ln))

        def walk(node: Any) -> None:
            nt = node.type
            ln = node.start_point[0] + 1
            if nt in ("call_expression", "new_expression"):
                fn_node = node.child_by_field_name("function") or node.child_by_field_name("constructor")
                if fn_node is not None:
                    record(ln, _node_text(fn_node, raw))
            elif nt == "method_invocation":
                nm = node.child_by_field_name("name")
                if nm is not None:
                    record(ln, _node_text(nm, raw))
            elif nt in ("jsx_opening_element", "jsx_self_closing_element"):
                nm = node.child_by_field_name("name")
                if nm is not None:
                    txt = _node_text(nm, raw)
                    if txt and txt[0].isupper():
                        record(ln, txt)
            elif nt == "decorator":
                txt = _node_text(node, raw).lstrip("@").split("(", 1)[0]
                if txt:
                    record(ln, txt)
            for ch in node.children:
                walk(ch)

        walk(tree.root_node)
        return calls
    except Exception:
        return None


CallRow = Tuple[str, str, int]  # (src_qualified_symbol, callee_name, line)
_CALL_IDENT_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_DECORATOR_RE = re.compile(r"^\s*@([A-Za-z_][\w.]*)")
_JSX_COMP_RE = re.compile(r"<([A-Z][A-Za-z0-9_]*)\b")
_DI_ARG_RE = re.compile(r"\b(?:Depends|inject|provide|register|use|UseGuards|UseInterceptors|add_route|include_router)\s*\(([^)]+)\)")
_CALL_SKIP_KW = {
    "if", "for", "foreach", "while", "switch", "catch", "return", "else", "synchronized", "using",
    "lock", "try", "do", "new", "throw", "case",
    "def", "class", "function", "func", "fn", "import", "from", "export", "const", "let", "var",
    "type", "struct", "interface", "enum", "trait", "impl", "async", "await", "yield", "typeof",
    "sizeof", "match", "select", "defer", "go", "print", "len", "str", "int", "float", "bool",
    "dict", "list", "set", "tuple", "range", "enumerate", "sorted", "isinstance", "getattr",
    "setattr", "hasattr", "super", "require", "console", "log", "println", "fmt", "make", "append",
    "True", "False", "None", "self", "cls", "this", "null", "undefined",
}


def _py_expr_leaf(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _py_expr_leaf(node.func)
    return ""


def extract_calls(text: str, lang: str, syms: Sequence[SymbolRow]) -> List[CallRow]:
    """Extract function/method calls, decorators, base classes, JSX components, and DI/callback references."""
    calls: List[CallRow] = []
    if lang in ("py", "pyi"):
        try:
            tree = ast.parse(text)
        except Exception:
            return calls

        seen_global: Set[Tuple[str, str, int]] = set()

        def add_call(src_q: str, src_name: str, cname: str, ln: int) -> None:
            if cname and cname not in _CALL_SKIP_KW and cname != src_name:
                key = (src_q, cname, ln)
                if key not in seen_global:
                    seen_global.add(key)
                    calls.append(key)

        def record_call_node(src_q: str, src_name: str, call_node: ast.Call, fallback_ln: int) -> None:
            ln = getattr(call_node, "lineno", fallback_ln)
            add_call(src_q, src_name, _py_expr_leaf(call_node.func), ln)
            # Capture callback & dependency-injection symbol references passed as args/kwargs (e.g. Depends(verify_token))
            for arg in list(call_node.args) + [kw.value for kw in call_node.keywords]:
                if isinstance(arg, (ast.Name, ast.Attribute)):
                    ref_name = _py_expr_leaf(arg)
                    if ref_name and len(ref_name) >= 3:
                        add_call(src_q, src_name, ref_name, getattr(arg, "lineno", ln))

        def walk_body(nodes: Sequence[ast.stmt], stack: List[str]) -> None:
            for n in nodes:
                if isinstance(n, ast.ClassDef):
                    cls_q = ".".join(stack + [n.name])
                    for dec in n.decorator_list:
                        add_call(cls_q, n.name, _py_expr_leaf(dec), getattr(dec, "lineno", n.lineno))
                        if isinstance(dec, ast.Call):
                            record_call_node(cls_q, n.name, dec, n.lineno)
                    for base in n.bases:
                        add_call(cls_q, n.name, _py_expr_leaf(base), getattr(base, "lineno", n.lineno))
                    walk_body(n.body, stack + [n.name])
                elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    src_q = ".".join(stack + [n.name])
                    for dec in n.decorator_list:
                        add_call(src_q, n.name, _py_expr_leaf(dec), getattr(dec, "lineno", n.lineno))
                        if isinstance(dec, ast.Call):
                            record_call_node(src_q, n.name, dec, n.lineno)
                    for sub in ast.walk(n):
                        if isinstance(sub, ast.Call):
                            record_call_node(src_q, n.name, sub, n.lineno)
                elif not stack:
                    # Module-level wiring calls (e.g. register(Handler), app.include_router(router))
                    for sub in ast.walk(n):
                        if isinstance(sub, ast.Call):
                            record_call_node("<module>", "", sub, getattr(n, "lineno", 1))

        walk_body(tree.body, [])
        return calls

    if f".{lang}" not in CODE_EXTS:
        return calls

    ts_calls = _try_treesitter_calls(text, lang, syms)
    if ts_calls is not None:
        return ts_calls

    lines = text.splitlines()
    for name, qname, kind, start_ln, end_ln, _sig, _doc in syms:
        if kind not in ("function", "async_function", "method", "class"):
            continue
        seen_local: Set[Tuple[str, int]] = set()
        # Check up to 3 lines immediately above symbol for decorators (@UseGuards(AuthGuard), @Injectable)
        for dln in range(max(1, start_ln - 3), start_ln):
            dm = _DECORATOR_RE.match(lines[dln - 1])
            if dm:
                dname = dm.group(1).rsplit(".", 1)[-1]
                if dname and dname not in _CALL_SKIP_KW and (dname, dln) not in seen_local:
                    seen_local.add((dname, dln))
                    calls.append((qname, dname, dln))
                for di_m in _DI_ARG_RE.finditer(lines[dln - 1]):
                    for tok in re.findall(r"\b([A-Za-z_]\w{2,})\b", di_m.group(1)):
                        if tok not in _CALL_SKIP_KW and tok != name and (tok, dln) not in seen_local:
                            seen_local.add((tok, dln))
                            calls.append((qname, tok, dln))
        if kind == "class":
            continue
        for ln in range(max(1, start_ln + 1), min(len(lines), end_ln) + 1):
            raw_line = lines[ln - 1]
            code_part = raw_line.split("//", 1)[0]
            if code_part.lstrip().startswith(("#", "*", "/*")):
                continue
            code_part = re.sub(r"""(['"`])(?:\\.|(?!\1).)*\1""", " ", code_part)
            for m in _CALL_IDENT_RE.finditer(code_part):
                callee = m.group(1)
                if callee and callee not in _CALL_SKIP_KW and callee != name and (callee, ln) not in seen_local:
                    seen_local.add((callee, ln))
                    calls.append((qname, callee, ln))
            # JSX component invocations (<AuthModal .../>)
            if lang in ("jsx", "tsx", "vue", "svelte", "astro"):
                for jm in _JSX_COMP_RE.finditer(code_part):
                    comp = jm.group(1)
                    if comp and comp != name and (comp, ln) not in seen_local:
                        seen_local.add((comp, ln))
                        calls.append((qname, comp, ln))
            # DI / callback identifiers passed to wiring calls
            for di_m in _DI_ARG_RE.finditer(code_part):
                for tok in re.findall(r"\b([A-Za-z_]\w{2,})\b", di_m.group(1)):
                    if tok not in _CALL_SKIP_KW and tok != name and (tok, ln) not in seen_local:
                        seen_local.add((tok, ln))
                        calls.append((qname, tok, ln))
    return calls

CODE_EXTS: Set[str] = {
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".java", ".kt", ".kts", ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".cc", ".hh",
    ".cxx", ".hxx", ".inl", ".ipp", ".ixx", ".cppm", ".m", ".mm", ".cu", ".cuh",
    ".glsl", ".vert", ".frag", ".comp", ".geom", ".tesc", ".tese", ".hlsl", ".hlsli", ".wgsl", ".metal",
    ".cs", ".php", ".rb", ".swift", ".scala",
    ".vue", ".svelte", ".astro", ".dart", ".zig", ".lua", ".ex", ".exs", ".sol", ".groovy",
}

_C_LIKE_LANGS: Set[str] = {
    "java", "kt", "kts", "cs", "swift", "cpp", "cxx", "cc", "c", "h", "hpp", "hxx", "hh",
    "inl", "ipp", "ixx", "cppm", "m", "mm", "cu", "cuh", "php", "scala", "dart", "sol", "groovy",
    "glsl", "vert", "frag", "comp", "geom", "tesc", "tese", "hlsl", "hlsli", "wgsl", "metal",
}

_JS_TS_SYM: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")),
    ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)")),
    ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*=")),
    ("enum", re.compile(r"^\s*(?:export\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)")),
    ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\(")),
    ("function", re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:<[^>]*>\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=>{]+)?=>")),
)
_JS_TS_METHOD_RE = re.compile(
    r"^\s+(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*([A-Za-z_$#][\w$]*)\s*(?:<[^>]*>)?\s*\([^;]*\)\s*(?::\s*[^\{;]+)?\s*\{"
)
_JS_TS_IMP = re.compile(r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|import\s*\(\s*|require\s*\(\s*|export\s+[\s\S]*?\s+from\s+)['"]([^'"]+)['"]""")

_GO_METHOD_RE = re.compile(r"^func\s+\([^)]*?\*?\s*([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)\s*([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\(")
_GO_FUNC_RE = re.compile(r"^func\s+([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\(")
_GO_TYPE_RE = re.compile(r"^type\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?\s+(?:struct|interface|=|[A-Za-z_\[*])")
_GO_IMP = re.compile(r'^\s*(?:[A-Za-z_.]\w*\s+)?"([^"]+)"')

_RUST_IMPL_RE = re.compile(r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+(?:[A-Za-z_][\w:<>]*\s+for\s+)?([A-Za-z_]\w*)")
_RUST_SYM: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("function", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)")),
    ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+([A-Za-z_]\w*)")),
    ("enum", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+([A-Za-z_]\w*)")),
    ("trait", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?trait\s+([A-Za-z_]\w*)")),
)
_RUST_USE = re.compile(r"^\s*(?:pub\s+)?(?:use|mod)\s+([A-Za-z0-9_:]+)")

_C_LIKE_SYM = (
    ("class", re.compile(r"^\s*(?:(?:public|private|protected|internal|final|abstract|sealed|data|open|static)\s+)*(?:class|interface|struct|enum|protocol|record|actor)\s+([A-Za-z_]\w*)")),
    ("function", re.compile(r"^\s*(?:(?:public|private|protected|internal|static|final|override|virtual|inline|extern|async|suspend|fun|func|def|fn)\s+)*[A-Za-z_][\w<>,\[\]*&?:]*\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:->\s*[^\{]+)?\s*\{")),
)
_C_LIKE_TYPE_RE = _C_LIKE_SYM[0][1]
_C_TYPE_KW_HINT = ("class ", "struct ", "enum ", "interface ", "protocol ", "record ", "actor ")
_C_SKIP_STMT_PREFIXES = ("return ", "if ", "if(", "for ", "for(", "while ", "while(", "switch ", "switch(", "case ", "else", "break", "continue", "goto ", "delete ", "throw ")
_C_FUNC_HEAD_RE = re.compile(
    r"^\s*(?:[^=;\n{}()]+?\s+)?([A-Za-z_~]\w*(?:::[A-Za-z_~]\w*)*)\s*\("
)
_CTRL_KW = {"if", "for", "foreach", "while", "switch", "catch", "return", "else", "synchronized", "using", "lock", "try", "do", "new", "throw", "case"}
_C_NON_FUNC_KW = _CTRL_KW | {"static_assert", "decltype", "sizeof", "alignof", "typeof", "defined", "layout"}
_CMAKE_SYM_RE = re.compile(r"^\s*(function|macro)\s*\(\s*([A-Za-z_][\w-]*)", re.IGNORECASE)
_MD_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_JSON_RE, _YAML_RE, _TOML_RE = re.compile(r'^  "([^"]+)":'), re.compile(r"^([A-Za-z0-9_.-]+)\s*:"), re.compile(r"^\[([^\]]+)\]")

_RUBY_OPEN_RE = re.compile(r"^\s*(?:class|module|def|if|unless|case|while|until|for|begin)\b|\bdo\s*(?:\|[^|]*\|)?\s*(?:#.*)?$")
_RUBY_END_RE = re.compile(r"^\s*end\b")

SymbolRow = Tuple[str, str, str, int, int, str, str]


def _clean_sig(raw: str, already_redacted: bool = False, limit: int = 240) -> str:
    s = sanitize_inline(raw)
    return s[:limit] if already_redacted else redact_secrets(s)[:limit]


def _unparse(node: ast.AST) -> str:
    if hasattr(ast, "unparse"):
        try:
            return ast.unparse(node)
        except Exception:
            return ""
    return ""


def _py_start_line(node: ast.AST) -> int:
    lineno = getattr(node, "lineno", 1)
    decs = getattr(node, "decorator_list", None) or []
    if decs:
        return min([lineno] + [getattr(d, "lineno", lineno) for d in decs])
    return lineno


def _extract_python(text: str, *, already_redacted: bool = False) -> Tuple[List[SymbolRow], List[Tuple[str, str]], Optional[str]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, TypeError):
        return [], [], None
    mod_doc = ast.get_docstring(tree)
    syms: List[SymbolRow] = []
    imports: List[Tuple[str, str]] = []

    def visit(nodes: Sequence[ast.stmt], stack: List[str]) -> None:
        for n in nodes:
            if isinstance(n, ast.Import):
                imports.extend((a.name, "import") for a in n.names)
            elif isinstance(n, ast.ImportFrom):
                mod = f"{'.' * (n.level or 0)}{n.module or ''}"
                if mod:
                    imports.append((mod, "import_from"))
                for a in n.names:
                    if a.name != "*":
                        imports.append((f"{mod}.{a.name}" if mod and not mod.endswith(".") else f"{mod}{a.name}", "import_from_member"))
            elif isinstance(n, ast.ClassDef):
                qname = ".".join(stack + [n.name])
                bases = [b for b in (_unparse(x) for x in n.bases) if b]
                sig = f"class {n.name}({', '.join(bases)})" if bases else f"class {n.name}"
                doc = (ast.get_docstring(n) or "").splitlines()
                first_doc = _clean_sig(doc[0], already_redacted, 160) if doc else ""
                start, end = _py_start_line(n), getattr(n, "end_lineno", None) or getattr(n, "lineno", 1)
                syms.append((n.name, qname, "class", start, end, _clean_sig(sig, already_redacted), first_doc))
                visit(n.body, stack + [n.name])
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_async = isinstance(n, ast.AsyncFunctionDef)
                kind = "method" if stack else ("async_function" if is_async else "function")
                ret = _unparse(n.returns) if n.returns else ""
                sig = f"{'async ' if is_async else ''}def {n.name}({_unparse(n.args)})" + (f" -> {ret}" if ret else "")
                doc = (ast.get_docstring(n) or "").splitlines()
                first_doc = _clean_sig(doc[0], already_redacted, 160) if doc else ""
                start, end = _py_start_line(n), getattr(n, "end_lineno", None) or getattr(n, "lineno", 1)
                syms.append((n.name, ".".join(stack + [n.name]), kind, start, end, _clean_sig(sig, already_redacted), first_doc))

    visit(tree.body, [])
    return syms, imports, mod_doc


def _brace_end(lines: List[str], start_idx: int) -> int:
    """Count `{` / `}` depth while skipping single/double/backtick strings and `//` or `/* */` comments."""
    depth = 0
    seen_open = False
    in_block_comment = False
    quote: Optional[str] = None

    for idx in range(start_idx, min(len(lines), start_idx + 2000)):
        line = lines[idx]
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue
            if quote is not None:
                if ch == "\\" and quote != "`":
                    i += 2
                    continue
                if ch == "\\" and quote == "`":
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                i += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch in ("'", '"', "`"):
                # Rust lifetime like `'a` is not a char literal unless closed with `'` after 1-2 chars
                if ch == "'" and i + 2 < n and line[i + 1].isalpha() and line[i + 2] != "'":
                    i += 1
                    continue
                quote = ch
                i += 1
                continue
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
            i += 1
        # Single-line quotes don't span lines (except JS/Go backticks)
        if quote in ("'", '"'):
            quote = None
        if not seen_open and idx > start_idx + 3 and line.rstrip().endswith(";"):
            return idx + 1
    return min(len(lines), start_idx + 1)


def _ruby_end(lines: List[str], start_idx: int) -> int:
    depth = 0
    for idx in range(start_idx, min(len(lines), start_idx + 2000)):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _RUBY_OPEN_RE.search(lines[idx]):
            depth += 1
        if _RUBY_END_RE.match(lines[idx]):
            depth -= 1
            if depth <= 0:
                return idx + 1
    return min(len(lines), start_idx + 1)


def _extract_js_ts(text: str, lines: List[str], *, already_redacted: bool = False) -> Tuple[List[SymbolRow], List[Tuple[str, str]]]:
    syms: List[SymbolRow] = []
    imports = [(m.group(1), "import") for m in _JS_TS_IMP.finditer(text)]
    active_classes: List[Tuple[str, int]] = []  # (class_name, end_line)

    for idx, line in enumerate(lines):
        lineno = idx + 1
        active_classes = [(cname, cend) for cname, cend in active_classes if lineno <= cend]
        matched_top = False
        for kind, pat in _JS_TS_SYM:
            m = pat.match(line)
            if m and m.group(1) not in _CTRL_KW:
                name = m.group(1)
                end_ln = _brace_end(lines, idx)
                syms.append((name, name, kind, lineno, end_ln, _clean_sig(line, already_redacted), ""))
                if kind == "class":
                    active_classes.append((name, end_ln))
                matched_top = True
                break
        if matched_top:
            continue
        if active_classes:
            mm = _JS_TS_METHOD_RE.match(line)
            if mm and mm.group(1) not in _CTRL_KW:
                mname = mm.group(1)
                cls = active_classes[-1][0]
                end_ln = _brace_end(lines, idx)
                syms.append((mname, f"{cls}.{mname}", "method", lineno, end_ln, _clean_sig(line, already_redacted), ""))
    return syms, imports


def _extract_go(lines: List[str], *, already_redacted: bool = False) -> Tuple[List[SymbolRow], List[Tuple[str, str]]]:
    syms: List[SymbolRow] = []
    imports: List[Tuple[str, str]] = []
    in_blk = False
    for idx, line in enumerate(lines):
        s = line.strip()
        if s.startswith("import ("):
            in_blk = True
        elif in_blk:
            if s == ")":
                in_blk = False
            else:
                m_imp = _GO_IMP.match(line)
                if m_imp:
                    imports.append((m_imp.group(1), "import"))
        elif s.startswith("import "):
            m_single = re.search(r'"([^"]+)"', s)
            if m_single:
                imports.append((m_single.group(1), "import"))

        mm = _GO_METHOD_RE.match(line)
        if mm:
            recv, mname = mm.group(1), mm.group(2)
            syms.append((mname, f"{recv}.{mname}", "method", idx + 1, _brace_end(lines, idx), _clean_sig(line, already_redacted), ""))
            continue
        mf = _GO_FUNC_RE.match(line)
        if mf:
            fname = mf.group(1)
            syms.append((fname, fname, "function", idx + 1, _brace_end(lines, idx), _clean_sig(line, already_redacted), ""))
            continue
        mt = _GO_TYPE_RE.match(line)
        if mt:
            tname = mt.group(1)
            end_ln = _brace_end(lines, idx) if "{" in line else idx + 1
            syms.append((tname, tname, "type", idx + 1, end_ln, _clean_sig(line, already_redacted), ""))
    return syms, imports


def _extract_rust(lines: List[str], *, already_redacted: bool = False) -> Tuple[List[SymbolRow], List[Tuple[str, str]]]:
    syms: List[SymbolRow] = []
    imports = [(m.group(1), "use") for l in lines for m in [_RUST_USE.match(l)] if m]
    active_impls: List[Tuple[str, int]] = []

    for idx, line in enumerate(lines):
        lineno = idx + 1
        active_impls = [(sname, send) for sname, send in active_impls if lineno <= send]
        mi = _RUST_IMPL_RE.match(line)
        if mi:
            target = mi.group(1)
            end_ln = _brace_end(lines, idx)
            syms.append((target, target, "impl", lineno, end_ln, _clean_sig(line, already_redacted), ""))
            active_impls.append((target, end_ln))
            continue
        for kind, pat in _RUST_SYM:
            m = pat.match(line)
            if m and m.group(1) not in _CTRL_KW:
                name = m.group(1)
                end_ln = _brace_end(lines, idx) if ("{" in line or kind == "function") else idx + 1
                if kind == "function" and active_impls:
                    owner = active_impls[-1][0]
                    syms.append((name, f"{owner}.{name}", "method", lineno, end_ln, _clean_sig(line, already_redacted), ""))
                else:
                    syms.append((name, name, kind, lineno, end_ln, _clean_sig(line, already_redacted), ""))
                break
    return syms, imports


def _find_c_func_body(lines: Sequence[str], start_idx: int, paren_col: int) -> Optional[Tuple[int, int]]:
    """Scan up to 8 header lines from `(` to find matching `)` followed by `{` (rejecting `;` declarations/calls)."""
    p_depth = 0
    seen_close = False
    limit = min(len(lines), start_idx + 8)
    for lidx in range(start_idx, limit):
        ln = lines[lidx]
        if lidx > start_idx and ln.lstrip().startswith("#"):
            return None
        col0 = paren_col if lidx == start_idx else 0
        sub = ln[col0:]
        if not seen_close:
            for j, ch in enumerate(sub):
                if ch == "/" and j + 1 < len(sub) and sub[j + 1] == "/":
                    break
                if ch == "(":
                    p_depth += 1
                elif ch == ")":
                    p_depth -= 1
                    if p_depth == 0:
                        seen_close = True
                        tail = sub[j + 1 :].split("//", 1)[0]
                        if ";" in tail and ("{" not in tail or tail.index(";") < tail.index("{")):
                            return None
                        if "{" in tail:
                            return lidx, lidx
                        break
        else:
            code = sub.split("//", 1)[0]
            if ";" in code and ("{" not in code or code.index(";") < code.index("{")):
                return None
            if "{" in code:
                return lidx, lidx
    return None


def _extract_c_like(lines: List[str], *, already_redacted: bool = False) -> Tuple[List[SymbolRow], List[Tuple[str, str]]]:
    """Extract classes/structs/methods/functions (single- and multi-line) + `#include`/`import`/`using` edges."""
    syms: List[SymbolRow] = []
    imports: List[Tuple[str, str]] = []
    in_blk_comment = False
    skip_until = -1

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if in_blk_comment:
            if "*/" in stripped:
                in_blk_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_blk_comment = True
            continue
        if not stripped or stripped.startswith("//"):
            continue
        if stripped.startswith("#include") or stripped.startswith("import ") or stripped.startswith("using "):
            mi = re.match(r'^\s*(?:import|using|#include)\s+[<"]?([A-Za-z0-9_./:-]+)[>"]?', line)
            if mi:
                imports.append((mi.group(1), "import"))
            continue
        if stripped.startswith("#") or idx <= skip_until:
            continue

        if any(kw in stripped for kw in _C_TYPE_KW_HINT):
            mc = _C_LIKE_TYPE_RE.match(line)
            if mc and mc.group(1) not in _CTRL_KW:
                code_part = line.split("//", 1)[0]
                # Skip forward declarations like `struct Foo;` unless opening `{` follows on this or next line
                if ";" in code_part and "{" not in code_part:
                    continue
                has_open = "{" in code_part or (idx + 1 < len(lines) and "{" in lines[idx + 1].split("//", 1)[0])
                if has_open:
                    brace_ln = idx if "{" in code_part else idx + 1
                    end_ln = _brace_end(lines, brace_ln)
                    syms.append((mc.group(1), mc.group(1), "class", idx + 1, end_ln, _clean_sig(line, already_redacted), ""))
                    continue

        if "(" not in stripped or stripped.startswith(_C_SKIP_STMT_PREFIXES):
            continue
        mf = _C_FUNC_HEAD_RE.match(line)
        if not mf:
            continue
        raw_name = mf.group(1)
        leaf = raw_name.rsplit("::", 1)[-1]
        if leaf in _C_NON_FUNC_KW:
            continue
        prefix = line[: mf.start(1)].strip()
        if any(tok in prefix for tok in (".", "->", "<<", ">>", "?", "return", "throw", "new ", "delete ")):
            continue
        sig_line = line
        if not prefix and "::" not in raw_name:
            if idx == 0:
                continue
            prev = lines[idx - 1].strip()
            if not prev or prev.startswith(("//", "/*", "*", "#")) or prev.endswith((";", "{", "}", ":")):
                continue
            sig_line = f"{prev} {stripped}"

        found = _find_c_func_body(lines, idx, mf.end() - 1)
        if found is None:
            continue
        hdr_end_idx, brace_idx = found
        end_ln = _brace_end(lines, brace_idx)
        qual = raw_name.replace("::", ".")
        syms.append((leaf, qual, "function", idx + 1, end_ln, _clean_sig(sig_line, already_redacted), ""))
        skip_until = hdr_end_idx

    return syms, imports


def _extract_non_python(text: str, lang: str, *, already_redacted: bool = False) -> Tuple[List[SymbolRow], List[Tuple[str, str]]]:
    lines, syms, imports = text.splitlines(), [], []
    if lang in ("md", "mdx", "rst"):
        hd: List[Tuple[int, int, str]] = []
        in_fence: Optional[str] = None
        for i, l in enumerate(lines):
            fm = _FENCE_RE.match(l)
            if fm:
                tok = fm.group(1)[0]
                if in_fence is None:
                    in_fence = tok
                elif in_fence == tok:
                    in_fence = None
                continue
            if in_fence is not None:
                continue
            m = _MD_RE.match(l)
            if m:
                hd.append((i + 1, len(m.group(1)), sanitize_inline(m.group(2))))
        for i, (ln, lvl, title) in enumerate(hd):
            end = next((nln - 1 for nln, nlvl, _ in hd[i + 1 :] if nlvl <= lvl), len(lines))
            ct = title if already_redacted else redact_secrets(title)
            syms.append((ct[:80], ct[:120], f"h{lvl}", ln, max(ln, end), f"{'#' * lvl} {ct}"[:240], ""))
        return syms, imports
    if lang in ("json", "yaml", "yml", "toml"):
        rx, kind, fmt = (_JSON_RE, "key", '"{}"') if lang == "json" else ((_TOML_RE, "section", "[{}]") if lang == "toml" else (_YAML_RE, "key", "{}:"))
        for idx, line in enumerate(lines[:500]):
            m = rx.match(line.strip() if lang == "toml" else line)
            if m:
                k = sanitize_inline(m.group(1))
                syms.append((k, k, kind, idx + 1, idx + 1, fmt.format(k), ""))
        return syms, imports

    if lang in ("js", "jsx", "mjs", "cjs", "ts", "tsx", "mts", "cts", "vue", "svelte", "astro"):
        return _extract_js_ts(text, lines, already_redacted=already_redacted)
    if lang == "go":
        return _extract_go(lines, already_redacted=already_redacted)
    if lang == "rs":
        return _extract_rust(lines, already_redacted=already_redacted)
    if lang == "rb":
        rb_pats = (
            ("class", re.compile(r"^\s*(?:class|module)\s+([A-Za-z_][\w:]*)")),
            ("function", re.compile(r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[!?=]?)")),
        )
        for idx, line in enumerate(lines):
            for kind, pat in rb_pats:
                m = pat.match(line)
                if m and m.group(1) not in _CTRL_KW:
                    syms.append((m.group(1), m.group(1), kind, idx + 1, _ruby_end(lines, idx), _clean_sig(line, already_redacted), ""))
                    break
        return syms, imports

    if lang in _C_LIKE_LANGS:
        return _extract_c_like(lines, already_redacted=already_redacted)
    if lang in ("cmake", "cmakelists.txt"):
        for idx, line in enumerate(lines):
            mc = _CMAKE_SYM_RE.match(line)
            if mc:
                kind = "function" if mc.group(1).lower() == "function" else "macro"
                end_kw = f"end{kind}"
                end_ln = next((j + 1 for j in range(idx + 1, min(len(lines), idx + 300)) if lines[j].lstrip().lower().startswith(end_kw)), idx + 1)
                syms.append((mc.group(2), mc.group(2), kind, idx + 1, end_ln, _clean_sig(line, already_redacted), ""))
        return syms, imports
    if lang in ("sh", "bash", "zsh"):
        patterns = (("function", re.compile(r"^\s*(?:function\s+)?([A-Za-z_]\w*)\s*\(\)\s*\{")),)
        for idx, line in enumerate(lines):
            for kind, pat in patterns:
                m = pat.match(line)
                if m and m.group(1) not in _CTRL_KW:
                    syms.append((m.group(1), m.group(1), kind, idx + 1, _brace_end(lines, idx), _clean_sig(line, already_redacted), ""))
                    break
    return syms, imports


def extract_symbols_and_imports(text: str, lang: str, *, already_redacted: bool = False) -> Tuple[List[SymbolRow], List[Tuple[str, str]]]:
    if lang in ("py", "pyi"):
        syms, imps, _ = _extract_python(text, already_redacted=already_redacted)
        return syms, imps
    syms, imps = _extract_non_python(text, lang, already_redacted=already_redacted)
    ts_syms = _try_treesitter_extract(text, lang)
    return (ts_syms if ts_syms else syms), imps


def extract_file_metadata(text: str, lang: str, *, already_redacted: bool = False) -> Tuple[List[SymbolRow], List[Tuple[str, str]], str]:
    """Single-pass extraction of symbols, imports, and summary (uses tree-sitter when installed, else stdlib)."""
    if lang in ("py", "pyi"):
        syms, imps, mod_doc = _extract_python(text, already_redacted=already_redacted)
        return syms, imps, make_summary(text, lang, syms, precomputed_py_doc=mod_doc, already_redacted=already_redacted)
    syms, imps = _extract_non_python(text, lang, already_redacted=already_redacted)
    ts_syms = _try_treesitter_extract(text, lang)
    eff_syms = ts_syms if ts_syms else syms
    return eff_syms, imps, make_summary(text, lang, eff_syms, already_redacted=already_redacted)


def make_summary(text: str, lang: str, syms: Sequence[SymbolRow], *, precomputed_py_doc: Optional[str] = None, already_redacted: bool = False) -> str:
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if not lines:
        return f"Empty {lang} file."
    if lang in ("py", "pyi"):
        doc = precomputed_py_doc
        if doc is None:
            try:
                doc = ast.get_docstring(ast.parse(text))
            except Exception:
                doc = None
        if doc:
            first = sanitize_inline(" ".join(doc.strip().splitlines()[:2]))
            if first:
                return first[:220] if already_redacted else redact_secrets(first)[:220]
    if lang in ("md", "mdx"):
        for ln in lines[:15]:
            if ln.startswith("#"):
                return _clean_sig(ln.lstrip("# "), already_redacted, 220)
    cmts = [sanitize_inline(x.lstrip("#/* ")) for x in lines[:40] if x.startswith(("#", "//", "/*", "*")) and not x.startswith("#!")]
    cmts = [c for c in cmts if c and not c.startswith(("eslint", "type:"))][:2]
    if cmts:
        joined = " ".join(cmts)
        return joined[:220] if already_redacted else redact_secrets(joined)[:220]
    if syms:
        return f"{len(lines)} lines ({lang}); defines {', '.join(sanitize_inline(s[0]) for s in syms[:5])}"[:220]
    return f"{len(lines)} lines ({lang})"


def resolve_import_edge(
    src_path: str,
    raw_target: str,
    all_paths: Set[str],
    code_stem_index: Dict[str, List[str]],
    workspace_aliases: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    src_dir = Path(src_path).parent
    if raw_target.startswith(".") and "/" in raw_target:
        base = posixpath.normpath((src_dir / raw_target).as_posix())
        return next((base + s for s in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".py", "/index.ts", "/index.tsx", "/index.js") if (base + s) in all_paths), None)
    if raw_target.startswith("."):
        dots = len(raw_target) - len(raw_target.lstrip("."))
        rest, base_dir = raw_target[dots:].replace(".", "/"), src_dir
        for _ in range(max(0, dots - 1)):
            base_dir = base_dir.parent
        rel_base = posixpath.normpath((base_dir / rest).as_posix() if rest else base_dir.as_posix())
        return next((rel_base + s for s in (".py", "/__init__.py") if (rel_base + s) in all_paths), None)
    ws_hit = resolve_workspace_import(src_path, raw_target, all_paths, workspace_aliases)
    if ws_hit:
        return ws_hit
    slash = raw_target.replace(".", "/").replace("::", "/")
    direct = next((c for c in (raw_target, slash + ".py", slash + "/__init__.py", slash + ".ts", slash + ".tsx", slash + ".js", slash + "/index.ts", slash + "/index.js", slash + ".go", slash + ".rs", f"src/{slash}.py", f"src/{slash}.ts", f"src/{slash}.js") if c in all_paths), None)
    if direct:
        return direct
    leaf = slash.split("/")[-1]
    if leaf:
        cands = [p for p in code_stem_index.get(leaf, []) if p != src_path]
        same = [p for p in cands if Path(p).suffix.lower() == Path(src_path).suffix.lower()]
        return same[0] if len(same) == 1 else (cands[0] if len(cands) == 1 else None)
    return None
