"""SBOL 2 -> SBOL 3 conversion.

The upgrade rewrites the SBOL 2 graph triple by triple, making the same decisions as the SynBioDex/SBOL-Converter
reference and sbol-rs:

* identities move their version segment in front of the displayId (see :mod:`sbol_utilities.convert.identity`);
* classes, predicates, and enumerated values take their SBOL 3 names, and ontology terms their SBOL 3 spelling;
* a SequenceAnnotation that references a Component collapses onto the SubComponent, which takes over its Locations;
* each MapsTo becomes a ComponentReference plus a Constraint, and FunctionalComponent directions an Interface;
* a Location with no inferable Sequence gets a synthesized empty one, so every SBOL 3 Location has a Sequence;
* SBOL 2 detail with no SBOL 3 home is recorded under ``https://sbols.org/backport/2_3#`` so a later downgrade can
  rebuild the SBOL 2 shape.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import count

from rdflib import Literal

from sbol_utilities.convert import uri
from sbol_utilities.convert.identity import IdentityMap
from sbol_utilities.convert.report import ConversionReport, ConversionResult, WarningKind
from sbol_utilities.convert.terms import (
    BP,
    EDAM_IUPAC_DNA_RNA,
    OM_NS,
    OM_TOP_LEVELS,
    PROV_ACTIVITY,
    PROV_AGENT,
    PROV_NS,
    PROV_PLAN,
    RDF_TYPE,
    S2,
    S3,
    SBO_FUNCTIONAL_ENTITY,
    XSD_BOOLEAN,
    Term,
    Triple,
    build_graph,
    canonical_nt_line,
    graph_triples,
    is_iri,
    plain,
)
from sbol_utilities.convert.values import (
    BIOPAX_TO_SBO,
    DCTERMS_TO_SBOL3,
    UPGRADE_CLASSES,
    UPGRADE_PREDICATES,
    canonical_sbol2_literal,
    upgrade_value,
)
from sbol_utilities.rdf_io import GraphSource, load_graph


@dataclass
class UpgradeOptions:
    """Configuration for :func:`upgrade`."""

    #: hasNamespace for top-level objects whose namespace cannot be derived from the input
    default_namespace: str | None = None
    #: write https://sbols.org/backport/2_3# annotations so a later downgrade can rebuild the SBOL 2 shape
    preserve_backport: bool = True
    #: URI prefixes; a top-level whose SBOL 2 identity starts with one takes it (minus a trailing ``/``) as its
    #: hasNamespace, in preference to the derived namespace
    namespaces: list[str] | None = None


def upgrade(source: GraphSource, options: UpgradeOptions | None = None, fmt: str | None = None) -> ConversionResult:
    """Convert an SBOL 2 document to SBOL 3.

    :param source: an rdflib Graph, path, RDF text, or sbol2.Document holding SBOL 2
    :param options: conversion options
    :param fmt: RDF format of a path or text source, when it can't be inferred
    :return: the SBOL 3 graph and a report of non-fatal issues
    :raises ValueError: when the input carries triples but nothing that marks it as SBOL 2
    """
    triples = [(s, p, canonical_literal(p, o)) for s, p, o in graph_triples(load_graph(source, fmt))]
    report = ConversionReport("upgrade", input_triples=len(triples))
    output = Upgrader(triples, options or UpgradeOptions(), report).run()
    graph = build_graph(output)
    report.output_triples = len(graph)
    return ConversionResult(graph, report)


def canonical_literal(predicate: str, term: Term) -> Term:
    """A literal in the lexical form SBOL 2 gives its property; any other term unchanged."""
    return canonical_sbol2_literal(predicate, term) if isinstance(term, Literal) else term


#: classes the upgrade recognizes: those above plus MapsTo, which decomposes into other objects
KNOWN_CLASSES = frozenset(UPGRADE_CLASSES) | {S2.MapsTo}

PROV_TOP_LEVELS = frozenset({PROV_ACTIVITY, PROV_AGENT, PROV_PLAN})

#: top-level classes of the vocabularies SBOL extends
EXTENSION_TOP_LEVELS = PROV_TOP_LEVELS | OM_TOP_LEVELS

TOP_LEVEL_CLASSES = (
    frozenset(
        S2.base + name
        for name in (
            "ComponentDefinition ModuleDefinition Sequence Model Collection Implementation Attachment Experiment "
            "ExperimentalData CombinatorialDerivation"
        ).split()
    )
    | EXTENSION_TOP_LEVELS
)

#: SBOL 2 predicates through which a parent owns a child, as the engine tracks ownership
OWNING_PREDICATES = frozenset(
    S2.base + name
    for name in "sequenceAnnotation location component functionalComponent module interaction participation mapsTo "
    "variableComponent".split()
)

DIRECTIONS = {S2.base + "in": "input", S2.out: "output", S2.inout: "nondirectional"}


def type_precedence(type_iri: str) -> int:
    """How strongly an rdf:type decides a subject's class: data-model classes, then SBOL 2 terms, then others."""
    if type_iri in KNOWN_CLASSES or type_iri in EXTENSION_TOP_LEVELS:
        return 2
    return 1 if type_iri.startswith(S2.base) else 0


