#!/usr/bin/env python3
"""
Parlance data validator — reference implementation.

PASS 1  SCHEMA       — every /data file matches its JSON Schema.
PASS 2  CONSISTENCY  — every cross-reference resolves.
PASS 3  RELATIONSHIPS — character<->dialogue coverage, task graph
                        (cycles, orphans, ordering), gate/check issues,
                        ending reachability, flag hygiene.

Severity:
  ERROR -> fails the build (exit 1). A real inconsistency.
  WARN  -> printed, does NOT fail the build. Likely mid-development.

Run from repo root:  python tooling/validate.py
Validate another project:  python tooling/validate.py --root examples/mistfall-inn
Add  --strict  to make warnings fail too.

Importable without side effects: `validate_project(root)` runs every pass and
returns a ProjectValidator whose `errors` / `warnings` lists hold Issue tuples
(`.code` is the bracket tag, `.message` the text after it).
"""
import argparse
import glob
import json
import os
import unicodedata
import heapq
import math
import re
import sys
from collections import namedtuple

from jsonschema import Draft7Validator, ValidationError
from jsonschema import validators as _jsonschema_validators
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT7

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# One reported finding. Printed as "[CODE] message"; severity decides which
# bucket (errors/warnings) it lands in and therefore the exit code.
Issue = namedtuple("Issue", ["severity", "code", "message"])

# --- Dice notation (mirrors editor/runtime/src/dice.ts — keep in lockstep) ---
# Grammar: NdM, n >= 1, m >= 2. The skill value is a modifier, not notation.
DICE_RE = re.compile(r"(\d+)d(\d+)")  # always .fullmatch: `$` would admit a trailing newline
DEFAULT_DICE = (1, 20)
# Upper bounds, mirroring MAX_DICE_COUNT / MAX_DIE_SIDES in dice.ts: the
# editor's probability table allocates n·m cells, so the grammar alone let
# `200d1000` stall it and `1d99999999999999999999` throw out of it.
MAX_DICE_COUNT = 100
MAX_DIE_SIDES = 1000
# Most tied offer PAIRS reported per character before one summary line takes
# over (check_offers). Mirrors OFFER_TIE_REPORT_CAP in
# editor/core/src/validation/global.ts — keep in lockstep.
OFFER_TIE_REPORT_CAP = 10


# Whitespace class shared with editor/core/src/validator.ts. Explicit rather than
# .strip()/.trim(), which differ on U+FEFF, U+0085 and U+001C-1F.
_WS = "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def _skippable_node(n):
    """Whether a failed showIf SKIPS this node (interstitial: no choices, not
    isEnd) or only hides its line. Mirrors isSkippableNode in
    editor/runtime/src/nodeGate.ts — one definition per validator, same answer."""
    return not n.get("choices") and not n.get("isEnd")


def _WS_STRIP(t):
    return t.strip(_WS)

def parse_dice(notation):
    """Parse "NdM" → (n, m). Raises ValueError with the same messages dice.ts
    throws, so both validators report identically."""
    m = DICE_RE.fullmatch(notation.strip())
    if not m:
        raise ValueError(f"Invalid dice notation '{notation}': expected NdM (e.g. 1d20, 2d6)")
    n, sides = int(m.group(1)), int(m.group(2))
    if n < 1:
        raise ValueError(f"Invalid dice notation '{notation}': need at least 1 die")
    if sides < 2:
        raise ValueError(f"Invalid dice notation '{notation}': die must have at least 2 sides")
    if n > MAX_DICE_COUNT:
        raise ValueError(f"Invalid dice notation '{notation}': at most {MAX_DICE_COUNT} dice")
    if sides > MAX_DIE_SIDES:
        raise ValueError(f"Invalid dice notation '{notation}': a die has at most {MAX_DIE_SIDES} sides")
    return (n, sides)


def strip_comments(o):
    if isinstance(o, dict):
        return {k: strip_comments(v) for k, v in o.items() if k != "_comment"}
    if isinstance(o, list):
        return [strip_comments(x) for x in o]
    return o


# {var_id} placeholders in PLAYER-FACING strings (TEXT pass).
PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
# An `engine` effect's command name (mirrors ENGINE_COMMAND_PATTERN in
# editor/core/src/validation/ids.ts). Not an id: nothing indexes or renames it.
# Always .fullmatch, never .match against a `$`-anchored pattern: Python's `$`
# also matches before a trailing newline, so "shake\n" would pass here and fail
# the same regex in every JavaScript engine.
ENGINE_COMMAND = re.compile(r"[a-z][a-z0-9_]*")
# Entity ids (common.schema.json#/definitions/id, mirrors ID_PATTERN in
# editor/core/src/validation/ids.ts). The JSON Schema applies this to every
# built-in entity; custom rows are not described by a schema, so the loader
# applies it by hand — a row id becomes a filename and a URL segment.
ID_PATTERN = re.compile(r"[a-z][a-z0-9_]*")  # always .fullmatch


def ecma_pattern(pattern):
    """A JSON Schema `pattern` (ECMA-262 semantics) as an equivalent Python regex.

    The published schemas are consumed by JavaScript (the editor, engine ports)
    and by this validator, and the two regex dialects disagree on exactly one
    thing the schemas rely on: outside a character class, an unescaped `$`
    matches at the end of the string in ECMA-262 but ALSO before a trailing
    newline in Python. So "npc_keeper\\n" satisfied ^[a-z][a-z0-9_]*$ here and
    failed it in every JS engine — a file this validator passed and the editor
    rejected. `\Z` is Python's end-of-string-only anchor.
    """
    out = []
    in_class = False
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out.append(pattern[i:i + 2])
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
        elif ch == "[":
            in_class = True
        elif ch == "$":
            out.append(r"\Z")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_ECMA_CACHE = {}


def ecma_search(pattern, text):
    """`pattern` matches `text` under ECMA-262 anchoring (see ecma_pattern)."""
    rx = _ECMA_CACHE.get(pattern)
    if rx is None:
        rx = _ECMA_CACHE[pattern] = re.compile(ecma_pattern(pattern))
    return rx.search(text) is not None


def _ecma_pattern_keyword(validator, patrn, instance, schema):
    """jsonschema's `pattern` keyword, evaluated with ECMA-262 anchoring instead
    of Python re.search. Same message text as the library's own, so the shared
    conformance pins see no difference on the cases that already pass."""
    if validator.is_type(instance, "string") and not ecma_search(patrn, instance):
        yield ValidationError(f"{instance!r} does not match {patrn!r}")


# Draft 7 with ECMA-anchored patterns. This is the one validator class every
# schema check goes through — a plain Draft7Validator here would quietly
# re-admit the trailing newline.
SchemaValidator = _jsonschema_validators.extend(
    Draft7Validator, validators={"pattern": _ecma_pattern_keyword}
)


def condition_specificity(c):
    """How specific a condition tree is — the 'most specific offer wins' tiebreak
    (ws 17). Mirrors conditionSpecificity in editor/runtime/src/runtime.ts:
    absent 0, any leaf 1, all = sum, any = min, not = operand."""
    if not c or not isinstance(c, dict):
        return 0
    t = c.get("type")
    if t == "all":
        return sum(condition_specificity(m) for m in _members(c))
    if t == "any":
        of = _members(c)
        return 0 if not of else min(condition_specificity(m) for m in of)
    if t == "not":
        return condition_specificity(c.get("of"))
    return 1  # any leaf


def _members(c):
    """An all/any condition's `of` list, or [] when the shape is wrong. The
    helpers below run over offers of dialogues that FAILED the schema (a valid
    dialogue's set_active_dialogue reaches into them), so they cannot assume
    the shape the schema promised."""
    of = c.get("of")
    return [m for m in of if isinstance(m, dict)] if isinstance(of, list) else []


def _top_conjuncts(c):
    """Top-level conjuncts of a condition — an `all` flattened one level, else
    the condition itself. The unit the offer-exclusivity oracle reasons over."""
    if not isinstance(c, dict):
        return []
    if c.get("type") == "all":
        out = []
        for m in _members(c):
            out.extend(_top_conjuncts(m))
        return out
    return [c]


_NEG_INF = (float("-inf"), True)
_POS_INF = (float("inf"), True)


def _interval(op, v, negated):
    """The (lo, hi) a numeric comparison admits, each bound a (value, open)
    pair; None for the negation of `==` (a hole, not an interval)."""
    if not negated:
        return {
            ">=": ((v, False), _POS_INF),
            ">": ((v, True), _POS_INF),
            "<=": (_NEG_INF, (v, False)),
            "<": (_NEG_INF, (v, True)),
            "==": ((v, False), (v, False)),
        }.get(op)
    flipped = {">=": "<", ">": "<=", "<=": ">", "<": ">="}.get(op)
    return _interval(flipped, v, False) if flipped else None


# Custom types (data/types.json) — mirrors editor/core/src/customTypes.ts.
CUSTOM_REF_BUILTIN_TARGETS = ("skill", "faction", "character", "variable", "item", "dialogue", "quest", "location", "cutscene")
CUSTOM_FIELD_TYPES = ("string", "number", "boolean", "enum", "reference", "array", "object", "loreRef")
MAX_CUSTOM_DEPTH = 8
BUILTIN_DATA_NAMES = (
    "skills", "variables", "factions", "characters", "dialogues", "quests", "locations", "endings", "codex",
    "items", "portraits", "cutscenes", "locales", "vo", "bindings", "types", "rules", "progression",
)
_SAFE_PLURAL = re.compile(r"[A-Za-z0-9_-]+")  # always .fullmatch: `$` would admit a trailing newline
# Device names Windows reserves with or without an extension (data/con.json cannot exist there).
_WINDOWS_RESERVED = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])", re.IGNORECASE)


def custom_plural(type_id, type_def):
    """Where a type's rows live: its plural, or <id>s when absent or empty."""
    p = type_def.get("plural") if isinstance(type_def, dict) else None
    return p if isinstance(p, str) and p else type_id + "s"


_NUMERIC_KEYS = {"counter": "counter", "reputation": "faction", "relationship": "character", "skill": "skill"}


def _literal(c, negated=False, stage_order=None):
    """Reduce a conjunct to a literal — ("bool", key, value) or ("num", key, lo,
    hi) — or None. Mirrors `literal` in editor/core/src/offerExclusivity.ts.

    A flag or item literal needs a REAL boolean (TypeScript returns null for
    anything else; this used to coerce with bool()). With a `stage_order`
    lookup (quest id, stage id) -> order, a `quest` condition reduces to an
    interval on the stage ORDER — only the timeline derivation (ws 18) passes
    one, so the offer oracle's verdicts do not move."""
    if not isinstance(c, dict):
        return None
    t = c.get("type")
    if t == "not":
        inner = c.get("of")
        return None if negated or not isinstance(inner, dict) else _literal(inner, True, stage_order)
    if t == "flag":
        v = c.get("value")
        if not isinstance(v, bool):
            return None
        return ("bool", f"flag:{c.get('flag')}", (not v) if negated else v)
    if t == "item":
        v = c.get("has")
        if not isinstance(v, bool):
            return None
        return ("bool", f"item:{c.get('item')}", (not v) if negated else v)
    if t in _NUMERIC_KEYS:
        return _numeric_literal(f"{t}:{c.get(_NUMERIC_KEYS[t])}", c.get("op"), c.get("value"), negated)
    if t == "quest":
        if stage_order is None or not isinstance(c.get("quest"), str) or not isinstance(c.get("stage"), str):
            return None
        order = stage_order(c["quest"], c["stage"])
        if order is None:
            return None
        return _numeric_literal(f"quest:{c['quest']}", c.get("op"), order, negated)
    return None


def _numeric_literal(key, op, v, negated):
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
        return None
    iv = _interval(op, v, negated)
    return ("num", key, iv[0], iv[1]) if iv else None


def _interval_within(a_lo, a_hi, b_lo, b_hi):
    """Interval a admits no value outside interval b. Mirrors intervalWithin."""
    lo_ok = b_lo[0] < a_lo[0] or (b_lo[0] == a_lo[0] and (not b_lo[1] or a_lo[1]))
    hi_ok = a_hi[0] < b_hi[0] or (a_hi[0] == b_hi[0] and (not b_hi[1] or a_hi[1]))
    return lo_ok and hi_ok


def _literal_implies(a, b):
    """A state satisfying literal a satisfies literal b. Mirrors literalImplies."""
    if a[1] != b[1] or a[0] != b[0]:
        return False
    if a[0] == "bool":
        return a[2] == b[2]
    return _interval_within(a[2], a[3], b[2], b[3])


def _positive_flag_leaves(c, out):
    """Every `flag` leaf NOT under a `not`, descending all/any, WHATEVER its
    value — the twin of positiveFlagReads in questDependencyGraph.ts, which the
    TypeScript flag edges use. (positive_flag_needs respects `value`; the
    timeline mirror must not, or the two validators disagree on requires
    edges.)"""
    if not isinstance(c, dict):
        return out
    t = c.get("type")
    if t == "flag":
        if isinstance(c.get("flag"), str):
            out.append(c["flag"])
    elif t in ("all", "any"):
        of = c.get("of")
        for m in (of if isinstance(of, list) else []):
            _positive_flag_leaves(m, out)
    return out


def _flags_set_true(effects):
    out = []
    for e in effects if isinstance(effects, list) else []:
        if isinstance(e, dict) and e.get("type") == "set_flag" and e.get("value") is True and isinstance(e.get("flag"), str):
            out.append(e["flag"])
    return out


def _quest_setter_index(quests):
    """flag -> the quests whose stage onComplete or outcome effects set it TRUE,
    built once. The twin of buildFlagSetterIndex; a false write never sets."""
    index = {}
    for q in quests:
        qid = q["id"]
        stages = q.get("stages")
        outcomes = q.get("outcomes")
        flags = set()
        for st in stages if isinstance(stages, list) else []:
            if isinstance(st, dict):
                flags.update(_flags_set_true(st.get("onComplete")))
        for oc in outcomes if isinstance(outcomes, list) else []:
            if isinstance(oc, dict):
                flags.update(_flags_set_true(oc.get("effects")))
        for f in flags:
            index.setdefault(f, set()).add(qid)
    return index


def _quest_requires_edges(quests, setters, facts):
    """(from, to) requires pairs, deduplicated: buildQuestFlagEdges' flag edges
    (availableWhen's positive flag leaves resolved through the setter index)
    plus each top-level quest / questOutcome read of availableWhen. O(reads)."""
    edges = set()
    for q in quests:
        qid = q["id"]
        av = q.get("availableWhen")
        if av:
            for f in _positive_flag_leaves(av, []):
                for src in setters.get(f, ()):
                    if src != qid:
                        edges.add((src, qid))
        for src in facts[qid]["quest_reads"] if qid in facts else []:
            if src != qid and src in facts:
                edges.add((src, qid))
    return edges


def _reach(seeds, nxt):
    seen = set(seeds)
    queue = list(seen)
    i = 0
    while i < len(queue):
        for n in nxt.get(queue[i], ()):
            if n not in seen:
                seen.add(n)
                queue.append(n)
        i += 1
    return seen


# The ops under which a quest read needs the quest to have PROGRESSED: an
# unadvanced quest makes `<` and `<=` true, so a "before stage" read is neither a
# push source nor a requires edge (design § 1 of
# openspec/changes/temporal-derivation-gaps). The twin of PROGRESS_OPS.
_PROGRESS_OPS = (">=", ">", "==")


def _quest_read(c):
    """questRead's twin: the quest a quest / questOutcome read needs to have
    progressed, else None."""
    if not isinstance(c, dict) or not isinstance(c.get("quest"), str):
        return None
    t = c.get("type")
    if t == "quest" and isinstance(c.get("stage"), str) and isinstance(c.get("op"), str) and c["op"] in _PROGRESS_OPS:
        return c["quest"]
    if t == "questOutcome" and isinstance(c.get("outcome"), str):
        return c["quest"]
    return None


def _gate_source(c):
    """A push-group source read from one condition AS WRITTEN: ("flag", f) for a
    `flag ... true` read, ("quest", q) for a quest read that needs progress
    (_quest_read), else None."""
    if not isinstance(c, dict):
        return None
    t = c.get("type")
    if t == "flag" and c.get("value") is True and isinstance(c.get("flag"), str):
        return ("flag", c["flag"])
    q = _quest_read(c)
    return ("quest", q) if q is not None else None


def _gate_groups(cond):
    """gateGroupsOf (editor/core/src/timeline.ts): one group per top-level conjunct
    that can only hold after its sources have run — a flag-true read, a quest read,
    or an `any` whose every disjunct is one of those (design § 1 of
    openspec/changes/temporal-earliest-setter). Sources deduplicated, and identical
    groups collapse."""
    out, seen = [], set()
    for conj in _top_conjuncts(cond):
        if conj.get("type") == "any":
            of = conj.get("of") if isinstance(conj.get("of"), list) else []
            leaves = [_gate_source(m) for m in of]
            sources = leaves if of and all(l is not None for l in leaves) else None
        else:
            l = _gate_source(conj)
            sources = [l] if l is not None else None
        if not sources:
            continue
        key = frozenset(sources)
        if key in seen:
            continue
        seen.add(key)
        out.append(sorted(key))
    return out


def _push_groups(facts, setters, never_late=()):
    """buildPushGroups' twin, built per flag: each flag's quest setters, each group's
    owner and sources, and who waits on what. A group with a source that can never
    be late (no other quest setter, a flag in `never_late` — the taint re-run —, an
    unknown quest, the owner itself) is dropped."""
    flag_setters = {f: set(q for q in qs if q in facts) for f, qs in setters.items()}
    flag_setters = {f: qs for f, qs in flag_setters.items() if qs}
    sets_by_quest = {}
    for f, qs in flag_setters.items():
        for q in qs:
            sets_by_quest.setdefault(q, []).append(f)
    owners, sizes = [], []
    quest_waiters, flag_waiters, self_waiters = {}, {}, {}
    for qid, f in facts.items():
        for group in f["groups"]:
            ok = True
            for kind, name in group:
                if kind == "quest":
                    ok = name in facts and name != qid
                else:
                    qs = flag_setters.get(name, ())
                    ok = name not in never_late and len(qs) - (1 if qid in qs else 0) > 0
                if not ok:
                    break
            if not ok:
                continue
            g = len(owners)
            owners.append(qid)
            sizes.append(len(group))
            for kind, name in group:
                if kind == "quest":
                    quest_waiters.setdefault(name, []).append(g)
                elif qid in flag_setters[name]:
                    self_waiters.setdefault(name, {}).setdefault(qid, []).append(g)
                else:
                    flag_waiters.setdefault(name, []).append(g)
    return {"flag_setters": flag_setters, "sets_by_quest": sets_by_quest, "owners": owners, "sizes": sizes,
            "quest_waiters": quest_waiters, "flag_waiters": flag_waiters, "self_waiters": self_waiters}


def _past_boundary(seeds, pg):
    """pastBoundary's twin: Horn propagation from the satisfiers. A flag is late for
    a non-setter reader when no setter is left, and for a setter-reader when the
    one setter left is that reader. Linear in the setter index and the groups."""
    remaining = {f: len(qs) for f, qs in pg["flag_setters"].items()}
    left_setters = {f: set(qs) for f, qs in pg["flag_setters"].items()}
    left = list(pg["sizes"])
    past = set()
    queue = []

    def add(q):
        if q not in past:
            past.add(q)
            queue.append(q)

    def tick(g):
        left[g] -= 1
        if left[g] == 0:
            add(pg["owners"][g])

    for q in seeds:
        add(q)
    i = 0
    while i < len(queue):
        q = queue[i]
        i += 1
        for g in pg["quest_waiters"].get(q, ()):
            tick(g)
        for f in pg["sets_by_quest"].get(q, ()):
            remaining[f] -= 1
            left_setters[f].discard(q)
            if remaining[f] == 0:
                for g in pg["flag_waiters"].get(f, ()):
                    tick(g)
            elif remaining[f] == 1:
                (last,) = left_setters[f]
                for g in pg["self_waiters"].get(f, {}).get(last, ()):
                    tick(g)
    return past


