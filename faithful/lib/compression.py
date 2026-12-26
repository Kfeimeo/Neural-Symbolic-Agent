"""Compression backends behind one interface.

``compress(kernel, grammar, frontiers)`` returns a :class:`CompressionResult`
whose ``grammar`` and ``frontiers`` plug straight back into the driver. Unsolved
(empty) frontiers are passed through untouched; inputs are never mutated.

* :class:`OriginalCompressor` — the frozen Haskell ``compress`` (explicit finite
  version sets, DreamCoder MDL objective).
* :class:`VersionSpaceCompressor` — the shared version-table port (``vs_compress``),
  needs the ``versionspace`` kernel target (the default).
* :class:`StitchCompressor` — Stitch proposes abstractions through the Rust
  backend; typing, rewriting and acceptance are configurable (see its docstring).
* :class:`BabbleCompressor` — babble learns abstractions modulo the domain's
  rewrite rules (:attr:`faithful.lib.domain.Domain.rewrite_rules`); every rewrite
  that is not a β-equivalence is re-validated against the task.
"""
from __future__ import annotations
import copy
from dataclasses import dataclass, field
from typing import Optional, Sequence

from . import ast
from .kernel import Kernel, KernelError
from . import stitch as stitch_api
from . import babble as babble_api
from . import rules as rules_api

@dataclass
class CompressionResult:
    grammar: ast.Grammar
    frontiers: list[ast.Frontier]
    inventions: list[dict]            # new productions {program,type,log_weight}
    history: list[dict]               # per accepted step: before/after objective, invention
    statistics: dict = field(default_factory=dict)

    @property
    def accepted(self) -> int:
        return len(self.inventions)

def new_productions(before: ast.Grammar, after: ast.Grammar) -> list[dict]:
    old = {ast.program_key(p["program"]) for p in before["productions"]}
    return [p for p in after["productions"] if ast.program_key(p["program"]) not in old]

def accounting(kernel: Kernel, grammar: ast.Grammar, frontiers: Sequence[ast.Frontier]) -> dict:
    """DreamCoder MDL terms: library cost + corpus cost (negative log marginals)."""
    marginals = kernel.map(lambda k, f: k.call("frontier", grammar=grammar, frontier=f)["log_marginal"], [f for f in frontiers if f["entries"]])
    library = len(grammar["productions"]) + .001 * sum(ast.leaves(p["program"].get("invented", p["program"])) for p in grammar["productions"])
    return dict(mdl=library - sum(marginals), library_cost=library, corpus_cost=-sum(marginals))

class Compressor:
    name = "abstract"
    def bind(self, domain, tasks) -> None:
        """Called by the driver before each ``compress`` with the domain and the tasks,
        one per frontier and in the same order. Backends that only need the grammar
        and the frontiers ignore it."""
    def compress(self, kernel: Kernel, grammar: ast.Grammar, frontiers: Sequence[ast.Frontier]) -> CompressionResult:
        solved = [copy.deepcopy(f) for f in frontiers if f["entries"]]
        if not solved:
            return CompressionResult(copy.deepcopy(grammar), [copy.deepcopy(f) for f in frontiers], [], [], {"backend": self.name, "skipped": "no solved frontiers"})
        result = self._compress(kernel, copy.deepcopy(grammar), solved)
        rewritten = iter(result.frontiers)
        result.frontiers = [next(rewritten) if f["entries"] else copy.deepcopy(f) for f in frontiers]
        result.statistics.setdefault("backend", self.name)
        result.statistics["input_sha256"] = ast.digest(dict(grammar=grammar, frontiers=list(frontiers)))
        return result
    def _compress(self, kernel, grammar, frontiers) -> CompressionResult:
        raise NotImplementedError

class OriginalCompressor(Compressor):
    name = "original"
    def __init__(self, arity: int = 1, iterations: int = 3, pseudo_counts: float = 1., aic: float = 1., structure_penalty: float = .001):
        self.arity, self.iterations = arity, iterations
        self.pseudo_counts, self.aic, self.structure_penalty = pseudo_counts, aic, structure_penalty
    def _compress(self, kernel, grammar, frontiers):
        r = kernel.call("compress", grammar=grammar, frontiers=frontiers, arity=self.arity, iterations=self.iterations,
                        pseudo_counts=self.pseudo_counts, aic=self.aic, structure_penalty=self.structure_penalty)
        return CompressionResult(r["grammar"], r["frontiers"], new_productions(grammar, r["grammar"]), r["history"])

