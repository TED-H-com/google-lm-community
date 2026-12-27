"""Parse document XML without network access, DTD loading or entity substitution."""

from lxml.etree import XMLParser, _Element, fromstring


def parse_xml(data: bytes) -> _Element:
    root = fromstring(
        data, parser=XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    )
    if root.getroottree().docinfo.doctype:
        raise ValueError("Document type declarations are not supported")
    return root
