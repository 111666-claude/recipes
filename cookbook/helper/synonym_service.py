"""Space-scoped search synonym graph: validation, expansion and cache.

The synonym library is a directed graph of alternative names
(``SearchSynonym.alias`` -> canonical ``Food``/``Keyword`` name) inside one
:class:`~cookbook.models.Space`.  Recipe search uses
:func:`expand_query` to turn a user query into the equivalent query variants
so that e.g. searching ``鸡心豆`` also matches recipes worded with ``鹰嘴豆``
and vice versa.

Maintenance writes go through :func:`validate_synonym` (also invoked from
``SearchSynonym.clean`` / the DRF serializer) which rejects:

* empty aliases or missing / cross-space canonical targets;
* self-referencing mappings (alias identical to the canonical word);
* duplicate aliases within the same space (case-insensitive) pointing at any
  canonical target — the "duplicate name conflict";
* mappings that close a directed cycle — the "synonym cycle".

The read side computes the undirected connected component (either naming must
find the other), while cycle detection runs on the directed edges because the
maintenance model is an alias -> canonical mapping chain.  Expansion itself is
defensively bounded so a graph can never make search non-terminating.
"""

import re
import unicodedata
from dataclasses import dataclass, field

from django.core.cache import caches
from django.utils.translation import gettext_lazy as _
from django_scopes import scopes_disabled

from cookbook.models import Food, Keyword, SearchSynonym

SYNONYM_CACHE_KEY = 'search_synonym_index_{space_id}'
SYNONYM_CACHE_TIMEOUT = 300

# Safety bounds for graph traversal / query expansion.
MAX_GRAPH_NODES = 256
MAX_EXPANSION_VARIANTS = 32
MIN_PHRASE_LENGTH = 2

_WHITESPACE_RE = re.compile(r'\s+')


class SynonymValidationError(ValueError):
    """Raised when a synonym mapping violates a maintenance rule."""

    def __init__(self, message, code='synonym_invalid'):
        super().__init__(str(message))
        self.message = str(message)
        self.code = code


def normalize_term(value) -> str:
    """Canonicalizes a term for graph keys and case-insensitive comparison.

    Applies Unicode NFKC (so full-width / compatibility variants collapse),
    strips and collapses whitespace and lower-cases.  CJK text is unaffected by
    lower-casing, which is what the Chinese naming example relies on.
    """
    if value is None:
        return ''
    text = unicodedata.normalize('NFKC', str(value))
    return _WHITESPACE_RE.sub(' ', text.strip().lower())


def invalidate_space_index(space_id) -> None:
    """Drops the cached synonym graph for a space (no-op when ``space_id`` falsy)."""
    if not space_id:
        return
    try:
        caches['default'].delete(SYNONYM_CACHE_KEY.format(space_id=space_id))
    except Exception:
        # Cache failure must never break a synonym write or search request.
        pass


@dataclass
class SynonymGraph:
    """In-memory synonym graph for one space.

    ``edges`` maps a normalized source term to the set of normalized direct
    targets (alias -> canonical).  ``surfaces`` maps normalized terms to their
    preferred original spelling for error messages / query strings.
    """

    edges: dict[str, set[str]] = field(default_factory=dict)
    surfaces: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_data(cls, data: dict) -> 'SynonymGraph':
        return cls(
            edges={key: set(values) for key, values in (data.get('edges') or {}).items()},
            surfaces=dict(data.get('surfaces') or {}),
        )

    def _undirected_adjacency(self) -> dict[str, set[str]]:
        adjacency: dict[str, set[str]] = {key: set(values) for key, values in self.edges.items()}
        for source, targets in self.edges.items():
            for target in targets:
                adjacency.setdefault(target, set()).add(source)
        return adjacency

    def closure(self, term: str) -> set[str]:
        """Returns every term in the undirected connected component of ``term``."""
        if not term:
            return set()
        adjacency = self._undirected_adjacency()
        seen = {term}
        stack = [term]
        while stack:
            current = stack.pop()
            for neighbour in adjacency.get(current, ()):  # noqa: SIM118
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
                    if len(seen) >= MAX_GRAPH_NODES:
                        return seen
        return seen

    def directed_path(self, start: str, target: str) -> list[str] | None:
        """Returns a directed path ``start -> ... -> target`` or ``None``."""
        if start == target:
            return [start]
        parent = {start: None}
        stack = [start]
        while stack:
            current = stack.pop(0)
            for nxt in self.edges.get(current, ()):  # noqa: SIM118
                if nxt in parent:
                    continue
                parent[nxt] = current
                if nxt == target:
                    path = [nxt]
                    while parent[path[-1]] is not None:
                        path.append(parent[path[-1]])
                    return list(reversed(path))
                stack.append(nxt)
                if len(parent) >= MAX_GRAPH_NODES:
                    return None
        return None

    def directed_reaches(self, start: str, target: str) -> bool:
        return self.directed_path(start, target) is not None


