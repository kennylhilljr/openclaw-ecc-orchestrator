"""Deterministic, read-only semantic linting for orchestration plans."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from functools import lru_cache

from ..gates.runner import INLINE_CODE_FLAGS
from .dag import analyze_plan, normalize_units
from ..tasks.scope import (
    glob_match,
    is_glob,
    normalize,
    scope_contains,
    unsafe_path_reason,
)


_PATH_SUFFIXES = (
    ".c",
    ".cc",
    ".cpp",
    ".go",
    ".java",
    ".js",
    ".json",
    ".jsx",
    ".md",
    ".py",
    ".rs",
    ".sh",
    ".toml",
    ".ts",
    ".tsx",
    ".yaml",
    ".yml",
)

# These options name files created by common acceptance tools.  Keep this
# allowlist explicit: treating every option argument as an output would hide
# genuine input-path mistakes (for example, pytest's ``--rootdir``).
_OUTPUT_PATH_FLAGS = {
    "--html",
    "--json-report-file",
    "--junit-xml",
    "--junitxml",
    "--log-file",
    "--output",
    "--output-file",
    "-o",
}

# These options take a test name pattern, not a path.  ``unittest discover``
# matches ``-p`` against file names (``-p test_iwb.py``), and ``-k`` selects
# tests by name in both tools.  pytest's ``-p`` names a plugin module.
_PATTERN_FLAGS = {
    "pytest": {"-k", "-p"},
    "unittest": {"-k", "-p", "--pattern"},
}


def _finding(code, message, *, unit_ids=(), paths=()):
    return {"code": code, "message": message, "unit_ids": sorted(unit_ids), "paths": sorted(paths)}


def _digest(findings):
    raw = json.dumps(findings, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _ancestors(ids, deps):
    result = {}
    for uid in ids:
        found, pending = set(), list(deps.get(uid, ()))
        while pending:
            dep = pending.pop()
            if dep not in found:
                found.add(dep)
                pending.extend(deps.get(dep, ()))
        result[uid] = found
    return result


def _patterns_overlap(left, right, target_paths):
    # Existing paths give exact, slash-sensitive evidence. Literal directory
    # containment also detects planned paths which do not exist at the target.
    if any(scope_contains(p, left) and scope_contains(p, right) for p in target_paths):
        return True
    for a in left:
        for b in right:
            if not is_glob(a) and not is_glob(b):
                na, nb = normalize(a).rstrip("/"), normalize(b).rstrip("/")
                if na == nb or na.startswith(nb + "/") or nb.startswith(na + "/"):
                    return True
            elif not is_glob(a) and (glob_match(normalize(a), b) or glob_match(normalize(a) + "/x", b)):
                return True
            elif not is_glob(b) and (glob_match(normalize(b), a) or glob_match(normalize(b) + "/x", a)):
                return True
            elif is_glob(a) and is_glob(b):
                # A target snapshot cannot prove overlap for files that both
                # units intend to add. Generate concrete strings from each
                # pattern and accept only a real witness matched by both.
                if any(glob_match(witness, b) for witness in _glob_witnesses(a)):
                    return True
                if any(glob_match(witness, a) for witness in _glob_witnesses(b)):
                    return True
    return False


@lru_cache(maxsize=4096)
def _glob_witnesses(pattern):
    """Return bounded concrete paths that are guaranteed to match pattern."""
    pattern = normalize(pattern)
    witnesses = [""]
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            choices, index = ("", "x/"), index + 3
        elif pattern.startswith("**", index):
            choices, index = ("", "x"), index + 2
        elif pattern[index] == "*":
            choices, index = ("", "x"), index + 1
        elif pattern[index] == "?":
            choices, index = ("x",), index + 1
        else:
            choices, index = (pattern[index],), index + 1
        witnesses = [prefix + choice for prefix in witnesses for choice in choices][:64]
    return tuple(witness for witness in witnesses if glob_match(witness, pattern))


def _path_present(path, target_paths):
    """Return whether a literal directory or pattern exists in the target tree."""
    path = normalize(path).rstrip("/")
    if path in {"", "."}:
        return True
    if is_glob(path):
        return any(glob_match(target_path, path) for target_path in target_paths)
    return any(
        target_path == path or target_path.startswith(path + "/")
        for target_path in target_paths
    )


def _scope_parent(path, scope):
    """Return whether a literal directory contains a file in ``scope``."""
    path = normalize(path).rstrip("/")
    if not path or is_glob(path):
        return False
    for entry in scope:
        if not isinstance(entry, str):
            continue
        literal = _glob_literal_prefix(entry) if is_glob(entry) else normalize(entry)
        if literal.startswith(path + "/"):
            return True
    return False


def _target_in_scope(path, scope):
    """Match a path obtained from Git without repeating user-input safety work."""
    if not scope:
        return True
    for entry in scope:
        prefix = _glob_literal_prefix(entry)
        if prefix and not path.startswith(prefix):
            continue
        if glob_match(path, entry):
            return True
        if not is_glob(entry):
            base = normalize(entry).rstrip("/")
            if base and (path == base or path.startswith(base + "/")):
                return True
    return False


@lru_cache(maxsize=4096)
def _glob_literal_prefix(pattern):
    pattern = normalize(pattern)
    wildcard = min((pattern.find(char) for char in "*?" if char in pattern), default=-1)
    return pattern[:wildcard] if wildcard >= 0 else ""


def _looks_like_repository_path(token):
    """Recognize path-shaped command arguments without running the command."""
    if "://" in token:
        return False
    normalized = token.replace("\\", "/")
    return (
        "/" in normalized
        or normalized.startswith((".", "~"))
        or normalized.lower().endswith(_PATH_SUFFIXES)
        or normalized in {"docs", "schemas", "scripts", "src", "tests"}
    )


def _argument_paths(tokens, program):
    """Extract path-shaped arguments, excluding an interpreter's inline code."""
    paths = []
    skip_next = False
    module_next = False
    inline_flags = INLINE_CODE_FLAGS.get(program, set())
    pattern_flags = _PATTERN_FLAGS.get("pytest" if program == "py.test" else program, set())
    for token in tokens:
        if module_next:
            module_next = False
            pattern_flags = _PATTERN_FLAGS.get(token, pattern_flags)
            continue
        if skip_next:
            skip_next = False
            continue
        if token in pattern_flags:
            skip_next = True
            continue
        if any(
            flag.startswith("--") and token.startswith(flag + "=")
            for flag in pattern_flags
        ):
            continue
        if token in inline_flags:
            skip_next = True
            continue
        if any(flag.startswith("--") and token.startswith(flag + "=") for flag in inline_flags):
            continue
        if token in _OUTPUT_PATH_FLAGS:
            skip_next = True
            continue
        if any(
            flag.startswith("--") and token.startswith(flag + "=")
            for flag in _OUTPUT_PATH_FLAGS
        ):
            continue
        if token == "-m" and not pattern_flags:
            # ``python -m unittest`` and ``python -m pytest`` select the
            # pattern options of the module that follows.
            module_next = True
            continue
        if token in {"--command", "-m"}:
            # Module names and non-interpreter inline commands are not paths.
            skip_next = True
            continue
        if token.startswith("-"):
            if "=" not in token:
                continue
            token = token.split("=", 1)[1]
        token = token.split("::", 1)[0]
        if token.endswith("/..."):
            token = token[:-3] + "**"
        if token and _looks_like_repository_path(token):
            paths.append(token)
    return paths


