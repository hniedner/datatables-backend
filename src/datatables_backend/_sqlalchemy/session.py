"""Whether a statement may answer differently by who asks, by what none of its values shows (PRD-C15). It is read from
the SQL that is sent, so it holds for whatever wrote it: SQLAlchemy, Django, SQL text or a construct of the app's."""

from collections.abc import Callable
from collections.abc import Iterator
from itertools import chain
import re
from typing import NamedTuple

type _PatternOn = dict[str, re.Pattern[str]]

#: The words that may stand before a parenthesis: SQL's own, the types a cast names, and the functions known to answer
#: everybody alike. Any other is a function of the database or the app and may read a setting of the session, whatever
#: it is given: ``may_read(docs.tenant)`` as ``current_setting('app.tenant')``
FOR_ALL = frozenset(
    ' '.join(
        (
            'select from where and or not in exists any some all as on using by over filter within having when',
            'then else case join lateral union intersect except values with distinct limit offset top fetch',
            'between like ilike glob regexp rlike similar escape is null collate interval partition order group',
            'set rows return array row columns path ordinality json table char varchar',
            'nvarchar varchar2 nchar character varying text string clob binary varbinary raw bit decimal numeric',
            'number float double real precision int integer signed unsigned bigint time timestamp datetime',
            'datetime2 datetimeoffset timestamptz timetz vector halfvec date count sum min max avg',
            'group_concat listagg string_agg array_agg json_agg jsonb_agg bool_and bool_or every json_arrayagg',
            'json_group_array max_by min_by arg_min arg_max any_value row_number rank dense_rank',
            'percent_rank cume_dist ntile lag lead first_value last_value nth_value now getdate sysutcdatetime',
            'current_date current_time current_timestamp localtime localtimestamp sysdate',
            'statement_timestamp',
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
            'phraseto_tsquery ts_rank ts_rank_cd similarity word_similarity unaccent bm25 minus',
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
_KNOWN_ON = {dialect: FOR_ALL.union(names.split()) for dialect, names in _FOR_ALL_ON.items()}
_KNOWN_ON['mariadb'] = _KNOWN_ON['mysql']
#: SQLAlchemy's own mark for a list of values, and what it writes around each of them; and a quoted text or name, which
#: is no word of the statement. Before a parenthesis it is a function's name
_QUOTES = r"""__\[POSTCOMPILE_[^\]]*\]|'(?:[^']|'')*'|"(?:[^"]|"")*\""""
_BACKTICKS = r'|`(?:[^`]|``)*`'
#: On SQL Server and SQLite brackets quote a name; elsewhere they hold an array, whose items may ask
_BRACKETS = r'|\[(?:[^\]]|\]\])*\]'
_QUOTED = re.compile(_QUOTES)
_QUOTED_ON = {
    'mssql': re.compile(_QUOTES + _BRACKETS),
    'sqlite': re.compile(_QUOTES + _BACKTICKS + _BRACKETS),
    'mysql': re.compile(_QUOTES + _BACKTICKS),
    'mariadb': re.compile(_QUOTES + _BACKTICKS),
}
_NAME = '"'
#: The escape a LIKE names, a backslash that ends no quoted text: on MySQL, where one would take in the quote, two
_ESCAPE = re.compile(r"\bescape\s+'\\'", re.IGNORECASE)
_ESCAPE_ON: _PatternOn = dict.fromkeys(('mysql', 'mariadb'), re.compile(r"\bescape\s+'\\\\'", re.IGNORECASE))
#: All that the library reads, each quoted text or name in it being a ``_NAME``: words, numbers, the places of values,
#: the signs of operators, brackets, commas and points. A sign it does not know may start a comment or a text that ends
#: elsewhere than it seems to, and so may a letter right before a quote, but for those of ``N'...'``, ``x'00'``,
#: ``DATE'...'`` and the like, which end as any text does
_READ = r"""(?:
    \s+ | (?:n|x|as|date|time|timestamp|interval)?" | [^\W\d][\w$]*+(?!&?") | \d[\w.]*+(?![$"]) | \$\d+
    | %\([\w\ ]+\)s | [(),.\[\]]
    | (?:(?!--|/\*)[-+*/<>=~!@%^&|?:])++{hash}
    )*+"""
_READ_ON: _PatternOn = dict.fromkeys(
    ('mysql', 'mariadb'), re.compile(_READ.format(hash=''), re.IGNORECASE | re.VERBOSE)
)
#: Elsewhere than on MySQL, where it starts a comment, ``#`` stands in operators, as in ``#>`` and ``<#>``
_READ_ELSEWHERE = re.compile(_READ.format(hash=r' | \#>'), re.IGNORECASE | re.VERBOSE)
#: The name before the columns of a table: an alias's, or the first of a ``WITH``, told by the ``AS`` after its columns.
#: Anything else before a parenthesis is a call, as in Oracle's ``START WITH may_read(id) = 1``
_TABLE = re.compile(
    r'\b(?:as\s+(?:not\s+)?materialized\s*(?=\()'
    r'|as\s+(?!materialized\b)[\w$#"]+\s*(?=\([\w$#",\s]*\))'
    r'|with(?:\s+recursive)?\s+[\w$#"]+\s*(?=\([\w$#",\s]*\)\s*as\b))',
    re.IGNORECASE,
)
#: A name before a parenthesis, and whether a schema is named before it, whose functions are the app's
_CALLED = re.compile(r'(?:\.\s*)?(?:[\w$#]+|["\]])\s*\(')
#: What says who asks without a parenthesis: a value SQL has a word for
_WHO = re.compile(
    r'(?<![\w.$#])(?:(?:current|session|system)_(?:user|role|schema|catalog|database)|ora_\w+|sessiontimezone)(?![\w$#])',
    re.IGNORECASE,
)
#: A relation of the database's own, some of which it fills for each session or by what the user may see, and a
#: temporary one, quoted or not
_RELATION = re.compile(
    r"""(?<![\w$#])(?:
    pg_(?!typeof\b)\w+|(?:information|performance)_schema|duckdb_\w+|sqlite_temp_\w+|sys\s*\.\s*[\w$#]+|g?v_?\$\w+
    |temp\s*\.\s*[\w$#]+|session_(?:privs|roles|context|variables|status)|(?:user|role|all|dba)_\w*privs
    |nls_(?:session|database|instance)_parameters
    )(?![\w$#])""",
    re.IGNORECASE | re.VERBOSE,
)
#: Oracle's views of what the user owns or may see, whose names an app's table may have elsewhere
_ORACLE = re.compile(
    r"""(?<![\w$#])(?:user|all)_(?:users|objects|tables|tab_\w+|views|synonyms|sequences|constraints|cons_columns|indexes
    |ind_\w+|policies|source|triggers|types|segments|catalog|dependencies|procedures|proxies|ts_quotas|jobs|errors|lobs
    |db_links|mviews|tablespaces|scheduler_\w+|arguments|recyclebin|directories|queues|libraries|col_comments|part_(?:tables|indexes|\w+_columns)
    |external_tables|object_tables|nested_tables|clusters|type_(?:attrs|methods|versions)|refresh)(?![\w$#])""",
    re.IGNORECASE | re.VERBOSE,
)
#: SQL Server's views of what the user may see, which it finds without their schema
_SQL_SERVER = re.compile(
    r"""(?<![\w$#])sys(?:altfiles|cacheobjects|columns|comments|configures|constraints|curconfigs|databases|depends|devices
    |filegroups|files|foreignkeys|fulltextcatalogs|indexes|indexkeys|lockinfo|logins|members|messages|objects|oledbusers
    |opentapes|perfinfo|permissions|processes|protects|references|remotelogins|servers|types|users)(?![\w$#])""",
    re.IGNORECASE | re.VERBOSE,
)
#: A name given to a value, which asks nothing
_CALLED_SO = re.compile(r'\bas\s+[\w$#]+', re.IGNORECASE)
#: The words for the user that other databases take for a plain name, as of a table
_USER = re.compile(r'(?<![\w.$#])(?:user|uid)(?![\w$#])', re.IGNORECASE)
_WORDS: dict[str, tuple[re.Pattern[str], ...]] = dict.fromkeys(('mysql', 'mariadb', 'sqlite'), (_WHO,))
_RELATIONS = {'oracle': (_RELATION, _ORACLE), 'mssql': (_RELATION, _SQL_SERVER)}
#: The place of a value, which is no operator: ``?``, ``%s``, ``%(name)s``, ``:name`` and ``$1``
_PLACE = re.compile(r'%\([\w ]+\)s|%s|(?<!:):\w+|\$\d+|\?')
#: PostgreSQL's drivers get no ``?``: it is an operator there, as in ``?|``
_PLACE_ON = {'postgresql': re.compile(r'%\([\w ]+\)s|%s|(?<!:):\w+|\$\d+')}
#: The operators known to compare and compute for everybody alike. Another may be one the app made, or a variable of the
#: session (``@tenant``)
_OPERATOR = re.compile(r'[-+*/<>=~!@#%^&|?:]+')
OPERATORS = frozenset(
    ' '.join(
        (
            '= == <> != < > <= >= <=> + - * / // % %% ^ ** & | || # ~ << >> ~* !~ !~* ~~ ~~* !~~ !~~* :: : := => ^@ *=',
            '-> ->> #> #>> @> <@ ? ?| ?& && @@ @@@ <-> <#> <+> <~> <%> <<-> <->> ~=',
        )
    ).split()
)
_TAKES_A_SIGN = re.compile(r'[~!@#%^&|?]')
_JOINS_A_SIGN = frozenset(('postgresql', 'duckdb'))
#: What PostgreSQL has no operator of its own for, so that one is the app's
_NOT_ON = {'postgresql': frozenset(('==', '//', '**'))}
#: Where ``@`` starts a variable of the session or of the server
_AT_IS_A_VARIABLE = frozenset(('mysql', 'mariadb', 'mssql'))


def asks_the_session(sql: str, dialect: str) -> str | None:
    """What in ``sql`` may answer two users differently on ``dialect``, in words for the log: a function, an operator or
    a relation not known to answer everybody alike, a value of the session, or SQL that cannot be read. None for none.
    Two users' statements are the same then, and so would be their entry in a cache."""
    listed = _ESCAPE_ON.get(dialect, _ESCAPE).sub('', sql)
    said = _scanned(listed, dialect, _as_name)
    if _READ_ON.get(dialect, _READ_ELSEWHERE).fullmatch(said) is None:
        return 'a comment, a backslash, a dollar quote or another sign, which the library does not read past'
    return _relation(listed, dialect) or _named(said, dialect) or _unknown(said, dialect)


class Name(NamedTuple):
    """A name in a statement that may be a table's, in lower case, and as the statement writes it."""

    schema: str  #: empty where the statement names none
    name: str
    written: str


#: A name in the quotes of any database, and several with points between them
_PART = r'(?:"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[(?:[^\]]|\]\])*\]|[^\W\d][\w$#]*)'
_NAMES = re.compile(rf"'(?:[^']|'')*'|{_PART}(?:\s*\.\s*{_PART})*")
_PARTS = re.compile(_PART)
_READ_FROM = re.compile(rf'\b(?:from|join)\s+((?:{_PART}\s*\.\s*)*{_PART})', re.IGNORECASE)
#: A name with two points or more behind it, as SQL Server's ``other.dbo.docs`` and ``other..docs``
_OF_THREE = re.compile(rf"'(?:[^']|'')*'|({_PART})(?=(?:\s*\.\s*(?:{_PART})?){{2}})(?:\s*\.\s*(?:{_PART})?)+")


def names_in(sql: str, dialect: str) -> frozenset[Name]:
    """Every name in ``sql`` that may be a table's: each before a point, of ``org.docs.id`` ``org`` and ``org.docs``,
    also the last."""
    listed = _scanned(sql, dialect, lambda quoted: quoted[0])
    named = (found[0] for found in _NAMES.finditer(listed) if not found[0].startswith("'"))
    return frozenset(name for each in named for name in _of_parts(_PARTS.findall(each)))


def databases_in(sql: str) -> frozenset[Name]:
    """The first name of each three with points between them in ``sql`` of SQL Server: a schema's before a table and a
    column, or a database's."""
    firsts = (found[1] for found in _OF_THREE.finditer(sql) if found[1])
    return frozenset(chain.from_iterable(_of_parts([first]) for first in firsts))


def tables_in(sql: str) -> frozenset[str]:
    """The names right after a ``FROM`` or a ``JOIN``, as ``sql`` writes them, for a line in the log."""
    return frozenset(_READ_FROM.findall(sql))


def _of_parts(parts: list[str]) -> Iterator[Name]:
    bare = [part if part[0] not in '"`[' else part[1:-1].replace(part[-1] * 2, part[-1]) for part in parts]
    for before, name in zip(['', *bare], bare, strict=False):
        yield Name(before.lower(), name.lower(), name)


def _scanned(sql: str, dialect: str, write: Callable[[re.Match[str]], str]) -> str:
    """``sql`` with each quoted text or name as ``write`` gives it, also in what surrounds the values of a list."""
    quoted = _QUOTED_ON.get(dialect, _QUOTED)

    def written(found: re.Match[str]) -> str:
        return quoted.sub(write, _as_list(found)) if found[0].startswith('__') else write(found)

    return quoted.sub(written, sql)


def _relation(listed: str, dialect: str) -> str | None:
    """The first relation of the database's own, in quotes too, as Django writes every table."""
    bare = _scanned(listed, dialect, _unquoted)
    found = next(filter(None, (each.search(bare) for each in _RELATIONS.get(dialect, (_RELATION,)))), None)
    return None if found is None else f'the relation {found[0]}'


def _as_list(marked: re.Match[str]) -> str:
    return marked[0].strip('_[]').replace('~~', ' ').replace(':', ' ')


def _as_name(quoted: re.Match[str]) -> str:
    return '\\' if '\\' in quoted[0] else _NAME


def _unquoted(quoted: re.Match[str]) -> str:
    """The name in ``quoted``, which may touch the word beside it, and nothing of a text."""
    return "''" if quoted[0].startswith("'") else f' {quoted[0][1:-1]} '


def _named(said: str, dialect: str) -> str | None:
    """The first word of ``said`` for a value of the session or a relation of the database's own."""
    if '@' in said and dialect in _AT_IS_A_VARIABLE:
        return 'a variable'
    values = _CALLED_SO.sub('as', said)
    who = next(filter(None, (each.search(values) for each in _WORDS.get(dialect, (_WHO, _USER)))), None)
    return None if who is None else f'the word {who[0]}'


def _unknown(said: str, dialect: str) -> str | None:
    """The first function or operator of ``said`` that is not known."""
    return _unknown_function(said, _KNOWN_ON.get(dialect, FOR_ALL)) or _unknown_operator(said, dialect)


def _unknown_function(said: str, known: frozenset[str]) -> str | None:
    called = (each[0].rstrip(' \t\n(') for each in _CALLED.finditer(_TABLE.sub('as ', said)))
    function = next((name for name in called if name.lower() not in known), None)
    return None if function is None else f'the function {function}'.replace(_NAME, 'with a quoted name')


def _unknown_operator(said: str, dialect: str) -> str | None:
    marks = (each[0] for each in _OPERATOR.finditer(_PLACE_ON.get(dialect, _PLACE).sub(' ', said)))
    operator = next((mark for mark in marks if not _is_known(mark, dialect)), None)
    return None if operator is None else f'the operator {operator}'


def _is_known(mark: str, dialect: str) -> bool:
    """Whether ``mark`` is an operator known, also with a sign after it (``=-1``), which PostgreSQL takes for a part of
    one that holds any of some other signs (``@@-``)."""
    joined = dialect in _JOINS_A_SIGN and _TAKES_A_SIGN.search(mark) is not None
    known = OPERATORS - _NOT_ON.get(dialect, frozenset())
    return mark in known or (mark.rstrip('-+') in known and not joined)
