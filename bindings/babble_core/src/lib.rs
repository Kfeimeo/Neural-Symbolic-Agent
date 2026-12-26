//! Python bindings for [babble](https://github.com/dcao/babble): library learning
//! by anti-unification of e-graphs, modulo user-supplied rewrite rules.
//!
//! The binding owns one small language, [`Op`], instead of reusing babble's
//! `DreamCoderOp`: symbols take any number of arguments, so a caller can send a
//! saturated primitive application as one node `(f a b)`. Anti-unification then
//! never abstracts over a partial application, and rewrite rules read naturally
//! (`(+ ?x ?y) => (+ ?y ?x)`).
//!
//! Surface syntax (s-expressions):
//!
//! * `$i` — de Bruijn variable
//! * `(lambda e)` — abstraction
//! * `(@ f x)` — application of a computed function (variable, lambda, library call)
//! * `(sym e1 ... en)` / `sym` — symbol with `n >= 0` arguments
//! * `l<i>` — reference to learned library function `i` (output only)
//! * `?x` — pattern variable (rewrite rules only)
use babble::{
    ast_node::{Arity, AstNode},
    co_occurrence::COBuilder,
    extract::{apply_libs, beam::PartialLibCost},
    learn::{LearnedLibrary, LibId},
    teachable::{BindingExpr, DeBruijnIndex, Teachable},
};
use egg::{AstSize, CostFunction, EGraph, Id, Pattern, RecExpr, Rewrite, Runner, Symbol};
use pyo3::{exceptions::PyRuntimeError, exceptions::PyValueError, prelude::*};
use serde_json::json;
use std::{
    convert::Infallible,
    fmt::{self, Display, Formatter},
    panic::{catch_unwind, AssertUnwindSafe},
    str::FromStr,
    time::{Duration, Instant},
};

/// Revision of babble this extension was built against.
const BABBLE_REVISION: &str = "115f920db52f124fd7247d1f80e811f3784e6896";

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
enum Op {
    Var(usize),
    LibVar(LibId),
    Sym(Symbol),
    Lambda,
    Apply,
    Lib(LibId),
    List,
}

impl Arity for Op {
    fn min_arity(&self) -> usize {
        match self {
            Op::Var(_) | Op::LibVar(_) | Op::Sym(_) | Op::List => 0,
            Op::Lambda => 1,
            Op::Apply | Op::Lib(_) => 2,
        }
    }

    fn max_arity(&self) -> Option<usize> {
        match self {
            Op::Sym(_) | Op::List => None,
            other => Some(other.min_arity()),
        }
    }
}

impl Display for Op {
    fn fmt(&self, f: &mut Formatter<'_>) -> fmt::Result {
        match self {
            Op::Var(i) => write!(f, "${i}"),
            Op::LibVar(id) => write!(f, "{id}"),
            Op::Sym(s) => write!(f, "{s}"),
            Op::Lambda => f.write_str("lambda"),
            Op::Apply => f.write_str("@"),
            Op::Lib(id) => write!(f, "lib {id}"),
            Op::List => f.write_str("list"),
        }
    }
}

impl FromStr for Op {
    type Err = Infallible;

    fn from_str(input: &str) -> Result<Self, Self::Err> {
        let all_digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
        Ok(match input {
            "@" => Op::Apply,
            "lambda" => Op::Lambda,
            "list" => Op::List,
            _ => {
                if let Some(n) = input.strip_prefix('$').filter(|s| all_digits(s)) {
                    Op::Var(n.parse().unwrap_or(usize::MAX))
                } else if let Some(n) = input.strip_prefix('l').filter(|s| all_digits(s)) {
                    Op::LibVar(LibId(n.parse().unwrap_or(usize::MAX)))
                } else {
                    Op::Sym(input.into())
                }
            }
        })
    }
}

impl Teachable for Op {
    fn from_binding_expr<T>(binding_expr: BindingExpr<T>) -> AstNode<Self, T> {
        match binding_expr {
            BindingExpr::Var(DeBruijnIndex(i)) => AstNode::leaf(Op::Var(i)),
            BindingExpr::LibVar(id) => AstNode::leaf(Op::LibVar(id)),
            BindingExpr::Lambda(body) => AstNode::new(Op::Lambda, [body]),
            BindingExpr::Apply(fun, arg) => AstNode::new(Op::Apply, [fun, arg]),
            BindingExpr::Lib(id, value, body) => AstNode::new(Op::Lib(id), [value, body]),
        }
    }

    fn as_binding_expr<T>(node: &AstNode<Self, T>) -> Option<BindingExpr<&T>> {
        Some(match node.as_parts() {
            (Op::Var(i), []) => BindingExpr::Var(DeBruijnIndex(*i)),
            (Op::LibVar(id), []) => BindingExpr::LibVar(*id),
            (Op::Lambda, [body]) => BindingExpr::Lambda(body),
            (Op::Apply, [fun, arg]) => BindingExpr::Apply(fun, arg),
            (Op::Lib(id), [value, body]) => BindingExpr::Lib(*id, value, body),
            _ => return None,
        })
    }

