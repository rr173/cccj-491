from copy import deepcopy

from fluent.syntax import (
    FluentParser,
    FluentSerializer,
    visitor,
)

from django.utils import timezone

from pontoon.base.models import Entity, Resource, User
from pontoon.base.models.translation import TranslationQuerySet
from pontoon.batch.snapshots import translation_snapshot
from pontoon.checks import DB_FORMATS
from pontoon.checks.libraries import run_checks
from pontoon.translations.utils import parse_source_string_to_json


parser = FluentParser()
serializer = FluentSerializer()


def get_translations_info(translations, locale):
    """Return data about a translations set.

    :arg QuerySet translations: a django QuerySet of Translation objects
    :arg Locale locale: the Locale object of the current locale

    :returns: a tuple with:
        - the number of translations in the QuerySet
        - a list of corresponding TranslatedResource objects
        - a list of corresponding Entity objects

    """
    # Must be executed before translations set changes, which is why
    # we need to force evaluate QuerySets by wrapping them inside list()
    count = translations.count()
    translated_resources = list(translations.translated_resources(locale))
    changed_entities = list(
        Entity.objects.filter(translation__in=translations).distinct()
    )

    return count, translated_resources, changed_entities


def ftl_find_and_replace(string, find, replace):
    """Replace text values in an FTL string.

    :arg string string: a serialized FTL string
    :arg string find: a string to search for, and replace, in translations
    :arg string replace: what to replace the original string with

    :returns: a serialized FTL string

    """

    class FindAndReplaceTransformer(visitor.Transformer):
        def visit_TextElement(self, node):
            """Perform find and replace on text values only"""
            node.value = node.value.replace(find, replace)
            return node

    transformer = FindAndReplaceTransformer()
    old_ast = parser.parse_entry(string)
    new_ast = transformer.visit(old_ast)

    return serializer.serialize_entry(new_ast)


def find_and_replace(
    translations: TranslationQuerySet, find: str, replace: str, user: User
):
    """Replace text in a set of translation.

    :arg QuerySet translations: a list of Translation objects in which to search
    :arg string find: a string to search for, and replace, in translations
    :arg string replace: what to replace the original string with
    :arg User user: the User making the change

    :returns: a tuple with:
        - a queryset of old translations to be changed
        - a list of new translations to be created
        - a list of PKs of translations with errors

    """
    old_translations, translations_to_create, invalid_pks, _records = (
        collect_find_and_replace(translations, find, replace, user)
    )
    return old_translations, translations_to_create, invalid_pks


def collect_find_and_replace(
    translations: TranslationQuerySet, find: str, replace: str, user: User
):
    """Same as :func:`find_and_replace`, but also return per-entry records.

    The fourth return value is a list of dicts with one entry per active
    translation that matched ``find`` (in processing order):

    * ``entity_pk`` / ``old_translation_pk`` identify the entry;
    * ``outcome`` is one of ``applied``, ``unchanged`` or ``check_failed``;
    * ``before_state`` is a JSON-safe snapshot of the old translation taken
      before any mutation;
    * ``new_translation`` is the unsaved (later bulk-created) clone for
      ``applied`` records, or ``None`` otherwise.

    Entries selected by the caller whose active translation does not contain
    ``find`` are not present in this list and are recorded as ``unchanged``
    by the batch persistence layer.
    """
    translations = translations.filter(string__contains=find)

    # No matches found
    if translations.count() == 0:
        return translations, [], [], []

    # Create translations' clones and replace strings
    now = timezone.now()
    translations_to_create = []
    translations_with_errors = []
    translation_pks_to_exclude = []
    records = []

    # To speed-up error checks, translations will prefetch additional fields
    translations = translations.for_checks(only_db_formats=False)

    for translation in translations:
        # Snapshot the current state before the batch mutates anything.
        before_state = translation_snapshot(translation)

        # Cache the old value to identify changed translations
        new_translation = deepcopy(translation)

        res_format = translation.entity.resource.format
        if res_format == Resource.Format.FLUENT:
            new_translation.string = ftl_find_and_replace(
                translation.string, find, replace
            )
        else:
            new_translation.string = translation.string.replace(find, replace)

        # If no changes are made, store PK to exclude later
        if new_translation.string == translation.string:
            translation_pks_to_exclude.append(translation.pk)
            records.append(
                {
                    "entity_pk": translation.entity_id,
                    "old_translation_pk": translation.pk,
                    "outcome": "unchanged",
                    "before_state": before_state,
                    "new_translation": None,
                }
            )
            continue

        new_translation.pk = None  # Create new translation
        new_translation.user = new_translation.approved_user = user
        new_translation.date = new_translation.approved_date = now
        new_translation.approved = True
        new_translation.rejected = False
        new_translation.rejected_date = None
        new_translation.rejected_user = None
        new_translation.pretranslated = False
        new_translation.fuzzy = False

        errors = False
        try:
            _, new_translation.value, new_translation.properties = (
                parse_source_string_to_json(
                    res_format,
                    new_translation.string,
                    new_translation.locale.plural_catchall,
                )
            )
        except ValueError:
            errors = True

        if not errors and res_format in DB_FORMATS:
            errors = run_checks(
                new_translation.entity,
                new_translation.locale.code,
                new_translation.string,
                use_tt_checks=False,
            )

        if errors:
            translations_with_errors.append(translation.pk)
            records.append(
                {
                    "entity_pk": translation.entity_id,
                    "old_translation_pk": translation.pk,
                    "outcome": "check_failed",
                    "before_state": before_state,
                    "new_translation": None,
                }
            )
        else:
            translations_to_create.append(new_translation)
            records.append(
                {
                    "entity_pk": translation.entity_id,
                    "old_translation_pk": translation.pk,
                    "outcome": "applied",
                    "before_state": before_state,
                    "new_translation": new_translation,
                }
            )

    if translation_pks_to_exclude:
        translations = translations.exclude(pk__in=translation_pks_to_exclude)

    if translations_with_errors:
        translations = translations.exclude(pk__in=translations_with_errors)

    return (
        translations,
        translations_to_create,
        translations_with_errors,
        records,
    )
