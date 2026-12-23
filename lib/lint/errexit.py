"""Static errexit-suppression call-graph and tail-position analysis."""

from __future__ import annotations

import re
from typing import Sequence

from .errexit_parser import (
    CASE_ARM_RE,
    VAR_ASSIGN_RE,
    FuncDef,
    LogicalStmt,
    contains_cmd_subst,
    extract_cmd_subst_bodies,
    extract_file_units,
    split_top_level,
    strip_redirs_and_prefixes,
    strip_substmt_prefix,
)
from .scanner import ScannedLine

_BENIGN_COMMANDS = frozenset({
    ":",
    "break",
    "continue",
    "declare",
    "exit",
    "export",
    "local",
    "log_debug",
    "log_error",
    "log_info",
    "log_warn",
    "normalize_target_root",
    "readonly",
    "register_mount_array",
    "register_secret_temp_dir",
    "register_secret_temp_file",
    "register_temp_path",
    "return",
    "set",
    "shift",
    "sleep",
    "trap",
    "true",
    "typeset",
    "unregister_temp_path",
    "unset",
})
_BENIGN_EXEC_FD_PATTERNS = (
    re.compile(r"^exec\s+\{[A-Za-z_][A-Za-z0-9_]*\}(?:[<>]&-\s*$|<\s*<\()"),
)
_STDERR_DUP_RE = re.compile(r"(?:^|\s)1?>&\s*2(?=\s|$)")
_ARRAY_ASSIGN_RE = re.compile(
    r"^(?:(?:local|declare|readonly|export)\s+(?:-[A-Za-z]+\s+)*)?"
    r"([A-Za-z_][A-Za-z0-9_]*)(\+?)=\((.*)\)$"
)
_ARRAY_EXPAND_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\[[@*]\]\}$")
_CALLBACK_WRAPPERS = frozenset({
    "_run_repo_worker_pool",
    "_upload_binpkgs_with_publish",
    "register_exit_hook",
    "register_failure_hook",
    "retry_command",
    "run_fifo_signing_pipeline",
    "write_and_sign_stream",
})
_STRUCTURAL_TOKENS = frozenset({
    "(",
    ")",
    ";;",
    "do",
    "done",
    "else",
    "esac",
    "fi",
    "then",
    "{",
    "}",
})
_SIMPLE_BLOCK_ACTIONS: dict[str, tuple[str, str]] = {
    "elif": ("branch", "if"),
    "else": ("branch", "if"),
    "fi": ("close", "if"),
    "done": ("close", "loop"),
    "case": ("open", "case"),
    "esac": ("close", "case"),
    ")": ("close", "subshell"),
}
_CONTROL_KEYWORDS = frozenset(
    {
        "if", "elif", "while", "until", "for", "case", "fi",
        "done", "esac", "else", "then", "do",
    }
)


def _resolve_stage_words(
    words: list[str],
    known_funcs: set[str],
    array_funcs: dict[str, set[str]] | None,
) -> list[str]:
    """Return function names invoked directly or via array/callback."""
    found: list[str] = []
    cmd = words[0]
    targets: list[str] = [cmd]
    if array_funcs:
        arr_match = _ARRAY_EXPAND_RE.match(cmd)
        if arr_match:
            targets = sorted(array_funcs.get(arr_match.group(1), ()))
    for target in targets:
        if target in known_funcs:
            found.append(target)
        if target in _CALLBACK_WRAPPERS:
            for arg in words[1:]:
                if arg in known_funcs:
                    found.append(arg)
    return found


def _commands_in_pipeline(
    seg: str,
    known_funcs: set[str],
    array_funcs: dict[str, set[str]] | None = None,
) -> list[str]:
    """Return function names invoked in a pipeline segment (incl. callbacks)."""
    found: list[str] = []
    text = seg.strip()
    while text.startswith(("{", "(")) and text.endswith(("}", ")")):
        text = text[1:-1].strip().rstrip(";").strip()
    for stage, _ in split_top_level(text, ("|",)):
        words = strip_redirs_and_prefixes(stage)
        if words:
            found.extend(
                _resolve_stage_words(words, known_funcs, array_funcs)
            )
        if contains_cmd_subst(stage):
            for body in extract_cmd_subst_bodies(stage):
                found.extend(
                    extract_all_calls(body, known_funcs, array_funcs)
                )
    return found