    fn list() -> Self {
        Op::List
    }
}

type Node = AstNode<Op>;

/// Prints the sub-expression rooted at `id` in the surface syntax.
fn show(nodes: &[Node], id: Id, out: &mut String) {
    let node = &nodes[usize::from(id)];
    let (op, args) = node.as_parts();
    if args.is_empty() {
        out.push_str(&op.to_string());
        return;
    }
    out.push('(');
    out.push_str(&op.to_string());
    for &arg in args {
        out.push(' ');
        show(nodes, arg, out);
    }
    out.push(')');
}

struct Options {
    beam_size: usize,
    inter_beam: usize,
    lps: usize,
    max_arity: Option<usize>,
    learn_constants: bool,
    dsr_iter_limit: usize,
    lib_iter_limit: usize,
    node_limit: usize,
    time_limit: Duration,
}

/// One round of babble on groups of programs. The members of a group are asserted
/// equal (they share an e-class) and one representative is extracted per group.
fn run(
    groups: &[Vec<String>],
    rewrites: &[(String, String, String)],
    o: &Options,
) -> Result<serde_json::Value, String> {
    let started = Instant::now();
    let mut dsrs: Vec<Rewrite<Node, PartialLibCost>> = Vec::with_capacity(rewrites.len());
    for (name, lhs, rhs) in rewrites {
        let l: Pattern<Node> = lhs
            .parse()
            .map_err(|e| format!("rewrite {name:?}: cannot parse left side {lhs:?}: {e}"))?;
        let r: Pattern<Node> = rhs
            .parse()
            .map_err(|e| format!("rewrite {name:?}: cannot parse right side {rhs:?}: {e}"))?;
        dsrs.push(Rewrite::new(name.as_str(), l, r).map_err(|e| format!("rewrite {name:?}: {e}"))?);
    }

    let mut egraph = EGraph::new(PartialLibCost::new(o.beam_size, o.inter_beam, o.lps));
    let mut roots = Vec::with_capacity(groups.len());
    let mut initial_cost = 1usize;
    for (g, group) in groups.iter().enumerate() {
        if group.is_empty() {
            return Err(format!("group {g} is empty"));
        }
        let mut root = None;
        let mut smallest = usize::MAX;
        for text in group {
            let expr: RecExpr<Node> = text
                .parse()
                .map_err(|e| format!("group {g}: cannot parse program {text:?}: {e}"))?;
            smallest = smallest.min(AstSize.cost_rec(&expr));
            let class = egraph.add_expr(&expr);
            match root {
                None => root = Some(class),
                Some(r) => {
                    egraph.union(r, class);
                }
            }
        }
        initial_cost += smallest;
        roots.push(root.unwrap());
    }
    egraph.rebuild();
    let roots: Vec<Id> = roots.into_iter().map(|r| egraph.find(r)).collect();
    let initial_nodes = egraph.total_size();

    // Equality saturation with the domain rewrites.
    let phase = Instant::now();
    let runner = Runner::<_, _, ()>::new(PartialLibCost::empty())
        .with_egraph(egraph)
        .with_time_limit(o.time_limit)
        .with_iter_limit(o.dsr_iter_limit)
        .with_node_limit(o.node_limit)
        .run(&dsrs);
    let dsr_stop = format!("{:?}", runner.stop_reason);
    let aeg = runner.egraph;
    // Saturation may have merged a root into another class (a commutativity rule at
    // the top of a program does). The co-occurrence analysis keys its tables by the
    // ids it is given, and anti-unification looks them up by canonical id.
    let roots: Vec<Id> = roots.into_iter().map(|r| aeg.find(r)).collect();
    let saturated_nodes = aeg.total_size();
    let dsr_seconds = phase.elapsed().as_secs_f64();

    // Anti-unification over the e-graph.
    let phase = Instant::now();
    let co_occurs = COBuilder::new(&aeg, &roots).run();
    let mut learned = LearnedLibrary::new(&aeg, o.learn_constants, o.max_arity, co_occurs);
    let patterns_found = learned.size();
    learned.deduplicate(&aeg);
    let lib_rewrites: Vec<Rewrite<Node, PartialLibCost>> = learned.rewrites().collect();
    let au_seconds = phase.elapsed().as_secs_f64();

    // Candidate libraries become rewrites; the analysis runs the beam search.
    let phase = Instant::now();
    let runner = Runner::<_, _, ()>::new(PartialLibCost::new(o.beam_size, o.inter_beam, o.lps))
        .with_egraph(aeg.clone())
        .with_iter_limit(o.lib_iter_limit)
        .with_time_limit(o.time_limit)
        .with_node_limit(o.node_limit)
        .run(lib_rewrites.iter());
    let lib_stop = format!("{:?}", runner.stop_reason);
    let mut egraph = runner.egraph;
    let root = egraph.add(AstNode::new(Op::List, roots.iter().copied()));
    let mut selections = egraph[egraph.find(root)].data.clone();
    selections.set.sort_unstable_by_key(|sel| sel.full_cost);
    let chosen: Vec<Rewrite<Node, PartialLibCost>> = match selections.set.first() {
        Some(best) => best.libs.iter().map(|lib| lib_rewrites[lib.0 .0].clone()).collect(),
        None => Vec::new(),
    };
    let beam_seconds = phase.elapsed().as_secs_f64();

    // Extract the programs rewritten with the chosen libraries.
    let phase = Instant::now();
    let lifted = apply_libs(aeg, &roots, &chosen);
    let final_cost = AstSize.cost_rec(&lifted);
    let nodes: &[Node] = lifted.as_ref();
    let mut libs = Vec::new();
    let mut current = Id::from(nodes.len() - 1);
    let programs: Vec<String> = loop {
        match nodes[usize::from(current)].as_parts() {
            (Op::Lib(id), [value, body]) => {
                let mut text = String::new();
                show(nodes, *value, &mut text);
                libs.push(json!({"id": id.0, "name": id.to_string(), "body": text}));
                current = *body;
            }
            (Op::List, items) => {
                break items
                    .iter()
                    .map(|&item| {
                        let mut text = String::new();
                        show(nodes, item, &mut text);
                        text
                    })
                    .collect();
            }
            (op, _) => return Err(format!("unexpected node {op} at the root of the extraction")),
        }
    };
    let extract_seconds = phase.elapsed().as_secs_f64();

    Ok(json!({
        "libs": libs,
        "programs": programs,
        "initial_cost": initial_cost,
        "final_cost": final_cost,
        "statistics": {
            "rewrites": dsrs.len(),
            "initial_nodes": initial_nodes,
            "saturated_nodes": saturated_nodes,
            "dsr_stop_reason": dsr_stop,
            "patterns_found": patterns_found,
            "patterns_after_deduplication": lib_rewrites.len(),
            "lib_stop_reason": lib_stop,
            "libs_chosen": chosen.len(),
            "seconds": {
                "saturation": dsr_seconds,
                "anti_unification": au_seconds,
                "beam_search": beam_seconds,
                "extraction": extract_seconds,
                "total": started.elapsed().as_secs_f64(),
            },
        },
    }))
}

