"""JSON formatting for the cell-value popup — display-only, never lossy.

Everything works on the value's own tokens: strings, numbers and literals
are copied verbatim (``1.10`` stays ``1.10``, ``\\u00e9`` stays ``\\u00e9``,
key order and duplicate keys are kept); only whitespace between tokens is
re-flowed.

Nested JSON stored *inside* a string (``"mobileNo":"{\\"isEncrypted\\":..}"``)
is expanded into a real nested object for reading. Saving an edited
document re-encodes each such value back into a string. That mapping is
only done when it is certain; otherwise NestedMappingError is raised and
nothing is guessed, because a wrong guess would silently change stored data.
"""
import json

_WS = " \t\r\n"                 # JSON's own whitespace (not NBSP etc.)
MAX_FORMAT_CHARS = 2_000_000    # bigger values are shown raw (UI thread)


class NestedMappingError(ValueError):
    """An edited document can't be mapped back onto the stored shape."""


def _strip(text: str) -> str:
    return text.strip(_WS)


def _is_json_container(text: str) -> bool:
    stripped = _strip(text)
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        return isinstance(json.loads(stripped), (dict, list))
    except (ValueError, RecursionError):
        return False


def _tokens(text: str):
    """Tokens of already-validated JSON text, whitespace dropped. Strings
    come out whole (quotes and escapes included); runs of other
    non-structural characters (numbers, true/false/null) come out whole."""
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in _WS:
            i += 1
        elif ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            yield text[i:j + 1]
            i = j + 1
        elif ch in "{}[],:":
            yield ch
            i += 1
        else:
            j = i
            while j < n and text[j] not in _WS and text[j] not in '{}[],:"':
                j += 1
            yield text[i:j]
            i = j


# ── token tree ────────────────────────────────────────────────────────────

class _Raw(str):
    """A scalar (string, number, literal) as its verbatim source token."""


class _Obj(list):
    """Object: ordered [(raw_key_token, node)] — keeps order and duplicates."""


class _Arr(list):
    """Array: [node]."""


class _Nested:
    """A string value holding JSON, expanded for display."""
    __slots__ = ("tree", "raw", "inner_compact", "inner_min")

    def __init__(self, tree, raw, inner_compact, inner_min):
        self.tree, self.raw = tree, raw
        self.inner_compact, self.inner_min = inner_compact, inner_min


def _parse(toks, i=0):
    tok = toks[i]
    if tok == "{":
        node, i = _Obj(), i + 1
        if toks[i] == "}":
            return node, i + 1
        while True:
            key = toks[i]
            value, i = _parse(toks, i + 2)          # skip the ':'
            node.append((key, value))
            i += 1                                   # past ',' or '}'
            if toks[i - 1] == "}":
                return node, i
    if tok == "[":
        node, i = _Arr(), i + 1
        if toks[i] == "]":
            return node, i + 1
        while True:
            value, i = _parse(toks, i)
            node.append(value)
            i += 1                                   # past ',' or ']'
            if toks[i - 1] == "]":
                return node, i
    return _Raw(tok), i + 1


def _tree(text: str):
    return _parse(list(_tokens(text)))[0]


def _dump(node, indent=None, depth=0, compact=True):
    if isinstance(node, _Raw):
        return str(node)
    if isinstance(node, _Nested):
        return _dump(node.tree, indent, depth, compact)
    is_obj = isinstance(node, _Obj)
    open_, close = ("{", "}") if is_obj else ("[", "]")
    if not node:
        return open_ + close
    colon = ":" if compact and indent is None else ": "
    if is_obj:
        parts = [k + colon + _dump(v, indent, depth + 1, compact) for k, v in node]
    else:
        parts = [_dump(v, indent, depth + 1, compact) for v in node]
    if indent is None:
        return open_ + ("," if compact else ", ").join(parts) + close
    pad, inner = " " * (indent * depth), " " * (indent * (depth + 1))
    return open_ + "\n" + ",\n".join(inner + p for p in parts) + "\n" + pad + close


def pretty_json(text: str, indent: int = 2):
    """*text* indented for reading if it is a JSON object or array, else
    None (scalars, invalid JSON and plain text are left alone)."""
    if not _is_json_container(text):
        return None
    return _dump(_tree(text), indent=indent)


def minify_json(text: str):
    """*text* with all inter-token whitespace removed if it is a JSON object
    or array, else None."""
    if not _is_json_container(text):
        return None
    return "".join(_tokens(text))


# ── nested JSON stored in strings ─────────────────────────────────────────