class VersionSpaceCompressor(Compressor):
    """Options are the reference's: ``arity``, ``top_k``, ``top_i``, ``beam_size``,
    ``inline``, ``likelihood`` ('ocaml' selects the reference normaliser), ``trace``."""
    name = "versionspace"
    def __init__(self, iterations: int = 3, arity: int = 1, **options):
        self.iterations, self.options = iterations, dict(arity=arity, **options)
    def _compress(self, kernel, grammar, frontiers):
        if not kernel.supports("vs_compress"):
            raise KernelError("vs_compress needs the 'versionspace' kernel target", "vs_compress")
        r = kernel.call("vs_compress", grammar=grammar, frontiers=frontiers, iterations=self.iterations, **self.options)
        return CompressionResult(r["grammar"], r["frontiers"], new_productions(grammar, r["grammar"]), r["history"],
                                 {"options": self.options, "final_step": r["final_step"]})

class NoCompression(Compressor):
    name = "none"
    def _compress(self, kernel, grammar, frontiers):
        return CompressionResult(grammar, frontiers, [], [])

# ---- Stitch ----------------------------------------------------------------------------------

def _uniform_with(grammar: ast.Grammar, invention: ast.Program, type: ast.Type) -> ast.Grammar:
    """Bridge semantics: all weights reset to 0 before refitting with the new production."""
    productions = [dict(p, log_weight=0.) for p in grammar["productions"]] + [ast.production(invention, type, 0.)]
    return ast.grammar(productions, 0.)

