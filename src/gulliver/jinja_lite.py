"""A small, sandboxed renderer for the Jinja that dbt models use, so Gulliver can read a dbt project without dbt.

It is a safe subset, written here on purpose (Gulliver has no Jinja2 dependency and never evaluates Python from
a model file):

  expressions   literals, lists, dicts, names, `a.b`, `a[b]`, calls, `~ + - * / %`, comparisons, `in`,
                `and or not`, `x if c else y`, `is defined / none / ...`, and a fixed list of filters
  statements    `{% set %}` (inline and block), `{% if %}` / `{% elif %}` / `{% else %}`, `{% for %}` (with `loop`),
                `{% macro %}` definitions and calls, `{% raw %}`, comments
  dbt names     `ref()`, `source()`, `var()`, `config()`, `this`, `is_incremental()`, `target`, `env_var()`

Everything else (`{% call %}`, `{% do %}`, `adapter.*`, `run_query`, a loop over something Gulliver cannot
know) raises `Unsupported`; the callers then fall back to the older shim that strips the Jinja. A name or a call
Gulliver does not know renders as NULL inside `{{ }}`, exactly like that shim.

Nothing here reads the environment, the file system or the network: `env_var()` only returns its default, method
calls go through a fixed table per value type, and loops, recursion and output size are capped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

MAX_STEPS = 200_000        # nodes evaluated in one render
MAX_OUTPUT = 2_000_000     # characters produced by one render
MAX_DEPTH = 20             # nested macro calls
MAX_RANGE = 10_000         # range() length
MAX_SOURCE = 2_000_000     # characters of one template


class Unsupported(Exception):
    """The template uses something this renderer does not render safely."""


class _Unknown:
    """A value Gulliver cannot know (an unknown macro, an undefined name). Falsy; renders as NULL in `{{ }}`."""

    def __bool__(self) -> bool:
        return False

    def __str__(self) -> str:
        return "NULL"

    def __repr__(self) -> str:
        return "<unknown>"


UNKNOWN = _Unknown()


class _Namespace(dict):
    """`namespace(x=1)`: attributes that `{% set ns.x = ... %}` may change."""


class _Return(Exception):
    def __init__(self, value: Any):
        super().__init__("return")
        self.value = value


_ENDRAW = re.compile(r"\{%-?[ \t]*endraw[ \t]*-?%\}")


# -- tokens ----------------------------------------------------------------------------------------------
@dataclass
class Tag:
    kind: str            # text | expr | stmt | comment
    body: str
    start: int           # span in the source, whitespace control included
    end: int


def tokenize(source: str) -> list[Tag]:
    """Split into text and tags. Linear: one pass, string literals inside a tag are skipped by hand."""
    if len(source) > MAX_SOURCE:
        raise Unsupported("template too large")
    tags: list[Tag] = []
    pos = 0
    n = len(source)
    text_start = 0
    strip_next = False
    while True:
        i = source.find("{", pos)
        if i < 0 or i + 1 >= n:
            break
        opener = source[i:i + 2]
        if opener not in ("{{", "{%", "{#"):
            pos = i + 1
            continue
        closer = {"{{": "}}", "{%": "%}", "{#": "#}"}[opener]
        j = i + 2
        if opener == "{#":
            end = source.find(closer, j)
            if end < 0:
                raise Unsupported("unclosed comment")
        else:
            end = -1
            quote = ""
            while j < n:
                ch = source[j]
                if quote:
                    if ch == "\\":
                        j += 1
                    elif ch == quote:
                        quote = ""
                elif ch in "'\"":
                    quote = ch
                elif source.startswith(closer, j):
                    end = j
                    break
                j += 1
            if end < 0:
                raise Unsupported("unclosed tag")
        body = source[i + 2:end]
        lstrip = body.startswith("-")
        rstrip = body.endswith("-") and len(body) > 1
        body = body[1 if lstrip else 0: len(body) - (1 if rstrip else 0)]
        text_end = i
        if lstrip:
            while text_end > text_start and source[text_end - 1].isspace():
                text_end -= 1
        if strip_next:
            while text_start < text_end and source[text_start].isspace():
                text_start += 1
            if tags:
                tags[-1].end = text_start
        if text_end > text_start:
            tags.append(Tag("text", source[text_start:text_end], text_start, text_end))
        kind = {"{{": "expr", "{%": "stmt", "{#": "comment"}[opener]
        strip_next = rstrip
        text_start = pos = end + 2
        if kind == "stmt" and body.strip() == "raw":   # {% raw %} ... {% endraw %}: the inside is plain text
            close = _ENDRAW.search(source, pos)
            if close is None:
                raise Unsupported("unclosed raw block")
            tags.append(Tag("comment", "", text_end, pos))
            if close.start() > pos:
                tags.append(Tag("text", source[pos:close.start()], pos, close.start()))
            tags.append(Tag("comment", "", close.start(), close.end()))
            strip_next = False
            text_start = pos = close.end()
            continue
        tags.append(Tag(kind, body.strip(), text_end, end + 2))
    if strip_next:
        while text_start < n and source[text_start].isspace():
            text_start += 1
        if tags:
            tags[-1].end = text_start
    if text_start < n:
        tags.append(Tag("text", source[text_start:], text_start, n))
    return tags


# -- expressions -----------------------------------------------------------------------------------------
_LEX = re.compile(r"""
    (?P<ws>\s+)
  | (?P<num>\d+(?:\.\d+)?)
  | (?P<str>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")
  | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op>==|!=|<=|>=|\*\*|//|[-+*/%~<>=()\[\]{},.:|])
""", re.X | re.S)
_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", "'": "'", '"': '"'}


def _lex(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    while pos < len(text):
        m = _LEX.match(text, pos)
        if m is None:
            raise Unsupported(f"cannot read expression near {text[pos:pos + 12]!r}")
        pos = m.end()
        kind = m.lastgroup or ""
        if kind != "ws":
            out.append((kind, m.group(0)))
    out.append(("end", ""))
    return out


def _unquote(token: str) -> str:
    body = token[1:-1]
    if "\\" not in body:
        return body
    out: list[str] = []
    i = 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            out.append(_ESCAPES.get(body[i + 1], "\\" + body[i + 1]))
            i += 2
        else:
            out.append(body[i])
            i += 1
    return "".join(out)


class _Parser:
    """Recursive descent over the expression grammar. Produces tuples: (op, ...)."""

    def __init__(self, text: str):
        self.toks = _lex(text)
        self.i = 0

    def peek(self, *values: str) -> bool:
        return self.toks[self.i][1] in values and self.toks[self.i][0] in ("op", "name")

    def take(self, *values: str) -> bool:
        if self.peek(*values):
            self.i += 1
            return True
        return False

    def expect(self, value: str) -> None:
        if not self.take(value):
            raise Unsupported(f"expected {value!r} in expression")

    def name(self) -> str:
        kind, value = self.toks[self.i]
        if kind != "name":
            raise Unsupported("expected a name in expression")
        self.i += 1
        return value

    def done(self) -> bool:
        return self.toks[self.i][0] == "end"

    def expression(self) -> tuple:
        node = self.or_()
        if self.take("if"):
            cond = self.or_()
            other: tuple = ("const", UNKNOWN)
            if self.take("else"):
                other = self.expression()
            return ("cond", cond, node, other)
        return node

    def or_(self) -> tuple:
        node = self.and_()
        while self.take("or"):
            node = ("or", node, self.and_())
        return node

    def and_(self) -> tuple:
        node = self.not_()
        while self.take("and"):
            node = ("and", node, self.not_())
        return node

    def not_(self) -> tuple:
        if self.take("not"):
            return ("not", self.not_())
        return self.compare()

    def compare(self) -> tuple:
        node = self.concat()
        while True:
            if self.peek("==", "!=", "<", ">", "<=", ">="):
                op = self.toks[self.i][1]
                self.i += 1
                node = ("cmp", op, node, self.concat())
            elif self.take("in"):
                node = ("in", node, self.concat())
            elif self.peek("not") and self.toks[self.i + 1][1] == "in":
                self.i += 2
                node = ("not", ("in", node, self.concat()))
            elif self.take("is"):
                negate = self.take("not")
                test = self.name()
                node = ("test", test, node)
                if negate:
                    node = ("not", node)
            else:
                return node

    def concat(self) -> tuple:
        node = self.additive()
        while self.take("~"):
            node = ("bin", "~", node, self.additive())
        return node

    def additive(self) -> tuple:
        node = self.term()
        while self.peek("+", "-"):
            op = self.toks[self.i][1]
            self.i += 1
            node = ("bin", op, node, self.term())
        return node

    def term(self) -> tuple:
        node = self.unary()
        while self.peek("*", "/", "%", "//"):
            op = self.toks[self.i][1]
            self.i += 1
            node = ("bin", op, node, self.unary())
        return node

    def unary(self) -> tuple:
        if self.take("-"):
            return ("neg", self.unary())
        return self.postfix()

    def postfix(self) -> tuple:
        node = self.primary()
        while True:
            if self.take("."):
                node = ("attr", node, self.name())
            elif self.take("["):
                index = self.expression()
                self.expect("]")
                node = ("item", node, index)
            elif self.take("("):
                args, kwargs = self.arguments()
                node = ("call", node, args, kwargs)
            elif self.take("|"):
                name = self.name()
                args: list[tuple] = []
                kwargs: dict[str, tuple] = {}
                if self.take("("):
                    args, kwargs = self.arguments()
                node = ("filter", name, node, args, kwargs)
            else:
                return node

    def arguments(self) -> tuple[list[tuple], dict[str, tuple]]:
        args: list[tuple] = []
        kwargs: dict[str, tuple] = {}
        while not self.take(")"):
            kind, value = self.toks[self.i]
            if kind == "name" and self.toks[self.i + 1][1] == "=" and self.toks[self.i + 1][0] == "op":
                self.i += 2
                kwargs[value] = self.expression()
            else:
                args.append(self.expression())
            if not self.take(","):
                self.expect(")")
                break
        return args, kwargs

    def primary(self) -> tuple:
        kind, value = self.toks[self.i]
        self.i += 1
        if kind == "num":
            return ("const", float(value) if "." in value else int(value))
        if kind == "str":
            return ("const", _unquote(value))
        if kind == "name":
            if value in ("true", "True"):
                return ("const", True)
            if value in ("false", "False"):
                return ("const", False)
            if value in ("none", "None"):
                return ("const", None)
            return ("name", value)
        if value == "(":
            node = self.expression()
            if self.take(","):  # a tuple
                items = [node]
                while not self.take(")"):
                    items.append(self.expression())
                    if not self.take(","):
                        self.expect(")")
                        break
                return ("list", items)
            self.expect(")")
            return node
        if value == "[":
            items = []
            while not self.take("]"):
                items.append(self.expression())
                if not self.take(","):
                    self.expect("]")
                    break
            return ("list", items)
        if value == "{":
            pairs = []
            while not self.take("}"):
                key = self.expression()
                self.expect(":")
                pairs.append((key, self.expression()))
                if not self.take(","):
                    self.expect("}")
                    break
            return ("dict", pairs)
        raise Unsupported(f"unexpected {value!r} in expression")


def parse_expression(text: str) -> tuple:
    parser = _Parser(text)
    node = parser.expression()
    if not parser.done():
        raise Unsupported("could not read the whole expression")
    return node


# -- template tree ---------------------------------------------------------------------------------------
@dataclass
class Node:
    kind: str                       # text | out | if | for | set | setblock | macro | nop
    start: int
    end: int
    text: str = ""
    expr: tuple | None = None
    name: str = ""
    names: list[str] = field(default_factory=list)
    body: list[Node] = field(default_factory=list)
    orelse: list[Node] = field(default_factory=list)
    branches: list[tuple[tuple | None, list[Node], int, int]] = field(default_factory=list)
    params: list[tuple[str, tuple | None]] = field(default_factory=list)


_SUPPORTED_BLOCKS = ("if", "for", "set", "macro")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _head(body: str) -> tuple[str, str]:
    m = _WORD.match(body)
    if m is None:
        raise Unsupported("empty statement tag")
    return m.group(0), body[m.end():].strip()


def parse_template(source: str) -> list[Node]:
    tags = tokenize(source)
    pos = 0

    def block(until: tuple[str, ...]) -> tuple[list[Node], str, str, Tag | None]:
        """Nodes up to one of the `until` words. Returns (nodes, word, rest, closing tag)."""
        nonlocal pos
        nodes: list[Node] = []
        while pos < len(tags):
            tag = tags[pos]
            pos += 1
            if tag.kind == "text":
                nodes.append(Node("text", tag.start, tag.end, text=tag.body))
            elif tag.kind == "comment":
                nodes.append(Node("nop", tag.start, tag.end))
            elif tag.kind == "expr":
                nodes.append(Node("out", tag.start, tag.end, expr=parse_expression(tag.body)))
            else:
                word, rest = _head(tag.body)
                if word in until:
                    return nodes, word, rest, tag
                nodes.append(statement(tag, word, rest))
        if until:
            raise Unsupported(f"missing {' / '.join(until)}")
        return nodes, "", "", None

    def statement(tag: Tag, word: str, rest: str) -> Node:
        if word == "if":
            node = Node("if", tag.start, tag.end)
            cond: tuple | None = parse_expression(rest)
            body_start = tag.end
            while True:
                body, closer, closer_rest, closing = block(("elif", "else", "endif"))
                assert closing is not None
                node.branches.append((cond, body, body_start, closing.start))
                body_start = closing.end
                if closer == "endif":
                    node.end = closing.end
                    return node
                if cond is None:
                    raise Unsupported("elif / else after else")
                cond = parse_expression(closer_rest) if closer == "elif" else None
        if word == "for":
            m = re.match(r"([A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*)\s+in\s+(.+)$", rest, re.S)
            if m is None:
                raise Unsupported("unusual for loop")
            iterable = m.group(2)
            if re.search(r"\s(?:if|recursive)\s|\srecursive$", " " + iterable):
                raise Unsupported("for loop with a filter or recursion")
            node = Node("for", tag.start, tag.end, names=[n.strip() for n in m.group(1).split(",")],
                        expr=parse_expression(iterable))
            node.body, closer, _, closing = block(("else", "endfor"))
            if closer == "else":
                node.orelse, _, _, closing = block(("endfor",))
            assert closing is not None
            node.end = closing.end
            return node
        if word == "set":
            m = re.match(r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)\s*(=)?\s*(.*)$", rest, re.S)
            if m is None:
                raise Unsupported("unusual set")
            if m.group(2):
                return Node("set", tag.start, tag.end, name=m.group(1), expr=parse_expression(m.group(3)))
            if m.group(3).strip():
                raise Unsupported("unusual set")
            node = Node("setblock", tag.start, tag.end, name=m.group(1))
            node.body, _, _, closing = block(("endset",))
            assert closing is not None
            node.end = closing.end
            return node
        if word == "macro":
            m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)\s*$", rest, re.S)
            if m is None:
                raise Unsupported("unusual macro definition")
            node = Node("macro", tag.start, tag.end, name=m.group(1))
            params = _Parser(m.group(2) + ")")
            while not params.take(")"):
                pname = params.name()
                default = params.expression() if params.take("=") else None
                node.params.append((pname, default))
                if not params.take(","):
                    params.expect(")")
                    break
            node.body, _, _, closing = block(("endmacro",))
            assert closing is not None
            node.end = closing.end
            return node
        raise Unsupported(f"{{% {word} %}} is not rendered")

    return block(())[0]


# -- evaluation ------------------------------------------------------------------------------------------
@dataclass
class Macro:
    name: str
    params: list[tuple[str, tuple | None]]
    body: list[Node]


def _truthy(value: Any) -> bool:
    return bool(value)


def _text(value: Any) -> str:
    if value is None:
        return "None"
    if value is True:
        return "True"
    if value is False:
        return "False"
    return str(value)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


_STR_METHODS = {"upper": str.upper, "lower": str.lower, "strip": str.strip, "lstrip": str.lstrip,
                "rstrip": str.rstrip, "title": str.title, "replace": str.replace, "split": str.split,
                "startswith": str.startswith, "endswith": str.endswith}


def _method(target: Any, name: str, args: list[Any]) -> Any:
    """Method calls go through this fixed table; nothing is looked up on the Python object itself."""
    if isinstance(target, _Unknown):
        return UNKNOWN
    try:
        if isinstance(target, str):
            if name in _STR_METHODS and all(isinstance(a, (str, int)) for a in args) and len(args) <= 2:
                return _STR_METHODS[name](target, *args)
            return UNKNOWN
        if isinstance(target, dict):
            if name == "get" and 1 <= len(args) <= 2:
                return target.get(args[0], args[1] if len(args) == 2 else None)
            if name == "items" and not args:
                return [[k, v] for k, v in target.items()]
            if name == "keys" and not args:
                return list(target.keys())
            if name == "values" and not args:
                return list(target.values())
            if name == "update" and len(args) == 1 and isinstance(args[0], dict):
                target.update(args[0])
                return None
            return UNKNOWN
        if isinstance(target, list):
            if name == "append" and len(args) == 1:
                if len(target) >= MAX_RANGE:
                    raise Unsupported("list too long")
                target.append(args[0])
                return None
            if name == "extend" and len(args) == 1 and isinstance(args[0], list):
                if len(target) + len(args[0]) > MAX_RANGE:
                    raise Unsupported("list too long")
                target.extend(args[0])
                return None
            if name == "pop" and not args and target:
                return target.pop()
            return UNKNOWN
    except (TypeError, ValueError, KeyError):
        return UNKNOWN
    return UNKNOWN


def _filter(name: str, value: Any, args: list[Any], kwargs: dict[str, Any]) -> Any:
    if name in ("default", "d"):
        fallback = args[0] if args else kwargs.get("default_value", "")
        boolean = (args[1] if len(args) > 1 else kwargs.get("boolean", False)) is True
        if isinstance(value, _Unknown) or (boolean and not value):
            return fallback
        return value
    if isinstance(value, _Unknown):
        return UNKNOWN
    try:
        if name == "lower":
            return _text(value).lower()
        if name == "upper":
            return _text(value).upper()
        if name == "trim":
            return _text(value).strip()
        if name == "title":
            return _text(value).title()
        if name == "capitalize":
            return _text(value).capitalize()
        if name in ("string", "as_text"):
            return _text(value)
        if name in ("as_native", "as_bool", "as_number", "safe"):
            return value
        if name == "int":
            return int(float(value))
        if name == "float":
            return float(value)
        if name == "abs" and _is_number(value):
            return abs(value)
        if name == "round" and _is_number(value):
            return round(value, int(args[0]) if args else 0)
        if name in ("length", "count"):
            return len(value)
        if name == "list":
            return list(value) if isinstance(value, (list, str, dict)) else UNKNOWN
        if name == "first":
            return value[0] if value else UNKNOWN
        if name == "last":
            return value[-1] if value else UNKNOWN
        if name == "join" and isinstance(value, list):
            sep = _text(args[0]) if args else kwargs.get("d", "")
            return _text(sep).join(_text(v) for v in value)
        if name == "replace" and len(args) == 2:
            return _text(value).replace(_text(args[0]), _text(args[1]))
        if name == "sort" and isinstance(value, list):
            return sorted(value, reverse=kwargs.get("reverse") is True)
        if name == "reverse" and isinstance(value, (list, str)):
            return value[::-1]
        if name == "unique" and isinstance(value, list):
            seen: list[Any] = []
            for item in value:
                if item not in seen:
                    seen.append(item)
            return seen
    except (TypeError, ValueError, IndexError, KeyError):
        return UNKNOWN
    raise Unsupported(f"filter {name} is not rendered")


def _test(name: str, value: Any) -> bool:
    if name == "defined":
        return not isinstance(value, _Unknown)
    if name == "undefined":
        return isinstance(value, _Unknown)
    if name == "none":
        return value is None
    if name == "string":
        return isinstance(value, str)
    if name == "number":
        return _is_number(value)
    if name == "mapping":
        return isinstance(value, dict)
    if name in ("iterable", "sequence"):
        return isinstance(value, (list, str, dict))
    if name in ("true", "false"):
        return value is (name == "true")
    raise Unsupported(f"test {name} is not rendered")


@dataclass
class Result:
    text: str
    pieces: list[tuple[str, int, int, bool]]     # (rendered text, source start, source end, copied verbatim)
    refs: set[str]
    sources: set[str]


class Renderer:
    def __init__(self, model_name: str = "this", macros: dict[str, Macro] | None = None,
                 variables: dict[str, Any] | None = None, target: dict[str, Any] | None = None):
        self.model_name = model_name
        self.macros: dict[str, Macro] = dict(macros or {})
        self.variables = dict(variables or {})
        self.refs: set[str] = set()
        self.sources: set[str] = set()
        self.steps = 0
        self.size = 0
        self.depth = 0
        self.top: dict[str, Any] = {}
        self.globals: dict[str, Any] = {
            "target": {"name": "dev", "target_name": "dev", "schema": "main", "database": "main", "type": "",
                       "profile_name": "default", "threads": 1},
            "execute": False,
            "flags": {"FULL_REFRESH": False, "full_refresh": False},
        }
        self.globals["target"].update(target or {})

    # -- bookkeeping --
    def _step(self) -> None:
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise Unsupported("template does too much work")

    def _grow(self, text: str) -> str:
        self.size += len(text)
        if self.size > MAX_OUTPUT:
            raise Unsupported("rendered output too large")
        return text

    # -- expressions --
    def _lookup(self, name: str, scopes: list[dict[str, Any]]) -> Any:
        for scope in reversed(scopes):
            if name in scope:
                return scope[name]
        if name == "this":
            return self.model_name
        if name in self.globals:
            return self.globals[name]
        return UNKNOWN

    def eval(self, node: tuple, scopes: list[dict[str, Any]]) -> Any:
        self._step()
        op = node[0]
        if op == "const":
            return node[1]
        if op == "name":
            return self._lookup(node[1], scopes)
        if op == "list":
            return [self.eval(item, scopes) for item in node[1]]
        if op == "dict":
            out: dict[Any, Any] = {}
            for key, value in node[1]:
                k = self.eval(key, scopes)
                if not isinstance(k, (str, int, float, bool)) and k is not None:
                    raise Unsupported("dict key")
                out[k] = self.eval(value, scopes)
            return out
        if op == "attr":
            target = self.eval(node[1], scopes)
            if isinstance(target, dict):
                return target.get(node[2], UNKNOWN)
            if isinstance(target, str) and target == self.model_name and node[2] in ("name", "identifier", "table"):
                return target
            return UNKNOWN
        if op == "item":
            target, index = self.eval(node[1], scopes), self.eval(node[2], scopes)
            try:
                if isinstance(target, dict):
                    return target.get(index, UNKNOWN)
                if isinstance(target, (list, str)) and isinstance(index, int) and not isinstance(index, bool):
                    return target[index]
            except IndexError:
                return UNKNOWN
            return UNKNOWN
        if op == "call":
            return self._call(node, scopes)
        if op == "filter":
            value = self.eval(node[2], scopes)
            return _filter(node[1], value, [self.eval(a, scopes) for a in node[3]],
                           {k: self.eval(v, scopes) for k, v in node[4].items()})
        if op == "test":
            return _test(node[1], self.eval(node[2], scopes))
        if op == "not":
            return not _truthy(self.eval(node[1], scopes))
        if op == "and":
            left = self.eval(node[1], scopes)
            return self.eval(node[2], scopes) if _truthy(left) else left
        if op == "or":
            left = self.eval(node[1], scopes)
            return left if _truthy(left) else self.eval(node[2], scopes)
        if op == "cond":
            return self.eval(node[2] if _truthy(self.eval(node[1], scopes)) else node[3], scopes)
        if op == "neg":
            value = self.eval(node[1], scopes)
            return -value if _is_number(value) else UNKNOWN
        if op == "in":
            item, container = self.eval(node[1], scopes), self.eval(node[2], scopes)
            if isinstance(container, (list, dict)):
                return item in container
            if isinstance(container, str) and isinstance(item, str):
                return item in container
            return False
        if op == "cmp":
            left, right = self.eval(node[2], scopes), self.eval(node[3], scopes)
            if node[1] == "==":
                return not isinstance(left, _Unknown) and not isinstance(right, _Unknown) and left == right
            if node[1] == "!=":
                return isinstance(left, _Unknown) or isinstance(right, _Unknown) or left != right
            if (_is_number(left) and _is_number(right)) or (isinstance(left, str) and isinstance(right, str)):
                return {"<": left < right, ">": left > right, "<=": left <= right, ">=": left >= right}[node[1]]
            return False
        if op == "bin":
            return self._binary(node[1], self.eval(node[2], scopes), self.eval(node[3], scopes))
        raise Unsupported(f"expression {op}")

    def _binary(self, op: str, left: Any, right: Any) -> Any:
        if isinstance(left, _Unknown) or isinstance(right, _Unknown):
            return UNKNOWN
        if op == "~":
            return self._grow(_text(left) + _text(right))
        if op == "+" and isinstance(left, str) and isinstance(right, str):
            return self._grow(left + right)
        if op == "+" and isinstance(left, list) and isinstance(right, list):
            if len(left) + len(right) > MAX_RANGE:
                raise Unsupported("list too long")
            return left + right
        if not (_is_number(left) and _is_number(right)):
            return UNKNOWN
        try:
            if op == "+":
                return left + right
            if op == "-":
                return left - right
            if op == "*":
                return left * right if abs(left) < 1e12 and abs(right) < 1e12 else UNKNOWN
            if op == "/":
                return left / right
            if op == "//":
                return left // right
            if op == "%":
                return left % right
        except (ZeroDivisionError, OverflowError):
            return UNKNOWN
        return UNKNOWN

    def _call(self, node: tuple, scopes: list[dict[str, Any]]) -> Any:
        target = node[1]
        args = [self.eval(a, scopes) for a in node[2]]
        kwargs = {k: self.eval(v, scopes) for k, v in node[3].items()}
        if target[0] == "attr":
            return _method(self.eval(target[1], scopes), target[2], args)
        if target[0] != "name":
            return UNKNOWN
        name = target[1]
        for scope in reversed(scopes):
            if name in scope:   # a local variable shadows the built-ins; it is not callable here
                return UNKNOWN
        if name in self.macros:
            return self._macro(self.macros[name], args, kwargs)
        if name == "ref":
            names = [a for a in args if isinstance(a, str)]
            if not names or len(names) != len(args):
                return UNKNOWN
            self.refs.add(names[-1].lower())
            return names[-1]
        if name == "source":
            if len(args) != 2 or not all(isinstance(a, str) for a in args):
                return UNKNOWN
            self.sources.add(f"{args[0]}.{args[1]}".lower())
            return f"{args[0]}.{args[1]}"
        if name == "var":
            if not args or not isinstance(args[0], str):
                return UNKNOWN
            if args[0] in self.variables:
                return self.variables[args[0]]
            return args[1] if len(args) > 1 else kwargs.get("default", UNKNOWN)
        if name == "env_var":   # never reads the real environment
            return args[1] if len(args) > 1 else kwargs.get("default", UNKNOWN)
        if name == "config":
            return ""
        if name == "is_incremental":
            return True   # render the incremental branch too, so its filter is linted (as the older shim did)
        if name == "return":
            raise _Return(args[0] if args else None)
        if name == "range":
            if not args or len(args) > 3 or not all(isinstance(a, int) and not isinstance(a, bool) for a in args):
                return UNKNOWN
            if args[-1] == 0 and len(args) == 3:
                return UNKNOWN
            span = range(*args)
            if len(span) > MAX_RANGE:
                raise Unsupported("range too long")
            return list(span)
        if name == "namespace":
            return _Namespace(kwargs)
        if name == "dict":
            return dict(kwargs)
        if name in ("log", "print"):
            return ""
        return UNKNOWN

    def _macro(self, macro: Macro, args: list[Any], kwargs: dict[str, Any]) -> Any:
        if self.depth >= MAX_DEPTH:
            raise Unsupported("macros nested too deep")
        if len(args) > len(macro.params) or any(k not in {p for p, _ in macro.params} for k in kwargs):
            return UNKNOWN
        scope: dict[str, Any] = {}
        root: list[dict[str, Any]] = [self.top, scope]
        for i, (pname, default) in enumerate(macro.params):
            if i < len(args):
                scope[pname] = args[i]
            elif pname in kwargs:
                scope[pname] = kwargs[pname]
            else:
                scope[pname] = self.eval(default, root) if default is not None else UNKNOWN
        self.depth += 1
        try:
            return self.render_nodes(macro.body, root)
        except _Return as signal:
            return signal.value
        finally:
            self.depth -= 1

    # -- statements --
    def _assign(self, name: str, value: Any, scopes: list[dict[str, Any]]) -> None:
        if "." in name:
            base, attr = name.split(".", 1)
            target = self._lookup(base, scopes)
            if not isinstance(target, _Namespace):
                raise Unsupported("set on an attribute of something that is not a namespace")
            target[attr] = value
        else:
            scopes[-1][name] = value

    def _for(self, node: Node, scopes: list[dict[str, Any]]) -> str:
        assert node.expr is not None
        items = self.eval(node.expr, scopes)
        if isinstance(items, dict):
            items = list(items.keys())
        if isinstance(items, str) or not isinstance(items, list):
            raise Unsupported("loop over a value Gulliver cannot know")
        if not items:
            return self.render_nodes(node.orelse, scopes)
        out: list[str] = []
        total = len(items)
        for index, item in enumerate(items):
            scope: dict[str, Any] = {"loop": {"index": index + 1, "index0": index, "first": index == 0,
                                              "last": index == total - 1, "length": total,
                                              "revindex": total - index, "revindex0": total - index - 1}}
            if len(node.names) == 1:
                scope[node.names[0]] = item
            else:
                if not isinstance(item, list) or len(item) != len(node.names):
                    raise Unsupported("loop unpacking")
                scope.update(zip(node.names, item, strict=True))
            out.append(self.render_nodes(node.body, [*scopes, scope]))
        return "".join(out)

    def _define(self, node: Node) -> None:
        self.macros[node.name] = Macro(node.name, node.params, node.body)

    def render_nodes(self, nodes: list[Node], scopes: list[dict[str, Any]]) -> str:
        out: list[str] = []
        for node in nodes:
            self._step()
            if node.kind == "text":
                out.append(self._grow(node.text))
            elif node.kind == "out":
                assert node.expr is not None
                out.append(self._grow(_text(self.eval(node.expr, scopes))))
            elif node.kind == "if":
                for cond, body, _, _ in node.branches:
                    if cond is None or _truthy(self.eval(cond, scopes)):
                        out.append(self.render_nodes(body, scopes))
                        break
            elif node.kind == "for":
                out.append(self._for(node, scopes))
            elif node.kind == "set":
                assert node.expr is not None
                self._assign(node.name, self.eval(node.expr, scopes), scopes)
            elif node.kind == "setblock":
                self._assign(node.name, self.render_nodes(node.body, scopes), scopes)
            elif node.kind == "macro":
                self._define(node)
        return "".join(out)

    def render_linear(self, nodes: list[Node], scopes: list[dict[str, Any]],
                      pieces: list[tuple[str, int, int, bool]]) -> None:
        """Like render_nodes, for the top level: keeps where each piece of output comes from. Text and the
        taken branch of an `if` stay in file order; a loop or a macro call is one replaced piece."""
        for node in nodes:
            self._step()
            if node.kind == "text":
                pieces.append((self._grow(node.text), node.start, node.end, True))
            elif node.kind == "if":
                cursor = node.start
                for cond, body, body_start, body_end in node.branches:
                    if cond is None or _truthy(self.eval(cond, scopes)):
                        pieces.append(("", cursor, body_start, False))
                        self.render_linear(body, scopes, pieces)
                        cursor = body_end
                        break
                pieces.append(("", cursor, node.end, False))
            else:
                pieces.append((self.render_nodes([node], scopes), node.start, node.end, False))


def collect_macros(source: str) -> dict[str, Macro]:
    """The `{% macro %}` definitions of one file. A file that cannot be read by this renderer gives none."""
    try:
        nodes = parse_template(source)
    except Unsupported:
        return {}
    return {n.name: Macro(n.name, n.params, n.body) for n in nodes if n.kind == "macro"}


def render(source: str, model_name: str = "this", macros: dict[str, Macro] | None = None,
           variables: dict[str, Any] | None = None, target: dict[str, Any] | None = None) -> Result:
    """Render one model. Raises Unsupported when the template needs something outside the safe subset."""
    nodes = parse_template(source)
    renderer = Renderer(model_name, macros, variables, target)
    for node in nodes:   # a macro may be used above its definition
        if node.kind == "macro":
            renderer._define(node)
    pieces: list[tuple[str, int, int, bool]] = []
    try:
        renderer.render_linear(nodes, [renderer.top], pieces)
    except _Return:
        raise Unsupported("return() outside a macro") from None
    except RecursionError:
        raise Unsupported("template nested too deep") from None
    return Result("".join(p[0] for p in pieces), pieces, renderer.refs, renderer.sources)


_DEFINITION_BLOCKS = ("macro", "test", "materialization", "docs")


def only_macros(source: str) -> bool:
    """True for a macro file: `{% macro %}` (or test / materialization / docs) blocks and nothing else but
    whitespace and comments. Such a file holds no statement to lint."""
    if "{%" not in source:
        return False
    try:
        tags = tokenize(source)
    except Unsupported:
        return False
    depth = 0
    blocks = 0
    for tag in tags:
        if tag.kind == "stmt":
            word = _WORD.match(tag.body)
            name = word.group(0) if word else ""
            if name in _DEFINITION_BLOCKS:
                depth += 1
                blocks += 1
                continue
            if name.startswith("end") and name[3:] in _DEFINITION_BLOCKS:
                depth -= 1
                if depth < 0:
                    return False
                continue
        if depth == 0 and (tag.kind in ("expr", "stmt") or (tag.kind == "text" and tag.body.strip())):
            return False
    return blocks > 0 and depth == 0
