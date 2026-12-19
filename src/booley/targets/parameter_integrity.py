"""Deterministic guards against confusing Verilog macros with top parameters."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, Protocol, cast


class ParameterIntegrityError(ValueError):
    """A Target requests a feature in a way that cannot affect its top parameter."""


_DEFINE_INT_RE = re.compile(
    r"^(?:(?P<width>\d+))?'[sS]?(?P<base>[bBoOdDhH])(?P<digits>[0-9a-fA-F_]+)$"
)
_TokenLoc = tuple[Any, int]


class _UncertainMap(NamedTuple):
    active: frozenset[_TokenLoc]
    skipped: frozenset[_TokenLoc]


class _ResolvedFile(Protocol):
    @property
    def file_type(self) -> str: ...

    @property
    def is_hdl(self) -> bool: ...

    @property
    def is_include(self) -> bool: ...

    def absolute(self, build_root: Path) -> Path: ...


class ResolvedTargetLike(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def parameters(self) -> Mapping[str, object]: ...

    @property
    def toplevel(self) -> str: ...

    @property
    def eda_tool(self) -> str | None: ...

    @property
    def configured_eda_tool(self) -> str | None: ...

    @property
    def build_root(self) -> Path: ...

    @property
    def files(self) -> Sequence[_ResolvedFile]: ...


def _string_mapping(value: object) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    raw = cast(Mapping[object, object], value)
    if not all(isinstance(key, str) for key in raw):
        return None
    return cast(Mapping[str, object], raw)


def _define_value_is_nonzero(value: str) -> bool:
    """True when a define value is a known, integral non-zero literal."""
    compact = value.strip().replace("_", "")
    if compact.lower() in {"true", "yes", "on"}:
        return True
    try:
        return int(compact, 0) != 0
    except ValueError:
        match = _DEFINE_INT_RE.fullmatch(compact)
    if match is None:
        return False
    base = {"b": 2, "o": 8, "d": 10, "h": 16}[match.group("base").lower()]
    try:
        return int(match.group("digits"), base) != 0
    except ValueError:
        return False


def enabled_define_names(defines: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Names of bare or integral-nonzero preprocessor defines, in order."""
    names: list[str] = []
    for define in defines:
        name, separator, value = define.partition("=")
        if name and (not separator or _define_value_is_nonzero(value)):
            names.append(name)
    return tuple(names)


def _vlogdefine_predefines(parameters: Mapping[str, object]) -> list[str]:
    """Resolved ``vlogdefine`` entries formatted as ``NAME`` or ``NAME=VALUE``."""
    defines: list[str] = []
    for name, spec in parameters.items():
        item = _string_mapping(spec)
        if item is None or item.get("paramtype") != "vlogdefine":
            continue
        default = item.get("default")
        if default is True:
            defines.append(str(name))
        elif default not in (False, None, ""):
            defines.append(f"{name}={default}")
    return defines


def enabled_vlogdefine_names(parameters: Mapping[str, object]) -> tuple[str, ...]:
    """Enabled ``vlogdefine`` names from a resolved CAPI2 parameter mapping."""
    return enabled_define_names(_vlogdefine_predefines(parameters))


def vlogdefine_names(parameters: Mapping[str, object]) -> set[str]:
    """Names whose defined/undefined state is fixed by resolved parameters."""
    return {
        str(name)
        for name, spec in parameters.items()
        if (item := _string_mapping(spec)) is not None and item.get("paramtype") == "vlogdefine"
    }


def _import_pyslang() -> Any:
    try:
        import pyslang  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:
        if exc.name != "pyslang":
            raise
        raise ModuleNotFoundError(
            "pyslang is required for parameter integrity checks; run inside the "
            "Booley Sandbox image or install the 'hdl-parser' optional dependency group"
        ) from exc
    return pyslang


def _vlogparam_overrides(parameters: Mapping[str, object]) -> list[str]:
    overrides: list[str] = []
    for name, spec in parameters.items():
        item = _string_mapping(spec)
        if item is None or item.get("paramtype") != "vlogparam" or item.get("default") is None:
            continue
        val = item["default"]
        if isinstance(val, bool):
            formatted = "1" if val else "0"
        elif item.get("datatype") in {"str", "file"}:
            escaped = str(val).replace("\\", "\\\\").replace('"', '\\"')
            formatted = f'"{escaped}"'
        else:
            formatted = str(val)
        overrides.append(f"{name}={formatted}")
    return overrides


