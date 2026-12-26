# babble_core

Python bindings for [babble](https://github.com/dcao/babble) — library learning by
anti-unification of e-graphs, modulo user-supplied rewrite rules (Cao et al.,
*babble: Learning Better Abstractions with E-Graphs and Anti-Unification*, POPL 2023).

babble is a Rust research artifact without a Python package or a crates.io release.
This crate links a vendored copy (`vendor/babble`, see `vendor/README.md` for its
provenance and the two patches) and exposes one function through PyO3.

## Build

Needs a Rust toolchain (tested with 1.100) and Python 3.11 or newer.

```bash
pip install ./bindings/babble_core
```

or, for a wheel to install elsewhere on the same platform:

```bash
pip install maturin
```

```bash
maturin build --release --manifest-path bindings/babble_core/Cargo.toml -o dist
```

The wheel uses the stable ABI (`abi3-py311`), so one build serves every later
Python version on that platform. Cargo fetches babble's `egg` fork from GitHub and
the other dependencies from crates.io; `Cargo.lock` pins all of them.

## API

```python
import babble_core, json

result = json.loads(babble_core.compress(
    [["(cons 0 (cons 0 (cons 0 empty)))"], ["(cons 1 (cons 1 (cons 1 empty)))"],
     ["(cons 2 (cons 2 (cons 2 empty)))"], ["(cons 3 (cons 3 (cons 3 empty)))"]],
    [("add-commute", "(+ ?x ?y)", "(+ ?y ?x)")],
))
result["libs"]      # [{"id": 5, "name": "l5", "body": "(lambda (cons $0 (cons $0 (cons $0 empty))))"}]
result["programs"]  # ["(@ l5 0)", "(@ l5 1)", "(@ l5 2)", "(@ l5 3)"]
```

`compress(groups, rewrites=(), *, beam_size=400, inter_beam=None, lps=1, max_arity=None,
learn_constants=False, dsr_iter_limit=3, lib_iter_limit=1, node_limit=1_000_000,
time_limit=60.0) -> str` runs one round:

1. every program is added to an e-graph; programs of one group are merged;
2. equality saturation with `rewrites` (`(name, lhs, rhs)`, `?x` pattern variables);
3. anti-unification of e-classes proposes patterns;
4. beam search selects `lps` library functions;
5. the cheapest program per group is extracted with the functions lifted out.

It returns JSON with `libs`, `programs` (one per group, in order), `initial_cost`,
`final_cost` (AST nodes) and `statistics`. Parse errors and malformed rewrites raise
`ValueError`; a panic inside babble is caught and raised as `RuntimeError`. The GIL
is released while babble runs. `babble_core.BABBLE_REVISION` is the upstream commit.

### Expression syntax

| Form | Meaning |
|---|---|
| `$i` | de Bruijn variable |
| `(lambda e)` | abstraction |
| `(@ f x)` | application of a computed function |
| `(sym e1 ... en)`, `sym` | symbol with any number of arguments |
| `l<i>` | learned library function `i` (output) |
| `?x` | pattern variable (rewrites) |

`lambda`, `list`, `@`, `$<digits>` and `l<digits>` are reserved. The language is
defined in this crate rather than taken from babble's `DreamCoderOp` so that symbols
can take arguments directly: with `(+ a b)` as one node a hole never stands for a
partial application, and rewrites are written without explicit application nodes.
Free variables are allowed; a library function receives the ones it mentions as
leading arguments.

`faithful.lib.babble` converts the kernel's program representation to and from
this syntax, and `faithful.lib.BabbleCompressor` adds typing, validation of
equational rewrites and MDL acceptance.

## Licence

babble is MIT licensed; its licence is in `vendor/babble/LICENSE` and applies to
everything under `vendor/babble`.
