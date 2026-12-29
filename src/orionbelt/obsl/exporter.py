# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""OBSL-Core 0.2 exporter — SemanticModel → RDF graph.

Produces an in-memory rdflib.Graph that represents the full OBSL-Core 0.2
graph for a loaded semantic model.  Expression strings are preserved as
``obsl:expressionSource`` literals; structured ASTs are out of scope for Core.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from typing import Any

from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS, SKOS, XSD

from orionbelt.models.concept_links import effective_prefixes, expand_concept
from orionbelt.models.expressions import find_measure_refs, find_placeholders, find_qualified_refs
from orionbelt.models.rules import (
    condition_rule_refs,
    rule_level,
    transitive_fields,
)
from orionbelt.models.semantic import (
    ExternalConceptMapping,
    ExternalConceptRelation,
    MeasureFilter,
    MeasureFilterGroup,
    MeasureFilterItem,
    MetricType,
    SemanticModel,
    TimeGrain,
    WindowSpan,
    calendar_grain,
)

# ---------------------------------------------------------------------------
# OBSL namespace and URI helpers
# ---------------------------------------------------------------------------

OBSL = Namespace("https://ralforion.com/ns/obsl#")
BASE = "https://ralforion.com/ns/model/"


def _slug(name: str) -> str:
    """Convert a display name to a URL-safe slug."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _model_uri(model_id: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}")


def _data_object_uri(model_id: str, name: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}/data-object/{_slug(name)}")


def _column_uri(model_id: str, obj_name: str, col_name: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}/data-object/{_slug(obj_name)}/column/{_slug(col_name)}")


def _nested_source_uri(model_id: str, obj_name: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}/data-object/{_slug(obj_name)}/nested-source")


def _join_uri(
    model_id: str,
    obj_name: str,
    target_name: str,
    path_name: str | None = None,
) -> URIRef:
    base = f"{BASE}{model_id}/join/{_slug(obj_name)}-to-{_slug(target_name)}"
    if path_name:
        base = f"{base}/{_slug(path_name)}"
    return URIRef(base)


def _dimension_uri(model_id: str, name: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}/dimension/{_slug(name)}")


def _measure_uri(model_id: str, name: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}/measure/{_slug(name)}")


def _metric_uri(model_id: str, name: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}/metric/{_slug(name)}")


def _rule_uri(model_id: str, name: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}/rule/{_slug(name)}")


def _perspective_uri(model_id: str, name: str) -> URIRef:
    return URIRef(f"{BASE}{model_id}/perspective/{_slug(name)}")


def artefact_uri(
    model_id: str,
    kind: str,
    name: str,
    data_object: str = "",
    path_name: str | None = None,
) -> URIRef:
    """The IRI the OBSL graph gives an artefact, so other exports can link to it.

    *kind* is ``data_object``, ``column`` (with its *data_object*), ``dimension``,
    ``measure``, ``metric``, ``rule`` or ``join`` (from *data_object* to *name*,
    with the *path_name* of a secondary join).
    """
    if kind == "column":
        return _column_uri(model_id, data_object, name)
    if kind == "join":
        return _join_uri(model_id, data_object, name, path_name)
    build = {
        "data_object": _data_object_uri,
        "dimension": _dimension_uri,
        "measure": _measure_uri,
        "metric": _metric_uri,
        "rule": _rule_uri,
    }[kind]
    return build(model_id, name)


def _concept_mapping_uri(subject_uri: URIRef, target_iri: str) -> URIRef:
    """Deterministic IRI for a mapping's provenance resource.

    One expanded IRI carries one relation per object (the resolver rejects a
    repeat), so subject + target identifies the mapping. The slug keeps the
    IRI readable in SPARQL results; the hash of the exact target makes it
    unique, because a slug alone folds ``.../a-b`` and ``.../a/b`` together.
    """
    digest = hashlib.sha256(target_iri.encode("utf-8")).hexdigest()[:8]
    return URIRef(f"{subject_uri}/concept-mapping/{_slug(target_iri)}-{digest}")


# ---------------------------------------------------------------------------
# RDF helpers
# ---------------------------------------------------------------------------


def _rdf_list(g: Graph, items: list[URIRef]) -> BNode:
    """Build an RDF collection (linked list) and return its head node."""
    if not items:
        return RDF.nil  # type: ignore[return-value]
    head = BNode()
    node = head
    for i, item in enumerate(items):
        g.add((node, RDF.first, item))
        if i < len(items) - 1:
            nxt = BNode()
            g.add((node, RDF.rest, nxt))
            node = nxt
        else:
            g.add((node, RDF.rest, RDF.nil))
    return head


def _add_union_domain(g: Graph, prop: URIRef, classes: list[URIRef]) -> None:
    """Declare *prop*'s domain as the union of *classes*.

    Repeating ``rdfs:domain`` would mean the intersection — a subject that is
    every one of them at once — which is the opposite of what a property shared
    by two unrelated classes needs.
    """
    union = BNode()
    g.add((union, RDF.type, OWL.Class))
    g.add((union, OWL.unionOf, _rdf_list(g, classes)))
    g.add((prop, RDFS.domain, union))


# ---------------------------------------------------------------------------
# Measure filter → expression string
# ---------------------------------------------------------------------------


def _format_filter_value(fv: object) -> str:
    """Format a FilterValue as a readable literal."""
    from orionbelt.models.semantic import FilterValue

    if not isinstance(fv, FilterValue):
        return str(fv)
    if fv.is_null:
        return "NULL"
    if fv.decimal_value is not None:
        return format(fv.decimal_value, "f")
    for attr in ("value_string", "value_date"):
        v = getattr(fv, attr, None)
        if v is not None:
            return f"'{v}'"
    for attr in ("value_int", "value_float", "value_boolean"):
        v = getattr(fv, attr, None)
        if v is not None:
            return str(v)
    return "NULL"


def _serialize_filter_item(item: MeasureFilterItem) -> str:
    """Serialize a single MeasureFilter or MeasureFilterGroup to a string."""
    if isinstance(item, MeasureFilter):
        col_ref = ""
        if item.column and item.column.view and item.column.column:
            col_ref = f"{item.column.view}.{item.column.column}"
        elif item.column and item.column.column:
            col_ref = item.column.column
        vals = [_format_filter_value(v) for v in item.values]
        op = item.operator
        if len(vals) == 1:
            return f"{col_ref} {op} {vals[0]}"
        return f"{col_ref} {op} ({', '.join(vals)})"
    if isinstance(item, MeasureFilterGroup):
        parts = [_serialize_filter_item(f) for f in item.filters]
        joiner = f" {item.logic.value.upper()} "
        expr = joiner.join(parts)
        if len(parts) > 1:
            expr = f"({expr})"
        if item.negated:
            expr = f"NOT {expr}"
        return expr
    return str(item)


def _serialize_measure_filters(filters: list[MeasureFilterItem]) -> str | None:
    """Serialize a measure's filter list to a human-readable expression string."""
    if not filters:
        return None
    parts = [_serialize_filter_item(f) for f in filters]
    if len(parts) == 1:
        return parts[0]
    return " AND ".join(parts)