def _derive_timeline(quests, rules):
    """The rule-relevant half of deriveTimeline (editor/core/src/timeline.ts),
    item for item as design § 1 of openspec/changes/temporal-time-family lists
    it: per-quest gate literals and opaque bit, requires edges, the derived act
    by one earliest-setter pass per boundary literal (_past_boundary, design § 2
    of openspec/changes/temporal-earliest-setter), the effective act, the day from
    the primary clock, and each line's stops (Kahn over member-restricted edges,
    smallest (act, day, id) first, through a heap) and gaps."""
    time = rules.get("time") if isinstance(rules, dict) else None
    time = time if isinstance(time, dict) else None
    qrules = rules.get("quest") if isinstance(rules, dict) else None
    qrules = qrules if isinstance(qrules, dict) else None
    by_id = {}
    for q in quests:
        by_id[q["id"]] = q

    def stage_order(quest, stage):
        q = by_id.get(quest)
        stages = q.get("stages") if q else None
        for st in stages if isinstance(stages, list) else []:
            if isinstance(st, dict) and st.get("id") == stage:
                o = st.get("order")
                return o if isinstance(o, (int, float)) and not isinstance(o, bool) else None
        return None

    clock = []
    for ck in (time.get("clock") if time and isinstance(time.get("clock"), list) else []):
        if isinstance(ck, dict) and isinstance(ck.get("counter"), str):
            clock.append(ck["counter"])
    primary = clock[0] if clock else None

    facts = {}
    for qid, q in by_id.items():
        lits, opaque, reads = [], False, []
        for conj in _top_conjuncts(q.get("availableWhen")):
            lit = _literal(conj, False, stage_order)
            if lit:
                lits.append(lit)
            r = _quest_read(conj)
            if r is not None:
                reads.append(r)
            if not lit:
                opaque = True
        tags = [t for t in (q.get("tags") if isinstance(q.get("tags"), list) else []) if isinstance(t, str)]
        facts[qid] = {"lits": lits, "opaque": opaque, "quest_reads": reads, "tags": tags, "groups": _gate_groups(q.get("availableWhen"))}

    qlist = list(by_id.values())
    setters = _quest_setter_index(qlist)
    edges = _quest_requires_edges(qlist, setters, facts)

    acts = [a for a in (time.get("acts") if time and isinstance(time.get("acts"), list) else []) if isinstance(a, dict) and isinstance(a.get("id"), str)]
    declared = len(acts) > 0
    act_index = {}
    for i, a in enumerate(acts):
        act_index[a["id"]] = i
    derived = _assign_acts(acts, facts, _push_groups(facts, setters), stage_order)

    cards = {}
    for qid, f in facts.items():
        tagged = [act_index[t] for t in f["tags"] if t in act_index]
        if declared and tagged:
            act, source = max(tagged), "tag"
        elif not declared or f["opaque"]:
            act, source = 0, "uncertain"
        else:
            act, source = derived[qid], "derived"
        day = None
        if primary is not None:
            for lit in f["lits"]:
                if lit[0] != "num" or lit[1] != f"counter:{primary}" or not math.isfinite(lit[2][0]):
                    continue
                m = lit[2][0] + 1 if lit[2][1] else lit[2][0]
                day = m if day is None else max(day, m)
        line = next((t[len("line:"):] for t in f["tags"] if t.startswith("line:") and len(t) > len("line:")), None)
        cards[qid] = {
            "act": act, "source": source, "derived": derived[qid] if declared else 0,
            "opaque": f["opaque"], "day": day, "line": line,
        }

    members = {}
    for qid in facts:
        line = cards[qid]["line"]
        if line is not None:
            members.setdefault(line, []).append(qid)
    lanes, seen = [], set()
    for l in (qrules.get("lines") if qrules and isinstance(qrules.get("lines"), list) else []):
        if isinstance(l, dict) and isinstance(l.get("id"), str) and l["id"] not in seen:
            seen.add(l["id"])
            lanes.append(l["id"])
    for l in sorted(members):
        if l not in seen:
            seen.add(l)
            lanes.append(l)

    def key(qid):
        c = cards[qid]
        return (c["act"], c["day"] if c["day"] is not None else 0, qid)

    lines = []
    for lid in lanes:
        ms = set(members.get(lid, []))
        out = {m: [] for m in ms}
        indeg = {m: 0 for m in ms}
        for a, b in edges:
            if a in ms and b in ms:
                out[a].append(b)
                indeg[b] += 1
        heap = [key(m) for m in ms if indeg[m] == 0]
        heapq.heapify(heap)
        stops, placed = [], set()
        while heap:
            q = heapq.heappop(heap)[2]
            stops.append(q)
            placed.add(q)
            for n in out[q]:
                indeg[n] -= 1
                if indeg[n] == 0:
                    heapq.heappush(heap, key(n))
        for m in sorted((m for m in ms if m not in placed), key=key):
            stops.append(m)
        reached = _reach([stops[0]], out) if stops else set()
        lines.append({"id": lid, "stops": stops, "gaps": [s for s in stops if s not in reached]})

    act_ids = [a["id"] for a in acts]
    return {"declared": declared, "acts": act_ids, "cards": cards, "lines": lines, "setters": setters,
            "derivation": (acts, facts, setters, stage_order)}


def _assign_acts(acts, facts, groups, stage_order):
    """assignActs' twin: each quest's greatest derived act, one _past_boundary per
    boundary literal."""
    derived = {qid: 0 for qid in facts}
    for n in range(1, len(acts)):
        sw = acts[n].get("startsWhen")
        if sw is None:
            continue
        conjs = _top_conjuncts(sw)
        lits = [_literal(c, False, stage_order) for c in conjs]
        if not conjs or any(l is None for l in lits):
            continue
        satisfied = None
        for L in lits:
            seeds = [qid for qid, f in facts.items() if any(_literal_implies(g, L) for g in f["lits"])]
            reached = _past_boundary(seeds, groups)
            satisfied = reached if satisfied is None else (satisfied & reached)
            if not satisfied:
                break
        for qid in satisfied or ():
            derived[qid] = n
    return derived


def _tainted_cards(tl, never_late):
    """taintedCards' twin (design § 2 of openspec/changes/temporal-derivation-gaps):
    the acts re-run with every flag in `never_late` never late; a quest whose clean
    act is lower than its derived act is tainted. quest -> its reasons."""
    if not tl["declared"]:
        return {}
    acts, facts, setters, stage_order = tl["derivation"]
    clean = _assign_acts(acts, facts, _push_groups(facts, setters, never_late), stage_order)
    out = {}
    for qid, f in facts.items():
        if clean[qid] >= tl["cards"][qid]["derived"]:
            continue
        named = sorted({name for g in f["groups"] for kind, name in g if kind == "flag" and name in never_late})
        out[qid] = [f"pushed-by-non-quest-flag:{n}" for n in named] if named else ["pushed-by-non-quest-flag"]
    return out


def _early_flag(cond, owner, setters, non_quest, sure, act_of):
    """earlyFlag's twin (TIME-6): when every top-level conjunct of `cond` is a
    `flag ... true` read of a flag with quest setters, none of them `owner`, none a
    non-quest flag, every setter sure — (flag, act, setter) for the flag first set
    latest, its act the earliest of its setters'. Else None."""
    conjs = _top_conjuncts(cond)
    if not conjs:
        return None
    flags = set()
    for c in conjs:
        if c.get("type") != "flag" or c.get("value") is not True or not isinstance(c.get("flag"), str):
            return None
        flags.add(c["flag"])
    best = None
    for f in sorted(flags):
        writers = setters.get(f)
        if not writers or owner in writers or f in non_quest:
            return None
        low, at = math.inf, ""
        for w in sorted(writers):
            if not sure(w):
                return None
            a = act_of(w)
            if a < low:
                low, at = a, w
        if best is None or low > best[1]:
            best = (f, low, at)
    return best


def _below(x, y):
    """Bound x lies strictly below bound y (touching counts when either is open)."""
    return x[0] < y[0] or (x[0] == y[0] and (x[1] or y[1]))


def _literals_contradict(a, b):
    if a[1] != b[1]:
        return False
    if a[0] == "bool" and b[0] == "bool":
        return a[2] != b[2]
    if a[0] == "num" and b[0] == "num":
        return _below(a[3], b[2]) or _below(b[3], a[2])
    return False


def _condition_contradicts(c, b):
    """Does conjunct `c` contradict condition `b`? A boolean or numeric literal
    contradicts b if b has a top-level literal on the same variable with the
    other value / a disjoint interval; an `any` contradicts b iff EVERY member
    does. Mirrors `conditionContradicts` in editor/core/src/offerExclusivity.ts."""
    if c.get("type") == "any":
        return all(_condition_contradicts(m, b) for m in _members(c))
    lc = _literal(c)
    if lc is None:
        return False
    for d in _top_conjuncts(b):
        ld = _literal(d)
        if ld is not None and _literals_contradict(lc, ld):
            return True
    return False


def _offer_outranks(id_a, offer_a, id_b, offer_b):
    """Does offer a beat offer b when both are eligible — the runtime's ranking:
    priority tier, then condition specificity, then the lower id."""
    pa, pb = offer_a.get("priority", 0), offer_b.get("priority", 0)
    if pa != pb:
        return pa > pb
    sa, sb = condition_specificity(offer_a.get("when")), condition_specificity(offer_b.get("when"))
    if sa != sb:
        return sa > sb
    return id_a < id_b


def condition_reads_flag(c, flag):
    """Does this gate REQUIRE `flag` true — a top-level conjunct `flag f=true`?
    The test for a forced offer. Mirrors `conditionReadsFlag` in
    editor/runtime/src/forcedOffer.ts."""
    return bool(c) and any(
        t.get("type") == "flag" and t.get("flag") == flag and t.get("value") is True
        for t in _top_conjuncts(c)
    )


def offers_exclusive(a, b):
    """Two offer conditions are provably exclusive if some top-level conjunct of
    one contradicts the other: opposite values of one flag/item, disjoint ranges
    of one counter/reputation/relationship/skill (each also under a `not`), or
    an `any` whose every side does. A fallback (no when) is never exclusive. Shared by
    the validator's tie rule and migrate_ladders.py (ws 17) so they never
    disagree about which pairs need a priority tier."""
    if not a or not b:
        return False
    return (any(_condition_contradicts(c, b) for c in _top_conjuncts(a))
            or any(_condition_contradicts(c, a) for c in _top_conjuncts(b)))


