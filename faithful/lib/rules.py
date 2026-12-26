"""Rewrite rules: the equational theory of a DSL.

A :class:`Rule` states that two program patterns are equal. Patterns use the
DreamCoder surface syntax of :func:`faithful.lib.ast.parse_program` with pattern
variables written ``?x``::

    Rule("add-commute", "(+ ?x ?y)", "(+ ?y ?x)")
    Rule.parse("map-fusion-incr: (map incr (map incr ?xs)) => (map incr2 ?xs)")
    Rule.parse("flip-involution: (flipH (flipH ?g)) <=> ?g")      # both directions

Rules are first order: a pattern variable matches one complete argument, and
matching under a ``lambda`` is syntactic. Two restrictions keep that sound and are
checked on construction:

* every occurrence of a pattern variable, on both sides, sits under the same
  number of lambdas (moving a term across a binder would change its de Bruijn
  indices);
* a pattern has no free de Bruijn index (its meaning would depend on the context).

Nothing here proves a rule: a rule is an assertion by the domain author.
:func:`typecheck` rejects rules that change the type of a program, and
:class:`faithful.lib.compression.BabbleCompressor` re-validates every program it
rewrites with a rule against the task's examples.
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

from . import ast

_VARIABLE = re.compile(r"^\?[A-Za-z_][A-Za-z0-9_]*$")

def is_variable(p: ast.Program) -> bool:
    """Whether ``p`` is a pattern variable (a ``?x`` leaf)."""
    return "primitive" in p and p["primitive"].startswith("?")

def variables(p: ast.Program, depth: int = 0, out: Optional[dict] = None) -> dict[str, set[int]]:
    """Pattern variables of ``p`` mapped to the binder depths at which they occur."""
    out = {} if out is None else out
    if "application" in p:
        for q in p["application"]: variables(q, depth, out)
    elif "abstraction" in p: variables(p["abstraction"], depth + 1, out)
    elif is_variable(p): out.setdefault(p["primitive"], set()).add(depth)
    return out

def symbols(p: ast.Program, out: Optional[set] = None) -> set[str]:
    """Primitive names mentioned by ``p`` (pattern variables and inventions excluded)."""
    out = set() if out is None else out
    if "application" in p:
        for q in p["application"]: symbols(q, out)
    elif "abstraction" in p: symbols(p["abstraction"], out)
    elif "primitive" in p and not is_variable(p): out.add(p["primitive"])
    return out

def _free_index(p: ast.Program, depth: int = 0) -> bool:
    if "application" in p: return any(_free_index(q, depth) for q in p["application"])
    if "abstraction" in p: return _free_index(p["abstraction"], depth + 1)
    return "index" in p and p["index"] >= depth

@dataclass(frozen=True)
class Rule:
    """``lhs`` rewrites to ``rhs``; ``bidirectional`` also allows the reverse."""
    name: str
    lhs: str
    rhs: str
    bidirectional: bool = False

    def __post_init__(self):
        if not self.name or not self.name.strip(): raise ValueError("A rule needs a name")
        try: left, right = self.patterns()
        except (ValueError, StopIteration) as e:
            raise ValueError(f"Rule {self.name!r}: cannot parse pattern: {e}") from None
        sides = [("left", left), ("right", right)] if self.bidirectional else [("left", left)]
        for side, p in sides:
            if is_variable(p): raise ValueError(f"Rule {self.name!r}: the {side} side is a bare pattern variable and would match every term")
        depths: dict[str, set[int]] = {}
        for p in (left, right):
            if _free_index(p): raise ValueError(f"Rule {self.name!r}: patterns must not contain free de Bruijn indices")
            for v, ds in variables(p).items():
                if not _VARIABLE.match(v): raise ValueError(f"Rule {self.name!r}: invalid pattern variable {v!r}")
                depths.setdefault(v, set()).update(ds)
        moved = sorted(v for v, ds in depths.items() if len(ds) > 1)
        if moved: raise ValueError(f"Rule {self.name!r}: {', '.join(moved)} occurs under different numbers of lambdas")
        lv, rv = set(variables(left)), set(variables(right))
        if rv - lv: raise ValueError(f"Rule {self.name!r}: {', '.join(sorted(rv - lv))} is not bound by the left side")
        if self.bidirectional and lv - rv:
            raise ValueError(f"Rule {self.name!r}: bidirectional but {', '.join(sorted(lv - rv))} is not bound by the right side")

    def patterns(self) -> tuple[ast.Program, ast.Program]:
        """Both sides as program ASTs whose ``?x`` leaves are pattern variables."""
        return ast.parse_program(self.lhs), ast.parse_program(self.rhs)

    def directed(self) -> list["Rule"]:
        """One-directional rules: the rule itself, plus its reverse when bidirectional."""
        if not self.bidirectional: return [self]
        return [Rule(self.name, self.lhs, self.rhs), Rule(self.name + "-rev", self.rhs, self.lhs)]

    def symbols(self) -> set[str]:
        left, right = self.patterns()
        return symbols(left) | symbols(right)

    @classmethod
    def parse(cls, text: str) -> "Rule":
        """``name: lhs => rhs`` or ``name: lhs <=> rhs`` (babble's rewrite-file line format)."""
        name, colon, body = text.partition(":")
        if not colon: raise ValueError(f"Missing ':' after the rule name in {text!r}")
        for arrow, both in (("<=>", True), ("=>", False)):
            if arrow in body:
                lhs, rhs = body.split(arrow, 1)
                return cls(name.strip(), lhs.strip(), rhs.strip(), both)
        raise ValueError(f"Missing '=>' or '<=>' in {text!r}")

    def __str__(self) -> str:
        return f"{self.name}: {self.lhs} {'<=>' if self.bidirectional else '=>'} {self.rhs}"

def parse_rules(text: str) -> list[Rule]:
    """One rule per line; blank lines and ``//`` comments are ignored."""
    rules = []
    for line in text.splitlines():
        line = line.split("//", 1)[0].strip()
        if line: rules.append(Rule.parse(line))
    return rules

def as_rules(rules: Iterable["Rule | str"]) -> list[Rule]:
    """Accept :class:`Rule` objects or ``name: lhs => rhs`` strings; names must be unique."""
    out = [r if isinstance(r, Rule) else Rule.parse(r) for r in rules]
    names = [r.name for r in out]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates: raise ValueError(f"Duplicate rule names: {', '.join(duplicates)}")
    return out

def check_symbols(rules: Sequence[Rule], names: Iterable[str]) -> None:
    """Every primitive a rule mentions must exist in the DSL (catches typos)."""
    known = set(names)
    for r in rules:
        unknown = sorted(r.symbols() - known)
        if unknown: raise ValueError(f"Rule {r.name!r} mentions unknown primitives: {', '.join(unknown)}")

# ---- typing ------------------------------------------------------------------------------

def _close(p: ast.Program, order: Sequence[str], depth: int = 0) -> ast.Program:
    """Replace pattern variables by de Bruijn indices of ``len(order)`` outer lambdas."""
    if "application" in p: return {"application": [_close(q, order, depth) for q in p["application"]]}
    if "abstraction" in p: return {"abstraction": _close(p["abstraction"], order, depth + 1)}
    if is_variable(p): return ast.index(depth + len(order) - 1 - order.index(p["primitive"]))
    return p

def typecheck(kernel, grammar: ast.Grammar, rule: Rule) -> ast.Type:
    """Check that rewriting with ``rule`` preserves types under ``grammar``.

    Both sides are closed over the pattern variables and typed by the kernel; the
    right side must be at least as general as the left one. Returns the type of the
    closed left side (``type(?x1) -> ... -> type(lhs)``). A pattern variable under a
    lambda is typed as a term that does not mention the bound variable, which is
    the same type it has when it does. Raises :class:`ValueError` otherwise."""
    from .kernel import KernelError
    left, right = rule.patterns()
    order = sorted(variables(left))
    close = lambda p: ast.abstractions(_close(p, order), len(order))
    try: lt = kernel.infer(grammar, close(left))
    except KernelError as e: raise ValueError(f"Rule {rule.name!r}: the left side is ill-typed: {e.message}") from None
    try: rt = kernel.infer(grammar, close(right))
    except KernelError as e: raise ValueError(f"Rule {rule.name!r}: the right side is ill-typed: {e.message}") from None
    def instance(general, specific):   # is `specific` an instance of `general`?
        try: return kernel.call("unify", left=general, right=_rigid(specific))["type"] == _rigid(specific)
        except KernelError: return False
    if not instance(rt, lt) or (rule.bidirectional and not instance(lt, rt)):
        raise ValueError(f"Rule {rule.name!r} does not preserve types: {ast.show_type(lt)} versus {ast.show_type(rt)}")
    return lt

def _rigid(t: ast.Type) -> ast.Type:
    """Freeze type variables as nullary constructors so unification cannot bind them."""
    if "var" in t: return ast.base(f"?rigid{t['var']}")
    return {"constructor": t["constructor"], "arguments": [_rigid(a) for a in t["arguments"]]}
