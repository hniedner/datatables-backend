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
            'datetime2 datetimeoffset timestamptz timetz vector halfvec date count sum min max avg',
            'group_concat listagg string_agg array_agg json_agg jsonb_agg bool_and bool_or every json_arrayagg',
            'json_group_array max_by min_by arg_min arg_max any_value row_number rank dense_rank',
            'percent_rank cume_dist ntile lag lead first_value last_value nth_value now getdate sysutcdatetime',
            'sysdatetime curdate curtime utc_timestamp julianday unixepoch strftime date_trunc date_part extract',
            'to_char to_date to_timestamp to_number make_interval make_date age datediff dateadd date_add',
            'date_sub timestampdiff trunc year month day hour minute second dayofweek last_day lower upper trim',
            'ltrim rtrim btrim length len char_length character_length octet_length datalength lengthb substr',
            'substring replace translate concat concat_ws left right instr charindex locate strpos position lpad',
            'rpad reverse initcap ascii unicode chr regexp_replace regexp_like regexp_matches quote printf format',
            'coalesce nullif ifnull isnull nvl greatest least iif if abs round floor ceil ceiling mod',
            'power sqrt exp ln log sign cast try_cast convert try_convert typeof pg_typeof hex unhex md5 sha1',
            'sha2 binary_checksum json_each json_tree json_extract json_value json_query json_array json_object',
            'json_array_length json_valid json_type json_unquote json_table json_contains isjson openjson',
            'jsonb_array_elements_text jsonb_array_elements jsonb_array_length jsonb_typeof json_array_elements',
            'json_array_elements_text jsonb_build_array to_json to_jsonb unnest generate_series cardinality',
            'array_length array_position to_tsvector to_tsquery plainto_tsquery websearch_to_tsquery',
            'phraseto_tsquery ts_rank ts_rank_cd similarity word_similarity unaccent bm25 minus operator',
            'acos asin atan atan2 cos cot sin tan degrees radians pi random repeat space sha224 sha256 sha384 sha512',
            'stddev stddev_pop stddev_samp variance var_pop var_samp corr bit_and bit_or bit_xor percentile_cont',
            'percentile_disc mode split_part string_to_array array_to_string regexp_substr regexp_count regexp_instr',
            'st_distance st_dwithin st_contains st_within st_intersects st_makepoint st_setsrid st_geomfromtext st_x',
            'st_y st_transform st_makeenvelope st_point',
        )
    ).split()
)
#: What only some databases have, where the name is the database's own; elsewhere it is a function of the app's
_FOR_ALL_ON = {
    'oracle': 'contains score decode numtodsinterval numtoyminterval to_dsinterval from_tz sys_extract_utc',
    'mssql': 'contains containstable freetexttable datepart datename datefromparts eomonth switchoffset',
    'mysql': 'match against convert_tz date_format str_to_date timediff time_to_sec sec_to_time makedate week weekday',
    'sqlite': 'total '
    'django_date_extract django_date_trunc django_datetime_cast_date django_datetime_cast_time django_datetime_extract '
    'django_datetime_trunc django_format_dtdelta django_time_diff django_time_extract django_time_trunc '
    'django_timestamp_diff',
    'duckdb': 'contains list first last total array_value',
    'postgresql': 'decode',
}
_KNOWN_ON = {dialect: _FOR_ALL.union(names.split()) for dialect, names in _FOR_ALL_ON.items()}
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
#: The name before the columns of a table: an alias's, or the first of a ``WITH``
_TABLE = re.compile(r'\b(?:as|with(?:\s+recursive)?)\s+(?!materialized\b)[\w$#"]+\s*(?=\()', re.IGNORECASE)
#: A word before a parenthesis, and whether a schema is named before it, whose functions are the app's
_CALLED = re.compile(r'(\.?)\s*(?:\b([A-Za-z_][\w$#]*)|")\s*\(')
#: What says who asks without a parenthesis: a variable of the session, a value SQL has a word for, or a table the
#: database fills for each session
_WHO = re.compile(
    r"""@{1,2}[\w"]|(?<![\w$#])(?:
    (?<!\.)(?:current|session|system)_(?:user|role|schema|catalog|database)|(?<!\.)ora_\w+
    |session_(?:roles|privs|context|variables|status)|(?:enabled|applicable)_roles|(?:login|user)_token|pg_settings
    |pg_stat_activity|user_variables_by_thread
    )(?![\w$#])""",
    re.IGNORECASE | re.VERBOSE,
)
#: The words for the user that other databases take for a plain name, as of a table
_USER = re.compile(r'(?<![\w.$#])(?:user|uid)(?![\w$#])', re.IGNORECASE)
_USER_IS_A_NAME = frozenset(('mysql', 'mariadb', 'sqlite'))


def may_read_the_session(sql: str, dialect: str) -> bool:
    """Whether ``sql`` calls a function not known to answer everybody alike on ``dialect``, names a value of the
    session, or cannot be read. Two users' statements are then the same, and so would be their entry in a cache."""
    said = (_BRACKETED if dialect == 'mssql' else _QUOTED).sub(_as_name, _ESCAPE.sub('', sql))
    if _UNREAD.search(said) is not None:
        return True
    return _names_the_user(said, dialect) or _calls_unknown(_TABLE.sub('as ', said), dialect)


def _as_name(quoted: re.Match[str]) -> str:
    return '\\' if '\\' in quoted[0] else _NAME


def _names_the_user(said: str, dialect: str) -> bool:
    return _WHO.search(said) is not None or (dialect not in _USER_IS_A_NAME and _USER.search(said) is not None)


def _calls_unknown(said: str, dialect: str) -> bool:
    known = _KNOWN_ON.get('mysql' if dialect == 'mariadb' else dialect, _FOR_ALL)
    return any(called[1] or (called[2] or '').lower() not in known for called in _CALLED.finditer(said))


#: The innermost parentheses of a text
_PARENTHESES = re.compile(r'\([^()]*\)')
_OR = re.compile(r'\bx?or\b|\|\|', re.IGNORECASE)


def has_or(sql: str) -> bool:
    """Whether ``sql`` has an ``OR`` outside its parentheses and quoted texts (``||`` is one on MySQL)."""
    said, inner = _QUOTED.sub(_NAME, sql), 1
    while inner:
        said, inner = _PARENTHESES.subn(_NAME, said)
    return _OR.search(said) is not None