def _segment_paths(tokens):
    """Extract paths from one simple command, including an ``env`` wrapper."""
    paths = []
    index = 0
    while index < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[index]):
        index += 1
    if index >= len(tokens):
        return paths

    program = re.sub(r"[-_]?\d[\d.]*$", "", tokens[index].rsplit("/", 1)[-1].lower())
    index += 1
    if program == "env":
        while index < len(tokens):
            token = tokens[index]
            if token == "--":
                index += 1
                break
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
                index += 1
                continue
            if token in {"-u", "--unset"}:
                index += 2
                continue
            if token.startswith("--unset="):
                index += 1
                continue
            if token in {"-C", "--chdir"}:
                if index + 1 < len(tokens):
                    paths.extend(_argument_paths([tokens[index + 1]], ""))
                index += 2
                continue
            if token.startswith("--chdir="):
                paths.extend(_argument_paths([token.split("=", 1)[1]], ""))
                index += 1
                continue
            if token.startswith("-C") and token != "-C":
                paths.extend(_argument_paths([token[2:]], ""))
                index += 1
                continue
            if token in {"-S", "--split-string"}:
                if index + 1 < len(tokens):
                    paths.extend(_command_paths(tokens[index + 1]))
                return paths
            if token.startswith("--split-string="):
                paths.extend(_command_paths(token.split("=", 1)[1]))
                return paths
            if token.startswith("-"):
                index += 1
                continue
            break
        if index >= len(tokens):
            return paths
        program = re.sub(r"[-_]?\d[\d.]*$", "", tokens[index].rsplit("/", 1)[-1].lower())
        index += 1

    paths.extend(_argument_paths(tokens[index:], program))
    return paths


_NOOP_PROGRAMS = frozenset({"true", ":", "echo", "printf", "exit", "sleep"})
_MASKING_TAILS = frozenset({"true", ":"})
_SHELL_PROGRAMS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_UNSUPPORTED_WORDS = frozenset({
    "!", "[[", "case", "coproc", "do", "done", "elif", "else", "esac", "fi", "for",
    "function", "if", "select", "then", "until", "while",
})
# Words that close a part of a compound command, and so end the list before them.
_CLOSING_WORDS = frozenset({"}", "then", "elif", "else", "fi", "do", "done", "esac"})
# The operators that end a branch of ``case``.
_BRANCH_ENDS = (";;&", ";;", ";&")
# Inside a compound command these can end the shell or change its options, and
# the reader does not follow which parts of the compound run.
_UNFOLLOWED_IN_COMPOUND = frozenset({"exit", "set", "eval", "source", "."})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
# Where ``builtin`` is known to work. dash has none, ``sh`` may be dash, and
# ksh's differs. None is the command itself, outside any nested shell.
_BUILTIN_SHELLS = frozenset({None, "bash", "zsh"})
_MAX_SHELL_DEPTH = 5
# One budget for groups and nested shells together, so that no command can
# reach Python's recursion limit.
_MAX_NESTING = 25

# Longest first, so the reader can take the first prefix that matches.
_LIST_OPERATORS = ("&&", "||", *_BRANCH_ENDS, "|&", ";", "|", "&", "(", ")", "\n")
_REDIRECTIONS = ("&>>", "<<<", "<<", "&>", ">>", ">&", "<&", ">|", "<>", ">", "<")

# Stands for a ``$?`` that the shell reading the text expands. A single-quoted or
# escaped one stays as text, for a nested shell to expand. No command can hold
# a NUL character, so it cannot clash.
_STATUS = "\0"
_STATUS_EXPANSION = re.compile(r"\$(?:\?|\{\?\})")


