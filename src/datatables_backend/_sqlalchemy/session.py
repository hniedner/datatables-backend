"""Whether a statement may answer differently by who asks, by what none of its values shows (PRD-C15). It is read from
the SQL that is sent, so it holds for whatever wrote it: SQLAlchemy, Django, SQL text or a construct of the app's."""

import re

#: The words that may stand before a parenthesis: SQL's own, the types a cast names, and the functions known to answer
#: everybody alike. Any other is a function of the database or the app and may read a setting of the session, whatever
#: it is given: ``may_read(docs.tenant)`` as ``current_setting('app.tenant')``
_FOR_ALL = frozenset(
    ' '.join(
        (
            'select from where and or not in exists any some all as on using by over filter within having when',
            'then else case join lateral union intersect except values with distinct limit offset top fetch',
            'between like ilike glob regexp rlike similar escape is null collate interval partition order group',
            'set rows return materialized recursive array row columns path ordinality json table char varchar',
            'nvarchar varchar2 nchar character varying text string clob binary varbinary raw bit decimal numeric',
            'number float double real precision int integer signed unsigned bigint time timestamp datetime',
            'datetime2 datetimeoffset timestamptz timetz vector halfvec date count sum min max avg total',
            'group_concat listagg string_agg array_agg json_agg jsonb_agg bool_and bool_or every json_arrayagg',
            'json_group_array max_by min_by arg_min arg_max list first last any_value row_number rank dense_rank',
            'percent_rank cume_dist ntile lag lead first_value last_value nth_value now getdate sysutcdatetime',
            'sysdatetime curdate curtime utc_timestamp julianday unixepoch strftime date_trunc date_part extract',
            'to_char to_date to_timestamp to_number make_interval make_date age datediff dateadd date_add',
            'date_sub timestampdiff trunc year month day hour minute second dayofweek last_day lower upper trim',
            'ltrim rtrim btrim length len char_length character_length octet_length datalength lengthb substr',
            'substring replace translate concat concat_ws left right instr charindex locate strpos position lpad',
            'rpad reverse initcap ascii unicode chr regexp_replace regexp_like regexp_matches quote printf format',
            'coalesce nullif ifnull isnull nvl greatest least iif if decode abs round floor ceil ceiling mod',
            'power sqrt exp ln log sign cast try_cast convert try_convert typeof pg_typeof hex unhex md5 sha1',
            'sha2 binary_checksum json_each json_tree json_extract json_value json_query json_array json_object',
            'json_array_length json_valid json_type json_unquote json_table json_contains isjson openjson',
            'jsonb_array_elements_text jsonb_array_elements jsonb_array_length jsonb_typeof json_array_elements',
            'json_array_elements_text jsonb_build_array to_json to_jsonb unnest generate_series cardinality',
            'array_length array_position to_tsvector to_tsquery plainto_tsquery websearch_to_tsquery',
            'phraseto_tsquery ts_rank ts_rank_cd similarity word_similarity unaccent match against bm25 contains',
            'score containstable freetexttable',
        )
    ).split()
)
#: A quoted text or name, which is no word of the statement. Before a parenthesis it is a function's name
_QUOTES = r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`"""
_QUOTED = re.compile(_QUOTES)
#: The same on SQL Server, where brackets quote a name; elsewhere they hold an array, whose items may ask
_BRACKETED = re.compile(_QUOTES + r'|\[(?:[^\]]|\]\])*\]')
_NAME = '"'
#: The escape a LIKE names, and what may start or end a quoted text where ``_QUOTED`` does not see it: a backslash,
#: a dollar quote, Oracle's ``q'[...]'`` and a comment, which may hold a single quote
_ESCAPE = re.compile(r"escape\s+'\\+'", re.IGNORECASE)
_UNREAD = re.compile(r'\\|\$\w*\$|\bn?q"|--|/\*|#(?!>)', re.IGNORECASE)
#: A word before a parenthesis, and whether a schema is named before it, whose functions are the app's
_CALLED = re.compile(r'(\.?)\s*(?:\b([A-Za-z_][\w$#]*)|")\s*\(')
#: What says who asks without a parenthesis: a variable of the session, or a value SQL has a word for
_WHO = re.compile(
    r'@{1,2}[\w"]|(?<![\w.$#])(?:(?:current|session|system)_(?:user|role|schema|catalog|database)|user|uid)(?![\w$#])',
    re.IGNORECASE,
)


def may_read_the_session(sql: str, *, brackets: bool) -> bool:
    """Whether ``sql`` calls a function not known to answer everybody alike, names a value of the session, or cannot be
    read. Two users' statements are then the same, and so would be their entry in a cache. ``brackets`` quote a name on
    this database."""
    said = (_BRACKETED if brackets else _QUOTED).sub(_as_name, _ESCAPE.sub('', sql))
    if _UNREAD.search(said) is not None:
        return True
    return _WHO.search(said) is not None or any(map(_is_unknown, _CALLED.finditer(said)))


def _as_name(quoted: re.Match[str]) -> str:
    return '\\' if '\\' in quoted[0] else _NAME


def _is_unknown(called: re.Match[str]) -> bool:
    return bool(called[1]) or (called[2] or '').lower() not in _FOR_ALL