# ---------------------------------------------------------------------------
# Exporter
# ---------------------------------------------------------------------------


_DURATION_PARTS: dict[TimeGrain, tuple[str, int]] = {
    TimeGrain.SECOND: ("PT{}S", 1),
    TimeGrain.MINUTE: ("PT{}M", 1),
    TimeGrain.HOUR: ("PT{}H", 1),
    TimeGrain.DAY: ("P{}D", 1),
    TimeGrain.WEEK: ("P{}D", 7),
    TimeGrain.MONTH: ("P{}M", 1),
    TimeGrain.QUARTER: ("P{}M", 3),
    TimeGrain.YEAR: ("P{}Y", 1),
}


def _span_duration(span: WindowSpan) -> Literal:
    """A window span as an ``xsd:duration``, which has no weeks or quarters."""
    # A fiscal quarter (year) is as long as a calendar one.
    pattern, factor = _DURATION_PARTS[calendar_grain(span.unit)]
    return Literal(pattern.format(span.count * factor), datatype=XSD.duration)


def export_obsl(model: SemanticModel, model_id: str) -> Graph:
    """Export a ``SemanticModel`` as an OBSL-Core 0.2 RDF graph.

    Parameters
    ----------
    model:
        Resolved semantic model.
    model_id:
        Short identifier used to build stable URIs.

    Returns
    -------
    rdflib.Graph
        In-memory RDF graph containing all OBSL-Core triples.
    """
    g = Graph()
    g.bind("obsl", OBSL)
    g.bind("owl", OWL)
    g.bind("rdfs", RDFS)
    g.bind("xsd", XSD)
    g.bind("skos", SKOS)
    # The model's own prefixes, so a serialized graph shows ``corp:NetRevenue``
    # the way the author wrote it. Never displace a binding made above: a
    # model prefix named like one of them gets a generated name instead.
    prefixes = effective_prefixes(model.ontology.prefixes if model.ontology else None)
    for prefix, namespace in (model.ontology.prefixes if model.ontology else {}).items():
        g.bind(prefix, Namespace(namespace), override=False, replace=False)

    # Embed obsl: class declarations so the graph is self-contained.
    core_classes = (
        OBSL.SemanticModel,
        OBSL.DataObject,
        OBSL.Column,
        OBSL.Join,
        OBSL.NestedSource,
        OBSL.Dimension,
        OBSL.Measure,
        OBSL.Metric,
    )
    for cls, label in (
        (OBSL.SemanticModel, "Semantic Model"),
        (OBSL.DataObject, "Data Object"),
        (OBSL.Column, "Column"),
        (OBSL.Join, "Join"),
        (OBSL.NestedSource, "Nested Source"),
        (OBSL.Dimension, "Dimension"),
        (OBSL.Measure, "Measure"),
        (OBSL.Metric, "Metric"),
        (OBSL.CumulativeMetric, "Cumulative Metric"),
        (OBSL.PeriodOverPeriodMetric, "Period-over-Period Metric"),
        (OBSL.WindowMetric, "Window Metric"),
    ):
        g.add((cls, RDF.type, OWL.Class))
        g.add((cls, RDFS.label, Literal(label)))
    g.add((OBSL.CumulativeMetric, RDFS.subClassOf, OBSL.Metric))
    g.add((OBSL.PeriodOverPeriodMetric, RDFS.subClassOf, OBSL.Metric))
    g.add((OBSL.WindowMetric, RDFS.subClassOf, OBSL.Metric))

    # -- OWL axioms ------------------------------------------------------------

    # Class disjointness — core classes are mutually exclusive.
    disjoint_bnode = BNode()
    g.add((disjoint_bnode, RDF.type, OWL.AllDisjointClasses))
    member_list = _rdf_list(g, list(core_classes))
    g.add((disjoint_bnode, OWL.members, member_list))

    # Metric subtypes are disjoint with each other.
    g.add((OBSL.CumulativeMetric, OWL.disjointWith, OBSL.PeriodOverPeriodMetric))
    g.add((OBSL.CumulativeMetric, OWL.disjointWith, OBSL.WindowMetric))
    g.add((OBSL.PeriodOverPeriodMetric, OWL.disjointWith, OBSL.WindowMetric))

    # Functional properties — at most one value.
    for prop in (
        OBSL.joinTo,
        OBSL.code,
        OBSL.database,
        OBSL["schema"],
        OBSL.physicalName,
        OBSL.resultType,
        OBSL.aggregation,
        OBSL.metricType,
        OBSL.cardinality,
        OBSL.expressionSource,
        OBSL.filterExpression,
        OBSL.dataObject,
        OBSL.column,
        OBSL.grainMode,
        OBSL.filterContextMode,
        OBSL.cumulativeType,
        OBSL.window,
        OBSL.grainToDate,
        OBSL.windowSpan,
        OBSL.windowFramePreceding,
        OBSL.offset,
        OBSL.offsetGrain,
        OBSL.comparison,
        OBSL.primaryKey,
    ):
        g.add((prop, RDF.type, OWL.FunctionalProperty))

    # Inverse property — belongsToModel ↔ hasDataObject.
    g.add((OBSL.belongsToModel, RDF.type, OWL.ObjectProperty))
    g.add((OBSL.belongsToModel, OWL.inverseOf, OBSL.hasDataObject))

    # Object properties with domain/range — connects classes in visualisation.
    for prop, domain, range_ in (
        (OBSL.hasDataObject, OBSL.SemanticModel, OBSL.DataObject),
        (OBSL.hasDimension, OBSL.SemanticModel, OBSL.Dimension),
        (OBSL.hasMeasure, OBSL.SemanticModel, OBSL.Measure),
        (OBSL.hasMetric, OBSL.SemanticModel, OBSL.Metric),
        (OBSL.hasColumn, OBSL.DataObject, OBSL.Column),
        (OBSL.hasJoin, OBSL.DataObject, OBSL.Join),
        (OBSL.joinTo, OBSL.Join, OBSL.DataObject),
        (OBSL.nestedIn, OBSL.DataObject, OBSL.NestedSource),
        (OBSL.nestedInObject, OBSL.NestedSource, OBSL.DataObject),
        (OBSL.columnFrom, OBSL.Join, OBSL.Column),
        (OBSL.columnTo, OBSL.Join, OBSL.Column),
        (OBSL.dataObject, OBSL.Dimension, OBSL.DataObject),
        (OBSL.column, OBSL.Dimension, OBSL.Column),
        (OBSL.via, OBSL.Dimension, OBSL.DataObject),
        (OBSL.sourceColumn, OBSL.Measure, OBSL.Column),
        (OBSL.anchoredTo, OBSL.Measure, OBSL.DataObject),
        (OBSL.anchorGrain, OBSL.Measure, OBSL.DataObject),
        (OBSL.baseMeasure, OBSL.Metric, OBSL.Measure),
        (OBSL.referencesMeasure, OBSL.Metric, OBSL.Measure),
        (OBSL.timeDimension, OBSL.Metric, OBSL.Dimension),
    ):
        g.add((prop, RDF.type, OWL.ObjectProperty))
        g.add((prop, RDFS.domain, domain))
        g.add((prop, RDFS.range, range_))

    # obsl:referencesColumn has two subject classes: an expression measure and a
    # computed column both depend on the columns their formula reads. Its domain
    # is therefore a union — two rdfs:domain triples would say the *intersection*,
    # i.e. that every subject is both a Measure and a Column.
    g.add((OBSL.referencesColumn, RDF.type, OWL.ObjectProperty))
    g.add((OBSL.referencesColumn, RDFS.range, OBSL.Column))
    _add_union_domain(g, OBSL.referencesColumn, [OBSL.Measure, OBSL.Column])

    # Datatype properties
    for prop in (
        OBSL.code,
        OBSL.database,
        OBSL["schema"],
        OBSL.resultType,
        OBSL.aggregation,
        OBSL.metricType,
        OBSL.cardinality,
        OBSL.timeGrain,
        OBSL.expressionSource,
        OBSL.filterExpression,
        OBSL.pathName,
        OBSL.valueSearch,
        OBSL.joinRequired,
        OBSL.defaultValue,
        OBSL.synonym,
        OBSL.secondary,
        OBSL.distinct,
        OBSL.total,
        OBSL.allowFanOut,
        OBSL.grainMode,
        OBSL.grainExclude,
        OBSL.grainInclude,
        OBSL.grainKeepOnly,
        OBSL.filterContextMode,
        OBSL.filterContextExclude,
        OBSL.filterContextKeepOnly,
        OBSL.filterContextInclude,
        OBSL.owner,
        OBSL.dataType,
        OBSL["format"],
        OBSL.cumulativeType,
        OBSL.window,
        OBSL.grainToDate,
        OBSL.windowSpan,
        OBSL.windowFramePreceding,
        OBSL.offset,
        OBSL.offsetGrain,
        OBSL.comparison,
        OBSL.primaryKey,
    ):
        g.add((prop, RDF.type, OWL.DatatypeProperty))

    # -- External concept mapping vocabulary ---------------------------------
    # Links to concepts in external ontologies. The element itself is the
    # subject of a direct skos:*Match triple; the ExternalConceptMapping
    # resource carries provenance when a mapping has any. External
    # ontologies are linked by IRI, never imported.
    g.add((OBSL.ExternalConceptMapping, RDF.type, OWL.Class))
    g.add((OBSL.ExternalConceptMapping, RDFS.label, Literal("External Concept Mapping")))
    g.add((OBSL.hasExternalConceptMapping, RDF.type, OWL.ObjectProperty))
    g.add((OBSL.hasExternalConceptMapping, RDFS.range, OBSL.ExternalConceptMapping))
    _add_union_domain(
        g,
        OBSL.hasExternalConceptMapping,
        [
            OBSL.SemanticModel,
            OBSL.DataObject,
            OBSL.Dimension,
            OBSL.Measure,
            OBSL.Metric,
            OBSL.Rule,
        ],
    )

    # -- Business rule vocabulary ---------------------------------------------
    g.add((OBSL.Rule, RDF.type, OWL.Class))
    g.add((OBSL.Rule, RDFS.label, Literal("Rule")))
    for prop, range_ in (
        (OBSL.hasRule, OBSL.Rule),
        (OBSL.ruleGrain, OBSL.Dimension),
        (OBSL.dependsOnRule, OBSL.Rule),
    ):
        g.add((prop, RDF.type, OWL.ObjectProperty))
        g.add((prop, RDFS.range, range_))
    g.add((OBSL.hasRule, RDFS.domain, OBSL.SemanticModel))
    g.add((OBSL.ruleGrain, RDFS.domain, OBSL.Rule))
    g.add((OBSL.dependsOnRule, RDFS.domain, OBSL.Rule))
    # ruleReads has no range: a dimension, a measure or a metric.
    g.add((OBSL.ruleReads, RDF.type, OWL.ObjectProperty))
    g.add((OBSL.ruleReads, RDFS.domain, OBSL.Rule))
    for prop in (OBSL.ruleType, OBSL.ruleSeverity, OBSL.ruleLevel, OBSL.ruleCondition):
        g.add((prop, RDF.type, OWL.DatatypeProperty))
        g.add((prop, RDFS.domain, OBSL.Rule))
        g.add((prop, RDF.type, OWL.FunctionalProperty))
    g.add((OBSL.sourceObject, RDF.type, OWL.ObjectProperty))
    g.add((OBSL.sourceObject, RDFS.domain, OBSL.ExternalConceptMapping))
    g.add((OBSL.sourceObject, OWL.inverseOf, OBSL.hasExternalConceptMapping))
    # targetConcept has a domain but no range on purpose: a target is whatever
    # the external ontology declares it to be.
    g.add((OBSL.targetConcept, RDF.type, OWL.ObjectProperty))
    g.add((OBSL.targetConcept, RDFS.domain, OBSL.ExternalConceptMapping))
    for prop in _MAPPING_DATATYPE_PROPERTIES:
        g.add((prop, RDF.type, OWL.DatatypeProperty))
        g.add((prop, RDFS.domain, OBSL.ExternalConceptMapping))
    for prop in (OBSL.sourceObject, OBSL.targetConcept, *_MAPPING_DATATYPE_PROPERTIES):
        g.add((prop, RDF.type, OWL.FunctionalProperty))

    m_uri = _model_uri(model_id)

    # -- Semantic Model container -------------------------------------------
    g.add((m_uri, RDF.type, OBSL.SemanticModel))
    g.add((m_uri, RDF.type, OWL.NamedIndividual))
    g.add((m_uri, RDF.type, OWL.Ontology))
    g.add((m_uri, OWL.imports, URIRef("https://ralforion.com/ns/obsl#")))
    if model.description:
        g.add((m_uri, RDFS.comment, Literal(model.description)))
    if model.settings and model.settings.default_data_source:
        # Read by every data object without an obsl:dataSource of its own; kept
        # apart from those, so the graph says which source was named where.
        g.add((m_uri, OBSL.defaultDataSource, Literal(model.settings.default_data_source)))
    _emit_custom_extensions(g, m_uri, getattr(model, "custom_extensions", []))
    _emit_external_concept_mappings(g, m_uri, model.external_concept_mappings, prefixes)
    _emit_model_examples(g, m_uri, getattr(model, "examples", []))

    # Pre-build column URI lookup for ALL data objects (needed for joins,
    # dimensions, measures).  This must happen before any join export so that
    # target columns are always resolvable regardless of declaration order.
    col_uris: dict[tuple[str, str], URIRef] = {}
    for obj_name, obj in model.data_objects.items():
        for col_name in obj.columns:
            col_uris[(obj_name, col_name)] = _column_uri(model_id, obj_name, col_name)

    # -- Data Objects -------------------------------------------------------
    for obj_name, obj in model.data_objects.items():
        obj_uri = _data_object_uri(model_id, obj_name)
        g.add((m_uri, OBSL.hasDataObject, obj_uri))
        g.add((obj_uri, RDF.type, OBSL.DataObject))
        g.add((obj_uri, RDF.type, OWL.NamedIndividual))
        g.add((obj_uri, RDFS.label, Literal(obj_name)))
        g.add((obj_uri, OBSL.code, Literal(obj.code)))
        g.add((obj_uri, OBSL.database, Literal(obj.database)))
        g.add((obj_uri, OBSL["schema"], Literal(obj.schema_name)))

        if obj.description:
            g.add((obj_uri, RDFS.comment, Literal(obj.description)))
        if obj.owner:
            g.add((obj_uri, OBSL.owner, Literal(obj.owner)))
        if obj.data_source:
            g.add((obj_uri, OBSL.dataSource, Literal(obj.data_source)))
        for syn in obj.synonyms:
            g.add((obj_uri, OBSL.synonym, Literal(syn)))
        _emit_custom_extensions(g, obj_uri, getattr(obj, "custom_extensions", []))
        _emit_external_concept_mappings(g, obj_uri, obj.external_concept_mappings, prefixes)

        # Refresh policy — PLAN_freshness_driven_cache.md §6
        if obj.refresh is not None:
            policy_uri = BNode()
            g.add((obj_uri, OBSL.hasRefreshPolicy, policy_uri))
            g.add((policy_uri, RDF.type, OBSL.RefreshPolicy))
            g.add((policy_uri, OBSL.refreshMode, Literal(obj.refresh.mode)))
            if obj.refresh.interval:
                g.add((policy_uri, OBSL.refreshInterval, Literal(obj.refresh.interval)))
            if obj.refresh.anchor:
                g.add((policy_uri, OBSL.refreshAnchor, Literal(obj.refresh.anchor)))
            if obj.refresh.timezone:
                g.add((policy_uri, OBSL.refreshTimezone, Literal(obj.refresh.timezone)))
            if obj.refresh.max_staleness:
                g.add((policy_uri, OBSL.maxStaleness, Literal(obj.refresh.max_staleness)))

        # Columns
        for col_name, col in obj.columns.items():
            col_uri = col_uris[(obj_name, col_name)]
            g.add((obj_uri, OBSL.hasColumn, col_uri))
            g.add((col_uri, RDF.type, OBSL.Column))
            g.add((col_uri, RDF.type, OWL.NamedIndividual))
            g.add((col_uri, RDFS.label, Literal(col_name)))
            g.add((col_uri, OBSL.code, Literal(col.code)))
            g.add((col_uri, OBSL.resultType, Literal(col.abstract_type.value)))
            if col.primary_key:
                g.add((col_uri, OBSL.primaryKey, Literal(True)))
            if col.num_class is not None:
                g.add((col_uri, OBSL.numClass, Literal(col.num_class.value)))
            if col.grain is not None:
                g.add((col_uri, OBSL.timeGrain, Literal(col.grain.value)))

            # A computed column carries its formula and the columns that formula
            # reads, the same pair an expression measure carries. The qualified
            # form reaches another data object, which is a join requirement at
            # query time — so these edges are what makes that dependency visible
            # in the graph rather than buried in a string.
            if col.expression:
                g.add((col_uri, OBSL.expressionSource, Literal(col.expression)))
                sibling_refs = [(obj_name, ref) for ref in find_placeholders(col.expression)]
                for ref_object, ref_column in sibling_refs + find_qualified_refs(col.expression):
                    ref_uri = col_uris.get((ref_object, ref_column))
                    if ref_uri:
                        g.add((col_uri, OBSL.referencesColumn, ref_uri))

            if col.description:
                g.add((col_uri, RDFS.comment, Literal(col.description)))
            if col.owner:
                g.add((col_uri, OBSL.owner, Literal(col.owner)))
            for syn in col.synonyms:
                g.add((col_uri, OBSL.synonym, Literal(syn)))
            _emit_custom_extensions(g, col_uri, getattr(col, "custom_extensions", []))

        # Joins — path_name disambiguates multiple joins to the same target
        if obj.nested_in is not None:
            # A nested object's rows are an array column on a parent, so the
            # source is its own node: the parent is a reference and the column
            # is a literal, which a SPARQL query needs to tell apart.
            ns_uri = _nested_source_uri(model_id, obj_name)
            g.add((obj_uri, OBSL.nestedIn, ns_uri))
            g.add((ns_uri, RDF.type, OBSL.NestedSource))
            g.add((ns_uri, RDF.type, OWL.NamedIndividual))
            g.add(
                (
                    ns_uri,
                    RDFS.label,
                    Literal(f"{obj.nested_in.data_object}.{obj.nested_in.column}"),
                )
            )
            g.add(
                (ns_uri, OBSL.nestedInObject, _data_object_uri(model_id, obj.nested_in.data_object))
            )
            g.add((ns_uri, OBSL.nestedInColumn, Literal(obj.nested_in.column)))

        for join in obj.joins:
            join_uri = _join_uri(model_id, obj_name, join.join_to, join.path_name)
            g.add((obj_uri, OBSL.hasJoin, join_uri))
            g.add((join_uri, RDF.type, OBSL.Join))
            g.add((join_uri, RDF.type, OWL.NamedIndividual))
            g.add((join_uri, RDFS.label, Literal(f"{obj_name} → {join.join_to}")))

            target_uri = _data_object_uri(model_id, join.join_to)
            g.add((join_uri, OBSL.joinTo, target_uri))
            g.add((join_uri, OBSL.cardinality, Literal(join.join_type.value)))

            for col_from in join.columns_from:
                cf_uri = col_uris.get((obj_name, col_from))
                if cf_uri:
                    g.add((join_uri, OBSL.columnFrom, cf_uri))

            for col_to in join.columns_to:
                ct_uri = col_uris.get((join.join_to, col_to))
                if ct_uri:
                    g.add((join_uri, OBSL.columnTo, ct_uri))

            if join.secondary:
                g.add((join_uri, OBSL.secondary, Literal(True)))
            if join.path_name:
                g.add((join_uri, OBSL.pathName, Literal(join.path_name)))
            if join.required:
                g.add((join_uri, OBSL.joinRequired, Literal(True)))

    # -- Dimensions ---------------------------------------------------------
    for dim_name, dim in model.dimensions.items():
        dim_uri = _dimension_uri(model_id, dim_name)
        g.add((m_uri, OBSL.hasDimension, dim_uri))
        g.add((dim_uri, RDF.type, OBSL.Dimension))
        g.add((dim_uri, RDF.type, OWL.NamedIndividual))
        g.add((dim_uri, RDFS.label, Literal(dim_name)))
        g.add((dim_uri, OBSL.resultType, Literal(dim.result_type.value)))

        obj_uri = _data_object_uri(model_id, dim.view)
        g.add((dim_uri, OBSL.dataObject, obj_uri))

        dim_col = col_uris.get((dim.view, dim.column))
        if dim_col:
            g.add((dim_uri, OBSL.column, dim_col))

        if dim.via:
            via_uri = _data_object_uri(model_id, dim.via)
            g.add((dim_uri, OBSL.via, via_uri))
        if dim.path_name:
            g.add((dim_uri, OBSL.pathName, Literal(dim.path_name)))
        if dim.time_grain:
            g.add((dim_uri, OBSL.timeGrain, Literal(dim.time_grain.value)))
        if dim.description:
            g.add((dim_uri, RDFS.comment, Literal(dim.description)))
        if dim.owner:
            g.add((dim_uri, OBSL.owner, Literal(dim.owner)))
        if dim.format:
            g.add((dim_uri, OBSL["format"], Literal(dim.format)))
        # Only the opt-out is stated: listing values is the default.
        if not dim.value_search:
            g.add((dim_uri, OBSL.valueSearch, Literal(False)))
        for syn in dim.synonyms:
            g.add((dim_uri, OBSL.synonym, Literal(syn)))
        _emit_custom_extensions(g, dim_uri, getattr(dim, "custom_extensions", []))
        _emit_external_concept_mappings(g, dim_uri, dim.external_concept_mappings, prefixes)

    # -- Measures -----------------------------------------------------------
    # effective_measures includes auto-synthesized row-count measures (e.g.
    # "Sales Count") so the ontology graph exposes them like declared measures.
    for meas_name, meas in model.effective_measures.items():
        meas_uri = _measure_uri(model_id, meas_name)
        g.add((m_uri, OBSL.hasMeasure, meas_uri))
        g.add((meas_uri, RDF.type, OBSL.Measure))
        g.add((meas_uri, RDF.type, OWL.NamedIndividual))
        g.add((meas_uri, RDFS.label, Literal(meas_name)))
        g.add((meas_uri, OBSL.aggregation, Literal(meas.aggregation)))
        g.add((meas_uri, OBSL.resultType, Literal(meas.result_type.value)))

        # Source form (SHACL MeasureShape requires exactly one):
        #   * obsl:sourceColumn    — declared columns[] the measure aggregates
        #   * obsl:expressionSource — the measure's formula
        #   * obsl:anchoredTo      — the object grain a column-less measure
        #                            counts (auto-synthesized row counts)
        for ref in meas.columns:
            if ref.view and ref.column:
                src_col = col_uris.get((ref.view, ref.column))
                if src_col:
                    g.add((meas_uri, OBSL.sourceColumn, src_col))
            elif ref.view:
                g.add((meas_uri, OBSL.anchoredTo, _data_object_uri(model_id, ref.view)))

        # The grain an expression spanning independent facts is evaluated at.
        # Distinct from obsl:anchoredTo above, which marks a column-less measure
        # counting an object's rows: this one reads columns and simply says
        # which object sets the row population.
        if meas.anchor:
            g.add((meas_uri, OBSL.anchorGrain, _data_object_uri(model_id, meas.anchor)))

        # Expression string + the columns it references. An expression measure
        # aggregates the formula, not a declared column, so its column
        # dependencies use the distinct obsl:referencesColumn predicate —
        # obsl:sourceColumn stays reserved for declared columns[] so consumers
        # can't confuse the two.
        if meas.expression:
            g.add((meas_uri, OBSL.expressionSource, Literal(meas.expression)))
            # Same scanner the compiler and validator use, so the graph reports
            # the dependencies that actually resolve — including skipping a
            # reference that only appears inside a string literal.
            for obj_name, col_name in find_qualified_refs(meas.expression):
                ref_col = col_uris.get((obj_name, col_name))
                if ref_col:
                    g.add((meas_uri, OBSL.referencesColumn, ref_col))

        # Boolean flags (only emit when True)
        if meas.distinct:
            g.add((meas_uri, OBSL.distinct, Literal(True)))
        if meas.total:
            g.add((meas_uri, OBSL.total, Literal(True)))
        if meas.allow_fan_out:
            g.add((meas_uri, OBSL.allowFanOut, Literal(True)))
        if meas.default_value is not None:
            g.add((meas_uri, OBSL.defaultValue, Literal(meas.default_value)))

        # Filter expression
        filter_expr = _serialize_measure_filters(meas.filters)
        if filter_expr:
            g.add((meas_uri, OBSL.filterExpression, Literal(filter_expr)))

        # Grain override
        if meas.grain:
            go = meas.grain
            g.add((meas_uri, OBSL.grainMode, Literal(go.mode.value)))
            for dim_name in go.exclude:
                g.add((meas_uri, OBSL.grainExclude, Literal(dim_name)))
            for dim_name in go.include:
                g.add((meas_uri, OBSL.grainInclude, Literal(dim_name)))
            for dim_name in go.keep_only:
                g.add((meas_uri, OBSL.grainKeepOnly, Literal(dim_name)))

        # Filter context
        if meas.filter_context:
            fc = meas.filter_context
            g.add((meas_uri, OBSL.filterContextMode, Literal(fc.mode.value)))
            for dim_name in fc.exclude:
                g.add((meas_uri, OBSL.filterContextExclude, Literal(dim_name)))
            for dim_name in fc.keep_only:
                g.add((meas_uri, OBSL.filterContextKeepOnly, Literal(dim_name)))
            for incl in fc.include:
                if incl.value:
                    expr = f"{incl.field} {incl.op} {incl.value}"
                else:
                    expr = f"{incl.field} {incl.op}"
                g.add((meas_uri, OBSL.filterContextInclude, Literal(expr)))

        if meas.percentile is not None:
            g.add((meas_uri, OBSL.percentile, Literal(Decimal(str(meas.percentile)))))

        # LISTAGG-style extras
        if meas.delimiter is not None:
            g.add((meas_uri, OBSL.delimiter, Literal(meas.delimiter)))
        if meas.within_group is not None:
            wg = meas.within_group
            wg_uri = BNode()
            g.add((meas_uri, OBSL.hasWithinGroup, wg_uri))
            g.add((wg_uri, RDF.type, OBSL.WithinGroup))
            wg_col = col_uris.get((wg.column.view or "", wg.column.column or ""))
            if wg_col:
                g.add((wg_uri, OBSL.column, wg_col))
            g.add((wg_uri, OBSL.withinGroupOrder, Literal(wg.order)))

        if meas.description:
            g.add((meas_uri, RDFS.comment, Literal(meas.description)))
        if meas.owner:
            g.add((meas_uri, OBSL.owner, Literal(meas.owner)))
        if meas.data_type:
            g.add((meas_uri, OBSL.dataType, Literal(meas.data_type)))
        if meas.format:
            g.add((meas_uri, OBSL["format"], Literal(meas.format)))
        for syn in meas.synonyms:
            g.add((meas_uri, OBSL.synonym, Literal(syn)))
        _emit_custom_extensions(g, meas_uri, getattr(meas, "custom_extensions", []))
        _emit_external_concept_mappings(g, meas_uri, meas.external_concept_mappings, prefixes)

    # -- Metrics ------------------------------------------------------------
    for met_name, met in model.metrics.items():
        met_uri = _metric_uri(model_id, met_name)
        g.add((m_uri, OBSL.hasMetric, met_uri))
        g.add((met_uri, RDF.type, OBSL.Metric))
        g.add((met_uri, RDF.type, OWL.NamedIndividual))
        g.add((met_uri, RDFS.label, Literal(met_name)))
        g.add((met_uri, OBSL.metricType, Literal(met.type.value)))

        if met.expression:
            g.add((met_uri, OBSL.expressionSource, Literal(met.expression)))
            # Derive referencesMeasure links from expression
            measure_refs = find_measure_refs(met.expression)
            for ref_name in measure_refs:
                if ref_name in model.effective_measures:
                    ref_uri = _measure_uri(model_id, ref_name)
                    g.add((met_uri, OBSL.referencesMeasure, ref_uri))

        if met.measure in model.metrics:
            # A reaggregate metric over another one.
            g.add((met_uri, OBSL.baseMetric, _metric_uri(model_id, met.measure)))
        elif met.measure:
            base_uri = _measure_uri(model_id, met.measure)
            g.add((met_uri, OBSL.baseMeasure, base_uri))

        # Cumulative metric extended properties
        if met.type == MetricType.CUMULATIVE:
            g.add((met_uri, RDF.type, OBSL.CumulativeMetric))
            if met.time_dimension:
                g.add((met_uri, OBSL.timeDimension, _dimension_uri(model_id, met.time_dimension)))
            if met.window_span is not None:
                # The span re-aggregates the measure's rows: no cumulativeType.
                g.add((met_uri, OBSL.windowSpan, _span_duration(met.window_span)))
            else:
                g.add((met_uri, OBSL.cumulativeType, Literal(met.cumulative_type.value)))
            if met.window is not None:
                g.add((met_uri, OBSL.window, Literal(met.window)))
            if met.grain_to_date is not None:
                g.add((met_uri, OBSL.grainToDate, Literal(met.grain_to_date.value)))
            for part_dim in met.partition_by:
                g.add((met_uri, OBSL.partitionBy, Literal(part_dim)))

        # Period-over-period metric extended properties
        if met.type == MetricType.PERIOD_OVER_PERIOD and met.period_over_period:
            pop = met.period_over_period
            g.add((met_uri, RDF.type, OBSL.PeriodOverPeriodMetric))
            g.add((met_uri, OBSL.timeDimension, _dimension_uri(model_id, pop.time_dimension)))
            g.add((met_uri, OBSL.timeGrain, Literal(pop.grain.value)))
            g.add((met_uri, OBSL.offset, Literal(pop.offset)))
            g.add((met_uri, OBSL.offsetGrain, Literal(pop.offset_grain.value)))
            g.add((met_uri, OBSL.comparison, Literal(pop.comparison.value)))

        # Window metric extended properties
        if met.type == MetricType.WINDOW and met.window_function is not None:
            g.add((met_uri, RDF.type, OBSL.WindowMetric))
            g.add((met_uri, OBSL.windowFunction, Literal(met.window_function.value)))
            if met.time_dimension:
                g.add((met_uri, OBSL.timeDimension, _dimension_uri(model_id, met.time_dimension)))
            if met.offset is not None:
                g.add((met_uri, OBSL.windowOffset, Literal(met.offset)))
            if met.buckets is not None:
                g.add((met_uri, OBSL.windowBuckets, Literal(met.buckets)))
            if met.frame is not None:
                g.add((met_uri, OBSL.windowFramePreceding, Literal(met.frame.preceding)))
            # A frame is always ordered by time, ascending, whatever the default says.
            direction = "asc" if met.frame is not None else met.order_direction
            g.add((met_uri, OBSL.orderDirection, Literal(direction)))
            if met.default_value is not None:
                g.add((met_uri, OBSL.windowDefaultValue, Literal(str(met.default_value))))
            for part_dim in met.partition_by:
                g.add((met_uri, OBSL.partitionBy, Literal(part_dim)))

        # Reaggregate metric extended properties
        if met.type == MetricType.REAGGREGATE and met.aggregation is not None:
            g.add((met_uri, RDF.type, OBSL.ReaggregateMetric))
            g.add((met_uri, OBSL.aggregation, Literal(met.aggregation.value)))
            for per_dim in met.per:
                g.add((met_uri, OBSL.per, Literal(per_dim)))
            for condition in met.having:
                g.add((met_uri, OBSL.reaggregateHaving, Literal(condition.text)))
            if met.percentile is not None:
                g.add((met_uri, OBSL.percentile, Literal(Decimal(str(met.percentile)))))
            if met.population is not None:
                g.add((met_uri, OBSL.population, Literal(met.population.value)))
            if met.carry_forward:
                g.add((met_uri, OBSL.carryForward, Literal(True)))

        if met.description:
            g.add((met_uri, RDFS.comment, Literal(met.description)))
        if met.owner:
            g.add((met_uri, OBSL.owner, Literal(met.owner)))
        if met.data_type:
            g.add((met_uri, OBSL.dataType, Literal(met.data_type)))
        if met.format:
            g.add((met_uri, OBSL["format"], Literal(met.format)))
        for syn in met.synonyms:
            g.add((met_uri, OBSL.synonym, Literal(syn)))
        _emit_custom_extensions(g, met_uri, getattr(met, "custom_extensions", []))
        _emit_external_concept_mappings(g, met_uri, met.external_concept_mappings, prefixes)

    _emit_rules(g, m_uri, model, model_id, prefixes)
    _emit_perspectives(g, m_uri, model, model_id)

    return g


