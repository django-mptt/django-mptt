===================
Models and Managers
===================

.. contents::
   :depth: 3


Setting up a Django model for MPTT
==================================

Start with a basic subclass of MPTTModel, something like this::

    from django.db import models
    from mptt.models import MPTTModel, TreeForeignKey

    class Genre(MPTTModel):
        name = models.CharField(max_length=50, unique=True)
        parent = TreeForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='children')

You must define a parent field which is a ``ForeignKey`` to ``'self'``, see
`The parent field`_ for the requirements. You can call it something different if
you want - see `Model Options`_ below.

Because you're inheriting from MPTTModel, your model will also have a number of
other fields: ``level``, ``lft``, ``rght``, and ``tree_id``. Most of the time
you won't need to use these fields directly, but it's helpful to know they're there.

Please note that if you are using multi-inheritance, MPTTModel should usually be the first class to be inherited from::

    class Genre(MPTTModel,Foo,Bar):
        name = models.CharField(max_length=50, unique=True)

Since MPTTModel inherits from ``models.Model``, this is very important when you have "diamond-style" multiple inheritance : you inherit from two Models that both inherit from the same base class (e.g. ``models.Model``) . In that case, If MPTTModel is not the first Model, you may get errors at Model validation, like ``AttributeError: 'NoneType' object has no attribute 'name'``.

.. _parent-field:

The parent field
================

The parent field

* must be a ``ForeignKey`` to ``'self'``. ``TreeForeignKey`` is recommended, it
  only differs in how form fields show the choices. A one-to-one field would
  allow only one child per node, a many-to-many field doesn't make a tree.
* must have ``null=True``, root nodes have no parent. Add ``blank=True`` to
  create root nodes in forms and the admin.
* should have ``CASCADE``, ``PROTECT`` or ``RESTRICT`` as ``on_delete``, see
  below.
* may refer to another field than the primary key with ``to_field``. Besides
  being unique, as Django demands, that field must have a value for every node
  which has children: below a node where it's ``NULL``, the children look like
  root nodes and the tree is broken. Don't change the value while the node has
  children, their parent links would still have the old one.

A ``related_name`` is optional, django-mptt doesn't use it.

With an ``on_delete`` such as ``SET_NULL``, Django changes the parent of a
deleted node's children without moving them, which breaks the tree. The system
check ``mptt.W001`` warns about that. To keep the children, move them before
deleting the node, e.g. up to its parent::

    with transaction.atomic():
        node = Genre.objects.get(pk=pk)
        for child in node.get_children():
            child.parent = node.parent
            child.save()
        node.delete()

If your project always does that, you can silence the warning with Django's
``SILENCED_SYSTEM_CHECKS`` setting.


Model Options
=============

Sometimes you might want to change the names of the above fields, for instance if
you've already got a field named ``level`` and you want to avoid conflicts.

To change the names, create an ``MPTTMeta`` class inside your class::

    class Genre(MPTTModel):
        name = models.CharField(max_length=50, unique=True)
        parent = TreeForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='children')

        class MPTTMeta:
            level_attr = 'mptt_level'
            order_insertion_by=['name']

The available options for the MPTTMeta class are:

``parent_attr``
   The name of a field which relates the model back to itself such that
   each instance can be a child of another instance. Defaults to
   ``'parent'``.

   Users are responsible for setting this field up on the model class (see
   `The parent field`_), which can be done like so::

      parent = TreeForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='children')

For the following four arguments, if fields with the given names do not
exist, they will be added to the model dynamically:

``left_attr``
   The name of a field which contains the left tree node edge indicator,
   which should be a ``PositiveIntegerField``. Defaults to ``'lft'``.

``right_attr``
   The name of a field which contains the right tree node edge
   indicator, which should be a ``PositiveIntegerField``. Defaults to
   ``'rght'``.

``tree_id_attr``
   The name of a field which contains the tree id of each node, which
   should be a ``PositiveIntegerField``. Defaults to ``'tree_id'``.

   Items which do not have a parent are considered to be "root" nodes in
   the tree and will be allocated a new tree id. All descendants of root
   nodes will be given the same tree id as their root node.

``level_attr``
   The name of a field which contains the (zero-based) level at which an
   item sits in the tree, which should be a ``PositiveIntegerField``.
   Defaults to ``'level'``.

   For example, root nodes would have a level of ``0`` and their
   immediate children would have have a level of ``1``.