def _callback_calls_in_pipeline(
    seg: str,
    known_funcs: set[str],
    array_funcs: dict[str, set[str]] | None = None,
) -> set[str]:
    """Return callback-wrapper args and $(...) callees in a pipeline."""
    found: set[str] = set()
    for stage, _ in split_top_level(seg, ("|",)):
        words = strip_redirs_and_prefixes(stage)
        if words:
            cmd = words[0]
            targets = [cmd]
            if array_funcs:
                arr_match = _ARRAY_EXPAND_RE.match(cmd)
                if arr_match:
                    targets = sorted(array_funcs.get(arr_match.group(1), ()))
            if any(t in _CALLBACK_WRAPPERS for t in targets):
                found.update(t for t in targets if t in known_funcs)
                found.update(arg for arg in words[1:] if arg in known_funcs)
        if contains_cmd_subst(stage):
            for body in extract_cmd_subst_bodies(stage):
                found.update(
                    extract_all_calls(body, known_funcs, array_funcs)
                )
    return found


def extract_suppressed_calls(
    stmt_code: str,
    known_funcs: set[str],
    array_funcs: dict[str, set[str]] | None = None,
) -> set[str]:
    """Return function names invoked in errexit-suppressed positions."""
    suppressed: set[str] = set()
    for sub, _ in split_top_level(stmt_code, (";",)):
        text, is_cond = strip_substmt_prefix(sub)
        if not text or text in _STRUCTURAL_TOKENS:
            continue
        for seg, op in split_top_level(text, ("||", "&&")):
            seg_s = seg.strip()
            if not seg_s:
                continue
            negated = seg_s.startswith("! ") or seg_s == "!"
            if is_cond or op in ("||", "&&") or negated:
                suppressed.update(
                    _commands_in_pipeline(seg_s, known_funcs, array_funcs)
                )
            else:
                suppressed.update(
                    _callback_calls_in_pipeline(
                        seg_s, known_funcs, array_funcs
                    )
                )
    return suppressed


def extract_all_calls(
    stmt_code: str,
    known_funcs: set[str],
    array_funcs: dict[str, set[str]] | None = None,
) -> set[str]:
    """Return all known function names called anywhere in stmt_code."""
    calls: set[str] = set()
    for sub, _ in split_top_level(stmt_code, (";",)):
        text, _ = strip_substmt_prefix(sub)
        for seg, _ in split_top_level(text, ("||", "&&")):
            calls.update(
                _commands_in_pipeline(seg, known_funcs, array_funcs)
            )
    return calls


def stmt_block_action(code: str) -> tuple[str, str]:
    """Classify control-flow block opens/closes for tail-position tracking."""
    parts = code.split(None, 1)
    first = parts[0] if parts else ""
    if first in _SIMPLE_BLOCK_ACTIONS:
        return _SIMPLE_BLOCK_ACTIONS[first]
    if first == "if":
        if re.search(r"(?:^|[\s;])fi$", code):
            return "none", ""
        return "open", "if"
    if first in ("for", "while", "until"):
        if re.search(r"(?:^|[\s;])done$", code):
            return "none", ""
        return "open", "loop"
    if code == ";;" or code.endswith(";;"):
        return "branch", "case"
    if code == "(":
        return "open", "subshell"
    return "none", ""


def compute_block_stacks(stmts: list[LogicalStmt]) -> list[list[str]]:
    """Return enclosing control-flow block stack for each statement."""
    blocks: list[list[str]] = []
    stack: list[str] = []
    for stmt in stmts:
        action, kind = stmt_block_action(stmt.code)
        if action == "close" and stack:
            stack.pop()
        blocks.append(list(stack))
        if action == "open":
            stack.append(kind)
    return blocks