def _syntax_tree_for_group(
    pyslang: Any,
    buffers: list[Any],
    manager: Any,
    predefines: list[str],
    includes: list[str],
    comp_opts: Any,
    *,
    is_verilog: bool,
) -> Any:
    pp_opts = pyslang.parsing.PreprocessorOptions()
    pp_opts.predefines, pp_opts.additionalIncludePaths = predefines, includes
    options: list[Any] = [pp_opts, comp_opts]
    if is_verilog:
        ver = pyslang.LanguageVersion.v1364_2005
        lex_opts, parse_opts = pyslang.parsing.LexerOptions(), pyslang.parsing.ParserOptions()
        pp_opts.languageVersion = lex_opts.languageVersion = parse_opts.languageVersion = ver
        options.extend((lex_opts, parse_opts))
    return pyslang.syntax.SyntaxTree.fromBuffers(buffers, manager, pyslang.Bag(options))


def _hdl_source_groups(
    resolved: ResolvedTargetLike,
) -> tuple[list[tuple[bool, list[Path]]], list[str]]:
    root = Path(resolved.build_root)
    seen_paths: set[Path] = set()
    groups: list[tuple[bool, list[Path]]] = []
    for rf in resolved.files:
        if not rf.is_hdl or rf.is_include:
            continue
        path = rf.absolute(root)
        if path in seen_paths:
            continue
        seen_paths.add(path)
        is_verilog = rf.file_type.startswith("verilogSource")
        if groups and groups[-1][0] == is_verilog:
            groups[-1][1].append(path)
        else:
            groups.append((is_verilog, [path]))
    includes = list(
        dict.fromkeys(str(rf.absolute(root).parent) for rf in resolved.files if rf.is_include)
    )
    return groups, includes


def _build_compilation(
    pyslang: Any, resolved: ResolvedTargetLike, flow: str
) -> tuple[Any, list[Any], Any, set[str]] | None:
    groups, includes = _hdl_source_groups(resolved)
    predefines = _vlogdefine_predefines(resolved.parameters)
    defined = {entry.partition("=")[0] for entry in predefines}
    builtins = _tool_builtin_defines(resolved, flow) - defined
    predefines.extend(sorted(builtins))
    defined |= builtins
    comp_opts = pyslang.ast.CompilationOptions()
    comp_opts.topModules = set(resolved.toplevel.split())
    comp_opts.paramOverrides = _vlogparam_overrides(resolved.parameters)
    f = pyslang.ast.CompilationFlags
    comp_opts.flags = (
        f.IgnoreUnknownModules
        | f.AllowTopLevelIfacePorts
        | f.AllowUseBeforeDeclare
        | f.AllowUnnamedGenerate
        | f.RelaxEnumConversions
        | f.RelaxStringConversions
    )
    manager, trees = pyslang.SourceManager(), cast(list[Any], [])
    for is_verilog, paths in groups:
        buffers: list[Any] = []
        for path in paths:
            try:
                buffers.append(manager.assignText(str(path), path.read_text("utf-8", "replace")))
            except OSError:
                continue
        if not buffers:
            continue
        tree = _syntax_tree_for_group(
            pyslang, buffers, manager, predefines, includes, comp_opts, is_verilog=is_verilog
        )
        if any(diag.isError() for diag in tree.diagnostics):
            return None
        trees.append(tree)
    if not trees:
        return None
    compilation = pyslang.ast.Compilation(pyslang.Bag([comp_opts]))
    for tree in trees:
        compilation.addSyntaxTree(tree)
    return compilation, trees, manager, defined


def _tok_loc(tok: Any) -> _TokenLoc:
    return (tok.location.buffer, tok.location.offset)