class _Unsupported(Exception):
    """Shell text that the status reader does not judge."""


def _closing(text, index, close, depth=0):
    """Return the position after the ``close`` that ends a nested expansion."""
    if depth > _MAX_NESTING:
        raise _Unsupported
    opened = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == close and not opened:
            return index + 1
        # Inside double quotes an apostrophe is an ordinary character.
        quotes = "`" if close == '"' else "'\"`"
        if close == '"' and text.startswith("$(", index):
            index = _closing(text, index + 2, ")", depth + 1)
            continue
        if close != "`" and char in quotes:
            index = _closing_quote(text, index, depth + 1)
            continue
        if close == ")":
            opened += {"(": 1, ")": -1}.get(char, 0)
        index += 1
    raise _Unsupported


def _closing_quote(text, index, depth):
    quote = text[index]
    if quote == "'":
        end = text.find("'", index + 1)
        if end < 0:
            raise _Unsupported
        return end + 1
    return _closing(text, index + 1, quote, depth)


def _expand_double_quoted(body):
    """Return the word text of a double-quoted ``body`` and whether it runs commands."""
    parts, substitutes, index = [], False, 0
    while index < len(body):
        expansion = _STATUS_EXPANSION.match(body, index)
        if body[index] == "\\" and body[index + 1:index + 2] in {"\\", '"', "$", "`", "\n"}:
            if body[index + 1] != "\n":
                parts.append(body[index + 1])
            index += 2
        elif body.startswith("$$", index):
            parts.append("$$")
            index += 2
        elif expansion:
            parts.append(_STATUS)
            index = expansion.end()
        elif body[index] == "`" or body.startswith("$(", index):
            end = (_closing(body, index + 1, "`") if body[index] == "`"
                   else _closing(body, index + 2, ")"))
            parts.append(body[index:end])
            substitutes = True
            index = end
        else:
            parts.append(body[index])
            index += 1
    return "".join(parts), substitutes


def _read_shell(text):
    """Split shell text into ``(kind, value, quoted, substitutes)`` tokens.

    ``kind`` is ``word``, ``op``, ``redirect`` or ``arith``, a whole
    ``(( ... ))``. Unlike ``shlex``, this keeps
    quoted operators apart from real ones, and drops comments and redirections
    with their targets. A ``$?`` that this shell expands reads as ``_STATUS``.
    """
    if _STATUS in text:
        raise _Unsupported
    tokens = []
    word, quoted, substitutes, active = [], False, False, False
    redirect_target = False

    def finish():
        nonlocal word, quoted, substitutes, active, redirect_target
        if active:
            if redirect_target:
                redirect_target = False
            else:
                tokens.append(("word", "".join(word), quoted, substitutes))
        word, quoted, substitutes, active = [], False, False, False

    index = 0
    while index < len(text):
        char = text[index]
        if text.startswith("\\\n", index):
            index += 2
            continue
        if char in " \t\r":
            finish()
            index += 1
            continue
        if char == "#" and not active:
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
            continue
        expansion = _STATUS_EXPANSION.match(text, index)
        if expansion or text.startswith("$$", index):
            word.append(_STATUS if expansion else "$$")
            active = True
            index = expansion.end() if expansion else index + 2
            continue
        if text.startswith(("$(", "${", "<(", ">("), index) or char == "`":
            if char == "`":
                end = _closing(text, index + 1, "`")
            else:
                end = _closing(text, index + 2, "}" if text[index + 1] == "{" else ")")
            word.append(text[index:end])
            substitutes = substitutes or not text.startswith("${", index)
            active = True
            index = end
            continue
        redirection = next((op for op in _REDIRECTIONS if text.startswith(op, index)), None)
        if redirection:
            if redirection == "<<":
                raise _Unsupported
            # A number written against the operator is its file descriptor.
            if active and not quoted and "".join(word).isdigit():
                word, active = [], False
            finish()
            if redirect_target:
                raise _Unsupported
            tokens.append(("redirect", redirection, False, False))
            redirect_target = True
            index += len(redirection)
            continue
        if text.startswith("((", index):
            finish()
            end = _closing(text, index + 2, ")")
            # Without ``))`` these are nested subshells, which are not judged.
            if redirect_target or text[end:end + 1] != ")":
                raise _Unsupported
            tokens.append(("arith", text[index:end + 1], False, False))
            index = end + 1
            continue
        operator = next((op for op in _LIST_OPERATORS if text.startswith(op, index)), None)
        if operator:
            finish()
            if redirect_target:
                raise _Unsupported
            tokens.append(("op", operator, False, False))
            index += len(operator)
            continue
        active = True
        if char == "\\":
            if index + 1 >= len(text):
                raise _Unsupported
            word.append(text[index + 1])
            quoted = True
            index += 2
        elif char == "'":
            end = _closing_quote(text, index, 0)
            word.append(text[index + 1:end - 1])
            quoted = True
            index = end
        elif char == '"':
            end = _closing_quote(text, index, 0)
            value, runs = _expand_double_quoted(text[index + 1:end - 1])
            substitutes = substitutes or runs
            word.append(value)
            quoted = True
            index = end
        else:
            word.append(char)
            index += 1
    finish()
    if redirect_target:
        raise _Unsupported
    return tokens


def _child_status(kind):
    """The status a parent sees: ``exit`` ends only the child shell."""
    return "ok" if kind in {"ok", "xok"} else "fail"


