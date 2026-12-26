#!/usr/bin/env python3
"""Unit tests for lint.sh checks."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from tests.helpers import REPO_ROOT, run_bash
except ModuleNotFoundError:
    from helpers import REPO_ROOT, run_bash

if str(REPO_ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "lib"))

import lint_checks  # noqa: E402
from lint import (  # noqa: E402
    errexit as lint_errexit,
    errexit_parser as lint_errexit_parser,
    scanner as lint_scanner,
)

LINT_SH = REPO_ROOT / "lint.sh"
LINT_CHECKS_PY = REPO_ROOT / "lib" / "lint_checks.py"
HAS_YAML = importlib.util.find_spec("yaml") is not None


class TestLintStyleRules(unittest.TestCase):
    """Exercise every branch of check_style_rules in lint.sh."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lint-style-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_fixture(self, rel_path: str, content: str) -> Path:
        path = self.tmp / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _run_style_rules(self) -> subprocess.CompletedProcess[str]:
        script = (
            f'cd "{self.tmp}"\n'
            f'source "{LINT_SH}"\n'
            "check_style_rules\n"
        )
        return run_bash(script, strict=True)

    def test_passing_shell_and_python_fixtures(self) -> None:
        exact_80 = "#" + ("x" * 79)
        self._write_fixture(
            "ok.sh",
            f"#!/usr/bin/env bash\n"
            f"{exact_80}\n"
            "foo() {\n"
            "    echo ok\n"
            "}\n",
        )
        self._write_fixture(
            "ok.py",
            f"{exact_80}\n"
            "x = (\n"
            "  1,\n"
            "      2,\n"
            ")\n",
        )
        res = self._run_style_rules()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Style checks passed for 2 files.", res.stdout)

    def test_empty_or_git_only_directory_errors(self) -> None:
        self._write_fixture(".git/hooks/pre-commit.sh", "\tbad\n")
        self._write_fixture("notes.txt", "\tignored\n")
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR: No .sh or .py files found", res.stderr)

    def test_git_directory_files_are_ignored(self) -> None:
        self._write_fixture(".git/bad.sh", "\t" + ("a" * 90) + "\n")
        self._write_fixture("clean.sh", "echo ok\n")
        res = self._run_style_rules()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Style checks passed for 1 files.", res.stdout)

    def test_tab_characters_rejected_in_shell_and_python(self) -> None:
        self._write_fixture("tab.sh", "if true; then\n\techo hi\nfi\n")
        self._write_fixture("tab.py", "def f():\n\treturn 1\n")
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("tab.sh:2: tab character not allowed", res.stderr)
        self.assertIn("tab.py:2: tab character not allowed", res.stderr)

    def test_lines_over_80_columns_rejected_in_shell_and_python(self) -> None:
        over_80 = "#" + ("x" * 80)
        self._write_fixture("wide.sh", f"echo ok\n{over_80}\n")
        self._write_fixture("wide.py", f"x = 1\n{over_80}\n")
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("wide.sh:2: exceeds 80 columns (81)", res.stderr)
        self.assertIn("wide.py:2: exceeds 80 columns (81)", res.stderr)

    def test_non_4_space_shell_indentation_rejected(self) -> None:
        self._write_fixture(
            "indent.sh",
            "if true; then\n"
            "  echo two\n"
            "      echo six\n"
            "    echo four\n"
            "fi\n",
        )
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "indent.sh:2: indentation 2 is not a multiple of 4 spaces",
            res.stderr,
        )
        self.assertIn(
            "indent.sh:3: indentation 6 is not a multiple of 4 spaces",
            res.stderr,
        )
        self.assertNotIn("indent.sh:4:", res.stderr)

    def test_blank_and_comment_lines_skipped_and_reset_continuation(
        self,
    ) -> None:
        self._write_fixture(
            "comments.sh",
            "echo a && \\\n"
            "  # comment indented by 2 spaces is skipped\n"
            "  echo should_fail_after_comment\n"
            "echo b ||\n"
            "\n"
            "  echo should_fail_after_blank\n",
        )
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("comments.sh:2:", res.stderr)
        self.assertIn(
            "comments.sh:3: indentation 2 is not a multiple of 4 spaces",
            res.stderr,
        )
        self.assertIn(
            "comments.sh:6: indentation 2 is not a multiple of 4 spaces",
            res.stderr,
        )

    def test_heredocs_skip_indentation_until_delimiter(self) -> None:
        self._write_fixture(
            "heredoc.sh",
            "cat <<'EOF'\n"
            "  two spaces inside single-quoted heredoc\n"
            "EOF\n"
            'cat <<"END_2"\n'
            "   three spaces inside double-quoted heredoc\n"
            "END_2\n"
            "cat <<-MARKER\n"
            "  two spaces inside dash heredoc\n"
            "    MARKER\n"
            "  echo bad_after_heredoc\n",
        )
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("heredoc.sh:2:", res.stderr)
        self.assertNotIn("heredoc.sh:5:", res.stderr)
        self.assertNotIn("heredoc.sh:8:", res.stderr)
        self.assertIn(
            "heredoc.sh:10: indentation 2 is not a multiple of 4 spaces",
            res.stderr,
        )

    def test_single_quoted_strings_skip_indentation_and_heredoc_tokens(
        self,
    ) -> None:
        self._write_fixture(
            "quotes.sh",
            "msg='start <<FAKE\n"
            "  two spaces inside single quotes\n"
            "  still inside'\n"
            "  echo bad_after_quote\n",
        )
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("quotes.sh:2:", res.stderr)
        self.assertNotIn("quotes.sh:3:", res.stderr)
        self.assertIn(
            "quotes.sh:4: indentation 2 is not a multiple of 4 spaces",
            res.stderr,
        )

    def test_line_continuations_allow_next_line_indentation(self) -> None:
        self._write_fixture(
            "cont.sh",
            "echo a \\\n"
            "  b\n"
            "echo c &&\n"
            "  echo d\n"
            "echo e ||\n"
            "  echo f\n"
            "echo g |\n"
            "  cat\n"
            "  echo bad_no_continuation\n",
        )
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        for ok_line in (2, 4, 6, 8):
            self.assertNotIn(f"cont.sh:{ok_line}:", res.stderr)
        self.assertIn(
            "cont.sh:9: indentation 2 is not a multiple of 4 spaces",
            res.stderr,
        )

    def test_more_than_50_violations_are_truncated(self) -> None:
        bad_lines = "\n".join("  echo bad" for _ in range(55)) + "\n"
        self._write_fixture("many.sh", bad_lines)
        res = self._run_style_rules()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("many.sh:1: indentation 2", res.stderr)
        self.assertIn("many.sh:50: indentation 2", res.stderr)
        self.assertNotIn("many.sh:51:", res.stderr)
        self.assertIn("ERROR: ... and 5 more style violations", res.stderr)


