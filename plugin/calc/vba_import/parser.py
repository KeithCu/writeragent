# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reads VBA source text into the ``nodes`` tree.

A line that is not understood refuses the procedure that holds it (``Procedure.problem``), never the
module, and is never skipped. Grammar: [MS-VBAL], the VBA language specification.
"""

from __future__ import annotations

from dataclasses import replace
import re
from typing import NamedTuple, TYPE_CHECKING, TypeVar, cast, final

from plugin.calc.vba_import.nodes import (
    Assign,
    Binary,
    Block,
    Branch,
    Call,
    CallStmt,
    Case,
    CaseIs,
    Comment,
    DateLiteral,
    Declare,
    Do,
    Exit,
    Expr,
    For,
    ForEach,
    GoTo,
    If,
    Label,
    LoopTest,
    Member,
    Module,
    Name,
    NamedArg,
    Node,
    Number,
    ObjectExpr,
    Omitted,
    OnError,
    OtherStmt,
    Parameter,
    Procedure,
    Select,
    Span,
    Stmt,
    SyntaxProblem,
    Text,
    Unary,
    Variable,
    With,
    children,
    key,
)
from plugin.framework.i18n import _

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


_T = TypeVar("_T")


class VbaSyntaxError(ValueError):
    def __init__(self, line: int, word: str) -> None:
        super().__init__(f"line {line}: {word}")
        self.problem: SyntaxProblem = SyntaxProblem(line, word)


class Token(NamedTuple):
    kind: str  # "name", "number", "text", "date", "op", "comment" or "eol"
    text: str
    line: int
    spaced: bool  # white space stands before it


_EOL = Token("eol", "", 0, False)

_TOKEN_RE = re.compile(
    r"""(?P<space>[ \t\xa0]+)
    |(?P<comment>'.*)
    |(?P<text>"(?:[^"]|"")*")
    |(?P<date>\#[^#\n"]{3,40}\#)
    |(?P<number>&[Hh][0-9A-Fa-f]+[&%^]?|&[Oo][0-7]+[&%]?|(?:\d+\.?\d*|\.\d+)(?:[EeDd][+-]?\d+)?[%&!\#@^]?)
    |(?P<name>\[[^\]\n]+\]|[^\W\d]\w*)
    |(?P<op><>|<=|>=|=<|=>|><|:=|[-+*/\\^&=<>(),.:;!?\#])""",
    re.VERBOSE,
)

# A one-letter type at the end of a name: total% is an Integer.
_NAME_SUFFIXES = {"%": "integer", "&": "long", "!": "single", "#": "double", "@": "currency", "$": "string", "^": "longlong"}
# a&"x", a&b and a!b are operators; total& before anything else is a Long.
_SUFFIX_RE = re.compile(r"[%#@$^]|&(?![\w\"\[])|!(?![\w\[])")

# Binary operators, weakest first. "^" binds tighter than a minus sign before it: -2 ^ 2 is -4.
_BINARY_LEVELS = (("imp",), ("eqv",), ("xor",), ("or",), ("and",), ("not",), ("=", "<>", "<", ">", "<=", ">=", "like", "is"), ("&",), ("+", "-"), ("mod",), ("\\",), ("*", "/"), ("unary -",), ("^",))
_LEVEL = {op: level for level, ops in enumerate(_BINARY_LEVELS) for op in ops}
_OTHER_SPELLINGS = {"=<": "<=", "=>": ">=", "><": "<>"}

# Statements that are read to the end of the line but never converted.
_OTHER_STATEMENTS = frozenset(
    "open close print line input write get put seek lock unlock kill mkdir rmdir chdir chdrive name filecopy setattr reset width gosub return resume stop end error erase lset rset raiseevent beep".split()
)
# Words that stand before a colon at the start of a line without being a label.
_NOT_LABELS = frozenset("beep do end loop next return stop wend else".split())

# "Attribute Tax.VB_Description = …" is in exported modules; the VBA editor does not show it.
_ATTRIBUTE_RE = re.compile(r"\s*Attribute\s+[\w.]*VB_", re.IGNORECASE)
_CONTINUED_RE = re.compile(r"(?:^|[ \t])_[ \t]*$")
_HEADER_RE = re.compile(r"\s*(?:(?:public|(?P<private>private)|friend|global)\s+)?(?P<static>static\s+)?(?P<kind>sub|function|property\s+(?:get|let|set))\s+(?=(?P<name>[^\W\d]\w*))", re.IGNORECASE)
# "End Function", also behind a colon that is not in a text or a comment.
_END_RE = re.compile(r"""(?P<before>(?:(?!\s*rem\b)(?:[^'":]|"[^"]*")*:)*)\s*end\s+(?:sub|function|property)\s*(?:'.*)?$""", re.IGNORECASE)
_DIRECTIVE_RE = re.compile(r"\s*#\s*(?P<word>if|elseif|else|end|const)\b", re.IGNORECASE)
# The code that reads the tree calls itself for each level of it, and Python stops at 1000 calls inside
# each other. Operators and blocks cost three to five calls for one level; calls inside calls cost six or
# seven, in the parser too, which reads the text before this check, so this bound does not hold them.
_DEEPEST = 150


def _tokens(text: str, line: int) -> Iterator[Token]:
    """The tokens of one logical line, without an end mark."""
    pos = 0
    spaced = True
    statement_start = True
    while pos < len(text):
        match = _TOKEN_RE.match(text, pos)
        if match is None:
            raise VbaSyntaxError(line, text[pos : pos + 20].strip())
        kind = str(match.lastgroup)
        word = match.group()
        pos = match.end()
        if kind == "space":
            spaced = True
            continue
        if kind == "name" and word.lower() == "rem" and statement_start:
            yield Token("comment", text[pos:].strip(), line, spaced)
            return
        if kind == "name" and not word.startswith("["):
            suffix = _SUFFIX_RE.match(text, pos)
            if suffix is not None:
                word += suffix.group()
                pos = suffix.end()
        if kind == "comment":
            word = word[1:].strip()
        elif kind == "date":
            word = word[1:-1].strip()
        elif kind == "text":
            word = word[1:-1].replace('""', '"')
        yield Token(kind, word, line, spaced)
        spaced = False
        statement_start = word == ":" and kind == "op"


def _logical_lines(text: str) -> Iterator[tuple[int, str]]:
    """(line number, text) with lines that end in `` _`` joined to the next one."""
    joined = ""
    first = 0
    for number, line in enumerate(text.splitlines(), 1):
        if _ATTRIBUTE_RE.match(line):
            continue
        if not joined:
            first = number
        if _CONTINUED_RE.search(line):
            joined += _CONTINUED_RE.sub(" ", line)
            continue
        yield first, joined + line
        joined = ""
    if joined:
        yield first, joined


def split_type_suffix(name: str) -> tuple[str, str | None]:
    """``total%`` is ``("total", "integer")``."""
    if name[-1] in _NAME_SUFFIXES:
        return name[:-1], _NAME_SUFFIXES[name[-1]]
    return name, None


@final
class _Parser:
    """Recursive descent over the tokens of one procedure or one module-level line."""

    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.pos = 0

    # --- Tokens ---

    def peek(self, ahead: int = 0) -> Token:
        index = self.pos + ahead
        return self.tokens[index] if index < len(self.tokens) else _EOL

    def next_is(self, *words: str) -> bool:
        """True when the next tokens are these operators or words (lower case)."""
        return all(self.peek(i).kind in ("name", "op") and self.peek(i).text.lower() == word for i, word in enumerate(words))

    def take(self) -> Token:
        token = self.peek()
        self.pos += 1
        return token

    def accept(self, *words: str) -> bool:
        if self.next_is(*words):
            self.pos += len(words)
            return True
        return False

    def fail(self) -> VbaSyntaxError:
        """The error for the token the parser stands at, or for the last one of a line that ends too soon."""
        words = [token for token in self.tokens[: self.pos + 1] if token.kind != "eol"]
        token = words[-1] if self.peek().kind == "eol" and words else self.peek()
        return VbaSyntaxError(token.line, token.text)

    def expect(self, *words: str) -> None:
        if not self.accept(*words):
            raise self.fail()

    def take_name(self) -> str:
        if self.peek().kind != "name":
            raise self.fail()
        return self.take().text

    def at_statement_end(self) -> bool:
        return self.peek().kind in ("eol", "comment") or self.next_is(":") or self.next_is("else")

    def skip_statement(self) -> None:
        while not self.at_statement_end():
            self.pos += 1

    def comma_list(self, item: Callable[[], _T]) -> tuple[_T, ...]:
        items = [item()]
        while self.accept(","):
            items.append(item())
        return tuple(items)

    # --- Expressions ---

    def expression(self, above: int = -1) -> Expr:
        """Operators that bind tighter than level *above*."""
        left = self.operand()
        while self.peek().kind in ("op", "name"):
            op = self.peek().text.lower()
            op = _OTHER_SPELLINGS.get(op, op)
            level = _LEVEL.get(op, -1)
            if level <= above or op == "not":
                break
            self.pos += 1
            left = Binary(op, left, self.expression(level))
        return left

    def operand(self) -> Expr:
        if self.accept("-"):
            return Unary("-", self.expression(_LEVEL["unary -"]))
        if self.accept("+"):
            return self.expression(_LEVEL["unary -"])
        if self.accept("not"):
            return Unary("not", self.expression(_LEVEL["not"]))
        return self.primary()

    def primary(self, *, spaced_call: bool = True) -> Expr:
        """A value with its members and arguments.

        ``spaced_call=False`` reads ``Foo`` out of the statement ``Foo (a), b``, where the bracket
        belongs to the first argument.
        """
        token = self.peek()
        word = token.text.lower()
        node: Expr
        if token.kind == "number":
            self.pos += 1
            return Number(token.text)
        if token.kind == "text":
            self.pos += 1
            return Text(token.text)
        if token.kind == "date":
            self.pos += 1
            return DateLiteral(token.text)
        if self.accept("("):
            node = self.expression()
            self.expect(")")
        elif self.accept("new"):
            return ObjectExpr("New " + self.dotted_name(), Omitted())
        elif self.accept("typeof"):
            node = self.expression(_LEVEL["is"])
            self.expect("is")
            return ObjectExpr("TypeOf … Is " + self.dotted_name(), node)
        elif self.accept("addressof"):
            return ObjectExpr("AddressOf", Name(self.dotted_name()))
        elif self.accept("."):
            node = Member(None, self.take_name())
        elif token.kind == "name" and word not in _LEVEL:
            node = Name(self.take().text)
        else:
            raise self.fail()
        while True:
            if self.next_is("(") and (spaced_call or not self.peek().spaced):
                self.pos += 1
                node = Call(node, self.arguments())
            elif self.next_is(".") and (not self.peek().spaced or self.peek(-1).text == ")"):
                self.pos += 1
                node = Member(node, self.take_name())
            elif self.accept("!"):
                node = ObjectExpr("!" + self.take_name(), node)
            else:
                return node

    def dotted_name(self) -> str:
        name = self.take_name()
        while self.accept("."):
            name += "." + self.take_name()
        return name

    def arguments(self) -> tuple[Expr, ...]:
        """The arguments after an opening bracket, and the closing one."""
        if self.accept(")"):
            return ()
        args = self.comma_list(self.argument)
        self.expect(")")
        return args

    def argument(self) -> Expr:
        if self.next_is(",") or self.next_is(")") or self.at_statement_end():
            return Omitted()
        if self.peek().kind == "name" and self.peek(1).text == ":=":
            name = self.take().text
            self.pos += 1
            return NamedArg(name, self.expression())
        self.accept("byval")
        value = self.expression()
        if self.accept("to"):
            return Span(value, self.expression())
        return value

    # --- Declarations ---

    def type_name(self) -> str | None:
        """The lower-case type after ``As``."""
        if not self.accept("as"):
            return None
        self.accept("new")
        name = self.dotted_name().lower()
        if self.accept("*"):  # String * 20 has a fixed length
            self.primary()
            name += " *"
        return name

    def variable(self) -> Variable:
        self.accept("withevents")
        name, suffix_type = split_type_suffix(self.take_name())
        bounds = self.arguments() if self.accept("(") else None
        return Variable(name, self.type_name() or suffix_type, bounds)

    def constant(self) -> Variable:
        name, suffix_type = split_type_suffix(self.take_name())
        declared = self.type_name()
        self.expect("=")
        return Variable(name, declared or suffix_type, value=self.expression())

    def parameter(self) -> Parameter:
        words = set()
        while self.next_is("optional") or self.next_is("paramarray") or self.next_is("byval") or self.next_is("byref"):
            words.add(self.take().text.lower())
        name, suffix_type = split_type_suffix(self.take_name())
        is_array = self.accept("(", ")")
        declared = self.type_name() or suffix_type
        default = self.expression() if self.accept("=") else None
        return Parameter(name, declared, is_array, "byval" in words, "optional" in words, "paramarray" in words, default)

    def signature(self, procedure: Procedure) -> None:
        """The name, parameters and type after ``Function``."""
        procedure.name, suffix_type = split_type_suffix(self.take_name())
        if self.accept("(") and not self.accept(")"):
            procedure.params = self.comma_list(self.parameter)
            self.expect(")")
        procedure.type = self.type_name() or suffix_type
        procedure.returns_array = self.accept("(", ")")

    # --- Statements ---

    def block(self, *stops: tuple[str, ...]) -> Block:
        """Statements up to one that starts with a word of *stops*, which is not consumed."""
        body: list[Stmt] = []
        while True:
            if any(self.next_is(*stop) for stop in stops):
                return tuple(body)
            if self.pos >= len(self.tokens):
                if stops:
                    raise self.fail()
                return tuple(body)
            token = self.peek()
            if token.kind == "comment":
                is_trailing = self.pos > 0 and self.peek(-1).kind != "eol"
                self.pos += 1
                body.append(Comment(token.line, token.text, is_trailing))
            elif token.kind == "eol" or self.accept(":"):
                self.pos += token.kind == "eol"
            else:
                body.extend(self.statement())
                if not self.at_statement_end():
                    raise self.fail()

    def line_block(self) -> Block:
        """The statements of a one-line If, up to ``Else`` or the end of the line."""
        body: list[Stmt] = []
        while self.peek().kind not in ("eol", "comment") and not self.next_is("else"):
            if self.accept(":"):
                continue
            line = self.peek().line
            body.extend((GoTo(line, self.take().text),) if self.peek().kind == "number" else self.statement())
            if not self.at_statement_end():
                raise self.fail()
        return tuple(body)

    def statement(self) -> tuple[Stmt, ...]:
        """One statement; empty for one that has no effect on a result (``Debug.Print``)."""
        token = self.peek()
        line = token.line
        word = token.text.lower()
        if self.pos == 0 or self.peek(-1).kind == "eol":
            if token.kind == "number":
                self.pos += 1
                return () if self.at_statement_end() else (Label(line, token.text), *self.statement())
            if token.kind == "name" and self.peek(1).text == ":" and word not in _NOT_LABELS:
                self.pos += 1
                return (Label(line, token.text),)
        following = self.peek(1)
        if following.text == "=" or (following.text == "." and not following.spaced):  # Width = 3: a name, whatever the word is
            if self.next_is("debug", "."):
                start = self.pos
                self.skip_statement()
                may_call = any(token.text == "(" for token in self.tokens[start : self.pos])  # a function may change its argument
                return (OtherStmt(line, "Debug.Print"),) if may_call else ()
            return (self.assignment_or_call(line),)
        if token.kind == "name" and word in _READERS:
            self.pos += 1
            return (_READERS[word](self, line),)
        if word in _OTHER_STATEMENTS and following.text != "(":
            self.skip_statement()
            return (OtherStmt(line, token.text),)
        return (self.assignment_or_call(line),)

    def assignment_or_call(self, line: int) -> Stmt:
        start = self.pos
        target = self.primary()
        if self.accept("="):
            return Assign(line, target, self.expression())
        if self.at_statement_end():
            return CallStmt(line, target, ())
        self.pos = start
        target = self.primary(spaced_call=False)
        return CallStmt(line, target, self.comma_list(self.argument))

    # One reader per keyword, called after the keyword is consumed.

    def read_let(self, line: int) -> Stmt:
        return self.assignment_or_call(line)

    def read_set(self, line: int) -> Stmt:
        target = self.primary()
        self.expect("=")
        return Assign(line, target, self.expression(), is_set=True)

    def read_call(self, line: int) -> Stmt:
        return CallStmt(line, self.primary(), ())

    def read_dim(self, line: int) -> Stmt:
        return Declare(line, "dim", self.comma_list(self.variable))

    def read_static(self, line: int) -> Stmt:
        return Declare(line, "static", self.comma_list(self.variable))

    def read_const(self, line: int) -> Stmt:
        return Declare(line, "const", self.comma_list(self.constant))

    def read_redim(self, line: int) -> Stmt:
        return Declare(line, "redim preserve" if self.accept("preserve") else "redim", self.comma_list(self.variable))

    def read_exit(self, line: int) -> Stmt:
        return Exit(line, self.take_name().lower())

    def read_goto(self, line: int) -> Stmt:
        return GoTo(line, self.take().text)

    def read_on(self, line: int) -> Stmt:
        if not self.accept("error"):
            self.skip_statement()
            return OtherStmt(line, "On … GoTo")
        if self.accept("resume", "next"):
            return OnError(line, "next")
        self.expect("goto")
        clears = self.accept("-")  # GoTo -1 clears the error, as GoTo 0 does
        label = self.take().text
        return OnError(line, "0" if clears else label)

    def read_with(self, line: int) -> Stmt:
        subject = self.expression()
        body = self.block(("end", "with"))
        self.expect("end", "with")
        return With(line, subject, body)

    def read_if(self, line: int) -> Stmt:
        test = self.expression()
        self.expect("then")
        if self.peek().kind not in ("eol", "comment"):
            body = self.line_block()
            return If(line, (Branch(line, test, body),), self.line_block() if self.accept("else") else None)
        stops = (("elseif",), ("else",), ("end", "if"), ("endif",))
        branches = [Branch(line, test, self.block(*stops))]
        while self.next_is("elseif"):
            line = self.take().line
            test = self.expression()
            self.expect("then")
            branches.append(Branch(line, test, self.block(*stops)))
        otherwise = self.block(("end", "if"), ("endif",)) if self.accept("else") else None
        if not self.accept("endif"):
            self.expect("end", "if")
        return If(branches[0].line, tuple(branches), otherwise)

    def read_select(self, line: int) -> Stmt:
        self.expect("case")
        subject = self.expression()
        stops = (("case",), ("end", "select"))
        before = self.block(*stops)  # comments only
        cases: list[Case] = []
        while self.next_is("case"):
            case_line = self.take().line
            tests = None if self.accept("else") else self.comma_list(self.case_test)
            cases.append(Case(case_line, tests, before + self.block(*stops)))
            before = ()
        self.expect("end", "select")
        return Select(line, subject, tuple(cases))

    def case_test(self) -> Expr:
        is_word = self.accept("is")
        op = _OTHER_SPELLINGS.get(self.peek().text, self.peek().text)
        if op in ("=", "<>", "<", ">", "<=", ">="):
            self.pos += 1
            return CaseIs(op, self.expression())
        if is_word:
            raise self.fail()
        value = self.expression()
        return Span(value, self.expression()) if self.accept("to") else value

    def read_for(self, line: int) -> Stmt:
        if self.accept("each"):
            variable = self.primary()
            self.expect("in")
            return ForEach(line, variable, self.expression(), self.loop_body())
        counter = self.primary()
        self.expect("=")
        start = self.expression()
        self.expect("to")
        end = self.expression()
        step = self.expression() if self.accept("step") else None
        return For(line, counter, start, end, step, self.loop_body())

    def loop_body(self) -> Block:
        body = self.block(("next",))
        self.expect("next")
        if self.peek().kind == "name":
            self.primary()
        if self.next_is(","):
            # "Next j, i" closes two loops, like "Next j: Next i".
            comma = self.peek()
            self.tokens[self.pos : self.pos + 1] = [comma._replace(text=":"), comma._replace(kind="name", text="Next")]
        return body

    def loop_test(self) -> LoopTest | None:
        for word in ("while", "until"):
            if self.accept(word):
                return LoopTest(word, self.expression())
        return None

    def read_do(self, line: int) -> Stmt:
        before = self.loop_test()
        body = self.block(("loop",))
        self.expect("loop")
        return Do(line, before, self.loop_test(), body)

    def read_while(self, line: int) -> Stmt:
        test = LoopTest("while", self.expression())
        body = self.block(("wend",))
        self.expect("wend")
        return Do(line, test, None, body, is_while=True)


_READERS: dict[str, Callable[[_Parser, int], Stmt]] = {
    "let": _Parser.read_let,
    "set": _Parser.read_set,
    "call": _Parser.read_call,
    "dim": _Parser.read_dim,
    "static": _Parser.read_static,
    "const": _Parser.read_const,
    "redim": _Parser.read_redim,
    "exit": _Parser.read_exit,
    "goto": _Parser.read_goto,
    "on": _Parser.read_on,
    "with": _Parser.read_with,
    "if": _Parser.read_if,
    "select": _Parser.read_select,
    "for": _Parser.read_for,
    "do": _Parser.read_do,
    "while": _Parser.read_while,
}


def _check_depth(line: int, *nodes: Node | None) -> None:
    """Refuse *nodes* that nest deeper than `_DEEPEST` levels. It is a loop, because it has to work on a tree that is too deep to call oneself through."""
    level = [(node, line) for node in nodes if node is not None]
    for _level in range(_DEEPEST):
        level = [(child, child.line if isinstance(child, (Stmt, Branch, Case)) else at) for node, at in level for child in children(node)]
        if not level:
            return
    raise VbaSyntaxError(level[0][1], _("a very long expression"))


def _constant_value(value: Expr, is_conditional: bool) -> Expr:
    """*value*, or a node that refuses every function that uses the constant.

    The name has to stay known: without it, a constant of another module with that name would be used.
    """
    if is_conditional:
        return ObjectExpr("#If", Omitted())
    try:
        _check_depth(0, value)
    except VbaSyntaxError as error:
        return ObjectExpr(error.problem.word, Omitted())
    return value


def _read_procedure(header: re.Match[str], lines: list[tuple[int, str]]) -> Procedure:
    """The procedure on *lines*, from its header to the line before ``End Function``."""
    first, text = lines[0]
    signature = text[header.end() :]
    procedure = Procedure(header["kind"].split()[0].lower(), header["name"], first, is_static=bool(header["static"]), is_private=bool(header["private"]))
    try:
        tokens: list[Token] = []
        for number, text in [(first, signature), *lines[1:]]:
            if _DIRECTIVE_RE.match(text):
                raise VbaSyntaxError(number, text.strip())
            tokens += _tokens(text, number)
            tokens.append(Token("eol", "", number, False))
        parser = _Parser(tokens)
        parser.signature(procedure)
        if not parser.at_statement_end():
            raise parser.fail()
        _check_depth(first, *(parameter.default for parameter in procedure.params))
        body = parser.block()
        for statement in body:
            _check_depth(statement.line, statement)
        procedure.body = body
    except VbaSyntaxError as error:
        procedure.problem = error.problem
    return procedure


def _read_module_line(module: Module, parser: _Parser, is_conditional: bool) -> None:
    """A line outside the procedures: options, constants, variables, DLL functions.

    *is_conditional*: it stands inside ``#If``, where which side counts is not known, so constants there keep their names with a refused value to still hide another module's constant.
    """
    if parser.accept("option"):
        module.compare_text = module.compare_text or parser.accept("compare", "text")
        if parser.accept("base"):
            module.lower_bound = int(parser.take().text)
        return
    word = parser.peek().text
    if _DEF_TYPE_RE.fullmatch(word):
        module.def_type = word
        return
    is_declaration = is_public = False
    while parser.next_is("public") or parser.next_is("private") or parser.next_is("global") or parser.next_is("dim"):
        is_public |= parser.next_is("public") or parser.next_is("global")
        parser.pos += 1
        is_declaration = True
    if parser.accept("declare"):
        parser.accept("ptrsafe")
        parser.pos += 1  # Function or Sub
        module.dll_functions.add(key(split_type_suffix(parser.take_name())[0]))
    elif parser.accept("const"):
        constants = {
            key(constant.name): replace(constant, value=_constant_value(cast("Expr", constant.value), is_conditional))
            for constant in parser.comma_list(parser.constant)
        }
        module.constants.update(constants)
        module.private |= set() if is_public else constants.keys()
    elif is_declaration:
        module.variables.update(key(variable.name) for variable in parser.comma_list(parser.variable))


def _read_enum(module: Module, lines: list[str], is_private: bool, is_conditional: bool) -> None:
    """The members of an Enum are constants that count up from 0 or from the last given value.

    Which side of an ``#If`` counts is not known, so inside ``#If`` or when the Enum contains ``#If``, members keep their names with a refused value to still hide another module's constant.
    """
    is_conditional |= any(_DIRECTIVE_RE.match(text) for text in lines)
    start = _constant_value(Number("0"), is_conditional)  # the last value that is written out
    steps = -1  # members since then
    for text in lines:
        parser = _Parser(list(_tokens(text, 0)))
        if parser.peek().kind != "name":
            continue
        name = parser.take().text
        steps += 1
        if parser.accept("="):
            start, steps = _constant_value(parser.expression(), is_conditional), 0
        if isinstance(start, Number) and start.text.isdigit():
            value: Expr = Number(str(int(start.text) + steps))
        else:
            value = Binary("+", start, Number(str(steps))) if steps else start
        module.constants[key(name)] = Variable(name, "long", value=value)
        module.private |= {key(name)} if is_private else set()


_DEF_TYPE_RE = re.compile(r"def(?:bool|byte|cur|date|dbl|dec|int|lng|lnglng|lngptr|obj|sng|str|var)", re.IGNORECASE)
_TYPE_RE = re.compile(r"\s*(?:(?:public|(?P<private>private))\s+)?(?P<kind>type|enum)\s+\w", re.IGNORECASE)


def parse_module(name: str, text: str) -> Module:
    """Read one module. A module-level line that is not understood is left out."""
    module = Module(name)
    lines = _logical_lines(text)
    depth = 0  # of #If
    for number, line in lines:
        directive = _DIRECTIVE_RE.match(line)
        if directive is not None:
            depth += {"if": 1, "end": -1}.get(directive["word"].lower(), 0)
            continue
        header = _HEADER_RE.match(line)
        if header is not None:
            procedure_lines = [(number, line)]
            while _END_RE.match(procedure_lines[-1][1]) is None:
                following = next(lines, None)
                if following is None:
                    break
                procedure_lines.append(following)
            last_number, last = procedure_lines[-1]
            procedure_lines[-1] = (last_number, _END_RE.sub(r"\g<before>", last))
            module.procedures.append(_read_procedure(header, procedure_lines))
            continue
        block = _TYPE_RE.match(line)
        members: list[str] = []  # the lines inside it
        if block is not None:
            for _number, member in lines:
                if re.match(rf"\s*end\s+{block['kind']}\b", member, re.IGNORECASE):
                    break
                members.append(member)
        try:
            if block is None:
                _read_module_line(module, _Parser(list(_tokens(line, number))), depth > 0)
            elif block["kind"].lower() == "enum":
                _read_enum(module, members, block["private"] is not None, depth > 0)
        except VbaSyntaxError:
            continue
    return module