class StitchCompressor(Compressor):
    """Abstraction learning with the ``stitch_core`` backend.

    ``mode``
        ``"iterative"`` (default): one backend call per accepted abstraction on the
        current programs, so every option below applies step by step.
        ``"batch"``: one backend call with ``iterations`` steps; all abstractions
        are taken in Stitch's order (``gate`` must be ``"none"``).
    ``rewrite``
        ``"auto"`` (default): use the backend's rewritten programs when every one
        is β-equivalent to its original and scorable under the new grammar, else
        fall back to ``"kernel"`` for that abstraction.
        ``"stitch"``: always use the backend's rewrites; entries failing the check
        keep their original program (counted in ``rewrite_fallbacks``).
        ``"kernel"``: Haskell inverse-β rewriting through ``compression_trial``
        (the frozen study's protocol); always η-long and typed.
        Note: Stitch's own ``eta_long`` flag yields lambda-rooted abstractions used
        as bare arguments, which the kernel's η-long grammar rejects; leave it off.
    ``gate``
        ``"none"``: accept every well-typed abstraction. ``"mdl"``: accept only if
        the DreamCoder MDL objective improves; stop at the first rejection.
    ``options``
        :class:`faithful.lib.stitch.StitchOptions`; costs default to Stitch's own and
        ``no_curried_metavars`` defaults to ``True`` (see ``__init__``).
        Use ``StitchOptions(**LEAF_COST)`` for the frozen study's leaf-only cost.
    ``strip_request_lambdas``
        Send Stitch program bodies with the request's outer lambdas removed (inputs
        are free ``$i``), so abstractions are closed DreamCoder inventions rather
        than wrappers around the η-long scaffolding. ``False`` reproduces the frozen
        study's encoding.
    """
    name = "stitch"
    def __init__(self, iterations: int = 3, options: Optional[stitch_api.StitchOptions] = None, *, mode: str = "iterative",
                 rewrite: str = "auto", gate: str = "none", epsilon: float = 1e-10, inline_inventions: bool = False,
                 strip_request_lambdas: bool = True):
        if mode not in ("iterative", "batch") or rewrite not in ("auto", "stitch", "kernel") or gate not in ("none", "mdl"):
            raise ValueError("mode in {iterative,batch}, rewrite in {auto,stitch,kernel}, gate in {none,mdl}")
        if mode == "batch" and gate != "none": raise ValueError("batch mode cannot gate per abstraction")
        self.options = copy.copy(options) if options else stitch_api.StitchOptions()
        if self.options.no_curried_metavars is None:
            # Kernel programs are η-long: function-typed arguments are always lambdas,
            # so a metavariable in function position (``(lam (#0 $0))``) only abstracts
            # scaffolding the kernel restores. Stitch documents this flag for η-long corpora.
            self.options.no_curried_metavars = True
        self.iterations = iterations
        self.mode, self.rewrite, self.gate, self.epsilon, self.inline = mode, rewrite, gate, epsilon, inline_inventions
        self.strip = strip_request_lambdas

    # -- helpers
    def _flatten(self, frontiers):
        """Programs for Stitch, their task ids, frontier slots and stripped lambda counts.

        With ``strip_request_lambdas`` the outer lambdas introduced by an arrow
        request are removed (inputs become free ``$i``). Otherwise Stitch's cost
        model rewards abstracting ``(lambda (f … $0))`` into a partial application
        that the kernel's η-long form immediately undoes, proposing the same
        wrapper forever."""
        programs, tasks, slots, wraps = [], [], [], []
        for i, f in enumerate(frontiers):
            n = ast.arity(f["request"]) if self.strip else 0
            for j, e in enumerate(f["entries"]):
                p, k = e["program"], 0
                while k < n and "abstraction" in p: p, k = p["abstraction"], k + 1
                programs.append(p); tasks.append(i); slots.append((i, j)); wraps.append(k)
        return programs, tasks, slots, wraps

    @staticmethod
    def _wrap(rows, wraps):
        return [ast.abstractions(p, n) for p, n in zip(rows, wraps)] if rows is not None else None

    @staticmethod
    def _typed(kernel, grammar, invention):
        """Principal type of the invention under the DreamCoder grammar, or ``None``."""
        try: return kernel.infer(grammar, invention)
        except KernelError: return None

    def _apply_stitch_rewrite(self, kernel, grammar, frontiers, invention, type, rewritten_programs, slots):
        g2 = _uniform_with(grammar, invention, type)
        fs = copy.deepcopy(frontiers); fallbacks = 0
        def check(k, job):   # independent per program: beta-equivalence, then well-typed under g2
            (i, j), q = job
            try:
                return k.beta(fs[i]["entries"][j]["program"]) == k.beta(q) and k.score(g2, fs[i]["request"], q) is not None
            except KernelError: return False
        for ((i, j), q), ok in zip(zip(slots, rewritten_programs), kernel.map(check, list(zip(slots, rewritten_programs)))):
            if ok: fs[i]["entries"][j]["program"] = q
            else: fallbacks += 1
        return g2, fs, fallbacks

    def _trial(self, kernel, grammar, frontiers, invention, type, rewritten_programs, slots):
        """Returns (fitted grammar, rewritten frontiers, objective, statistics)."""
        if self.rewrite != "kernel":
            g2, fs, fallbacks = self._apply_stitch_rewrite(kernel, grammar, frontiers, invention, type, rewritten_programs, slots)
            if fallbacks == 0 or self.rewrite == "stitch":
                fit = kernel.call("compression_objective", grammar=g2, frontiers=fs)
                return fit["grammar"], fs, fit["objective"], {"rewrite": "stitch", "rewrite_fallbacks": fallbacks}
        t = kernel.call("compression_trial", grammar=grammar, frontiers=frontiers, invention=invention)
        return t["grammar"], t["frontiers"], t["objective"], {"rewrite": "kernel"}

    # -- modes
    def _compress(self, kernel, grammar, frontiers):
        if not kernel.supports("compression_objective"):
            raise KernelError("StitchCompressor needs the 'bridge' or 'versionspace' kernel target", "compression_objective")
        stats = {"backend_version": stitch_api.backend_version(), "options": self.options.kwargs(), "mode": self.mode,
                 "rewrite": self.rewrite, "gate": self.gate, "attempts": []}
        g, fs, history = grammar, frontiers, []
        base = kernel.call("compression_objective", grammar=g, frontiers=fs)
        g, objective = base["grammar"], base["objective"]
        if self.mode == "batch":
            programs, tasks, slots, wraps = self._flatten(fs)
            options = self.options
            if self.rewrite != "kernel":  # per-abstraction rewrites let the grammar grow one step at a time
                options = copy.copy(options); options.rewritten_intermediates = True
            result = stitch_api.compress(programs, self.iterations, tasks=tasks, options=options, inline_inventions=self.inline)
            stats["native"] = result.json
            for k, a in enumerate(result.abstractions):
                attempt = {"name": a.name, "arity": a.arity, "body": a.body, "proposal": a.program, "utility": a.utility}
                stats["attempts"].append(attempt)
                tp = self._typed(kernel, g, a.program)
                if tp is None: attempt["rejection"] = "ill-typed under the DreamCoder grammar"; continue
                rows = self._wrap(result.rewritten_after(k) or result.rewritten, wraps) if self.rewrite != "kernel" else None
                try:
                    g2, fs2, objective2, extra = self._trial(kernel, g, fs, a.program, tp, rows, slots)
                except KernelError as e:
                    attempt["rejection"] = f"type/grammar: {e}"; continue
                attempt.update(extra, objective=objective2)
                history.append(dict(before=objective, after=objective2, invented=a.program, type=tp))
                g, fs, objective = g2, fs2, objective2
            return CompressionResult(g, fs, new_productions(grammar, g), history, stats)
        for _ in range(self.iterations):
            programs, tasks, slots, wraps = self._flatten(fs)
            result = stitch_api.compress(programs, 1, tasks=tasks, options=self.options, inline_inventions=self.inline)
            attempt = {"native": result.json}; stats["attempts"].append(attempt)
            if not result.abstractions: attempt["rejection"] = "no compressive abstraction"; break
            a = result.abstractions[0]
            attempt.update(name=a.name, arity=a.arity, body=a.body, proposal=a.program, utility=a.utility)
            tp = self._typed(kernel, g, a.program)
            if tp is None: attempt["rejection"] = "ill-typed under the DreamCoder grammar"; break
            try:
                g2, fs2, objective2, extra = self._trial(kernel, g, fs, a.program, tp, self._wrap(result.rewritten, wraps), slots)
            except KernelError as e:
                attempt["rejection"] = f"type/grammar: {e}"; break
            attempt.update(extra, objective=objective2)
            if self.gate == "mdl" and objective2 <= objective + self.epsilon:
                attempt["rejection"] = "no improvement in DreamCoder MDL"; break
            history.append(dict(before=objective, after=objective2, invented=a.program, type=tp))
            g, fs, objective = g2, fs2, objective2
        return CompressionResult(g, fs, new_productions(grammar, g), history, stats)