class TestLintShellInvariants(unittest.TestCase):
    """Exercise check_shell_invariants in lint.sh."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lint-invariants-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_fixture(self, rel_path: str, content: str) -> Path:
        path = self.tmp / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _run_invariants(self) -> subprocess.CompletedProcess[str]:
        script = (
            f'cd "{self.tmp}"\n'
            f'source "{LINT_SH}"\n'
            "check_shell_invariants\n"
        )
        return run_bash(script, strict=True)

    def test_rejects_required_commands_without_check_call(self) -> None:
        self._write_fixture(
            "bin/missing-check.sh",
            "#!/usr/bin/env bash\n"
            "required_commands=(\n"
            '    "rm"\n'
            ")\n"
            "source lib/common.sh\n"
            "echo done\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "bin/missing-check.sh:2: declares required_commands=("
            " without calling check_required_commands",
            res.stderr,
        )

    def test_rejects_top_level_exit_trap_overwrite_with_common_sh(
        self,
    ) -> None:
        self._write_fixture(
            "bin/trap-overwrite.sh",
            "#!/usr/bin/env bash\n"
            "required_commands=()\n"
            "source lib/common.sh\n"
            "check_required_commands\n"
            "cleanup() { :; }\n"
            'trap cleanup "EXIT"\n',
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "bin/trap-overwrite.sh:6: top-level EXIT trap overwrites"
            " lib/common.sh; use register_exit_hook",
            res.stderr,
        )

    def test_accepts_valid_scripts_subshell_traps_and_standalone(self) -> None:
        self._write_fixture(
            "lib/common.sh",
            'trap managed_cleanup_all "EXIT"\n',
        )
        self._write_fixture(
            "bin/good-direct.sh",
            "#!/usr/bin/env bash\n"
            'required_commands=("rm")\n'
            "source lib/common.sh\n"
            "check_required_commands\n"
            "register_exit_hook my_cleanup\n"
            "(\n"
            "    trap '_cleanup_background_worker' EXIT\n"
            ")\n",
        )
        self._write_fixture(
            "bin/good-stage.sh",
            "#!/usr/bin/env bash\n"
            'required_commands=("realpath")\n'
            "source lib/common.sh\n"
            "init_stage_build\n",
        )
        self._write_fixture(
            "bin/standalone.sh",
            "#!/usr/bin/env bash\n"
            "trap cleanup EXIT\n",
        )
        self._write_fixture(
            "tests/harness.sh",
            "#!/usr/bin/env bash\n"
            "required_commands=()\n"
            "trap cleanup EXIT\n"
            "source lib/common.sh\n",
        )
        res = self._run_invariants()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Shell invariant checks passed for 4 files.", res.stdout)

    def test_rejects_unregistered_mktemp_in_lib_modules(self) -> None:
        self._write_fixture(
            "lib/common/leak.sh",
            "do_work() {\n"
            "    local tmp_dir\n"
            '    tmp_dir="$(mktemp --directory)"\n'
            '    echo "${tmp_dir}"\n'
            "}\n",
        )
        self._write_fixture(
            "lib/build/other.sh",
            "do_build() {\n"
            "    local tmp_file\n"
            '    tmp_file="$(mktemp)"\n'
            '    register_temp_path "${different_var}"\n'
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "lib/common/leak.sh:3: mktemp assignment 'tmp_dir' is not "
            "registered",
            res.stderr,
        )
        self.assertIn(
            "lib/build/other.sh:3: mktemp assignment 'tmp_file' is not "
            "registered",
            res.stderr,
        )

    def test_accepts_registered_exempted_and_non_lib_mktemp(self) -> None:
        self._write_fixture(
            "lib/common/good.sh",
            "branch_work() {\n"
            "    local dl_dir\n"
            "    if true; then\n"
            '        dl_dir="$(mktemp --directory)"\n'
            "    else\n"
            '        dl_dir="$(mktemp --directory)"\n'
            "    fi\n"
            '    register_temp_path "${dl_dir}"\n'
            "}\n"
            "dedicated_work() {\n"
            "    # lint: allow-untracked-mktemp (dedicated tracker)\n"
            '    _dedicated="$(mktemp --directory)"\n'
            '    _inline="$(mktemp)" # lint: allow-untracked-mktemp\n'
            "}\n",
        )
        self._write_fixture(
            "lib/build/secrets.sh",
            "secret_work() {\n"
            "    local sec_file sec_dir\n"
            '    sec_file="$(mktemp)"\n'
            '    register_secret_temp_file "${sec_file}"\n'
            '    sec_dir="$(mktemp --directory)"\n'
            '    register_secret_temp_dir "${sec_dir}"\n'
            "}\n",
        )
        self._write_fixture(
            "bin/sync-overlay.sh",
            "#!/usr/bin/env bash\n"
            'TMP_DIR="$(mktemp --directory)"\n'
            'rm --force --recursive "${TMP_DIR}"\n',
        )
        res = self._run_invariants()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Shell invariant checks passed for 3 files.", res.stdout)

    def test_rejects_multiline_common_sh_exit_trap_overwrite(self) -> None:
        self._write_fixture(
            "bin/multiline-trap.sh",
            "#!/usr/bin/env bash\n"
            "required_commands=()\n"
            'source "$(realpath \\\n'
            '    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")'
            '/../lib/common.sh")"\n'
            "check_required_commands\n"
            "cleanup() { :; }\n"
            "trap cleanup EXIT\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "bin/multiline-trap.sh:7: top-level EXIT trap overwrites"
            " lib/common.sh; use register_exit_hook",
            res.stderr,
        )

    def test_continuation_resets_on_comments_blanks_heredocs_and_quotes(
        self,
    ) -> None:
        self._write_fixture(
            "bin/standalone-breaks.sh",
            "#!/usr/bin/env bash\n"
            "echo source \\\n"
            "# comment resets continuation\n"
            "lib/common.sh\n"
            "echo source \\\n"
            "\n"
            "lib/common.sh\n"
            "cat <<'EOF'\n"
            "source \\\n"
            "lib/common.sh\n"
            "EOF\n"
            "msg='source \\\n"
            "lib/common.sh'\n"
            "trap cleanup EXIT\n",
        )
        res = self._run_invariants()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Shell invariant checks passed for 1 files.", res.stdout)

    def test_rejects_unregistered_mktemp_and_sudo_mktemp_in_bin_and_lib(
        self,
    ) -> None:
        self._write_fixture(
            "bin/cli-leak.sh",
            "#!/usr/bin/env bash\n"
            'source "$(realpath \\\n'
            '    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")'
            '/../lib/common.sh")"\n'
            'tmp_file="$(mktemp)"\n'
            'root_dir="$(sudo mktemp --directory)"\n',
        )
        self._write_fixture(
            "lib/facade-leak.sh",
            "do_work() {\n"
            "    local tmp_file root_dir\n"
            '    tmp_file="$(mktemp)"\n'
            '    root_dir="$(sudo mktemp --directory)"\n'
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "bin/cli-leak.sh:4: mktemp assignment 'tmp_file' is not "
            "registered",
            res.stderr,
        )
        self.assertIn(
            "bin/cli-leak.sh:5: mktemp assignment 'root_dir' is not "
            "registered",
            res.stderr,
        )
        self.assertIn(
            "lib/facade-leak.sh:3: mktemp assignment 'tmp_file' is not "
            "registered",
            res.stderr,
        )
        self.assertIn(
            "lib/facade-leak.sh:4: mktemp assignment 'root_dir' is not "
            "registered",
            res.stderr,
        )

    def test_accepts_registered_bin_sudo_mktemp_and_standalone_scripts(
        self,
    ) -> None:
        self._write_fixture(
            "bin/cli-good.sh",
            "#!/usr/bin/env bash\n"
            'source "$(realpath \\\n'
            '    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")'
            '/../lib/common.sh")"\n'
            'sec_file="$(mktemp)"\n'
            'register_secret_temp_file "${sec_file}"\n'
            "# lint: allow-untracked-mktemp (owned by exit hook)\n"
            'root_dir="$(sudo mktemp --directory)"\n',
        )
        self._write_fixture(
            "bin/standalone-mktemp.sh",
            "#!/usr/bin/env bash\n"
            'tmp_dir="$(mktemp --directory)"\n'
            'root_dir="$(sudo mktemp --directory)"\n'
            'trap \'rm --force --recursive "${tmp_dir}" "${root_dir}"\' EXIT\n',
        )
        res = self._run_invariants()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Shell invariant checks passed for 2 files.", res.stdout)

    def test_rejects_unchecked_commands_in_errexit_suppressed_functions(
        self,
    ) -> None:
        self._write_fixture(
            "lib/common/suppressed.sh",
            "leaf_helper() {\n"
            "    mkdir -p /tmp/a\n"
            "    cp /tmp/a /tmp/b\n"
            "}\n"
            "caller_or() {\n"
            "    local out\n"
            '    out="$(date +%s)"\n'
            "    leaf_helper || return 1\n"
            "}\n"
            "caller_if() {\n"
            "    touch /tmp/x\n"
            "    echo ok\n"
            "}\n"
            "caller_and() {\n"
            "    touch /tmp/y\n"
            "    echo ok\n"
            "}\n"
            "caller_while() {\n"
            "    touch /tmp/z\n"
            "    echo ok\n"
            "}\n"
            "main() {\n"
            "    caller_or || return 1\n"
            "    if ! caller_if; then\n"
            "        return 1\n"
            "    fi\n"
            "    caller_and && echo done\n"
            "    while caller_while; do\n"
            "        break\n"
            "    done\n"
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "lib/common/suppressed.sh:2: unchecked command in "
            "errexit-suppressed function 'leaf_helper'",
            res.stderr,
        )
        self.assertNotIn("lib/common/suppressed.sh:3:", res.stderr)
        self.assertIn(
            "lib/common/suppressed.sh:7: unchecked command in "
            "errexit-suppressed function 'caller_or'",
            res.stderr,
        )
        self.assertIn(
            "lib/common/suppressed.sh:11: unchecked command in "
            "errexit-suppressed function 'caller_if'",
            res.stderr,
        )
        self.assertIn(
            "lib/common/suppressed.sh:15: unchecked command in "
            "errexit-suppressed function 'caller_and'",
            res.stderr,
        )
        self.assertIn(
            "lib/common/suppressed.sh:19: unchecked command in "
            "errexit-suppressed function 'caller_while'",
            res.stderr,
        )

    def test_accepts_checked_benign_tail_and_allow_unchecked_statements(
        self,
    ) -> None:
        self._write_fixture(
            "lib/common/clean.sh",
            "clean_helper() {\n"
            '    local x="pure"\n'
            '    log_info "starting ${x}"\n'
            "    shift\n"
            "    mkdir -p /tmp/a || return 1\n"
            "    if ! cp /tmp/a /tmp/b; then\n"
            "        return 1\n"
            "    fi\n"
            "    best_effort_one # lint: allow-unchecked\n"
            "    # lint: allow-unchecked\n"
            "    best_effort_two\n"
            "    final_tail_command\n"
            "}\n"
            "unsuppressed_helper() {\n"
            "    mkdir -p /tmp/unchecked_is_ok_when_not_suppressed\n"
            "    cp /tmp/a /tmp/b\n"
            "}\n"
            "main() {\n"
            "    clean_helper arg || return 1\n"
            "    unsuppressed_helper\n"
            "}\n",
        )
        res = self._run_invariants()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Shell invariant checks passed for 1 files.", res.stdout)

    def test_rejects_unchecked_process_substitution_loops(self) -> None:
        self._write_fixture(
            "lib/common/unchecked-proc.sh",
            "done_with_post_wait() {\n"
            "    local item find_pid\n"
            "    while IFS= read -r item; do\n"
            '        echo "${item}"\n'
            "    done < <(find . -type f)\n"
            "    find_pid=$!\n"
            '    wait "${find_pid}" || return 1\n'
            "}\n"
            "done_with_direct_wait() {\n"
            "    local item\n"
            "    while IFS= read -r item; do\n"
            '        echo "${item}"\n'
            "    done < <(find . -type f)\n"
            '    wait "$!" || return 1\n'
            "}\n"
            "exec_missing_capture() {\n"
            "    local fd item\n"
            "    exec {fd}< <(find . -type f)\n"
            '    while IFS= read -r item <&"${fd}"; do\n'
            '        echo "${item}"\n'
            "    done\n"
            "    exec {fd}<&-\n"
            "}\n"
            "exec_missing_wait() {\n"
            "    local fd pid\n"
            "    exec {fd}< <(find . -type f)\n"
            '    pid="${!}"\n'
            "    exec {fd}<&-\n"
            "}\n"
            "exec_wrong_pid_wait() {\n"
            "    local fd pid other_pid\n"
            "    exec {fd}< <(find . -type f)\n"
            '    pid="${!}"\n'
            "    exec {fd}<&-\n"
            '    wait "${other_pid}" || return 1\n'
            "}\n"
            "exec_reassigned_before_wait() {\n"
            "    local fd pid\n"
            "    exec {fd}< <(find . -type f)\n"
            '    pid="${!}"\n'
            "    exec {fd}<&-\n"
            "    exec {fd}< <(find . -type d)\n"
            '    pid="${!}"\n'
            "    exec {fd}<&-\n"
            '    wait "${pid}" || return 1\n'
            "}\n",
        )
        self._write_fixture(
            "bin/top-level-unchecked.sh",
            "#!/usr/bin/env bash\n"
            "while IFS= read -r line; do\n"
            '    echo "${line}"\n'
            "done < <(\n"
            "    find . -type f\n"
            ")\n"
            "exec {diff_fd}< <(\n"
            "    find . -type f\n"
            ")\n"
            "exec {diff_fd}<&-\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "lib/common/unchecked-proc.sh:5: unchecked process substitution"
            " loop",
            res.stderr,
        )
        self.assertIn(
            "lib/common/unchecked-proc.sh:13: unchecked process substitution"
            " loop",
            res.stderr,
        )
        self.assertIn(
            "lib/common/unchecked-proc.sh:18: unchecked process substitution"
            " descriptor",
            res.stderr,
        )
        self.assertIn(
            "lib/common/unchecked-proc.sh:26: unchecked process substitution"
            " descriptor",
            res.stderr,
        )
        self.assertIn(
            "lib/common/unchecked-proc.sh:32: unchecked process substitution"
            " descriptor",
            res.stderr,
        )
        self.assertIn(
            "lib/common/unchecked-proc.sh:39: unchecked process substitution"
            " descriptor",
            res.stderr,
        )
        self.assertIn(
            "bin/top-level-unchecked.sh:4: unchecked process substitution"
            " loop",
            res.stderr,
        )
        self.assertIn(
            "bin/top-level-unchecked.sh:7: unchecked process substitution"
            " descriptor",
            res.stderr,
        )

    def test_accepts_awaited_annotated_and_exec_process_substitutions(
        self,
    ) -> None:
        self._write_fixture(
            "lib/common/checked-proc.sh",
            "with_opt_out() {\n"
            "    local item\n"
            "    while IFS= read -r item; do\n"
            '        echo "${item}"\n'
            "    # lint: allow-unchecked (best-effort)\n"
            "    done < <(find . -type f)\n"
            "    while IFS= read -r item; do\n"
            '        echo "${item}"\n'
            "    done < <(compgen -e) # lint: allow-unchecked\n"
            "    local fd\n"
            "    # lint: allow-unchecked (best-effort)\n"
            "    exec {fd}< <(find . -type f)\n"
            "    exec {fd}<&-\n"
            "}\n"
            "with_exec_fd() {\n"
            "    local proc_fd proc_pid item\n"
            "    exec {proc_fd}< <(find . -type f)\n"
            '    proc_pid="${!}"\n'
            '    while IFS= read -r item <&"${proc_fd}"; do\n'
            '        echo "${item}"\n'
            "    done\n"
            "    exec {proc_fd}<&-\n"
            '    wait "${proc_pid}" || return 1\n'
            "}\n"
            "with_two_exec_loops() {\n"
            "    local find_fd find_pid item\n"
            "    exec {find_fd}< <(find . -type d)\n"
            '    find_pid="${!}"\n'
            '    while IFS= read -r item <&"${find_fd}"; do\n'
            '        echo "${item}"\n'
            "    done\n"
            "    exec {find_fd}<&-\n"
            '    if ! wait "${find_pid}"; then\n'
            "        return 1\n"
            "    fi\n"
            "    exec {find_fd}< <(find . -type f)\n"
            '    find_pid="${!}"\n'
            '    while IFS= read -r item <&"${find_fd}"; do\n'
            '        echo "${item}"\n'
            "    done\n"
            "    exec {find_fd}<&-\n"
            '    wait "${find_pid}" || return 1\n'
            "}\n",
        )
        self._write_fixture(
            "bin/top-level-checked.sh",
            "#!/usr/bin/env bash\n"
            "exec {diff_fd}< <(\n"
            "    find . -type f\n"
            ")\n"
            'diff_pid="${!}"\n'
            'while IFS= read -r line <&"${diff_fd}"; do\n'
            '    echo "${line}"\n'
            "done\n"
            "exec {diff_fd}<&-\n"
            'wait "${diff_pid}"\n',
        )
        res = self._run_invariants()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Shell invariant checks passed for 2 files.", res.stdout)

    def test_detects_bare_assignment_and_piped_cmd_subst_callees(
        self,
    ) -> None:
        self._write_fixture(
            "lib/common/cmdsubst.sh",
            "bare_helper() {\n"
            "    touch a.txt\n"
            "    echo ok\n"
            "}\n"
            "piped_helper() {\n"
            "    touch b.txt\n"
            "    echo ok\n"
            "}\n"
            "main() {\n"
            "    local out1 out2\n"
            '    out1="$(bare_helper arg)" || return 1\n'
            '    out2="$(printf hi | piped_helper arg)" || return 1\n'
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "lib/common/cmdsubst.sh:2: unchecked command in "
            "errexit-suppressed function 'bare_helper'",
            res.stderr,
        )
        self.assertIn(
            "lib/common/cmdsubst.sh:6: unchecked command in "
            "errexit-suppressed function 'piped_helper'",
            res.stderr,
        )

    def test_detects_non_conditional_cmd_subst_callees(self) -> None:
        self._write_fixture(
            "lib/common/noncond_cmdsubst.sh",
            "uncond_helper() {\n"
            "    touch a.txt\n"
            "    printf 'ok\\n'\n"
            "}\n"
            "main() {\n"
            "    local out\n"
            '    out="$(uncond_helper arg)"\n'
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "lib/common/noncond_cmdsubst.sh:2: unchecked command in "
            "errexit-suppressed function 'uncond_helper'",
            res.stderr,
        )

    def test_rejects_subshell_or_and_and_semicolon_bypasses(self) -> None:
        self._write_fixture(
            "lib/common/bypasses.sh",
            "multiline_subshell_bypass() {\n"
            "    (\n"
            "        false\n"
            "    )\n"
            "    true\n"
            "}\n"
            "loop_subshell_bypass() {\n"
            "    for x in 1 2; do\n"
            "        (\n"
            "            false\n"
            "        )\n"
            "    done\n"
            "}\n"
            "single_line_subshell_semi_bypass() {\n"
            "    ( false ); true\n"
            "}\n"
            "or_and_chain_bypass() {\n"
            "    false || true && false\n"
            "    true\n"
            "}\n"
            "semicolon_bypass() {\n"
            "    log_info hi; false\n"
            "    true\n"
            "}\n"
            "checked_subshells_and_chains() {\n"
            "    (\n"
            "        false\n"
            "    ) || return 1\n"
            "    (\n"
            "        false\n"
            "    ) &\n"
            "    false || true && log_info ok\n"
            "    log_info hi; true\n"
            "    (\n"
            "        false\n"
            "    )\n"
            "}\n"
            "main() {\n"
            "    multiline_subshell_bypass || return 1\n"
            "    loop_subshell_bypass || return 1\n"
            "    single_line_subshell_semi_bypass || return 1\n"
            "    or_and_chain_bypass || return 1\n"
            "    semicolon_bypass || return 1\n"
            "    checked_subshells_and_chains || return 1\n"
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        for line, name in (
            (3, "multiline_subshell_bypass"),
            (10, "loop_subshell_bypass"),
            (15, "single_line_subshell_semi_bypass"),
            (18, "or_and_chain_bypass"),
            (22, "semicolon_bypass"),
        ):
            self.assertIn(
                f"lib/common/bypasses.sh:{line}: unchecked command in "
                f"errexit-suppressed function '{name}'",
                res.stderr,
            )
        self.assertNotIn("checked_subshells_and_chains", res.stderr)

    def test_detects_all_new_callback_wrappers(self) -> None:
        self._write_fixture(
            "lib/common/callbacks.sh",
            "fifo_producer() {\n"
            "    touch p.txt\n"
            "    echo ok\n"
            "}\n"
            "fifo_filter() {\n"
            "    touch f.txt\n"
            "    echo ok\n"
            "}\n"
            "stream_producer() {\n"
            "    touch s.txt\n"
            "    echo ok\n"
            "}\n"
            "on_exit_cb() {\n"
            "    touch e.txt\n"
            "    echo ok\n"
            "}\n"
            "on_fail_cb() {\n"
            "    touch x.txt\n"
            "    echo ok\n"
            "}\n"
            "main() {\n"
            "    run_fifo_signing_pipeline sig.asc --filter fifo_filter -- "
            "--output out.bin -- fifo_producer arg\n"
            "    write_and_sign_stream out.bin sig.asc stream_producer arg\n"
            "    register_exit_hook on_exit_cb\n"
            "    register_failure_hook on_fail_cb\n"
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        for line, name in (
            (2, "fifo_producer"),
            (6, "fifo_filter"),
            (10, "stream_producer"),
            (14, "on_exit_cb"),
            (18, "on_fail_cb"),
        ):
            self.assertIn(
                f"lib/common/callbacks.sh:{line}: unchecked command in "
                f"errexit-suppressed function '{name}'",
                res.stderr,
            )

    def test_detects_indirect_array_invocations(self) -> None:
        self._write_fixture(
            "lib/common/arrays.sh",
            "arr_helper() {\n"
            "    touch a.txt\n"
            "    echo ok\n"
            "}\n"
            "append_helper() {\n"
            "    touch b.txt\n"
            "    echo ok\n"
            "}\n"
            "main() {\n"
            "    local -a cmd=(arr_helper --flag)\n"
            '    "${cmd[@]}" || return 1\n'
            "    local -a cmd2=()\n"
            "    cmd2+=(append_helper arg)\n"
            '    if ! "${cmd2[@]}"; then\n'
            "        return 1\n"
            "    fi\n"
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "lib/common/arrays.sh:2: unchecked command in "
            "errexit-suppressed function 'arr_helper'",
            res.stderr,
        )
        self.assertIn(
            "lib/common/arrays.sh:6: unchecked command in "
            "errexit-suppressed function 'append_helper'",
            res.stderr,
        )

    def test_nested_double_quotes_in_cmd_subst_do_not_mask_unchecked(
        self,
    ) -> None:
        self._write_fixture(
            "lib/common/nested_dq.sh",
            "inner_helper() {\n"
            '    run_cmd "$(format_arg "a || b")"\n'
            "    echo done\n"
            "}\n"
            "main() {\n"
            "    inner_helper || return 1\n"
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "lib/common/nested_dq.sh:2: unchecked command in "
            "errexit-suppressed function 'inner_helper'",
            res.stderr,
        )
        parts = lint_errexit_parser.split_top_level(
            'run_cmd "$(format_arg "a || b")"', ("||", "&&")
        )
        self.assertEqual(len(parts), 1)

    def test_inline_comment_cannot_satisfy_mktemp_registration(self) -> None:
        self._write_fixture(
            "lib/common/mktemp_comment.sh",
            "leaked_helper() {\n"
            "    local leaked\n"
            '    leaked="$(mktemp)"\n'
            '    echo ok # register_temp_path "${leaked}"\n'
            "}\n"
            "exempt_helper() {\n"
            "    local allowed_inline allowed_prev\n"
            '    allowed_inline="$(mktemp)" # lint: allow-untracked-mktemp\n'
            "    # lint: allow-untracked-mktemp\n"
            '    allowed_prev="$(mktemp)"\n'
            "}\n",
        )
        res = self._run_invariants()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "lib/common/mktemp_comment.sh:3: mktemp assignment 'leaked' "
            "is not registered",
            res.stderr,
        )
        self.assertNotIn("allowed_inline", res.stderr)
        self.assertNotIn("allowed_prev", res.stderr)


class TestLintShellSyntaxAndLint(unittest.TestCase):
    """Exercise check_shell_syntax_and_lint and LINT_JOBS in lint.sh."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lint-shell-test-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.tmpdir = self.tmp / "tmpdir"
        self.tmpdir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_script(self, name: str, content: str) -> Path:
        path = self.work / name
        path.write_text(content, encoding="utf-8")
        return path

    def _write_mock_shellcheck(self, body: str) -> Path:
        path = self.bin_dir / "shellcheck"
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        path.chmod(0o700)
        return path

    def _run_check(
        self, env_prefix: str = "", use_mock: bool = True
    ) -> subprocess.CompletedProcess[str]:
        path_line = (
            f'export PATH="{self.bin_dir}:${{PATH}}"\n' if use_mock else ""
        )
        script = (
            f'cd "{self.work}"\n'
            f'export TMPDIR="{self.tmpdir}"\n'
            f"{path_line}"
            f"{env_prefix}"
            f'source "{LINT_SH}"\n'
            "check_shell_syntax_and_lint\n"
        )
        return run_bash(script, strict=True)

    def test_missing_shellcheck_reports_clear_error(self) -> None:
        script = (
            f'source "{LINT_SH}"\n'
            'PATH=""\n'
            "check_shell_syntax_and_lint\n"
        )
        res = run_bash(script, strict=True)
        self.assertEqual(res.returncode, 1)
        self.assertIn("ERROR: shellcheck is required", res.stderr)

    def test_resolve_lint_jobs_validation_and_nproc_fallback(self) -> None:
        for bad in ("0", "-1", "abc", "", "1.5"):
            with self.subTest(bad=bad):
                script = (
                    f'source "{LINT_SH}"\n'
                    f'LINT_JOBS="{bad}" _resolve_lint_jobs\n'
                )
                res = run_bash(script, strict=True)
                self.assertEqual(res.returncode, 1)
                self.assertEqual(res.stdout, "")
                self.assertIn(
                    "ERROR: LINT_JOBS must be a positive integer", res.stderr
                )

        script = (
            f'source "{LINT_SH}"\n'
            'unset LINT_JOBS\n'
            'PATH="" _resolve_lint_jobs\n'
        )
        res = run_bash(script, strict=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout.strip(), "1")

    def test_invalid_lint_jobs_rejected_by_check(self) -> None:
        self._write_script("a.sh", "#!/usr/bin/env bash\necho ok\n")
        self._write_mock_shellcheck("exit 0\n")
        for bad in ("0", "nope", ""):
            with self.subTest(bad=bad):
                res = self._run_check(f'export LINT_JOBS="{bad}"\n')
                self.assertEqual(res.returncode, 1)
                self.assertEqual(res.stdout, "")
                self.assertIn(
                    "ERROR: LINT_JOBS must be a positive integer", res.stderr
                )

    def test_serial_fallback_with_lint_jobs_one(self) -> None:
        self._write_script("a.sh", "#!/usr/bin/env bash\necho a\n")
        self._write_script("b.sh", "#!/usr/bin/env bash\necho b\n")
        invocations = self.tmp / "invocations.log"
        self._write_mock_shellcheck(
            f'printf "%s\\n" "$*" >> "{invocations}"\n'
        )
        res = self._run_check("export LINT_JOBS=1\n")
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn(
            "Checked 2 shell scripts with bash -n and shellcheck.",
            res.stdout,
        )
        lines = invocations.read_text(encoding="utf-8").splitlines()
        expected_argv = (
            "--exclude=SC1090,SC2034,SC2154 --external-sources "
            "--severity=warning --shell=bash ./a.sh ./b.sh"
        )
        self.assertEqual(lines, [expected_argv])
        self.assertEqual(list(self.tmpdir.iterdir()), [])

    def test_parallel_passing_runs_and_no_leaked_temp_dirs(self) -> None:
        self._write_script("a.sh", "#!/usr/bin/env bash\necho a\n")
        self._write_script(
            "b.sh", "#!/usr/bin/env bash\n" + ("# pad\n" * 10) + "echo b\n"
        )
        self._write_script(
            "c.sh", "#!/usr/bin/env bash\n" + ("# pad\n" * 30) + "echo c\n"
        )
        active_file = self.tmp / "started"
        concurrent_flag = self.tmp / "concurrent"
        self._write_mock_shellcheck(
            'target="${@: -1}"\n'
            f'if [[ ! -f "{active_file}" ]]; then\n'
            f'    : > "{active_file}"\n'
            "    for _ in 1 2 3 4 5 6 7 8 9 10; do\n"
            f'        [[ -f "{concurrent_flag}" ]] && break\n'
            "        sleep 0.05\n"
            "    done\n"
            "else\n"
            f'    : > "{concurrent_flag}"\n'
            "fi\n"
            'printf "out:%s\\n" "${target}"\n'
            'printf "err:%s\\n" "${target}" >&2\n'
        )

        res = self._run_check("export LINT_JOBS=2\n")
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertTrue(
            concurrent_flag.exists(),
            msg="Expected LINT_JOBS=2 to execute shellcheck concurrently",
        )
        out_lines = [
            line for line in res.stdout.splitlines() if line.startswith("out:")
        ]
        self.assertEqual(out_lines, ["out:./a.sh", "out:./b.sh", "out:./c.sh"])
        err_lines = [
            line for line in res.stderr.splitlines() if line.startswith("err:")
        ]
        self.assertEqual(
            err_lines,
            ["err:./a.sh", "err:./b.sh", "err:./c.sh"],
        )
        self.assertEqual(list(self.tmpdir.iterdir()), [])

        res_capped = self._run_check("export LINT_JOBS=10\n")
        self.assertEqual(res_capped.returncode, 0, msg=res_capped.stderr)
        self.assertEqual(list(self.tmpdir.iterdir()), [])

    def test_parallel_failing_run_replays_deterministic_sorted_output(
        self,
    ) -> None:
        self._write_script("a.sh", "#!/usr/bin/env bash\necho a\n")
        self._write_script(
            "b.sh", "#!/usr/bin/env bash\n" + ("# pad\n" * 10) + "echo b\n"
        )
        self._write_script(
            "c.sh", "#!/usr/bin/env bash\n" + ("# pad\n" * 30) + "echo c\n"
        )
        self._write_mock_shellcheck(
            'target="${@: -1}"\n'
            'case "${target}" in\n'
            "    ./a.sh)\n"
            "        sleep 0.15\n"
            '        printf "out:%s\\n" "${target}"\n'
            '        printf "fail:%s\\n" "${target}" >&2\n'
            "        exit 1\n"
            "        ;;\n"
            "    ./b.sh)\n"
            '        printf "out:%s\\n" "${target}"\n'
            "        exit 0\n"
            "        ;;\n"
            "    ./c.sh)\n"
            '        printf "out:%s\\n" "${target}"\n'
            '        printf "fail:%s\\n" "${target}" >&2\n'
            "        exit 1\n"
            "        ;;\n"
            "esac\n"
        )

        res = self._run_check("export LINT_JOBS=2\n")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(
            res.stdout.splitlines(),
            ["out:./a.sh", "out:./b.sh", "out:./c.sh"],
        )
        fail_lines = [
            line
            for line in res.stderr.splitlines()
            if line.startswith("fail:")
        ]
        self.assertEqual(
            fail_lines,
            ["fail:./a.sh", "fail:./c.sh"],
        )
        self.assertEqual(list(self.tmpdir.iterdir()), [])