``order_insertion_by``
   A list of field names which should define ordering when new tree
   nodes are being inserted or existing nodes are being reparented, with
   the most significant ordering field name first. Defaults to ``[]``.

   It is assumed that any field identified as defining ordering will
   never be ``NULL`` in the database.

   .. note::

      This will require an extra database query to determine
      where nodes should be positioned when they are being saved. This
      option is handy if you're maintaining mostly static structures, such
      as trees of categories, which should always be in alphabetical order.


   .. warning::

      Please take extra caution in case you keep the references to the
      in-database objects when using this field. In cases of insertion
      or other updates, where ``django-mptt`` will need to re-order the
      tree you will most likely be left with dangling references.
      Please see :ref:`order_insertion_by_gotcha` for details.

Registration of existing models
===============================

The preferred way to do model registration in ``django-mptt`` is by subclassing ``MPTTModel``.

However, sometimes that doesn't quite work. For instance, suppose you want to modify Django's Group model to be hierarchical.

You can't subclass MPTTModel without modifying the Group source. Instead, you can do::

    import mptt
    from mptt.fields import TreeForeignKey
    from django.contrib.auth.models import Group

    # add a parent foreign key
    TreeForeignKey(Group, on_delete=models.CASCADE, blank=True, null=True).contribute_to_class(Group, 'parent')

    mptt.register(Group, order_insertion_by=['name'])


MPTTModel instance methods
==========================

Subclasses of MPTTModel have the following instance methods:

``get_ancestors(ascending=False, include_self=False)``
------------------------------------------------------

Creates a ``QuerySet`` containing the ancestors of the model instance.

These default to being in descending order (root ancestor first,
immediate parent last); passing ``True`` for the ``ascending`` argument
will reverse the ordering (immediate parent first, root ancestor last).

If ``include_self`` is ``True``, the ``QuerySet`` will also include the
model instance itself.

Raises a ``ValueError`` if the instance isn't saved already.


``get_children()``
------------------

Creates a ``QuerySet`` containing the immediate children of the model
instance, in tree order.

The benefit of using this method over the reverse relation provided by
the ORM to the instance's children is that a database query can be
avoided in the case where the instance is a leaf node (it has no
children).

Raises a ``ValueError`` if the instance isn't saved already.


``get_descendants(include_self=False)``
---------------------------------------

Creates a ``QuerySet`` containing descendants of the model instance, in
tree order.

If ``include_self`` is ``True``, the ``QuerySet`` will also include the
model instance itself.

Raises a ``ValueError`` if the instance isn't saved already.


``get_descendant_count()``
--------------------------

Returns the number of descendants the model instance has, based on its
left and right tree node edge indicators. As such, this does not incur
any database access.

``get_family()``
----------------

Returns a ``QuerySet`` containing the ancestors, the model itself
and the descendants, in tree order.

Raises a ``ValueError`` if the instance isn't saved already.


``get_next_sibling()``
----------------------

Returns the model instance's next sibling in the tree, or ``None`` if it
doesn't have a next sibling.

Raises a ``ValueError`` if the instance isn't saved already.


``get_previous_sibling()``
--------------------------

Returns the model instance's previous sibling in the tree, or ``None``
if it doesn't have a previous sibling.

Raises a ``ValueError`` if the instance isn't saved already.


``get_root()``
--------------

Returns the root node of the model instance's tree.

Raises a ``ValueError`` if the instance isn't saved already.


``get_siblings(include_self=False)``
------------------------------------

Creates a ``QuerySet`` containing siblings of the model instance. Root
nodes are considered to be siblings of other root nodes.

If ``include_self`` is ``True``, the ``QuerySet`` will also include the
model instance itself.

Raises a ``ValueError`` if the instance isn't saved already.


``insert_at(target, position='first-child', save=False)``
-----------------------------------------------------------

Positions the model instance (which must not yet have been inserted into
the database) in the tree based on ``target`` and ``position`` (when
appropriate).

If ``save`` is True, the model instance's ``save()`` method will also be
called.

``is_child_node()``
-------------------

Returns ``True`` if the model instance is a child node, ``False``
otherwise.

``is_leaf_node()``
------------------

Returns ``True`` if the model instance is a leaf node (it has no
children), ``False`` otherwise.

``is_root_node()``
------------------

Returns ``True`` if the model instance is a root node, ``False``
otherwise.

.. _`move_to documentation`:

``move_to(target, position='first-child')``
-------------------------------------------

Moves the model instance elsewhere in the tree based on ``target`` and
``position`` (when appropriate). If moved without any exceptions raised,
the signal ``node_moved`` will be sent.

