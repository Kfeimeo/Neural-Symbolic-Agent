"""babble backend: rewrite rules, the program encoding, the ``babble_core`` binding
and the equational compressor."""
import copy
import json
import pytest
from faithful.lib import (ast, Kernel, Domain, FunctionalDomain, Primitive, Rule, parse_rules, BabbleCompressor,
                          BabbleOptions, ExploreCompress, ECConfig, SearchConfig, DreamConfig, RecognitionConfig,
                          accounting, make_compressor)
from faithful.lib import babble, rules
from faithful.lib.domains.lists import PRIMITIVES, features, INT
from faithful.lib.ast import parse_program as P, show_program

babble_core = pytest.importorskip("babble_core", reason="build with `pip install ./bindings/babble_core`")

@pytest.fixture(scope="module")
def kernel():
    with Kernel() as k: yield k

COMMUTE = ["add-commute: (+ ?x ?y) => (+ ?y ?x)", "mul-commute: (* ?x ?y) => (* ?y ?x)"]

class Arithmetic(Domain):
    name, request, feature_dim = "arith", ast.arrow(INT, INT), 40
    primitives = [PRIMITIVES[n] for n in ("+", "-", "0", "1", "incr")] + [Primitive("*", ast.arrows(INT, INT, INT), lambda a, b: a * b)]
    rewrite_rules = COMMUTE
    def features(self, task): return features(task)

# x * (x + 1) + k, with both commutative operators written in either order.
SOURCES = ["(lambda (+ (* $0 (incr $0)) 1))", "(lambda (+ (incr 1) (* (incr $0) $0)))",
           "(lambda (+ (* $0 (incr $0)) (incr (incr 1))))", "(lambda (+ 0 (* (incr $0) $0)))",
           "(lambda (+ (incr (incr (incr 1))) (* $0 (incr $0))))", "(lambda (+ (* (incr $0) $0) (- 0 1)))"]

def corpus(domain):
    programs = [P(s) for s in SOURCES]
    tasks = [domain.unary_task(f"t{i}", [(x, domain.evaluate(p, [x])) for x in (-3, 0, 2, 5)]) for i, p in enumerate(programs)]
    return tasks, [ast.frontier(domain.request, [ast.entry(p)]) for p in programs]

# ---- rules --------------------------------------------------------------------------------

def test_rule_parsing_and_directions():
    r = Rule.parse("add-commute: (+ ?x ?y) => (+ ?y ?x)")
    assert (r.name, r.lhs, r.rhs, r.bidirectional) == ("add-commute", "(+ ?x ?y)", "(+ ?y ?x)", False)
    assert r.directed() == [r] and r.symbols() == {"+"} and Rule.parse(str(r)) == r
    both = Rule.parse("assoc: (+ (+ ?a ?b) ?c) <=> (+ ?a (+ ?b ?c))")
    assert [d.name for d in both.directed()] == ["assoc", "assoc-rev"] and both.directed()[1].lhs == "(+ ?a (+ ?b ?c))"
    text = "// comment\nflip: (flipH (flipH ?g)) => ?g   // involution\n\nrot: (rotate90 (rotate90 ?g)) => (rotate180 ?g)\n"
    assert [r.name for r in parse_rules(text)] == ["flip", "rot"]
    with pytest.raises(ValueError, match="Duplicate"): rules.as_rules([r, str(r)])

@pytest.mark.parametrize("name,lhs,rhs,both,message", [
    ("unbound", "(+ ?x ?y)", "(+ ?x ?z)", False, r"\?z is not bound"),
    ("binder", "(map (lambda ?f) ?xs)", "(g ?f ?xs)", False, r"\?f occurs under different numbers of lambdas"),
    ("bare", "?x", "(id ?x)", False, "bare pattern variable"),
    ("bare-reverse", "(id ?x)", "?x", True, "right side is a bare pattern variable"),
    ("free", "(f $0)", "(g $0)", False, "free de Bruijn"),
    ("drop", "(k ?x ?y)", "(j ?x)", True, r"\?y is not bound by the right side"),
    ("syntax", "(+ ?x", "?x", False, "cannot parse"),
])
def test_unsound_rule_shapes_are_rejected(name, lhs, rhs, both, message):
    with pytest.raises(ValueError, match=message): Rule(name, lhs, rhs, both)

