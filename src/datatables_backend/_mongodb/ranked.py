"""A ranked list of keys as PyMongo sends them, and a row's key as PyMongo reads it (PRD-F48, PRD-O9)."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from decimal import Decimal
import string
from typing import cast
from uuid import UUID

import bson
from bson import Code
from bson import Decimal128
from bson import ObjectId
from bson.codec_options import CodecOptions
from bson.codec_options import TypeRegistry
from bson.errors import InvalidDocument
from bson.raw_bson import RawBSONDocument
from bson.son import SON

from ..cache import cache_identity
from .query import INT64
from .query import Query

#: The highest power of ten below 2**63, as ``Decimal.adjusted`` gives it: an int64 has at most 19 digits
_INT64_DIGITS = 18

#: What a row's key is ranked as when no ranked key can equal it: a value of no key kind, such as a fraction, a NaN, a
#: bool, a document or an array. Its row, which the database matched under another spelling of a key, comes after
#: every ranked row (PRD-O9)
ANOTHER_SPELLING = object()

_HEX_DIGITS = frozenset(string.hexdigits)

#: The hex digits of an ``ObjectId``'s text
_OBJECT_ID_DIGITS = 24

#: The kinds of key a ranked list holds on MongoDB (PRD-F48); a ``bool`` is an ``int`` to Python and a ``Code`` a
#: ``str``, and neither is one of them
type _Key = int | str | ObjectId | UUID


def _is_key(value: object) -> bool:
    """Whether ``value`` is of a kind of ``_Key``."""
    return isinstance(value, int | str | ObjectId | UUID) and not isinstance(value, bool | Code)


def _exact(value: _Key) -> _Key:
    """``value`` of exactly its kind's type: an ``int`` or a ``str`` whatever a subclass (``Int64``) adds, so that it
    hashes and equals as any key of its kind does."""
    if isinstance(value, int):
        return int.__int__(value)
    return str.__str__(value) if isinstance(value, str) else value


#: The document classes a ranked list is read through: PyMongo's own, which keep each value as bson decodes it. Any
#: other may change a value as it is set (a key's ObjectId stored as its text), so that the ranking misses it
_PLAIN_DOCUMENTS = (dict, SON, OrderedDict, RawBSONDocument)


def read_as(options: CodecOptions[Mapping[str, object]]) -> str:
    """How ``options`` read a document's values, as a cache key holds it: PyMongo's own settings, and the registry
    itself where it holds a decoder of the app's."""
    registry = options.type_registry
    decoders = _decoders(registry)
    settings = [each for each in cast('tuple[object, ...]', options) if each is not registry]
    document = cache_identity(None, options.document_class)  # two classes of the app's may have one name
    return repr((settings, document, cache_identity(None, registry) if decoders else ''))


def _decoders(registry: TypeRegistry) -> object:
    """bson's own map of the decoders it applies, on every supported PyMongo: the public `codecs` came after 4.13."""
    return cast('object', vars(registry)['_decoder_map'])


def decoding_codec(database: object) -> CodecOptions[Mapping[str, object]]:
    """The database's codec options, which decode BSON into PyMongo's own types, as the ranking reads a document's
    key (``ranked_value``, PRD-F48).

    Raises:
        TypeError: the database has no ``CodecOptions``: it is no PyMongo database.
        ValueError: they hold a ``TypeDecoder``, or a ``document_class`` of none of ``_PLAIN_DOCUMENTS``, either of
            which may turn a key into a value of the app's own.
    """
    codec_options: object = getattr(database, 'codec_options', None)
    if not isinstance(codec_options, CodecOptions):
        raise TypeError(
            'ranked needs a PyMongo Database or AsyncDatabase, whose codec_options say how a key is sent and read, '
            'and this database has none: pass the database of a MongoClient or an AsyncMongoClient.'
        )
    options = cast('CodecOptions[Mapping[str, object]]', codec_options)
    if _decoders(options.type_registry):
        raise ValueError(
            "ranked needs a database whose codec options decode BSON into PyMongo's own types, and this one's "
            'type_registry holds a TypeDecoder, which changes the type of the key a document holds: pass '
            'database.with_options(codec_options=database.codec_options.with_options(type_registry=TypeRegistry())).'
        )
    if options.document_class not in _PLAIN_DOCUMENTS:
        raise ValueError(
            "ranked needs a database whose codec options decode documents into PyMongo's own mappings, and this one's "
            f'document_class is {options.document_class.__name__}, which may change the key a document holds: '
            'pass database.with_options(codec_options=database.codec_options.with_options(document_class=dict)).'
        )
    return options