def _is_checked_subshell_close(stmt: LogicalStmt) -> bool:
    """Return True if ')' checks, backgrounds, or exempts the subshell."""
    if stmt.exempt:
        return True
    first_sub = split_top_level(stmt.code.strip(), (";",))[0][0].strip()
    if not first_sub.startswith(")"):
        return False
    if first_sub.endswith("&") and not first_sub.endswith("&&"):
        return True
    return _is_checked_operator_list(first_sub)


def _is_subshell_tail(
    stmts: list[LogicalStmt], blocks: list[list[str]], i: int
) -> bool:
    """Return True if stmts[i] is the last statement before a checked ')'."""
    if not blocks[i] or blocks[i][-1] != "subshell":
        return False
    if i + 1 >= len(stmts):
        return False
    close_stmt = stmts[i + 1]
    if stmt_block_action(close_stmt.code.strip()) != ("close", "subshell"):
        return False
    return _is_checked_subshell_close(close_stmt)


def _is_tail_after(
    stmts: list[LogicalStmt], blocks: list[list[str]], start: int
) -> bool:
    """Return True if only block closes or sibling branches follow start."""
    cur_depth = len(blocks[start])
    skipping_sibling = False
    for j in range(start + 1, len(stmts)):
        nxt_code = stmts[j].code.strip()
        nxt_act, nxt_kind = stmt_block_action(nxt_code)
        nxt_depth = len(blocks[j])
        if skipping_sibling:
            if nxt_act == "close" and nxt_depth < cur_depth:
                cur_depth = nxt_depth
                skipping_sibling = False
            continue
        if nxt_act == "branch" and nxt_depth == cur_depth:
            skipping_sibling = True
        elif nxt_act == "close":
            if nxt_kind == "subshell" and len(
                [s for s, _ in split_top_level(nxt_code, (";",)) if s.strip()]
            ) > 1:
                return False
            cur_depth = nxt_depth
        elif nxt_code in _STRUCTURAL_TOKENS or nxt_code == ";;":
            continue
        elif nxt_kind == "case" and nxt_act == "branch":
            skipping_sibling = True
        else:
            return False
    return True


def compute_tail_indices(stmts: list[LogicalStmt]) -> set[int]:
    """Return indices of statements in tail position (not inside loops)."""
    blocks = compute_block_stacks(stmts)
    tail: set[int] = set()
    for i, stmt in enumerate(stmts):
        code = stmt.code.strip()
        if code in _STRUCTURAL_TOKENS or CASE_ARM_RE.match(code):
            continue
        action, _ = stmt_block_action(code)
        if action in ("open", "close", "branch"):
            continue
        if _is_subshell_tail(stmts, blocks, i):
            tail.add(i)
            continue
        if "loop" not in blocks[i] and _is_tail_after(stmts, blocks, i):
            tail.add(i)
    return tail


def _has_file_output_redir(seg: str) -> bool:
    """Return True if seg has an output redirection other than '>&2'."""
    return ">" in _STDERR_DUP_RE.sub(" ", seg)


def is_benign_command_segment(seg: str) -> bool:
    """Return True if a final pipeline/list segment is benign."""
    if seg.startswith(("[[", "((")):
        return True
    if seg.startswith("exec ") and any(
        pat.search(seg) for pat in _BENIGN_EXEC_FD_PATTERNS
    ):
        return True
    if VAR_ASSIGN_RE.match(seg):
        return not contains_cmd_subst(seg)
    words = strip_redirs_and_prefixes(seg)
    if not words:
        return True
    cmd = words[0]
    if cmd in _BENIGN_COMMANDS:
        if cmd in ("local", "declare", "export", "readonly", "typeset"):
            return not contains_cmd_subst(seg)
        return True
    if cmd in ("printf", "echo") and not _has_file_output_redir(seg):
        return not contains_cmd_subst(seg)
    return False