.. note::
   When ``node_moved`` fires, the move is fully complete: the instance
   has already been saved to the database and all MPTT fields (``lft``,
   ``rght``, ``level``, ``tree_id``) reflect the new position. You can
   safely read tree-related attributes from the ``instance`` argument in
   your signal handler. This also applies to ``save()``, which sends
   ``node_moved`` after saving a node whose parent (or
   ``order_insertion_by`` field) has changed. Changes a handler makes to
   ``instance`` are not saved unless the handler saves them. The signal is
   sent inside the transaction of the move: an exception raised by a
   handler rolls the move back, and side effects outside the database
   (e-mails, caches) belong in ``transaction.on_commit()``.

.. note::
   ``save()``, ``move_to()``, ``insert_node(..., save=True)`` and
   ``insert_at(..., save=True)`` run their tree updates and the save of the
   node atomically: if the save fails, e.g. because of a constraint violation
   or an exception in a ``pre_save`` or ``post_save`` handler, the tree
   updates are rolled back too, and the node's in-memory state is restored,
   so the call can be repeated. Saves that run no tree updates (plain saves
   of unmoved nodes, nodes prepared with ``insert_node(save=False)``, most
   inserts inside ``delay_mptt_updates()``) open no transaction and, as in
   plain Django, keep their row when a ``post_save`` handler raises.

.. note::
   The tree fields (and the parent) of the instance and of ``target`` are
   reloaded from the database before the move, so it is safe to call this
   method on instances which have been loaded before other nodes were
   moved. This does not protect against concurrent writes from other
   processes, see :ref:`concurrency`.

If ``target`` is another model instance, it will be used to determine
the type of movement which needs to take place, and will be used as the
basis for positioning the model when it is moved, in combination with
the ``position`` argument.

A ``target`` of ``None`` indicates that the model instance should be
turned into a root node. The ``position`` argument is disregarded in
this case.

Valid values for the ``position`` argument and their effects on movement
are:

   ``'first-child'``
      The instance being moved should have ``target`` set as its new
      parent and be placed as its *first* child in the tree structure.

   ``'last-child'``
      The instance being moved should have ``target`` set as its new
      parent and be placed as its *last* child in the tree structure.

   ``'left'``
      The instance being moved should have ``target``'s parent set as
      its new parent and should be placed *directly before* ``target``
      in the tree structure.

   ``'right'``
      The instance being moved should have ``target``'s parent set as
      its new parent and should be placed *directly after* ``target``
      in the tree structure.

A ``ValueError`` will be raised if an invalid value is given for the
``position`` argument.

Note that some of the moves you could attempt to make with this method
are invalid - for example, trying to make an instance be its own
child or the child of one of its descendants. In these cases, a
``mptt.exceptions.InvalidMove`` exception will be raised.

The instance itself will be also modified as a result of this call, to
reflect the state of its updated tree fields in the database, so it's
safe to go on to save it or use its tree fields after you've called this
method.


``TreeForeignKey``, ``TreeOneToOneField``, ``TreeManyToManyField``
==================================================================

.. versionadded:: 0.5

It's recommended you use ``mptt.fields.TreeForeignKey`` wherever you have a
foreign key to an MPTT model. This includes the ``parent`` link you've just
created on your model.

``TreeForeignKey`` is just like a regular ``ForeignKey`` but it makes the default
form field display choices in tree form.

There are also ``TreeOneToOneField`` and ``TreeManyToManyField`` if you need them.
These may come in useful on other models that relate to your tree model in some way.


.. note::
   You can't use a many-to-many as your 'parent' field. That's because
   the mptt algorithm only handles trees, not arbitrary graphs. A tree where nodes
   can have multiple parents isn't really a tree at all.


The ``TreeManager`` custom manager
==================================

The default manager for an MPTTModel is a ``TreeManager``.

Any ``QuerySet`` created with this manager will be ordered based on the
tree structure, with root nodes appearing in tree id order and their
descendants being ordered in a depth-first fashion.

.. note::
   If you override ``get_queryset()`` in a ``TreeManager`` subclass, start
   from ``super().get_queryset()`` to keep this ordering. A queryset built
   from scratch (e.g. ``MyQuerySet(model=self.model, using=self._db)``) has
   no ordering, so ``MyModel.objects.all()`` returns nodes in database
   order, and ``get_cached_trees()`` and ``{% recursetree %}`` need tree
   order. The tree methods of model instances (``get_children()``,
   ``get_siblings()``, ``get_descendants()``, ``get_family()``,
   ``get_leafnodes()``) and ``root_nodes()`` add the tree ordering if the
   queryset isn't ordered; an ordering chosen by the manager or by
   ``Meta.ordering`` is kept.

