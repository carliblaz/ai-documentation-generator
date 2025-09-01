#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Extended multi-language repo scanner -> HTML documentation (MVP, zero deps)
Languages (code): Python, JavaScript/TypeScript, Go, PHP, Rust, Java, C#, Kotlin, C/C++, Ruby, Lua, Swift
Configs/markup: YAML, JSON, TOML/INI, XML, HTML, CSS, Dockerfile, Makefile, SQL, GraphQL, Proto
- Extracts functions/classes (best-effort) for code files
- Extracts env vars across languages
- Smart summaries for config files (e.g., Kubernetes YAML, Dockerfile, Makefile)
- Reads common metadata files
- Optional vLLM (OpenAI-compatible) endpoint for project summary
- Writes docs/index.html
"""

import argparse
import ast
import html
import json
import os
import re
import sys
import textwrap
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import tomllib  # py311+
except Exception:
    tomllib = None

import urllib.request

# ---------------------------
# Data containers
# ---------------------------

@dataclass
class FunctionInfo:
    name: str
    signature: str = "()"
    doc: Optional[str] = None
    is_async: bool = False
    lineno: Optional[int] = None

@dataclass
class ClassInfo:
    name: str
    doc: Optional[str] = None
    methods: List[FunctionInfo] = field(default_factory=list)
    lineno: Optional[int] = None

@dataclass
class FileDoc:
    path: str
    language: str  # e.g., python, javascript, yaml, dockerfile, etc.
    doc: Optional[str]
    functions: List[FunctionInfo]
    classes: List[ClassInfo]
    env_vars: List[str]
    total_lines: int
    has_entrypoint: bool = False
    config_summary: Optional[str] = None  # for YAML/JSON/etc.

@dataclass
class RepoReport:
    title: str
    root: str
    files: List[FileDoc]
    readme_md: Optional[str]
    requirements: Optional[str]
    pyproject: Optional[Dict]
    package_json: Optional[Dict]
    go_mod: Optional[str]
    composer_json: Optional[Dict]
    file_count: int
    lang_file_counts: Dict[str, int]
    total_loc: int
    generated_summary: Optional[str] = None

# ---------------------------
# Utils
# ---------------------------

def safe_read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None

def count_loc(text: Optional[str]) -> int:
    return 0 if not text else len(text.splitlines())

def html_escape(s: Optional[str]) -> str:
    return "" if not s else html.escape(s)

def short(s: Optional[str], lim: int = 500) -> str:
    if not s:
        return ""
    s = s.strip()
    return s if len(s) <= lim else s[: lim - 1] + "…"

def rel(root: Path, p: Path) -> str:
    try:
        return os.path.relpath(p, root)
    except Exception:
        return str(p)

# ---------------------------
# Language maps / skipping
# ---------------------------

LANG_BY_EXT = {
    # code
    ".py": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".go": "go",
    ".php": "php",
    ".rs": "rust",
    ".java": "java",
    ".cs": "csharp",
    ".kt": "kotlin",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp",
    ".rb": "ruby",
    ".lua": "lua",
    ".swift": "swift",
    # config / markup
    ".yml": "yaml", ".yaml": "yaml",
    ".json": "json",
    ".toml": "toml", ".ini": "ini", ".cfg": "ini",
    ".xml": "xml",
    ".html": "html", ".htm": "html",
    ".css": "css",
    ".sql": "sql",
    ".graphql": "graphql", ".gql": "graphql",
    ".proto": "proto",
    ".md": "markdown",
}

FILE_NAME_LANG = {
    "dockerfile": "dockerfile",
    "makefile": "makefile",
    "pom.xml": "xml",
    "go.mod": "gomod",
}

SKIP_DIR_FRAGMENTS = ("node_modules", "dist", "build", ".git", ".venv", "venv", "site-packages", "target", ".next", ".turbo", ".cache")

def should_skip(path: Path) -> bool:
    s = str(path)
    return any(f in s for f in SKIP_DIR_FRAGMENTS)

# ---------------------------
# Env-var regex per language
# ---------------------------

ENV_PATTERNS = {
    "python": [
        re.compile(r"os\.getenv\(\s*[\"']([\w\-\.]+)[\"']"),
        re.compile(r"os\.environ\[\s*[\"']([\w\-\.]+)[\"']\s*\]"),
    ],
    "javascript": [
        re.compile(r"process\.env\.([A-Za-z_][A-Za-z0-9_]*)"),
        re.compile(r"process\.env\[\s*[\"'`]([A-Za-z_][A-Za-z0-9_]*)[\"'`]\s*\]"),
    ],
    "typescript": [
        re.compile(r"process\.env\.([A-Za-z_][A-Za-z0-9_]*)"),
        re.compile(r"process\.env\[\s*[\"'`]([A-Za-z_][A-Za-z0-9_]*)[\"'`]\s*\]"),
    ],
    "go": [
        re.compile(r"os\.Getenv\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\"\s*\)"),
        re.compile(r"os\.LookupEnv\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\"\s*\)"),
    ],
    "php": [
        re.compile(r"getenv\(\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']\s*\)"),
        re.compile(r"\$_ENV\[\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']\s*\]"),
        re.compile(r"\$_SERVER\[\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']\s*\]"),
    ],
    "rust": [
        re.compile(r"std::env::var\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\"\s*\)"),
    ],
    "java": [
        re.compile(r"System\.getenv\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\"\s*\)"),
    ],
    "kotlin": [
        re.compile(r"System\.getenv\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\"\s*\)"),
    ],
    "csharp": [
        re.compile(r"Environment\.GetEnvironmentVariable\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\"\s*\)"),
    ],
    "c": [
        re.compile(r"getenv\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\"\s*\)"),
    ],
    "cpp": [
        re.compile(r"getenv\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\"\s*\)"),
    ],
    "ruby": [
        re.compile(r"ENV\[\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']\s*\]"),
    ],
    "lua": [
        re.compile(r"os\.getenv\(\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']\s*\)"),
    ],
    "shell": [
        re.compile(r"export\s+([A-Za-z_][A-Za-z0-9_]*)\s*="),
        re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?"),
    ],
    "dockerfile": [
        re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE),
        re.compile(r"^\s*ENV\s+([A-Za-z_][A-Za-z0-9_]*)\s*=", re.MULTILINE),
    ],
    "yaml": [
        re.compile(r"^\s*-\s*name:\s*([A-Za-z_][A-Za-z0-9_]*)\s*$", re.MULTILINE),  # k8s env: - name: VAR
    ],
}

def find_env_vars(text: str, lang: str) -> List[str]:
    found = set()
    for rx in ENV_PATTERNS.get(lang, []):
        for m in rx.finditer(text or ""):
            found.add(m.group(1))
    return sorted(found)

# ---------------------------
# Scanners
# ---------------------------

# Python (AST)
def py_signature(fn: ast.FunctionDef) -> str:
    def fmt_arg(a):
        if a.annotation:
            return f"{a.arg}: {ast.unparse(a.annotation)}"
        return a.arg
    parts = []
    defaults = [None] * (len(fn.args.args) - len(fn.args.defaults)) + fn.args.defaults
    for a, d in zip(fn.args.args, defaults):
        s = fmt_arg(a)
        if d is not None:
            s += f"={ast.unparse(d)}"
        parts.append(s)
    if fn.args.vararg:
        parts.append("*" + fmt_arg(fn.args.vararg))
    if fn.args.kwonlyargs:
        if not fn.args.vararg:
            parts.append("*")
        for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults):
            s = fmt_arg(a)
            if d is not None:
                s += f"={ast.unparse(d)}"
            parts.append(s)
    if fn.args.kwarg:
        parts.append("**" + fmt_arg(fn.args.kwarg))
    return "(" + ", ".join(parts) + ")"

def scan_python(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "python")
    has_entry = bool(re.search(r"if\s+__name__\s*==\s*['\"]__main__['\"]\s*:", src))
    try:
        tree = ast.parse(src, filename=str(path))
    except Exception:
        return FileDoc(rel(root, path), "python", None, [], [], envs, total, has_entry)
    for node in ast.walk(tree):
        for c in ast.iter_child_nodes(node):
            c.parent = node
    doc = ast.get_docstring(tree)
    funcs: List[FunctionInfo] = []
    classes: List[ClassInfo] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and isinstance(getattr(node, "parent", None), ast.Module):
            funcs.append(FunctionInfo(name=node.name, signature=py_signature(node), doc=ast.get_docstring(node), is_async=isinstance(node, ast.AsyncFunctionDef), lineno=getattr(node, "lineno", None)))
        if isinstance(node, ast.ClassDef):
            ci = ClassInfo(name=node.name, doc=ast.get_docstring(node), methods=[], lineno=getattr(node, "lineno", None))
            for n in node.body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ci.methods.append(FunctionInfo(name=n.name, signature=py_signature(n), doc=ast.get_docstring(n), is_async=isinstance(n, ast.AsyncFunctionDef), lineno=getattr(n, "lineno", None)))
            classes.append(ci)
    funcs.sort(key=lambda f: (f.name.lower(), f.lineno or 0))
    classes.sort(key=lambda c: (c.name.lower(), c.lineno or 0))
    return FileDoc(rel(root, path), "python", doc, funcs, classes, envs, total, has_entry)

# JS/TS
JS_FUNC_PATTERNS = [
    re.compile(r"(?:export\s+)?function\s+([A-Za-z_\$][\w\$]*)\s*\(([^)]*)\)", re.MULTILINE),
    re.compile(r"(?:export\s+)?(?:const|let|var)\s+([A-Za-z_\$][\w\$]*)\s*=\s*\(([^)]*)\)\s*=>", re.MULTILINE),
    re.compile(r"(?:export\s+)?(?:const|let|var)\s+([A-Za-z_\$][\w\$]*)\s*=\s*function\s*\(([^)]*)\)", re.MULTILINE),
]
JS_CLASS_PATTERNS = [re.compile(r"(?:export\s+default\s+|export\s+)?class\s+([A-Za-z_\$][\w\$]*)\b", re.MULTILINE)]
JS_METHOD_PAT = re.compile(r"^\s*(?:async\s+)?([A-Za-z_\$][\w\$]*)\s*\(([^)]*)\)\s*{", re.MULTILINE)

def scan_js_like(path: Path, root: Path, language: str) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, language)
    funcs: List[FunctionInfo] = []
    for rx in JS_FUNC_PATTERNS:
        for m in rx.finditer(src):
            funcs.append(FunctionInfo(name=m.group(1), signature=f"({m.group(2).strip()})"))
    classes: List[ClassInfo] = []
    for rx in JS_CLASS_PATTERNS:
        for m in rx.finditer(src):
            cname = m.group(1)
            start = m.end()
            body = src[start:]
            nxt = body.find("class ")
            if nxt != -1:
                body = body[:nxt]
            methods = []
            for mm in JS_METHOD_PAT.finditer(body):
                mname, margs = mm.group(1), mm.group(2)
                if mname == "constructor":
                    continue
                methods.append(FunctionInfo(name=mname, signature=f"({margs.strip()})"))
            classes.append(ClassInfo(name=cname, methods=methods))
    has_entry = src.startswith("#!/usr/bin/env node") or ("require.main === module" in src)
    return FileDoc(rel(root, path), language, None, funcs, classes, envs, total, has_entry)

# Go
GO_PACKAGE = re.compile(r"^\s*package\s+([A-Za-z_]\w*)", re.MULTILINE)
GO_FUNC = re.compile(r"^\s*func\s+(\([^)]+\)\s*)?([A-Za-z_]\w*)\s*\(([^)]*)\)", re.MULTILINE)
def scan_go(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "go")
    pkg = GO_PACKAGE.search(src)
    pkgname = pkg.group(1) if pkg else None
    funcs, classes = [], []
    receivers: Dict[str,List[FunctionInfo]] = {}
    for m in GO_FUNC.finditer(src):
        recv, name, args = m.group(1), m.group(2), m.group(3)
        if recv:
            rname = re.sub(r"[\(\)\*\s]", "", recv)
            receivers.setdefault(rname, []).append(FunctionInfo(name=name, signature=f"({args})"))
        else:
            funcs.append(FunctionInfo(name=name, signature=f"({args})"))
    for r, ms in receivers.items():
        classes.append(ClassInfo(name=f"Receiver {r}", methods=ms))
    has_entry = (pkgname == "main") and (re.search(r"^\s*func\s+main\s*\(\s*\)", src, re.MULTILINE) is not None)
    return FileDoc(rel(root, path), "go", None, funcs, classes, envs, total, has_entry)

# PHP
PHP_FUNC = re.compile(r"function\s+([A-Za-z_]\w*)\s*\(([^)]*)\)", re.MULTILINE)
PHP_CLASS = re.compile(r"\bclass\s+([A-Za-z_]\w*)", re.MULTILINE)
PHP_METHOD = re.compile(r"(?:public|protected|private)?\s*(?:static\s+)?function\s+([A-Za-z_]\w*)\s*\(([^)]*)\)", re.MULTILINE)
def scan_php(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "php")
    funcs = [FunctionInfo(name=m.group(1), signature=f"({m.group(2)})") for m in PHP_FUNC.finditer(src)]
    classes: List[ClassInfo] = []
    for cm in PHP_CLASS.finditer(src):
        cname = cm.group(1)
        start = cm.end()
        body = src[start:]
        nxt = body.find("class ")
        if nxt != -1:
            body = body[:nxt]
        methods = [FunctionInfo(name=mm.group(1), signature=f"({mm.group(2)})") for mm in PHP_METHOD.finditer(body)]
        classes.append(ClassInfo(name=cname, methods=methods))
    has_entry = path.name.lower() in ("index.php", "artisan") or src.startswith("#!/usr/bin/env php")
    return FileDoc(rel(root, path), "php", None, funcs, classes, envs, total, has_entry)

# Rust
RS_FN = re.compile(r"^\s*pub\s+fn\s+(\w+)\s*\(([^)]*)\)|^\s*fn\s+(\w+)\s*\(([^)]*)\)", re.MULTILINE)
RS_STRUCT = re.compile(r"^\s*pub\s+struct\s+(\w+)|^\s*struct\s+(\w+)", re.MULTILINE)
RS_ENUM = re.compile(r"^\s*pub\s+enum\s+(\w+)|^\s*enum\s+(\w+)", re.MULTILINE)
def scan_rust(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "rust")
    funcs = []
    for m in RS_FN.finditer(src):
        name = m.group(1) or m.group(3)
        args = m.group(2) or m.group(4) or ""
        funcs.append(FunctionInfo(name=name, signature=f"({args})"))
    classes = []
    for rx in (RS_STRUCT, RS_ENUM):
        for m in rx.finditer(src):
            cname = m.group(1) or m.group(2)
            classes.append(ClassInfo(name=cname))
    has_entry = "fn main()" in src
    return FileDoc(rel(root, path), "rust", None, funcs, classes, envs, total, has_entry)

# Java / C# / Kotlin (regexy)
JAVA_METHOD = re.compile(r"(public|protected|private)?\s+(static\s+)?[A-Za-z0-9_<>\[\]]+\s+([A-Za-z_]\w*)\s*\(([^)]*)\)", re.MULTILINE)
JAVA_CLASS = re.compile(r"\b(class|interface|enum)\s+([A-Za-z_]\w*)", re.MULTILINE)
def scan_java_like(path: Path, root: Path, language: str) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, language if language!="kotlin" else "kotlin")
    funcs = [FunctionInfo(name=m.group(3), signature=f"({m.group(4)})") for m in JAVA_METHOD.finditer(src)]
    classes = [ClassInfo(name=m.group(2)) for m in JAVA_CLASS.finditer(src)]
    has_entry = (" public static void main(" in src) if language=="java" else False
    return FileDoc(rel(root, path), language, None, funcs, classes, envs, total, has_entry)

# C / C++
C_FUNC = re.compile(r"^\s*(?:[A-Za-z_][\w\*\s<>:]*\s+)+([A-Za-z_]\w*)\s*\(([^;{)]*)\)\s*\{", re.MULTILINE)
def scan_c_cpp(path: Path, root: Path, language: str) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "c" if language=="c" else "cpp")
    funcs = [FunctionInfo(name=m.group(1), signature=f"({m.group(2)})") for m in C_FUNC.finditer(src)]
    classes: List[ClassInfo] = []
    has_entry = re.search(r"\bint\s+main\s*\(", src) is not None
    return FileDoc(rel(root, path), language, None, funcs, classes, envs, total, has_entry)

# Ruby
RB_DEF = re.compile(r"^\s*def\s+([A-Za-z_]\w*)\s*(?:\(([^)]*)\))?", re.MULTILINE)
RB_CLASS = re.compile(r"^\s*class\s+([A-Za-z_]\w*)", re.MULTILINE)
def scan_ruby(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "ruby")
    funcs = [FunctionInfo(name=m.group(1), signature=f"({m.group(2) or ''})") for m in RB_DEF.finditer(src)]
    classes = [ClassInfo(name=m.group(1)) for m in RB_CLASS.finditer(src)]
    has_entry = False
    return FileDoc(rel(root, path), "ruby", None, funcs, classes, envs, total, has_entry)

# Lua
LUA_FUNC = re.compile(r"^\s*function\s+([A-Za-z_][\w\.]*)\s*\(([^)]*)\)", re.MULTILINE)
def scan_lua(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "lua")
    funcs = [FunctionInfo(name=m.group(1), signature=f"({m.group(2)})") for m in LUA_FUNC.finditer(src)]
    return FileDoc(rel(root, path), "lua", None, funcs, [], envs, total, False)

# Swift
SWIFT_FUNC = re.compile(r"^\s*func\s+([A-Za-z_]\w*)\s*\(([^)]*)\)", re.MULTILINE)
SWIFT_CLASS = re.compile(r"\b(class|struct|enum)\s+([A-Za-z_]\w*)", re.MULTILINE)
def scan_swift(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    funcs = [FunctionInfo(name=m.group(1), signature=f"({m.group(2)})") for m in SWIFT_FUNC.finditer(src)]
    classes = [ClassInfo(name=m.group(2)) for m in SWIFT_CLASS.finditer(src)]
    return FileDoc(rel(root, path), "swift", None, funcs, classes, [], total, "func main(" in src)

# Shell
SH_FUNC = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s*\{", re.MULTILINE)
def scan_shell(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "shell")
    funcs = [FunctionInfo(name=m.group(1)) for m in SH_FUNC.finditer(src)]
    has_entry = src.startswith("#!")  # shebang
    return FileDoc(rel(root, path), "shell", None, funcs, [], envs, total, has_entry)

# Makefile
MAKE_TARGET = re.compile(r"^([A-Za-z0-9_\-\.]+)\s*:(?![=])", re.MULTILINE)
def scan_makefile(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    targets = sorted(set(m.group(1) for m in MAKE_TARGET.finditer(src)))
    summary = "<b>Targets:</b> " + (", ".join(html_escape(t) for t in targets) if targets else "<i>None</i>")
    return FileDoc(rel(root, path), "makefile", None, [], [], [], total, False, config_summary=summary)

# Dockerfile
DOCKER_FROM = re.compile(r"^\s*FROM\s+(.+)$", re.MULTILINE)
DOCKER_ARG = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?$", re.MULTILINE)
DOCKER_ENV = re.compile(r"^\s*ENV\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", re.MULTILINE)
DOCKER_EXPOSE = re.compile(r"^\s*EXPOSE\s+(.+)$", re.MULTILINE)
DOCKER_ENTRYPOINT = re.compile(r"^\s*ENTRYPOINT\s+(.+)$", re.MULTILINE)
DOCKER_CMD = re.compile(r"^\s*CMD\s+(.+)$", re.MULTILINE)
def scan_dockerfile(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    base = ", ".join(m.group(1).strip() for m in DOCKER_FROM.finditer(src))
    args = [m.group(1) for m in DOCKER_ARG.finditer(src)]
    envs = [m.group(1) for m in DOCKER_ENV.finditer(src)]
    expos = ", ".join(m.group(1).strip() for m in DOCKER_EXPOSE.finditer(src))
    entry = DOCKER_ENTRYPOINT.search(src)
    cmd = DOCKER_CMD.search(src)
    parts = []
    if base: parts.append(f"<b>FROM:</b> {html_escape(base)}")
    if args: parts.append(f"<b>ARG:</b> {', '.join(html_escape(a) for a in args)}")
    if envs: parts.append(f"<b>ENV:</b> {', '.join(html_escape(e) for e in envs)}")
    if expos: parts.append(f"<b>EXPOSE:</b> {html_escape(expos)}")
    if entry: parts.append(f"<b>ENTRYPOINT:</b> {html_escape(entry.group(1).strip())}")
    if cmd: parts.append(f"<b>CMD:</b> {html_escape(cmd.group(1).strip())}")
    summary = "<br>".join(parts) if parts else "<i>No Docker directives parsed.</i>"
    return FileDoc(rel(root, path), "dockerfile", None, [], [], envs, total, False, config_summary=summary)

# SQL
SQL_TOP = re.compile(r"^\s*(CREATE\s+(TABLE|VIEW|FUNCTION|PROCEDURE)\s+([^\s(]+))", re.IGNORECASE | re.MULTILINE)
def scan_sql(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    defs = [m.group(1) for m in SQL_TOP.finditer(src)]
    summary = "<b>Definitions:</b> " + (", ".join(html_escape(d) for d in defs) if defs else "<i>None</i>")
    return FileDoc(rel(root, path), "sql", None, [], [], [], total, False, config_summary=summary)

# GraphQL
GQL_TYPE = re.compile(r"^(type|interface|enum|union|input|scalar)\s+([A-Za-z_]\w*)", re.MULTILINE)
def scan_graphql(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    defs = [f"{m.group(1)} {m.group(2)}" for m in GQL_TYPE.finditer(src)]
    summary = "<b>Schema:</b> " + (", ".join(html_escape(d) for d in defs) if defs else "<i>None</i>")
    return FileDoc(rel(root, path), "graphql", None, [], [], [], total, False, config_summary=summary)

# Proto
PROTO_MSG = re.compile(r"^\s*message\s+([A-Za-z_]\w*)", re.MULTILINE)
PROTO_SVC = re.compile(r"^\s*service\s+([A-Za-z_]\w*)", re.MULTILINE)
def scan_proto(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    msgs = [m.group(1) for m in PROTO_MSG.finditer(src)]
    svcs = [m.group(1) for m in PROTO_SVC.finditer(src)]
    parts = []
    if msgs: parts.append(f"<b>Messages:</b> {', '.join(html_escape(x) for x in msgs)}")
    if svcs: parts.append(f"<b>Services:</b> {', '.join(html_escape(x) for x in svcs)}")
    summary = "<br>".join(parts) if parts else "<i>No .proto items detected.</i>"
    return FileDoc(rel(root, path), "proto", None, [], [], [], total, False, config_summary=summary)

# YAML (Kubernetes/Helm-friendly summary, regex-only)
def scan_yaml(path: Path, root: Path) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    envs = find_env_vars(src, "yaml")
    # Detect common K8s fields & container images
    kinds = re.findall(r"^\s*kind:\s*([A-Za-z0-9]+)", src, re.MULTILINE)
    names = re.findall(r"^\s*metadata:\s*\n(?:[^\n]*\n)*?\s*name:\s*([A-Za-z0-9\-\._]+)", src, re.MULTILINE)
    images = re.findall(r"^\s*image:\s*([^\s#]+)", src, re.MULTILINE)
    ports = re.findall(r"^\s*port:\s*([0-9]+)", src, re.MULTILINE)
    env_names = re.findall(r"^\s*-\s*name:\s*([A-Za-z_][A-Za-z0-9_]*)", src, re.MULTILINE)
    parts = []
    if kinds: parts.append(f"<b>Kind(s):</b> {', '.join(html_escape(k) for k in sorted(set(kinds)))}")
    if names: parts.append(f"<b>Name(s):</b> {', '.join(html_escape(n) for n in sorted(set(names)))}")
    if images: parts.append(f"<b>Image(s):</b> {', '.join(html_escape(i) for i in sorted(set(images)))}")
    if ports: parts.append(f"<b>Port(s):</b> {', '.join(sorted(set(ports)))}")
    if env_names: parts.append(f"<b>Env names:</b> {', '.join(html_escape(e) for e in sorted(set(env_names)))}")
    summary = "<br>".join(parts) if parts else "<i>YAML parsed (no common Kubernetes fields found).</i>"
    return FileDoc(rel(root, path), "yaml", None, [], [], sorted(set(envs + env_names)), total, False, config_summary=summary)

# JSON / TOML / INI / XML / HTML / CSS / markdown
def scan_text_config(path: Path, root: Path, language: str) -> FileDoc:
    src = safe_read(path) or ""
    total = count_loc(src)
    summary = None
    if language == "json":
        try:
            obj = json.loads(src)
            if isinstance(obj, dict):
                top = ", ".join(sorted(obj.keys())[:20])
                summary = f"<b>Top-level keys:</b> {html_escape(top)}"
        except Exception:
            summary = "<i>Invalid JSON.</i>"
    elif language == "toml":
        if tomllib:
            try:
                data = tomllib.loads(src)
                keys = ", ".join(sorted(data.keys())[:20])
                summary = f"<b>Top-level tables:</b> {html_escape(keys)}"
            except Exception:
                summary = "<i>Could not parse TOML.</i>"
        else:
            summary = "<i>TOML parser not available (Python 3.11+).</i>"
    elif language == "ini":
        secs = re.findall(r"^\s*\[([^\]]+)\]", src, re.MULTILINE)
        summary = f"<b>Sections:</b> {', '.join(html_escape(s) for s in secs)}" if secs else "<i>No sections found.</i>"
    elif language == "xml":
        # quick Maven POM hints
        gid = re.search(r"<groupId>([^<]+)</groupId>", src)
        aid = re.search(r"<artifactId>([^<]+)</artifactId>", src)
        ver = re.search(r"<version>([^<]+)</version>", src)
        parts = []
        if gid and aid: parts.append(f"<b>Artifact:</b> {html_escape(gid.group(1))}:{html_escape(aid.group(1))}")
        if ver: parts.append(f"<b>Version:</b> {html_escape(ver.group(1))}")
        summary = "<br>".join(parts) if parts else "<i>XML file.</i>"
    elif language == "html":
        title = re.search(r"<title>(.*?)</title>", src, re.IGNORECASE | re.DOTALL)
        summary = f"<b>Title:</b> {html_escape(title.group(1).strip())}" if title else "<i>HTML file.</i>"
    elif language == "css":
        sels = re.findall(r"^[^@{}\n][^{\n]+{", src, re.MULTILINE)
        summary = f"<b>Selectors:</b> {len(sels)}" if sels else "<i>CSS file.</i>"
    elif language == "markdown":
        h1 = re.findall(r"^#\s+(.+)$", src, re.MULTILINE)
        summary = f"<b>Headings:</b> {', '.join(html_escape(x) for x in h1[:10])}" if h1 else "<i>Markdown file.</i>"
    elif language == "gomod":
        mod = re.search(r"^\s*module\s+([^\s]+)", src, re.MULTILINE)
        go = re.search(r"^\s*go\s+([^\s]+)", src, re.MULTILINE)
        parts = []
        if mod: parts.append(f"<b>Module:</b> {html_escape(mod.group(1))}")
        if go: parts.append(f"<b>Go:</b> {html_escape(go.group(1))}")
        summary = "<br>".join(parts) if parts else "<i>go.mod file.</i>"
    return FileDoc(rel(root, path), language, None, [], [], [], total, False, config_summary=summary or "")

# ---------------------------
# Orchestrator: scan repo
# ---------------------------

def detect_language(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in LANG_BY_EXT:
        return LANG_BY_EXT[ext]
    name = path.name.lower()
    if name in FILE_NAME_LANG:
        return FILE_NAME_LANG[name]
    if name == "dockerfile" or name.startswith("dockerfile"):
        return "dockerfile"
    if name == "makefile":
        return "makefile"
    # shell by shebang heuristic
    txt = safe_read(path) or ""
    if txt.startswith("#!") and ("bash" in txt or "sh" in txt):
        return "shell"
    return "other"

def scan_repo(root: Path) -> Tuple[List[FileDoc], int, Dict[str, int], int]:
    docs: List[FileDoc] = []
    file_count = 0
    total_loc = 0
    lang_counts: Dict[str, int] = {}

    for p in root.rglob("*"):
        if p.is_dir():
            if should_skip(p):
                continue
            else:
                continue
        if should_skip(p):
            continue

        file_count += 1
        lang = detect_language(p)

        if lang == "python":
            fd = scan_python(p, root)
        elif lang in ("javascript", "typescript"):
            fd = scan_js_like(p, root, lang)
        elif lang == "go":
            fd = scan_go(p, root)
        elif lang == "php":
            fd = scan_php(p, root)
        elif lang == "rust":
            fd = scan_rust(p, root)
        elif lang in ("java", "kotlin", "csharp"):
            fd = scan_java_like(p, root, lang)
        elif lang in ("c", "cpp"):
            fd = scan_c_cpp(p, root, lang)
        elif lang == "ruby":
            fd = scan_ruby(p, root)
        elif lang == "lua":
            fd = scan_lua(p, root)
        elif lang == "swift":
            fd = scan_swift(p, root)
        elif lang == "shell":
            fd = scan_shell(p, root)
        elif lang == "makefile":
            fd = scan_makefile(p, root)
        elif lang == "dockerfile":
            fd = scan_dockerfile(p, root)
        elif lang == "sql":
            fd = scan_sql(p, root)
        elif lang == "graphql":
            fd = scan_graphql(p, root)
        elif lang == "proto":
            fd = scan_proto(p, root)
        elif lang == "yaml":
            fd = scan_yaml(p, root)
        elif lang in ("json", "toml", "ini", "xml", "html", "css", "markdown", "gomod"):
            fd = scan_text_config(p, root, lang)
        else:
            text = safe_read(p) or ""
            fd = FileDoc(rel(root, p), "other", None, [], [], [], count_loc(text), False, None)

        docs.append(fd)
        total_loc += fd.total_lines
        lang_counts[lang] = lang_counts.get(lang, 0) + 1

    return docs, file_count, lang_counts, total_loc

# ---------------------------
# Metadata readers
# ---------------------------

def load_pyproject(root: Path) -> Optional[Dict]:
    p = root / "pyproject.toml"
    if not p.exists():
        return None
    text = safe_read(p)
    if text is None:
        return None
    if tomllib is None:
        return {"_note": "TOML parsing unavailable (Python 3.11+ required). Raw content below.", "raw": text}
    try:
        return tomllib.loads(text)
    except Exception:
        return {"_note": "Failed to parse pyproject.toml", "raw": text}

def load_json(path: Path) -> Optional[Dict]:
    if not path.exists():
        return None
    text = safe_read(path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except Exception:
        return {"_note": f"Failed to parse {path.name}", "raw": text}

# ---------------------------
# vLLM (OpenAI-compatible)
# ---------------------------

class VLLMClient:
    def __init__(self, base_url: str, api_key: Optional[str], model: str, timeout: float = 30.0, retries: int = 1):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or ""
        self.model = model
        self.timeout = timeout
        self.retries = retries
    def chat(self, messages: List[Dict]) -> Optional[str]:
        url = f"{self.base_url}/v1/chat/completions"
        payload = {"model": self.model, "messages": messages, "temperature": 0.2}
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        for attempt in range(self.retries + 1):
            try:
                req = urllib.request.Request(url, data=data, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    return body["choices"][0]["message"]["content"].strip()
            except Exception as e:
                if attempt >= self.retries:
                    sys.stderr.write(f"[vLLM] Error: {e}\n")
                    return None
                time.sleep(0.5 * (attempt + 1))
        return None

def build_prompt(report: RepoReport) -> str:
    all_envs = sorted({e for f in report.files for e in f.env_vars})
    lang_summary = ", ".join(f"{k}:{v}" for k, v in sorted(report.lang_file_counts.items()))
    sample_files = [f.path for f in report.files][:40]
    readme_hint = short(report.readme_md, 1400)
    approx_funcs = sum(len(f.functions) for f in report.files)
    approx_classes = sum(len(f.classes) for f in report.files)
    return textwrap.dedent(f"""
    You are helping to write a concise, practical 2–4 paragraph overview of a multi-language codebase.

    Repository: {Path(report.root).resolve().name}
    Languages and file counts: {lang_summary}
    Files scanned: {len(report.files)}; ~{report.total_loc} lines
    Approx. functions: {approx_funcs}; classes/receivers: {approx_classes}
    Environment variables found: {all_envs if all_envs else "None"}

    Sample files:
    {sample_files}

    README (excerpt, if any):
    ---
    {readme_hint}
    ---

    Please summarize: purpose, key components by language, how to build/run (if inferable), notable entry points, and important env vars.
    Keep it concrete; avoid fluff.
    """).strip()

# ---------------------------
# HTML rendering
# ---------------------------

CODE_LANGS = {"python","javascript","typescript","go","php","rust","java","kotlin","csharp","c","cpp","ruby","lua","swift","shell"}
CONFIG_LANGS = {"yaml","json","toml","ini","xml","html","css","dockerfile","makefile","sql","graphql","proto","markdown","gomod"}

def render_html(report: RepoReport) -> str:
    def li(text): return f"<li>{text}</li>"
    def code_tag(text): return f"<code>{html_escape(text)}</code>"

    # group by language
    groups: Dict[str, List[FileDoc]] = {}
    for f in report.files:
        groups.setdefault(f.language, []).append(f)

    # env and entrypoint
    env_bag = sorted({e for f in report.files for e in f.env_vars})
    entry_files = [f for f in report.files if f.has_entrypoint]

    lang_sections = []
    for lang, files in sorted(groups.items(), key=lambda x: x[0]):
        cards = []
        for m in sorted(files, key=lambda x: x.path.lower()):
            info_parts = []
            info_parts.append(f"<h4>{html_escape(m.path)} <small class='muted'>({m.total_lines} LOC)</small></h4>")
            if m.config_summary:
                info_parts.append(f"<p>{m.config_summary}</p>")
            if m.env_vars:
                info_parts.append("<p><b>Environment variables:</b> " + ", ".join(code_tag(v) for v in sorted(set(m.env_vars))) + "</p>")
            if m.has_entrypoint:
                info_parts.append("<p><span class='badge'>Entrypoint</span></p>")
            # Only show code sections for code languages
            if lang in CODE_LANGS:
                funcs_html = "<p><i>No functions detected.</i></p>" if not m.functions else "<ul>" + "".join(
                    li(f"<b>{html_escape(fn.name)}{html_escape(fn.signature)}</b>" + (f"<br><small>{html_escape(short(fn.doc, 300))}</small>" if fn.doc else ""))
                    for fn in m.functions
                ) + "</ul>"
                classes_html = "<p><i>No classes/method groups detected.</i></p>" if not m.classes else "<ul>" + "".join(
                    f"<li><details><summary><b>{html_escape(c.name)}</b></summary>" +
                    ("<ul>" + "".join(li(f"<b>{html_escape(fn.name)}{html_escape(fn.signature)}</b>") for fn in c.methods) + "</ul>" if c.methods else "<p><i>No methods.</i></p>") +
                    "</details></li>"
                    for c in m.classes
                ) + "</ul>"
                info_parts.append(f"<details open><summary><b>Functions</b></summary>{funcs_html}</details>")
                info_parts.append(f"<details><summary><b>Classes / Method groups</b></summary>{classes_html}</details>")
            cards.append("<section class='file-card'>" + "".join(info_parts) + "</section>")
        lang_sections.append(f"<section class='card'><h2>{lang.capitalize()} <small class='muted'>({len(files)} files)</small></h2>{''.join(cards) if cards else '<p><i>No files.</i></p>'}</section>")

    # metadata blocks
    readme_html = f"<pre>{html_escape(report.readme_md)}</pre>" if report.readme_md else "<p><i>No README.md found.</i></p>"
    reqs_html = f"<pre>{html_escape(report.requirements)}</pre>" if report.requirements else "<p><i>No requirements.txt found.</i></p>"
    if report.pyproject:
        try: pyproj_pretty = json.dumps(report.pyproject, indent=2, ensure_ascii=False)
        except Exception: pyproj_pretty = str(report.pyproject)
        pyproj_html = f"<pre>{html_escape(pyproj_pretty)}</pre>"
    else:
        pyproj_html = "<p><i>No pyproject.toml found or TOML parsing unavailable.</i></p>"
    if report.package_json:
        try: pkg_pretty = json.dumps(report.package_json, indent=2, ensure_ascii=False)
        except Exception: pkg_pretty = str(report.package_json)
        package_html = f"<pre>{html_escape(pkg_pretty)}</pre>"
    else:
        package_html = "<p><i>No package.json found.</i></p>"
    go_mod_html = f"<pre>{html_escape(report.go_mod)}</pre>" if report.go_mod else "<p><i>No go.mod found.</i></p>"
    if report.composer_json:
        try: comp_pretty = json.dumps(report.composer_json, indent=2, ensure_ascii=False)
        except Exception: comp_pretty = str(report.composer_json)
        composer_html = f"<pre>{html_escape(comp_pretty)}</pre>"
    else:
        composer_html = "<p><i>No composer.json found.</i></p>"

    summary_block = f"<section class='card'><h2>Project Summary</h2><div class='prose'>{report.generated_summary}</div></section>" if report.generated_summary else ""

    lang_counts_html = "".join(f"<li>{html_escape(lang)}: <b>{count}</b></li>" for lang, count in sorted(report.lang_file_counts.items()))
    stats = f"""
        <section class="card">
            <h2>Repository Stats</h2>
            <ul>
                <li>Total files: <b>{report.file_count}</b></li>
                <li>Total LOC (scanned): <b>{report.total_loc}</b></li>
            </ul>
            <h3>By Language</h3>
            <ul>{lang_counts_html or '<li><i>None</i></li>'}</ul>
        </section>
    """

    entrypoints_block = f"""
        <section class="card">
            <h2>Entrypoints</h2>
            {"<p><i>None detected.</i></p>" if not entry_files else "<ul>" + "".join(li(html_escape(f.path)) for f in entry_files) + "</ul>"}
        </section>
    """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{html_escape(report.title)}</title>
<style>
:root {{
  --bg:#0b1220; --fg:#e7eef7; --muted:#a6b3c2; --card:#121b2c; --accent:#7cc4ff; --code:#0f233e;
}}
*{{box-sizing:border-box}} body{{margin:0;font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Cantarell,Noto Sans,Arial;background:linear-gradient(180deg,#0b1220 0%,#0f1a33 100%);color:var(--fg);line-height:1.55}}
header{{padding:32px 20px;border-bottom:1px solid rgba(255,255,255,.06);background:radial-gradient(1000px 300px at 20% -50%,rgba(124,196,255,.15),transparent)}}
h1{{margin:0 0 8px;font-size:28px;letter-spacing:.3px}} .muted{{color:var(--muted)}}
main{{max-width:1100px;margin:0 auto;padding:24px;display:grid;gap:16px;grid-template-columns:repeat(12,1fr)}}
section.card{{grid-column:span 12;background:var(--card);border:1px solid rgba(255,255,255,.06);border-radius:16px;padding:18px 18px 10px;box-shadow:0 10px 30px rgba(0,0,0,.25)}}
.file-card{{border:1px dashed rgba(255,255,255,.08);padding:12px;border-radius:12px;margin:10px 0;background:rgba(255,255,255,.02)}}
h2{{margin:6px 0 12px;font-size:20px}} h3{{margin:4px 0 10px;font-size:18px}} h4{{margin:4px 0 8px;font-size:16px}}
code{{background:var(--code);padding:1px 6px;border-radius:6px}} pre{{background:var(--code);padding:12px;border-radius:12px;overflow:auto;border:1px solid rgba(255,255,255,.06)}}
details summary{{cursor:pointer}} ul{{margin:6px 0 8px 18px}} .badge{{display:inline-block;padding:2px 8px;border-radius:999px;background:rgba(124,196,255,.15);color:var(--accent);border:1px solid rgba(124,196,255,.25);font-size:12px}}
.grid-2{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
@media (max-width:920px){{main{{grid-template-columns:repeat(6,1fr)}} .grid-2{{grid-template-columns:1fr}}}}
footer{{color:var(--muted);text-align:center;padding:20px 0 40px}}
</style>
</head>
<body>
<header>
  <h1>{html_escape(report.title)}</h1>
  <div class="muted">Repo — {html_escape(Path(report.root).resolve().name)}</div>
</header>
<main>
  {summary_block}
  <section class="card grid-2">
    <div>{stats}</div>
    <div>
      <section class="card">
        <h2>Environment Variables</h2>
        {"<p><i>None detected.</i></p>" if not env_bag else "<ul>" + "".join(f"<li>{code_tag(v)}</li>" for v in env_bag) + "</ul>"}
      </section>
      {entrypoints_block}
    </div>
  </section>
  <section class="card">
    <h2>README</h2>
    {readme_html}
  </section>
  <section class="card">
    <h2>Python (pyproject.toml / requirements.txt)</h2>
    {pyproj_html}
    <h3>requirements.txt</h3>
    {reqs_html}
  </section>
  <section class="card">
    <h2>Node.js (package.json)</h2>
    {package_html}
  </section>
  <section class="card">
    <h2>Go (go.mod)</h2>
    {go_mod_html}
  </section>
  <section class="card">
    <h2>PHP (composer.json)</h2>
    {composer_html}
  </section>
  {''.join(lang_sections)}
</main>
<footer>Built with ♥ & AI — {html_escape(Path(report.root).resolve().name)}</footer>
</body>
</html>
"""

