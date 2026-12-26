"""Python wrapper around ``babble_core``, the binding for babble (Cao et al., POPL 2023).

Like :mod:`faithful.lib.stitch`, this module is *only* about the backend: turning
protocol v1 programs and :class:`~faithful.lib.rules.Rule` patterns into babble
s-expressions and back, exposing the backend options, and returning learned
library functions as ``invented`` ASTs. Typing, validation of equational rewrites
and MDL acceptance belong to :class:`faithful.lib.compression.BabbleCompressor`.

Program representation
    The kernel's programs are curried: ``((+ a) b)``. They are sent to babble in
    *spine* form, a primitive or invention applied to all the arguments it has::

        (lambda (map (lambda (+ $0 1)) $0))  ->  (lambda (map (lambda (+ $0 1)) $0))
        ((+ a) b)                           ->  (+ a b)          one node, two children
        ($1 a)                              ->  (@ $1 a)         computed function: explicit application
        ((lambda b) a)                      ->  (@ (lambda b) a)

    A pattern variable of babble's anti-unification therefore always stands for a
    complete argument, never for a partial application such as ``(+ a)``, so the
    library functions it proposes apply to η-long arguments. Rules are written in
    the same shape, ``(+ ?x ?y) => (+ ?y ?x)``.

``babble_core`` is built from ``bindings/babble_core`` (``pip install ./bindings/babble_core``).
"""
from __future__ import annotations
import copy
import json
import re
from dataclasses import dataclass, field, fields
from typing import Iterable, Optional, Sequence

from . import ast
from .rules import Rule, as_rules, is_variable

def backend():
    """The ``babble_core`` extension module (raises ImportError with install advice)."""
    try:
        import babble_core
    except ImportError as e:
        raise ImportError("babble_core is not installed; build it with `pip install ./bindings/babble_core` "
                          "(needs a Rust toolchain)") from e
    return babble_core

def backend_version() -> Optional[str]:
    try: return backend().__version__
    except ImportError: return None

def backend_revision() -> Optional[str]:
    """Git revision of babble the installed extension was built against."""
    try: return backend().BABBLE_REVISION
    except ImportError: return None

# ---- options -----------------------------------------------------------------------

