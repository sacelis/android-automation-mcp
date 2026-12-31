"""Semantic element resolver.

Turns a human/AI-facing label (the text you see in `describe_screen` or
`get_ui_tree`) into a concrete, tappable target — so the AI can say
"tap 'Go to Shifts'" instead of reading the whole view tree.

Handles the Compose quirk where the visible text lives on a *child* node of the
clickable container: we resolve up to the nearest clickable ancestor and return
its center. Ambiguity is surfaced, never silently guessed.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional

from .view_tree import get_view_xml, parse_bounds_rect, find_clickable_ancestor
from .device_errors import DeviceUnreachable


@dataclass
class ResolvedElement:
    found: bool = False
    label: str = ""
    text: str = ""
    desc: str = ""
    rid: str = ""
    bounds: str = ""            # tap-target bounds "[x1,y1][x2,y2]"
    x: int = 0                  # tap-target center
    y: int = 0
    clickable: bool = False
    matches: int = 0
    ambiguous: bool = False
    reason: str = ""
    # True when the UI tree could not be dumped/parsed (device gone, uiautomator
    # error). Distinct from "not found": callers must never read it as "absent".
    unreadable: bool = False
    all_matches: list = field(default_factory=list)
    # One-line report, set only when several label matches were narrowed to the
    # single clickable one (see _resolve_once). Empty otherwise.
    tiebreak: str = ""
    # True when an `index` was requested but the label has fewer matches on
    # screen. `matches` then holds the count, so callers can stop searching.
    out_of_range: bool = False
    # The tree a not-found or ambiguous answer was read from, so a failed step
    # can report that screen without a second dump.
    tree: str = field(default="", repr=False)


class InvalidIndex(ValueError):
    """An `index` value that is not 'first', 'last' or a non-zero whole number."""


_SPEC_PREFIXES = ("exact:", "contains:", "regex:")
_EDITABLE_CLASS_HINTS = ("EditText", "AutoCompleteTextView", "SearchAutoComplete")
AMBIGUITY_LIST_CAP = 8


def normalize_index(value) -> Optional[int]:
    """Validate an `index` and return it as a non-zero int, or None when absent.

    Accepts 'first' (1), 'last' (-1), a non-zero integer (1-based, negative
    counts from the end) and a string holding such an integer, so templated
    values like "${n}" work. Booleans, floats, 0 and other strings are errors.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        n = None
    elif isinstance(value, int):
        n = value
    elif isinstance(value, str):
        s = value.strip()
        if s == "first":
            return 1
        if s == "last":
            return -1
        n = int(s) if re.fullmatch(r"[+-]?\d+", s) else None
    else:
        n = None
    if n is None or n == 0:
        raise InvalidIndex(
            f"invalid index {value!r}: use 'first', 'last' or a non-zero whole number "
            "(1 = first, 2 = second, -1 = last, -2 = second to last)")
    return n


def reading_order(pairs: list) -> list:
    """The (rect, item) pairs in reading order: top to bottom, then left to right.

    An element whose vertical centre lies within the vertical span of the current
    row's first element belongs to that row. Pairs without a rect are dropped.
    """
    ordered = sorted((p for p in pairs if p[0] is not None), key=lambda p: (p[0][1], p[0][0]))
    rows: list[list] = []
    row_top = row_bottom = 0
    for rect, item in ordered:
        cy = (rect[1] + rect[3]) / 2
        if rows and row_top <= cy <= row_bottom:
            rows[-1].append((rect, item))
        else:
            rows.append([(rect, item)])
            row_top, row_bottom = rect[1], rect[3]
    out: list = []
    for row in rows:
        row.sort(key=lambda p: (p[0][0], p[0][1]))
        out.extend(row)
    return out


def _pick(ordered: list, index: int):
    """The 1-based (or negative, from the end) entry of an ordered list, or None."""
    n = len(ordered)
    pos = index - 1 if index > 0 else n + index
    return ordered[pos] if 0 <= pos < n else None


def _out_of_range(label: str, index: int, matches: int,
                  entries: Optional[list] = None) -> ResolvedElement:
    return ResolvedElement(
        found=False, label=label, matches=matches, out_of_range=True,
        all_matches=entries or [],
        reason=f"index_out_of_range: index {index} requested but only {matches} match(es) on screen")