# ---------------------------
# Assemble & write
# ---------------------------

def assemble_report(root: Path, title: str, do_llm: bool, args) -> RepoReport:
    files, file_count, lang_counts, total_loc = scan_repo(root)
    readme_md = safe_read(root / "README.md")
    requirements = safe_read(root / "requirements.txt")
    pyproject = load_pyproject(root)
    package_json = load_json(root / "package.json")
    composer_json = load_json(root / "composer.json")
    go_mod = safe_read(root / "go.mod")

    report = RepoReport(
        title=title,
        root=str(root),
        files=files,
        readme_md=readme_md,
        requirements=requirements,
        pyproject=pyproject,
        package_json=package_json,
        go_mod=go_mod,
        composer_json=composer_json,
        file_count=file_count,
        lang_file_counts=lang_counts,
        total_loc=total_loc,
    )

    if do_llm and args.endpoint and args.model:
        client = VLLMClient(args.endpoint, args.api_key or os.getenv("VLLM_API_KEY", ""), args.model, args.timeout, args.retries)
        system_msg = {"role": "system", "content": "You are a precise technical writer for software docs."}
        user_msg = {"role": "user", "content": build_prompt(report)}
        report.generated_summary = client.chat([system_msg, user_msg])

    return report

def write_html(report: RepoReport, out_dir: Path, filename: str = "index.html") -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    html_text = render_html(report)
    out_path = out_dir / filename
    out_path.write_text(html_text, encoding="utf-8")
    return out_path