def _emit_perspectives(g: Graph, m_uri: URIRef, model: SemanticModel, model_id: str) -> None:
    """Emit each perspective and the dimensions, measures, metrics and rules it lists."""
    for name, perspective in model.perspectives.items():
        p_uri = _perspective_uri(model_id, name)
        g.add((m_uri, OBSL.hasPerspective, p_uri))
        g.add((p_uri, RDF.type, OBSL.Perspective))
        g.add((p_uri, RDF.type, OWL.NamedIndividual))
        g.add((p_uri, RDFS.label, Literal(name)))
        if perspective.description:
            g.add((p_uri, RDFS.comment, Literal(perspective.description)))
        for dim in perspective.dimensions:
            g.add((p_uri, OBSL.perspectiveDimension, _dimension_uri(model_id, dim)))
        for measure in perspective.measures:
            g.add((p_uri, OBSL.perspectiveMeasure, _measure_uri(model_id, measure)))
        for metric in perspective.metrics:
            g.add((p_uri, OBSL.perspectiveMetric, _metric_uri(model_id, metric)))
        for rule in perspective.rules:
            g.add((p_uri, OBSL.perspectiveRule, _rule_uri(model_id, rule)))


# ---------------------------------------------------------------------------
# Business rules
# ---------------------------------------------------------------------------