.. note::
   If you subclass ``TreeManager`` and filter its ``get_queryset()`` (for
   example to hide unpublished nodes), the tree methods of model instances
   such as ``get_children()`` or ``get_descendants()`` apply that filter, so
   the results may skip nodes. Tree writes (inserting, moving and deleting
   nodes, ``rebuild()``) always ignore the filter, because they need to see
   every node to keep the tree consistent. Proxy models are the exception:
   their tree methods ignore the filter for reads too.

.. note::
   ``bulk_create()`` bypasses ``Model.save()``, so the MPTT tree fields
   (``lft``, ``rght``, ``tree_id``, ``level``) are not populated
   automatically. You must either set them to placeholder values (e.g.
   ``0``) to satisfy any ``NOT NULL`` constraints, then call
   ``MyModel.objects.rebuild()`` afterwards to compute correct values::

       MyModel.objects.bulk_create([
           MyModel(name="foo", parent=None, lft=0, rght=0, tree_id=0, level=0),
           ...
       ])
       MyModel.objects.rebuild()

   Alternatively, use ``build_tree_nodes()`` to pre-compute the tree
   fields before inserting.

Methods
-------

The following manager methods are available:

``disable_mptt_updates()`` and ``delay_mptt_updates()``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

These two methods return context managers, and are both for doing efficient bulk updates of large trees.
See the autogenerated docs for more information:

 * `delay_mptt_updates`_
 * `disable_mptt_updates`_

.. _`delay_mptt_updates`: mptt.managers.html#mptt.managers.TreeManager.delay_mptt_updates
.. _`disable_mptt_updates`: mptt.managers.html#mptt.managers.TreeManager.disable_mptt_updates