def adoc_escape(s: str) -> str:
    return (s or "").replace("|", r"\|")

def render_adoc(report: RepoReport) -> str:
    # Minimal, readable AsciiDoc summary. Expand as you like.
    lines = []
    lines.append(f"= {Path(report.root).resolve().name} — Project Documentation")
    lines.append(":toc:")
    lines.append(":toclevels: 3")
    lines.append("")
    if report.generated_summary:
        lines.append("== Project Summary")
        lines.append("")
        lines.append(report.generated_summary)
        lines.append("")
    lines.append("== Repository Stats")
    lines.append("")
    lines.append(f"* Total files:* {report.file_count}")
    lines.append(f"* Total LOC (scanned):* {report.total_loc}")
    if report.lang_file_counts:
        lines.append("")
        lines.append("[cols=\"1,1\",options=\"header\"]")
        lines.append("|===")
        lines.append("|Language|Files")
        for lang, cnt in sorted(report.lang_file_counts.items()):
            lines.append(f"|{adoc_escape(lang)}|{cnt}")
        lines.append("|===")
        lines.append("")
    # Env vars
    envs = sorted({e for f in report.files for e in f.env_vars})
    lines.append("== Environment Variables")
    lines.append("")
    if envs:
        for e in envs:
            lines.append(f"* `{e}`")
    else:
        lines.append("_None detected._")
    lines.append("")
    # Entrypoints
    entry = [f.path for f in report.files if f.has_entrypoint]
    lines.append("== Entrypoints")
    lines.append("")
    lines.append("_None detected._" if not entry else "\n".join(f"* `{p}`" for p in entry))
    lines.append("")
    # Files by language
    groups: Dict[str, List[FileDoc]] = {}
    for f in report.files:
        groups.setdefault(f.language, []).append(f)
    for lang, files in sorted(groups.items()):
        lines.append(f"== {lang.capitalize()} ({len(files)} files)")
        lines.append("")
        for f in sorted(files, key=lambda x: x.path.lower()):
            lines.append(f"=== `{f.path}`")
            lines.append(f"*Lines:* {f.total_lines}")
            if f.config_summary:
                # strip HTML tags from the summary for adoc; quick pass
                cs = re.sub(r"<[^>]+>", "", f.config_summary)
                lines.append("")
                lines.append(cs)
            if f.env_vars:
                lines.append("")
                lines.append("Environment variables:")
                for v in sorted(set(f.env_vars)):
                    lines.append(f"* `{v}`")
            if f.has_entrypoint:
                lines.append("")
                lines.append("_Entrypoint_")
            # code details only for code-y files
            if f.functions:
                lines.append("")
                lines.append("==== Functions")
                for fn in f.functions:
                    sig = (fn.signature or "()").replace("|", r"\|")
                    lines.append(f"* `{fn.name}{sig}`" + (f" — {fn.doc.strip()}" if fn.doc else ""))
            if f.classes:
                lines.append("")
                lines.append("==== Classes / Method groups")
                for c in f.classes:
                    lines.append(f"* *{c.name}*")
                    for m in c.methods:
                        msig = (m.signature or "()").replace("|", r"\|")
                        lines.append(f"** `{m.name}{msig}`")
            lines.append("")
    return "\n".join(lines).strip() + "\n"