def _load_graph_data(space_id: int, exclude_pk: int | None = None) -> dict:
    """Loads the raw graph structure from the database (always fresh).

    The query always restricts to the explicit ``space_id``, so django-scopes is
    disabled here: the service is also called from contexts without an active
    scope (e.g. ``RecipeSearch`` construction in the test helper, signals and
    management commands).  Space isolation is guaranteed by the filter itself.
    """
    edges: dict[str, set[str]] = {}
    surfaces: dict[str, str] = {}
    with scopes_disabled():
        queryset = SearchSynonym.objects.filter(space_id=space_id).select_related(
            'canonical_food', 'canonical_keyword')
        if exclude_pk is not None:
            queryset = queryset.exclude(pk=exclude_pk)

        for row in queryset:
            alias_key = normalize_term(row.alias)
            canonical = row.canonical
            canonical_name = canonical.name if canonical is not None else ''
            target_key = normalize_term(canonical_name)
            if not alias_key or not target_key:
                continue
            surfaces.setdefault(alias_key, str(row.alias).strip())
            if canonical_name:
                surfaces.setdefault(target_key, str(canonical_name).strip())
            edges.setdefault(alias_key, set()).add(target_key)

    return {
        'edges': {key: sorted(values) for key, values in edges.items()},
        'surfaces': surfaces,
    }


def get_graph(space_id: int) -> SynonymGraph:
    """Returns the cached :class:`SynonymGraph` for a space."""
    if not space_id:
        return SynonymGraph()
    cache_key = SYNONYM_CACHE_KEY.format(space_id=space_id)
    data = caches['default'].get(cache_key, default=None)
    if data is None:
        data = _load_graph_data(space_id)
        try:
            caches['default'].set(cache_key, data, SYNONYM_CACHE_TIMEOUT)
        except Exception:
            pass
    return SynonymGraph.from_data(data)


def validate_synonym(instance: SearchSynonym) -> None:
    """Validates a ``SearchSynonym`` instance (unsaved or saved).

    Raises :class:`SynonymValidationError` with a stable ``code`` and a
    human-readable message on any rule violation.
    """
    space_id = getattr(instance, 'space_id', None)
    if not space_id:
        raise SynonymValidationError(_('A synonym must belong to a space.'), code='synonym_space_required')

    alias_raw = (getattr(instance, 'alias', '') or '').strip()
    if not alias_raw:
        raise SynonymValidationError(_('The alias must not be empty.'), code='synonym_alias_empty')
    if len(alias_raw) > 128:
        raise SynonymValidationError(_('The alias must be at most 128 characters.'), code='synonym_alias_too_long')

    synonym_type = getattr(instance, 'synonym_type', SearchSynonym.FOOD)
    if synonym_type not in (SearchSynonym.FOOD, SearchSynonym.KEYWORD):
        raise SynonymValidationError(_('Synonym type must be "food" or "keyword".'), code='synonym_type_invalid')

    canonical = instance.canonical
    if canonical is None:
        raise SynonymValidationError(
            _('A canonical %(kind)s is required (the real ingredient or keyword the alias maps to).')
            % {'kind': 'ingredient' if synonym_type == SearchSynonym.FOOD else 'keyword'},
            code='synonym_canonical_required',
        )

    canonical_space_id = getattr(canonical, 'space_id', None)
    if canonical_space_id is not None and canonical_space_id != space_id:
        raise SynonymValidationError(
            _('The canonical word must belong to the same space as the synonym library.'),
            code='synonym_canonical_space_mismatch',
        )

    alias_key = normalize_term(alias_raw)
    target_key = normalize_term(canonical.name)

    if alias_key == target_key:
        raise SynonymValidationError(
            _('The alias "%(alias)s" is identical to its canonical word "%(canonical)s"; '
              'a self-referencing synonym is a cycle and is not allowed.')
            % {'alias': alias_raw, 'canonical': canonical.name},
            code='synonym_self_loop',
        )

    # Duplicate / conflicting alias name within the same space (case-insensitive).
    with scopes_disabled():
        duplicate = (
            SearchSynonym.objects.filter(space_id=space_id)
            .exclude(pk=instance.pk)
            .filter(alias__iexact=alias_raw)
            .select_related('canonical_food', 'canonical_keyword')
            .first()
        )
    if duplicate is not None:
        raise SynonymValidationError(
            _('The alias "%(alias)s" already exists in this space and maps to "%(canonical)s". '
              'Each alias name may only map to one canonical word; duplicate names are rejected.')
            % {'alias': alias_raw, 'canonical': duplicate.canonical_display or duplicate.synonym_type},
            code='synonym_duplicate_alias',
        )

    # Cycle detection on the directed alias -> canonical graph, excluding the
    # row currently being edited so an update replaces its old edge.
    graph = SynonymGraph.from_data(_load_graph_data(space_id, exclude_pk=instance.pk))
    path = graph.directed_path(target_key, alias_key)
    if path is not None:
        chain = ' -> '.join(graph.surfaces.get(node, node) for node in path)
        raise SynonymValidationError(
            _('This mapping would create a synonym cycle: %(chain)s -> %(alias)s. '
              'Synonym cycles are not allowed because query expansion must always terminate.')
            % {'chain': chain, 'alias': alias_raw},
            code='synonym_cycle',
        )


