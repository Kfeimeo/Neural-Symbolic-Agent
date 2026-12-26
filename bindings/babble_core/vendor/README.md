# Vendored babble

`babble/` is the library part of <https://github.com/dcao/babble> at commit
`115f920db52f124fd7247d1f80e811f3784e6896` (2023-05-30, the last commit on `main`):
`Cargo.toml`, `LICENSE`, `babble-macros/` and `src/` without `src/bin/`. The
examples, benchmark harness and command-line binaries are not included.

It is vendored rather than referenced as a git dependency because upstream no
longer compiles with current Rust and returns wrong programs in one case that
this binding exercises. The copy differs from upstream in two places.

## 1. `src/ast_node/expr.rs` — compile fix

```diff
         fn build<Op: Clone>(rec_expr: &[AstNode<Op>]) -> Expr<Op> {
             ...
-            Self(node)
+            Expr(node)
         }
```

A nested function cannot name the `Self` of the enclosing `impl`; recent compilers
reject it (E0401). No change in behaviour.

## 2. `src/learn.rs`, `reify` — argument order with free variables

When a pattern contains free de Bruijn variables, `reify` closes the library
function over them. It numbers them *after* the pattern's holes, so they are bound
by the outermost lambdas, but upstream applied the function to the holes first and
the free variables last. With one hole and one free variable the two arguments are
swapped:

```text
input      (map (lambda (+ (* $0 $0) 0)) (cdr (reverse $0)))
library    (lambda (lambda (map (lambda (+ (* $0 $0) (@ $1 $0))) (cdr (reverse $1)))))
upstream   (@ (@ l (lambda 0)) $0)      reduces to  ... (cdr (reverse (lambda 0)))
patched    (@ (@ l $0) (lambda 0))
```

The patch passes the free variables first, highest index first, then the holes as
before. Programs without free variables — the closed DreamCoder programs babble was
evaluated on — are unaffected. `faithful/tests/test_babble.py::
test_wrapper_rewrites_are_beta_equivalent` covers it.

## Related: stale root ids (handled in the binding, not here)

babble's experiment driver passes the root e-class ids from before equality
saturation to the co-occurrence analysis. If a rule merges a root into another
class (commutativity at the top of a program does), the analysis records the old id
and anti-unification finds no pattern at the root. The binding re-canonicalises the
roots after saturation (`src/lib.rs`); the vendored code is unchanged.