def write_antora_component(report: RepoReport, dest_dir: Path, component_name: Optional[str], version: str) -> Path:
    comp_name = component_name or Path(report.root).resolve().name
    # Antora component structure
    root = dest_dir / comp_name
    pages = root / "modules" / "ROOT" / "pages"
    nav = root / "modules" / "ROOT" / "nav.adoc"
    root.mkdir(parents=True, exist_ok=True)
    pages.mkdir(parents=True, exist_ok=True)
    # antora.yml
    (root / "antora.yml").write_text(
        f"name: {comp_name}\n"
        f"title: {comp_name}\n"
        f"version: {version}\n"
        f"start_page: ROOT:index.adoc\n"
        f"nav:\n"
        f"  - modules/ROOT/nav.adoc\n",
        encoding="utf-8"
    )
    # nav.adoc
    nav.write_text(
        "* xref:index.adoc[Overview]\n",
        encoding="utf-8"
    )
    # index.adoc
    index_adoc = render_adoc(report)
    (pages / "index.adoc").write_text(index_adoc, encoding="utf-8")
    return root


# ---------------------------
# CLI
# ---------------------------

def main():
    parser = argparse.ArgumentParser(description="Scan a multi-language repository and generate HTML documentation (MVP).")
    parser.add_argument("--repo", type=str, default=".", help="Path to repository root (default: .)")
    parser.add_argument("--out", type=str, default="docs", help="Output directory (default: docs)")
    parser.add_argument("--title", type=str, default=None, help="HTML title")
    # vLLM/OpenAI-compatible
    parser.add_argument("--endpoint", type=str, default=None, help="Base URL of vLLM server, e.g. http://localhost:8000")
    parser.add_argument("--model", type=str, default=None, help="Model name served by vLLM")
    parser.add_argument("--api-key", type=str, default=None, help="Optional Bearer token (or set VLLM_API_KEY)")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--retries", type=int, default=1)
    parser.add_argument("--no-llm", action="store_true", help="Disable LLM-generated summary")

    parser.add_argument("--antora", action="store_true", help="Emit an Antora component instead of HTML.")
    parser.add_argument("--component-name", type=str, default=None, help="Antora component name (default: repo folder name).")
    parser.add_argument("--component-version", type=str, default="dev", help="Antora component version (default: dev).")
    parser.add_argument("--antora-out", type=str, default="docs-antora", help="Output dir for Antora component (default: docs-antora).")
    args = parser.parse_args()
    root = Path(args.repo).resolve()
    if not root.exists():
        print(f"Repository path does not exist: {root}", file=sys.stderr)
        sys.exit(1)

    title = args.title or f"Project Documentation — {root.name}"
    report = assemble_report(root, title, do_llm=(not args.no_llm), args=args)

    if args.antora:
        comp_path = write_antora_component(
            report,
            Path(args.antora_out),
            args.component_name,
            args.component_version,
        )
        print(f"Antora component written to: {comp_path}")
    else:
        out_path = write_html(report, Path(args.out))
        print(f"HTML written to: {out_path}")

if __name__ == "__main__":
    main()