def test_rule_typecheck(kernel):
    g = Arithmetic().grammar()
    t = rules.typecheck(kernel, g, Rule.parse(COMMUTE[0]))
    assert ast.show_type(t) == "(int -> (int -> int))"
    assert rules.typecheck(kernel, g, Rule("under-lambda", "((lambda (+ $0 ?k)) ?x)", "((lambda (+ ?k $0)) ?x)"))
    with pytest.raises(ValueError, match="left side is ill-typed"): rules.typecheck(kernel, g, Rule("bad", "(incr incr)", "1"))
    with pytest.raises(ValueError, match="does not preserve types"): rules.typecheck(kernel, g, Rule("retype", "(incr ?x)", "incr"))
    # ?x is an int on the left; the right side would force any type to be an int, never the reverse
    lists = [PRIMITIVES[n] for n in ("map", "cdr", "reverse", "incr")]
    gl = ast.grammar(p.production() for p in lists)
    assert rules.typecheck(kernel, gl, Rule("rev-rev", "(reverse (reverse ?xs))", "?xs"))
    with pytest.raises(ValueError, match="does not preserve types"):
        rules.typecheck(kernel, gl, Rule("specialise", "(cdr ?xs)", "(map incr ?xs)"))

def test_domain_carries_rules():
    d = Arithmetic()
    assert d.rewrite_rules == [Rule.parse(r) for r in COMMUTE]
    class Typo(Arithmetic):
        rewrite_rules = ["oops: (plus ?x ?y) => (plus ?y ?x)"]
    with pytest.raises(ValueError, match="unknown primitives: plus"): Typo()
    f = FunctionalDomain("f", d.request, d.primitives, 40, features, rewrite_rules=COMMUTE[:1])
    assert [r.name for r in f.rewrite_rules] == ["add-commute"]
    class Plain(Arithmetic):
        rewrite_rules = ()
    assert Plain().rewrite_rules == []

# ---- representation ------------------------------------------------------------------------

@pytest.mark.parametrize("text,encoded", [
    ("(lambda (map (lambda (+ $0 1)) $0))", "(lambda (map (lambda (+ $0 1)) $0))"),
    ("(lambda ($0 (+ 1) (lambda $0)))", "(lambda (@ (@ $0 (+ 1)) (lambda $0)))"),
    ("((lambda $0) 1)", "(@ (lambda $0) 1)"),
    ("(#(lambda (+ $0 1)) (l3 lambda))", "(f2_ (p1_ p0_))"),     # invention and reserved names are opaque
    ("(lambda (weird$name $0))", "(lambda (p0_ $0))"),
])
def test_encoding_roundtrip(text, encoded):
    atoms = babble.Atoms(); p = P(text)
    assert babble.encode(p, atoms) == encoded
    assert babble.decode(encoded, atoms) == p

def test_rule_patterns_share_the_program_encoding():
    atoms = babble.Atoms()
    assert babble.encode_rules(["c: (+ ?x ?y) <=> (+ ?y ?x)", "app: (map (lambda (?f $0)) ?xs) => (map (lambda (g (?f $0))) ?xs)"], atoms) == [
        ("c", "(+ ?x ?y)", "(+ ?y ?x)"), ("c-rev", "(+ ?y ?x)", "(+ ?x ?y)"),
        ("app", "(map (lambda (@ ?f $0)) ?xs)", "(map (lambda (g (@ ?f $0))) ?xs)")]
    with pytest.raises(ValueError, match="Unknown symbol"): babble.decode("(nope 1)", atoms)
    with pytest.raises(ValueError, match="undefined library"): babble.decode("(@ l7 1)", atoms)

def test_eta_expansion_of_under_applied_inventions():
    f = ast.invented(P("(lambda (lambda (+ $0 $1)))")); arities = {ast.program_key(f): 2}
    A, I, L = ast.application, ast.index, ast.abstraction
    assert babble.eta_expand(A(f, I(0), I(1)), arities) == A(f, I(0), I(1))
    assert babble.eta_expand(L(A(P("map"), A(f, I(0)), I(0))), arities) == L(A(P("map"), L(A(f, I(1), I(0))), I(0)))
    assert babble.eta_expand(f, arities) == L(L(A(f, I(1), I(0))))
    assert babble.shift(P("(lambda ($0 $1 $2))"), 3) == P("(lambda ($0 $4 $5))")

# ---- binding --------------------------------------------------------------------------------