def _is_checked_operator_list(text: str) -> bool:
    """Return True if '||' checks the list with no fallible trailing '&&'."""
    parts = split_top_level(text, ("||", "&&"))
    or_indices = [idx for idx, (_, op) in enumerate(parts) if op == "||"]
    if not or_indices:
        return False
    after_last_or = parts[or_indices[-1] + 1 :]
    if len(after_last_or) == 1:
        return True
    return all(
        not seg.strip() or is_benign_command_segment(seg.strip())
        for seg, _ in after_last_or
    )


def _is_benign_or_checked_single(text: str) -> bool:
    """Return True if a single ';'-free statement is benign or checked."""
    if not text or text in _STRUCTURAL_TOKENS:
        return True
    if text.split(None, 1)[0] in _CONTROL_KEYWORDS:
        return True
    if CASE_ARM_RE.match(text):
        rest = text[text.find(")") + 1 :].strip().removesuffix(";;").strip()
        return not rest or is_benign_or_checked_stmt(rest)
    text = text.removesuffix(";;").strip()
    if not text or (text.endswith("&") and not text.endswith("&&")):
        return True
    parts = split_top_level(text, ("||", "&&"))
    if any(op == "||" for _, op in parts):
        return _is_checked_operator_list(text)
    last_seg = parts[-1][0].strip()
    return not last_seg or is_benign_command_segment(last_seg)


def is_benign_or_checked_stmt(
    stmt_code: str, *, allow_tail_substmt: bool = False
) -> bool:
    """Return True if a statement is benign, structural, or error-checked."""
    text = stmt_code.strip()
    if not text or text in _STRUCTURAL_TOKENS:
        return True
    if text.split(None, 1)[0] in _CONTROL_KEYWORDS:
        return True
    if CASE_ARM_RE.match(text):
        rest = text[text.find(")") + 1 :].strip().removesuffix(";;").strip()
        return not rest or is_benign_or_checked_stmt(
            rest, allow_tail_substmt=allow_tail_substmt
        )
    sub_stmts = [
        sub.strip()
        for sub, _ in split_top_level(text, (";",))
        if sub.strip()
    ]
    if not sub_stmts:
        return True
    to_check = sub_stmts[:-1] if allow_tail_substmt else sub_stmts
    return all(_is_benign_or_checked_single(sub) for sub in to_check)


def resolve_func_defs(
    name: str,
    caller_path: str,
    by_name: dict[str, list[FuncDef]],
) -> list[FuncDef]:
    """Resolve function definitions preferring same file, then lib/."""
    defs = by_name.get(name, [])
    if len(defs) <= 1:
        return defs
    same_file = [d for d in defs if d.rel_path == caller_path]
    if same_file:
        return same_file
    lib_defs = [d for d in defs if d.rel_path.startswith("lib/")]
    return lib_defs or defs


def _mark_suppressed(
    name: str,
    caller_path: str,
    by_name: dict[str, list[FuncDef]],
    suppressed: dict[tuple[str, str], FuncDef],
    worklist: list[FuncDef],
) -> None:
    """Add resolved definitions of name to suppressed map and worklist."""
    for fdef in resolve_func_defs(name, caller_path, by_name):
        key = (fdef.rel_path, fdef.name)
        if key not in suppressed:
            suppressed[key] = fdef
            worklist.append(fdef)