def _assign_canonical(instance: SearchSynonym, canonical, synonym_type: str) -> None:
    """Sets the correct canonical FK fields and clears the other type's FK."""
    if synonym_type == SearchSynonym.KEYWORD:
        if not isinstance(canonical, Keyword):
            raise SynonymValidationError(_('A keyword canonical is required for keyword synonyms.'), code='synonym_canonical_type_mismatch')
        instance.canonical_keyword = canonical
        instance.canonical_food = None
    else:
        if not isinstance(canonical, Food):
            raise SynonymValidationError(_('A food (ingredient) canonical is required for ingredient synonyms.'), code='synonym_canonical_type_mismatch')
        instance.canonical_food = canonical
        instance.canonical_keyword = None
    instance.synonym_type = synonym_type


def create_synonym(*, space, alias: str, synonym_type: str, canonical, created_by=None) -> SearchSynonym:
    """Validates and persists a new synonym mapping."""
    instance = SearchSynonym(space=space, alias=(alias or '').strip(), synonym_type=synonym_type, created_by=created_by)
    _assign_canonical(instance, canonical, synonym_type)
    instance.clean()
    instance.save()
    return instance


def update_synonym(
    instance: SearchSynonym,
    *,
    alias: str | None = None,
    synonym_type: str | None = None,
    canonical=None,
    has_canonical: bool = False,
) -> SearchSynonym:
    """Validates and persists changes to an existing synonym mapping."""
    if alias is not None:
        instance.alias = alias.strip()
    if synonym_type is not None:
        instance.synonym_type = synonym_type
    if has_canonical:
        _assign_canonical(instance, canonical, instance.synonym_type)
    instance.clean()
    instance.save()
    return instance


def expand_query(space_id: int | None, query: str | None) -> list[str]:
    """Expands a search query into equivalent query variant strings.

    The original, stripped query is always returned first so the existing search
    pipeline's primary query (and its ranking behaviour) is unchanged.  Additional
    variants substitute any known synonym phrase found in the query with every
    term in its undirected equivalence component.

    Returns ``[query]`` when there is no usable synonym graph.  The caller feeds
    all returned strings to the text search builders; they are combined with OR
    semantics while each variant keeps the original per-field weights.
    """
    if not query or not str(query).strip():
        return []
    original = str(query).strip()
    if not space_id:
        return [original]

    graph = get_graph(space_id)
    if not graph.surfaces:
        return [original]

    query_norm = normalize_term(original)
    present = [
        term for term in graph.surfaces
        if term and (term == query_norm or (len(term) >= MIN_PHRASE_LENGTH and term in query_norm))
    ]
    # Longest phrases first so multi-word names are replaced before their parts.
    present.sort(key=len, reverse=True)
    if not present:
        return [original]

    variants = [original]
    seen = {query_norm}
    for phrase in present:
        for alternative in graph.closure(phrase):
            if alternative == phrase:
                continue
            candidate = query_norm.replace(phrase, alternative)
            candidate_key = normalize_term(candidate)
            if candidate_key in seen:
                continue
            seen.add(candidate_key)
            variants.append(candidate)
            if len(variants) >= MAX_EXPANSION_VARIANTS:
                return variants
    return variants
