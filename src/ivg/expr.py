"""Evaluator for OpenPix's billing expressions (New API "tiered_expr").

Examples it handles:
    tier("request", 0.66)
    u("resolution") == "480p" ? tier("480p", u("seconds") * 0.16) : tier("720p", u("seconds") * 0.20)
    tier("image", u("charge_milli") / 1000)
    (len <= 272000 ? tier("base", p * 5) : tier("long", p * 10)) * (param("service_tier") == "priority" ? 2 : 1)
"""

from __future__ import annotations

import re

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<num>\d+(?:\.\d+)?)
      | (?P<str>"(?:[^"\\]|\\.)*")
      | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
      | (?P<op>==|!=|<=|>=|&&|\|\||[-+*/?:(),<>!])
    )""",
    re.VERBOSE,
)


class ExprError(ValueError):
    pass


def _tokenize(text: str) -> list[tuple[str, object]]:
    tokens: list[tuple[str, object]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        if not match or match.end() == pos:
            raise ExprError(f"cannot read price formula at: {text[pos:pos + 20]!r}")
        pos = match.end()
        if match.group("num") is not None:
            tokens.append(("num", float(match.group("num"))))
        elif match.group("str") is not None:
            tokens.append(("str", match.group("str")[1:-1].replace('\\"', '"')))
        elif match.group("name") is not None:
            tokens.append(("name", match.group("name")))
        else:
            tokens.append(("op", match.group("op")))
        while pos < len(text) and text[pos].isspace():
            pos += 1
    tokens.append(("end", None))
    return tokens


class _Parser:
    def __init__(self, text: str, usage: dict, params: dict):
        self.tokens = _tokenize(text)
        self.i = 0
        self.usage = usage
        self.params = params
        self.tiers: list[str] = []

    def peek(self):
        return self.tokens[self.i]

    def take(self, op=None):
        token = self.tokens[self.i]
        if op is not None and token != ("op", op):
            raise ExprError(f"expected {op!r} in price formula, got {token[1]!r}")
        self.i += 1
        return token

    def parse(self):
        value = self.ternary()
        if self.peek()[0] != "end":
            raise ExprError(f"unexpected {self.peek()[1]!r} in price formula")
        return value

    def ternary(self):
        cond = self.logic_or()
        if self.peek() == ("op", "?"):
            self.take("?")
            a = self.ternary()
            self.take(":")
            b = self.ternary()
            return a if cond else b
        return cond

    def logic_or(self):
        value = self.logic_and()
        while self.peek() == ("op", "||"):
            self.take()
            right = self.logic_and()
            value = bool(value) or bool(right)
        return value

    def logic_and(self):
        value = self.compare()
        while self.peek() == ("op", "&&"):
            self.take()
            right = self.compare()
            value = bool(value) and bool(right)
        return value

    def compare(self):
        value = self.additive()
        while self.peek()[0] == "op" and self.peek()[1] in ("==", "!=", "<=", ">=", "<", ">"):
            op = self.take()[1]
            right = self.additive()
            if op == "==":
                value = value == right
            elif op == "!=":
                value = value != right
            else:
                try:
                    value = {
                        "<=": value <= right,
                        ">=": value >= right,
                        "<": value < right,
                        ">": value > right,
                    }[op]
                except TypeError as error:
                    raise ExprError(f"cannot compare {value!r} {op} {right!r}") from error
        return value

    def additive(self):
        value = self.term()
        while self.peek() in (("op", "+"), ("op", "-")):
            op = self.take()[1]
            right = self.term()
            value = _num(value) + _num(right) if op == "+" else _num(value) - _num(right)
        return value

    def term(self):
        value = self.unary()
        while self.peek() in (("op", "*"), ("op", "/")):
            op = self.take()[1]
            right = self.unary()
            if op == "*":
                value = _num(value) * _num(right)
            else:
                if _num(right) == 0:
                    raise ExprError("division by zero in price formula")
                value = _num(value) / _num(right)
        return value

    def unary(self):
        if self.peek() == ("op", "-"):
            self.take()
            return -_num(self.unary())
        if self.peek() == ("op", "!"):
            self.take()
            return not self.unary()
        return self.primary()

    def primary(self):
        kind, value = self.take()
        if kind in ("num", "str"):
            return value
        if kind == "op" and value == "(":
            inner = self.ternary()
            self.take(")")
            return inner
        if kind == "name":
            if self.peek() == ("op", "("):
                self.take("(")
                args = []
                if self.peek() != ("op", ")"):
                    args.append(self.ternary())
                    while self.peek() == ("op", ","):
                        self.take(",")
                        args.append(self.ternary())
                self.take(")")
                return self.function(value, args)
            return self.usage.get(value, 0)
        raise ExprError(f"unexpected {value!r} in price formula")

    def function(self, name, args):
        if name == "u":
            key = args[0]
            if key not in self.usage:
                raise MissingUsage(key)
            return self.usage[key]
        if name == "param":
            return self.params.get(args[0], "")
        if name == "tier":
            self.tiers.append(str(args[0]))
            return _num(args[1])
        raise ExprError(f"unknown function {name}() in price formula")


class MissingUsage(ExprError):
    def __init__(self, key):
        super().__init__(f"price formula needs {key!r}")
        self.key = key


def _num(value) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    raise ExprError(f"expected a number in price formula, got {value!r}")


def evaluate(text: str, usage: dict, params: dict | None = None) -> tuple[float, list[str]]:
    """Return (price, tiers used)."""
    parser = _Parser(text, usage, params or {})
    value = parser.parse()
    return _num(value), parser.tiers