def _section(rules, key):
    """A rules.json section as a dict, or {} when it is absent or not an object."""
    s = rules.get(key)
    return s if isinstance(s, dict) else {}


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class ProjectValidator:
    """All registries + passes for one project root. Construct, then run()."""

    def __init__(self, root):
        self.root = os.path.abspath(root)
        self.errors = []    # list[Issue]
        self.warnings = []  # list[Issue]

        # parlance.config.json mirrors the editor's per-project overrides (see
        # SETUP_AND_MANAGEMENT.md §4); absent or malformed falls back to defaults.
        cfg = {}
        cfg_path = os.path.join(self.root, "parlance.config.json")
        if os.path.exists(cfg_path):
            try:
                # utf-8-sig: decode as UTF-8 and drop a leading BOM if there is
                # one (Windows PowerShell 5.1 and older Notepad write it). The
                # editor strips it too; without this a BOM'd config silently
                # read as {} and the project's custom dirs were ignored.
                with open(cfg_path, encoding="utf-8-sig") as f:
                    cfg = json.load(f)
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as e:
                self.err("SCHEMA", f"parlance.config.json: invalid JSON: {e}")
                cfg = {}
            except OSError as e:
                self.err("SCHEMA", f"parlance.config.json: cannot read file: {e}")
                cfg = {}
            if cfg is None:
                cfg = {}
            elif not isinstance(cfg, dict):
                # A list or a scalar has no `.get`: this used to be an
                # AttributeError before the first pass ran.
                self.err("SCHEMA", f"parlance.config.json: expected an object, got {type(cfg).__name__}")
                cfg = {}

        def cfg_dir(key, default):
            v = cfg.get(key)
            if v is None or v == "":
                return default
            if not isinstance(v, str):
                # os.path.join(root, 5) is a TypeError, not a SCHEMA error.
                self.err("SCHEMA", f"parlance.config.json: '{key}' must be a path string, got {type(v).__name__}")
                return default
            return v

        self.data_dir = os.path.join(self.root, cfg_dir("data", "data"))
        self.lore_dir = os.path.join(self.root, cfg_dir("lore", "lore"))
        # Route/snapshot fixtures are regression tests, not narrative content, so
        # they live beside data/ rather than inside it — a shipping game never
        # loads them.
        self.tests_dir = os.path.join(self.root, cfg_dir("tests", "tests"))
        # Schemas ship with the tool: a project only needs its own schema/ to pin
        # a specific contract version, so fall back to this repo's set (same rule
        # the editor host applies).
        self.schema_dir = os.path.join(self.root, cfg_dir("schema", "schema"))
        if not os.path.isdir(self.schema_dir):
            self.schema_dir = os.path.join(REPO_ROOT, "schema")

        # The schemas cross-reference each other by bare filename
        # ("common.schema.json#/...") rather than by URL, so every one is
        # registered under that name and resolution stays entirely offline — no
        # schema is ever fetched.
        #
        # `referencing` rather than jsonschema's RefResolver, which has been
        # deprecated since jsonschema 4.18 and is slated for removal.
        self.schema_store = {}
        for sp in glob.glob(os.path.join(self.schema_dir, "*.schema.json")):
            s = self._read_json(sp)
            if s is None:
                continue
            self.schema_store[os.path.basename(sp)] = s
            if "$id" in s:
                self.schema_store[s["$id"]] = s
        self.schema_registry = Registry().with_resources(
            (name, Resource(contents=s, specification=DRAFT7))
            for name, s in self.schema_store.items()
        )
        # Compiled-validator cache: one Draft7Validator per schema file, not one
        # per entity checked against it.
        self._validator_cache = {}

        # Registries
        self.skills, self.factions, self.characters, self.variables = {}, {}, {}, {}
        self.items = {}
        self.dialogues, self.quests, self.locations, self.endings = {}, {}, {}, {}
        self.codex = {}
        self.portraits, self.cutscenes = {}, {}
        self.routes, self.snapshots = {}, {}
        self.progression = None
        self.rules = None
        self.engine_commands = None
        self.entity_types = {}
        self.custom_entities = {}
        # Paths the single-file registries were loaded from (for messages).
        self._registry_paths = {}

        # Entities that failed the SCHEMA pass: (kind, id) pairs. They stay in
        # the registries so references to them still resolve, but the
        # consistency passes skip walking them — malformed input degrades to
        # reported SCHEMA errors instead of a KeyError mid-pass.
        self.schema_failed = set()

        # Tracking sets for the hygiene passes
        self.flags_written, self.flags_read = set(), set()
        self.texts_written, self.texts_read = set(), set()
        self.reps_adjusted, self.reps_read = set(), set()
        self.rels_adjusted, self.rels_read = set(), set()
        # TIME (ws 18): counters any adjust_counter names, and flags set true by
        # something other than a quest.
        self.counters_adjusted = set()
        self.flags_set_true_nonquest = set()
        self.triggered_cutscenes = set()
        self.xp_grants = []  # (amount, where)
        self.used_portraits = set()
        self.used_vo_keys = set()
        self.chars_with_dialogue = set()
        # characterId -> [dialogue ids naming them as ROOT speaker]. The offer
        # pass uses this to spot dialogues nothing can reach: a speakerId does
        # NOT make a dialogue discoverable — only an offer, or a world
        # placement, does.
        self.dialogues_by_speaker = {}

        self.default_dice = DEFAULT_DICE
        self.exclusive_groups = []

    # -- issue plumbing ------------------------------------------------------

    def err(self, code, message):
        self.errors.append(Issue("error", code, message))

    def warn(self, code, message):
        self.warnings.append(Issue("warning", code, message))

    @property
    def issues(self):
        return self.errors + self.warnings

    def rel(self, path):
        return os.path.relpath(path, self.root)

    # -- loading -------------------------------------------------------------

    def _read_json(self, path):
        """Load a JSON file; malformed JSON becomes a SCHEMA error instead of a
        crash, and the file is skipped."""
        try:
            # utf-8-sig, not the platform default: the format is UTF-8, and a
            # leading byte-order mark (Windows PowerShell 5.1 / older Notepad)
            # is an encoding signature, not content. The editor's parse()
            # strips it as well, and the two validators must agree on which
            # files load (conformance case utf8-bom-loaded).
            with open(path, encoding="utf-8-sig") as f:
                return json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self.err("SCHEMA", f"{self.rel(path)}: invalid JSON: {e}")
            return None
        except RecursionError:
            # json.load recurses per nesting level; a few thousand `[` is a
            # RecursionError, not a JSONDecodeError, and it is still malformed
            # input rather than a validator crash.
            self.err("SCHEMA", f"{self.rel(path)}: invalid JSON: nested too deeply to parse")
            return None
        except OSError as e:
            self.err("SCHEMA", f"{self.rel(path)}: cannot read file: {e}")
            return None

    def _validator_for(self, fn):
        v = self._validator_cache.get(fn)
        if v is None:
            v = SchemaValidator(self.schema_store[fn], registry=self.schema_registry)
            self._validator_cache[fn] = v
        return v

    def schema_check(self, path, fn, obj):
        """Returns True when the entity is schema-clean."""
        ok = True
        # A leftover `character.dialogues` ladder is a migration task, not a
        # shape error (ws 17): report MIGRATE naming the script, and skip the
        # bare additionalProperties reject so a stale project gets an actionable
        # message and the character otherwise validates normally.
        legacy_ladder = (
            fn == "character.schema.json"
            and isinstance(obj, dict)
            and "dialogues" in obj
        )
        try:
            errors = sorted(self._validator_for(fn).iter_errors(strip_comments(obj)), key=str)
        except RecursionError:
            # A document json.load accepted but the schema walk cannot descend
            # (every `$ref` level costs frames). Malformed input, not a crash.
            self.err("SCHEMA", f"{self.rel(path)}: nested too deeply to validate against {fn}")
            return False
        for e in errors:
            if legacy_ladder and e.validator == "additionalProperties" and "dialogues" in e.message:
                continue
            ok = False
            self.err("SCHEMA", f"{self.rel(path)}: {e.message} (at {'/'.join(map(str, e.path)) or 'root'})")
        if legacy_ladder:
            self.err("MIGRATE", f"{self.rel(path)}: character still carries a 'dialogues' ladder (Parlance 0.13) — convert it to dialogue offers: Validation panel → \"Convert ladders to offers\", or `parlance migrate` (outside the editor: python3 tooling/scripts/migrate_ladders.py)")
        return ok

    def valid(self, kind, eid):
        return (kind, eid) not in self.schema_failed

    def _load_registry_file(self, filename, list_key, schema_fn, reg, kind):
        """Single-file registry (skills.json, variables.json, ...). Mirrors the
        [DUP] check load_dir has — a duplicated id in one of these silently
        last-wins otherwise."""
        p = os.path.join(self.data_dir, filename)
        if not os.path.exists(p):
            return
        self._registry_paths[kind] = p
        doc = self._read_json(p)
        if doc is None:
            return
        if not isinstance(doc, dict):
            # `7` or `[]` used to load as an empty registry with nothing said.
            self.err("SCHEMA", f"{self.rel(p)}: expected an object with a '{list_key}' array, got {type(doc).__name__}")
            return
        entries = doc.get(list_key)
        if entries is None and list_key not in doc:
            entries = []
        if not isinstance(entries, list):
            # {"skills": null} was a TypeError on the for-loop below.
            self.err("SCHEMA", f"{self.rel(p)}: '{list_key}' must be an array, got {type(entries).__name__}")
            return
        for entry in entries:
            if not isinstance(entry, dict):
                self.err("SCHEMA", f"{self.rel(p)}: {list_key} entry is not an object: {entry!r}")
                continue
            ok = self.schema_check(p, schema_fn, entry)
            eid = entry.get("id")
            if not isinstance(eid, str):
                continue  # missing/invalid id already reported by the schema pass
            if eid in reg:
                self.err("DUP", f"duplicate {kind} id '{eid}' in {self.rel(p)}")
            reg[eid] = entry
            if not ok:
                self.schema_failed.add((kind, eid))

    def _load_dir(self, sub, schema_fn, reg, kind, base=None):
        # Recursive: dir-mode entities may be organised into nested zone/chapter
        # subdirs (e.g. dialogues/act1/dlg_foo.json). Ids stay globally unique.
        for p in glob.glob(os.path.join(base or self.data_dir, sub, "**", "*.json"), recursive=True):
            if p.endswith(".layout.json"):
                continue  # editor layout sidecars carry no entity data
            o = self._read_json(p)
            if o is None:
                continue
            if not isinstance(o, dict):
                self.err("SCHEMA", f"{self.rel(p)}: expected an object, got {type(o).__name__}")
                continue
            ok = self.schema_check(p, schema_fn, o)
            eid = o.get("id")
            if not isinstance(eid, str):
                continue  # missing/invalid id already reported by the schema pass
            if eid in reg:
                self.err(
                    "DUP",
                    f"duplicate {kind} id '{eid}' in {sub}/ "
                    f"({self.rel(reg[eid][1])} and {self.rel(p)})",
                )
            reg[eid] = (o, p)
            if not ok:
                self.schema_failed.add((kind, eid))

    def load(self):
        self._load_registry_file("skills.json", "skills", "skill.schema.json", self.skills, "skill")
        self._load_registry_file("variables.json", "variables", "variable.schema.json", self.variables, "variable")
        self._load_registry_file("items.json", "items", "item.schema.json", self.items, "item")
        self._load_registry_file("portraits.json", "portraits", "portrait.schema.json", self.portraits, "portrait")

        prog_path = os.path.join(self.data_dir, "progression.json")
        if os.path.exists(prog_path):
            self.progression = self._read_json(prog_path)
            if self.progression is not None:
                # Read afterwards whether or not it passed: check_progression
                # checks the type of every field it compares.
                self.schema_check(prog_path, "progression.schema.json", self.progression)
        rules_path = os.path.join(self.data_dir, "rules.json")
        if os.path.exists(rules_path):
            self.rules = self._read_json(rules_path)
            if self.rules is not None:
                # Read afterwards whether or not it passed: resolve_rules checks
                # the shape of every section it reads.
                self.schema_check(rules_path, "rules.schema.json", self.rules)

        self._load_dir("factions", "faction.schema.json", self.factions, "faction")
        self._load_dir("characters", "character.schema.json", self.characters, "character")
        self._load_dir("dialogues", "dialogue.schema.json", self.dialogues, "dialogue")
        self._load_dir("quests", "quest.schema.json", self.quests, "quest")
        self._load_dir("locations", "location.schema.json", self.locations, "location")
        self._load_dir("endings", "ending.schema.json", self.endings, "ending")
        self._load_dir("codex", "codex.schema.json", self.codex, "codex")
        self._load_dir("cutscenes", "cutscene.schema.json", self.cutscenes, "cutscene")
        self._load_dir("routes", "route.schema.json", self.routes, "route", self.tests_dir)
        self._load_dir("snapshots", "snapshot.schema.json", self.snapshots, "snapshot", self.tests_dir)

        types_path = os.path.join(self.data_dir, "types.json")
        if os.path.exists(types_path):
            doc = self._read_json(types_path)
            if doc is not None and not isinstance(doc, dict):
                # An array of declarations is a shape the editor rejects (its
                # loader reports SCHEMA); this used to skip it without a word.
                self.err("SCHEMA", f"{self.rel(types_path)}: expected an object of type declarations keyed by type id, got {type(doc).__name__}")
            if isinstance(doc, dict):
                self.entity_types = doc
                for type_id, type_def in self.entity_types.items():
                    reg = {}
                    self.custom_entities[type_id] = reg
                    if not isinstance(type_def, dict):
                        continue
                    # `or`, not a .get default: an EMPTY plural also means "<id>s"
                    # (as the TypeScript loader has it). "" made this join to
                    # data/ itself and read every JSON file there as a row.
                    plural = custom_plural(type_id, type_def)
                    # An unsafe plural ("../x") would steer the read outside
                    # data/: nothing is loaded, and check_type_declarations says so.
                    if not _SAFE_PLURAL.fullmatch(plural):
                        continue
                    sub_dir = os.path.join(self.data_dir, plural)
                    file_path = os.path.join(self.data_dir, f"{plural}.json")
                    if os.path.isdir(sub_dir):
                        for p in glob.glob(os.path.join(sub_dir, "**", "*.json"), recursive=True):
                            if p.endswith(".layout.json"):
                                continue
                            o = self._read_json(p)
                            if isinstance(o, dict) and "id" in o:
                                self._register_custom_row(reg, type_id, o, p)
                    elif os.path.exists(file_path):
                        raw = self._read_json(file_path)
                        if isinstance(raw, dict):
                            if plural in raw and isinstance(raw[plural], list):
                                for item in raw[plural]:
                                    if isinstance(item, dict) and "id" in item:
                                        self._register_custom_row(reg, type_id, item, file_path)
                            else:
                                for k, v in raw.items():
                                    if isinstance(v, dict) and "id" in v:
                                        self._register_custom_row(reg, type_id, v, file_path)

    def _register_custom_row(self, reg, type_id, row, path):
        """One custom row into its type's registry. The id is checked against
        ID_PATTERN here because no JSON Schema describes a custom row, and the
        id becomes a filename and a URL segment (the editor refuses to WRITE
        one that fails it). A non-string id used to be a TypeError on the
        `in reg` lookup; a string one that fails the pattern is registered
        anyway so references to it still resolve, beside its SCHEMA error."""
        eid = row["id"]
        if not isinstance(eid, str):
            self.err("SCHEMA", f"{self.rel(path)}: {type_id} row id must be a string, got {type(eid).__name__}")
            return
        if not ID_PATTERN.fullmatch(eid):
            self.err("SCHEMA", f"{self.rel(path)}: {type_id} row id {json.dumps(eid, ensure_ascii=False)} is not lowercase snake_case")
        if eid in reg:
            self.err("DUP", f"duplicate {type_id} id '{eid}' in {self.rel(path)}")
        reg[eid] = (row, path)

    # -- ref helpers ---------------------------------------------------------

    def ref_item(self, i, w):
        # Items are their own registry now, not a variable kind.
        if i not in self.items:
            self.err("REF", f"{w}: unregistered item '{i}' (add to items.json)")

    def ref_skill(self, s, w):
        if s not in self.skills:
            self.err("REF", f"{w}: unknown skill '{s}'")

    def ref_faction(self, f, w):
        if f not in self.factions:
            self.err("REF", f"{w}: unknown faction '{f}'")

    def ref_char(self, c, w):
        if c not in self.characters:
            self.err("REF", f"{w}: unknown character '{c}'")

    def ref_node_speaker(self, s, w):
        # Node-level speakerId, unlike the dialogue-level one, may name a
        # character OR a skill (N1 — a skill-voiced narration beat). Mirrors
        # checkNodeSpeakerRef in editor/core/src/validator.ts — keep in lockstep.
        is_char = s in self.characters
        is_skill = s in self.skills
        if not is_char and not is_skill:
            self.err("REF", f"{w}: unknown speaker '{s}' — not a character or skill id")
        elif is_char and is_skill:
            self.err("REF", f"{w}: speaker '{s}' matches both a character and a skill id — ambiguous")

    def ref_var(self, v, k, w):
        x = self.variables.get(v)
        if not x:
            self.err("REF", f"{w}: unregistered {k} '{v}' (add to variables.json)")
        else:
            kind = x.get("kind")
            if kind is not None and kind != k:
                self.err("REF", f"{w}: '{v}' is a {kind}, used as {k}")

    def _check_ref(self, target_id, target_kind, where):
        found = False
        if target_kind == "skill":
            found = target_id in self.skills
        elif target_kind == "faction":
            found = target_id in self.factions
        elif target_kind == "character":
            found = target_id in self.characters
        elif target_kind == "variable":
            found = target_id in self.variables
        elif target_kind == "item":
            found = target_id in self.items
        elif target_kind == "dialogue":
            found = target_id in self.dialogues
        elif target_kind == "quest":
            found = target_id in self.quests
        elif target_kind == "location":
            found = target_id in self.locations
        elif target_kind == "cutscene":
            found = target_id in self.cutscenes
        else:
            custom_reg = self.custom_entities.get(target_kind, {})
            found = target_id in custom_reg
        if not found:
            self.err("REF", f"{where}: unknown {target_kind} '{target_id}'")

    # A valid entity may name a quest or location that FAILED its schema (the
    # registry keeps it so the reference resolves), so anything read through a
    # reference goes through these — never `q[0]["stages"]` directly. `stages:
    # null` on the target used to be a TypeError in the referrer's pass.

    def quest_stages(self, qid):
        q = self.quests.get(qid)
        stages = q[0].get("stages") if q else None
        return [s for s in stages if isinstance(s, dict)] if isinstance(stages, list) else []

    def quest_outcomes(self, qid):
        q = self.quests.get(qid)
        outcomes = q[0].get("outcomes") if q else None
        return [o for o in outcomes if isinstance(o, dict)] if isinstance(outcomes, list) else []

    def quest_stage_ids(self, qid):
        # String ids only: a list-valued id on a schema-failed quest is not
        # hashable, and the schema has already named it.
        return {s.get("id") for s in self.quest_stages(qid) if isinstance(s.get("id"), str)}

    def quest_outcome_ids(self, qid):
        return {o.get("id") for o in self.quest_outcomes(qid) if isinstance(o.get("id"), str)}

    def location_spawn_ids(self, lid):
        loc = self.locations.get(lid)
        spawns = loc[0].get("spawns") if loc else None
        if not isinstance(spawns, list):
            return set()
        return {s.get("id") for s in spawns if isinstance(s, dict) and isinstance(s.get("id"), str)}

    # -- condition / effect walkers -----------------------------------------

    def walk_condition(self, c, w):
        if not isinstance(c, dict):
            return
        t = c.get("type")
        if t == "skill":
            self.ref_skill(c["skill"], w)
        elif t == "reputation":
            self.ref_faction(c["faction"], w)
            self.reps_read.add(c["faction"])
        elif t == "flag":
            self.ref_var(c["flag"], "flag", w)
            self.flags_read.add(c["flag"])
        elif t == "counter":
            self.ref_var(c["counter"], "counter", w)
        elif t == "item":
            self.ref_item(c["item"], w)
        elif t == "relationship":
            self.ref_char(c["character"], w)
            self.rels_read.add(c["character"])
        elif t == "quest":
            # Same REF pair as the advance_quest effect.
            if c["quest"] not in self.quests:
                self.err("REF", f"{w}: unknown quest '{c['quest']}'")
            elif c["stage"] not in self.quest_stage_ids(c["quest"]):
                self.err("REF", f"{w}: quest condition stage '{c['stage']}' not in '{c['quest']}'")
        elif t == "questOutcome":
            if c["quest"] not in self.quests:
                self.err("REF", f"{w}: unknown quest '{c['quest']}'")
            elif c["outcome"] not in self.quest_outcome_ids(c["quest"]):
                self.err("REF", f"{w}: questOutcome '{c['outcome']}' not in '{c['quest']}'")
        elif t in ("all", "any"):
            for s in c["of"]:
                self.walk_condition(s, w)
        elif t == "not":
            self.walk_condition(c["of"], w)


    def walk_effects(self, effects, w, site=None, kind="other"):
        """`kind` is "quest" from the quest walk and "other" everywhere else, so
        TIME-2 can tell a flag set only by quests (ws 18)."""
        flags_set_to_true = set()
        for e in effects:
            self.walk_effect(e, w, site=site, kind=kind)
            if isinstance(e, dict) and e.get("type") == "set_flag" and e.get("value", True):
                flags_set_to_true.add(e["flag"])
        
        for group in self.exclusive_groups:
            overlap = flags_set_to_true.intersection(group)
            if len(overlap) > 1:
                self.err("FLAG", f"{w}: sets mutually-exclusive flags simultaneously: {', '.join(sorted(overlap))}")

    def walk_effect(self, e, w, site=None, kind="other"):

        """`site` is a STRUCTURAL marker for where the effect was authored,
        passed by the caller — "quest_outcome" only from the quest-outcome walk.
        The XP convention advisory keys on it, never on the `where` message
        text: a dialogue node id containing the word "outcome" used to silence
        the advisory here while validator.ts still reported it."""
        if not isinstance(e, dict):
            return
        t = e.get("type")
        if t == "set_flag":
            self.ref_var(e["flag"], "flag", w)
            self.flags_written.add(e["flag"])
            if kind != "quest" and e.get("value") is True and isinstance(e.get("flag"), str):
                self.flags_set_true_nonquest.add(e["flag"])
        elif t == "adjust_reputation":
            self.ref_faction(e["faction"], w)
            self.reps_adjusted.add(e["faction"])
        elif t == "adjust_relationship":
            self.ref_char(e["character"], w)
            self.rels_adjusted.add(e["character"])
        elif t == "adjust_counter":
            self.ref_var(e["counter"], "counter", w)
            if isinstance(e.get("counter"), str):
                self.counters_adjusted.add(e["counter"])
        elif t in ("give_item", "take_item"):
            self.ref_item(e["item"], w)
        elif t == "advance_quest":
            if e["quest"] not in self.quests:
                self.err("REF", f"{w}: unknown quest '{e['quest']}'")
            elif e["toStage"] not in self.quest_stage_ids(e["quest"]):
                self.err("REF", f"{w}: advance_quest toStage '{e['toStage']}' not in '{e['quest']}'")
        elif t == "grant_xp":
            if e.get("amount", 0) <= 0:
                self.warn("XP", f"{w}: grant_xp amount {e.get('amount')} should be positive")
            self.xp_grants.append((e.get("amount", 0), w, site == "quest_outcome"))
        elif t == "set_active_dialogue":
            # Feed model: sets the `active_dialogue__{character}` flag, read by
            # a forced (tier-1) offer. Register it as written so hygiene balances.
            self.flags_written.add(f"active_dialogue__{e['character']}")
            if e["character"] not in self.characters:
                self.err("REF", f"{w}: set_active_dialogue unknown character '{e['character']}'")
            if e["dialogue"] not in self.dialogues:
                self.err("REF", f"{w}: set_active_dialogue unknown dialogue '{e['dialogue']}'")
            else:
                # Speaker mismatch (LOGIC) — mirrors local.ts: pushing a
                # dialogue presented by someone else onto a character is almost
                # always a copy-paste id slip. The presenter is the offer's
                # character (offer.character ?? speakerId) when there is an
                # offer — a dialogue spoken by Y but offered FOR X is the
                # contract-blessed cross-character forced pattern.
                tgt = self.dialogues[e["dialogue"]][0]
                offer = tgt.get("offer")
                presenter = (
                    (offer.get("character") or tgt.get("speakerId")) if isinstance(offer, dict) else tgt.get("speakerId")
                )
                if presenter and presenter != e["character"]:
                    self.warn(
                        "LOGIC",
                        f"{w}: set_active_dialogue pushes dialogue '{e['dialogue']}' "
                        f"(presented by '{presenter}') onto character '{e['character']}' — speaker mismatch",
                    )
                # The effect only sets a flag; routing happens because the
                # target carries an offer FOR this character gated on that flag.
                # Without one the flag forces nothing (mirrors local.ts).
                flag = f"active_dialogue__{e['character']}"
                forced = (
                    isinstance(offer, dict)
                    and presenter == e["character"]
                    and condition_reads_flag(offer.get("when"), flag)
                )
                if not forced:
                    self.warn(
                        "OFFER",
                        f"{w}: set_active_dialogue names '{e['dialogue']}' for '{e['character']}', but "
                        f"'{e['dialogue']}' carries no offer for '{e['character']}' gated on flag '{flag}' — the flag "
                        f"routes nothing (give it an offer for '{e['character']}' whose condition reads that flag, "
                        f"at a priority above the character's other offers)",
                    )
        elif t == "set_text":
            self.ref_var(e["variable"], "text", w)
            self.texts_written.add(e["variable"])
        elif t == "engine":
            # Reads nothing, writes nothing — no hygiene set. The name pattern
            # is a rule (not a schema constraint) so a typo reports precisely
            # instead of failing the whole entity; the declared vocabulary is
            # rules.engine.commands. Mirrors the ENGINE branch in local.ts.
            cmd = e.get("command", "")
            args = e.get("args") or []
            if not isinstance(cmd, str) or not ENGINE_COMMAND.fullmatch(cmd):
                self.err("ENGINE", f"{w}: engine command '{cmd}' is not lowercase snake_case")
            elif self.engine_commands is not None:
                decl = self.engine_commands.get(cmd)
                if decl is None:
                    declared = ", ".join(sorted(self.engine_commands)) or "none declared"
                    self.warn("ENGINE", f"{w}: engine command '{cmd}' is not declared in rules.engine.commands ({declared}) — the engine will ignore it")
                elif isinstance(decl, dict) and isinstance(decl.get("args"), int) and not isinstance(decl.get("args"), bool) and len(args) != decl["args"]:
                    self.warn("ENGINE", f"{w}: engine command '{cmd}' takes {decl['args']} argument(s), got {len(args)}")
        elif t == "play_cutscene":
            if e["cutscene"] not in self.cutscenes:
                self.err("REF", f"{w}: play_cutscene unknown cutscene '{e['cutscene']}'")
            self.triggered_cutscenes.add(e["cutscene"])

    def flags_in_condition(self, c, acc, visited=None):
        # Resolves THROUGH questOutcome into that outcome's reachedWhen —
        # otherwise an ending gated on an outcome looks flag-free and every
        # reachability check downstream silently passes. Mirrors validator.ts.
        if visited is None:
            visited = set()
        if not isinstance(c, dict):
            return acc
        t = c.get("type")
        if t == "flag":
            if isinstance(c.get("flag"), str):
                acc.add(c["flag"])
        elif t in ("all", "any"):
            for s in _members(c):
                self.flags_in_condition(s, acc, visited)
        elif t == "not":
            self.flags_in_condition(c.get("of"), acc, visited)
        elif t == "questOutcome":
            key = f"{c.get('quest')}/{c.get('outcome')}"
            if key not in visited:
                visited.add(key)
                oc = next((o for o in self.quest_outcomes(c.get("quest")) if o.get("id") == c.get("outcome")), None)
                if oc and oc.get("reachedWhen"):
                    self.flags_in_condition(oc["reachedWhen"], acc, visited)
        return acc

    def positive_flag_needs(self, c, acc, negated=False, visited=None):
        """Flags this condition needs to be TRUE — i.e. flags some effect must
        set — accounting for `value: false` and `not` nesting.

        Used for the quest dependency graph only. Plain flags_in_condition
        treats `availableWhen: not(flag other_done)` as a dependency on the
        quest that sets other_done, so two mutually-exclusive quests (each
        gated on the other NOT being done) read as a circular dependency when
        they are actually just a fork.
        """
        if visited is None:
            visited = set()
        if not isinstance(c, dict):
            return acc
        t = c.get("type")
        if t == "flag":
            needed_value = bool(c.get("value", True)) != negated
            if needed_value and isinstance(c.get("flag"), str):
                acc.add(c["flag"])
        elif t in ("all", "any"):
            for s in _members(c):
                self.positive_flag_needs(s, acc, negated, visited)
        elif t == "not":
            self.positive_flag_needs(c.get("of"), acc, not negated, visited)
        elif t == "questOutcome" and not negated:
            key = f"{c.get('quest')}/{c.get('outcome')}"
            if key not in visited:
                visited.add(key)
                oc = next((o for o in self.quest_outcomes(c.get("quest")) if o.get("id") == c.get("outcome")), None)
                if oc and oc.get("reachedWhen"):
                    self.positive_flag_needs(oc["reachedWhen"], acc, negated, visited)
        return acc

    # -- passes --------------------------------------------------------------

    def resolve_rules(self):
        # --- Rules (RULES pass) — mirrors the parseDice call in validator.ts.
        # The project's default dice drive every active check, so malformed
        # notation here silently mis-resolves the whole game. Malformed is an
        # error; fall back to the engine default so the rest of the pass runs.
        
        # rules.json is read HERE whether or not it passed its schema — the
        # RULES check on a bad dice string must still fire (conformance case
        # project-rules-bad-dice) — so every read below checks the shape it
        # needs instead of trusting the one the schema promised. `"flag": 7`
        # used to be an AttributeError before any pass ran.
        if self.rules is not None and isinstance(self.rules, dict):
            groups = _section(self.rules, "flag").get("exclusiveGroups")
            if isinstance(groups, list):
                self.exclusive_groups = [
                    g for g in groups
                    if isinstance(g, list) and all(isinstance(f, str) for f in g)
                ]
            # rules.engine.commands — the ENGINE rule's vocabulary; None ⇒ any
            # command is accepted (mirrors sig.engineCommands in signature.ts).
            engine_commands = _section(self.rules, "engine").get("commands")
            if isinstance(engine_commands, dict):
                self.engine_commands = engine_commands
            notation = _section(self.rules, "check").get("dice")

            if isinstance(notation, str):
                try:
                    self.default_dice = parse_dice(notation)
                except ValueError as e:
                    self.err("RULES", f"rules.check.dice: {e}")

    def check_time_declaration(self):
        """rules.time (ws 18): the clock counters and each act's startsWhen.

        A READ by the editor, never a reachability gate — the runtime does not
        evaluate it. walk_condition REF-checks every leaf and records the flag /
        reputation / relationship reads, so a flag read only by an act boundary
        is not "set but never read"; the TypeScript twin (checkTimeDeclaration
        in validation/global.ts) returns the same reads to its hygiene rule.
        A later act with no startsWhen never starts, so no quest could ever be
        placed in it: RULES. Every read below checks its own shape — rules.json
        is read whether or not it passed its schema.
        """
        if not isinstance(self.rules, dict):
            return
        time = self.rules.get("time")
        if not isinstance(time, dict):
            return
        clock = time.get("clock")
        if isinstance(clock, list):
            for i, ck in enumerate(clock):
                if isinstance(ck, dict) and isinstance(ck.get("counter"), str):
                    self.ref_var(ck["counter"], "counter", f"rules.time.clock[{i}]")
        acts = time.get("acts")
        if isinstance(acts, list):
            for i, act in enumerate(acts):
                if not isinstance(act, dict):
                    continue
                aid = act["id"] if isinstance(act.get("id"), str) else f"#{i}"
                w = f"rules.time.acts '{aid}'"
                if i > 0 and "startsWhen" not in act:
                    self.err("RULES", f"{w}: a later act needs a startsWhen — without one it never starts, and no quest can be placed in it")
                if "startsWhen" in act:
                    try:
                        self.walk_condition(act["startsWhen"], f"{w} startsWhen")
                    except (KeyError, TypeError):
                        # A leaf the schema has already rejected (a `flag`
                        # condition with no `flag`): SCHEMA named it; the walk
                        # has nothing more to say and must not take the run down.
                        pass

    def check_systems_declaration(self):
        """rules.systems: verify custom type references and state-track level names."""
        if not isinstance(self.rules, dict):
            return
        systems = self.rules.get("systems")
        if not isinstance(systems, dict):
            return
        declared_types = self.entity_types if isinstance(self.entity_types, dict) else {}
        for sys_id in sorted(systems.keys()):
            raw_def = systems.get(sys_id)
            if not isinstance(raw_def, dict):
                continue
            where = f"rules.systems '{sys_id}'"
            profile_type = raw_def.get("profileType")
            if isinstance(profile_type, str) and profile_type not in declared_types:
                self.err("RULES", f"{where}: unknown profileType '{profile_type}' (declare in types.json)")
            capability_type = raw_def.get("capabilityType")
            if isinstance(capability_type, str) and capability_type not in declared_types:
                self.err("RULES", f"{where}: unknown capabilityType '{capability_type}' (declare in types.json)")
            track = raw_def.get("stateTrack")
            if isinstance(track, dict):
                raw_levels = track.get("levels")
                levels = {lvl for lvl in raw_levels if isinstance(lvl, str)} if isinstance(raw_levels, list) else set()
                default_level = track.get("defaultLevel")
                if isinstance(default_level, str) and default_level not in levels:
                    self.err("RULES", f"{where}: stateTrack.defaultLevel '{default_level}' is not in stateTrack.levels")
                level_rules = track.get("levelRules")
                if isinstance(level_rules, list):
                    for lr in level_rules:
                        if isinstance(lr, dict):
                            lvl = lr.get("level")
                            if isinstance(lvl, str) and lvl not in levels:
                                self.err("RULES", f"{where}: stateTrack.levelRules level '{lvl}' is not in stateTrack.levels")
                act = raw_def.get("activation")
                if isinstance(act, dict) and levels:
                    raw_strained = act.get("strainedStateLevels")
                    if isinstance(raw_strained, list):
                        for lvl in raw_strained:
                            if isinstance(lvl, str) and lvl not in levels:
                                self.err("RULES", f"{where}: activation.strainedStateLevels '{lvl}' is not in stateTrack.levels")

    def check_variables(self):
        # Variable `default` must match `kind` (boolean⇔flag, number⇔counter,
        # string⇔text). The JSON schema documents this but cannot express it.
        p = self._registry_paths.get("variable")
        where = self.rel(p) if p else "variables.json"
        expected = {"flag": "a boolean", "counter": "a number", "text": "a string"}
        for vid, v in self.variables.items():
            if not self.valid("variable", vid):
                continue
            kind = v.get("kind")
            default = v.get("default")
            if default is None or kind not in expected:
                continue
            if kind == "flag":
                ok = isinstance(default, bool)
            elif kind == "counter":
                ok = isinstance(default, (int, float)) and not isinstance(default, bool)
            else:  # text
                ok = isinstance(default, str)
            if not ok:
                self.err(
                    "SCHEMA",
                    f"{where}: variable '{vid}': default does not match kind "
                    f"'{kind}' (expected {expected[kind]}, got {json.dumps(default)})",
                )

    def check_characters_portraits_factions(self):
        for cid, (o, _p) in self.characters.items():
            if not self.valid("character", cid):
                continue
            if "factionId" in o:
                self.ref_faction(o["factionId"], f"character '{cid}'")
            if "portrait" in o:
                if o["portrait"] not in self.portraits:
                    self.err("PORT", f"character '{cid}': portrait '{o['portrait']}' not found in registry")
                self.used_portraits.add(o["portrait"])
        for pid, o in self.portraits.items():
            if not self.valid("portrait", pid):
                continue
            if o.get("character") and o["character"] not in self.characters:
                self.err("PORT", f"portrait '{pid}': character '{o['character']}' not found")
        for fid, (o, _p) in self.factions.items():
            if not self.valid("faction", fid):
                continue
            for x in o.get("opposes", []) + o.get("alliedWith", []):
                if x not in self.factions:
                    self.err("REF", f"faction '{fid}': unknown related faction '{x}'")
            if fid in o.get("opposes", []):
                self.warn("LOGIC", f"faction '{fid}' opposes itself")

    def check_dialogues(self):
        for did, (dlg, _p) in self.dialogues.items():
            if not self.valid("dialogue", did):
                continue
            node_ids = {n["id"] for n in dlg["nodes"]}
            w0 = f"dialogue '{did}'"
            if dlg["entry"] not in node_ids:
                self.err("REF", f"{w0}: entry '{dlg['entry']}' is not a node")
            if dlg.get("speakerId"):
                self.ref_char(dlg["speakerId"], w0)
                self.chars_with_dialogue.add(dlg["speakerId"])
                self.dialogues_by_speaker.setdefault(dlg["speakerId"], []).append(did)
            # Walk dialogue-level availableWhen so ref checks and flag hygiene
            # apply — a flag read only by a dialogue gate is a real read.
            if dlg.get("availableWhen"):
                self.walk_condition(dlg["availableWhen"], f"{w0} availableWhen")
            # Offer (ws 17): offer.character is a REF; offer.when is a condition
            # site — REF-check it and register its reads for FLAG/REP/REL hygiene.
            offer = dlg.get("offer")
            if isinstance(offer, dict):
                if offer.get("character"):
                    self.ref_char(offer["character"], f"{w0} offer.character")
                if offer.get("when"):
                    self.walk_condition(offer["when"], f"{w0} offer.when")
            seen = set()
            for n in dlg["nodes"]:
                if n["id"] in seen:
                    self.err("DUP", f"{w0}: duplicate node id '{n['id']}'")
                seen.add(n["id"])
            edges = {}  # node id -> targets it can reach in one hop
            for n in dlg["nodes"]:
                w = f"{w0} node '{n['id']}'"
                # 'end' is the dialogue-script text-mode sentinel ("-> end"
                # terminates a branch); a real node with that id collides with
                # it and round-trips wrong.
                if n["id"] == "end":
                    self.err("FLOW", f"{w}: node id 'end' is reserved (it is the dialogue-script text-mode end sentinel)")
                # A node showIf is a condition like any other: REF-check it, and register
                # it as a reader so FLAG/REP/REL hygiene does not call a gate flag dead.
                if "showIf" in n:
                    self.walk_condition(n["showIf"], w)
                self.walk_effects(n.get("onEnter", []), w)
                if n.get("speakerId"):
                    self.ref_node_speaker(n["speakerId"], w)
                    if n["speakerId"] in self.characters:
                        self.chars_with_dialogue.add(n["speakerId"])
                # Voiceable set: every node with non-empty text, matching the
                # canonical exporter extractLocStrings() in
                # editor/core/src/localization.ts (which marks all node text
                # voiceable and excludes only choice text). check_bindings uses
                # this to decide which VO keys a binding may reference, so it MUST
                # track that exporter or it rejects legitimately-authored bindings.
                # The former `speakerId != "none"` guard only ever excluded a node
                # whose speaker was the literal "none" — already a REF error (there
                # is no "none" sentinel), so it changed nothing on a valid project
                # while emitting a spurious second "dangling" warning on an invalid
                # one; a genuine narration line has an ABSENT speaker and was always
                # included.
                if n.get("text"):
                    self.used_vo_keys.add(f"dialogue/{dlg['id']}/nodes/{n['id']}/text")
                if n.get("portrait"):
                    entry = self.portraits.get(n["portrait"])
                    if not entry:
                        self.err("PORT", f"{w}: portrait '{n['portrait']}' not found in registry")
                    elif entry.get("character"):
                        # Compare against the RESOLVED speaker (character only),
                        # not a raw id — a node whose effective speaker is a
                        # skill (or narration) legitimately carries a portrait
                        # override with no character involved, and a raw string
                        # compare would always mismatch those. Mirrors
                        # validator.ts's resolveSpeaker use.
                        speaker = n.get("speakerId") or dlg.get("speakerId")
                        if speaker in self.characters and entry["character"] != speaker:
                            self.warn(
                                "PORT",
                                f"{w}: portrait '{n['portrait']}' belongs to character "
                                f"'{entry['character']}', but speaker is '{speaker}' — expression mismatch",
                            )
                    self.used_portraits.add(n["portrait"])
                ch_list = n.get("choices", [])
                nxt = n.get("next")
                if nxt:
                    if ch_list:
                        self.err("FLOW", f"{w}: has both 'next' and 'choices' — a node auto-advances or offers choices, not both")
                    if n.get("isEnd"):
                        self.err("FLOW", f"{w}: has both 'next' and 'isEnd' — a node can't both end the dialogue and auto-advance")
                    edges.setdefault(n["id"], []).append(nxt)
                    if nxt not in node_ids:
                        self.err("REF", f"{w}: next '{nxt}' is not a node")
                # `text` is optional ONLY on a node that offers choices. Absent,
                # not blank: "" with a `next` is a legal silent effects beat.
                if "text" not in n and not ch_list:
                    self.err("FLOW", f"{w}: no text and no choices — a text-less node must offer choices")
                if not ch_list and not n.get("isEnd") and not nxt:
                    self.err("FLOW", f"{w}: no choices, not isEnd, no next (player stuck)")
                # Mirrors validator.ts: a node whose every choice is gated can
                # present an empty choice list at runtime. An UNGATED fallback
                # has no showIf, so `all` is false and the node is proven safe.
                if ch_list and not n.get("isEnd") and all("showIf" in c for c in ch_list):
                    self.warn("FLOW", f"{w}: all choices have showIf — player may be stuck if all conditions fail")
                fallbacks = [c for c in ch_list if c.get("fallback")]
                if len(fallbacks) > 1:
                    self.warn("FLOW", f"{w}: {len(fallbacks)} fallback choices — they all show together when nothing else does; one is enough")
                if fallbacks and not any("showIf" in c for c in ch_list if not c.get("fallback")):
                    self.warn("FLOW", f"{w}: fallback choice '{fallbacks[0]['id']}' has no gated sibling — it is always offered, so the flag does nothing")
                # Passive-only choice set (D13; mirrors validation/local.ts).
                # The runtime counts a passive-check choice as visible whenever
                # its showIf passes (the reveal is the game's display rule), so
                # a game that hides unrevealed ones can show nothing clickable
                # while the fallback stays suppressed. Conservative by design:
                # no passive check is provably revealed in every state.
                primary = [c for c in ch_list if not c.get("fallback")]
                if (
                    not n.get("isEnd") and not nxt and primary
                    and all(isinstance(c.get("check"), dict) and c["check"].get("mode") == "passive" for c in primary)
                ):
                    ids = ", ".join(f"'{c['id']}'" for c in primary)
                    if fallbacks:
                        consequence = f", and fallback '{fallbacks[0]['id']}' is suppressed (chooseChoice refuses it)"
                    else:
                        consequence = ", and there is no fallback"
                    self.warn(
                        "FLOW",
                        f"{w}: every non-fallback choice is a passive check ({ids}) — the runtime counts them as "
                        "visible even when unrevealed, so a game that hides unrevealed passive choices can show "
                        f"nothing clickable here{consequence}; give the node a choice without a passive check",
                    )
                cids = set()
                for ch in ch_list:
                    cw = f"{w} choice '{ch['id']}'"
                    if ch["id"] in cids:
                        self.err("DUP", f"{cw}: duplicate choice id")
                    cids.add(ch["id"])
                    if "showIf" not in ch and ("whenLocked" in ch or "lockedText" in ch):
                        self.warn("FLOW", f"{cw}: whenLocked/lockedText on a choice with no showIf — it can never be locked")
                    if "showIf" in ch:
                        self.walk_condition(ch["showIf"], cw)
                    self.walk_effects(ch.get("effects", []), cw)
                    if "check" in ch:
                        k = ch["check"]
                        self.ref_skill(k["skill"], cw)
                        # A check modifier's `when` is a condition site (both
                        # modes). Walk it for REF + hygiene reads.
                        modifiers = k.get("modifiers")
                        if modifiers == []:
                            self.warn("CHECK", f"{cw}: empty modifiers list — remove the field")
                        for i, m in enumerate(modifiers or []):
                            self.walk_condition(m["when"], f"{cw} modifier {i}")
                            if m["bonus"] == 0:
                                self.warn("CHECK", f"{cw}: modifier {i} has bonus 0 — it changes nothing; give it a value or remove it")
                        # Positive bonuses can lift an otherwise-impossible
                        # difficulty (used in the max-roll warning below).
                        max_bonus = sum(max(0, m["bonus"]) for m in (modifiers or []))
                        if k["mode"] == "active":
                            for key in ("onSuccess", "onFailure"):
                                if key not in k:
                                    self.err("GATE", f"{cw}: active check missing '{key}'")
                                else:
                                    edges.setdefault(n["id"], []).append(k[key])
                                    if k[key] not in node_ids:
                                        self.err("REF", f"{cw}: check {key} '{k[key]}' is not a node")
                            if "goto" in ch:
                                self.warn("GATE", f"{cw}: has both active check and goto; goto ignored")
                            # Dice-aware reachability (mirrors validator.ts):
                            # parse the effective dice, then warn if the
                            # difficulty can't be met even on the maximum roll
                            # (skill 0).
                            check_dice = self.default_dice
                            if isinstance(k.get("dice"), str):
                                try:
                                    check_dice = parse_dice(k["dice"])
                                except ValueError as e:
                                    self.err("RULES", f"{cw}: {e}")
                            n_dice, m_sides = check_dice
                            max_roll = n_dice * m_sides
                            if k["difficulty"] > max_roll + max_bonus:
                                with_mods = f" even with +{max_bonus} from modifiers" if max_bonus > 0 else ""
                                self.warn(
                                    "GATE",
                                    f"{cw}: difficulty {k['difficulty']} exceeds max roll "
                                    f"({max_roll} on {n_dice}d{m_sides}){with_mods}; needs skill ≥ "
                                    f"{k['difficulty'] - max_roll - max_bonus} to ever pass",
                                )
                        else:
                            if "onSuccess" in k or "onFailure" in k:
                                self.warn("GATE", f"{cw}: passive check shouldn't define onSuccess/onFailure")
                            if "goto" not in ch and not n.get("isEnd"):
                                self.err("GATE", f"{cw}: passive-check choice needs a goto")
                            if "goto" in ch:
                                edges.setdefault(n["id"], []).append(ch["goto"])
                                if ch["goto"] not in node_ids:
                                    self.err("REF", f"{cw}: goto '{ch['goto']}' is not a node")
                    elif "goto" in ch:
                        edges.setdefault(n["id"], []).append(ch["goto"])
                        if ch["goto"] not in node_ids:
                            self.err("REF", f"{cw}: goto '{ch['goto']}' is not a node")
                    else:
                        if not n.get("isEnd"):
                            self.err("FLOW", f"{cw}: no goto, no check, not isEnd — dead end")
            # Walk from the entry. Counting in-edges instead would call a
            # disconnected island reachable — its nodes point at each other, so
            # every one of them has an inbound edge and none is reachable from
            # the entry. Mirrors the BFS in validator.ts.
            reachable = set()
            frontier = [dlg["entry"]]
            while frontier:
                current = frontier.pop()
                if current in reachable:
                    continue
                reachable.add(current)
                frontier.extend(edges.get(current, []))
            for n in dlg["nodes"]:
                if n["id"] not in reachable:
                    self.warn("REACH", f"{w0}: node '{n['id']}' is unreachable")

            # 'next' cycle check (D7) — mirrors validator.ts's chain-walk. Each
            # node has at most one 'next' (mutual exclusion enforced above), so
            # this is a pointer-chase per unvisited node, not a general graph
            # DFS: walk the chain marking nodes in-progress; landing back on an
            # in-progress node closes a cycle. goto cycles remain legal (hub
            # dialogues loop on purpose).
            by_id = {n["id"]: n for n in dlg["nodes"]}
            chain_state = {}
            for start in dlg["nodes"]:
                if start["id"] in chain_state:
                    continue
                chain = []
                cur = start["id"]
                while cur is not None and cur not in chain_state:
                    chain_state[cur] = "in-progress"
                    chain.append(cur)
                    cur = by_id.get(cur, {}).get("next")
                if cur is not None and chain_state.get(cur) == "in-progress":
                    self.err("FLOW", f"{w0}: 'next' cycle involving node '{cur}'")
                for nid in chain:
                    chain_state[nid] = "done"

    def check_node_conditions(self):
        """COND — DialogueNode.showIf.

        A conditional node is for interstitial narration: a line that may or may
        not appear between two other beats. The constraints below are what make
        skipping unambiguous at runtime, so the runtime is entitled to assume
        them and throws if they do not hold — which is only safe because they
        are all statically checkable here.
        """
        for did, (d, _p) in sorted(self.dialogues.items()):
            if not self.valid("dialogue", did):
                continue
            nodes = {n["id"]: n for n in d.get("nodes", [])}
            gated = {nid for nid, n in nodes.items() if n.get("showIf")}
            # Only an INTERSTITIAL node (no choices, not isEnd) is skipped when
            # its gate fails, so only it needs somewhere to go, only its onEnter
            # is at risk, and only it can sit in an inescapable ring. On a node
            # with choices or isEnd the gate hides the LINE and nothing else.
            conditional = {nid for nid in gated if _skippable_node(nodes[nid])}
            for nid in sorted(gated):
                n = nodes[nid]
                w = f"dialogue '{did}' node '{nid}'"
                skippable = _skippable_node(n)
                if skippable and not n.get("next"):
                    self.err("COND", f"{w}: has showIf but no 'next' — there is nowhere to go "
                                     f"when the condition fails")
                if skippable and n.get("onEnter"):
                    self.warn("COND", f"{w}: conditional node carries onEnter effects — they do "
                                      f"NOT fire when it is skipped (advisory)")
                # Same character class as the TypeScript side on purpose: JS
                # .trim() and Python .strip() do NOT agree (BOM, NEL, the C1
                # separators each fall one way only), and a silent split here is
                # exactly the drift the two-validator rule exists to prevent.
                if not _WS_STRIP(str(n.get("text", ""))):
                    if skippable:
                        self.err("COND", f"{w}: showIf on a node with empty text — that is a "
                                         f"conditional effects block, not conditional narration; "
                                         f"gate the effects' consumers, or give the node a line")
                    else:
                        self.err("COND", f"{w}: showIf on a node with empty text — there is no "
                                         f"line to hide; gate the choices instead, or give the "
                                         f"node a line")

            # A cycle made only of conditional nodes can never be escaped: every
            # node in it can fail its gate, and `next` leads back into the ring.
            # Each conditional node has at most one outgoing `next`, so this is a
            # functional graph and one colored walk finds every ring in O(nodes).
            # Reported once per ring, not once per entry point.
            #
            # This is deliberately the ONLY dialogue-level rule. Two shipped here
            # briefly and were removed as provable dead weight (see the spec's §5
            # note): "a next chain must end unconditionally" is a theorem — its
            # every violation already fires the per-node no-next error, a REF
            # dangling-next error, or this cycle error — and "every node is
            # conditional" cannot occur without a ring, so that warning could
            # never fire without an error beside it.
            color = {}          # nid -> 1 walking, 2 done
            for start_id in sorted(conditional):
                if color.get(start_id):
                    continue
                path = []
                cur = start_id
                while cur in conditional and color.get(cur) is None:
                    color[cur] = 1
                    path.append(cur)
                    nxt = nodes[cur].get("next")
                    cur = nxt if nxt in nodes else None
                if cur in conditional and color.get(cur) == 1:
                    ring = path[path.index(cur):]
                    self.err("COND", f"dialogue '{did}': cycle among conditional nodes "
                                     f"({' -> '.join(ring + [cur])}) — if every gate fails, "
                                     f"resolution cannot escape it")
                for nid in path:
                    color[nid] = 2

    def check_coverage(self):
        # A character "has dialogue" if they speak one or are OFFERED one
        # (ws 17). Checking speakerId alone reports offer-only characters as
        # uncovered.
        offered = set()
        for _did, (dlg, _p) in self.dialogues.items():
            offer = dlg.get("offer")
            if isinstance(offer, dict):
                key = offer.get("character") or dlg.get("speakerId")
                if isinstance(key, str) and key:
                    offered.add(key)
        for cid, (o, _p) in self.characters.items():
            if not self.valid("character", cid):
                continue
            if cid not in self.chars_with_dialogue and cid not in offered:
                self.warn("COVERAGE", f"character '{cid}' has no dialogue")

    def flags_written_by_task(self, q, value=None):
        out = set()
        for st in q.get("stages", []):
            for e in st.get("onComplete", []):
                if e.get("type") == "set_flag" and (value is None or bool(e.get("value")) == value):
                    out.add(e["flag"])
        for oc in q.get("outcomes", []):
            for e in oc.get("effects", []):
                if e.get("type") == "set_flag" and (value is None or bool(e.get("value")) == value):
                    out.add(e["flag"])
        return out

    def check_quests(self):
        valid_quests = {qid: qp for qid, qp in self.quests.items() if self.valid("quest", qid)}

        for qid, (q, _p) in valid_quests.items():
            for st in q["stages"]:
                self.walk_effects(st.get("onComplete", []), f"quest '{qid}' stage '{st['id']}'", kind="quest")
            for oc in q.get("outcomes", []):
                self.walk_effects(oc.get("effects", []), f"quest '{qid}' outcome '{oc['id']}'", site="quest_outcome", kind="quest")

        # Dependency edges are polarity-aware: an edge means "prod sets (to
        # true) a flag that qid needs to BE true". A gate on the ABSENCE of a
        # flag (not / value:false) is mutual exclusion, not a dependency — two
        # quests each gated on the other's completion flag being unset are a
        # fork, not a cycle.
        task_writes_true = {qid: self.flags_written_by_task(q, value=True) for qid, (q, _p) in valid_quests.items()}
        edges = {qid: set() for qid in valid_quests}
        for qid, (q, _p) in valid_quests.items():
            av = q.get("availableWhen")
            need = self.positive_flag_needs(av, set()) if av else set()
            for prod, wr in task_writes_true.items():
                if prod != qid and (need & wr):
                    edges[prod].add(qid)

        for qid, (q, _p) in valid_quests.items():
            ords = [s["order"] for s in q["stages"]]
            if len(set(ords)) != len(ords):
                self.err("QUEST", f"quest '{qid}': duplicate stage order {ords}")
            if ords != sorted(ords):
                self.warn("QUEST", f"quest '{qid}': stages not in ascending order {ords}")

        opened = {c for outs in edges.values() for c in outs}
        for qid, (q, _p) in valid_quests.items():
            trig = q.get("startsAvailable") or ("availableWhen" in q) or (qid in opened)
            out = bool(q.get("outcomes"))
            if not trig and not out:
                self.warn("QUEST", f"quest '{qid}' orphaned: no trigger and no outcome (ok if WIP)")
            elif not trig:
                self.warn("QUEST", f"quest '{qid}' has no trigger (nothing opens it)")
            if not out:
                # Mirrors validator.ts: a quest with no outcomes has undefined
                # success/failure conditions.
                self.warn("QUEST", f"quest '{qid}' has no outcomes — success/failure conditions are undefined")

        color = {qid: 0 for qid in valid_quests}

        def dfs(u, stack):
            color[u] = 1
            stack.append(u)
            for v in edges[u]:
                if color[v] == 1:
                    i = stack.index(v)
                    self.err("QUEST", f"circular dependency: {' -> '.join(stack[i:] + [v])}")
                elif color[v] == 0:
                    dfs(v, stack)
            stack.pop()
            color[u] = 2

        for qid in valid_quests:
            if color[qid] == 0:
                dfs(qid, [])

        # questOutcome reference cycles. The runtime guard returns false where a
        # cycle closes — total but silent — so report it here. Mirrors validator.ts.
        outcome_refs = {}
        for qid, (q, _p) in valid_quests.items():
            for oc in q.get("outcomes", []):
                refs = []

                def collect(c):
                    if not isinstance(c, dict):
                        return
                    ct = c.get("type")
                    if ct == "questOutcome":
                        refs.append(f"{c['quest']}/{c['outcome']}")
                    elif ct in ("all", "any"):
                        for s in c["of"]:
                            collect(s)
                    elif ct == "not":
                        collect(c["of"])

                if oc.get("reachedWhen"):
                    collect(oc["reachedWhen"])
                outcome_refs[f"{qid}/{oc['id']}"] = refs

        oc_color = {k: 0 for k in outcome_refs}

        def oc_dfs(u, stack):
            oc_color[u] = 1
            stack.append(u)
            for v in outcome_refs.get(u, []):
                if v not in outcome_refs:
                    continue  # dangling ref — already a REF error
                if oc_color[v] == 1:
                    i = stack.index(v)
                    self.err(
                        "QUEST",
                        f"questOutcome reference cycle: {' -> '.join(stack[i:] + [v])} — evaluates false where it closes",
                    )
                elif oc_color[v] == 0:
                    oc_dfs(v, stack)
            stack.pop()
            oc_color[u] = 2

        for k in outcome_refs:
            if oc_color[k] == 0:
                oc_dfs(k, [])

        for qid, (q, _p) in valid_quests.items():
            if "availableWhen" in q and "closedWhen" in q:
                a = self.flags_in_condition(q["availableWhen"], set())
                c = self.flags_in_condition(q["closedWhen"], set())
                if a & c:
                    self.warn("QUEST", f"quest '{qid}': flag(s) {a & c} gate both availableWhen and closedWhen")
            if "giverId" in q:
                self.ref_char(q["giverId"], f"quest '{qid}'")

        # count task conditions as reads (flag hygiene accuracy)
        for qid, (q, _p) in valid_quests.items():
            for key in ("availableWhen", "closedWhen"):
                if key in q:
                    self.walk_condition(q[key], f"quest '{qid}' {key}")
            for st in q["stages"]:
                if "completeWhen" in st:
                    self.walk_condition(st["completeWhen"], f"quest '{qid}' stage '{st['id']}'")
                rg = st.get("reveal_gate")
                if isinstance(rg, dict):
                    if "when" in rg:
                        self.walk_condition(rg["when"], f"quest '{qid}' stage '{st['id']}' reveal_gate when")
                    entry_flags = rg.get("entry_flags")
                    if isinstance(entry_flags, list):
                        for fl in entry_flags:
                            if isinstance(fl, str):
                                self.ref_var(fl, "flag", f"quest '{qid}' stage '{st['id']}' reveal_gate entry_flags")
                                self.flags_read.add(fl)
                    exit_flags = rg.get("exit_flags")
                    if isinstance(exit_flags, list):
                        for fl in exit_flags:
                            if isinstance(fl, str):
                                self.ref_var(fl, "flag", f"quest '{qid}' stage '{st['id']}' reveal_gate exit_flags")
                    for list_key in ("must_show", "must_withhold"):
                        entries = rg.get(list_key)
                        if not isinstance(entries, list):
                            continue
                        for i, entry in enumerate(entries):
                            if not isinstance(entry, dict):
                                continue
                            if "when" in entry:
                                self.walk_condition(entry["when"], f"quest '{qid}' stage '{st['id']}' reveal_gate {list_key}[{i}]")
                            uf = entry.get("until_flag")
                            if isinstance(uf, str):
                                self.ref_var(uf, "flag", f"quest '{qid}' stage '{st['id']}' reveal_gate {list_key}[{i}]")
                                self.flags_read.add(uf)
            for oc in q.get("outcomes", []):
                if "reachedWhen" in oc:
                    self.walk_condition(oc["reachedWhen"], f"quest '{qid}' outcome '{oc['id']}'")

        # Quest journal objectives (OBJ) — display-only routes shown for the
        # CURRENT stage. Every check here is about what the journal will SHOW;
        # completion is always completeWhen's job. Mirrors the OBJ pass in
        # editor/core/src/validator.ts. The controlled vocabulary for quest tags
        # is per-project, not a Parlance concept — projects declare it in
        # rules.json. Absent ⇒ any tag is accepted.
        quest_tag_vocabulary = None
        if isinstance(self.rules, dict):
            tv = _section(self.rules, "quest").get("tagVocabulary")
            if isinstance(tv, list):
                quest_tag_vocabulary = [t for t in tv if isinstance(t, str)]

        for qid, (q, _p) in valid_quests.items():
            for st in q["stages"]:
                objectives = st.get("objectives", [])
                seen_obj = set()
                for ob in objectives:
                    ow = f"quest '{qid}' stage '{st['id']}' objective '{ob['id']}'"
                    if ob["id"] in seen_obj:
                        self.err("OBJ", f"{ow}: duplicate objective id within the stage")
                    seen_obj.add(ob["id"])
                    # REF pass + registers the read for the FLAG orphan pass.
                    if "showIf" in ob:
                        self.walk_condition(ob["showIf"], f"{ow} showIf")
                if "completeWhen" in st and not objectives:
                    self.warn("OBJ", f"quest '{qid}' stage '{st['id']}': has completeWhen but no objectives — the journal will show an empty current stage")
                if objectives and all("showIf" in ob for ob in objectives):
                    self.warn("OBJ", f"quest '{qid}' stage '{st['id']}': every objective is gated by showIf — the stage can present an empty list at runtime")
            if quest_tag_vocabulary is not None:
                for tag in q.get("tags", []):
                    if tag not in quest_tag_vocabulary:
                        self.warn("OBJ", f"quest '{qid}': tag '{tag}' is not in the project's quest tag vocabulary (rules.quest.tagVocabulary: {', '.join(quest_tag_vocabulary)})")

    def check_cutscenes(self):
        # Cutscene manifests: opaque engine asset key + on-complete effects.
        # `asset` is deliberately NOT resolved (an engine-side concern);
        # emptiness is enforced by the JSON schema. effectsOnComplete may itself
        # contain play_cutscene (a chain), so walk all before the unused check.
        #
        # This pass runs BEFORE the ENDING/CODEX reachability passes: a flag set
        # only by a cutscene's effectsOnComplete is a real write, and walking it
        # late made every ending gated on one look unreachable.
        for csid, (cs, _p) in self.cutscenes.items():
            if not self.valid("cutscene", csid):
                continue
            w = f"cutscene '{csid}'"
            ed = cs.get("entersDialogue")
            if ed is not None and ed not in self.dialogues:
                self.err("CUT", f"{w}: entersDialogue '{ed}' not found")
            # arrivesAt names where the player is put down afterwards; a
            # dangling location or spawn there strands the player
            # mid-transition, so it's an error rather than a warning.
            aa = cs.get("arrivesAt")
            if aa:
                if aa["location"] not in self.locations:
                    self.err("CUT", f"{w}: arrivesAt unknown location '{aa['location']}'")
                elif aa["spawn"] not in self.location_spawn_ids(aa["location"]):
                    self.err("CUT", f"{w}: arrivesAt spawn '{aa['spawn']}' not found in location '{aa['location']}'")
            self.walk_effects(cs.get("effectsOnComplete", []), f"{w} effectsOnComplete")
        for csid in self.cutscenes:
            if csid not in self.triggered_cutscenes:
                self.warn("CUT", f"cutscene '{csid}' is never referenced by any play_cutscene effect")

        # Two play_cutscene effects reachable from the same dialogue node —
        # pendingCutscene is last-write-wins, so the ordering is ambiguous.
        for did, (dlg, _p) in self.dialogues.items():
            if not self.valid("dialogue", did):
                continue
            for n in dlg["nodes"]:
                fires = [e["cutscene"] for e in n.get("onEnter", []) if e.get("type") == "play_cutscene"]
                for ch in n.get("choices", []):
                    fires += [e["cutscene"] for e in ch.get("effects", []) if e.get("type") == "play_cutscene"]
                if len(fires) > 1:
                    self.warn("CUT", f"dialogue '{did}' node '{n['id']}' fires {len(fires)} play_cutscene effects ({', '.join(fires)}) — pendingCutscene is last-write-wins, ordering is ambiguous")

    def check_codex_endings(self):
        # Codex entries mirror the ending reachability check, but only where
        # there IS a condition: an entry with no unlockedBy is always available,
        # which is not a bug.
        for cid, (o, _p) in self.codex.items():
            if not self.valid("codex", cid):
                continue
            if "unlockedBy" not in o:
                continue
            self.walk_condition(o["unlockedBy"], f"codex '{cid}'")
            for fl in self.flags_in_condition(o["unlockedBy"], set()):
                if fl not in self.flags_written:
                    self.warn("CODEX", f"codex '{cid}' needs flag '{fl}' never set — may be unreachable")

        for eid, (o, _p) in self.endings.items():
            if not self.valid("ending", eid):
                continue
            self.walk_condition(o["unlockedBy"], f"ending '{eid}'")
            for fl in self.flags_in_condition(o["unlockedBy"], set()):
                if fl not in self.flags_written:
                    self.warn("ENDING", f"ending '{eid}' needs flag '{fl}' never set — may be unreachable")

    def check_routes(self):
        # Routes (ROUTE pass) — mirrors validateRouteRefs in editor/core/src/routeRunner.ts.
        route_err = lambda m: self.err("ROUTE", m)
        route_warn = lambda m: self.warn("ROUTE", m)
        # All-choices lists are rebuilt lazily, once per dialogue — not once per
        # route step.
        choices_cache = {}

        def all_choices_of(dlg):
            # The dialogue a route names may have failed its schema; its nodes
            # are whatever is on disk.
            did = dlg["id"]
            if did not in choices_cache:
                nodes = dlg.get("nodes")
                choices_cache[did] = [
                    c
                    for n in (nodes if isinstance(nodes, list) else []) if isinstance(n, dict)
                    for c in (n.get("choices") if isinstance(n.get("choices"), list) else []) if isinstance(c, dict)
                ]
            return choices_cache[did]

        for rid, (route, _p) in self.routes.items():
            if not self.valid("route", rid):
                continue
            if route.get("startSnapshot") and route["startSnapshot"] not in self.snapshots:
                route_err(f"unknown startSnapshot '{route['startSnapshot']}'")
            if route["dialogueId"] not in self.dialogues:
                route_err(f"unknown dialogueId '{route['dialogueId']}'")
                continue
            dialogue = self.dialogues[route["dialogueId"]][0]
            for i, step in enumerate(route["steps"]):
                if "cutscene" in step:
                    cs = self.cutscenes.get(step["cutscene"])
                    if not cs:
                        route_err(f"step {i}: unknown cutscene '{step['cutscene']}'")
                    elif cs[0].get("entersDialogue") and cs[0]["entersDialogue"] in self.dialogues:
                        dialogue = self.dialogues[cs[0]["entersDialogue"]][0]
                    continue
                # N2 advance step: N choiceless `next` hops. There is no choice
                # to resolve, so the reference checks below do not apply — the
                # runner is what proves the chain is walkable, and duplicating
                # that here would mean simulating the walk. Only the shape is
                # worth asserting.
                if "advance" in step:
                    n = step["advance"]
                    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
                        route_err(f"step {i}: 'advance' must be a positive integer, got {n!r}")
                    continue
                if step.get("continuation"):
                    if step["continuation"] not in self.dialogues:
                        route_err(f"step {i}: unknown continuation dialogueId '{step['continuation']}'")
                    else:
                        dialogue = self.dialogues[step["continuation"]][0]
                choice = next((c for c in all_choices_of(dialogue) if c.get("id") == step["choiceId"]), None)
                if not choice:
                    route_err(f"step {i}: choice '{step['choiceId']}' not found in dialogue '{dialogue['id']}'")
                elif step.get("forced") and not choice.get("check"):
                    route_warn(f"step {i}: choice '{step['choiceId']}' is forced but has no check — forced is a no-op")
            ae = route.get("assertEnd")
            if ae:
                if ae.get("endingAvailable") and ae["endingAvailable"] not in self.endings:
                    route_err(f"assertEnd.endingAvailable: unknown ending '{ae['endingAvailable']}'")
                if ae.get("pendingCutscene") and ae["pendingCutscene"] not in self.cutscenes:
                    route_err(f"assertEnd.pendingCutscene: unknown cutscene '{ae['pendingCutscene']}'")
                for flag in list(ae.get("flags", {}).keys()) + ae.get("forbiddenFlags", []):
                    v = self.variables.get(flag)
                    if not v:
                        route_warn(f"assertEnd: flag '{flag}' not declared in variables.json")
                    elif v.get("kind") != "flag":
                        route_err(f"assertEnd: '{flag}' is a {v.get('kind')}, used as flag")
                for qid, stage in ae.get("questStages", {}).items():
                    if qid not in self.quests:
                        route_err(f"assertEnd.questStages: unknown quest '{qid}'")
                    elif stage not in self.quest_stage_ids(qid):
                        route_err(f"assertEnd.questStages: stage '{stage}' not in quest '{qid}'")

    def check_snapshots(self):
        # Snapshots (SNAP pass) — mirrors the SNAP block in editor/core/src/validator.ts.
        for sid, (snap, _p) in self.snapshots.items():
            if not self.valid("snapshot", sid):
                continue
            w = f"snapshot '{sid}'"
            st = snap.get("state", {})
            for flag in st.get("flags", {}):
                self.ref_var(flag, "flag", w)
            for ctr in st.get("counters", {}):
                self.ref_var(ctr, "counter", w)
            for item in st.get("inventory", []):
                self.ref_item(item, w)
            for skill in st.get("skills", {}):
                self.ref_skill(skill, w)
            for skill in st.get("skillPointsSpent", {}):
                self.ref_skill(skill, f"{w} skillPointsSpent")
            for fac in st.get("reputation", {}):
                self.ref_faction(fac, w)
            for text in st.get("texts", {}):
                self.ref_var(text, "text", f"{w} texts")
            for cid in st.get("relationships", {}):
                self.ref_char(cid, f"{w} relationships")
            # questFired keys are `{quest}/{stage|outcome}/{id}` — a stale key
            # silently stops matching and lets a once-only effect re-fire from
            # this baseline. Mirrors the SNAP block in validator.ts.
            for key in snap.get("state", {}).get("questFired", []):
                parts = key.split("/")
                qid = parts[0] if parts else ""
                kind = parts[1] if len(parts) > 1 else None
                item_id = parts[2] if len(parts) > 2 else ""
                if not qid or not item_id or len(parts) > 3 or kind not in ("stage", "outcome"):
                    self.err("SNAP", f"{w}: questFired key '{key}' is not '{{quest}}/stage|outcome/{{id}}'")
                    continue
                if qid not in self.quests:
                    self.err("SNAP", f"{w}: questFired unknown quest '{qid}'")
                else:
                    known = self.quest_stage_ids(qid) if kind == "stage" else self.quest_outcome_ids(qid)
                    if item_id not in known:
                        self.err("SNAP", f"{w}: questFired {kind} '{item_id}' not in quest '{qid}'")
            for q, stage in st.get("questStages", {}).items():
                if q not in self.quests:
                    self.err("SNAP", f"{w}: questStages unknown quest '{q}'")
                elif stage not in self.quest_stage_ids(q):
                    self.err("SNAP", f"{w}: stage '{stage}' not in quest '{q}'")
            if st.get("pendingCutscene") and st["pendingCutscene"] not in self.cutscenes:
                self.err("SNAP", f"{w}: pendingCutscene unknown cutscene '{st['pendingCutscene']}'")
            # The visited set gates discovery: a stale id stops filtering
            # silently, so a route from this baseline would offer a one-shot the
            # real game would not.
            for did in snap.get("visitedDialogueIds", []):
                if did not in self.dialogues:
                    self.err("SNAP", f"{w}: visitedDialogueIds names unknown dialogue '{did}'")


    def check_offers(self):
        # OFFER family (ws 17) — mirrors checkOffers in
        # editor/core/src/validation/global.ts. Computed over all dialogues.
        exclusive = offers_exclusive

        by_character = {}
        for did in sorted(self.dialogues):
            if not self.valid("dialogue", did):
                continue
            dlg = self.dialogues[did][0]
            offer = dlg.get("offer")
            if not isinstance(offer, dict):
                continue
            key = offer.get("character") or dlg.get("speakerId")
            w = f"dialogue '{did}'"
            if not key:
                # An opt-in that names nobody is never offered (mirrors checkOffers).
                self.warn("OFFER", f"{w}: offer names no character — it has no speakerId and no offer.character, so nothing ever offers it (set one, or drop the offer)")
                continue
            by_character.setdefault(key, []).append(did)
            if offer.get("priority", 0) > 0 and "when" not in offer:
                self.warn("OFFER", f"{w}: offer has priority {offer['priority']} but no 'when' — a prioritized fallback wins over every lower tier forever and re-fires on every re-entry (gate it, or drop the priority)")

        for cid in sorted(by_character):
            ids = sorted(by_character[cid])
            offers = [(i, self.dialogues[i][0]["offer"]) for i in ids]
            # A routing-only character (every offer forced through its
            # active_dialogue__ flag) resolves to nothing outside a routed beat
            # by design — mirrors checkOffers.
            forced_flag = f"active_dialogue__{cid}"
            def _is_forced(c):
                return condition_reads_flag(c, forced_flag)
            if not any("when" not in o for _i, o in offers) and not all(_is_forced(o.get("when")) for _i, o in offers):
                self.warn("OFFER", f"character '{cid}': {len(offers)} offer(s) but none is unconditional ({', '.join(ids)}) — resolution returns no dialogue in states where every 'when' fails (add a fallback offer with no 'when')")
            # A forced offer must out-rank every ordinary offer that can be
            # eligible beside it, or the flag routes to the ordinary one and the
            # queued scene never plays (mirrors checkOffers).
            for fi, fo in offers:
                if not _is_forced(fo.get("when")):
                    continue
                for oi, oo in offers:
                    if oi == fi or _is_forced(oo.get("when")) or exclusive(fo.get("when"), oo.get("when")):
                        continue
                    if _offer_outranks(oi, oo, fi, fo):
                        self.warn("OFFER", f"character '{cid}': forced offer '{fi}' (priority {fo.get('priority', 0)}) can be out-ranked by '{oi}' while '{forced_flag}' is set — routing would play '{oi}' instead (raise '{fi}' to a priority tier above it)")
                        break
            # Tie rule, mirroring checkOffers in global.ts: bucket by
            # (priority, specificity), report the first OFFER_TIE_REPORT_CAP
            # ties in id order, then stop examining and summarize the rest.
            # The pairwise report was N(N-1)/2 warnings per character.
            buckets = {}
            for ia, oa in offers:
                buckets.setdefault((oa.get("priority", 0), condition_specificity(oa.get("when"))), []).append((ia, oa))
            candidates = sum(len(b) * (len(b) - 1) // 2 for b in buckets.values())
            examined = reported = 0
            capped = False
            for bucket in buckets.values():
                for a in range(len(bucket)):
                    for b in range(a + 1, len(bucket)):
                        if reported >= OFFER_TIE_REPORT_CAP:
                            capped = True
                            break
                        examined += 1
                        ia, oa = bucket[a]
                        ib, ob = bucket[b]
                        if exclusive(oa.get("when"), ob.get("when")):
                            continue
                        reported += 1
                        self.warn("OFFER", f"character '{cid}': offers '{ia}' and '{ib}' have equal priority and specificity and are not provably exclusive — the id decides which wins ('{ia}' sorts first; make one more specific, tier it, or gate them so they can't both apply)")
                    if capped:
                        break
                if capped:
                    break
            unexamined = candidates - examined
            if unexamined > 0:
                self.warn("OFFER", f"character '{cid}': {unexamined} more offer pair(s) share a priority and specificity and were not checked — the first {OFFER_TIE_REPORT_CAP} ties are reported above; tier or gate those and re-validate")

    def check_locations_and_offers(self):
        # Locations (LOC pass) — mirrors editor/core/src/validator.ts. Graph
        # integrity: exit targets + spawns, denial dialogues, gates,
        # interactables, reachability, and within-location id uniqueness.
        valid_locations = {lid: lp for lid, lp in self.locations.items() if self.valid("location", lid)}

        # Dialogues placed in the world without needing an offer:
        # object/environment interactables name a dialogue directly, and an
        # exit's denialDialogue plays when a gate refuses. A speaker reachable
        # only those ways is correctly offer-less.
        # A character presents a dialogue if any dialogue offers for them
        # (ws 17) — the npc-interactable no-op check reads this.
        characters_with_source = set()
        for _did, (dlg, _p) in self.dialogues.items():
            offer = dlg.get("offer")
            if isinstance(offer, dict):
                key = offer.get("character") or dlg.get("speakerId")
                if isinstance(key, str) and key:
                    characters_with_source.add(key)
        dialogues_placed_in_world = set()
        for _lid, (loc, _lp) in valid_locations.items():
            for it in loc.get("interactables", []) or []:
                if it.get("dialogue"):
                    dialogues_placed_in_world.add(it["dialogue"])
            for ex in loc.get("exits", []) or []:
                if ex.get("denialDialogue"):
                    dialogues_placed_in_world.add(ex["denialDialogue"])

        # Stranded speaker-dialogues (OFFER, ws 17): naming this character as
        # ROOT speaker makes nothing discoverable — only an offer or a world
        # placement does. Mirrors the stranded check in checkOffers
        # (editor/core/src/validation/global.ts).
        for cid, (o, _p) in self.characters.items():
            if not self.valid("character", cid):
                continue
            w = f"character '{cid}'"
            stranded = sorted(
                d for d in self.dialogues_by_speaker.get(cid, [])
                if not isinstance(self.dialogues[d][0].get("offer"), dict)
                and d not in dialogues_placed_in_world
            )
            if stranded:
                self.warn("OFFER", f"{w}: {len(stranded)} speaker dialogue(s) are offered by nothing and have no world placement — unreachable: {', '.join(stranded)}")

        spawns_by_loc = {lid: {s["id"] for s in loc.get("spawns", [])} for lid, (loc, _p) in valid_locations.items()}
        reachable_from = {lid: set() for lid in valid_locations}
        for lid, (loc, _p) in valid_locations.items():
            for ex in loc.get("exits", []):
                if ex["to"]["location"] in reachable_from:
                    reachable_from[ex["to"]["location"]].add(lid)

        for lid, (loc, _p) in valid_locations.items():
            w = f"location '{lid}'"

            # within-location id uniqueness (spawns / exits / interactables)
            for coll, kind in ((loc.get("spawns", []), "spawn"), (loc.get("exits", []), "exit"), (loc.get("interactables", []), "interactable")):
                seen = set()
                for item in coll:
                    if item["id"] in seen:
                        self.err("DUP", f"{w}: duplicate {kind} id '{item['id']}'")
                    seen.add(item["id"])

            for ex in loc.get("exits", []):
                ew = f"{w} exit '{ex['id']}'"
                if ex["to"]["location"] not in self.locations:
                    self.err("REF", f"{ew}: unknown target location '{ex['to']['location']}'")
                else:
                    # A target with ZERO declared spawns is NOT exempt. Exempting
                    # it (the old `if target_spawns and ...` guard) let the two
                    # transition kinds disagree about the same door: cutscene
                    # arrivesAt already errors on a spawnless target, so an exit
                    # accepting any name there meant the editor reported the
                    # door and CI did not. Mirrors validator.ts.
                    target_spawns = spawns_by_loc.get(ex["to"]["location"], set())
                    if ex["to"]["spawn"] not in target_spawns:
                        self.err("LOC", f"{ew}: spawn '{ex['to']['spawn']}' not defined in location '{ex['to']['location']}'")
                if ex.get("denialDialogue") and ex["denialDialogue"] not in self.dialogues:
                    self.err("REF", f"{ew}: denialDialogue '{ex['denialDialogue']}' not found")
                if "gate" in ex:
                    self.walk_condition(ex["gate"], f"{ew} gate")
                if ex.get("gateType") and "gate" not in ex:
                    self.warn("LOC", f"{ew}: gateType set but no gate condition — gate is never enforced")
                if "gate" in ex and not ex.get("gateType"):
                    self.warn("LOC", f"{ew}: gate condition set but no gateType — gate presentation unspecified")

            for it in loc.get("interactables", []):
                iw = f"{w} interactable '{it['id']}'"
                if it.get("kind") == "npc":
                    if not it.get("character"):
                        self.err("LOC", f"{iw}: kind 'npc' requires character field")
                    elif it["character"] not in self.characters:
                        self.err("REF", f"{iw}: unknown character '{it['character']}'")
                    elif it["character"] not in characters_with_source:
                        # An npc interactable resolves through the character's
                        # offers (ws 17). With none,
                        # resolveCharacterDialogue returns null and interacting
                        # does nothing.
                        self.warn("LOC", f"{iw}: character '{it['character']}' has no offered dialogue, so resolution returns null and this interactable is a no-op — give them an offered dialogue (a fallback offer with no when)")
                    if it.get("dialogue"):
                        self.warn("LOC", f"{iw}: npc interactable has dialogue field; runtime resolves the character's offered dialogue — did you mean character?")
                    if it.get("trigger") == "on_enter":
                        # A character who starts talking at you the moment you
                        # walk in is almost always a scene wearing an npc
                        # costume: model it as an object interactable so the
                        # trigger reads as authored intent.
                        self.warn("LOC", f"{iw}: npc interactable with trigger 'on_enter' talks at the player unprompted — model an automatic scene as kind 'object'")
                else:
                    if not it.get("dialogue"):
                        self.warn("LOC", f"{iw}: kind '{it.get('kind')}' has no dialogue — nothing happens when the player interacts with it")
                    elif it["dialogue"] not in self.dialogues:
                        self.err("REF", f"{iw}: unknown dialogue '{it['dialogue']}'")
                if "showIf" in it:
                    self.walk_condition(it["showIf"], f"{iw} showIf")

            is_start = "start" in loc.get("tags", [])
            has_incoming = len(reachable_from.get(lid, set())) > 0
            if not is_start and not has_incoming and len(self.locations) > 1:
                self.warn("LOC", f"{w}: unreachable — no exit points here and not tagged 'start'")

        # A spawn nothing arrives at is authored intent that never happens: the
        # door that was supposed to use it points somewhere else, and the player
        # lands in the wrong part of the room with nothing reporting it. A spawn
        # marked `"isDefault": true` is exempt — it is where the engine puts the
        # player when nothing named a spawn (new game, dev entry, a cutscene
        # arrival with no door), so by definition no exit points at it.
        arrived_at = {}
        for _lid, (loc, _p) in valid_locations.items():
            for ex in loc.get("exits", []) or []:
                arrived_at.setdefault(ex["to"]["location"], set()).add(ex["to"]["spawn"])
        for csid, (cs, _p) in self.cutscenes.items():
            if not self.valid("cutscene", csid):
                continue
            aa = cs.get("arrivesAt")
            if aa:
                arrived_at.setdefault(aa["location"], set()).add(aa["spawn"])

        for lid, (loc, _p) in valid_locations.items():
            used = arrived_at.get(lid, set())
            # "At most one default" is a promise the schema makes but cannot
            # express.
            defaults = [sp["id"] for sp in (loc.get("spawns", []) or []) if sp.get("isDefault") is True]
            if len(defaults) > 1:
                self.err("LOC", f"location '{lid}': {len(defaults)} spawns marked default ({', '.join(defaults)}) — exactly one arrival point can be the default")
            for sp in loc.get("spawns", []) or []:
                if sp.get("isDefault") is True or sp["id"] in used:
                    continue
                self.warn("LOC", f"location '{lid}': spawn '{sp['id']}' exists but no exit or cutscene arrives there — the door meant to use it is pointing somewhere else")

    def check_portrait_usage(self):
        for pid in self.portraits:
            if pid not in self.used_portraits:
                self.warn("PORT", f"portrait '{pid}' is registered but never used")

    # --- TEXT pass — {var_id} placeholders in PLAYER-FACING strings only.
    # Ids, names, summaries and other authoring-facing fields are never
    # interpolated, so a brace in one of them is just a brace. Mirrors validator.ts.
    def scan_text(self, text, w):
        if not text:
            return
        for vid in dict.fromkeys(PLACEHOLDER_RE.findall(text)):
            self.texts_read.add(vid)
            v = self.variables.get(vid)
            if not v:
                self.err("TEXT", f"{w}: placeholder '{{{vid}}}' is not a registered variable (add a kind:\"text\" variable)")
            elif v.get("kind") != "text":
                self.err("TEXT", f"{w}: placeholder '{{{vid}}}' refers to a {v.get('kind')}, not a text variable")

    def engine_written(self, vid):
        # writtenBy:"engine" means the HOST writes this at runtime (free text
        # the player typed, or computed state). Parlance has no input-capture
        # concept, so there is no authored effect to find — suppress the
        # never-written / read-never-set passes for them rather than inviting a
        # fake literal set_text to silence the warning.
        return (self.variables.get(vid) or {}).get("writtenBy") == "engine"

    def check_text(self):
        for did, (dlg, _p) in self.dialogues.items():
            if not self.valid("dialogue", did):
                continue
            for n in dlg["nodes"]:
                self.scan_text(n.get("text"), f"dialogue '{did}' node '{n['id']}' text")
                for ch in n.get("choices", []):
                    self.scan_text(ch.get("text"), f"dialogue '{did}' node '{n['id']}' choice '{ch['id']}' text")
                    if "lockedText" in ch:
                        self.scan_text(ch.get("lockedText"), f"dialogue '{did}' node '{n['id']}' choice '{ch['id']}' lockedText")
        for qid, (q, _p) in self.quests.items():
            if not self.valid("quest", qid):
                continue
            self.scan_text(q.get("journalName"), f"quest '{qid}' journalName")
            for st in q["stages"]:
                self.scan_text(st.get("description"), f"quest '{qid}' stage '{st['id']}' description")
                for ob in st.get("objectives", []):
                    self.scan_text(ob.get("text"), f"quest '{qid}' stage '{st['id']}' objective '{ob['id']}' text")

        for vid, v in self.variables.items():
            if v.get("kind") != "text":
                continue
            if vid not in self.texts_written and not isinstance(v.get("default"), str) and not self.engine_written(vid):
                self.warn("TEXT", f"text variable '{vid}' is never written by a set_text effect and has no default — every '{{{vid}}}' will render as the raw placeholder")
            if vid not in self.texts_read:
                self.warn("TEXT", f"text variable '{vid}' is declared but never referenced in any authored string")

    def check_time_rules(self):
        """The TIME family (ws 18 phase 2). Mirrors checkTimeRules in
        editor/core/src/validation/global.ts rule for rule and message for
        message, over the same derivation (_derive_timeline mirrors
        deriveTimeline). Silent unless rules.time is declared or a quest is
        tagged `line:<id>`."""
        rules = self.rules if isinstance(self.rules, dict) else {}
        time = rules.get("time")
        declared_time = isinstance(time, dict)
        quests = [q for qid, (q, _p) in self.quests.items() if self.valid("quest", qid) and isinstance(q, dict) and isinstance(q.get("id"), str)]

        def tags_of(q):
            t = q.get("tags")
            return [x for x in t if isinstance(x, str)] if isinstance(t, list) else []

        any_line = any(any(t.startswith("line:") and len(t) > len("line:") for t in tags_of(q)) for q in quests)
        if not declared_time and not any_line:
            return
        tl = _derive_timeline(quests, rules)
        cards = tl["cards"]
        acts = tl["acts"]

        def act_id(i):
            return acts[i] if 0 <= i < len(acts) else f"#{i}"

        def certain(qid):
            return tl["declared"] and qid in cards and not cards[qid]["opaque"]

        if declared_time:
            ids = [a["id"] for a in (time.get("acts") if isinstance(time.get("acts"), list) else []) if isinstance(a, dict) and isinstance(a.get("id"), str)]
            seen, dup = set(), set()
            for i in ids:
                if i in seen:
                    dup.add(i)
                seen.add(i)
            for i in sorted(dup):
                self.err("TIME", f"rules.time.acts: duplicate id '{i}'")
            clocks = set()
            for ck in (time.get("clock") if isinstance(time.get("clock"), list) else []):
                if isinstance(ck, dict) and isinstance(ck.get("counter"), str):
                    clocks.add(ck["counter"])
            for c in sorted(clocks):
                v = self.variables.get(c)
                if not isinstance(v, dict) or v.get("kind") != "counter" or self.engine_written(c):
                    continue
                if c not in self.counters_adjusted:
                    self.warn("TIME", f"clock counter '{c}' is never advanced — every gate on it stays at its default")

        if tl["declared"]:
            setters = tl["setters"]
            non_quest = self.flags_set_true_nonquest
            tainted = _tainted_cards(tl, non_quest)

            def sure(qid):
                return certain(qid) and qid not in tainted

            # TIME-6 — a stage or outcome whose effects fire before its quest opens.
            early = set()
            for q in quests:
                if not sure(q["id"]):
                    continue
                q_act = cards[q["id"]]["act"]
                items = []
                stages = q.get("stages")
                for st in stages if isinstance(stages, list) else []:
                    if isinstance(st, dict) and isinstance(st.get("id"), str):
                        items.append(("stage", st["id"], st.get("completeWhen"), st.get("onComplete")))
                outcomes = q.get("outcomes")
                for oc in outcomes if isinstance(outcomes, list) else []:
                    if isinstance(oc, dict) and isinstance(oc.get("id"), str):
                        items.append(("outcome", oc["id"], oc.get("reachedWhen"), oc.get("effects")))
                for kind, iid, cond, effects in items:
                    if not isinstance(effects, list) or not effects:
                        continue
                    found = _early_flag(cond, q["id"], setters, non_quest, sure, lambda w: cards[w]["act"])
                    if found is None or not (found[1] < q_act):
                        continue
                    verb = "completes" if kind == "stage" else "is reached"
                    self.warn(
                        "TIME",
                        f"quest '{q['id']}' {kind} '{iid}' {verb} on flag '{found[0]}', set in {act_id(found[1])} by quest "
                        f"'{found[2]}', but the quest opens in {act_id(q_act)} — its effects fire as soon as the flag is set, "
                        f"even before the quest opens",
                    )
                    early.update(_flags_set_true(effects))
            # Those items' flags are known to be set early: they join the non-quest
            # set before TIME-3 and TIME-2 read it.
            untrusted = non_quest | early if early else non_quest
            if early:
                tainted = _tainted_cards(tl, untrusted)

            for q in quests:
                c = cards.get(q["id"])
                if not c or c["source"] != "tag" or c["opaque"] or q["id"] in tainted:
                    continue
                if c["derived"] != c["act"]:
                    self.warn("TIME", f"quest '{q['id']}' is tagged '{act_id(c['act'])}' but its gates place it in '{act_id(c['derived'])}'")
            for q in quests:
                if not certain(q["id"]):
                    continue
                q_act = cards[q["id"]]["act"]
                stages = q.get("stages")
                for st in stages if isinstance(stages, list) else []:
                    if not isinstance(st, dict) or not isinstance(st.get("id"), str):
                        continue
                    flags = set()
                    for conj in _top_conjuncts(st.get("completeWhen")):
                        if conj.get("type") == "flag" and conj.get("value") is True and isinstance(conj.get("flag"), str):
                            flags.add(conj["flag"])
                    for f in sorted(flags):
                        writers = setters.get(f)
                        if not writers or f in untrusted:
                            continue
                        low, at, all_certain = math.inf, "", True
                        for w in sorted(writers):
                            if not certain(w) or w in tainted:
                                all_certain = False
                                break
                            a = cards[w]["act"]
                            if a < low:
                                low, at = a, w
                        if not all_certain or not (low > q_act):
                            continue
                        self.warn(
                            "TIME",
                            f"quest '{q['id']}' stage '{st['id']}' needs flag '{f}', which is only set in {act_id(low)} "
                            f"(quest '{at}') — the quest is in {act_id(q_act)}, so this stage cannot complete before {act_id(low)}",
                        )

        for line in tl["lines"]:
            if len(line["stops"]) < 2:
                continue
            first = line["stops"][0]
            for g in line["gaps"]:
                self.warn("TIME", f"line '{line['id']}': quest '{g}' has no requires-path from the line's first stop '{first}' — the line map shows a gap")

    def check_flag_hygiene(self):
        declared = {vid for vid, v in self.variables.items() if v.get("kind") == "flag"}
        for fl in declared:
            if fl in self.flags_read and fl not in self.flags_written and not self.engine_written(fl):
                self.warn("FLAG", f"'{fl}' read but never set — gate can never open")
            if fl in self.flags_written and fl not in self.flags_read:
                self.warn("FLAG", f"'{fl}' set but never read — possibly dead state")
            if fl not in self.flags_read and fl not in self.flags_written and not self.engine_written(fl):
                self.warn("FLAG", f"'{fl}' declared but never used")
        for fac in self.factions:
            if fac in self.reps_read and fac not in self.reps_adjusted:
                self.warn("REP", f"faction '{fac}' checked but never adjusted")
        # Relationship hygiene — same shape as REP.
        for ch in self.characters:
            if ch in self.rels_read and ch not in self.rels_adjusted:
                self.warn("REL", f"character '{ch}' relationship checked but never adjusted")

    def check_progression(self):
        # --- Progression (PROG / XP pass) — mirrors validator.ts ---
        progression = self.progression
        if progression is None or not isinstance(progression, dict):
            return
        w = "progression.json"
        # progression.json may have FAILED its schema and still be here: the
        # SCHEMA error names the bad field, and each read below checks the
        # type it is about to compare or add. `["a", 1]` thresholds used to be
        # a TypeError on `<=`; the schema already reports that shape, so the
        # ordering rule simply does not run over non-numbers.
        thr = progression.get("xpThresholds")
        if not isinstance(thr, list) or len(thr) == 0:
            self.err("PROG", f"{w}: xpThresholds must be a non-empty array")
        elif all(_is_num(t) for t in thr):
            for i in range(1, len(thr)):
                if thr[i] <= thr[i - 1]:
                    self.err("PROG", f"{w}: xpThresholds must be strictly increasing (index {i} = {thr[i]})")
                    break
        ppl = progression.get("pointsPerLevel")
        ms = progression.get("maxSkill")
        if not (_is_num(ppl) and ppl >= 1):
            self.err("PROG", f"{w}: pointsPerLevel must be ≥ 1")
        if not (_is_num(ms) and ms >= 1):
            self.err("PROG", f"{w}: maxSkill must be ≥ 1")

        def skill_cap(sid):
            # Per-skill `max` (skills.json) overrides the global maxSkill. A
            # skill whose `max` failed its schema ("5") falls back to the
            # global — its own SCHEMA error already names the field.
            m = (self.skills.get(sid) or {}).get("max")
            return m if _is_num(m) else ms

        starting = progression.get("startingSkills")
        if not isinstance(starting, dict):
            starting = {}
        for sid, val in starting.items():
            if sid not in self.skills:
                self.err("REF", f"{w}: startingSkills references unknown skill '{sid}'")
            if _is_num(ms) and _is_num(val) and _is_num(skill_cap(sid)) and val >= skill_cap(sid):
                self.warn("PROG", f"{w}: startingSkills['{sid}'] ({val}) ≥ its ceiling ({skill_cap(sid)}) — nothing to invest")
        if _is_num(ms) and ms >= 1 and _is_num(ppl) and ppl >= 1 and isinstance(thr, list) and thr and all(_is_num(t) for t in thr):
            total_xp = sum(max(0, a) for a, _w, _s in self.xp_grants if _is_num(a))
            level = 0
            for i, t2 in enumerate(thr):
                if total_xp >= t2:
                    level = i
                else:
                    break
            earnable = level * ppl
            cost = sum(
                max(0, skill_cap(sid) - (starting.get(sid) if _is_num(starting.get(sid)) else 0))
                for sid in self.skills
            )
            if cost > 0 and earnable >= cost:
                self.warn("PROG", f"{w}: progression not actually capped — authored XP grants {earnable} point(s), enough to max all skills (cost {cost}).")

    def check_quest_resolution_reachability(self):
        # Quest-resolution reachability: effects with no condition can never fire.
        for qid, (q, _p) in self.quests.items():
            if not self.valid("quest", qid):
                continue
            for st in q.get("stages", []):
                if st.get("onComplete") and "completeWhen" not in st:
                    self.warn("QUEST", f"quest '{qid}' stage '{st['id']}': onComplete effects but no completeWhen — they can never fire")
            for oc in q.get("outcomes", []):
                if oc.get("effects") and "reachedWhen" not in oc:
                    self.warn("QUEST", f"quest '{qid}' outcome '{oc['id']}': effects but no reachedWhen — they can never fire")

    def check_xp_advisory(self):
        # XP advisory: grant_xp authored outside a quest outcome (convention =
        # quests only). Silent in a quest-free project: quests are optional, and
        # a dialogue-driven game has nowhere else to put XP — firing the
        # advisory on every grant would make --strict unusable for it.
        if self.quests:
            for _amount, where, from_quest_outcome in self.xp_grants:
                if not from_quest_outcome:
                    self.warn("XP", f"{where}: grant_xp authored outside a quest outcome — the convention is XP from quest outcomes only (advisory)")

    def check_check_discipline(self):
        # --- Priced/oneshot check discipline (CHECK) + mandatory-path lockout (REACH) ---
        # Offer gate flag reads feed the priced-gate advisory (ws 17).
        offer_read_flags = set()
        for did, (dlg, _p) in self.dialogues.items():
            if not self.valid("dialogue", did):
                continue
            offer = dlg.get("offer")
            if isinstance(offer, dict) and offer.get("when"):
                self.flags_in_condition(offer["when"], offer_read_flags)
        for did, (dlg, _p) in self.dialogues.items():
            if not self.valid("dialogue", did):
                continue
            nodes_by_id = {n["id"]: n for n in dlg["nodes"]}
            for n in dlg["nodes"]:
                for ch in n.get("choices", []):
                    k = ch.get("check")
                    if not k:
                        continue
                    cw = f"dialogue '{did}' node '{n['id']}' choice '{ch['id']}'"
                    # kind is authoring intent for ACTIVE checks; on a passive
                    # check it is silently ignored by the runtime, so saying it
                    # is a mistake.
                    if k.get("mode") != "active":
                        if "kind" in k:
                            self.warn("CHECK", f"{cw}: kind '{k['kind']}' on a passive check is ignored — passive checks never roll, so there is no pass/fail to price")
                        if k.get("acknowledgedLockout"):
                            self.warn("CHECK", f"{cw}: acknowledgedLockout on a passive check is ignored — it only applies to kind:'oneshot' active checks")
                        continue
                    # oneshot is exempt from the proceed requirement. Note there
                    # is NO structural tell that separates the two kinds: a
                    # oneshot's plot also proceeds (it proceeds without that
                    # perception), so a continuing onFailure branch is not
                    # evidence of mislabeling. Intent only.
                    if k.get("kind", "priced") != "priced":
                        continue
                    if k.get("acknowledgedLockout"):
                        self.warn("CHECK", f"{cw}: acknowledgedLockout is only meaningful with kind:'oneshot' — a priced check never locks anything out")
                    if "onFailure" not in k:
                        self.warn("CHECK", f"{cw}: priced check failure must proceed — add an onFailure branch that advances at a cost (or tag kind:'oneshot')")
                    else:
                        fail = nodes_by_id.get(k["onFailure"])
                        for e in (fail or {}).get("onEnter", []):
                            if e.get("type") == "set_flag" and e.get("flag") in offer_read_flags:
                                self.warn("CHECK", f"{cw}: priced-gate failure sets offer-gating flag '{e['flag']}' — confirm this isn't a punishment-spiral cost (advisory)")
            inbound = {}
            for n in dlg["nodes"]:
                # next (N2) is an unconditional edge — every player takes it, so
                # it can never be the thing that walls someone off. Counts as
                # "other".
                if n.get("next"):
                    inbound.setdefault(n["next"], []).append("other")
                for ch in n.get("choices", []):
                    k = ch.get("check")
                    edges_kv = []
                    if k and k.get("mode") == "active":
                        # acknowledgedLockout: the author has declared this
                        # lockout intentional, so its success edge stops
                        # counting as a trap.
                        if k.get("kind") == "oneshot" and not k.get("acknowledgedLockout"):
                            success_kind = "oneshot-success"
                        else:
                            success_kind = "other"
                        edges_kv.append((k.get("onSuccess"), success_kind))
                        edges_kv.append((k.get("onFailure"), "other"))
                    elif ch.get("goto"):
                        edges_kv.append((ch["goto"], "other"))
                    for tgt, kind in edges_kv:
                        if tgt:
                            inbound.setdefault(tgt, []).append(kind)
            for node_id, edges in inbound.items():
                if node_id == dlg["entry"]:
                    continue
                if edges and all(x == "oneshot-success" for x in edges):
                    self.warn("REACH", f"dialogue '{did}': node '{node_id}' is reachable only by succeeding oneshot (pass-or-fail) checks — an unlucky or under-built player can be permanently walled off (tag the check acknowledgedLockout:true if that is the intent)")

    def check_lorerefs(self):
        def check_loreref(o, w):
            lr = o.get("loreRef")
            # A loreRef that is a bare string, or names no string file, is the
            # schema's finding (already reported); this rule needs the shape.
            if not isinstance(lr, dict) or not isinstance(lr.get("file"), str):
                return
            # Either Unicode form names the file (macOS NFD vs git/Linux NFC).
            if lr and not any(
                os.path.exists(os.path.join(self.root, f))
                for f in {lr["file"], unicodedata.normalize("NFC", lr["file"]), unicodedata.normalize("NFD", lr["file"])}
            ):
                self.err("LORE", f"{w}: loreRef file '{lr['file']}' missing")

        for kind, reg in (
            ("faction", self.factions), ("character", self.characters),
            ("dialogue", self.dialogues), ("quest", self.quests),
            ("location", self.locations), ("ending", self.endings),
            ("codex", self.codex),
        ):
            for k, (o, p) in reg.items():
                if self.valid(kind, k):
                    check_loreref(o, f"{kind} '{o.get('id', k)}' ({self.rel(p)})")
        for kind, reg in (("skill", self.skills), ("item", self.items)):
            p = self._registry_paths.get(kind)
            where_file = f" ({self.rel(p)})" if p else ""
            for k, entity in reg.items():
                if self.valid(kind, k):
                    check_loreref(entity, f"{kind} '{entity['id']}'{where_file}")

    def check_type_declarations(self):
        """Problems in data/types.json itself — mirrors validateTypeDeclarations
        in editor/core/src/validator.ts, message for message."""
        types = self.entity_types
        if not isinstance(types, dict):
            return
        declared = set(types.keys())
        plural_owner = {}

        def check_target(type_id, label, d):
            target = d.get("target")
            if not isinstance(target, str) or target == "":
                self.err("SCHEMA", f"types '{type_id}' field '{label}': a reference needs a target")
            elif target not in CUSTOM_REF_BUILTIN_TARGETS and target not in declared:
                self.err("SCHEMA", f"types '{type_id}' field '{label}': unknown reference target '{target}'")

        def check_field(type_id, label, d, nested, depth=0):
            if depth > MAX_CUSTOM_DEPTH:
                self.err("SCHEMA", f"types '{type_id}' field '{label}': nested object depth exceeds {MAX_CUSTOM_DEPTH}")
                return
            if not isinstance(d, dict):
                self.err("SCHEMA", f"types '{type_id}' field '{label}': must be an object")
                return
            t = d.get("type")
            if not isinstance(t, str) or t not in CUSTOM_FIELD_TYPES or (nested and t == "array"):
                shown = "undefined" if t is None else (t if isinstance(t, str) else json.dumps(t))
                self.err("SCHEMA", f"types '{type_id}' field '{label}': unknown type '{shown}'")
                return
            if t == "number":
                mn = d.get("min")
                mx = d.get("max")
                integer = d.get("integer")
                mn_ok = mn is not None and isinstance(mn, (int, float)) and not isinstance(mn, bool) and math.isfinite(mn)
                mx_ok = mx is not None and isinstance(mx, (int, float)) and not isinstance(mx, bool) and math.isfinite(mx)
                if "min" in d and mn is not None and not mn_ok:
                    self.err("SCHEMA", f"types '{type_id}' field '{label}': min must be a finite number")
                if "max" in d and mx is not None and not mx_ok:
                    self.err("SCHEMA", f"types '{type_id}' field '{label}': max must be a finite number")
                if mn_ok and mx_ok and mn > mx:
                    self.err("SCHEMA", f"types '{type_id}' field '{label}': min ({mn}) cannot exceed max ({mx})")
                if "integer" in d and integer is not None and not isinstance(integer, bool):
                    self.err("SCHEMA", f"types '{type_id}' field '{label}': integer must be a boolean")
            if t == "enum" and not (isinstance(d.get("options"), list) and len(d["options"]) > 0):
                self.err("SCHEMA", f"types '{type_id}' field '{label}': an enum needs at least one option")
            if t == "reference":
                check_target(type_id, label, d)
            if t == "object" and "fields" in d and d["fields"] is not None:
                sub_fields = d["fields"]
                if not isinstance(sub_fields, dict):
                    self.err("SCHEMA", f"types '{type_id}' field '{label}': fields must be an object")
                else:
                    for sub_name, sub_def in sub_fields.items():
                        check_field(type_id, f"{label}.{sub_name}", sub_def, False, depth + 1)
            if t == "array" and "items" in d:
                check_field(type_id, f"{label}[]", d["items"], True, depth + 1)

        for type_id, type_def in types.items():
            if not isinstance(type_def, dict):
                self.err("SCHEMA", f"types '{type_id}': the declaration must be an object")
                continue
            if type_id in CUSTOM_REF_BUILTIN_TARGETS:
                self.err("SCHEMA", f"types '{type_id}': a custom type cannot be named after the built-in type '{type_id}' \u2014 references to it resolve to the built-in")
            plural = custom_plural(type_id, type_def)
            # Case-insensitively: on macOS and Windows "Drinks" and "drinks"
            # are one file, so a collision there is a collision everywhere.
            folded = plural.lower()
            if not _SAFE_PLURAL.fullmatch(plural):
                self.err("SCHEMA", f"types '{type_id}': plural '{plural}' is not a plain name \u2014 its rows are not loaded")
            elif _WINDOWS_RESERVED.fullmatch(plural):
                self.err("SCHEMA", f"types '{type_id}': plural '{plural}' is a reserved file name on Windows")
            elif folded in BUILTIN_DATA_NAMES:
                self.err("SCHEMA", f"types '{type_id}': plural '{plural}' is a built-in folder or file")
            elif folded in plural_owner:
                self.err("SCHEMA", f"types '{type_id}': plural '{plural}' is also used by type '{plural_owner[folded]}'")
            else:
                plural_owner[folded] = type_id
            if "fields" not in type_def:
                continue
            fields = type_def["fields"]
            if not isinstance(fields, dict):
                self.err("SCHEMA", f"types '{type_id}': fields must be an object")
                continue
            for fname, fdef in fields.items():
                check_field(type_id, fname, fdef, False)

    def _lore_file_exists(self, file_path):
        if not isinstance(file_path, str) or not file_path.startswith("lore/"):
            return False
        rel = file_path[len("lore/"):]
        if not rel or os.path.isabs(rel):
            return False
        lore_real = os.path.realpath(self.lore_dir)
        if not os.path.isdir(lore_real):
            return False
        for candidate in {
            rel,
            unicodedata.normalize("NFC", rel),
            unicodedata.normalize("NFD", rel),
        }:
            joined = os.path.realpath(os.path.join(lore_real, candidate))
            if joined.startswith(lore_real + os.sep) and os.path.exists(joined):
                return True
        return False

    def check_custom_entities(self):
        self.check_type_declarations()

        def check_loreref_value(val, path, where):
            if isinstance(val, str):
                file_part = val.split("#", 1)[0].strip()
                if not file_part:
                    self.err("SCHEMA", f"{where}: field '{path}' loreRef string must name a non-empty file path")
                    return
                if not self._lore_file_exists(file_part):
                    self.err("LORE", f"{where}: loreRef file '{file_part}' missing")
                return
            if isinstance(val, dict):
                extra_keys = sorted(k for k in val.keys() if k not in ("file", "anchor", "_comment"))
                if extra_keys:
                    self.err("SCHEMA", f"{where}: field '{path}' loreRef has unknown key '{extra_keys[0]}'")
                file_val = val.get("file")
                anchor_val = val.get("anchor")
                valid_file = isinstance(file_val, str) and file_val.strip() != ""
                if not valid_file:
                    self.err("SCHEMA", f"{where}: field '{path}' loreRef requires a non-empty string 'file'")
                if "anchor" in val and anchor_val is not None and not isinstance(anchor_val, str):
                    self.err("SCHEMA", f"{where}: field '{path}' loreRef 'anchor' must be a string")
                if valid_file and not extra_keys and ("anchor" not in val or anchor_val is None or isinstance(anchor_val, str)):
                    if not self._lore_file_exists(file_val):
                        self.err("LORE", f"{where}: loreRef file '{file_val}' missing")
                return
            self.err("SCHEMA", f"{where}: field '{path}' expected loreRef object or string, got {type(val).__name__}")

        def check_field_value(val, fdef, path, where, depth=0):
            if depth > MAX_CUSTOM_DEPTH:
                return
            ftype = fdef.get("type")
            if ftype == "string":
                if not isinstance(val, str):
                    self.err("SCHEMA", f"{where}: field '{path}' expected string, got {type(val).__name__}")
                elif path == "loreRef":
                    file_part = val.split("#", 1)[0].strip()
                    if file_part and not self._lore_file_exists(file_part):
                        self.err("LORE", f"{where}: loreRef file '{file_part}' missing")
            elif ftype == "number":
                if not (isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)):
                    self.err("SCHEMA", f"{where}: field '{path}' expected number, got {type(val).__name__}")
                else:
                    if fdef.get("integer") is True and not (isinstance(val, int) or (isinstance(val, float) and val.is_integer())):
                        self.err("SCHEMA", f"{where}: field '{path}' expected integer, got {val}")
                    mn = fdef.get("min")
                    mx = fdef.get("max")
                    if isinstance(mn, (int, float)) and not isinstance(mn, bool) and math.isfinite(mn) and val < mn:
                        self.err("SCHEMA", f"{where}: field '{path}' value {val} is below minimum {mn}")
                    if isinstance(mx, (int, float)) and not isinstance(mx, bool) and math.isfinite(mx) and val > mx:
                        self.err("SCHEMA", f"{where}: field '{path}' value {val} exceeds maximum {mx}")
            elif ftype == "boolean":
                if not isinstance(val, bool):
                    self.err("SCHEMA", f"{where}: field '{path}' expected boolean, got {type(val).__name__}")
            elif ftype == "enum":
                options = fdef.get("options") if isinstance(fdef.get("options"), list) else []
                if val not in options:
                    shown = val if isinstance(val, str) else json.dumps(val)
                    self.err("SCHEMA", f"{where}: field '{path}' invalid value '{shown}' (expected one of {json.dumps(options)})")
            elif ftype == "reference":
                if not isinstance(val, str):
                    self.err("SCHEMA", f"{where}: field '{path}' expected string reference id, got {type(val).__name__}")
                else:
                    target = fdef.get("target")
                    if isinstance(target, str) and target:
                        self._check_ref(val, target, f"{where} field '{path}'")
            elif ftype == "loreRef":
                check_loreref_value(val, path, where)
            elif ftype == "object":
                if not isinstance(val, dict):
                    self.err("SCHEMA", f"{where}: field '{path}' expected object, got {type(val).__name__}")
                else:
                    sub_fields = fdef.get("fields")
                    if isinstance(sub_fields, dict):
                        for sub_name, sub_def in sub_fields.items():
                            if not isinstance(sub_def, dict):
                                continue
                            sub_path = f"{path}.{sub_name}"
                            if sub_name not in val or val[sub_name] is None:
                                if sub_def.get("required", False):
                                    self.err("SCHEMA", f"{where}: missing required field '{sub_path}'")
                                continue
                            check_field_value(val[sub_name], sub_def, sub_path, where, depth + 1)
            elif ftype == "array":
                if not isinstance(val, list):
                    self.err("SCHEMA", f"{where}: field '{path}' expected array, got {type(val).__name__}")
                else:
                    item_def = fdef.get("items")
                    if isinstance(item_def, dict):
                        for idx, item_val in enumerate(val):
                            check_field_value(item_val, item_def, f"{path}[{idx}]", where, depth + 1)

        for type_id, type_def in self.entity_types.items():
            if not isinstance(type_def, dict):
                continue
            plural = custom_plural(type_id, type_def)
            fields = type_def.get("fields", {})
            if not isinstance(fields, dict):
                fields = {}
            reg = self.custom_entities.get(type_id, {})
            for eid, entry in reg.items():
                entity = entry[0] if isinstance(entry, tuple) else entry
                if not isinstance(entity, dict):
                    continue
                where = f"{plural} '{eid}'"
                for fname, fdef in fields.items():
                    if not isinstance(fdef, dict):
                        continue
                    freq = fdef.get("required", False)
                    if fname not in entity or entity[fname] is None:
                        if freq:
                            self.err("SCHEMA", f"{where}: missing required field '{fname}'")
                        continue
                    check_field_value(entity[fname], fdef, fname, where, 0)
                if "loreRef" not in fields and "loreRef" in entity and entity["loreRef"] is not None:
                    check_loreref_value(entity["loreRef"], "loreRef", where)

    # -- driver --------------------------------------------------------------


    def check_bindings(self):
        bindings_dir = os.path.join(self.data_dir, "bindings")
        if not os.path.exists(bindings_dir):
            return
        import glob
        for p in glob.glob(os.path.join(bindings_dir, "*.json")):
            b = self._read_json(p)
            if not isinstance(b, dict):
                continue
            ok = self.schema_check(p, "binding.schema.json", b)
            if not ok:
                continue
            
            b_portraits = b.get("portraits", {})
            b_vo = b.get("vo", {})
            b_cutscenes = b.get("cutscenes", {})
            profile = b.get("profile", os.path.basename(p))
            w = f"binding '{profile}'"
            
            for pid in self.used_portraits:
                if pid not in b_portraits:
                    self.warn("BIND", f"{w}: used portrait '{pid}' is unbound")
            for vk in self.used_vo_keys:
                if vk not in b_vo:
                    self.warn("BIND", f"{w}: VO key '{vk}' is unbound")
            for cid in self.triggered_cutscenes:
                if cid not in b_cutscenes:
                    self.warn("BIND", f"{w}: triggered cutscene '{cid}' is unbound")
                    
            for pid in b_portraits:
                if pid not in self.portraits:
                    self.warn("BIND", f"{w}: dangling portrait binding '{pid}'")
            for cid in b_cutscenes:
                if cid not in self.cutscenes:
                    self.warn("BIND", f"{w}: dangling cutscene binding '{cid}'")
            for vk in b_vo:
                if vk not in self.used_vo_keys:
                    self.warn("BIND", f"{w}: dangling VO binding '{vk}'")

    def run(self):

        self.load()
        self.resolve_rules()
        self.check_time_declaration()
        self.check_systems_declaration()
        self.check_variables()
        self.check_characters_portraits_factions()
        self.check_dialogues()
        self.check_node_conditions()
        self.check_coverage()
        self.check_quests()
        # Cutscenes BEFORE endings/codex: their effectsOnComplete are flag
        # writes the reachability passes must see.
        self.check_cutscenes()
        self.check_codex_endings()
        self.check_routes()
        self.check_snapshots()
        self.check_locations_and_offers()
        self.check_offers()
        self.check_portrait_usage()
        self.check_text()
        self.check_flag_hygiene()
        self.check_time_rules()
        self.check_progression()
        self.check_quest_resolution_reachability()
        self.check_xp_advisory()
        self.check_check_discipline()
        self.check_lorerefs()
        self.check_bindings()
        self.check_custom_entities()
        return self.issues

    def summary_line(self):
        return (
            f"Loaded: {len(self.skills)} skills, {len(self.factions)} factions, {len(self.characters)} characters, "
            f"{len(self.dialogues)} dialogues, {len(self.variables)} variables, {len(self.quests)} quests, "
            f"{len(self.locations)} locations, {len(self.endings)} endings, {len(self.codex)} codex, {len(self.portraits)} portraits, "
            f"{len(self.cutscenes)} cutscenes, {len(self.routes)} routes, {len(self.snapshots)} snapshots.\n"
        )