def test_binding_reports_version_and_errors():
    assert babble.backend_version() == babble_core.__version__ and len(babble.backend_revision()) == 40
    with pytest.raises(ValueError, match="cannot parse program"): babble_core.compress([["(a"]])
    with pytest.raises(ValueError, match="unbound var"): babble_core.compress([["(a b)"]], [("bad", "(a ?x)", "(b ?y)")])
    with pytest.raises(ValueError, match="group 1 is empty"): babble_core.compress([["a"], []])
    with pytest.raises(ValueError, match="positive"): babble_core.compress([["a"]], lps=0)

def test_binding_learns_and_rewrites():
    raw = json.loads(babble_core.compress([[f"(cons {i} (cons {i} (cons {i} empty)))"] for i in range(4)]))
    (lib,) = raw["libs"]
    assert lib["body"] == "(lambda (cons $0 (cons $0 (cons $0 empty))))"
    assert raw["programs"] == [f"(@ {lib['name']} {i})" for i in range(4)] and raw["final_cost"] < raw["initial_cost"]
    assert raw["statistics"]["libs_chosen"] == 1

def test_wrapper_rewrites_are_beta_equivalent(kernel):
    """Free variables and holes under binders: babble passes the free variables of a
    pattern as arguments; upstream passed them in the wrong position."""
    programs = [P(f"(map (lambda (+ (* $0 $0) {k})) (cdr (reverse $0)))") for k in "01"] * 3 + \
               [P(f"(map (lambda (+ $1 (* $0 {k}))) (cdr (reverse $1)))") for k in "01"] * 3
    result = babble.compress(programs, options=BabbleOptions(lps=2))
    assert result.abstractions and result.compression_ratio > 1
    assert any(p != q for p, q in zip(programs, result.rewritten))
    for p, q in zip(programs, result.rewritten):
        assert kernel.beta(p) == kernel.beta(q)
    for a in result.abstractions:
        assert "invented" in a.program and a.arity >= 1 and a.name == f"l{a.id}"

def test_groups_return_one_representative_each(kernel):
    left, right = "(lambda (+ (* $0 (incr $0)) {}))", "(lambda (+ {} (* (incr $0) $0)))"
    groups = [[P(left.format(k)), P(right.format(k))] for k in ("0", "1", "(incr 1)", "(incr (incr 1))", "(- 0 1)", "(- 1 1)")]
    result = babble.compress(groups)
    assert len(result.rewritten) == len(groups) and len(result.abstractions) == 1
    for group, q in zip(groups, result.rewritten):
        assert kernel.beta(q) in [kernel.beta(p) for p in group]
    with pytest.raises(ValueError, match="Empty program group"): babble.compress([[]])

# ---- compressor -------------------------------------------------------------------------------

def run(kernel, compressor, domain=None, bind=True):
    domain = domain or Arithmetic()
    tasks, frontiers = corpus(domain)
    if bind: compressor.bind(domain, tasks)
    before = ast.digest(frontiers)
    result = compressor.compress(kernel, domain.grammar(), frontiers)
    assert ast.digest(frontiers) == before                                   # inputs are not mutated
    for task, f in zip(tasks, result.frontiers):                             # every frontier still solves its task
        assert f["entries"] and all(domain.solves(task, e["program"], kernel) for e in f["entries"])
    for inv in result.inventions:                                            # inventions are typed productions
        assert kernel.infer(result.grammar, inv["program"]) == inv["type"]
    return result, accounting(kernel, result.grammar, result.frontiers)["mdl"]

def test_equations_find_what_syntax_cannot(kernel):
    syntactic, start = run(kernel, BabbleCompressor(rules=()))     # nothing learned; weights are still refitted
    assert syntactic.accepted == 0 and syntactic.inventions == []
    assert syntactic.statistics["attempts"][0]["rejection"] == "no compressive abstraction"
    equational, mdl_equational = run(kernel, BabbleCompressor(gate="mdl"))
    assert equational.accepted == 1 and mdl_equational < start - 20
    first = equational.statistics["attempts"][0]["rewrites"]
    assert first["beta"] == 2 and first["verified"] == 4 and first["refuted"] == first["unscorable"] == 0
    assert equational.statistics["verification"] == "domain" and len(equational.statistics["rules"]) == 2
    assert equational.history[0]["after"] > equational.history[0]["before"]
    used = [e["program"] for f in equational.frontiers for e in f["entries"]]
    assert all(equational.inventions[0]["program"] == p["abstraction"]["application"][0]["application"][0] for p in used)