def _iter_tokens(pyslang: Any, root: Any) -> list[Any]:
    tokens: list[Any] = []
    stack: list[Any] = [root]
    node_t, tok_t = pyslang.syntax.SyntaxNode, pyslang.parsing.Token
    while stack:
        item = stack.pop()
        if isinstance(item, tok_t):
            tokens.append(item)
        elif isinstance(item, node_t):
            stack.extend(reversed([child for child in item if child is not None]))
    return tokens


def _directive_cond(
    pyslang: Any, expr: Any, known: set[str], defined: set[str], *, negate: bool = False
) -> tuple[bool, bool]:
    if expr.kind != pyslang.syntax.SyntaxKind.NamedConditionalDirectiveExpression:
        return False, True
    name = str(expr.name.valueText)
    if name not in known:
        return False, True
    is_def = name in defined
    return (not is_def if negate else is_def), False


def _apply_directive(
    pyslang: Any,
    directive: Any,
    loc: _TokenLoc,
    stack: list[tuple[bool, bool]],
    known: set[str],
    defined: set[str],
    skipped: set[_TokenLoc],
) -> None:
    sk, kind = pyslang.syntax.SyntaxKind, directive.kind
    in_uncertain = any(u for _, u in stack)
    if kind in {sk.DefineDirective, sk.UndefDirective}:
        name = str(directive.name.valueText)
        if in_uncertain:
            known.discard(name)
            defined.discard(name)
        else:
            known.add(name)
            (defined.add if kind == sk.DefineDirective else defined.discard)(name)
        return
    if kind in {sk.IfDefDirective, sk.IfNDefDirective}:
        taken, unc = _directive_cond(
            pyslang, directive.expr, known, defined, negate=(kind == sk.IfNDefDirective)
        )
        stack.append((taken and not in_uncertain, unc))
    elif kind == sk.ElsIfDirective and stack:
        prev_taken, prev_unc = stack[-1]
        if not prev_taken:
            taken, unc = _directive_cond(pyslang, directive.expr, known, defined)
            outer_unc = any(u for _, u in stack[:-1])
            stack[-1] = (taken and not prev_unc and not outer_unc, prev_unc or unc)
    elif kind == sk.EndIfDirective and stack:
        stack.pop()
        return
    disabled = getattr(directive, "disabledTokens", None)
    if any(u for _, u in stack) and disabled:
        skipped.add(loc)
        expect = False
        for tok in disabled:
            raw = str(tok.rawText)
            if expect and raw:
                known.discard(raw)
                defined.discard(raw)
                expect = False
            elif raw in {"`define", "`undef"}:
                expect = True


def _collect_uncertain_locations(
    pyslang: Any, trees: list[Any], known_macros: set[str], defined_macros: set[str]
) -> _UncertainMap:
    directive_kind = pyslang.parsing.TriviaKind.Directive
    active: set[_TokenLoc] = set()
    skipped: set[_TokenLoc] = set()
    for tree in trees:
        known, defined = set(known_macros), set(defined_macros)
        stack: list[tuple[bool, bool]] = []
        for token in _iter_tokens(pyslang, tree.root):
            loc = _tok_loc(token)
            for trivia in token.trivia:
                if trivia.kind == directive_kind:
                    _apply_directive(pyslang, trivia.syntax(), loc, stack, known, defined, skipped)
            if any(u for _, u in stack):
                active.add(loc)
    return _UncertainMap(frozenset(active), frozenset(skipped))


def _is_zero_svint(pyslang: Any, value: Any) -> bool:
    return bool(
        isinstance(value, pyslang.SVInt) and not value.hasUnknown and value.countOnes() == 0
    )


def _is_literal_zero_expr(pyslang: Any, expr: Any, manager: Any) -> bool:
    paren_t = pyslang.syntax.ParenthesizedExpressionSyntax
    for _ in range(64):
        if not isinstance(expr, paren_t):
            break
        expr = expr.expression
    if expr is None or manager.isMacroLoc(expr.getFirstToken().location):
        return False
    sk = pyslang.syntax.SyntaxKind
    if expr.kind == sk.IntegerLiteralExpression:
        return _is_zero_svint(pyslang, expr.literal.value)
    if expr.kind == sk.IntegerVectorExpression:
        return _is_zero_svint(pyslang, expr.value.value)
    if expr.kind == sk.UnbasedUnsizedLiteralExpression:
        return bool(expr.literal.rawText == "'0")
    return expr.kind == sk.IdentifierName and str(expr.identifier.valueText).lower() == "false"