/// compress(groups, rewrites=(), *, beam_size=400, inter_beam=None, lps=1, max_arity=None,
///          learn_constants=False, dsr_iter_limit=3, lib_iter_limit=1,
///          node_limit=1000000, time_limit=60.0) -> str
///
/// Run one round of babble. ``groups`` is a list of lists of programs; programs in
/// one group are treated as equal and one representative per group is returned.
/// ``rewrites`` is a list of ``(name, lhs, rhs)`` patterns. Returns a JSON document
/// with ``libs`` (``id``, ``name``, ``body``), ``programs`` (one per group, in
/// order), ``initial_cost``, ``final_cost`` and ``statistics``.
#[pyfunction]
#[pyo3(signature = (groups, rewrites=Vec::new(), *, beam_size=400, inter_beam=None, lps=1, max_arity=None,
                    learn_constants=false, dsr_iter_limit=3, lib_iter_limit=1,
                    node_limit=1_000_000, time_limit=60.0))]
#[allow(clippy::too_many_arguments)]
fn compress(
    py: Python<'_>,
    groups: Vec<Vec<String>>,
    rewrites: Vec<(String, String, String)>,
    beam_size: usize,
    inter_beam: Option<usize>,
    lps: usize,
    max_arity: Option<usize>,
    learn_constants: bool,
    dsr_iter_limit: usize,
    lib_iter_limit: usize,
    node_limit: usize,
    time_limit: f64,
) -> PyResult<String> {
    if beam_size == 0 || lps == 0 {
        return Err(PyValueError::new_err("beam_size and lps must be positive"));
    }
    if !time_limit.is_finite() || time_limit <= 0.0 {
        return Err(PyValueError::new_err("time_limit must be a positive number of seconds"));
    }
    let options = Options {
        beam_size,
        inter_beam: inter_beam.unwrap_or(beam_size),
        lps,
        max_arity,
        learn_constants,
        dsr_iter_limit,
        lib_iter_limit,
        node_limit,
        time_limit: Duration::from_secs_f64(time_limit),
    };
    let outcome = py.allow_threads(|| catch_unwind(AssertUnwindSafe(|| run(&groups, &rewrites, &options))));
    match outcome {
        Ok(Ok(value)) => Ok(value.to_string()),
        Ok(Err(message)) => Err(PyValueError::new_err(message)),
        Err(panic) => {
            let message = panic
                .downcast_ref::<String>()
                .cloned()
                .or_else(|| panic.downcast_ref::<&str>().map(|s| (*s).to_string()))
                .unwrap_or_else(|| "unknown panic".to_string());
            Err(PyRuntimeError::new_err(format!("babble panicked: {message}")))
        }
    }
}

#[pymodule]
fn babble_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(compress, m)?)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("BABBLE_REVISION", BABBLE_REVISION)?;
    Ok(())
}
