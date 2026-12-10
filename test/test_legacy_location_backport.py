"""Locations without an equivalent on a native SBOL 3 SubComponent."""

import pytest
from rdflib import BNode, Literal, URIRef

from sbol_utilities.convert import downgrade, upgrade
from sbol_utilities.convert.terms import BP, XSD_STRING, canonical_nt_line
from sbol_utilities.convert.values import canonical_sbol2_literal
from sbol_utilities.rdf_io import load_graph, to_sbol3_document
from sbol_utilities.validation import ValidationConfig, validate_sbol3

LOCATION = URIRef("https://example.org/owner/annotation/location")
XSD_INTEGER = "http://www.w3.org/2001/XMLSchema#integer"


def source_graph(location: str):
    """An SBOL 2 document whose one SequenceAnnotation references a Component and has the given location."""
    return load_graph(
        f"""
        @prefix s2: <http://sbols.org/v2#> .
        @prefix ex: <https://example.org/> .
        ex:owner a s2:ComponentDefinition ; s2:displayId "owner" ;
            s2:type <http://www.biopax.org/release/biopax-level3.owl#DnaRegion> ;
            s2:component <https://example.org/owner/child> ;
            s2:sequenceAnnotation <https://example.org/owner/annotation> ;
            s2:sequence ex:sequence .
        <https://example.org/owner/child> a s2:Component ; s2:displayId "child" ;
            s2:definition ex:part .
        <https://example.org/owner/annotation> a s2:SequenceAnnotation ;
            s2:displayId "annotation" ; s2:component <https://example.org/owner/child> ;
            s2:location <https://example.org/owner/annotation/location> .
        <https://example.org/owner/annotation/location> a {location} ;
            s2:displayId "location" .
        ex:sequence a s2:Sequence ; s2:displayId "sequence" ;
            s2:encoding <http://www.chem.qmul.ac.uk/iubmb/misc/naseq.html> ;
            s2:elements "N" .
    """,
        "turtle",
    )


def canonical(triples):
    """Triples with each literal retyped to the datatype the SBOL 2 model gives its property."""
    return {(s, p, canonical_sbol2_literal(str(p), o) if isinstance(o, Literal) else o) for s, p, o in triples}


@pytest.mark.parametrize(
    "location",
    ("s2:GenericLocation", 's2:Range ; s2:start "2" ; s2:end "3"'),
)
def test_optional_subcomponent_location_round_trips(location):
    source = source_graph(location)
    restored_document = to_sbol3_document(upgrade(source).graph)
    converted = restored_document.graph()
    report = validate_sbol3(converted, ValidationConfig(complete=False, best_practice=False))
    assert report.is_valid, str(report)
    round_trip = downgrade(converted).graph
    assert canonical(source.triples((LOCATION, None, None))).issubset(round_trip)
    assert canonical(source.triples((None, None, LOCATION))).issubset(round_trip)


def test_backport_text_matches_sbol_rs():
    """The stored text is the one sbol-rs writes for the same input: canonical literals, sorted, escaped lines."""
    source = source_graph('s2:Range ; s2:start "2" ; s2:end "3" ; s2:name "tab\\there \\"quoted\\""')
    (text,) = upgrade(source).graph.objects(None, URIRef(BP.sbol2OriginalLocationRdf))
    location = "<https://example.org/owner/annotation/location>"
    annotation = "<https://example.org/owner/annotation>"
    s2 = "http://sbols.org/v2#"
    rdf_type = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"
    assert str(text).split("\n") == [
        f'{location} <{s2}displayId> "location" .',
        f'{location} <{s2}end> "3"^^<{XSD_INTEGER}> .',
        f'{location} <{s2}name> "tab\\there \\"quoted\\"" .',
        f'{location} <{s2}start> "2"^^<{XSD_INTEGER}> .',
        f"{location} {rdf_type} <{s2}Range> .",
        f"{annotation} <{s2}component> <https://example.org/owner/child> .",
        f'{annotation} <{s2}displayId> "annotation" .',
        f"{annotation} <{s2}location> {location} .",
        f"{annotation} {rdf_type} <{s2}SequenceAnnotation> .",
        f"<https://example.org/owner> <{s2}sequenceAnnotation> {annotation} .",
    ]


@pytest.mark.parametrize(
    "value, written",
    (
        (Literal("plain"), '"plain"'),
        (Literal("typed", datatype=XSD_STRING), '"typed"'),
        (Literal("3", datatype=XSD_INTEGER), f'"3"^^<{XSD_INTEGER}>'),
        (Literal("hallo", lang="de"), '"hallo"@de'),
        (Literal('a\\b"c\nd\re\tf'), '"a\\\\b\\"c\\nd\\re\\tf"'),
        (Literal("bell\x07 del\x7f é"), '"bell\\u0007 del\\u007F é"'),
        ("https://example.org/o", "<https://example.org/o>"),
        (BNode("b0"), "_:b0"),
    ),
)
def test_canonical_nt_line(value, written):
    assert canonical_nt_line(("https://example.org/s", "https://example.org/p", value)) == (
        f"<https://example.org/s> <https://example.org/p> {written} ."
    )