def _set_options(arguments, errexit, pipefail):
    """The errexit and pipefail options after ``set`` with ``arguments``."""
    index = 0
    while index < len(arguments):
        flags = arguments[index]
        index += 1
        if flags == "--" or flags[:1] not in {"-", "+"}:
            break
        enabled = flags[0] == "-"
        if "e" in flags:
            errexit = enabled
        if "o" in flags and index < len(arguments):
            if arguments[index] == "errexit":
                errexit = enabled
            elif arguments[index] == "pipefail":
                pipefail = enabled
            index += 1
    return errexit, pipefail


def _outcomes(node, state, memo, tested=False):
    """Every way ``node`` can end when it starts in ``state``.

    A state is ``(status, errexit, pipefail)``, where the status is the one of
    the step before (``$?``). An outcome has the same shape. Its status is
    ``ok`` or ``fail``, or ``xok`` or ``xfail`` when ``exit`` ended the shell.
    Following each state separately keeps ``$?`` and the shell options right on
    every branch, and a branch that is never reached changes neither.

    ``tested`` is true inside an operand of ``&&`` or ``||`` other than the
    last. The shell ignores errexit there, also in groups and subshells.
    Elsewhere a failing command under errexit ends the shell (``xfail``). A
    plain ``fail`` under errexit therefore comes from a tested operand, and the
    list goes on after it.
    """
    key = (id(node), state, tested)
    if key in memo:
        return memo[key]
    kind = node[0]
    status, errexit, pipefail = state
    result = set()
    if kind == "not":
        # The shell ignores errexit under ``!``, and ``exit`` is not negated.
        flipped = {"ok": "fail", "fail": "ok"}
        for end in _outcomes(node[1], state, memo, True):
            result.add((flipped.get(end[0], end[0]), *end[1:]))
    elif kind == "step":
        result.add(("ok", errexit, pipefail))
        if node[1]:
            result.add(("fail", errexit, pipefail))
    elif kind == "set":
        result.add(("ok", *_set_options(node[1], errexit, pipefail)))
    elif kind == "exit":
        _, code, real = node
        if code in {None, _STATUS}:
            ends = {"x" + status}
        elif code == "0":
            ends = {"xok"}
        elif code.isdigit():
            ends = {"xfail"}
        else:
            # Another variable may hold the status of an earlier real command.
            ends = {"xok", "xfail"} if real else {"xok"}
        result.update((end, errexit, pipefail) for end in ends)
    elif kind == "child":
        for outcome in _outcomes(node[1], state, memo, tested):
            result.add((_child_status(outcome[0]), errexit, pipefail))
    elif kind == "shell":
        # A new process: only a ``$?`` already expanded in its text carries over.
        inner = node[1][status]
        for outcome in _outcomes(inner, ("ok", node[2], node[3]), memo):
            result.add((_child_status(outcome[0]), errexit, pipefail))
    elif kind == "pipeline":
        parts = []
        for part in node[1]:
            # Every part of a pipeline runs in its own child shell.
            parts.append({_child_status(end[0])
                          for end in _outcomes(part, state, memo, tested)})
        ends = parts[-1]
        if pipefail:
            ends = set()
            if all("ok" in part for part in parts):
                ends.add("ok")
            if any("fail" in part for part in parts):
                ends.add("fail")
        result.update((end, errexit, pipefail) for end in ends)
    elif kind == "and_or":
        result.update(_outcomes(node[1], state, memo, True))
        for position, (operator, right) in enumerate(node[2], 1):
            operand_tested = tested or position < len(node[2])
            on = "ok" if operator == "&&" else "fail"
            reached = {end for end in result if end[0] == on}
            result -= reached
            for start in reached:
                result |= _outcomes(right, start, memo, operand_tested)
    else:
        current = {state}
        for item, background in node[1]:
            exited = {end for end in current if end[0].startswith("x")}
            result |= exited
            current -= exited
            after = set()
            for start in current:
                if background:
                    # It runs in a child shell, and starting it succeeds.
                    after.add(("ok", start[1], start[2]))
                else:
                    after |= _outcomes(item, start, memo, tested)
            current = after
        result |= current
    if kind in {"step", "child", "shell", "pipeline"} and errexit and not tested:
        result = {("xfail" if end[0] == "fail" else end[0], *end[1:]) for end in result}
    memo[key] = frozenset(result)
    return memo[key]


def _wrapped_noop(words, shell):
    """The no-op that ``words`` run by path or through a wrapper, and its position.

    Looks behind ``command``, ``builtin`` and ``env``. Returns None for any
    other program. ``exit`` and ``:`` count only where the shell's own builtin
    runs, which is never by path or through ``env``. ``shell`` is the nested
    shell that reads ``words``, or None for the command itself.
    """
    builtin, external = True, True  # What the word at ``index`` may name.
    index = 0
    while index < len(words):
        word = words[index]
        path = "/" in word
        if path and not external:
            return None
        name = word.rsplit("/", 1)[-1]
        shell_builtin = builtin and not path
        if shell_builtin and (name == "command" or (
                name == "builtin" and shell in _BUILTIN_SHELLS)):
            external = name == "command"
            # zsh's ``command`` runs external programs only.
            builtin = not (external and shell == "zsh")
            index += 1
            # ``command -v`` and ``-V`` only look a name up, so they can fail.
            while external and words[index:index + 1] == ["-p"]:
                index += 1
            if words[index:index + 1] == ["--"]:
                index += 1
        elif external and name == "env":
            builtin = False
            index += 1
            # Other options, such as ``-C``, can make ``env`` itself fail.
            while index < len(words):
                if words[index] in {"-u", "--unset"}:
                    index += 2
                elif (words[index] in {"-", "-i", "--ignore-environment", "--"}
                      or words[index].startswith("--unset=")
                      or _ASSIGNMENT.match(words[index])):
                    index += 1
                else:
                    break
        elif name in _NOOP_PROGRAMS and (
                shell_builtin or name not in {"exit", ":"}) and (
                external or name != "sleep"):
            return name, index
        else:
            return None
    return None