def _nested_from(raw: _Raw):
    if not raw.startswith('"'):
        return None
    value = json.loads(raw)
    if len(value) > MAX_FORMAT_CHARS or any("\ud800" <= c <= "\udfff" for c in value):
        return None                                  # lone surrogates: leave as-is
    if not _is_json_container(value):
        return None
    inner_min = minify_json(value)
    return _Nested(_tree(value), raw, inner_min == value, inner_min)


def _expand(node, path, found):
    """Expand JSON-in-string values under *node* in place, recording
    (path, _Nested) outer-before-inner. A path step is (key, None) for an
    object member or (index, array_length) for an array element. Members of
    a key that appears more than once in its object are never expanded (nor
    anything beneath them): their path would be ambiguous."""
    if isinstance(node, _Obj):
        keys = [json.loads(k) for k, _ in node]
        for i, (k, v) in enumerate(node):
            if keys.count(keys[i]) == 1:
                node[i] = (k, _expand_value(v, path + ((keys[i], None),), found))
    elif isinstance(node, _Arr):
        for i, v in enumerate(node):
            node[i] = _expand_value(v, path + ((i, len(node)),), found)
    return node


def _expand_value(value, path, found):
    if isinstance(value, _Raw):
        nested = _nested_from(value)
        if nested is None:
            return value
        found.append((path, nested))
        _expand(nested.tree, path, found)
        return nested
    return _expand(value, path, found)


def _locate(tree, path):
    """(container, slot) for *path* in an edited tree, or NestedMappingError
    if the shape along the path no longer matches what was displayed."""
    node = tree
    for depth, (step, length) in enumerate(path):
        if length is None:
            if not isinstance(node, _Obj):
                raise NestedMappingError(step)
            slots = [i for i, (k, _v) in enumerate(node) if json.loads(k) == step]
            if len(slots) != 1:
                raise NestedMappingError(step)
            slot, child = slots[0], node[slots[0]][1]
        else:
            if not isinstance(node, _Arr) or len(node) != length:
                raise NestedMappingError(step)
            slot, child = step, node[step]
        if depth == len(path) - 1:
            return node, slot
        node = child
    raise NestedMappingError("empty path")


def nested_names(nested) -> list:
    """Display names (last key / [index]) of the expanded values."""
    names = []
    for path, _info in nested:
        step, length = path[-1]
        name = str(step) if length is None else f"[{step}]"
        if name not in names:
            names.append(name)
    return names


def format_for_display(text: str, indent: int = 2, expand_nested: bool = True):
    """(display_text, nested) for the popup, or None if *text* is not a
    JSON object/array (or is too large to format on the UI thread).
    *nested* lists the string values expanded into objects; pass it back
    to restore_from_display."""
    if len(text) > MAX_FORMAT_CHARS or not _is_json_container(text):
        return None
    tree = _tree(text)
    nested = []
    if expand_nested:
        _expand(tree, (), nested)
    return _dump(tree, indent=indent), nested


def restore_from_display(edited: str, original: str, nested):
    """Text to store after the user edited the popup's display text.

    - Invalid JSON is returned as typed (the user's text is never dropped).
    - Each expanded value is re-encoded into a JSON string — its original
      token verbatim if its contents are unchanged.
    - A compact stored value is saved compact (surrounding whitespace kept);
      otherwise the user's text is kept as typed when nothing was expanded.

    Raises NestedMappingError if an expanded value can't be located with
    certainty (its key renamed/removed/duplicated, or an array on its path
    resized), or is no longer an object/array."""
    stripped = _strip(original)
    lead = original[:len(original) - len(original.lstrip(_WS))]
    trail = original[len(original.rstrip(_WS)):]
    was_compact = minify_json(stripped) == stripped
    if not _is_json_container(edited):
        return edited
    tree = _tree(edited)
    for path, info in reversed(nested):              # inner values first
        container, slot = _locate(tree, path)
        value = container[slot][1] if isinstance(container, _Obj) else container[slot]
        if not isinstance(value, (_Obj, _Arr)):
            raise NestedMappingError(path[-1][0])
        compact = _dump(value)
        if compact == info.inner_min:
            raw = info.raw
        else:
            raw = json.dumps(compact if info.inner_compact else _dump(value, compact=False),
                             ensure_ascii=False)
        if isinstance(container, _Obj):
            container[slot] = (container[slot][0], _Raw(raw))
        else:
            container[slot] = _Raw(raw)
    if was_compact:
        return lead + _dump(tree) + trail
    return _dump(tree, indent=2) if nested else edited