def _emit_rules(
    g: Graph, m_uri: URIRef, model: SemanticModel, model_id: str, prefixes: dict[str, str]
) -> None:
    """Emit rule definitions: type, level, grain, condition, reads, dependencies.

    Definitions only. Evaluation results are never part of the model graph.
    """
    aggregate_names = set(model.effective_measures) | set(model.metrics)
    for name, rule in model.rules.items():
        r_uri = _rule_uri(model_id, name)
        g.add((m_uri, OBSL.hasRule, r_uri))
        g.add((r_uri, RDF.type, OBSL.Rule))
        g.add((r_uri, RDF.type, OWL.NamedIndividual))
        g.add((r_uri, RDFS.label, Literal(name)))
        if rule.description:
            g.add((r_uri, RDFS.comment, Literal(rule.description)))
        g.add((r_uri, OBSL.ruleType, Literal(rule.type.value)))
        if rule.severity is not None:
            g.add((r_uri, OBSL.ruleSeverity, Literal(rule.severity.value)))
        g.add((r_uri, OBSL.ruleLevel, Literal(rule_level(rule, model.rules, aggregate_names))))
        for dim in rule.grain:
            g.add((r_uri, OBSL.ruleGrain, _dimension_uri(model_id, dim)))
        condition = rule.condition.model_dump(by_alias=True, exclude_none=True)
        g.add((r_uri, OBSL.ruleCondition, Literal(json.dumps(condition, sort_keys=True))))
        for field_name in transitive_fields(rule, model.rules):
            if field_name in model.dimensions:
                g.add((r_uri, OBSL.ruleReads, _dimension_uri(model_id, field_name)))
            elif field_name in model.metrics:
                g.add((r_uri, OBSL.ruleReads, _metric_uri(model_id, field_name)))
            elif field_name in model.effective_measures:
                g.add((r_uri, OBSL.ruleReads, _measure_uri(model_id, field_name)))
        for ref in condition_rule_refs(rule.condition):
            if ref in model.rules:
                g.add((r_uri, OBSL.dependsOnRule, _rule_uri(model_id, ref)))
        if rule.owner:
            g.add((r_uri, OBSL.owner, Literal(rule.owner)))
        for syn in rule.synonyms:
            g.add((r_uri, OBSL.synonym, Literal(syn)))
        _emit_custom_extensions(g, r_uri, rule.custom_extensions)
        _emit_external_concept_mappings(g, r_uri, rule.external_concept_mappings, prefixes)