def validate_project(root):
    """Run every pass over a project root; returns the ProjectValidator."""
    v = ProjectValidator(root)
    v.run()
    return v


def format_issue(issue):
    return f"[{issue.code}] {issue.message}"


# --- GitHub Actions annotations -------------------------------------------
# Under GitHub Actions (GITHUB_ACTIONS=true, or --annotations github) every
# issue is also printed as a workflow command, so a failing check points at
# the data file — and the line of the entity / node / choice where the file's
# JSON can be walked to it:
#     ::error file=data/dialogues/d.json,line=12,title=REF::<message>
# Mirrors editor/host/src/ci-annotations.ts (`parlance ci-check`). Each
# severity stops at ANNOTATION_CAP (GitHub renders only 10 per type per step
# anyway); one notice counts the rest, which stay in the normal report.

ANNOTATION_CAP = 50
_ENTITY_ATTR = {
    "skill": "skills", "variable": "variables", "item": "items", "portrait": "portraits",
    "faction": "factions", "character": "characters", "dialogue": "dialogues",
    "quest": "quests", "location": "locations", "ending": "endings", "codex": "codex",
    "cutscene": "cutscenes", "route": "routes", "snapshot": "snapshots",
}
_ENTITY_PREFIX = re.compile(r"^([a-z_][a-z0-9_]*) '([^']+)'")
_SUB_ENTITY = re.compile(r"\b(?:node|choice|stage|objective|exit|interactable|spawn|field) '([^']+)'")
_FILE_PREFIX = re.compile(r"^([^\s:][^:]*?\.json): ")
_AT_PATH = re.compile(r"\(at ([^()]*)\)$")
_JSON_ERR_LINE = re.compile(r"line (\d+) column \d+")