def _match_entries(label: str, pairs: list) -> list[dict]:
    """all_matches entries for (rect, item) pairs already in reading order."""
    entries = []
    for i, (r, _) in enumerate(pairs, 1):
        entries.append({"index": i, "label": label,
                        "bounds": f"[{r[0]},{r[1]}][{r[2]},{r[3]}]",
                        "x": (r[0] + r[2]) // 2, "y": (r[1] + r[3]) // 2})
    return entries


def ambiguity_hint(r: ResolvedElement) -> str:
    """Short text for an ambiguous result: how to pick one, and the matches."""
    entries = r.all_matches[:AMBIGUITY_LIST_CAP]
    listed = "; ".join(f"{m['index']} at ({m['x']},{m['y']})" for m in entries)
    more = len(r.all_matches) - len(entries)
    more_txt = f"; +{more} more" if more > 0 else ""
    return (f"pass index ('first', 'last', or 1..{len(r.all_matches)}; top to bottom, "
            f"then left to right) to pick one. Matches: {listed}{more_txt}")


def parse_label_spec(label: str) -> tuple[str, str]:
    """Split a strict (flow) label into (mode, value).

    Bare label  -> ("exact", label.strip())   full text / content-desc, case-sensitive
    exact:X     -> ("exact", X.strip())
    contains:X  -> ("contains", X.strip())    case-sensitive substring
    regex:P     -> ("regex", P)               re.search on text / content-desc
    """
    for prefix in _SPEC_PREFIXES:
        if label.startswith(prefix):
            value = label[len(prefix):]
            mode = prefix[:-1]
            return mode, (value if mode == "regex" else value.strip())
    return "exact", label.strip()


def _spec_matches(mode: str, value: str, candidate: str) -> bool:
    if not candidate:
        return False
    if mode == "exact":
        return candidate == value
    if mode == "contains":
        return value != "" and value in candidate
    return re.search(value, candidate) is not None


def is_editable(node: ET.Element) -> bool:
    """True for text-input widgets (EditText and friends, incl. Compose fields)."""
    cls = node.get("class") or ""
    return any(h in cls for h in _EDITABLE_CLASS_HINTS)


def _candidate_score(node: ET.Element, query: str, kind: str,
                     strict: bool = False) -> Optional[int]:
    """Match priority for a node vs the query. Lower score = better match.

    Legacy (strict=False, used by the tap_text/search tools):
      exact text (0) -> exact content-desc (1) -> exact resource-id (2)
      -> text substring, case-insensitive (3) -> desc substring (4)

    Strict (strict=True, used by flows): only text (0) then content-desc (1),
    matched per parse_label_spec (bare = exact, case-sensitive, trimmed).
    No resource-id and no implicit substring matching.
    """
    txt = (node.get("text") or "").strip()
    desc = (node.get("content-desc") or "").strip()

    if strict:
        mode, value = parse_label_spec(query)
        if kind in ("auto", "text") and _spec_matches(mode, value, txt):
            return 0
        if kind in ("auto", "desc") and _spec_matches(mode, value, desc):
            return 1
        return None

    rid = (node.get("resource-id") or "").split("/")[-1].strip()
    q = query.strip()
    ql = q.lower()

    if kind in ("auto", "text"):
        if txt and txt == q:
            return 0
    if kind in ("auto", "desc"):
        if desc and desc == q:
            return 1
    if kind in ("auto", "rid"):
        if rid and rid == q:
            return 2
    if kind in ("auto", "text"):
        if txt and ql in txt.lower():
            return 3
    if kind in ("auto", "desc"):
        if desc and ql in desc.lower():
            return 4
    return None


def _resolve_once(query: str, kind: str, xml_str: str | None,
                  strict: bool = False, editable_only: bool = False,
                  index: Optional[int] = None) -> ResolvedElement:
    if xml_str is None:
        try:
            xml_str = get_view_xml()
        except DeviceUnreachable:
            raise  # device gone (#44): infrastructure error, not an unreadable screen
        except Exception as exc:
            return ResolvedElement(found=False, label=query, reason=f"tree_error: {exc}",
                                   unreadable=True)
    try:
        root = ET.fromstring(xml_str)
    except Exception as exc:
        return ResolvedElement(found=False, label=query, reason=f"parse_error: {exc}",
                                   unreadable=True)

    best_score: Optional[int] = None
    best_nodes: list[ET.Element] = []
    for node in root.iter():
        if node.tag != "node":
            continue
        if editable_only and not is_editable(node):
            continue
        try:
            score = _candidate_score(node, query, kind, strict)
        except re.error as exc:
            return ResolvedElement(found=False, label=query,
                                   reason=f"invalid_regex: {exc}")
        if score is None:
            continue
        if best_score is None or score < best_score:
            best_score = score
            best_nodes = [node]
        elif score == best_score:
            best_nodes.append(node)

    if not best_nodes:
        return ResolvedElement(found=False, label=query, reason="not_found",
                               tree=xml_str)

    # Resolve each candidate to a tap target (nearest clickable ancestor).
    targets: list[tuple[tuple[int, int, int, int], ET.Element]] = []
    seen_bounds: set[tuple[int, int, int, int]] = set()
    for node in best_nodes:
        target = node
        if not editable_only and node.get("clickable", "") != "true":
            anc = find_clickable_ancestor(node, root)
            if anc is not None:
                target = anc
        try:
            rect = parse_bounds_rect(target.get("bounds", ""))
        except ValueError:
            # Malformed/empty bounds (synthetic or ghost nodes) — skip instead
            # of crashing the whole resolve() with an unhandled ValueError.
            continue
        if rect in seen_bounds:
            continue
        seen_bounds.add(rect)
        targets.append((rect, target))

    if not targets:
        return ResolvedElement(found=False, label=query, reason="no_bounds")

    # Prefer clickable-resolved targets over bare text nodes (e.g. a header
    # title and its button both contain the same label → the button wins).
    clickable_targets = [t for t in targets if t[1].get("clickable", "") == "true"]
    chosen_set = clickable_targets or targets
    # The candidate set `index` counts, in reading order (top to bottom, then left
    # to right). all_matches, matches and ambiguous all describe this set.
    ordered = reading_order(chosen_set)
    entries = _match_entries(query, ordered)

    if index is None:
        rect, node = chosen_set[0]
        ambiguous = len(chosen_set) > 1
    else:
        picked = _pick(ordered, index)
        if picked is None:
            return _out_of_range(query, index, len(chosen_set), entries)
        rect, node = picked
        ambiguous = False

    tiebreak = ""
    if index is None and len(targets) > 1 and len(clickable_targets) == 1:
        tiebreak = (f"label '{query}' matched {len(targets)} elements; chose the only "
                    f"clickable one (bounds [{rect[0]},{rect[1]}][{rect[2]},{rect[3]}])")

    return ResolvedElement(
        tiebreak=tiebreak,
        found=True,
        label=query,
        text=node.get("text") or "",
        desc=node.get("content-desc") or "",
        rid=(node.get("resource-id") or "").split("/")[-1],
        bounds=f"[{rect[0]},{rect[1]}][{rect[2]},{rect[3]}]",
        x=(rect[0] + rect[2]) // 2,
        y=(rect[1] + rect[3]) // 2,
        clickable=node.get("clickable", "") == "true",
        matches=len(chosen_set),
        ambiguous=ambiguous,
        all_matches=entries,
        tree=xml_str if ambiguous else "",
    )


def resolve(query: str, kind: str = "auto", xml_str: str | None = None,
            strict: bool = False, index=None) -> ResolvedElement:
    """Resolve a label to its best tappable element.

    strict=False keeps the legacy tolerant matching (case-insensitive substring
    fallback) for the interactive tools. strict=True is the flow-engine mode:
    exact text/content-desc unless the label carries an explicit contains:/regex:
    prefix (see parse_label_spec).

    index picks one of several matches (see normalize_index); None keeps the
    default behaviour, where several matches are reported as ambiguous.
    """
    return _resolve_once(query, kind, xml_str, strict=strict,
                         index=normalize_index(index))


def _field_result(label: str, node: ET.Element,
                  frect: tuple[int, int, int, int]) -> ResolvedElement:
    return ResolvedElement(
        found=True, label=label,
        text=node.get("text") or "",
        desc=node.get("content-desc") or "",
        rid=(node.get("resource-id") or "").split("/")[-1],
        bounds=f"[{frect[0]},{frect[1]}][{frect[2]},{frect[3]}]",
        x=(frect[0] + frect[2]) // 2, y=(frect[1] + frect[3]) // 2,
        clickable=True, matches=1, ambiguous=False,
    )


def _safe_rect(n: ET.Element):
    try:
        return parse_bounds_rect(n.get("bounds", ""))
    except ValueError:
        return None


def _contained_field(label_node: ET.Element, root: ET.Element,
                     parents: dict) -> list[ET.Element]:
    """The editable field(s) containing a label/placeholder node (empty: none;
    more than one only for an equal-overlap tie, which is ambiguous).

    Compose renders a field's label/placeholder inside the field. In order:
      a) the label is a descendant of an editable node (nearest wins);
      b) the label's bounds lie within an editable node's bounds (sibling
         placeholder; smallest containing field wins); failing that, the label
         overlaps an editable's bounds by >= 50% of the label's area (floating
         label straddling the border): larger overlap wins, a tie is ambiguous;
      c) the label's nearest ancestor that holds any editable descendant has
         exactly one, the container is at most twice the field's area, and no
         other visible text sits in it outside the field (so a screen-wide
         container never adopts a heading).
    """
    anc = parents.get(label_node)
    while anc is not None:
        if is_editable(anc):
            return [anc]
        anc = parents.get(anc)
    lrect = _safe_rect(label_node)
    if lrect is None:
        return []
    best = None
    for n in root.iter():
        if n.tag != "node" or not is_editable(n):
            continue
        r = _safe_rect(n)
        if (r is not None and r[0] <= lrect[0] and r[1] <= lrect[1]
                and r[2] >= lrect[2] and r[3] >= lrect[3]):
            area = (r[2] - r[0]) * (r[3] - r[1])
            if best is None or area < best[0]:
                best = (area, n)
    if best is not None:
        return [best[1]]
    # Floating outlined-field label straddling the top border: partly inside.
    larea = (lrect[2] - lrect[0]) * (lrect[3] - lrect[1])
    if larea > 0:
        ovs: list[tuple[int, ET.Element]] = []
        for n in root.iter():
            if n.tag != "node" or not is_editable(n):
                continue
            r = _safe_rect(n)
            if r is None:
                continue
            w = min(r[2], lrect[2]) - max(r[0], lrect[0])
            h = min(r[3], lrect[3]) - max(r[1], lrect[1])
            if w > 0 and h > 0 and 2 * w * h >= larea:
                ovs.append((w * h, n))
        if ovs:
            top = max(a for a, _ in ovs)
            return [n for a, n in ovs if a == top]
    anc = parents.get(label_node)
    while anc is not None:
        eds = [n for n in anc.iter() if n.tag == "node" and is_editable(n)]
        if eds:
            if len(eds) != 1:
                return []
            arect, erect = _safe_rect(anc), _safe_rect(eds[0])
            if anc.tag != "node" or arect is None or erect is None:
                return []
            # The container must hug the field, not be a screen-wide ancestor.
            if ((arect[2] - arect[0]) * (arect[3] - arect[1])
                    > 2 * (erect[2] - erect[0]) * (erect[3] - erect[1])):
                return []
            inside = set(eds[0].iter())
            for n in anc.iter():
                if (n.tag == "node" and n is not label_node and n not in inside
                        and not is_editable(n)
                        and (n.get("text") or n.get("content-desc"))):
                    return []
            return [eds[0]]
        anc = parents.get(anc)
    return []


def _resolve_text_field_strict(label: str, xml_str: str | None,
                               index: Optional[int] = None) -> ResolvedElement:
    # 0) containment (highest priority): the matching label/placeholder node is
    #    rendered inside an editable field (Compose outlined fields).
    if xml_str is None:
        try:
            xml_str = get_view_xml()
        except Exception as exc:
            return ResolvedElement(found=False, label=label,
                                   reason=f"tree_error: {exc}", unreadable=True)
    try:
        croot = ET.fromstring(xml_str)
    except Exception as exc:
        return ResolvedElement(found=False, label=label,
                               reason=f"parse_error: {exc}", unreadable=True)
    parents = {c: p for p in croot.iter() for c in p}
    try:
        clabels = [n for n in croot.iter()
                   if n.tag == "node" and not is_editable(n)
                   and _candidate_score(n, label, "auto", True) is not None]
    except re.error as exc:
        return ResolvedElement(found=False, label=label,
                               reason=f"invalid_regex: {exc}")
    fields: list[ET.Element] = []
    for ln in clabels:
        for f in _contained_field(ln, croot, parents):
            if f not in fields:
                fields.append(f)
    if fields:
        if index is None:
            if len(fields) > 1:
                pairs = [(_safe_rect(f), f) for f in fields]
                return ResolvedElement(
                    found=False, label=label, matches=len(fields), ambiguous=True,
                    all_matches=_match_entries(label, reading_order(pairs)),
                    reason=f"ambiguous_label ({len(fields)} fields contain a matching label)")
            frect = _safe_rect(fields[0])
            if frect is not None:
                return _field_result(label, fields[0], frect)
        else:
            pairs = [(_safe_rect(f), f) for f in fields]
            ordered = reading_order(pairs)
            picked = _pick(ordered, index)
            if picked is None:
                return _out_of_range(label, index, len(fields),
                                     _match_entries(label, ordered))
            return _field_result(label, picked[1], picked[0])
    # 1) an editable field whose own text/hint/content-desc matches.
    r = _resolve_once(label, "auto", xml_str, strict=True, editable_only=True,
                      index=index)
    if (r.found or r.unreadable or r.out_of_range or r.ambiguous
            or r.reason.startswith("invalid_regex")):
        return r
    # 2) a non-editable label node, then the nearest editable field below it.
    if xml_str is None:
        try:
            xml_str = get_view_xml()
        except DeviceUnreachable:
            raise  # device gone (#44): infrastructure error, not an unreadable screen
        except Exception as exc:
            return ResolvedElement(found=False, label=label,
                                   reason=f"tree_error: {exc}", unreadable=True)
    try:
        root = ET.fromstring(xml_str)
    except Exception as exc:
        return ResolvedElement(found=False, label=label,
                               reason=f"parse_error: {exc}", unreadable=True)
    labels = [n for n in root.iter()
              if n.tag == "node" and not is_editable(n)
              and _candidate_score(n, label, "auto", True) is not None]
    if not labels:
        return r
    if index is None:
        if len(labels) > 1:
            pairs = [(_safe_rect(n), n) for n in labels]
            return ResolvedElement(
                found=False, label=label, matches=len(labels), ambiguous=True,
                all_matches=_match_entries(label, reading_order(pairs)),
                reason=f"ambiguous_label ({len(labels)} labels match)")
        label_node = labels[0]
    else:
        ordered = reading_order([(_safe_rect(n), n) for n in labels])
        picked = _pick(ordered, index)
        if picked is None:
            return _out_of_range(label, index, len(labels),
                                 _match_entries(label, ordered))
        label_node = picked[1]
    try:
        rect = parse_bounds_rect(label_node.get("bounds", ""))
    except ValueError:
        return r

    def _rect(n):
        try:
            return parse_bounds_rect(n.get("bounds", ""))
        except ValueError:
            return None

    def _blocked(cand_node, frect, between) -> bool:
        """Another text label or editable node lies in the label->field gap."""
        for n in root.iter():
            if n.tag != "node" or n is label_node or n is cand_node:
                continue
            if not (n.get("text") or n.get("content-desc") or is_editable(n)):
                continue
            nr = _rect(n)
            if nr is not None and between(nr):
                return True
        return False

    # A field belongs to the label only if it sits directly below it (gap up to
    # one field-height, horizontal overlap) or directly beside it on the same
    # row (field to the right, gap up to one field-height), with no other text
    # or editable node in between. Otherwise the label has no field.
    best = None
    for node in root.iter():
        if node.tag != "node" or not is_editable(node):
            continue
        frect = _rect(node)
        if frect is None:
            continue
        fh = max(frect[3] - frect[1], 1)
        below = (frect[1] >= rect[3] - 10 and frect[1] - rect[3] <= fh
                 and not (frect[2] < rect[0] or frect[0] > rect[2]))
        beside = (frect[0] >= rect[2] - 10 and frect[0] - rect[2] <= fh
                  and min(frect[3], rect[3]) - max(frect[1], rect[1])
                  >= 0.5 * min(frect[3] - frect[1], rect[3] - rect[1]))
        if below and not _blocked(node, frect, lambda nr: (
                nr[1] >= rect[3] - 10 and nr[3] <= frect[1] + 10
                and not (nr[2] < min(rect[0], frect[0]) or nr[0] > max(rect[2], frect[2])))):
            dist = frect[1] - rect[3]
        elif beside and not _blocked(node, frect, lambda nr: (
                nr[0] >= rect[2] - 10 and nr[2] <= frect[0] + 10
                and nr[1] < frect[3] and nr[3] > frect[1])):
            dist = frect[0] - rect[2]
        else:
            continue
        if best is None or dist < best[2]:
            best = (frect, node, dist)
    if best is None:
        return ResolvedElement(found=False, label=label,
                               reason=f"no editable field for label '{label}'")
    frect, node = best[0], best[1]
    return ResolvedElement(
        found=True, label=label,
        text=node.get("text") or "",
        desc=node.get("content-desc") or "",
        rid=(node.get("resource-id") or "").split("/")[-1],
        bounds=f"[{frect[0]},{frect[1]}][{frect[2]},{frect[3]}]",
        x=(frect[0] + frect[2]) // 2, y=(frect[1] + frect[3]) // 2,
        clickable=True, matches=1, ambiguous=False,
    )


def resolve_text_field(label: str, xml_str: str | None = None,
                       strict: bool = False, index=None) -> ResolvedElement:
    """Resolve an EditText field by its own text/placeholder, or by a nearby
    label above it.

    Falls back to scanning for an EditText directly below the matched label's
    horizontal span — handles forms where the label is a separate TextView.

    strict=True (flows): exact/explicit matching per parse_label_spec and the
    target must be an editable field (a same-text heading is never typed into).

    index picks one of several matches at whichever stage finds candidates; it
    never falls through to another stage when it is out of range.
    """
    index = normalize_index(index)
    if strict:
        return _resolve_text_field_strict(label, xml_str, index)
    r = resolve(label, "auto", xml_str, index=index)
    if r.found or r.out_of_range:
        return r
    # No direct hit: look for a TextView label, then the EditText below it.
    xml = xml_str or get_view_xml()
    try:
        root = ET.fromstring(xml)
    except Exception:
        return r
    label_node = None
    if index is None:
        for node in root.iter():
            if node.tag != "node":
                continue
            t = (node.get("text") or "").strip()
            if t and label.lower() in t.lower():
                label_node = node
                break
    else:
        matching = [(_safe_rect(n), n) for n in root.iter()
                    if n.tag == "node" and (n.get("text") or "").strip()
                    and label.lower() in (n.get("text") or "").strip().lower()]
        if matching:
            ordered = reading_order(matching)
            picked = _pick(ordered, index)
            if picked is None:
                return _out_of_range(label, index, len(ordered),
                                     _match_entries(label, ordered))
            label_node = picked[1]
    if label_node is None:
        return r
    rect = parse_bounds_rect(label_node.get("bounds", ""))
    if rect is None:
        return r
    for node in root.iter():
        if node.tag != "node":
            continue
        if "EditText" not in (node.get("class") or ""):
            continue
        frect = parse_bounds_rect(node.get("bounds", ""))
        if frect is None:
            continue
        # Field starts below the label and overlaps its horizontal span
        if frect[1] >= rect[3] - 10 and not (frect[2] < rect[0] or frect[0] > rect[2]):
            return ResolvedElement(
                found=True, label=label,
                text=node.get("text") or "",
                desc=node.get("content-desc") or "",
                rid=(node.get("resource-id") or "").split("/")[-1],
                bounds=f"[{frect[0]},{frect[1]}][{frect[2]},{frect[3]}]",
                x=(frect[0] + frect[2]) // 2, y=(frect[1] + frect[3]) // 2,
                clickable=True, matches=1, ambiguous=False,
            )
    return r