class _ShellParser:
    """Parse one shell's command string into the nodes ``_outcomes`` reads."""

    def __init__(self, text, *, shells=0, nesting=0, programs=None, real=False,
                 literal=False, shell=None):
        if shells > _MAX_SHELL_DEPTH:
            raise _Unsupported
        self.tokens = _read_shell(text)
        self.position = 0
        self.shells = shells
        self.nesting = nesting
        # Shared with nested shells: every program name read.
        self.programs = [] if programs is None else programs
        # Whether any of them, or of the outer shell's before, can matter.
        self.real = real
        # Whether to take program names as written, without ``_wrapped_noop``.
        self.literal = literal
        # The name of the nested shell that reads this text, if any.
        self.shell = shell
        # How many compound commands of this shell surround the position.
        self.compound = 0
        # Whether a subshell surrounds it, at any depth.
        self.subshell = False

    def parse(self):
        self._newlines()
        if self.position == len(self.tokens):
            return ("step", False)
        node = self._list()
        if self.position != len(self.tokens):
            raise _Unsupported
        return node

    def _peek(self):
        if self.position < len(self.tokens):
            return self.tokens[self.position]
        return (None, None, False, False)

    def _operator(self, *operators):
        kind, value, _, _ = self._peek()
        if kind == "op" and value in operators:
            self.position += 1
            return value
        return None

    def _newlines(self):
        while self._operator("\n"):
            pass

    def _at_list_end(self):
        kind, value, quoted, _ = self._peek()
        return kind is None or (kind == "op" and value in (")", *_BRANCH_ENDS)) or (
            kind == "word" and value in _CLOSING_WORDS and not quoted)

    def _word(self, *words):
        """Take the next token if it is one of ``words``, unquoted."""
        kind, value, quoted, _ = self._peek()
        if kind == "word" and value in words and not quoted:
            self.position += 1
            return value
        return None

    def _expect(self, word):
        if not self._word(word):
            raise _Unsupported

    def _list(self):
        items = []
        while True:
            item = self._and_or()
            separator = self._operator(";", "&", "\n")
            items.append((item, separator == "&"))
            self._newlines()
            if not separator or self._at_list_end():
                return ("list", items)

    def _and_or(self):
        first = self._pipeline()
        rest = []
        while True:
            operator = self._operator("&&", "||")
            if not operator:
                return ("and_or", first, rest) if rest else first
            self._newlines()
            rest.append((operator, self._pipeline()))

    def _pipeline(self):
        negated = False
        while self._word("!"):
            negated = not negated
            self.real = True
        parts = [self._command()]
        while self._operator("|", "|&"):
            self._newlines()
            parts.append(self._command())
        node = ("pipeline", parts) if len(parts) > 1 else parts[0]
        return ("not", node) if negated else node

    def _command(self):
        kind, value, quoted, _ = self._peek()
        if (kind, value) == ("op", "("):
            # A subshell's ``exit`` and options stay inside it.
            outer, self.subshell = self.subshell, True
            node = self._group(("op", ")"))
            self.subshell = outer
            return ("child", node)
        if kind == "word" and value == "{" and not quoted:
            return self._group(("word", "}"))
        if kind == "arith":
            self.position += 1
            return self._test()
        if self._word("[["):
            while not self._word("]]"):
                kind, value, _, _ = self._peek()
                if kind is None or (kind == "op" and value in {";", "&", *_BRANCH_ENDS}):
                    raise _Unsupported
                self.position += 1
            return self._test()
        keyword = self._word("if", "while", "until", "for", "select", "function", "case")
        if keyword:
            return self._compound(keyword)
        words = []
        redirected = False
        while True:
            token = self._peek()
            if token[0] == "word":
                if not words and not token[2] and token[1] in _UNSUPPORTED_WORDS | {"}"}:
                    raise _Unsupported
                words.append(token)
            elif token[0] == "redirect":
                redirected = True
            else:
                break
            self.position += 1
        if not words and not redirected:
            raise _Unsupported
        if len(words) == 1 and not redirected and self._operator("("):
            if not self._operator(")"):
                raise _Unsupported
            return self._function_body()
        return self._simple(words)

    def _test(self):
        """The node for ``[[ ... ]]`` or ``(( ... ))``, which may fail."""
        self._end_of_command()
        self.real = True
        return ("step", True)

    def _end_of_command(self):
        # Only redirections (their targets are already dropped) may follow.
        while self._peek()[0] == "redirect":
            self.position += 1
        if self._peek()[0] == "word" and not self._at_list_end():
            raise _Unsupported

    def _enter(self):
        self.nesting += 1
        self.compound += 1
        if self.nesting > _MAX_NESTING:
            raise _Unsupported

    def _leave(self):
        self.nesting -= 1
        self.compound -= 1

    def _body(self):
        """Read one list inside a compound command, only to check it."""
        self._newlines()
        self._list()

    def _compound(self, keyword):
        """Read a compound command as one step that may succeed or fail."""
        if keyword == "function":
            if self._peek()[0] != "word":
                raise _Unsupported
            self.position += 1
            if self._operator("(") and not self._operator(")"):
                raise _Unsupported
            return self._function_body()
        self._enter()
        if keyword == "if":
            self._body()
            self._expect("then")
            self._body()
            while self._word("elif"):
                self._body()
                self._expect("then")
                self._body()
            if self._word("else"):
                self._body()
            self._expect("fi")
        elif keyword == "case":
            self._case()
        else:
            if keyword in {"while", "until"}:
                self._body()
            else:
                # The loop's name and words, or its ``(( ... ))`` header.
                header = self._peek()[0]
                if header not in {"word", "arith"}:
                    raise _Unsupported
                self.position += 1
                self._newlines()
                if header == "word" and self._word("in"):
                    while self._peek()[0] == "word":
                        self.position += 1
                    if not self._operator(";", "\n"):
                        raise _Unsupported
                else:
                    self._operator(";")
                self._newlines()
            self._expect("do")
            self._body()
            self._expect("done")
        self._leave()
        self._end_of_command()
        self.real = True
        return ("step", True)

    def _case(self):
        """Read ``case`` from its subject to ``esac``, only to check it."""
        if self._peek()[0] != "word":
            raise _Unsupported
        self.position += 1
        self._newlines()
        self._expect("in")
        self._newlines()
        while not self._word("esac"):
            self._operator("(")
            while True:
                if self._peek()[0] != "word":
                    raise _Unsupported
                self.position += 1
                if not self._operator("|"):
                    break
            if not self._operator(")"):
                raise _Unsupported
            self._newlines()
            # A branch may be empty.
            kind, value, quoted, _ = self._peek()
            if not ((kind == "op" and value in _BRANCH_ENDS)
                    or (kind == "word" and value == "esac" and not quoted)):
                self._body()
            if not self._operator(*_BRANCH_ENDS):
                # Only the last branch may go without ``;;``.
                self._expect("esac")
                return
            self._newlines()

    def _function_body(self):
        """Defining a function succeeds. Calling it is read as any other step."""
        self._newlines()
        self._enter()
        self._command()
        self._leave()
        return ("step", False)

    def _group(self, closer):
        self.position += 1
        self.nesting += 1
        if self.nesting > _MAX_NESTING:
            raise _Unsupported
        self._newlines()
        node = self._list()
        if self._peek()[:2] != closer:
            raise _Unsupported
        self.position += 1
        self.nesting -= 1
        # Only redirections (their targets are already dropped) may follow.
        while self._peek()[0] == "redirect":
            self.position += 1
        if self._peek()[0] == "word":
            raise _Unsupported
        return node

    def _simple(self, words):
        index = 0
        while index < len(words) and _ASSIGNMENT.match(words[index][1]):
            index += 1
        if index == len(words):
            # An assignment takes the status of its substitution, if any.
            substitutes = any(word[3] for word in words)
            self.real = self.real or substitutes
            return ("step", substitutes)
        name = words[index][1]
        arguments = words[index + 1:]
        if self.compound and not self.subshell and (name in _UNFOLLOWED_IN_COMPOUND or (
                name in {"builtin", "command", "time"}
                and any(word[1] in _UNFOLLOWED_IN_COMPOUND for word in arguments))):
            raise _Unsupported
        wrapped = None if self.literal else _wrapped_noop(
            [word[1] for word in words[index:]], self.shell)
        if wrapped:
            name, arguments = wrapped[0], words[index + wrapped[1] + 1:]
        if name == "exit":
            self.programs.append(name)
            self.real = self.real or any(word[3] for word in arguments)
            return ("exit", arguments[0][1] if arguments else None, self.real)
        if name == "set":
            return ("set", [word[1] for word in arguments])
        if name in _NOOP_PROGRAMS:
            self.programs.append(name)
            return ("step", False)
        if name == "exec" and arguments:
            # It replaces the shell, so the steps after it never run.
            raise _Unsupported
        if name == "trap":
            # An optional ``--`` may come before the handler.
            skip = 1 if arguments and arguments[0][1] == "--" else 0
            handler = arguments[skip][1] if len(arguments) > skip else ""
            if re.search(r"\b(?:exit|exec)\b", handler):
                # The handler can set the final status itself.
                raise _Unsupported
        nested = self._nested_shell([word[1] for word in words[index:]])
        if nested is not None:
            return nested
        self.programs.append(name)
        self.real = True
        return ("step", True)

    def _nested_shell(self, words):
        """The node for ``sh -c STRING`` and the like, or None for others."""
        index = 0
        if words[0].rsplit("/", 1)[-1] == "env":
            index = 1
            while index < len(words):
                if words[index] in {"-u", "--unset", "-C", "--chdir"}:
                    index += 2
                elif words[index].startswith("-") or _ASSIGNMENT.match(words[index]):
                    index += 1
                else:
                    break
        if index >= len(words) or words[index].rsplit("/", 1)[-1] not in _SHELL_PROGRAMS:
            return None
        shell = words[index].rsplit("/", 1)[-1]
        index += 1
        command_string = errexit = pipefail = False
        while index < len(words) and words[index][:1] in {"-", "+"}:
            flags = words[index]
            index += 1
            if flags == "--":
                break
            if flags.startswith("--"):
                continue
            command_string = command_string or "c" in flags
            takes_name = "o" in flags and index < len(words)
            # ``+e`` and ``+o NAME`` switch an option off, as in ``set``.
            errexit, pipefail = _set_options(
                words[index - 1:index + takes_name], errexit, pipefail)
            index += takes_name
        if not command_string or index >= len(words):
            return None
        # The outer shell puts its ``$?`` into the text before the inner shell
        # starts, so read the text once for each status it can have.
        nodes, real = {}, self.real
        for status, digit in (("ok", "0"), ("fail", "1")):
            if nodes and _STATUS not in words[index]:
                nodes[status] = nodes["ok"]
                continue
            child = _ShellParser(words[index].replace(_STATUS, digit), shells=self.shells + 1,
                                 nesting=self.nesting + 1, programs=self.programs, real=real,
                                 literal=self.literal, shell=shell)
            nodes[status] = child.parse()
            self.real = self.real or child.real
        return ("shell", nodes, errexit, pipefail)