def annotations_enabled(mode, env=None):
    """--annotations github|none|auto; auto (the default) = GITHUB_ACTIONS is 'true'."""
    if mode == "github":
        return True
    if mode == "none":
        return False
    return (os.environ if env is None else env).get("GITHUB_ACTIONS") == "true"


def escape_data(s):
    return s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(s):
    return escape_data(s).replace(":", "%3A").replace(",", "%2C")


def format_annotation(level, message, title=None, file=None, line=None):
    props = []
    if file:
        props.append(f"file={escape_property(file)}")
        if line is not None:
            props.append(f"line={line}")
    if title:
        props.append(f"title={escape_property(title)}")
    return f"::{level}{' ' + ','.join(props) if props else ''}::{escape_data(message)}"


class _JsonLines:
    """JSON parsed into (kind, line, payload) nodes that remember the 1-based
    line they start on — an object member's line is its KEY's line. `error_line`
    is set instead of `root` when the text does not parse."""

    _SCALAR = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null")

    def __init__(self, text):
        self.t, self.i, self.line = text, 1 if text.startswith("\ufeff") else 0, 1
        self.root, self.error_line = None, None
        try:
            self._ws()
            root = self._value(self.line)
            self._ws()
            if self.i == len(self.t):
                self.root = root
            else:
                self.error_line = self.line
        except (ValueError, IndexError):
            self.error_line = self.line

    def _ws(self):
        t = self.t
        while self.i < len(t) and t[self.i] in " \t\r\n":
            if t[self.i] == "\n":
                self.line += 1
            self.i += 1

    def _str(self):
        t, start = self.t, self.i
        self.i += 1
        while t[self.i] != '"':
            if t[self.i] == "\\":
                self.i += 1
            elif t[self.i] == "\n":
                raise ValueError("newline in string")
            self.i += 1
        self.i += 1
        return json.loads(t[start:self.i])

    def _value(self, at):
        self._ws()
        c = self.t[self.i]
        if c == "{":
            self.i += 1
            members = {}
            self._ws()
            if self.t[self.i] == "}":
                self.i += 1
                return ("object", at, members)
            while True:
                self._ws()
                if self.t[self.i] != '"':
                    raise ValueError("expected key")
                key_line = self.line
                k = self._str()
                self._ws()
                if self.t[self.i] != ":":
                    raise ValueError("expected :")
                self.i += 1
                v = self._value(key_line)
                members.setdefault(k, (v[0], key_line, v[2]))
                self._ws()
                if self.t[self.i] == ",":
                    self.i += 1
                    continue
                if self.t[self.i] == "}":
                    self.i += 1
                    return ("object", at, members)
                raise ValueError("expected , or }")
        if c == "[":
            self.i += 1
            items = []
            self._ws()
            if self.t[self.i] == "]":
                self.i += 1
                return ("array", at, items)
            while True:
                self._ws()
                items.append(self._value(self.line))
                self._ws()
                if self.t[self.i] == ",":
                    self.i += 1
                    continue
                if self.t[self.i] == "]":
                    self.i += 1
                    return ("array", at, items)
                raise ValueError("expected , or ]")
        if c == '"':
            return ("scalar", at, self._str())
        m = self._SCALAR.match(self.t, self.i)
        if not m:
            raise ValueError("unexpected token")
        self.i = m.end()
        return ("scalar", at, json.loads(m.group(0)))