# ---- babble ----------------------------------------------------------------------------------

def _invented(p: ast.Program, out: Optional[set] = None) -> set[str]:
    """Keys of the inventions a program uses directly (not those nested inside them)."""
    out = set() if out is None else out
    if "application" in p:
        for q in p["application"]: _invented(q, out)
    elif "abstraction" in p: _invented(p["abstraction"], out)
    elif "invented" in p: out.add(ast.program_key(p))
    return out

class BabbleCompressor(Compressor):
    """Abstraction learning modulo an equational theory, with the ``babble_core`` backend.

    babble saturates an e-graph of the corpus with the rewrite rules, anti-unifies
    e-classes instead of syntax trees, and selects library functions by beam search.
    Two programs that differ only by a rule (``(+ x 1)`` and ``(+ 1 x)`` under
    commutativity) therefore share one abstraction.

    ``rules``
        :class:`~faithful.lib.rules.Rule` objects or ``"name: lhs => rhs"`` strings.
        ``None`` (default) takes :attr:`Domain.rewrite_rules` of the bound domain;
        ``()`` runs purely syntactic babble.
    ``verify``
        ``verify(index, program, kernel) -> bool`` for a program that replaces an
        entry of ``frontiers[index]`` and is **not** β-equivalent to it, which only
        happens when a rule was applied. When the compressor is bound to a domain
        (the driver does this) the default checks that the program still explains
        the task at least as well as the entry it replaces. With no ``verify`` and
        no bound domain such rewrites are refused and the entry keeps its program.
        A rule is an assertion by the domain author; this check is what keeps a
        wrong rule from putting a wrong program into a frontier.
    ``gate``
        ``"none"``: accept every round whose abstractions are well typed and used.
        ``"mdl"``: additionally require the DreamCoder MDL objective to improve; stop
        at the first rejection.
    ``options``
        :class:`faithful.lib.babble.BabbleOptions`. One round selects ``options.lps``
        library functions jointly (default 1), so ``iterations`` rounds add at most
        ``iterations * lps`` inventions.
    ``strip_request_lambdas``
        ``False`` (default) sends complete programs, which is how babble was evaluated
        on DreamCoder corpora. A hole under ``n`` lambdas becomes a function of those
        ``n`` variables, so the parameters of an abstraction are then functions of the
        task input (``(f (lambda 1))`` rather than ``(f 1)``). ``True`` removes the
        request's outer lambdas first (inputs are free ``$i``): parameters are first
        order, but every input an abstraction mentions is passed explicitly, which
        babble's size-based selection counts against it, so it proposes fewer.
    ``check_rule_types``
        Type every rule under the grammar first (:func:`faithful.lib.rules.typecheck`)
        and raise ``ValueError`` for a rule that does not preserve types.

    Inventions already in the grammar are opaque symbols to babble: rules do not
    apply inside them. A frontier entry whose rewrite is refused keeps its original
    program; entries that become identical after rewriting are merged.
    """
    name = "babble"
    def __init__(self, iterations: int = 3, options: Optional[babble_api.BabbleOptions] = None, *,
                 rules: Optional[Sequence["rules_api.Rule | str"]] = None, verify=None, gate: str = "none",
                 epsilon: float = 1e-10, strip_request_lambdas: bool = False, check_rule_types: bool = True):
        if gate not in ("none", "mdl"): raise ValueError("gate in {none,mdl}")
        self.iterations = iterations
        self.options = copy.copy(options) if options else babble_api.BabbleOptions()
        self.rules = None if rules is None else rules_api.as_rules(rules)
        self.verify, self.gate, self.epsilon = verify, gate, epsilon
        self.strip, self.check_rule_types = strip_request_lambdas, check_rule_types
        self._domain = None; self._tasks: list = []; self._index: list[int] = []

    def bind(self, domain, tasks) -> None:
        self._domain, self._tasks = domain, list(tasks)

    def active_rules(self) -> list:
        """Explicit ``rules``, else the bound domain's ``rewrite_rules``, else none."""
        if self.rules is not None: return self.rules
        return rules_api.as_rules(getattr(self._domain, "rewrite_rules", ()) or ()) if self._domain is not None else []

    def compress(self, kernel, grammar, frontiers):
        if self._domain is not None and len(self._tasks) != len(frontiers):
            raise ValueError(f"BabbleCompressor is bound to {len(self._tasks)} tasks but received {len(frontiers)} frontiers")
        self._index = [i for i, f in enumerate(frontiers) if f["entries"]]   # solved position -> caller's index
        return super().compress(kernel, grammar, frontiers)

    # -- helpers
    def _flatten(self, frontiers):
        programs, slots, wraps = [], [], []
        for i, f in enumerate(frontiers):
            n = ast.arity(f["request"]) if self.strip else 0
            for j, e in enumerate(f["entries"]):
                p, k = e["program"], 0
                while k < n and "abstraction" in p: p, k = p["abstraction"], k + 1
                programs.append(p); slots.append((i, j)); wraps.append(k)
        return programs, slots, wraps

    def _verify(self, kernel, i: int, entry: dict, program: ast.Program) -> Optional[bool]:
        """``None`` when there is nothing to verify against."""
        index = self._index[i]
        if self.verify is not None: return bool(self.verify(index, program, kernel))
        if self._domain is None: return None
        return self._domain.score(self._tasks[index], program, kernel) >= entry["log_likelihood"] - 1e-9

    def _round(self, kernel, grammar, frontiers, rules, attempt):
        """One babble call. Returns ``(grammar, frontiers, objective, inventions)`` or ``None``."""
        programs, slots, wraps = self._flatten(frontiers)
        result = babble_api.compress(programs, rules, self.options)
        attempt.update(native=result.json, proposals=[dict(name=a.name, body=a.body, proposal=a.program, arity=a.arity)
                                                      for a in result.abstractions])
        if not result.abstractions:
            attempt["rejection"] = "no compressive abstraction"; return None
        # Type the proposals in dependency order; an abstraction may use an earlier one.
        g2 = ast.grammar([dict(p, log_weight=0.) for p in grammar["productions"]], 0.)
        typed = {}
        for a in result.abstractions:
            try: tp = kernel.infer(g2, a.program)
            except KernelError as e:
                attempt["rejection"] = f"{a.name} is ill-typed under the DreamCoder grammar: {e.message}"; return None
            key = ast.program_key(a.program)
            if key not in typed and all(key != ast.program_key(p["program"]) for p in g2["productions"]):
                g2["productions"].append(ast.production(a.program, tp, 0.))
            typed[key] = (a.program, tp)
        # Validate each rewritten program: scorable under the new grammar, and equal to
        # the original either by β-reduction or, failing that, on the task.
        arities = {key: ast.arity(tp) for key, (_, tp) in typed.items()}
        rewritten = [babble_api.eta_expand(ast.abstractions(p, n), arities) for p, n in zip(result.rewritten, wraps)]
        def check(k, job):
            (i, j), q = job
            entry = frontiers[i]["entries"][j]
            if q == entry["program"]: return "unchanged"
            try:
                if k.score(g2, frontiers[i]["request"], q) is None: return "unscorable"
                if k.beta(entry["program"]) == k.beta(q): return "beta"
            except KernelError: return "unscorable"
            verdict = self._verify(k, i, entry, q)
            return "unverifiable" if verdict is None else "verified" if verdict else "refuted"
        verdicts = kernel.map(check, list(zip(slots, rewritten)))
        counts = {v: verdicts.count(v) for v in ("unchanged", "beta", "verified", "refuted", "unverifiable", "unscorable")}
        attempt["rewrites"] = counts
        fs = copy.deepcopy(frontiers)
        for ((i, j), q), verdict in zip(zip(slots, rewritten), verdicts):
            if verdict in ("beta", "verified"): fs[i]["entries"][j]["program"] = q
        for f in fs:   # entries that became the same program
            seen, unique = set(), []
            for e in f["entries"]:
                key = ast.program_key(e["program"])
                if key not in seen: seen.add(key); unique.append(e)
            f["entries"] = unique
        used = set().union(*(_invented(e["program"]) for f in fs for e in f["entries"]))
        known = {ast.program_key(p["program"]) for p in grammar["productions"]}
        inventions = [(p, tp) for key, (p, tp) in typed.items() if key in used and key not in known]
        if not inventions:
            attempt["rejection"] = "no validated rewrite uses a new abstraction"; return None
        g2["productions"] = [dict(p, log_weight=0.) for p in grammar["productions"]] + [ast.production(p, tp, 0.) for p, tp in inventions]
        fit = kernel.call("compression_objective", grammar=g2, frontiers=fs)
        attempt["objective"] = fit["objective"]
        return fit["grammar"], fs, fit["objective"], inventions

    def _compress(self, kernel, grammar, frontiers):
        if not kernel.supports("compression_objective"):
            raise KernelError("BabbleCompressor needs the 'bridge' or 'versionspace' kernel target", "compression_objective")
        rules = self.active_rules()
        if rules and self.check_rule_types:
            for rule in rules: rules_api.typecheck(kernel, grammar, rule)
        stats = {"backend_version": babble_api.backend_version(), "babble_revision": babble_api.backend_revision(),
                 "options": self.options.kwargs(), "gate": self.gate, "rules": [str(r) for r in rules],
                 "verification": "callback" if self.verify is not None else "domain" if self._domain is not None else "none",
                 "attempts": []}
        g, fs, history = grammar, frontiers, []
        base = kernel.call("compression_objective", grammar=g, frontiers=fs)
        g, objective = base["grammar"], base["objective"]
        for _ in range(self.iterations):
            attempt = {}; stats["attempts"].append(attempt)
            outcome = self._round(kernel, g, fs, rules, attempt)
            if outcome is None: break
            g2, fs2, objective2, inventions = outcome
            if self.gate == "mdl" and objective2 <= objective + self.epsilon:
                attempt["rejection"] = "no improvement in DreamCoder MDL"; break
            for program, tp in inventions:
                history.append(dict(before=objective, after=objective2, invented=program, type=tp))
            g, fs, objective = g2, fs2, objective2
        return CompressionResult(g, fs, new_productions(grammar, g), history, stats)

def make_compressor(spec: str | Compressor | None, **kwargs) -> Compressor:
    """``"original" | "versionspace" | "stitch" | "babble" | "none"`` or an instance."""
    if spec is None: return OriginalCompressor(**kwargs)
    if isinstance(spec, Compressor): return spec
    return {"original": OriginalCompressor, "versionspace": VersionSpaceCompressor, "stitch": StitchCompressor,
            "babble": BabbleCompressor, "none": NoCompression}[spec](**kwargs)