class TestLintPythonSyntax(unittest.TestCase):
    """Exercise check_python_syntax in lint.sh."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lint-py-syntax-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_py_syntax(self) -> subprocess.CompletedProcess[str]:
        script = (
            f'cd "{self.tmp}"\n'
            f'source "{LINT_SH}"\n'
            "check_python_syntax\n"
        )
        return run_bash(script, strict=True)

    def test_valid_python_files_pass_without_pycache(self) -> None:
        (self.tmp / "ok.py").write_text("x = 1 + 2\n", encoding="utf-8")
        res = self._run_py_syntax()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Checked 1 Python files with py_compile.", res.stdout)
        self.assertEqual(list(self.tmp.rglob("__pycache__")), [])

    def test_syntax_broken_python_file_fails_without_pycache(self) -> None:
        (self.tmp / "broken.py").write_text("def bad(:\n", encoding="utf-8")
        res = self._run_py_syntax()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("SyntaxError", res.stderr)
        self.assertEqual(list(self.tmp.rglob("__pycache__")), [])

    def test_missing_python_files_errors(self) -> None:
        res = self._run_py_syntax()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR: No .py files found", res.stderr)


class TestLintCli(unittest.TestCase):
    """Exercise lint.sh CLI help and option error handling."""

    def _run_lint(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(LINT_SH), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_help_flags_exit_zero_and_document_options(self) -> None:
        short_res = self._run_lint("-h")
        long_res = self._run_lint("--help")
        self.assertEqual(short_res.returncode, 0, msg=short_res.stderr)
        self.assertEqual(long_res.returncode, 0, msg=long_res.stderr)
        self.assertEqual(short_res.stderr, "")
        self.assertEqual(long_res.stderr, "")
        self.assertEqual(short_res.stdout, long_res.stdout)
        for token in (
            "Usage: ./lint.sh [options]",
            "Options:",
            "--help, -h",
            "--lint-only",
            "Environment:",
            "LINT_JOBS",
            "Exit codes:",
        ):
            self.assertIn(token, short_res.stdout)
        self.assertLess(
            short_res.stdout.index("--help, -h"),
            short_res.stdout.index("--lint-only"),
        )

    def test_unknown_options_print_error_and_usage_to_stderr(self) -> None:
        for flag in ("--unknown", "-x"):
            with self.subTest(flag=flag):
                res = self._run_lint(flag)
                self.assertEqual(res.returncode, 1)
                self.assertEqual(res.stdout, "")
                self.assertIn(f"ERROR: Unknown option: {flag}", res.stderr)
                self.assertIn("Usage: ./lint.sh [options]", res.stderr)


class TestBashLineScanner(unittest.TestCase):
    """Direct unit tests for the shared BashLineScanner."""

    def test_apostrophes_in_double_quotes_and_comments_do_not_flip_quote(
        self,
    ) -> None:
        scanner = lint_checks.BashLineScanner()
        lines = [
            'echo "don\'t break"',
            'echo "$(echo "still don\'t")"',
            'echo "escaped \\" quote and don\'t"',
            "echo ok # don't treat comment apostrophe as quote",
            "echo ok;# also don't flip",
            "echo ${#arr[@]} # ${#arr[@]} is not a comment; don't flip",
            r"echo unquoted\'apostrophe",
            r"echo $'ansi-c with \' escaped quote'",
        ]
        for lineno, line in enumerate(lines, start=1):
            scanned = scanner.scan_line(lineno, line)
            self.assertFalse(scanned.started_in_single_quote, msg=line)
            self.assertFalse(scanned.ended_in_single_quote, msg=line)
            self.assertFalse(scanner.in_double_quote, msg=line)

    def test_trailing_backslash_parity(self) -> None:
        self.assertFalse(lint_checks.has_odd_trailing_backslashes("echo ok"))
        self.assertTrue(lint_checks.has_odd_trailing_backslashes("echo a \\"))
        self.assertFalse(
            lint_checks.has_odd_trailing_backslashes("echo a \\\\")
        )
        self.assertTrue(
            lint_checks.has_odd_trailing_backslashes("echo a \\\\\\")
        )

        scanner = lint_checks.BashLineScanner()
        even_bs = scanner.scan_line(1, "echo a \\\\")
        self.assertFalse(even_bs.continues_backslash)
        self.assertFalse(even_bs.continues_operator)

        odd_bs = scanner.scan_line(2, "echo a \\")
        self.assertTrue(odd_bs.continues_backslash)
        self.assertTrue(odd_bs.continues_operator)

        comment_bs = scanner.scan_line(3, "echo a # trailing \\")
        self.assertFalse(comment_bs.continues_backslash)
        self.assertFalse(comment_bs.continues_operator)

    def test_multiline_single_quotes_and_heredocs(self) -> None:
        scanner = lint_checks.BashLineScanner()
        s1 = scanner.scan_line(1, "msg='start <<FAKE")
        self.assertFalse(s1.started_in_single_quote)
        self.assertTrue(s1.ended_in_single_quote)
        self.assertFalse(s1.started_heredoc)

        s2 = scanner.scan_line(2, "  still in single quote")
        self.assertTrue(s2.started_in_single_quote)
        self.assertTrue(s2.ended_in_single_quote)

        s3 = scanner.scan_line(3, "  end'")
        self.assertTrue(s3.started_in_single_quote)
        self.assertFalse(s3.ended_in_single_quote)

        s4 = scanner.scan_line(4, 'cat <<< "here-string"')
        self.assertFalse(s4.started_heredoc)

        s5 = scanner.scan_line(5, "cat <<-'EOF'")
        self.assertTrue(s5.started_heredoc)

        s6 = scanner.scan_line(6, "  don't flip inside heredoc")
        self.assertTrue(s6.in_heredoc)

        s7 = scanner.scan_line(7, "    EOF")
        self.assertTrue(s7.in_heredoc)

        s8 = scanner.scan_line(8, "echo after")
        self.assertFalse(s8.in_heredoc)
        self.assertFalse(s8.started_in_single_quote)


class TestLintScannerRegressions(unittest.TestCase):
    """Direct regression tests for apostrophes and even backslashes."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lint-regress-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_fixture(self, rel_path: str, content: str) -> Path:
        path = self.tmp / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _run_check(
        self, fn: object
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = fn(self.tmp)  # type: ignore[operator]
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_apostrophes_do_not_bypass_style_or_invariants(self) -> None:
        self._write_fixture(
            "bin/apostrophe.sh",
            "#!/usr/bin/env bash\n"
            'echo "don\'t bypass style or invariants"\n'
            "echo ok # inline comment with it's apostrophe\n"
            "  echo bad_indent_after_apostrophe\n"
            "required_commands=(\n"
            '    "rm"\n'
            ")\n"
            "source lib/common.sh\n"
            "trap cleanup EXIT\n"
            'leaked="$(mktemp)"\n',
        )

        style_rc, _, style_err = self._run_check(lint_checks.check_style_rules)
        self.assertEqual(style_rc, 1)
        self.assertIn(
            "bin/apostrophe.sh:4: indentation 2 is not a multiple of 4 spaces",
            style_err,
        )

        inv_rc, _, inv_err = self._run_check(
            lint_checks.check_shell_invariants
        )
        self.assertEqual(inv_rc, 1)
        self.assertIn(
            "bin/apostrophe.sh:5: declares required_commands=(", inv_err
        )
        self.assertIn(
            "bin/apostrophe.sh:9: top-level EXIT trap overwrites", inv_err
        )
        self.assertIn(
            "bin/apostrophe.sh:10: mktemp assignment 'leaked' is not "
            "registered",
            inv_err,
        )

    def test_even_trailing_backslashes_do_not_suppress_indent_check(
        self,
    ) -> None:
        self._write_fixture(
            "even_bs.sh",
            "#!/usr/bin/env bash\n"
            "echo literal_backslash \\\\\n"
            "  echo bad_indent_after_even_backslashes\n",
        )
        rc, _, stderr = self._run_check(lint_checks.check_style_rules)
        self.assertEqual(rc, 1)
        self.assertIn(
            "even_bs.sh:3: indentation 2 is not a multiple of 4 spaces",
            stderr,
        )


class TestLintChecksPyYaml(unittest.TestCase):
    """Verify lib/lint_checks.py --help and missing-PyYAML handling."""

    def test_help_succeeds_without_pyyaml(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import runpy, sys; "
                    "sys.modules['yaml'] = None; "
                    "sys.argv = [sys.argv[1], '--help']; "
                    "runpy.run_path(sys.argv[0], run_name='__main__')"
                ),
                str(LINT_CHECKS_PY),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertIn("workflow-yaml", proc.stdout)
        self.assertIn("errexit", proc.stdout)

    def test_workflow_yaml_reports_missing_pyyaml(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.dict(sys.modules, {"yaml": None}),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = lint_checks.check_workflow_yaml(REPO_ROOT)
        self.assertEqual(rc, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue().strip(),
            "ERROR: PyYAML (python3-yaml) is required for "
            "workflow-yaml checks",
        )


@unittest.skipUnless(HAS_YAML, "PyYAML is required for workflow-yaml tests")
class TestLintWorkflowYaml(unittest.TestCase):
    """Direct unit tests for lib/lint_checks.py workflow-yaml validation."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lint-yaml-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_fixture(self, rel_path: str, content: str) -> Path:
        path = self.tmp / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _run_yaml_check(self) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = lint_checks.check_workflow_yaml(self.tmp)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_valid_workflow_and_action_pass(self) -> None:
        self._write_fixture(
            ".github/workflows/ci.yml",
            "name: CI\n"
            "jobs:\n"
            "  test:\n"
            "    steps:\n"
            "      - name: Run\n"
            "        run: |\n"
            '          echo "${{ github.ref }}"\n',
        )
        self._write_fixture(
            ".github/actions/demo/action.yml",
            "name: Demo\n"
            "runs:\n"
            "  using: composite\n"
            "  steps:\n"
            "    - name: Step\n"
            "      shell: bash\n"
            "      run: echo ok\n",
        )
        rc, stdout, stderr = self._run_yaml_check()
        self.assertEqual(rc, 0, msg=stderr)
        self.assertIn(
            "Validated 2 YAML files and 2 inline run blocks.", stdout
        )

    def test_missing_yaml_files_errors(self) -> None:
        rc, _, stderr = self._run_yaml_check()
        self.assertEqual(rc, 1)
        self.assertIn("ERROR: No workflow or action YAML files found", stderr)

    def test_rejects_tabs_long_lines_and_bash_syntax_errors(self) -> None:
        long_line = "echo " + ("x" * 76)
        self._write_fixture(
            ".github/workflows/bad.yml",
            "name: Bad\n"
            "jobs:\n"
            "  lint:\n"
            "    steps:\n"
            "      - name: Broken\n"
            "        run: |\n"
            "          echo ok\n"
            "          echo\ttab\n"
            f"          {long_line}\n"
            "          if true; then\n",
        )
        rc, _, stderr = self._run_yaml_check()
        self.assertEqual(rc, 1)
        self.assertIn("tab character not allowed", stderr)
        self.assertIn("exceeds 80 columns (81)", stderr)
        self.assertIn("bash -n failed:", stderr)

    def test_rejects_non_mapping_yaml(self) -> None:
        self._write_fixture(".github/workflows/list.yml", "- item1\n- item2\n")
        rc, _, stderr = self._run_yaml_check()
        self.assertEqual(rc, 1)
        self.assertIn(
            ".github/workflows/list.yml did not parse to a YAML mapping",
            stderr,
        )

    def test_rejects_malformed_yaml_without_traceback(self) -> None:
        self._write_fixture(
            ".github/workflows/broken.yml",
            "name: Broken\njobs: [unclosed\n",
        )
        rc, _, stderr = self._run_yaml_check()
        self.assertEqual(rc, 1)
        self.assertIn(".github/workflows/broken.yml", stderr)
        self.assertIn("failed to parse YAML:", stderr)

    def test_more_than_50_workflow_yaml_violations_are_truncated(
        self,
    ) -> None:
        long_line = "echo " + ("x" * 76)
        body = "\n".join(f"          {long_line}" for _ in range(55))
        self._write_fixture(
            ".github/workflows/many.yml",
            "name: Many\n"
            "jobs:\n"
            "  lint:\n"
            "    steps:\n"
            "      - name: Wide\n"
            "        run: |\n"
            f"{body}\n",
        )
        rc, _, stderr = self._run_yaml_check()
        self.assertEqual(rc, 1)
        self.assertIn("[lint/Wide]:L1: exceeds 80 columns (81)", stderr)
        self.assertIn("[lint/Wide]:L50: exceeds 80 columns (81)", stderr)
        self.assertNotIn("[lint/Wide]:L51:", stderr)
        self.assertIn(
            "ERROR: ... and 5 more workflow YAML violations", stderr
        )


class TestLintSinglePassScanning(unittest.TestCase):
    """Verify check_shell_invariants reads and scans each .sh file once."""

    def test_check_shell_invariants_scans_each_repo_script_once(
        self,
    ) -> None:
        expected_files = sorted(
            p
            for p in REPO_ROOT.rglob("*.sh")
            if ".git" not in p.relative_to(REPO_ROOT).parts
            and "tests" not in p.relative_to(REPO_ROOT).parts
            and p.is_file()
        )
        read_count = 0
        scan_count = 0
        orig_read_text = Path.read_text
        orig_scanner_cls = lint_scanner.BashLineScanner

        def counting_read_text(
            self_path: Path,
            encoding: str | None = None,
            errors: str | None = None,
        ) -> str:
            nonlocal read_count
            if self_path.suffix == ".sh":
                read_count += 1
            return orig_read_text(
                self_path, encoding=encoding, errors=errors
            )

        class CountingScanner(orig_scanner_cls):
            def __init__(self) -> None:
                nonlocal scan_count
                scan_count += 1
                super().__init__()

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(Path, "read_text", counting_read_text),
            mock.patch.object(
                lint_scanner, "BashLineScanner", CountingScanner
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = lint_checks.check_shell_invariants(REPO_ROOT)

        self.assertEqual(rc, 0, msg=stderr.getvalue())
        self.assertEqual(read_count, len(expected_files))
        self.assertEqual(scan_count, len(expected_files))


class TestErrexitHelpers(unittest.TestCase):
    """Direct unit tests for shared quote helpers and errexit analyzers."""

    def test_shared_quote_helpers_and_func_def_regex(self) -> None:
        self.assertEqual(
            lint_scanner.skip_quoted_or_escape(r"\"abc", 0), 2
        )
        self.assertEqual(
            lint_scanner.skip_quoted_or_escape("'hello' rest", 0), 7
        )
        self.assertEqual(
            lint_scanner.skip_quoted_or_escape(r"$'a\'b' rest", 0), 7
        )
        self.assertEqual(
            lint_scanner.skip_quoted_or_escape(r'"a\"b" rest', 0), 6
        )
        out: list[str] = []
        end = lint_scanner.read_quoted_word_part(r'a\"b" rest', 0, '"', out)
        self.assertEqual(end, 5)
        self.assertEqual("".join(out), 'a"b')
        match = lint_scanner.FUNC_DEF_RE.match("my_helper() {")
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group(1), "my_helper")

    def test_split_top_level_and_contains_cmd_subst(self) -> None:
        parts = lint_errexit_parser.split_top_level(
            '[[ a == "b||c" ]] && run_cmd "$(foo || bar)" || return 1',
            ("||", "&&"),
        )
        self.assertEqual(
            parts,
            [
                ('[[ a == "b||c" ]]', "&&"),
                ('run_cmd "$(foo || bar)"', "||"),
                ("return 1", ""),
            ],
        )
        self.assertTrue(lint_errexit_parser.contains_cmd_subst('x="$(date)"'))
        self.assertTrue(lint_errexit_parser.contains_cmd_subst("x=`date`"))
        self.assertFalse(
            lint_errexit_parser.contains_cmd_subst("x='$(not_a_subst)'")
        )
        self.assertFalse(
            lint_errexit_parser.contains_cmd_subst("x=$((1 + 2))")
        )

    def test_strip_redirs_and_prefixes(self) -> None:
        words = lint_errexit_parser.strip_redirs_and_prefixes(
            'FOO=1 ! time my_func "arg 1" > "/tmp/out file" arg2'
        )
        self.assertEqual(words, ["my_func", "arg 1", "arg2"])

    def test_extract_suppressed_and_all_calls(self) -> None:
        known = {"fn_a", "fn_b", "fn_c", "fn_d", "fn_e"}
        suppressed = lint_errexit.extract_suppressed_calls(
            "if fn_a; then fn_b; fi; retry_command 3 1 fn_c; ! fn_d; "
            'out="$(fn_e)"',
            known,
        )
        self.assertEqual(suppressed, {"fn_a", "fn_c", "fn_d", "fn_e"})
        all_calls = lint_errexit.extract_all_calls(
            "if fn_a; then fn_b; fi", known
        )
        self.assertEqual(all_calls, {"fn_a", "fn_b"})

    def test_compute_tail_indices(self) -> None:
        lines = [
            "helper() {",
            "    if true; then",
            "        cmd_a",
            "        cmd_b",
            "    else",
            "        cmd_c",
            "    fi",
            "    for x in 1 2; do",
            "        loop_cmd",
            "    done",
            "    (",
            "        sub_a",
            "        sub_unchecked",
            "    )",
            "    (",
            "        sub_b",
            "        sub_checked",
            "    ) || return 1",
            "    (",
            "        sub_final",
            "    )",
            "}",
        ]
        scanned = lint_scanner.scan_bash_lines(lines)
        funcs, _ = lint_errexit_parser.extract_file_units(scanned, "lib/x.sh")
        self.assertEqual(len(funcs), 1)
        tail = lint_errexit.compute_tail_indices(funcs[0].stmts)
        tail_codes = {funcs[0].stmts[i].code for i in tail}
        self.assertEqual(tail_codes, {"sub_checked", "sub_final"})

    def test_benign_command_and_exec_fd_allowlist(self) -> None:
        self.assertTrue(
            lint_errexit.is_benign_command_segment("exec {proc_fd}>&-")
        )
        self.assertFalse(
            lint_errexit.is_benign_command_segment("exec /bin/false")
        )
        self.assertTrue(
            lint_errexit.is_benign_command_segment('local x="pure"')
        )
        self.assertFalse(
            lint_errexit.is_benign_command_segment('local x="$(date)"')
        )
        self.assertTrue(
            lint_errexit.is_benign_command_segment('printf "%s\\n" ok')
        )
        self.assertTrue(
            lint_errexit.is_benign_command_segment('printf "err\\n" >&2')
        )
        self.assertTrue(
            lint_errexit.is_benign_command_segment('echo "err" >&2')
        )
        self.assertFalse(
            lint_errexit.is_benign_command_segment('printf "%s\\n" ok > /tmp/f')
        )
        self.assertTrue(
            lint_errexit.is_benign_or_checked_stmt("mkdir -p /tmp/x || return")
        )
        self.assertFalse(
            lint_errexit.is_benign_or_checked_stmt("mkdir -p /tmp/x")
        )
        self.assertFalse(
            lint_errexit.is_benign_or_checked_stmt("false || true && false")
        )
        self.assertFalse(
            lint_errexit.is_benign_or_checked_stmt("false || false && true")
        )
        self.assertTrue(
            lint_errexit.is_benign_or_checked_stmt(
                "false || true && log_info ok"
            )
        )
        self.assertFalse(
            lint_errexit.is_benign_or_checked_stmt("log_info hi; false")
        )
        self.assertFalse(
            lint_errexit.is_benign_or_checked_stmt(
                "( false ); true", allow_tail_substmt=True
            )
        )
        self.assertTrue(
            lint_errexit.is_benign_or_checked_stmt(
                "log_info hi; false", allow_tail_substmt=True
            )
        )

    def test_resolve_func_defs_precedence(self) -> None:
        f_lib = lint_errexit_parser.FuncDef("dup", "lib/common/a.sh", 1)
        f_bin = lint_errexit_parser.FuncDef("dup", "bin/b.sh", 1)
        by_name = {"dup": [f_lib, f_bin]}
        self.assertEqual(
            lint_errexit.resolve_func_defs("dup", "bin/b.sh", by_name),
            [f_bin],
        )
        self.assertEqual(
            lint_errexit.resolve_func_defs("dup", "bin/other.sh", by_name),
            [f_lib],
        )


if __name__ == "__main__":
    unittest.main()
