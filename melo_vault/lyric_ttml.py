from xml.dom import Node, minidom
from xml.parsers import expat

_XML = "http://www.w3.org/XML/1998/namespace"
_XMLNS = "http://www.w3.org/2000/xmlns/"
_TRACK = {
    "x-translation": "translation",
    "x-roman": "transliteration",
    "x-romanization": "transliteration",
    "x-transliteration": "transliteration",
    "x-pronunciation": "transliteration",
}


def _reject_doctype(*_):
    raise ValueError("TTML document types are not allowed")


def _parse(raw: bytes) -> minidom.Document:
    depth = 0

    def start(*_):
        nonlocal depth
        depth += 1
        if depth > 128:
            raise ValueError("TTML nesting exceeds 128 elements")

    def end(_):
        nonlocal depth
        depth -= 1

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = _reject_doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(raw, True)
        return minidom.parseString(raw)
    except (expat.ExpatError, LookupError) as exc:
        raise ValueError("Invalid TTML XML") from exc


def _elements(node):
    return (child for child in node.childNodes if child.nodeType == Node.ELEMENT_NODE)


def _descendants(node, name):
    return (child for child in node.getElementsByTagName("*") if child.localName == name)


def _attribute(node, name):
    for attr in node.attributes.values():
        if attr.localName.lower() == name:
            return attr.value.strip()
    return ""


def _language(node, *, inherit=False):
    while node.nodeType == Node.ELEMENT_NODE:
        if node.hasAttributeNS(_XML, "lang") or _attribute(node, "lang"):
            return _attribute(node, "lang").lower() or "xxx"
        if not inherit:
            break
        node = node.parentNode
    return "xxx"


def _annotations(node):
    for child in _elements(node):
        if child.localName == "span":
            for role in _attribute(child, "role").lower().split():
                if role in _TRACK:
                    yield child, _TRACK[role]
                    break
            else:
                yield from _annotations(child)
        else:
            yield from _annotations(child)


def _append(parent, name):
    qualified = f"{parent.prefix}:{name}" if parent.prefix else name
    child = parent.ownerDocument.createElementNS(parent.namespaceURI, qualified)
    parent.appendChild(child)
    return child


def _move_annotation(span, entry, root):
    bindings = {}
    timed = []
    has_span_timing = any(
        _attribute(element, name)
        for element in (span, *_descendants(span, "span"))
        for name in ("begin", "end", "dur")
    )
    ancestor = span.parentNode
    while ancestor.nodeType == Node.ELEMENT_NODE:
        for attr in ancestor.attributes.values():
            if attr.namespaceURI == _XMLNS or (attr.namespaceURI == _XML and attr.localName == "space"):
                bindings.setdefault(attr.name, attr)
        if has_span_timing and ancestor is not root:
            timing = {name: _attribute(ancestor, name) for name in ("begin", "end", "dur")}
            if any(timing.values()):
                timed.append(timing)
        ancestor = ancestor.parentNode

    for name, attr in bindings.items():
        if not span.hasAttribute(name):
            span.setAttributeNS(attr.namespaceURI, name, attr.value)
    if not span.hasAttribute("xmlns"):
        span.setAttributeNS(_XMLNS, "xmlns", "")

    for timing in reversed(timed):
        entry = _append(entry, "span")
        for name, value in timing.items():
            if value:
                entry.setAttribute(name, value)
    entry.appendChild(span)


def normalize_amll(raw: bytes) -> bytes:
    """Move inline tracks to keyed TTML metadata. Raise ValueError for unsafe or invalid XML."""
    document = _parse(raw)
    root = document.documentElement
    if root.localName != "tt":
        raise ValueError("Expected a TTML document")
    body = next((node for node in _elements(root) if node.localName == "body"), None)
    if body is None:
        return raw
    paragraphs = list(_descendants(body, "p"))
    annotations = [(line, list(_annotations(line))) for line in paragraphs]
    if not any(spans for _, spans in annotations):
        return raw

    head = next((node for node in _elements(root) if node.localName == "head"), None)
    if head is None:
        head = _append(root, "head")
        root.insertBefore(head, body)
    metadata = next((node for node in _elements(head) if node.localName == "metadata"), None)
    if metadata is None:
        metadata = _append(head, "metadata")

    existing = {
        (kind, _language(track, inherit=True), _attribute(entry, "for"))
        for kind in set(_TRACK.values())
        for track in _descendants(head, kind)
        for entry in _elements(track)
        if entry.localName == "text"
    }
    reserved = {_attribute(line, "key") for line in paragraphs}
    reserved.update(_attribute(entry, "for") for entry in _descendants(head, "text"))
    seen_keys = set()
    tracks = {}
    entries = {}
    for position, (line, spans) in enumerate(annotations, start=1):
        key = _attribute(line, "key")
        duplicate = key in seen_keys
        seen_keys.add(key)
        if not spans:
            continue
        if not key or duplicate:
            key = f"melo-{position}"
            while key in reserved:
                key += "-"
            reserved.add(key)
            key_attr = next((attr for attr in line.attributes.values() if attr.localName.lower() == "key"), None)
            if key_attr is None:
                line.setAttribute("key", key)
            else:
                key_attr.value = key
        for span, kind in spans:
            lang = _language(span)
            address = kind, lang, key
            if address in existing:
                span.parentNode.removeChild(span)
                continue
            if (kind, lang) not in tracks:
                track = _append(metadata, kind)
                track.setAttributeNS(_XML, "xml:lang", lang)
                tracks[kind, lang] = track
            if address not in entries:
                entry = _append(tracks[kind, lang], "text")
                entry.setAttribute("for", key)
                entries[address] = entry
            _move_annotation(span, entries[address], root)

    return document.toxml(encoding="utf-8")