def _jid(n):
    if n[0] != "object":
        return None
    idn = n[2].get("id")
    return idn[2] if idn and idn[0] == "scalar" and isinstance(idn[2], str) else None


def _find_by_id(n, eid):
    pool = n[2] if n[0] == "array" else list(n[2].values()) if n[0] == "object" else []
    return next((c for c in pool if _jid(c) == eid), None)


def _path_segments(path):
    out = []
    for part in path.split("/"):
        out.extend(a or b for a, b in re.findall(r"([^\[\]]+)|\[(\d*)\]", part) if a or b)
    return out


def _resolve_line(node, segments):
    """Walk segments as far as they resolve (object key, else the id of an
    element in one of its arrays; array index, else element id); report the
    deepest node — at its `"id":` line when it has one."""
    cur = node
    for seg in segments:
        nxt = None
        if cur[0] == "object":
            nxt = cur[2].get(seg)
            if nxt is None:
                for m in cur[2].values():
                    if m[0] == "array":
                        nxt = _find_by_id(m, seg)
                        if nxt is not None:
                            break
        elif cur[0] == "array":
            if seg.isdigit() and int(seg) < len(cur[2]):
                nxt = cur[2][int(seg)]
            else:
                nxt = _find_by_id(cur, seg)
        if nxt is None:
            break
        cur = nxt
    if _jid(cur) is not None:
        return cur[2]["id"][1]
    return cur[1]