# ---------------------------------------------------------------------------
# External concept mappings
# ---------------------------------------------------------------------------

_SKOS_MATCH: dict[ExternalConceptRelation, URIRef] = {
    ExternalConceptRelation.EXACT: SKOS.exactMatch,
    ExternalConceptRelation.CLOSE: SKOS.closeMatch,
    ExternalConceptRelation.BROADER: SKOS.broadMatch,
    ExternalConceptRelation.NARROWER: SKOS.narrowMatch,
    ExternalConceptRelation.RELATED: SKOS.relatedMatch,
}

_MAPPING_DATATYPE_PROPERTIES = (
    OBSL.authoredConcept,
    OBSL.mappingRelation,
    OBSL.mappingJustification,
    OBSL.mappingSource,
    OBSL.ontologyVersion,
    OBSL.confidence,
    OBSL.mappingComment,
)

# Fields whose presence earns a mapping its own provenance resource.
_MAPPING_PROVENANCE_FIELDS = (
    "justification",
    "source",
    "ontology_version",
    "confidence",
    "comment",
)


def _emit_external_concept_mappings(
    g: Graph,
    subject_uri: URIRef,
    mappings: list[ExternalConceptMapping],
    prefixes: dict[str, str],
) -> None:
    """Emit a modeling element's links to external ontology concepts.

    Every mapping becomes a direct ``skos:*Match`` triple from the element
    to the expanded target IRI: that is what any SKOS-aware consumer reads,
    and what a SPARQL "what does this measure mean" query walks. A mapping
    that carries provenance (justification, source, ontology version,
    confidence, comment) additionally gets an ``obsl:ExternalConceptMapping``
    resource holding it, at a deterministic IRI; a bare concept + relation
    does not, so the graph stays as lean as the model.
    """
    for mapping in mappings:
        # The resolver sets expanded_iri; a model built in Python may not have.
        target_iri = mapping.expanded_iri or expand_concept(mapping.concept, prefixes)
        target = URIRef(target_iri)
        g.add((subject_uri, _SKOS_MATCH[mapping.relation], target))
        if all(getattr(mapping, field) is None for field in _MAPPING_PROVENANCE_FIELDS):
            continue
        map_uri = _concept_mapping_uri(subject_uri, target_iri)
        g.add((subject_uri, OBSL.hasExternalConceptMapping, map_uri))
        g.add((map_uri, RDF.type, OBSL.ExternalConceptMapping))
        g.add((map_uri, OBSL.sourceObject, subject_uri))
        g.add((map_uri, OBSL.targetConcept, target))
        g.add((map_uri, OBSL.authoredConcept, Literal(mapping.concept)))
        g.add((map_uri, OBSL.mappingRelation, Literal(mapping.relation.value)))
        if mapping.justification is not None:
            g.add((map_uri, OBSL.mappingJustification, Literal(mapping.justification.value)))
        if mapping.source is not None:
            g.add((map_uri, OBSL.mappingSource, Literal(mapping.source)))
        if mapping.ontology_version is not None:
            g.add((map_uri, OBSL.ontologyVersion, Literal(mapping.ontology_version)))
        if mapping.confidence is not None:
            # xsd:decimal, as the SHACL shape asks; a float literal would be xsd:double.
            g.add((map_uri, OBSL.confidence, Literal(Decimal(str(mapping.confidence)))))
        if mapping.comment is not None:
            g.add((map_uri, OBSL.mappingComment, Literal(mapping.comment)))