def _collect_scope_array_funcs(
    stmts: list[LogicalStmt], known_funcs: set[str]
) -> dict[str, set[str]]:
    """Map local array variable names to referenced function/wrapper names."""
    array_funcs: dict[str, set[str]] = {}
    candidates = known_funcs | _CALLBACK_WRAPPERS
    for stmt in stmts:
        for sub, _ in split_top_level(stmt.code, (";",)):
            text, _ = strip_substmt_prefix(sub)
            match = _ARRAY_ASSIGN_RE.match(text)
            if not match:
                continue
            name, plus, inner = match.groups()
            words = strip_redirs_and_prefixes(inner)
            if not words:
                continue
            first = words[0]
            if first in candidates and (not plus or name not in array_funcs):
                array_funcs.setdefault(name, set()).add(first)
            if first in _CALLBACK_WRAPPERS:
                for arg in words[1:]:
                    if arg in known_funcs:
                        array_funcs.setdefault(name, set()).add(arg)
    return array_funcs


def _seed_suppressed_funcs(
    all_funcs: list[FuncDef],
    file_top_stmts: list[tuple[str, list[LogicalStmt]]],
    by_name: dict[str, list[FuncDef]],
) -> tuple[dict[tuple[str, str], FuncDef], list[FuncDef]]:
    """Find functions directly invoked in errexit-suppressed contexts."""
    known_funcs = set(by_name)
    suppressed: dict[tuple[str, str], FuncDef] = {}
    worklist: list[FuncDef] = []
    stmt_groups: list[tuple[str, list[LogicalStmt]]] = list(file_top_stmts)
    stmt_groups.extend((func.rel_path, func.stmts) for func in all_funcs)
    for caller_path, stmts in stmt_groups:
        array_funcs = _collect_scope_array_funcs(stmts, known_funcs)
        for stmt in stmts:
            for callee in extract_suppressed_calls(
                stmt.code, known_funcs, array_funcs
            ):
                _mark_suppressed(
                    callee, caller_path, by_name, suppressed, worklist
                )
    return suppressed, worklist


def _expand_suppressed_funcs(
    by_name: dict[str, list[FuncDef]],
    suppressed: dict[tuple[str, str], FuncDef],
    worklist: list[FuncDef],
) -> None:
    """Transitively mark all local callees of suppressed functions."""
    known_funcs = set(by_name)
    while worklist:
        cur = worklist.pop()
        array_funcs = _collect_scope_array_funcs(cur.stmts, known_funcs)
        for stmt in cur.stmts:
            for callee in extract_all_calls(
                stmt.code, known_funcs, array_funcs
            ):
                _mark_suppressed(
                    callee, cur.rel_path, by_name, suppressed, worklist
                )


def _check_suppressed_func_stmts(func: FuncDef) -> list[str]:
    """Return unchecked-statement errors for one suppressed function."""
    errors: list[str] = []
    tail_indices = compute_tail_indices(func.stmts)
    for idx, stmt in enumerate(func.stmts):
        if stmt.exempt:
            continue
        if is_benign_or_checked_stmt(
            stmt.code, allow_tail_substmt=(idx in tail_indices)
        ):
            continue
        errors.append(
            f"{func.rel_path}:{stmt.lineno}: unchecked command in "
            f"errexit-suppressed function '{func.name}': "
            "add '|| return 1' or '# lint: allow-unchecked'"
        )
    return errors


def check_errexit_suppression(
    scanned_files: Sequence[tuple[str, Sequence[ScannedLine]]],
) -> list[str]:
    """Flag unchecked commands in functions reachable under errexit disable."""
    all_funcs: list[FuncDef] = []
    file_top_stmts: list[tuple[str, list[LogicalStmt]]] = []
    for rel_path, scanned_lines in scanned_files:
        funcs, top_stmts = extract_file_units(scanned_lines, rel_path)
        all_funcs.extend(funcs)
        file_top_stmts.append((rel_path, top_stmts))

    by_name: dict[str, list[FuncDef]] = {}
    for func in all_funcs:
        by_name.setdefault(func.name, []).append(func)

    suppressed, worklist = _seed_suppressed_funcs(
        all_funcs, file_top_stmts, by_name
    )
    _expand_suppressed_funcs(by_name, suppressed, worklist)

    errors: list[str] = []
    for key in sorted(suppressed):
        errors.extend(_check_suppressed_func_stmts(suppressed[key]))
    return errors