#: The number types a key of a ranked list is not, though rows may hold them: the key is the int they equal
_NUMBERS = (float, Decimal, Decimal128)


def _check_kind(place: int, key: object) -> None:
    """Raise ``TypeError`` for a key at ``place`` of none of the kinds of ``_Key``; for a number, which rows of
    doubles and Decimal128s carry, the message names the ``int`` that matches them."""
    if isinstance(key, _NUMBERS):
        raise TypeError(
            f'ranked[{place}] is of type {type(key).__name__}, and a number key of a ranked list on MongoDB is an int, '
            'which also matches the doubles and Decimal128s MongoDB finds equal to it: pass a whole number as '
            'int(key); a fraction is no key.'
        )
    if not _is_key(key):
        raise TypeError(
            f'ranked[{place}] is of type {type(key).__name__}, and a key of a ranked list on MongoDB is an int, a str, '
            'an ObjectId or a uuid.UUID: pass each key as the rows carry it.'
        )


def ranked_key(codec_options: CodecOptions[Mapping[str, object]]) -> Callable[[int, object], object]:
    """The word on one key of a ranked list and its place (``ranked_keys``): the key as it is sent, of exactly its
    kind's type (``_exact``), once the database's codec options encode it as PyMongo would send it.

    Raises:
        TypeError: the key is of none of the kinds of ``_Key``.
        ValueError: an ``int`` outside signed 64 bits, or a key the codec options do not encode.
    """

    def key_of(place: int, key: object) -> object:
        _check_kind(place, key)
        sent = _exact(cast('_Key', key))
        if isinstance(sent, int) and not INT64[0] <= sent <= INT64[1]:
            raise ValueError(
                f'ranked[{place}] is a whole number outside the signed 64 bits MongoDB holds, {INT64[0]} to '
                f'{INT64[1]}: no document holds it, so leave it out.'
            )
        try:
            _ = bson.encode({'key': sent}, codec_options=codec_options)
        except (ValueError, InvalidDocument) as cause:
            raise ValueError(
                f"ranked[{place}] is a key of type {type(key).__name__} the database's codec options do not encode: "
                'pass text that encodes as UTF-8, and a uuid.UUID only through a client with a uuidRepresentation.'
            ) from cause
        return sent

    return key_of


def key_forms(key: object) -> tuple[object, ...]:
    """The values a ranked key is sent as: itself, and for text of 24 hex digits the ``ObjectId`` of that text too,
    which a row shows as that text (PRD-F48)."""
    if isinstance(key, str) and len(key) == _OBJECT_ID_DIGITS and _HEX_DIGITS.issuperset(key):
        return key, ObjectId(key)
    return (key,)


def ranked_filter(field: str, ranked: Sequence[object] | None) -> list[Query]:
    """The ranked list's clause, the documents whose key ``field`` holds one of its keys' forms, each value once; none
    without a list."""
    if ranked is None:
        return []
    return [{field: {'$in': list(dict.fromkeys(form for key in ranked for form in key_forms(key)))}}]


def ranked_value(value: object) -> object:
    """A row's key in the form a ranked key equals it: of a kind of ``_Key`` as ``_exact`` gives it, and a whole double
    or a whole ``Decimal128`` of at most 19 digits as the ``int`` MongoDB finds equal to it (``_whole_key``); any other
    value, a ``bool`` and a ``Code`` among them, as ``ANOTHER_SPELLING``. It never raises, whatever the thread's
    decimal context traps: a value the list cannot rank only comes last."""
    match value:
        case float():
            return _whole_key(Decimal.from_float(value))  # noqa: FURB164  # Decimal(value) raises under a FloatOperation trap
        case Decimal128():
            return _whole_key(value.to_decimal())
        case _:
            return _exact(cast('_Key', value)) if _is_key(value) else ANOTHER_SPELLING


def _whole_key(number: Decimal) -> object:
    """``number`` as the ``int`` it equals when it is a whole number of at most 19 digits, which every key within
    signed 64 bits is; else ``ANOTHER_SPELLING``. The magnitude is read before ``int()``, which would write out every
    digit of an exponent of thousands, and nothing here rounds, so no trap of the decimal context is signalled."""
    if not number.is_finite() or (not number.is_zero() and number.adjusted() > _INT64_DIGITS):
        return ANOTHER_SPELLING
    return int(number) if number == number.to_integral_value() else ANOTHER_SPELLING