def _vacuous_reason(command):
    """Why an acceptance command proves nothing, or None when it can.

    Deterministic and string-only: the command is never run. A command is
    vacuous when its final exit status cannot be a failure (for example
    ``pytest || true``, ``pytest ; echo done``, ``pytest &`` or
    ``bash -c 'pytest | true'``), or when every step is a no-op, including one
    that always fails (``exit 1``). Unparseable commands are left to
    ``acceptance.command_unparseable``. A compound command (``if``, a loop,
    ``case``, ``[[``, ``((``) is read as a step that may succeed or fail. Syntax
    the reader does not support (``exec``, here documents, deep nesting, or
    ``exit`` inside an ``if``, ``case``, loop or function outside a subshell) is
    not judged.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    if not tokens:
        return "the command is empty"
    try:
        parser = _ShellParser(command)
        node = parser.parse()
    except _Unsupported:
        return None
    if not parser.tokens:
        return "the command is empty"
    ends = {_child_status(end[0]) for end in _outcomes(node, ("ok", False, False), {})}
    noop = not parser.real and bool(parser.programs) and all(
        program in _NOOP_PROGRAMS for program in parser.programs)
    steps = sorted(set(parser.programs))
    if "fail" in ends:
        if noop and "ok" not in ends:
            return "every step is a no-op (%s), so the command always fails and runs no check" % (
                ", ".join(steps))
        return None

    # The command cannot fail. Keep the established wording (and so the finding
    # digests), including which steps the older split on operators named.
    segments, current, operators = [], [], []
    for token in tokens:
        if token in {"&&", "||", "|", ";", "(", ")"}:
            segments.append(current)
            operators.append(token)
            current = []
        else:
            current.append(token)
    segments.append(current)
    last_operator = operators[-1] if operators else None
    tail = segments[-1]
    if last_operator in {"||", ";"} and len(tail) == 1 and tail[0] in _MASKING_TAILS:
        return "a trailing '%s %s' hides the failure of the command before it" % (
            last_operator, tail[0])
    if last_operator in {"||", ";"} and tail[:2] == ["exit", "0"]:
        return "a trailing '%s exit 0' hides the failure of the command before it" % last_operator
    if noop:
        # A command that could not fail even with its paths and wrappers read as
        # real steps keeps the message it had then (and so its finding digest).
        literal = _ShellParser(command, literal=True)
        ends = {_child_status(end[0])
                for end in _outcomes(literal.parse(), ("ok", False, False), {})}
        noop = "fail" in ends or not literal.real
    if noop:
        named = sorted({segment[0] for segment in segments if segment})
        if named and all(program in _NOOP_PROGRAMS for program in named):
            steps = named
        return "every step is a no-op (%s), so the command cannot fail" % ", ".join(steps)
    return "the final exit status is always success, which hides the failure of any check"


def _command_paths(command):
    """Extract repository-shaped path arguments from a shell command string."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens = list(lexer)
    paths = []
    segment = []
    for token in tokens + [";"]:
        if token in {"&&", "||", "|", ";", "(", ")"}:
            paths.extend(_segment_paths(segment))
            segment = []
        else:
            segment.append(token)
    return tuple(dict.fromkeys(paths))


