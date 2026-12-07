"""Locations without an equivalent on a native SBOL 3 SubComponent."""

import pytest
from rdflib import URIRef

from sbol_utilities.convert import downgrade, upgrade
from sbol_utilities.rdf_io import load_graph, to_sbol3_document
from sbol_utilities.validation import ValidationConfig, validate_sbol3


@pytest.mark.parametrize(
    "location",
    ("s2:GenericLocation", 's2:Range ; s2:start "2" ; s2:end "3"'),
)
def test_optional_subcomponent_location_round_trips(location):
    source = load_graph(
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
    restored_document = to_sbol3_document(upgrade(source).graph)
    converted = restored_document.graph()
    report = validate_sbol3(converted, ValidationConfig(complete=False, best_practice=False))
    assert report.is_valid, str(report)
    round_trip = downgrade(converted).graph
    subject = URIRef("https://example.org/owner/annotation/location")
    assert set(source.triples((subject, None, None))).issubset(round_trip)
    assert set(source.triples((None, None, subject))).issubset(round_trip)