.. note::

   ``delay_mptt_updates()`` rebuilds the modified trees from the parent
   links at the end of the block. Sibling order is kept for
   ``order_insertion_by`` and for root nodes (their order is the
   ``tree_id``), but not for ``left`` or ``right`` positions next to a
   non-root node: such nodes end up somewhere among their siblings (#859).
   Use ``order_insertion_by``, or move these nodes outside the block.

``rebuild(batch_size=1000, tree_id=None)``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Rebuilds the mptt fields for the entire table, or only for the tree
``tree_id``. This can be handy:

 * if your tree gets corrupted somehow.
 * After large bulk operations, when you've used ``disable_mptt_updates``

It is recommended to rebuild the tree inside a ``transaction.atomic()`` block
for safety and better performance.
If other processes may modify the tree at the same time, acquire the same
lock as for all other tree writes first, see :ref:`concurrency`.

``check_tree(tree_id=None)``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Checks the stored MPTT fields of all trees (or of the tree ``tree_id``)
against the parent links, and returns a list of problems, one message per
broken tree. It changes nothing; an empty list means every node is
consistent::

    >>> MyModel.objects.check_tree()
    []
    >>> MyModel.objects.check_tree()
    ['tree 3: node 17: rght 12, expected 14']

Only the first problem of a tree is reported, everything after it is off as
well. ``rebuild()`` repairs broken trees. Nodes a filtering manager hides
are checked too. Not checked are the sibling order against
``order_insertion_by`` and gaps between tree ids, neither breaks the tree.

Use it in tests, after bulk operations or writes outside MPTT, or
periodically, to notice a broken tree before it causes wrong results.
``check_tree()`` reads every node of the table, which takes a while for large
tables, and recurses once per tree level: trees deeper than Python's
recursion limit (about 1000 levels) are reported as too deep to check.

Checking the trees with Django's system checks
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

To have ``manage.py check`` report broken trees, register a check with the
``database`` tag, for example in ``myapp/checks.py``, imported from your
``AppConfig.ready()``::

    from django.core import checks
    from django.db import DatabaseError, router

    from myapp.models import Category


    @checks.register(checks.Tags.database)
    def check_mptt_trees(app_configs, databases=None, **kwargs):
        warnings = []
        for alias in databases or []:
            for model in [Category]:
                if not router.allow_migrate_model(alias, model):
                    continue
                try:
                    problems = model.objects.db_manager(alias).check_tree()
                except DatabaseError:  # e.g. the table doesn't exist yet
                    continue
                warnings.extend(
                    checks.Warning(f"Broken tree: {problem}", obj=model, id="myapp.W001")
                    for problem in problems
                )
        return warnings

Django runs checks with the ``database`` tag only when they ask for a
database: ``manage.py check --database default`` and ``manage.py migrate``
(before it migrates, so the table may not exist yet). ``runserver`` doesn't
run them, and WSGI/ASGI servers run no checks at all, so there is no way to
check the trees whenever the app starts. Run
``manage.py check --database default --fail-level WARNING`` in your deployment
script or CI instead; it exits with an error if a tree is broken.

The check returns warnings, not errors: an error would stop ``migrate``, and
a broken tree shouldn't block migrations (or the ``rebuild()`` in one).

``add_related_count(queryset, rel_cls, rel_field, count_attr, cumulative=False, extra_filters={})``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Adds a related item count to a given ``QuerySet`` using its
`extra method`_, for a model which has a relation to this manager's
model.

``rel_cls``
   A Django model class which has a relation to this manager's model.

``rel_field``
   The name of the field in ``rel_cls`` which holds the relation.

``count_attr``
   The name of an attribute which should be added to each item in this
   ``QuerySet``, containing a count of how many instances of ``rel_cls``
   are related to it through ``rel_field``.

``cumulative``
   If ``True``, the count will be for each item and all of its
   descendants, otherwise it will be for each item itself.

``extra_filters``
   Dict with additional parameters filtering the related queryset.


Example usage in the admin
--------------------------

::

    from mptt.admin import DraggableMPTTAdmin
    from .models import Category, Product


    class CategoryAdmin(DraggableMPTTAdmin):
        mptt_indent_field = "name"
        list_display = ('tree_actions', 'indented_title',
                        'related_products_count', 'related_products_cumulative_count')
        list_display_links = ('indented_title',)

        def get_queryset(self, request):
            qs = super().get_queryset(request)

            # Add cumulative product count
            qs = Category.objects.add_related_count(
                    qs,
                    Product,
                    'category',
                    'products_cumulative_count',
                    cumulative=True)

            # Add non cumulative product count
            qs = Category.objects.add_related_count(qs,
                     Product,
                     'categories',
                     'products_count',
                     cumulative=False)
            return qs

        def related_products_count(self, instance):
            return instance.products_count
        related_products_count.short_description = 'Related products (for this specific category)'

        def related_products_cumulative_count(self, instance):
            return instance.products_cumulative_count
        related_products_cumulative_count.short_description = 'Related products (in tree)'



``root_node(tree_id)``
~~~~~~~~~~~~~~~~~~~~~~

Returns the root node of tree with the given id.

``insert_node(node, target, position='last-child', save=False)``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Sets up the tree state for ``node`` (which has not yet been inserted
into in the database) so it will be positioned relative to a given
``target`` node as specified by ``position`` (when appropriate) when it
is inserted, with any necessary space already having been made for it.

A ``target`` of ``None`` indicates that ``node`` should be the last root
node.

If ``save`` is ``True``, ``node``'s ``save()`` method will be called
before it is returned.

``move_node(node, target, position='last-child')``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Moves ``node`` based on ``target``, relative to ``position`` when
appropriate.

A ``target`` of ``None`` indicates that ``node`` should be removed from
its current position and turned into a root node. If ``node`` is a root
node in this case, no action will be taken.

The given ``node`` will be modified to reflect its new tree state in the
database.

For more details, see the `move_to documentation`_ above.

``root_nodes()``
~~~~~~~~~~~~~~~~

Creates a ``QuerySet`` containing root nodes.

.. _`extra method`: https://docs.djangoproject.com/en/dev/ref/models/querysets/#extra-select-none-where-none-params-none-tables-none-order-by-none-select-params-none

Example usage
-------------

In the following examples, we have ``Category`` and ``Question`` models.
``Question`` has a ``category`` field which is a ``TreeForeignKey`` to
``Category``.

Retrieving a list of root Categories which have a ``question_count``
attribute containing the number of Questions associated with each root
and all of its descendants::

   roots = Category.objects.add_related_count(Category.objects.root_nodes(), Question,
                                           'category', 'question_counts',
                                           cumulative=True)

Retrieving a list of child Categories which have a ``question_count``
attribute containing the number of Questions associated with each of
them::

   node = Category.objects.get(name='Some Category')
   children = Category.objects.add_related_count(node.get_children(), Question,
                                              'category', 'question_counts')