def issue_location(v, issue, _cache=None):
    """(absolute file path, line or None) for an issue, or (None, None)."""
    cache = {} if _cache is None else _cache

    def tree(p):
        if p not in cache:
            try:
                with open(p, encoding="utf-8-sig") as f:
                    cache[p] = _JsonLines(f.read())
            except OSError:
                cache[p] = None
        return cache[p]

    msg = issue.message
    head = msg.split(": ", 1)[0]
    # The leading "where" names the location; when it stops at the entity
    # ("dialogue 'd': node 'n' is unreachable") the sub-entity is in the text.
    subs = _SUB_ENTITY.findall(head) or _SUB_ENTITY.findall(msg)[:1]

    def entity_in(p, container, eid, segments):
        jl = tree(p)
        if not jl or not jl.root:
            return p, None
        holder = jl.root
        if holder[0] == "object" and container in holder[2]:
            holder = holder[2][container]
        row = _find_by_id(holder, eid)
        return p, (_resolve_line(row, segments) if row else None)

    # 1. "<file>.json: ..." — schema and load errors name their file.
    m = _FILE_PREFIX.match(msg)
    if m and os.path.isfile(os.path.join(v.root, m.group(1))):
        p = os.path.join(v.root, m.group(1))
        jl = tree(p)
        if jl and jl.error_line is not None:
            lm = _JSON_ERR_LINE.search(msg)
            return p, int(lm.group(1)) if lm else jl.error_line
        at = _AT_PATH.search(msg)
        # A registry entry's schema path is relative to the ENTRY, which the
        # message does not name: file only.
        registry = os.path.abspath(p) in {os.path.abspath(r) for r in v._registry_paths.values()}
        if jl and jl.root and at and not registry:
            segs = [] if at.group(1) == "root" else _path_segments(at.group(1))
            return p, _resolve_line(jl.root, segs)
        return p, None

    # 2. "<kind> '<id>' [node 'n'] [choice 'c'] ...: ..."
    m = _ENTITY_PREFIX.match(msg)
    if m:
        kind, eid = m.group(1), m.group(2)
        attr = _ENTITY_ATTR.get(kind)
        if attr:
            if kind in v._registry_paths:
                return entity_in(v._registry_paths[kind], attr, eid, subs)
            entry = getattr(v, attr, {}).get(eid)
            if isinstance(entry, tuple) and len(entry) == 2:
                jl = tree(entry[1])
                return entry[1], (_resolve_line(jl.root, subs) if jl and jl.root else None)
        elif kind == "types":
            p = os.path.join(v.data_dir, "types.json")
            jl = tree(p) if os.path.isfile(p) else None
            if jl and jl.root:
                return p, _resolve_line(jl.root, [eid, "fields", *subs] if subs else [eid])
        else:
            for type_id, type_def in (v.entity_types or {}).items():
                if kind not in (custom_plural(type_id, type_def), type_id):
                    continue
                row = v.custom_entities.get(type_id, {}).get(eid)
                if not row:
                    break
                p = row[1]
                segs = [x for s in _SUB_ENTITY.findall(msg)[:1] for x in _path_segments(s)]
                if os.path.basename(p) == f"{custom_plural(type_id, type_def)}.json":
                    return entity_in(p, custom_plural(type_id, type_def), eid, segs)
                jl = tree(p)
                return p, (_resolve_line(jl.root, segs) if jl and jl.root else None)

    # 3. Any project file the message mentions: the file, no line.
    for tok in re.findall(r"[\w./-]+\.json", msg):
        p = os.path.join(v.root, tok)
        if os.path.isfile(p):
            return p, None
    return None, None