def _node_has_uncertain_tokens(pyslang: Any, node: Any, uncertain: _UncertainMap) -> bool:
    return any(
        _tok_loc(t) in uncertain.active or _tok_loc(t) in uncertain.skipped
        for t in _iter_tokens(pyslang, node)
    )


def _param_context_is_uncertain(
    pyslang: Any, inst: Any, syntax: Any, pva: Any, uncertain: _UncertainMap
) -> bool:
    if syntax is not None:
        param_toks = _iter_tokens(pyslang, syntax)
        if (
            (
                syntax.parent is not None
                and _tok_loc(syntax.parent.getFirstToken()) in uncertain.active
            )
            or any(_tok_loc(t) in uncertain.active for t in param_toks)
            or any(_tok_loc(t) in uncertain.skipped for t in param_toks[1:])
        ):
            return True
    if pva is not None:
        return _tok_loc(pva.openParen) in uncertain.active or any(
            _tok_loc(t) in uncertain.active or _tok_loc(t) in uncertain.skipped
            for t in _iter_tokens(pyslang, pva)[2:]
        )
    return inst.syntax is not None and _tok_loc(inst.syntax.getFirstToken()) in uncertain.skipped


def _parameter_is_mismatched(
    pyslang: Any, inst: Any, param: Any, port_index: int, manager: Any, uncertain: _UncertainMap
) -> bool:
    val = param.value
    if not val or not _is_zero_svint(pyslang, val.value):
        return False
    syntax = param.syntax
    default_expr = syntax.initializer.expr if (syntax is not None and syntax.initializer) else None
    if not _is_literal_zero_expr(pyslang, default_expr, manager):
        return False
    parent = inst.syntax.parent if inst.syntax is not None else None
    pva = (
        parent.parameters
        if parent is not None and isinstance(parent, pyslang.syntax.HierarchyInstantiationSyntax)
        else None
    )
    if _param_context_is_uncertain(pyslang, inst, syntax, pva, uncertain):
        return False
    if not param.isOverridden:
        return True
    named_t = pyslang.syntax.NamedParamAssignmentSyntax
    ordered_t = pyslang.syntax.OrderedParamAssignmentSyntax
    items = (
        [item for item in pva.parameters if isinstance(item, (named_t, ordered_t))]
        if pva is not None
        else []
    )
    override = next(
        (
            item.expr
            for idx, item in enumerate(items)
            if (isinstance(item, named_t) and str(item.name.valueText) == str(param.name))
            or (isinstance(item, ordered_t) and idx == port_index)
        ),
        None,
    )
    return override is not None and _is_literal_zero_expr(pyslang, override, manager)


def _generate_is_uncertain(pyslang: Any, sym: Any, uncertain: _UncertainMap) -> bool:
    syntax = sym.syntax
    if syntax is None:
        return False
    if _tok_loc(syntax.getFirstToken()) in uncertain.active:
        return True
    cond_owners = (pyslang.syntax.IfGenerateSyntax, pyslang.syntax.CaseGenerateSyntax)
    node = syntax.parent
    for _ in range(4):
        if node is None:
            return False
        if isinstance(node, cond_owners):
            return (
                _node_has_uncertain_tokens(pyslang, node.condition, uncertain)
                or _tok_loc(node.closeParen) in uncertain.skipped
            )
        node = node.parent
    return False


def _instance_is_uncertain(pyslang: Any, inst: Any, uncertain: _UncertainMap) -> bool:
    parent = inst.syntax.parent if inst.syntax is not None else None
    if (
        parent is not None
        and isinstance(parent, pyslang.syntax.HierarchyInstantiationSyntax)
        and _tok_loc(parent.getFirstToken()) in uncertain.active
    ):
        return True
    body_syntax = inst.body.syntax
    return (
        body_syntax is not None
        and _tok_loc(body_syntax.header.getFirstToken()) in uncertain.active
    )