@dataclass
class BabbleOptions:
    """Options of one babble round.

    ``lps``
        Library functions selected per round ("libs per selection"). The beam search
        chooses that many jointly; cost grows quickly with it.
    ``beam_size`` / ``inter_beam``
        Library selections kept per e-class, and while combining the children of
        one node (defaults to ``beam_size``).
    ``max_arity``
        Largest number of holes in a pattern; ``None`` is unbounded. Free variables
        of the pattern become additional parameters and are not counted.
    ``learn_constants``
        Also propose patterns without holes.
    ``dsr_iter_limit``
        Equality-saturation iterations with the domain rewrite rules. Three is
        babble's own setting; rules that grow terms make the e-graph explode.
    ``lib_iter_limit``
        Iterations of applying the candidate library rewrites.
    ``node_limit`` / ``time_limit``
        Bounds (e-nodes, seconds) on each saturation phase.
    """
    beam_size: int = 400
    inter_beam: Optional[int] = None
    lps: int = 1
    max_arity: Optional[int] = None
    learn_constants: bool = False
    dsr_iter_limit: int = 3
    lib_iter_limit: int = 1
    node_limit: int = 1_000_000
    time_limit: float = 60.

    def kwargs(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

# ---- program <-> s-expression ---------------------------------------------------------

_SAFE = re.compile(r"^[A-Za-z0-9_+\-*/<>=!.:%^&|~']+$")
_RESERVED = re.compile(r"^(lambda|list|lib|l\d+|[pf]\d+_)$")
_LIB = re.compile(r"^l(\d+)$")

class Atoms:
    """Bijection between leaves (primitives, existing inventions) and babble symbols.

    A primitive keeps its own name when that is a plain symbol; anything else, and
    every invention, gets an opaque ``p<i>_`` / ``f<i>_`` symbol. Inventions are
    opaque to babble: rules do not see inside them."""
    def __init__(self):
        self.by_key: dict[str, str] = {}
        self.programs: dict[str, ast.Program] = {}

    def symbol(self, p: ast.Program) -> str:
        key = ast.program_key(p)
        if key in self.by_key: return self.by_key[key]
        if "primitive" in p and _SAFE.match(p["primitive"]) and not _RESERVED.match(p["primitive"]):
            name = p["primitive"]
        else:
            name = f"{'f' if 'invented' in p else 'p'}{len(self.programs)}_"
        self.by_key[key] = name; self.programs[name] = copy.deepcopy(p)
        return name

    def program(self, symbol: str) -> ast.Program:
        if symbol not in self.programs: raise ValueError(f"Unknown symbol {symbol!r} in a babble expression")
        return copy.deepcopy(self.programs[symbol])

def encode(p: ast.Program, atoms: Atoms) -> str:
    """Spine-form s-expression of a program (or of a rule pattern with ``?x`` leaves)."""
    args = []
    while "application" in p:
        p, x = p["application"]; args.append(x)
    args = [encode(x, atoms) for x in reversed(args)]
    if "abstraction" in p: head, symbol = "(lambda " + encode(p["abstraction"], atoms) + ")", False
    elif "index" in p: head, symbol = f"${p['index']}", False
    elif is_variable(p): head, symbol = p["primitive"], False
    else: head, symbol = atoms.symbol(p), True
    if not args: return head
    if symbol: return "(" + " ".join([head, *args]) + ")"
    for x in args: head = f"(@ {head} {x})"
    return head

def _tokens(text: str) -> list[str]:
    return re.findall(r"\(|\)|[^\s()]+", text)

def decode(text: str, atoms: Atoms, libs: Optional[dict[int, ast.Program]] = None) -> ast.Program:
    """Inverse of :func:`encode`. ``libs`` maps a library id to its ``invented`` AST
    and resolves the ``l<i>`` references babble writes."""
    tokens = iter(_tokens(text))
    def leaf(token: str) -> ast.Program:
        if token.startswith("$") and token[1:].isdigit(): return ast.index(int(token[1:]))
        m = _LIB.match(token)
        if m:
            if libs is None or int(m.group(1)) not in libs: raise ValueError(f"Reference to undefined library function {token}")
            return copy.deepcopy(libs[int(m.group(1))])
        return atoms.program(token)
    def read(token: str) -> ast.Program:
        if token == ")": raise ValueError("Unexpected ')'")
        if token != "(": return leaf(token)
        head = next(tokens)
        if head == "lambda":
            items = [ast.abstraction(read(next(tokens)))]
        elif head == "@":
            items = []
        else:
            items = [read(head)] if head == "(" else [leaf(head)]
        for t in tokens:
            if t == ")": break
            items.append(read(t))
        else: raise ValueError("Unclosed expression")
        if head == "lambda" and len(items) != 1: raise ValueError("Malformed lambda")
        if head == "@" and len(items) != 2: raise ValueError("Malformed application")
        return ast.application(items[0], *items[1:])
    try:
        result = read(next(tokens))
    except StopIteration:
        raise ValueError(f"Truncated expression {text!r}") from None
    if next(tokens, None) is not None: raise ValueError(f"Trailing tokens in {text!r}")
    return result

def shift(p: ast.Program, by: int, cutoff: int = 0) -> ast.Program:
    """Add ``by`` to the free de Bruijn indices of ``p`` (those ``>= cutoff``)."""
    if "application" in p: return {"application": [shift(q, by, cutoff) for q in p["application"]]}
    if "abstraction" in p: return {"abstraction": shift(p["abstraction"], by, cutoff + 1)}
    if "index" in p and p["index"] >= cutoff: return ast.index(p["index"] + by)
    return p

def eta_expand(p: ast.Program, arities: dict[str, int]) -> ast.Program:
    """Saturate under-applied inventions: ``(f a)`` with ``f`` of arity 2 becomes
    ``(lambda (f a $0))``. ``arities`` maps :func:`ast.program_key` of an invention to
    the arity of its type; other heads are left alone.

    babble may choose a pattern rooted at a lambda, and then calls the library
    function with that lambda's variable missing. The kernel's grammar is over
    η-long programs, where a function-typed argument is always a lambda."""
    args = []
    while "application" in p:
        p, x = p["application"]; args.append(eta_expand(x, arities))
    args.reverse()
    if "abstraction" in p: head = ast.abstraction(eta_expand(p["abstraction"], arities))
    else: head = p
    missing = arities.get(ast.program_key(p), 0) - len(args) if "invented" in p else 0
    if missing <= 0: return ast.application(head, *args)
    body = ast.application(head, *(shift(x, missing) for x in args), *(ast.index(i) for i in reversed(range(missing))))
    return ast.abstractions(body, missing)

def encode_rules(rules: Iterable[Rule | str], atoms: Atoms) -> list[tuple[str, str, str]]:
    """``(name, lhs, rhs)`` triples for the backend; bidirectional rules become two."""
    out = []
    for rule in as_rules(rules):
        for r in rule.directed():
            left, right = r.patterns()
            out.append((r.name, encode(left, atoms), encode(right, atoms)))
    return out

# ---- results --------------------------------------------------------------------------

@dataclass
class Abstraction:
    """A library function learned by babble."""
    id: int
    name: str                  # babble's name, ``l<id>``
    body: str                  # babble's definition, e.g. ``(lambda (cons $0 (cons $0 empty)))``
    program: ast.Program       # ``{"invented": ...}``; closed, nested library functions inlined as inventions
    arity: int                 # leading lambdas of the definition
    depends_on: tuple[int, ...] = ()

@dataclass
class BabbleResult:
    abstractions: list[Abstraction]      # in dependency order: a function comes after those it uses
    rewritten: list[ast.Program]         # one program per input group, in order
    initial_cost: int                    # babble's AST size of the input (smallest member per group)
    final_cost: int                      # AST size of the output including library definitions
    statistics: dict = field(default_factory=dict)
    json: dict = field(default_factory=dict)

    @property
    def compression_ratio(self) -> float:
        return self.initial_cost / self.final_cost if self.final_cost else float("inf")

def _leading_lambdas(p: ast.Program) -> int:
    n = 0
    while "abstraction" in p: p, n = p["abstraction"], n + 1
    return n

def _resolve(libs: list[dict], atoms: Atoms) -> list[Abstraction]:
    bodies = {lib["id"]: lib["body"] for lib in libs}
    uses = {i: tuple(dict.fromkeys(int(m.group(1)) for m in map(_LIB.match, _tokens(body)) if m)) for i, body in bodies.items()}
    done: dict[int, ast.Program] = {}; order: list[Abstraction] = []; visiting: set[int] = set()
    def visit(i: int) -> None:
        if i in done: return
        if i not in bodies: raise ValueError(f"babble referenced an undefined library function l{i}")
        if i in visiting: raise ValueError(f"babble returned mutually recursive library functions (l{i})")
        visiting.add(i)
        for j in uses[i]: visit(j)
        visiting.discard(i)
        body = decode(bodies[i], atoms, done)
        done[i] = ast.invented(body)
        order.append(Abstraction(i, f"l{i}", bodies[i], done[i], _leading_lambdas(body), uses[i]))
    for i in bodies: visit(i)
    return order

def compress(programs: Sequence[ast.Program] | Sequence[Sequence[ast.Program]], rules: Iterable[Rule | str] = (),
             options: Optional[BabbleOptions] = None, *, atoms: Optional[Atoms] = None) -> BabbleResult:
    """Run one round of babble.

    ``programs`` is a list of programs, or a list of *groups* of programs. The
    members of a group are asserted equal — they are merged into one e-class before
    saturation — and babble returns the cheapest representative of each group. Use
    groups only for programs that really are interchangeable; merging two programs
    that merely agree on some examples makes every consequence of that equality
    available to the rewriter.

    Programs may have free de Bruijn indices; a library function that needs them
    receives them as trailing parameters."""
    atoms = atoms or Atoms()
    groups = [[p] if isinstance(p, dict) else list(p) for p in programs]
    if not groups: raise ValueError("No programs to compress")
    if any(not g for g in groups): raise ValueError("Empty program group")
    encoded = [[encode(p, atoms) for p in g] for g in groups]
    rewrites = encode_rules(rules, atoms)
    raw = json.loads(backend().compress(encoded, rewrites, **(options or BabbleOptions()).kwargs()))
    abstractions = _resolve(raw["libs"], atoms)
    libs = {a.id: a.program for a in abstractions}
    rewritten = [decode(text, atoms, libs) for text in raw["programs"]]
    return BabbleResult(abstractions, rewritten, raw["initial_cost"], raw["final_cost"], raw["statistics"], raw)