def lint_plan(plan, *, target_paths=(), policy=None, spec_ids=None):
    """Return stable sorted findings and their canonical SHA-256 digest.

    ``target_paths`` must be the repository-relative paths from the pinned
    target commit, not the caller's working tree.

    ``spec_ids`` is an optional collection of requirement ids the project spec
    defines. When given, every ``spec_refs`` entry of a unit must be in it
    (``spec.ref_unresolved``); when None, ``spec_refs`` is not checked.
    """
    target_paths = tuple(sorted({normalize(path) for path in target_paths if path}))
    policy = policy or {}
    analysis = analyze_plan(plan)
    findings = [
        _finding(
            "dag." + error["code"],
            error["message"],
            unit_ids=[error["unit_id"]] if error.get("unit_id") else (),
        )
        for error in analysis["errors"]
    ]
    try:
        units = [
            unit
            for unit in normalize_units(plan)
            if isinstance(unit, dict) and isinstance(unit.get("id"), str)
        ]
    except Exception:
        units = []
    by_id = {unit["id"]: unit for unit in units}
    ids = sorted(by_id)
    deps = {}
    for uid in ids:
        raw_deps = by_id[uid].get("depends_on", [])
        # ``analyze_plan`` already emits dag.invalid_depends_on.  Traverse a
        # sanitized view so malformed values cannot replace that useful,
        # deterministic finding with an exception from this secondary pass.
        if not isinstance(raw_deps, list):
            raw_deps = []
        deps[uid] = [
            dep for dep in raw_deps if isinstance(dep, str) and dep in by_id
        ]
    ancestors = _ancestors(ids, deps)
    scopes = {
        uid: (by_id[uid].get("scope") or {}).get("files") or []
        for uid in ids
    }
    # Match each target-tree path to each unit once. Pairwise overlap checks
    # can then use set intersection instead of rescanning a large repository
    # for every unit pair.
    scope_targets = {
        uid: frozenset(path for path in target_paths if _target_in_scope(path, scopes[uid]))
        for uid in ids
    }

    for position, left_id in enumerate(ids):
        for right_id in ids[position + 1 :]:
            if left_id in ancestors[right_id] or right_id in ancestors[left_id]:
                continue
            left_scope = scopes[left_id]
            right_scope = scopes[right_id]
            if (
                not scope_targets[left_id].isdisjoint(scope_targets[right_id])
                or _patterns_overlap(left_scope, right_scope, ())
            ):
                findings.append(
                    _finding(
                        "scope.unordered_overlap",
                        f"unordered units {left_id!r} and {right_id!r} have overlapping file scopes",
                        unit_ids=[left_id, right_id],
                    )
                )

    for uid in ids:
        unit = by_id[uid]
        scope = scopes[uid]
        for path in (unit.get("acceptance") or {}).get("paths", []):
            if not any(glob_match(target_path, path) for target_path in target_paths):
                findings.append(
                    _finding(
                        "acceptance.path_missing",
                        f"acceptance path {path!r} does not match the target-tree snapshot",
                        unit_ids=[uid],
                        paths=[path],
                    )
                )

        for command in (unit.get("acceptance") or {}).get("commands", []):
            if isinstance(command, str):
                vacuous = _vacuous_reason(command)
                if vacuous is not None:
                    findings.append(
                        _finding(
                            "acceptance.vacuous",
                            f"acceptance command {command!r} proves nothing: {vacuous}",
                            unit_ids=[uid],
                        )
                    )
            try:
                command_paths = _command_paths(command)
            except ValueError as exc:
                findings.append(
                    _finding(
                        "acceptance.command_unparseable",
                        f"acceptance command cannot be parsed: {exc}",
                        unit_ids=[uid],
                    )
                )
                continue
            for path in command_paths:
                reason = unsafe_path_reason(path)
                if reason is not None:
                    findings.append(
                        _finding(
                            "acceptance.command_path_unsafe",
                            f"acceptance command path {path!r} is unsafe: {reason}",
                            unit_ids=[uid],
                            paths=[path],
                        )
                    )
                elif (
                    not scope_contains(path, scope)
                    and not _scope_parent(path, scope)
                    and not _path_present(path, target_paths)
                ):
                    findings.append(
                        _finding(
                            "acceptance.command_path_missing",
                            f"acceptance command path {path!r} is neither in scope nor in the target tree",
                            unit_ids=[uid],
                            paths=[path],
                        )
                    )

        if spec_ids is not None:
            for ref in unit.get("spec_refs") or []:
                if isinstance(ref, str) and ref not in spec_ids:
                    findings.append(
                        _finding(
                            "spec.ref_unresolved",
                            f"spec_refs entry {ref!r} is not defined in the spec",
                            unit_ids=[uid],
                        )
                    )

        available = set()
        for ancestor in ancestors[uid]:
            available.update(by_id[ancestor].get("provides") or [])
        for requirement in unit.get("requires") or []:
            target_path_satisfied = (
                isinstance(requirement, str)
                and unsafe_path_reason(requirement) is None
                and _path_present(requirement, target_paths)
            )
            if requirement not in available and not target_path_satisfied:
                findings.append(
                    _finding(
                        "requirements.unsatisfied",
                        f"requirement {requirement!r} is not provided by a transitive ancestor or present in the target tree",
                        unit_ids=[uid],
                    )
                )

        for coupling in policy.get("generated_file_couplings") or []:
            source, generated = coupling.get("source"), coupling.get("generated")
            if not isinstance(source, str) or not isinstance(generated, str):
                continue
            source_hit = _patterns_overlap(scope, [source], target_paths)
            generated_hit = _patterns_overlap(scope, [generated], target_paths)
            if source_hit != generated_hit:
                missing = generated if source_hit else source
                findings.append(
                    _finding(
                        "generated.coupling",
                        f"scope must include both coupled patterns {source!r} and {generated!r}",
                        unit_ids=[uid],
                        paths=[missing],
                    )
                )

    # Exemptions suppress only the named unit finding and are never implicit.
    exemptions = {}
    for uid in ids:
        for exemption in by_id[uid].get("lint_exemptions") or []:
            if not isinstance(exemption, dict) or not isinstance(exemption.get("code"), str):
                findings.append(
                    _finding(
                        "exemption.invalid",
                        "lint exemption must name a code and reason",
                        unit_ids=[uid],
                    )
                )
                continue
            reason = exemption.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                findings.append(
                    _finding(
                        "exemption.reason_required",
                        f"exemption for {exemption['code']!r} requires a non-empty reason",
                        unit_ids=[uid],
                    )
                )
                continue
            exemptions[(uid, exemption["code"])] = reason.strip()

    active, applied = [], []
    for finding in findings:
        keys = [(uid, finding["code"]) for uid in finding["unit_ids"]]
        if keys and all(key in exemptions for key in keys):
            applied.append(
                {
                    "code": finding["code"],
                    "unit_ids": finding["unit_ids"],
                    "reasons": [exemptions[key] for key in keys],
                }
            )
        else:
            active.append(finding)

    active.sort(key=lambda finding: (finding["code"], finding["unit_ids"], finding["paths"], finding["message"]))
    applied.sort(key=lambda exemption: (exemption["code"], exemption["unit_ids"], exemption["reasons"]))
    return {
        "ok": not active,
        "findings": active,
        "finding_digest": _digest(active),
        "exemptions": applied,
    }