def _mismatched_modules(
    pyslang: Any,
    compilation: Any,
    manager: Any,
    enabled: tuple[str, ...],
    uncertain: _UncertainMap,
) -> dict[str, list[str]]:
    enabled_set = set(enabled)
    mismatches: dict[str, list[str]] = {name: [] for name in enabled}
    visited_bodies: set[Any] = set()
    stack: list[Any] = list(reversed(list(compilation.getRoot().topInstances)))
    inst_t, param_t = pyslang.ast.InstanceSymbol, pyslang.ast.ParameterSymbol
    gen_block, gen_array = pyslang.ast.GenerateBlockSymbol, pyslang.ast.GenerateBlockArraySymbol
    inst_array = pyslang.ast.InstanceArraySymbol
    while stack:
        sym = stack.pop()
        if isinstance(sym, inst_t):
            if sym.body.isUninstantiated or _instance_is_uncertain(pyslang, sym, uncertain):
                continue
            for idx, param in enumerate(p for p in sym.body.parameters if not p.isLocalParam):
                if (
                    isinstance(param, param_t)
                    and str(param.name) in enabled_set
                    and _parameter_is_mismatched(pyslang, sym, param, idx, manager, uncertain)
                ):
                    mismatches[str(param.name)].append(str(sym.body.definition.name))
            canonical = sym.canonicalBody if sym.canonicalBody is not None else sym.body
            if canonical not in visited_bodies:
                visited_bodies.add(canonical)
                stack.extend(reversed(list(sym.body)))
        elif (
            isinstance(sym, gen_block)
            and not sym.isUninstantiated
            and not _generate_is_uncertain(pyslang, sym, uncertain)
        ):
            stack.extend(reversed(list(sym)))
        elif isinstance(sym, gen_array):
            stack.extend(reversed(list(sym.entries)))
        elif isinstance(sym, inst_array):
            stack.extend(reversed(list(sym.elements)))
    return {name: list(dict.fromkeys(locs)) for name, locs in mismatches.items() if locs}


def validate_top_parameter_intent(resolved: ResolvedTargetLike, *, flow: str) -> None:
    """Reject enabled macros that leave a reachable same-named parameter at zero.

    Elaborates the Target's HDL sources with ``pyslang``. Macro-driven defaults,
    explicit non-zero overrides, and conditionals governed by unknown macros are
    allowed; unreachable modules and inactive generate branches are skipped.
    """
    parameters = resolved.parameters
    enabled = enabled_vlogdefine_names(parameters)
    top = resolved.toplevel
    if not enabled or not top:
        return
    pyslang = _import_pyslang()
    built = _build_compilation(pyslang, resolved, flow)
    if built is None:
        return
    compilation, trees, manager, defined = built
    known = vlogdefine_names(parameters) | _tool_known_macros()
    uncertain = _collect_uncertain_locations(pyslang, trees, known, defined)
    mismatches = _mismatched_modules(pyslang, compilation, manager, enabled, uncertain)
    if not mismatches:
        return
    joined = ", ".join(
        f"{name} ({', '.join(locations)})" for name, locations in mismatches.items()
    )
    raise ParameterIntegrityError(
        f"{flow}: Target {resolved.name!r} enables {joined} as a vlogdefine, but "
        f"the hierarchy rooted at {top!r} contains the same parameter with literal "
        "default 0 and no explicit override. A preprocessor define cannot override "
        "a module parameter. Declare it as `paramtype: vlogparam`, explicitly "
        "override the instance parameter, or make the macro drive its default."
    )


def _tool_builtin_defines(resolved: ResolvedTargetLike, flow: str) -> set[str]:
    """Preprocessor names the selected backend defines without Target input."""
    configured = getattr(resolved, "configured_eda_tool", None)
    eda_tool = str(configured or resolved.eda_tool or "").lower()
    builtins = {
        "icarus": {"__ICARUS__"},
        "iverilog": {"__ICARUS__"},
        "verilator": {"VERILATOR"},
    }.get(eda_tool, set())
    if flow == "fpga":
        builtins.add("SYNTHESIS")
    return builtins


def _tool_known_macros() -> set[str]:
    """Backend-owned macro names whose absence is also deterministic."""
    return {"VERILATOR", "__ICARUS__", "SYNTHESIS"}