def test_equational_rewrites_need_validation(kernel):
    """Without a domain or a ``verify`` callback only β-equivalent rewrites are taken."""
    result, _ = run(kernel, BabbleCompressor(rules=COMMUTE), bind=False)
    counts = result.statistics["attempts"][0]["rewrites"]
    assert counts["beta"] == 2 and counts["unverifiable"] == 4 and counts["verified"] == 0
    assert result.statistics["verification"] == "none"
    tasks, frontiers = corpus(Arithmetic())
    kept = [f["entries"][0]["program"] for f in result.frontiers]
    assert sum(p == f["entries"][0]["program"] for p, f in zip(kept, frontiers)) == 4
    calls = []
    def verify(index, program, k):
        calls.append(index); return Arithmetic().solves(tasks[index], program, k)
    checked, _ = run(kernel, BabbleCompressor(rules=COMMUTE, verify=verify), bind=False)
    assert checked.statistics["attempts"][0]["rewrites"]["verified"] == 4 and sorted(set(calls)) == [1, 3, 4, 5]
    assert checked.statistics["verification"] == "callback"

def test_a_false_rule_cannot_corrupt_a_frontier(kernel):
    class Wrong(Arithmetic):
        rewrite_rules = COMMUTE + ["sub-commute: (- ?x ?y) => (- ?y ?x)", "incr-is-identity: (incr ?x) => ?x"]
    result, _ = run(kernel, BabbleCompressor(), domain=Wrong())    # `run` asserts every entry still solves its task
    counts = [a["rewrites"] for a in result.statistics["attempts"] if "rewrites" in a]
    assert counts and sum(c["refuted"] for c in counts) > 0

def test_rules_must_be_well_typed(kernel):
    with pytest.raises(ValueError, match="does not preserve types"):
        run(kernel, BabbleCompressor(rules=["retype: (incr ?x) => incr"]))
    unchecked, _ = run(kernel, BabbleCompressor(rules=["retype: (incr ?x) => incr"], check_rule_types=False))
    assert all(a["rewrites"]["verified"] == 0 for a in unchecked.statistics["attempts"] if "rewrites" in a)

def test_stripped_request_lambdas_and_frontier_handling(kernel):
    domain = Arithmetic(); tasks, frontiers = corpus(domain)
    frontiers = [ast.frontier(domain.request, f["entries"] + [ast.entry(P(SOURCES[i].replace("(+ ", "(+ 0 (+ ", 1)[:-1] + "))"))])
                 for i, f in enumerate(frontiers)] + [ast.frontier(domain.request)]      # second entries, one unsolved task
    tasks = tasks + [domain.unary_task("unsolved", [(0, 99)])]
    for strip in (False, True):
        c = BabbleCompressor(strip_request_lambdas=strip, options=BabbleOptions(lps=2)); c.bind(domain, tasks)
        result = c.compress(kernel, domain.grammar(), frontiers)
        assert result.frontiers[-1]["entries"] == [] and len(result.frontiers) == len(frontiers)
        for task, f in zip(tasks[:-1], result.frontiers[:-1]):
            assert f["entries"] and all(domain.solves(task, e["program"], kernel) for e in f["entries"])
        assert result.accepted >= 1
    c = BabbleCompressor(); c.bind(domain, tasks[:2])
    with pytest.raises(ValueError, match="bound to 2 tasks"): c.compress(kernel, domain.grammar(), frontiers)

def test_compressor_registry_and_no_frontiers(kernel):
    assert isinstance(make_compressor("babble", iterations=1), BabbleCompressor)
    with pytest.raises(ValueError): BabbleCompressor(gate="maybe")
    d = Arithmetic(); empty = [ast.frontier(d.request)]
    assert BabbleCompressor().compress(kernel, d.grammar(), empty).statistics["skipped"] == "no solved frontiers"

def test_explore_compress_uses_domain_rules(kernel):
    domain = Arithmetic(); tasks, _ = corpus(domain)
    config = ECConfig(rounds=1, seed=3, search=SearchConfig(limit=4000, top_k=2, max_size=7),
                      dream=DreamConfig(enabled=False), recognition=RecognitionConfig(enabled=False))
    ec = ExploreCompress(domain, kernel, BabbleCompressor(iterations=2), config)
    (record,) = ec.run(tasks)
    stats = record.compression["statistics"]
    assert stats["backend"] == "babble" and stats["verification"] == "domain" and len(stats["rules"]) == 2
    for task, f in zip(tasks, record.frontiers):
        assert all(domain.solves(task, e["program"], kernel) for e in f["entries"])