@dataclass
class MapsToParts:
    """The properties of one SBOL 2 MapsTo."""

    local: str | None = None
    remote: str | None = None
    refinement: str | None = None
    display_id: str | None = None


class Upgrader:
    """One SBOL 2 -> SBOL 3 conversion run."""

    def __init__(self, triples: list[Triple], options: UpgradeOptions, report: ConversionReport):
        self.triples = triples
        self.options = options
        self.report = report
        self.identity = IdentityMap(triples)
        self.out: list[Triple] = []
        #: original subject IRI -> its SBOL 2 (or PROV/OM top-level) class
        self.typed: dict[str, str] = {}
        #: CD (or Location) IRI -> the Sequences it references via sbol2:sequence
        self.cd_sequences: dict[str, list[str]] = defaultdict(list)
        self.location_to_sa: dict[str, str] = {}
        self.sa_to_cd: dict[str, str] = {}
        #: SequenceAnnotation -> the Component it references; such an SA collapses onto that SubComponent
        self.sa_to_subcomponent: dict[str, str] = {}
        self.display_ids: dict[str, str] = {}
        self.owned_by: dict[str, str] = {}
        self.mapstos: dict[str, MapsToParts] = {}
        #: FunctionalComponent (or public Component) -> SBOL 3 Interface slot
        self.fc_directions: dict[str, str] = {}
        #: every SBOL 3 IRI in use, so synthesized IRIs never land on an existing subject
        self.used_iris: set[str] = set()
        self.location_display_id_overrides: dict[str, str] = {}
        #: canonical IRI -> original IRI of custom-typed (GenericTopLevel) subjects
        self.generic_top_levels: dict[str, str] = {}
        #: subjects with SBOL 2 identity properties and only classes from other vocabularies (PROV, OM, custom)
        self.extension_objects: set[str] = set()
        #: subjects with a persistentIdentity or displayId
        self.sbol2_identified: set[str] = set()
        #: subjects with a type in the SBOL 2, PROV, or OM namespace, and subjects with a type in any other
        self.recognized_typed: set[str] = set()
        self.custom_typed: set[str] = set()

    def run(self) -> list[Triple]:
        """Convert the input, returning the SBOL 3 triples."""
        self.preflight()
        for triple in self.triples:
            self.handle(triple)
        self.emit_namespaces()
        self.emit_extension_markers()
        self.infer_location_sequences()
        self.preserve_unrepresentable_locations()
        self.decompose_mapstos()
        self.synthesize_interfaces()
        return self.out

    # Preflight

    def preflight(self) -> None:
        """Read the whole input once, so each triple can then be converted knowing its subject's class and place."""
        self.claim_identities()
        self.index_document()
        self.find_extension_objects()
        self.collapse_annotations()
        self.index_interfaces()
        self.index_mapstos()

    def claim_identities(self) -> None:
        """Reserve the SBOL 3 identity of every subject, warning where several subjects share one."""
        sources: dict[str, list[str]] = defaultdict(list)
        for subject in sorted({s for s, _, _ in self.triples if is_iri(s)}):
            canonical = self.identity.rewrite(subject)
            self.used_iris.add(canonical)
            sources[canonical].append(subject)
        for canonical, merged in sorted(sources.items()):
            if len(merged) > 1:
                self.report.warn(
                    WarningKind.IDENTITY_COLLISION,
                    canonical,
                    f"{len(merged)} SBOL 2 subjects merge into one: {', '.join(merged)}",
                )

    def index_document(self) -> None:
        """Record each subject's class, displayId, Sequences, and owner.

        :raises ValueError: when the input has triples but neither an SBOL 2 predicate nor a recognized type
        """
        saw_sbol2_predicate = False
        for s, p, o in self.triples:
            if p.startswith(S2.base):
                saw_sbol2_predicate = True
                if p in (S2.persistentIdentity, S2.displayId) and is_iri(s):
                    self.sbol2_identified.add(s)
            if p == RDF_TYPE:
                if is_iri(o) and is_iri(s):
                    self.record_type(s, o)
                continue
            if not is_iri(s):
                continue
            if p == S2.displayId and isinstance(o, Literal):
                self.display_ids.setdefault(s, str(o))
            if not is_iri(o):
                continue
            if p == S2.sequence:
                self.cd_sequences[s].append(o)
            elif p == S2.sequenceAnnotation:
                self.sa_to_cd[o] = s
            elif p == S2.location:
                self.location_to_sa[o] = s
            if p in OWNING_PREDICATES:
                self.owned_by[o] = s
        if self.triples and not saw_sbol2_predicate and not self.recognized_typed:
            raise ValueError("input contains no SBOL 2 typed subjects or properties; nothing to upgrade")

    def record_type(self, subject: str, type_iri: str) -> None:
        """Note one rdf:type of a subject, keeping as its class the type of highest precedence."""
        if type_iri.startswith((S2.base, PROV_NS, OM_NS)):
            self.recognized_typed.add(subject)
        else:
            self.custom_typed.add(subject)
        if type_iri.startswith(S2.base) or type_iri in EXTENSION_TOP_LEVELS:
            existing = self.typed.get(subject)
            if existing is None or type_precedence(type_iri) > type_precedence(existing):
                self.typed[subject] = type_iri

    def find_extension_objects(self) -> None:
        """Find the objects of other vocabularies' classes that the SBOL 3 data model must place.

        A custom-typed subject with SBOL 2 identity properties and no recognized type is a GenericTopLevel. SBOL 3
        has no such class, so it keeps its custom type and becomes a top-level, unless it nests under another
        identified subject.
        """
        rewrite = self.identity.rewrite
        prefixes = [rewrite(iri) + "/" for iri in self.sbol2_identified]
        for subject in sorted(self.sbol2_identified & self.custom_typed - self.recognized_typed):
            canonical = rewrite(subject)
            if not any(canonical.startswith(prefix) for prefix in prefixes):
                self.generic_top_levels.setdefault(canonical, subject)
        self.extension_objects = {
            s
            for s in self.sbol2_identified & (self.custom_typed | self.recognized_typed)
            if not self.has_sbol2_class(s)
        }

    def collapse_annotations(self) -> None:
        """Fold each SequenceAnnotation that refers to a Component onto that Component's SubComponent.

        The annotation's Locations move under the SubComponent. A Location's own SBOL 3 identity is released first:
        it is being re-homed, not duplicated.
        """
        rewrite = self.identity.rewrite
        for s, p, o in self.triples:
            if p == S2.component and is_iri(s) and is_iri(o) and self.typed.get(s) == S2.SequenceAnnotation:
                self.sa_to_subcomponent[s] = o
        owners = sorted(
            (loc, self.sa_to_subcomponent[sa])
            for loc, sa in self.location_to_sa.items()
            if sa in self.sa_to_subcomponent
        )
        for loc, subcomponent in owners:
            base = self.display_ids.get(loc) or uri.last_segment(rewrite(loc))
            self.used_iris.discard(rewrite(loc))
            display_id, new_iri = uri.claim_child(
                rewrite(subcomponent), uri.numbered(base), self.used_iris, join=uri.slash_join
            )
            if display_id != base:
                self.location_display_id_overrides[loc] = display_id
            self.identity.rehome(loc, new_iri)

    def index_interfaces(self) -> None:
        """Decide which features join their Component's Interface, and in which slot (SBOL 3.1.0 §10.2).

        A FunctionalComponent with direction in, out, or inout takes the matching slot; a public one with direction
        none, and a public Component, are nondirectional.
        """
        direction_none: set[str] = set()
        public_fcs: set[str] = set()
        for s, p, o in self.triples:
            if is_iri(s) and is_iri(o) and p == S2.direction and self.typed.get(s) == S2.FunctionalComponent:
                if o == S2.none:
                    direction_none.add(s)
                elif o in DIRECTIONS:
                    self.fc_directions[s] = DIRECTIONS[o]
        for s, p, o in self.triples:
            if p == S2.access and is_iri(s) and o == S2.public:
                if self.typed.get(s) == S2.FunctionalComponent:
                    public_fcs.add(s)
                elif self.typed.get(s) == S2.Component:
                    self.fc_directions.setdefault(s, "nondirectional")
        for fc in direction_none & public_fcs:
            self.fc_directions.setdefault(fc, "nondirectional")

    def index_mapstos(self) -> None:
        """Collect the local, remote, refinement, and displayId of every MapsTo."""
        for s, p, o in self.triples:
            if not is_iri(s) or self.typed.get(s) != S2.MapsTo:
                continue
            info = self.mapstos.setdefault(s, MapsToParts())
            if p == S2.local and is_iri(o):
                info.local = o
            elif p == S2.remote and is_iri(o):
                info.remote = o
            elif p == S2.refinement and is_iri(o):
                info.refinement = o
            elif p == S2.displayId and isinstance(o, Literal):
                info.display_id = str(o)

    def has_sbol2_class(self, subject: str) -> bool:
        """Whether the subject's deciding class is in the SBOL 2 namespace."""
        cls = self.typed.get(subject)
        return cls is not None and cls.startswith(S2.base)

    def owning_top_level(self, subject: str) -> str:
        """The top-level object that owns ``subject``, following ownership to its root."""
        current, seen = subject, {subject}
        while current in self.owned_by and self.owned_by[current] not in seen:
            current = self.owned_by[current]
            seen.add(current)
        return current

    # Per-triple conversion

    def handle(self, triple: Triple) -> None:
        """Convert one input triple."""
        s, p, o = triple
        if not p.startswith(S2.base) and is_iri(s) and s in self.sa_to_subcomponent:
            if not (p == RDF_TYPE and o == S2.SequenceAnnotation):
                self.move_collapsed_sa_triple(triple, self.sa_to_subcomponent[s])
                return
        if p == RDF_TYPE:
            self.handle_type(triple)
        elif p.startswith(S2.base):
            self.handle_sbol2_predicate(triple)
        else:
            self.out.append((self.identity.term(s), DCTERMS_TO_SBOL3.get(p, p), self.identity.term(o)))

    def move_collapsed_sa_triple(self, triple: Triple, subcomponent: str) -> None:
        """Carry a non-SBOL annotation of a collapsed SequenceAnnotation over to its SubComponent."""
        _, p, o = triple
        if p.startswith(S2.base) or p == RDF_TYPE:
            return
        self.out.append((self.identity.rewrite(subcomponent), DCTERMS_TO_SBOL3.get(p, p), self.identity.term(o)))

    def handle_type(self, triple: Triple) -> None:
        """Convert an rdf:type statement, recording what a downgrade needs to restore the SBOL 2 class."""
        s, p, o = triple
        if not is_iri(o):
            self.out.append((self.identity.term(s), p, o))
            return
        if o == S2.SequenceAnnotation and is_iri(s) and s in self.sa_to_subcomponent:
            self.report.warn(
                WarningKind.SEQUENCE_ANNOTATION_WITH_COMPONENT,
                s,
                "collapsed onto the SubComponent of the Component it references",
            )
            return
        if o == S2.MapsTo:
            return
        subject = self.identity.term(s)
        target = UPGRADE_CLASSES.get(o)
        if target is None:
            if o.startswith(S2.base):
                if is_iri(s):
                    self.report.warn(
                        WarningKind.UNKNOWN_SBOL2_TYPE, s, f"unrecognized SBOL 2 type {o}; subject dropped"
                    )
                return
            self.out.append((subject, p, BIOPAX_TO_SBO.get(o, o)))
            return
        self.out.append((subject, p, target))
        if o == S2.ModuleDefinition:
            # an SBOL 3 Component needs a type; ModuleDefinitions have none
            self.out.append((subject, S3.type, SBO_FUNCTIONAL_ENTITY))
        if self.options.preserve_backport:
            if o == S2.Module:
                self.out.append((subject, BP.sbol2OriginatesFromModule, plain("true")))
            elif is_iri(s):
                self.out.append((subject, BP.sbol2OriginalURI, s))

    def handle_sbol2_predicate(self, triple: Triple) -> None:
        """Convert a statement with an SBOL 2 predicate; one with no SBOL 3 counterpart is dropped."""
        s, p, o = triple
        if self.collapse_sa_triple(triple):
            return
        if p == S2.mapsTo and is_iri(o) and o in self.mapstos:
            return
        if is_iri(s) and s in self.mapstos:
            return
        target = UPGRADE_PREDICATES.get(p)
        if target is None:
            # persistentIdentity and version feed identity derivation; access, direction, and any other SBOL 2-only
            # property has no SBOL 3 home
            return
        value = self.rewrite_value(s if is_iri(s) else "", p, self.identity.term(o))
        if p == S2.displayId and is_iri(s) and s in self.location_display_id_overrides:
            value = plain(self.location_display_id_overrides[s])
        if p in (S2.start, S2.end, S2.at) and isinstance(value, Literal):
            value = plain(str(value))
        self.out.append((self.identity.term(s), target, value))

    def collapse_sa_triple(self, triple: Triple) -> bool:
        """Handle the SBOL 2 properties of a collapsed SequenceAnnotation; True when the triple was consumed."""
        s, p, o = triple
        if not is_iri(s):
            return False
        if p == S2.sequenceAnnotation and is_iri(o) and o in self.sa_to_subcomponent:
            return True
        subcomponent = self.sa_to_subcomponent.get(s)
        if subcomponent is None:
            return False
        target = self.identity.rewrite(subcomponent)
        if p == S2.location:
            self.out.append((target, S3.hasLocation, self.identity.term(o)))
        elif p == S2.displayId:
            if self.options.preserve_backport:
                self.out.append((target, BP.sbol2OriginalSequenceAnnotationURI, s))
                self.out.append((target, BP.sbol2OriginalURI, s))
        elif p != S2.component:
            self.move_collapsed_sa_triple(triple, subcomponent)
        return True

    def rewrite_value(self, subject: str, predicate: str, value: Term) -> Term:
        """The SBOL 3 spelling of an enumerated value or ontology term."""
        if not is_iri(value):
            return value
        mapped = upgrade_value(predicate, value)
        if mapped is not None:
            return mapped
        subject_type = self.typed.get(subject)
        if predicate == S2.type:
            if subject_type == S2.Interaction:
                return uri.convert_sbo_2_to_3(value)
            return BIOPAX_TO_SBO.get(value) or uri.component_type_2_to_3(value)
        if predicate == S2.role:
            if subject_type == S2.Participation:
                return uri.convert_sbo_2_to_3(value)
            return uri.convert_so_2_to_3(value)
        if predicate == S2.framework:
            return uri.convert_sbo_2_to_3(value)
        if predicate == S2.language:
            return uri.convert_edam_2_to_3(value)
        return value

    # Synthesis

    def object_namespace(self, sbol2_iri: str, canonical: str) -> str | None:
        """The namespace of an object: the configured prefix its SBOL 2 IRI starts with, else the derived one."""
        for prefix in self.options.namespaces or ():
            if sbol2_iri.startswith(prefix):
                return prefix[:-1] if prefix.endswith("/") else prefix
        return self.identity.namespace_for(canonical)

    def emit_namespaces(self) -> None:
        """Give every top-level its hasNamespace."""
        # (SBOL 2 identity, SBOL 3 identity, IRI the URL-origin fallback reads) of every top-level
        top_levels = [
            (iri, self.identity.rewrite(iri), iri)
            for iri, cls in sorted(self.typed.items())
            if cls in TOP_LEVEL_CLASSES
        ]
        top_levels += [(self.generic_top_levels[c], c, c) for c in sorted(self.generic_top_levels)]
        done: set[str] = set()
        for sbol2_iri, canonical, fallback_source in top_levels:
            if canonical in done:
                continue
            done.add(canonical)
            namespace = self.object_namespace(sbol2_iri, canonical)
            if namespace is None:
                namespace = self.fallback_namespace(fallback_source)
            if namespace is not None:
                self.out.append((canonical, S3.hasNamespace, namespace))

    def emit_extension_markers(self) -> None:
        """Type each PROV, OM, or custom-class object as an SBOL TopLevel or Identified (SBOL 3.1.0 §6.11).

        Objects without SBOL 2 identity properties (plain nested annotations) stay outside the SBOL data model.
        """
        markers: dict[str, str] = {}
        for subject in sorted(self.extension_objects):
            canonical = self.identity.rewrite(subject)
            top_level = self.typed.get(subject) in EXTENSION_TOP_LEVELS or canonical in self.generic_top_levels
            markers.setdefault(canonical, S3.TopLevel if top_level else S3.Identified)
        for canonical in sorted(markers):
            self.out.append((canonical, RDF_TYPE, markers[canonical]))

    def fallback_namespace(self, iri: str) -> str | None:
        """A namespace for a top-level whose identity yields none: its URL origin, else the default namespace."""
        origin = uri.url_origin(iri)
        if origin is not None:
            return origin
        if self.options.default_namespace:
            self.report.warn(WarningKind.NAMESPACE_FALLBACK, iri, "no derivable namespace; used the default namespace")
            return self.options.default_namespace
        self.report.warn(WarningKind.NAMESPACE_FALLBACK, iri, "no derivable namespace; hasNamespace omitted")
        return None

    def infer_location_sequences(self) -> None:
        """Give every Location the ``hasSequence`` SBOL 3 requires, inferring it from the owning Component.

        A Component with exactly one Sequence lends it to its Locations; one with none gets a synthesized empty
        Sequence (as the reference does); one with several is ambiguous and left for validation to flag.
        """
        rewrite = self.identity.rewrite
        temp_sequences: dict[str, tuple[str, str | None]] = {}
        for location, sa in sorted(self.location_to_sa.items()):
            cd = self.sa_to_cd.get(sa)
            if cd is None:
                continue
            location_v3 = rewrite(location)
            own = self.cd_sequences.get(location)
            if own:
                self.out.append((location_v3, S3.hasSequence, rewrite(own[0])))
                continue
            sequences = self.cd_sequences.get(cd, [])
            if len(sequences) == 1:
                sequence = rewrite(sequences[0])
            elif not sequences:
                cd_v3 = rewrite(cd)
                if cd_v3 not in temp_sequences:
                    temp_sequences[cd_v3] = (f"{cd_v3}_seq", self.object_namespace(cd, cd_v3))
                sequence = temp_sequences[cd_v3][0]
            else:
                self.report.warn(
                    WarningKind.LOCATION_WITHOUT_SEQUENCE,
                    location,
                    f"{cd} has {len(sequences)} sequences; hasSequence not inferred",
                )
                continue
            self.out.append((location_v3, S3.hasSequence, sequence))
            if self.options.preserve_backport:
                self.out.append((location_v3, BP.sbol2LocationSequenceNull, Literal("true", datatype=XSD_BOOLEAN)))

        for cd_v3, (temp, namespace) in temp_sequences.items():
            self.out.append((temp, RDF_TYPE, S3.Sequence))
            self.out.append((temp, S3.displayId, plain(uri.last_segment(temp))))
            self.out.append((temp, S3.encoding, EDAM_IUPAC_DNA_RNA))
            if namespace is not None:
                self.out.append((temp, S3.hasNamespace, namespace))
            self.out.append((cd_v3, S3.hasSequence, temp))
            if self.options.preserve_backport:
                self.out.append((cd_v3, BP.sbol3TempSequenceURI, temp))

    def preserve_unrepresentable_locations(self) -> None:
        """Keep legacy locations that cannot be expressed on a SubComponent as backport RDF.

        Such a location is a GenericLocation, or a Range ending past the elements of its Sequence. Its SBOL 2 triples,
        its SequenceAnnotation's, and the parent's ``sequenceAnnotation`` link are stored on the SubComponent under
        ``backport:sbol2OriginalLocationRdf``, as sorted :func:`canonical_nt_line` lines joined by newlines (the text
        sbol-rs writes for the same input).
        """
        if not self.options.preserve_backport:
            return
        properties: dict[str, dict[str, Term]] = defaultdict(dict)
        for subject, predicate, value in self.out:
            if is_iri(subject):
                properties[subject][predicate] = value
        affected: set[str] = set()
        backport: list[Triple] = []
        for location, annotation in self.location_to_sa.items():
            feature = self.sa_to_subcomponent.get(annotation)
            if feature is None:
                continue
            canonical_location = self.identity.rewrite(location)
            record = properties[canonical_location]
            location_type = self.typed.get(location)
            if location_type == S2.Range:
                sequence = record.get(S3.hasSequence)
                if sequence is None or not is_iri(sequence):
                    continue
                elements = properties.get(sequence, {}).get(S3.elements)
                end = record.get(S3.end)
                if not isinstance(elements, Literal) or not isinstance(end, Literal):
                    continue
                if int(str(end)) <= len(str(elements)):
                    continue
            elif location_type != S2.GenericLocation:
                continue

            lines = {
                canonical_nt_line(triple)
                for triple in self.triples
                if triple[0] == location
                or (triple[0] == annotation and (triple[1] != S2.location or triple[2] == location))
                or (triple[1] == S2.sequenceAnnotation and triple[2] == annotation)
            }
            rdf = "\n".join(sorted(lines))
            backport.append((self.identity.rewrite(feature), BP.sbol2OriginalLocationRdf, plain(rdf)))
            affected.add(canonical_location)
            self.report.warn(
                WarningKind.LOCATION_PRESERVED_AS_BACKPORT,
                location,
                "location cannot be represented on the converted SubComponent and was preserved as backport RDF",
            )

        if affected:
            self.out = [
                (subject, predicate, value)
                for subject, predicate, value in self.out
                if subject not in affected and (predicate != S3.hasLocation or value not in affected)
            ]
            self.out.extend(backport)

    def decompose_mapstos(self) -> None:
        """Replace each MapsTo with a ComponentReference and a Constraint on the enclosing top-level Component.

        Per SBOL 3.1.0 §10.2 the Constraint's shape follows the refinement: ``useLocal`` puts the local SubComponent
        in ``subject`` and the reference in ``object`` (restriction ``replaces``); ``useRemote`` and ``merge`` swap
        them; ``verifyIdentical`` (and an absent or unknown refinement) keeps the reference in ``subject``.
        """
        rewrite = self.identity.rewrite
        for mapsto, info in sorted(self.mapstos.items()):
            carrier = self.owned_by.get(mapsto)
            if carrier is None:
                self.report.warn(WarningKind.UNRESOLVED_MAPS_TO, mapsto, "no Module or FunctionalComponent carries it")
                continue
            if info.local is None or info.remote is None:
                side = "local" if info.local is None else "remote"
                self.report.warn(WarningKind.UNRESOLVED_MAPS_TO, mapsto, f"the {side} side is missing")
                continue
            top_level = rewrite(self.owning_top_level(carrier))
            local, remote = rewrite(info.local), rewrite(info.remote)
            base = info.display_id if info.display_id is not None else uri.last_segment(mapsto)
            cref_id, cref = uri.claim_child(top_level, uri.numbered(base), self.used_iris, join=uri.slash_join)
            constraint_id, constraint = uri.claim_child(
                top_level, (f"Constraint{n}" for n in count(1)), self.used_iris, join=uri.slash_join
            )

            if self.options.preserve_backport:
                self.out.append((cref, BP.sbol2OriginalURI, mapsto))
            self.out += [
                (cref, RDF_TYPE, S3.ComponentReference),
                (cref, S3.displayId, plain(cref_id)),
                (cref, S3.inChildOf, rewrite(carrier)),
                (cref, S3.refersTo, remote),
                (top_level, S3.hasFeature, cref),
            ]

            refinement = info.refinement
            if refinement == S2.useLocal:
                subject, obj, restriction = local, cref, S3.replaces
            elif refinement in (S2.useRemote, S2.merge):
                subject, obj, restriction = cref, local, S3.replaces
            else:
                if refinement not in (None, S2.verifyIdentical):
                    self.report.warn(
                        WarningKind.UNSUPPORTED_REFINEMENT,
                        mapsto,
                        f"refinement {refinement} treated as verifyIdentical",
                    )
                subject, obj, restriction = cref, local, S3.verifyIdentical
            self.out += [
                (constraint, RDF_TYPE, S3.Constraint),
                (constraint, S3.displayId, plain(constraint_id)),
                (constraint, S3.subject, subject),
                (constraint, S3.object, obj),
                (constraint, S3.restriction, restriction),
                (top_level, S3.hasConstraint, constraint),
            ]

    def synthesize_interfaces(self) -> None:
        """Give each Component with directional or public features an Interface listing them."""
        by_top_level: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for fc, slot in sorted(self.fc_directions.items()):
            by_top_level[self.owning_top_level(fc)].append((fc, slot))
        for top in sorted(by_top_level):
            top_v3 = self.identity.rewrite(top)
            display_id, interface = uri.claim_child(
                top_v3, uri.numbered("Interface1"), self.used_iris, join=uri.slash_join
            )
            self.out.append((interface, RDF_TYPE, S3.Interface))
            self.out.append((interface, S3.displayId, plain(display_id)))
            for fc, slot in by_top_level[top]:
                self.out.append((interface, S3.base + slot, self.identity.rewrite(fc)))
            self.out.append((top_v3, S3.hasInterface, interface))
