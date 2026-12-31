"""The models of tests/test_django.py. Their tables are created and dropped by its `books` fixture, not by migrations."""

from typing import Any
from typing import ClassVar

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models


class Author(models.Model):
    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Author']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_author'


class Profile(models.Model):
    """An author's profile, one to one: a path across it never repeats an author."""

    author = models.OneToOneField(Author, on_delete=models.CASCADE)
    city = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Profile']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_profile'


class Shelf(models.Model):
    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Shelf']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_shelf'


class Note(models.Model):
    """A note on any object, through a generic foreign key: Book reaches its notes through a GenericRelation."""

    text = models.CharField(max_length=50)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')

    objects: ClassVar[models.Manager['Note']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_note'


class Tag(models.Model):
    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Tag']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_tag'


class UpperField(models.CharField):
    """A field with a converter of its own, as a custom or an encrypted field has: Django runs `from_db_value` on each
    value it reads, SQL that DjangoTable runs does not."""

    def from_db_value(self, value: str | None, expression: Any, connection: Any) -> str | None:
        return None if value is None else value.upper()


class LowerUpper(UpperField):
    """A field that inherits its converter: its own class defines no `from_db_value`, its parent does."""


class Coded(models.Model):
    """A model that shows its key in another form than it stores it, as an app that hides its ids does."""

    code = UpperField(max_length=20, primary_key=True)

    objects: ClassVar[models.Manager['Coded']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_coded'


class CodedChild(Coded):
    """Its key is a relation to the key of `Coded` (multi-table inheritance)."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        db_table = 'dtb_test_dj_coded_child'


class Slugged(models.Model):
    slug = UpperField(max_length=20, unique=True)

    objects: ClassVar[models.Manager['Slugged']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_slugged'


class Ring(models.Model):
    """A key that is a relation to its own model, which holds no value; it has no table."""

    ring = models.OneToOneField('self', models.CASCADE, primary_key=True)

    class Meta:
        managed = False


class CodedLink(models.Model):
    coded = models.ForeignKey(Coded, models.CASCADE, related_name='links')
    child = models.ForeignKey(CodedChild, models.CASCADE, null=True, related_name='child_links')
    slugged = models.ForeignKey(Slugged, models.CASCADE, to_field='slug', null=True)

    objects: ClassVar[models.Manager['CodedLink']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_coded_link'


class InPrintManager(models.Manager['Book']):
    """A manager that limits the rows, as a manager or a permission QuerySet of an app does."""

    def get_queryset(self) -> models.QuerySet['Book']:
        return super().get_queryset().filter(in_print=True)


class Book(models.Model):
    title = models.CharField(max_length=80)
    author = models.ForeignKey(Author, on_delete=models.CASCADE, null=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    published = models.DateField(null=True)
    stamped = models.DateTimeField(null=True)
    in_print = models.BooleanField(null=True)
    pages = models.IntegerField(null=True)
    tags = models.ManyToManyField(Tag)
    shelves = models.ManyToManyField(Shelf, through='Placement')
    notes = GenericRelation(Note, related_query_name='noted_book')
    meta = models.JSONField(null=True)
    code = UpperField(max_length=10, null=True)
    lower_code = LowerUpper(max_length=10, null=True)
    took = models.DurationField(null=True)
    blob = models.BinaryField(null=True)
    ref = models.UUIDField(null=True)

    objects: ClassVar[models.Manager['Book']] = models.Manager()
    in_print_books: ClassVar[InPrintManager] = InPrintManager()

    class Meta:
        db_table = 'dtb_test_dj_book'


class TitledBook(Book):
    """`Book` in a default order of its own (`Meta.ordering`), a proxy over the same table, for the test that the
    table's rows carry no such order where it selects them by key (#523, #524)."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        proxy = True
        ordering = ('-title',)


class OnceManager(models.Manager['Book']):
    def get_queryset(self) -> models.QuerySet['Book']:
        return super().get_queryset().distinct()


class OnceBook(Book):
    """`Book` under a default manager that is distinct, a proxy over the same table."""

    objects: ClassVar[models.Manager['Book']] = OnceManager()  # pyright: ignore[reportIncompatibleVariableOverride]

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        proxy = True


class Unfilled(models.Model):
    """An unmanaged model over a view that gives NULL for a title the model declares filled."""

    title = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Unfilled']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_dj_unfilled'


class UnfilledProxy(Unfilled):
    """A proxy of it, which Django calls managed."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        proxy = True


class Reckoned(models.Model):
    """A number and its double, which the database computes: Django writes no NOT NULL for it. Its table is created by
    the test that reads it."""

    n = models.IntegerField(null=True)
    double: ClassVar[Any] = models.GeneratedField(
        expression=models.F('n') * 2, output_field=models.IntegerField(), db_persist=True
    )

    objects: ClassVar[models.Manager['Reckoned']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_reckoned'


class Placement(models.Model):
    """A book on a shelf: the `through` model of Book.shelves."""

    book = models.ForeignKey(Book, on_delete=models.CASCADE)
    shelf = models.ForeignKey(Shelf, on_delete=models.CASCADE)
    position = models.IntegerField()

    objects: ClassVar[models.Manager['Placement']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_placement'


class Novel(Book):
    """A book of a kind, by multi-table inheritance: its rows join the book's own."""

    genre = models.CharField(max_length=50)  # its table is the app label's dtb_test_dj_novel (apps.py)


class RefRow(models.Model):
    """The reference property's table (tests/test_reference_properties.py, `reference_rows`), which its fixture creates
    and fills through SQLAlchemy: the property answers each request through DjangoTable over it too."""

    id = models.IntegerField(primary_key=True)
    s = models.CharField(max_length=20, null=True)
    t = models.CharField(max_length=20, null=True)
    n = models.BigIntegerField(null=True)
    d = models.DateField(null=True)
    b = models.BooleanField(null=True)
    m = models.DecimalField(max_digits=20, decimal_places=2, null=True)

    objects: ClassVar[models.Manager['RefRow']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_tags'


class VectorField(models.Field):  # pyright: ignore[reportMissingTypeArgument]  # a column type only, never read
    """A pgvector `vector(n)` column without pgvector's Python package (PRD-D25 needs none): the type its table has.
    Like pgvector-python's `VectorField`, it converts what it reads in Python (`from_db_value`), which DjangoTable
    refuses for a column's value; search by meaning never selects the vector as a value, so it must take this field."""

    def __init__(self, *args: Any, dimensions: int = 3, **kwargs: Any) -> None:
        self.dimensions = dimensions
        super().__init__(*args, **kwargs)

    def db_type(self, connection: Any) -> str:
        return f'vector({self.dimensions})'

    def from_db_value(self, value: str | None, expression: Any, connection: Any) -> list[float] | None:
        """pgvector's text (`[1,2,3]`) as numbers, as pgvector-python's field reads it."""
        return None if value is None else [float(each) for each in value.strip('[]').split(',')]


class VecItem(models.Model):
    """The table of tests/test_sql_vector.py, `dtb_test_vec_items`, which its tests create through SQLAlchemy:
    DjangoTable answers a query vector over it as SQLTable does (#573)."""

    id = models.IntegerField(primary_key=True)
    label = models.CharField(max_length=20, null=True)
    team = models.CharField(max_length=10, null=True)
    active = models.BooleanField(null=True)
    v = VectorField(null=True)

    objects: ClassVar[models.Manager['VecItem']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_items'


class VecColumnItem(models.Model):
    """`dtb_test_vec_items` as the declaration check's tests of tests/test_sql_vector.py create it (`created`), its
    vector column `embedding` read by a field of another name, `meaning` (`db_column`): DjangoTable's check looks the
    column up by the name the database has (#587)."""

    id = models.IntegerField(primary_key=True)
    label = models.CharField(max_length=20, null=True)
    team = models.CharField(max_length=10, null=True)
    meaning = VectorField(db_column='embedding', null=True)

    objects: ClassVar[models.Manager['VecColumnItem']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_items'


class VecLink(models.Model):
    """A row that reaches a `VecColumnItem` by a forward relation, over `dtb_test_vec_keys` as the test of a forward
    path in tests/test_sql_vector.py creates it: a vector field across a path is checked by no table (#587)."""

    id = models.IntegerField(primary_key=True)
    item = models.ForeignKey(VecColumnItem, on_delete=models.DO_NOTHING, null=True)

    objects: ClassVar[models.Manager['VecLink']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_keys'


class VecMember(VecItem):
    """A multi-table subclass of `VecItem`, over `dtb_test_vec_keys` as the test of a filter inside a QuerySet's joins
    creates it: its rows are some of `VecItem`'s, whose table holds the vector (#704)."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        managed = False
        db_table = 'dtb_test_vec_keys'


class VecItemProxy(VecItem):
    """A proxy of `VecItem`: the same rows of the same table (#704)."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        proxy = True


class VecMemberProxy(VecMember):
    """A proxy of `VecMember`, whose rows are some of `VecItem`'s as `VecMember`'s are (#704)."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        proxy = True


class VecProxyMember(VecItemProxy):
    """A multi-table subclass of a proxy, over the same table as `VecMember`: its parent is `VecItem` (#704)."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        managed = False
        db_table = 'dtb_test_vec_keys'


class VecNumbered(VecItem):
    """A multi-table subclass of `VecItem` with a key of its own beside the pointer to its parent, over the same table
    as `VecMember` (#704)."""

    number = models.IntegerField(primary_key=True)
    vecitem_ptr = models.OneToOneField(VecItem, on_delete=models.DO_NOTHING, parent_link=True)

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        managed = False
        db_table = 'dtb_test_vec_keys'


class VecNumberedText(models.Model):
    """A row that names a `VecNumbered` by its own key, over the same table as `VecNote`."""

    id = models.IntegerField(primary_key=True)
    numbered = models.ForeignKey(VecNumbered, models.DO_NOTHING, db_column='parent_id', related_name='texts')
    body = VectorField()

    objects: ClassVar[models.Manager['VecNumberedText']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_chunks'


class VecNumberedSub(VecNumbered):
    """A multi-table subclass of `VecNumbered`, keyed as it is, over `dtb_test_vec_tags`: its pointer to its parent is
    its key, and its parent's pointer to `VecItem` is not (#704)."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        managed = False
        db_table = 'dtb_test_vec_tags'


class VecNote(models.Model):
    """A row that names a `VecItem` by a foreign key that may be null, over `dtb_test_vec_chunks`, a table whose name
    sorts before the items' own (#704)."""

    id = models.IntegerField(primary_key=True)
    item = models.ForeignKey(VecItem, models.DO_NOTHING, db_column='parent_id', null=True, related_name='+')

    objects: ClassVar[models.Manager['VecNote']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_chunks'


class VecProxyNote(models.Model):
    """A row that names a `VecItem` through its proxy, over the same table as `VecNote`."""

    id = models.IntegerField(primary_key=True)
    item = models.ForeignKey(VecItemProxy, models.DO_NOTHING, db_column='parent_id', related_name='proxy_notes')
    body = models.TextField(null=True)

    objects: ClassVar[models.Manager['VecProxyNote']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_chunks'


class VecMention(models.Model):
    """A row that names a `VecItem` by a foreign key that is not null, over the same table as `VecMember` (#704)."""

    id = models.IntegerField(primary_key=True)
    doc = models.ForeignKey(VecItem, on_delete=models.DO_NOTHING, related_name='mentions')

    objects: ClassVar[models.Manager['VecMention']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_keys'


class VecQuotedItem(models.Model):
    """`VecColumnItem` named by a `db_table` that is quoted already, Django's way to name a schema
    (`'public"."dtb_test_vec_items'`): DjangoTable's check cannot name such a table and says so (#587)."""

    id = models.IntegerField(primary_key=True)
    meaning = VectorField(db_column='embedding', null=True)

    objects: ClassVar[models.Manager['VecQuotedItem']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'public"."dtb_test_vec_items'


class VecDocument(models.Model):
    """The parents of child vectors in tests/test_sql_vector.py (PRD-D26), `dtb_test_vec_items` as its `parents`
    table holds them: a key, a label and a team, no vector column of their own. Their vectors are their chunks'
    (`VecChunk`, reached by the reverse foreign key `chunks`)."""

    id = models.IntegerField(primary_key=True)
    label = models.CharField(max_length=20, null=True)
    team = models.CharField(max_length=10, null=True)

    objects: ClassVar[models.Manager['VecDocument']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_items'


class VecChunk(models.Model):
    """The child rows of `VecDocument`, `dtb_test_vec_chunks` as tests/test_sql_vector.py's `chunks` table holds
    them (PRD-D26). Each field reads a column of another name (`db_column`): the foreign key `document` the column
    `parent_id` (its `attname` would be `document_id`), the vector field `meaning` the column `embedding`, so a
    child read by a field's name instead of its column finds no such column. `body` and `hidden` are the text a row
    shows of its nearest chunk and the flag that hides a chunk (#682); only the tests that read them create them
    (`shown_chunks` in tests/test_sql_vector.py, `VEC_TABLES` in tests/test_django.py). Its default order, across the
    foreign key, is one the child rows a request reads must not carry (#682)."""

    id = models.IntegerField(primary_key=True)
    document = models.ForeignKey(VecDocument, models.DO_NOTHING, db_column='parent_id', related_name='chunks')
    meaning = VectorField(db_column='embedding', null=True)
    body = models.CharField(max_length=40, null=True)
    hidden = models.BooleanField(null=True)

    objects: ClassVar[models.Manager['VecChunk']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_chunks'
        ordering = ('document__label', '-id')


class VisibleChunkManager(models.Manager['VisibleChunk']):
    """A soft-delete manager, as an app hides its deleted rows: the default manager of `VisibleChunk`, so the chunks
    it hides are no chunks of a document to the app (#678)."""

    def get_queryset(self) -> models.QuerySet['VisibleChunk']:
        return super().get_queryset().filter(hidden=False)


class VisibleChunk(models.Model):
    """`VecChunk`'s rows, `dtb_test_vec_chunks`, under a default manager that hides each chunk marked `hidden`
    (`VisibleChunkManager`): `VecDocument` reaches them by the reverse foreign key `visible_chunks`, which a full-text
    ranking over the child texts reads through that manager (#678). tests/test_django.py creates the table on every
    leg (`VEC_TABLES`)."""

    id = models.IntegerField(primary_key=True)
    document = models.ForeignKey(VecDocument, models.DO_NOTHING, db_column='parent_id', related_name='visible_chunks')
    body = models.CharField(max_length=40, null=True)
    hidden = models.BooleanField(null=True)

    objects: ClassVar[VisibleChunkManager] = VisibleChunkManager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_chunks'


def _words_field() -> 'models.Field[Any, Any]':  # quoted: Django's Field takes no subscript at run time before 3.14
    """A PostgreSQL `tsvector` column `words`, as django.contrib.postgres's `SearchVectorField` declares one; that
    module imports a PostgreSQL driver, which only the PostgreSQL legs install, so another leg (which never reads the
    field) declares a text field in its place."""
    try:
        from django.contrib.postgres.search import SearchVectorField
    except ImportError:  # no PostgreSQL driver: not a PostgreSQL leg
        return models.TextField(null=True, db_column='words')
    return SearchVectorField(null=True, db_column='words')


class VecPassage(models.Model):
    """The child texts of `VecItem` (#678), `dtb_test_vec_chunks` as tests/test_sql_vector.py's `chunk_texts` holds
    them on PostgreSQL: the foreign key `item` the column `parent_id`, the text `body`, and its generated tsvector
    `words`, read by the field `search_vector`. `VecItem` reaches them by the reverse foreign key `chunks`, the name
    docs/usage.md's recipe gives it."""

    id = models.IntegerField(primary_key=True)
    item = models.ForeignKey(VecItem, models.DO_NOTHING, db_column='parent_id', related_name='chunks')
    body = models.TextField(null=True)
    search_vector = _words_field()

    objects: ClassVar[models.Manager['VecPassage']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_chunks'


class Folder(models.Model):
    """A model reaching `Leaf`'s vector field by each relation PRD-D26 names, for the tests of what DjangoTable takes
    and refuses as child vectors when it is built; its table is never created. `leaves` is the shape taken (a
    reverse foreign key to the primary key); `summary` a reverse one-to-one, a single value; `tags` a many-to-many,
    `notes` a GenericRelation, `keyed_leaves` a reverse foreign key to `slug`, `children` a reverse foreign key from
    the model to itself, `up` a hop before `leaves`, and `Leaf.source` a hop after it, each refused. `sourced` (from
    `Leaf.source`) is a reverse foreign key of the shape taken, and `parts` one from a model whose primary key is two
    columns (#682)."""

    slug = models.CharField(max_length=20, unique=True)
    up = models.ForeignKey('self', models.DO_NOTHING, null=True, related_name='children')
    embedding = VectorField(null=True)
    tags = models.ManyToManyField('Leaf', related_name='tagged')
    notes = GenericRelation('Leaf')

    objects: ClassVar[models.Manager['Folder']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_dj_folder'


class Leaf(models.Model):
    """A row with a vector that `Folder` reaches by every relation of its docstring: each refused path ends at the
    same field `embedding` as the path taken, `leaves__embedding`, so only the relation tells them apart. `label` and
    `hidden` are a field a row may show of its nearest leaf and the flag a filter of the leaves reads (#682); `meta`
    (converted in Python), `address`, `attachment` and `took` (types DjangoTable does not read) are fields it may not
    show. Its table is never created."""

    folder = models.ForeignKey(Folder, models.DO_NOTHING, related_name='leaves')
    keyed = models.ForeignKey(Folder, models.DO_NOTHING, to_field='slug', null=True, related_name='keyed_leaves')
    sole = models.OneToOneField(Folder, models.DO_NOTHING, null=True, related_name='summary')
    source = models.ForeignKey(Folder, models.DO_NOTHING, null=True, related_name='sourced')
    slug_ref = models.CharField(max_length=20, null=True)
    #: a relation by a column of its own, which no foreign key is: its reverse is no reverse foreign key
    linked = models.ForeignObject(
        Folder, models.DO_NOTHING, from_fields=['slug_ref'], to_fields=['slug'], related_name='linked_leaves'
    )
    content_type = models.ForeignKey(ContentType, models.DO_NOTHING, null=True, related_name='+')
    object_id = models.PositiveIntegerField(null=True)
    owner = GenericForeignKey('content_type', 'object_id')
    embedding = VectorField(null=True)
    label = models.CharField(max_length=20, null=True)
    hidden = models.BooleanField(null=True)
    meta = models.JSONField(null=True)
    address = models.GenericIPAddressField(null=True)
    attachment = models.FileField(null=True)
    took = models.DurationField(null=True)

    objects: ClassVar[models.Manager['Leaf']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_dj_leaf'


class PartLeaf(models.Model):
    """A child row of `Folder` (`parts`) whose primary key is two columns, its folder and its position: child vectors
    of it are taken, and a nearest part's fields have no key of one column to decide a tie by (#682). Its table is
    never created."""

    pk = models.CompositePrimaryKey('folder_id', 'position')
    folder = models.ForeignKey(Folder, models.DO_NOTHING, related_name='parts')
    position = models.IntegerField()
    label = models.CharField(max_length=20, null=True)
    embedding = VectorField(null=True)

    objects: ClassVar[models.Manager['PartLeaf']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_dj_part_leaf'


class QuotedLeaf(models.Model):
    """A child row of `Folder` (`quoted_leaves`) in a table declared quoted, Django's way to name a schema, which the
    library cannot name in its own SQL. Its table is never created."""

    folder = models.ForeignKey(Folder, models.DO_NOTHING, related_name='quoted_leaves')
    embedding = VectorField(null=True)

    objects: ClassVar[models.Manager['QuotedLeaf']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'reports"."dtb_test_dj_quoted_leaf'


class LeafBase(models.Model):
    """A row whose vector field the multi-table subclass `InheritedLeaf` inherits: the field's column is in this
    table, not in the subclass's. Its table is never created."""

    embedding = VectorField(null=True)

    objects: ClassVar[models.Manager['LeafBase']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_dj_leaf_base'


class InheritedLeaf(LeafBase):
    """A child row of `Folder` (`inherited_leaves`) whose vector field is its parent model's, in `LeafBase`'s table:
    refused as child vectors, which read one table. Its table is never created."""

    folder = models.ForeignKey(Folder, models.DO_NOTHING, related_name='inherited_leaves')

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        managed = False
        db_table = 'dtb_test_dj_inherited_leaf'


class SubFolder(Folder):
    """A multi-table subclass of `Folder`, whose primary key is its pointer to `Folder`: `Leaf.folder` points at
    `Folder`'s key, which holds the same values, so `leaves__embedding` names child vectors of it too. Its table is
    never created."""

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]  # Django reads each model's own Meta
        managed = False
        db_table = 'dtb_test_dj_sub_folder'


class Deed(models.Model):
    """A document whose owner and creator are both authors, so that one relation can take the other's table. Its key is
    not its first column."""

    place = models.IntegerField(default=99)
    id = models.BigAutoField(primary_key=True)
    owner = models.ForeignKey(Author, models.CASCADE, related_name='+')
    creator = models.ForeignKey(Author, models.CASCADE, related_name='+')
    readers = models.ManyToManyField(Author)

    objects: ClassVar[models.Manager['Deed']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_deed'


class Member(models.Model):
    """The model of docs/django.md's view, which tests/test_recipes.py runs."""

    email = models.EmailField()
    joined = models.DateField()
    is_active = models.BooleanField(default=True)

    objects: ClassVar[models.Manager['Member']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_member'


class Ghost(models.Model):
    """A model whose table is never created: a fetch over it fails at the database."""

    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Ghost']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_dj_ghost'
