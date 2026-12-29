"""A2 - the invertibility ledger generator (static analysis).

Walks every system map in maps/ (and shared libraries in libs/), resolves
ISC v2 imports (dependency + use/run), and classifies the effective rule set
of each system:

  LOSSLESS_ONE_TO_ONE   no literal target is reached by more than one
                        source and no source has more than one target
  LOSSY_MANY_TO_ONE     at least one literal target is reached by more
                        than one distinct source
  CONTEXT_ONLY          no many-to-one merger, but some source has more
                        than one literal target

Rule handling:
  * Compact `sub "a" "b"` rules, block `sub { from ... to ... }` rules,
    rules pulled in by `use` (rulesets) or `run` (stages, local or via
    `dependency`), `when` option variants, and finite `any` / `maybe` /
    `capture` / alias expansions contribute literal (source, target) pairs.
  * Context rules are counted in `context_rules` but not resolved into
    pairs: rules with before/after/not_before/not_after constraints,
    zero-width anchors (boundary, line_start/line_end, none, ...),
    back-references (ref), string functions, unbounded sets/ranges or
    patterns, and `some(...)`.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

MAX_EXPAND = 256
MAX_DEPTH = 16

# Runtime stdlib aliases that match a character class rather than a literal.
STDLIB_VARIABLES = {
    "any_character",
    "whitespace",
    "word",
    "not_word",
    "alpha",
    "not_alpha",
    "digit",
    "not_digit",
    "boundary",
    "non_word_boundary",
    "word_boundary",
    "non_boundary",
    "line_start",
    "line_end",
    "string_start",
    "string_end",
}
FUNCTIONS = {"upcase", "downcase", "title_case", "reverse", "strip", "swapcase"}
ZERO_WIDTH = {
    "boundary",
    "non_word_boundary",
    "word_boundary",
    "non_boundary",
    "line_start",
    "line_end",
    "string_start",
    "string_end",
    "none",
}
LITERAL_WORDS = {"none": "", "space": " "}


class IscSyntaxError(Exception):
    pass


class Scanner:
    """Recursive-descent reader for the ISC constructs used by the corpus."""

    def __init__(self, text, filename):
        self.text = text
        self.i = 0
        self.n = len(text)
        self.line = 1
        self.filename = filename
        self.system = None
        self.aliases = {}
        self.dependencies = {}
        self.rulesets = {}
        self.stages = {}

    def _err(self, msg):
        raise IscSyntaxError(f"{self.filename}:{self.line}: {msg}")

    def _adv(self, count=1):
        for _ in range(count):
            if self.i < self.n and self.text[self.i] == "\n":
                self.line += 1
            self.i += 1

    def skip_ws(self):
        while self.i < self.n:
            c = self.text[self.i]
            if c in " \t\r\n":
                self._adv()
            elif c == "#":
                while self.i < self.n and self.text[self.i] != "\n":
                    self._adv()
            else:
                break

    def accept_char(self, c):
        self.skip_ws()
        if self.i < self.n and self.text[self.i] == c:
            self._adv()
            return True
        return False

    def expect_char(self, c):
        if not self.accept_char(c):
            got = self.text[self.i] if self.i < self.n else "EOF"
            self._err(f"expected {c!r}, got {got!r}")

    def peek_word(self):
        self.skip_ws()
        if self.i < self.n and (self.text[self.i].isalpha() or self.text[self.i] == "_"):
            j = self.i + 1
            while j < self.n and (self.text[j].isalnum() or self.text[j] == "_"):
                j += 1
            return self.text[self.i:j]
        return None

    def read_word(self):
        w = self.peek_word()
        if w is None:
            self._err("expected word")
        self._adv(len(w))
        return w

    def read_ident(self, expected=None):
        w = self.read_word()
        if expected is not None and w != expected:
            self._err(f"expected {expected!r}, got {w!r}")
        return w

    def read_string(self):
        self.skip_ws()
        if self.i >= self.n or self.text[self.i] not in "\"'":
            got = self.text[self.i] if self.i < self.n else "EOF"
            self._err(f"expected string, got {got!r}")
        q = self.text[self.i]
        self._adv()
        out = []
        while self.i < self.n:
            c = self.text[self.i]
            if c == q:
                self._adv()
                return "".join(out)
            if q == '"' and c == "\\":
                self._adv()
                if self.i >= self.n:
                    self._err("unterminated escape")
                e = self.text[self.i]
                if e == "n":
                    out.append("\n")
                    self._adv()
                elif e == "r":
                    out.append("\r")
                    self._adv()
                elif e == "t":
                    out.append("\t")
                    self._adv()
                elif e == '"':
                    out.append('"')
                    self._adv()
                elif e == "\\":
                    out.append("\\")
                    self._adv()
                elif e in ("u", "U"):
                    self._adv()
                    limit = 4 if e == "u" else 8
                    j = self.i
                    while (
                        j < self.n
                        and j - self.i < limit
                        and self.text[j] in "0123456789abcdefABCDEF"
                    ):
                        j += 1
                    if j == self.i:
                        self._err("empty unicode escape")
                    out.append(chr(int(self.text[self.i:j], 16)))
                    self._adv(j - self.i)
                else:
                    self._err(f"unknown escape \\{e}")
            else:
                out.append(c)
                self._adv()
        self._err("unterminated string")

    def skip_braced_raw(self):
        self.skip_ws()
        self.expect_char("{")
        depth = 1
        while self.i < self.n and depth > 0:
            c = self.text[self.i]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            self._adv()
        if depth:
            self._err("unterminated raw block")

    def skip_line(self):
        while self.i < self.n and self.text[self.i] != "\n":
            self._adv()

    def dotted(self):
        parts = [self.read_word()]
        while self.accept_char("."):
            parts.append(self.read_word())
        return parts

    # ---- item expressions ----

    def parse_expr(self):
        parts = [self.parse_atom()]
        while self.accept_char("+"):
            parts.append(self.parse_atom())
        return parts[0] if len(parts) == 1 else {"type": "concat", "parts": parts}

    def parse_atom(self):
        self.skip_ws()
        c = self.text[self.i] if self.i < self.n else ""
        if c in "\"'":
            return {"type": "str", "value": self.read_string()}
        if c == "(":
            self._adv()
            e = self.parse_expr()
            self.expect_char(")")
            return e
        w = self.read_word()
        if w in ("any", "capture", "maybe", "some", "ref"):
            self.expect_char("(")
            if w == "ref":
                self.skip_ws()
                j = self.i
                while j < self.n and self.text[j].isdigit():
                    j += 1
                if j == self.i:
                    self._err("expected ref index")
                n = self.text[self.i:j]
                self._adv(j - self.i)
                self.expect_char(")")
                return {"type": "ref", "n": n}
            if w == "any":
                arg = self.parse_any_arg()
                self.expect_char(")")
                return {"type": "any", "arg": arg}
            inner = self.parse_expr()
            self.expect_char(")")
            return {"type": w, "inner": inner}
        return {"type": "word", "value": w}

    def parse_any_arg(self):
        self.skip_ws()
        if self.i < self.n and self.text[self.i] == "[":
            self._adv()
            items = []
            while True:
                self.skip_ws()
                if self.accept_char("]"):
                    break
                items.append(self.parse_expr())
                self.skip_ws()
                if self.accept_char(","):
                    continue
                self.expect_char("]")
                break
            return {"type": "list", "items": items}
        a = self.parse_expr()
        self.skip_ws()
        if self.text.startswith("..", self.i):
            self._adv(2)
            b = self.parse_expr()
            return {"type": "range", "lo": a, "hi": b}
        return a

    def parse_when(self):
        ln = self.line
        parts = []
        while True:
            self.skip_ws()
            if self.line != ln or self.i >= self.n:
                break
            if self.text[self.i] == "}":
                break
            w = self.peek_word()
            if w is None or w in (
                "before",
                "after",
                "not_before",
                "not_after",
                "to",
                "from",
            ):
                break
            parts.append(self.read_word())
            while self.accept_char("."):
                parts.append("." + self.read_word())
        return " ".join(parts)

    # ---- rules and blocks ----

    def parse_rule(self):
        self.skip_ws()
        if self.i < self.n and self.text[self.i] == "{":
            self._adv()
            rule = {
                "kind": "block",
                "from": None,
                "to": None,
                "constraints": [],
                "when": [],
            }
            while True:
                self.skip_ws()
                if self.accept_char("}"):
                    break
                w = self.read_word()
                if w == "from":
                    rule["from"] = self.parse_expr()
                elif w == "to":
                    rule["to"] = self.parse_expr()
                elif w in ("before", "after", "not_before", "not_after"):
                    rule["constraints"].append((w, self.parse_expr()))
                elif w == "when":
                    rule["when"].append(self.parse_when())
                else:
                    self._err(f"unknown sub field {w!r}")
            if rule["from"] is None or rule["to"] is None:
                self._err("sub block missing from/to")
            return rule
        rule = {
            "kind": "compact",
            "from": self.parse_atom(),
            "to": self.parse_atom(),
            "constraints": [],
            "when": [],
        }
        while True:
            self.skip_ws()
            w = self.peek_word()
            if w == "when":
                self.read_word()
                rule["when"].append(self.parse_when())
            elif w in ("before", "after", "not_before", "not_after"):
                self.read_word()
                rule["constraints"].append((w, self.parse_expr()))
            else:
                break
        return rule

    def parse_body(self, kind):
        self.skip_ws()
        self.expect_char("{")
        items = []
        while True:
            self.skip_ws()
            if self.i >= self.n:
                self._err(f"unterminated {kind} body")
            if self.accept_char("}"):
                return items
            w = self.read_word()
            if w in ("parallel", "sequence"):
                items.extend(self.parse_body(w))
            elif w == "sub":
                items.append(("rule", self.parse_rule()))
            elif w == "use":
                parts = self.dotted()
                override = None
                if self.peek_word() == "override":
                    self.read_word()
                    override = self.parse_body("override")
                items.append(("use", parts, override))
            elif w == "run":
                items.append(("run", self.dotted()))
            elif w in ("compose", "decompose", "downcase", "upcase", "title_case"):
                pass
            elif w == "separate":
                if self.peek_word() == "separator":
                    self.read_word()
                    self.parse_atom()
            elif w == "rababa":
                self.skip_line()
            else:
                self._err(f"unknown body word {w!r}")

    def parse_aliases(self):
        self.skip_ws()
        self.expect_char("{")
        while True:
            self.skip_ws()
            if self.accept_char("}"):
                return
            name = self.read_word()
            self.expect_char("=")
            self.aliases[name] = self.parse_expr()

    def parse(self):
        self.read_ident("system")
        self.system = self.read_string()
        self.skip_ws()
        self.expect_char("{")
        while True:
            self.skip_ws()
            if self.i >= self.n:
                self._err("unterminated system")
            if self.accept_char("}"):
                break
            w = self.read_word()
            if w in ("metadata", "tests"):
                self.skip_braced_raw()
            elif w == "languages":
                self.skip_line()
            elif w == "dependency":
                name = self.read_string()
                alias = None
                if self.peek_word() == "as":
                    self.read_word()
                    alias = self.read_word()
                self.dependencies[alias or name] = name
            elif w == "aliases":
                self.parse_aliases()
            elif w == "ruleset":
                name = self.read_word()
                self.rulesets[name] = self.parse_body("ruleset")
            elif w == "stage":
                if self.accept_char("("):
                    name = self.read_word()
                    self.expect_char(")")
                else:
                    name = self.read_word()
                self.stages[name] = self.parse_body("stage")
            else:
                self._err(f"unknown top-level word {w!r}")
        return self


class ParsedFile:
    def __init__(self, path):
        self.path = path
        self.key = path.stem
        self.filename = path.name
        parsed = Scanner(path.read_text(encoding="utf-8"), path.name).parse()
        self.system = parsed.system
        self.aliases = parsed.aliases
        self.dependencies = parsed.dependencies
        self.rulesets = parsed.rulesets
        self.stages = parsed.stages


class LedgerAnalyzer:
    def __init__(self, root):
        self.root = root
        self.files = {}
        for directory in ("maps", "libs"):
            for path in sorted((root / directory).glob("*.isc")):
                parsed = ParsedFile(path)
                if parsed.system is None:
                    raise IscSyntaxError(f"{path.name}: missing system header")
                self.files[path.stem] = parsed
        self._rule_cache = {}
        self._expand_cache = {}

    # ---- import resolution ----

    def dependency_file(self, file_key, alias):
        fi = self.files[file_key]
        dep = fi.dependencies.get(alias)
        if dep is None or dep not in self.files:
            raise ValueError(
                f"{fi.filename}: unresolved dependency alias {alias!r} ({dep!r})"
            )
        return dep

    def collect_named(self, file_key, kind, name, out, seen):
        key = (file_key, kind, name)
        if key in seen:
            return
        seen.add(key)
        fi = self.files[file_key]
        table = fi.stages if kind == "stage" else fi.rulesets
        if name not in table:
            raise ValueError(f"{fi.filename}: unresolved {kind} {name!r}")
        self.collect_items(file_key, table[name], out, seen)

    def collect_items(self, file_key, items, out, seen):
        for item in items:
            kind = item[0]
            if kind == "rule":
                out.append((file_key, item[1]))
            elif kind == "use":
                _, parts, override = item
                if len(parts) != 2:
                    raise ValueError(
                        f"{self.files[file_key].filename}: unsupported use {parts!r}"
                    )
                alias, ruleset = parts
                dep = self.dependency_file(file_key, alias)
                if override:
                    # ISC-WF-1 §4.2: override rows drop the used ruleset's
                    # rules sharing the overridden `from` key, then land in
                    # their place (document order).
                    used = []
                    self.collect_named(dep, "ruleset", ruleset, used, set())
                    replacement = []
                    self.collect_items(file_key, override, replacement, seen)
                    replaced = {
                        json.dumps(rule["from"], sort_keys=True)
                        for fk, rule in replacement
                        if fk == file_key
                    }
                    out.extend(
                        (fk, rule)
                        for fk, rule in used
                        if json.dumps(rule["from"], sort_keys=True) not in replaced
                    )
                    out.extend(replacement)
                else:
                    self.collect_named(dep, "ruleset", ruleset, out, seen)
            elif kind == "run":
                parts = item[1]
                if parts[:1] == ["map"] and len(parts) == 4 and parts[2] == "stage":
                    self.collect_named(
                        self.dependency_file(file_key, parts[1]),
                        "stage",
                        parts[3],
                        out,
                        seen,
                    )
                elif parts[:1] == ["stage"] and len(parts) == 2:
                    self.collect_named(file_key, "stage", parts[1], out, seen)
                else:
                    raise ValueError(
                        f"{self.files[file_key].filename}: unsupported run {parts!r}"
                    )

    def effective_rules(self, map_key):
        fi = self.files[map_key]
        out = []
        seen = set()
        if "main" in fi.stages:
            self.collect_named(map_key, "stage", "main", out, seen)
        else:
            for stage in fi.stages:
                self.collect_named(map_key, "stage", stage, out, seen)
        return out

    # ---- literal expansion ----

    def lookup_alias(self, file_key, name, seen=None):
        seen = set() if seen is None else seen
        if (file_key, name) in seen:
            return None
        seen.add((file_key, name))
        fi = self.files[file_key]
        if name in fi.aliases:
            return file_key, fi.aliases[name]
        for alias, dep in fi.dependencies.items():
            if dep in self.files:
                found = self.lookup_alias(dep, name, seen)
                if found is not None:
                    return found
        return None

    def expand(self, expr, file_key, depth=0):
        """Expand an item expression to its finite set of literal strings.

        Returns a de-duplicated list, or None when the expression is not a
        finite literal set (character class, function, back-reference,
        unbounded repetition, or expansion larger than MAX_EXPAND).
        """
        if expr is None or depth > MAX_DEPTH:
            return None
        key = (id(expr), file_key, depth)
        if key in self._expand_cache:
            return self._expand_cache[key]
        result = self._expand(expr, file_key, depth)
        self._expand_cache[key] = result
        return result

    def _expand(self, expr, file_key, depth):
        t = expr.get("type")
        if t == "str":
            return [expr["value"]]
        if t == "concat":
            vals = [""]
            for part in expr["parts"]:
                pv = self.expand(part, file_key, depth + 1)
                if pv is None or len(vals) * len(pv) > MAX_EXPAND:
                    return None
                vals = [a + b for a in vals for b in pv]
            return list(dict.fromkeys(vals))
        if t == "capture":
            return self.expand(expr["inner"], file_key, depth + 1)
        if t == "maybe":
            inner = self.expand(expr["inner"], file_key, depth + 1)
            if inner is None:
                return None
            out = list(dict.fromkeys([""] + inner))
            return out if len(out) <= MAX_EXPAND else None
        if t in ("some", "ref"):
            return None
        if t == "any":
            arg = expr["arg"]
            at = arg.get("type")
            if at == "str":
                chars = list(dict.fromkeys(arg["value"]))
                return chars if len(chars) <= MAX_EXPAND else None
            if at == "range":
                lo = self.expand(arg["lo"], file_key, depth + 1)
                hi = self.expand(arg["hi"], file_key, depth + 1)
                if lo is None or hi is None or len(lo) != 1 or len(hi) != 1:
                    return None
                a, b = ord(lo[0]), ord(hi[0])
                if b < a or b - a + 1 > MAX_EXPAND:
                    return None
                return [chr(c) for c in range(a, b + 1)]
            if at == "list":
                out = []
                for item in arg["items"]:
                    iv = self.expand(item, file_key, depth + 1)
                    if iv is None:
                        return None
                    out.extend(iv)
                out = list(dict.fromkeys(out))
                return out if len(out) <= MAX_EXPAND else None
            if at == "word":
                w = arg["value"]
                if w in LITERAL_WORDS:
                    return [LITERAL_WORDS[w]]
                if w in STDLIB_VARIABLES or w in FUNCTIONS or w in ZERO_WIDTH:
                    return None
                found = self.lookup_alias(file_key, w)
                if found is None:
                    return None
                return self.expand(found[1], found[0], depth + 1)
            return self.expand(arg, file_key, depth + 1)
        if t == "word":
            w = expr["value"]
            if w in LITERAL_WORDS:
                return [LITERAL_WORDS[w]]
            if w in STDLIB_VARIABLES or w in FUNCTIONS or w in ZERO_WIDTH:
                return None
            found = self.lookup_alias(file_key, w)
            if found is None:
                return None
            return self.expand(found[1], found[0], depth + 1)
        if t == "list":
            out = []
            for item in expr["items"]:
                iv = self.expand(item, file_key, depth + 1)
                if iv is None:
                    return None
                out.extend(iv)
            out = list(dict.fromkeys(out))
            return out if len(out) <= MAX_EXPAND else None
        if t == "range":
            lo = self.expand(expr["lo"], file_key, depth + 1)
            hi = self.expand(expr["hi"], file_key, depth + 1)
            if lo is None or hi is None or len(lo) != 1 or len(hi) != 1:
                return None
            a, b = ord(lo[0]), ord(hi[0])
            if b < a or b - a + 1 > MAX_EXPAND:
                return None
            return [chr(c) for c in range(a, b + 1)]
        return None

    def requires_context(self, expr, depth=0):
        if not isinstance(expr, dict) or depth > MAX_DEPTH:
            return False
        t = expr.get("type")
        if t == "word":
            return expr["value"] in ZERO_WIDTH
        if t == "concat":
            return any(
                self.requires_context(p, depth + 1) for p in expr["parts"]
            )
        if t in ("capture", "maybe", "some"):
            return self.requires_context(expr["inner"], depth + 1)
        if t == "ref":
            return True
        if t == "any":
            arg = expr["arg"]
            at = arg.get("type")
            if at == "list":
                return any(
                    self.requires_context(x, depth + 1) for x in arg["items"]
                )
            if at == "range":
                return self.requires_context(arg["lo"], depth + 1) or (
                    self.requires_context(arg["hi"], depth + 1)
                )
            return self.requires_context(arg, depth + 1)
        if t == "list":
            return any(self.requires_context(x, depth + 1) for x in expr["items"])
        if t == "range":
            return self.requires_context(expr["lo"], depth + 1) or (
                self.requires_context(expr["hi"], depth + 1)
            )
        return False

    def classify(self, file_key, rule):
        cache_key = id(rule)
        if cache_key in self._rule_cache:
            return self._rule_cache[cache_key]
        if (
            rule["constraints"]
            or self.requires_context(rule["from"])
            or self.requires_context(rule["to"])
        ):
            result = None
        else:
            srcs = self.expand(rule["from"], file_key)
            tgts = self.expand(rule["to"], file_key)
            result = None if srcs is None or tgts is None else (srcs, tgts)
        self._rule_cache[cache_key] = result
        return result

    # ---- ledger ----

    def analyze(self, map_key):
        fi = self.files[map_key]
        pairs = set()
        n_context = 0
        for file_key, rule in self.effective_rules(map_key):
            classified = self.classify(file_key, rule)
            if classified is None:
                n_context += 1
                continue
            srcs, tgts = classified
            for src in srcs:
                for tgt in tgts:
                    pairs.add((src, tgt))
        tgt_srcs = defaultdict(set)
        src_tgts = defaultdict(set)
        for src, tgt in pairs:
            tgt_srcs[tgt].add(src)
            src_tgts[src].add(tgt)
        many_to_one = {t: sorted(s) for t, s in tgt_srcs.items() if len(s) > 1}
        one_to_many = {s: len(t) for s, t in src_tgts.items() if len(t) > 1}
        verdict = (
            "LOSSLESS_ONE_TO_ONE"
            if not many_to_one and not one_to_many
            else "LOSSY_MANY_TO_ONE"
            if many_to_one
            else "CONTEXT_ONLY"
        )
        return {
            "system": fi.system,
            "file": fi.filename,
            "pairs": len(pairs),
            "context_rules": n_context,
            "many_to_one": len(many_to_one),
            "many_to_one_examples": {
                t: s[:4] for t, s in list(sorted(many_to_one.items()))[:6]
            },
            "one_to_many": len(one_to_many),
            "one_to_many_examples": {
                s: c for s, c in list(sorted(one_to_many.items()))[:6]
            },
            "verdict": verdict,
        }

    def build_ledger(self):
        out = {}
        paths = sorted((self.root / "maps").glob("*.isc"), key=lambda p: p.stem)
        for path in paths:
            out[path.stem] = self.analyze(path.stem)
        return out


def main():
    root = Path(__file__).resolve().parent.parent
    ledger = LedgerAnalyzer(root).build_ledger()
    dest = root / "docs" / "coverage" / "invertibility-ledger.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(ledger, indent=1, ensure_ascii=False), encoding="utf-8")
    tallies = defaultdict(int)
    for entry in ledger.values():
        tallies[entry.get("verdict", "ERROR")] += 1
    print(json.dumps(tallies, indent=2))
    print("ledger:", dest)


if __name__ == "__main__":
    try:
        main()
    except IscSyntaxError as e:
        print(f"syntax error: {e}", file=sys.stderr)
        sys.exit(1)