# ---------------------------------------------------------------------------
# Helpers — v2.7.6 bidirectional sync fixes (issue #84)
# ---------------------------------------------------------------------------


def _emit_custom_extensions(
    g: Graph,
    subject_uri: URIRef | BNode,
    exts: list[Any],
) -> None:
    """Emit vendor-keyed custom extension blocks attached to any
    modeling element (SemanticModel / DataObject / Column / Dimension /
    Measure / Metric). Pre-v2.7.6 the exporter dropped these silently
    even after the ontology shipped support in v2.7.5.
    """
    for ext in exts or []:
        ext_uri = BNode()
        g.add((subject_uri, OBSL.hasCustomExtension, ext_uri))
        g.add((ext_uri, RDF.type, OBSL.CustomExtension))
        if getattr(ext, "vendor", None):
            g.add((ext_uri, OBSL.vendor, Literal(ext.vendor)))
        if getattr(ext, "data", None):
            g.add((ext_uri, OBSL.extensionData, Literal(ext.data)))


def _emit_model_examples(
    g: Graph,
    model_uri: URIRef | BNode,
    examples: list[Any],
) -> None:
    """Emit canonical example queries attached to the model. Pre-v2.7.6
    the exporter ignored ``model.examples`` entirely even though the
    ontology shipped support in v2.7.5.
    """
    for ex in examples or []:
        ex_uri = BNode()
        g.add((model_uri, OBSL.hasExample, ex_uri))
        g.add((ex_uri, RDF.type, OBSL.ModelExample))
        if getattr(ex, "name", None):
            g.add((ex_uri, OBSL.exampleName, Literal(ex.name)))
        if getattr(ex, "description", None):
            g.add((ex_uri, OBSL.exampleDescription, Literal(ex.description)))
        # Serialise the query payload as JSON — keeps the round-trip
        # deterministic and lets agents replay it without re-parsing
        # OBML semantics.
        query_payload = getattr(ex, "query", None)
        if query_payload is not None:
            import json as _json

            g.add((ex_uri, OBSL.exampleQuery, Literal(_json.dumps(query_payload, sort_keys=True))))
        for tag in getattr(ex, "intent_tags", []) or []:
            g.add((ex_uri, OBSL.intentTag, Literal(tag)))