def github_annotations(v, workspace=None):
    """Workflow-command lines for every issue (errors first, capped per severity)."""
    ws = os.path.abspath(workspace or os.environ.get("GITHUB_WORKSPACE") or os.getcwd())
    cache, out, omitted = {}, [], 0
    for level, issues in (("error", v.errors), ("warning", v.warnings)):
        for n, issue in enumerate(issues):
            if n >= ANNOTATION_CAP:
                omitted += len(issues) - ANNOTATION_CAP
                break
            try:
                p, line = issue_location(v, issue, cache)
            except Exception:  # locating is best-effort; the report is what counts
                p, line = None, None
            rel = os.path.relpath(p, ws) if p else None
            if rel and (rel.startswith("..") or os.path.isabs(rel)):
                rel = None
            out.append(format_annotation(
                level, issue.message, title=issue.code,
                file=rel.replace(os.sep, "/") if rel else None,
                line=line if rel else None,
            ))
    if omitted:
        out.append(format_annotation(
            "notice",
            f"{omitted} more issue{'' if omitted == 1 else 's'} not annotated (at most "
            f"{ANNOTATION_CAP} errors and {ANNOTATION_CAP} warnings are); the full list is in the log.",
            title="validate.py",
        ))
    return out


def report(v, strict):
    """Print the classic report; returns the process exit code."""
    print(v.summary_line())
    if v.warnings:
        print(f"WARN  {len(v.warnings)} warning(s):")
        for w in v.warnings:
            print("  " + format_issue(w))
        print()
    if v.errors:
        print(f"FAIL  {len(v.errors)} error(s):")
        for e in v.errors:
            print("  " + format_issue(e))
        return 1
    if strict and v.warnings:
        print("FAIL  --strict: warnings treated as errors.")
        return 1
    print("OK  No errors." + ("" if not v.warnings else "  (warnings above are non-fatal.)"))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="validate.py",
        description="Parlance data validator — reference implementation.",
    )
    parser.add_argument("--root", metavar="PATH", default=None,
                        help="project root to validate (default: this repository)")
    parser.add_argument("--strict", action="store_true",
                        help="treat warnings as errors (exit 1)")
    parser.add_argument("--annotations", choices=("github", "none", "auto"), default="auto",
                        help="also print each issue as a GitHub Actions annotation "
                             "(file and line); auto (default) = when GITHUB_ACTIONS=true")
    args = parser.parse_args(argv)

    root = os.path.abspath(args.root) if args.root else REPO_ROOT
    if not os.path.isdir(root):
        sys.exit(f"validate.py: no such project root '{root}'")

    v = ProjectValidator(root)
    try:
        v.run()
    except Exception:
        # An internal crash must not hide what was already found: a malformed
        # file's SCHEMA errors are usually the explanation for the crash itself.
        print(v.summary_line())
        if v.warnings:
            print(f"WARN  {len(v.warnings)} warning(s) collected before the crash:")
            for w in v.warnings:
                print("  " + format_issue(w))
            print()
        if v.errors:
            print(f"FAIL  {len(v.errors)} error(s) collected before the crash:")
            for e in v.errors:
                print("  " + format_issue(e))
            print()
        print("validate.py: internal error — traceback follows.", file=sys.stderr)
        raise
    code = report(v, args.strict)
    if annotations_enabled(args.annotations):
        for line in github_annotations(v):
            print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
