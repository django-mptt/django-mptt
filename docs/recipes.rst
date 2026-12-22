==========
Recipes
==========

Short solutions for common tasks. They use the ``Genre`` model from the
:doc:`tutorial`. :ref:`broken-trees` explains why some of them are necessary.

.. contents::
   :local:


.. _recipe-keep-children:

Delete a node but keep its children
===================================

Move the children first, e.g. up to the parent of the node::

    with transaction.atomic():
        node = Genre.objects.get(pk=pk)
        for child in node.get_children():
            child.parent = node.parent
            child.save()
        node.delete()

``on_delete=SET_NULL`` doesn't do this, see :ref:`parent-field`.


.. _recipe-delete-many:

Delete many nodes
=================

``queryset.delete()`` doesn't call the ``delete()`` method of the nodes, which
leaves gaps in the tree. Delete them one by one. The trees are updated only
once, at the end of the block::

    with transaction.atomic(), Genre.objects.delay_mptt_updates():
        for node in queryset:
            node.delete()


.. _recipe-create-many:

Create many nodes
=================

If they are all in a few trees, only these are updated, at the end of the
block::

    with transaction.atomic(), Genre.objects.delay_mptt_updates():
        for name in names:
            Genre.objects.create(name=name, parent=parent)

If they are spread over most trees of the table, one ``rebuild()`` is faster::

    with transaction.atomic():
        with Genre.objects.disable_mptt_updates():
            for name, parent in nodes:
                Genre.objects.create(name=name, parent=parent)
        Genre.objects.rebuild()

Without ``order_insertion_by`` the new nodes can end up anywhere among their
siblings then, new root nodes also in front of the existing ones.

To insert a complete subtree with ``bulk_create()``, see
``TreeManager.build_tree_nodes()``.


.. _recipe-update:

Change the parent of many nodes with ``update()``
=================================================

``update()`` and ``bulk_update()`` don't move the nodes. Rebuild the trees
afterwards, also after changing an ``order_insertion_by`` field::

    with transaction.atomic():
        Genre.objects.filter(parent=old).update(parent=new)
        Genre.objects.rebuild()

Without ``order_insertion_by`` the nodes can end up anywhere among their new
siblings. Make sure that no node ends up below itself, ``rebuild()`` can't
repair that.


.. _recipe-refresh:

Change the parent of a node loaded earlier
==========================================

Somebody else may have moved the node since. Refresh it before you change the
parent, see :ref:`outdated-instances`::

    node.refresh_from_db()
    node.parent = parent
    node.save()


.. _recipe-other-database:

Update trees in another database
================================

``delay_mptt_updates()`` updates the trees in the database of its manager. Bind a
manager to the database and use it for everything in the block, instead of
``using()``::

    genres = Genre.objects.db_manager("other")
    with genres.delay_mptt_updates():
        node = genres.get(name="a")
        node.move_to(genres.get(name="b"))


.. _recipe-only:

Load only some fields
=====================

Include the parent, the tree fields and the ``order_insertion_by`` fields.
Otherwise they are loaded with extra queries for every node once a method like
``get_children()`` or ``save()`` needs them::

    Genre.objects.only("name", "parent", "lft", "rght", "tree_id", "level")


.. _recipe-type-hints:

Use type hints
==============

The public methods of django-mptt have type hints. Pyright, and editors using it,
such as VS Code, read them without any setup. To get the most out of them:

1. Install type stubs for Django, such as `django-stubs`_, in your development
   environment. Django has no type hints of its own, so without stubs type
   checkers can only guess the types of fields and querysets.
2. Declare which querysets ``get_children()``, ``get_descendants()`` etc. return,
   type checkers can't find out. Put the queryset class in brackets after
   ``MPTTModel``::

       class GenreQuerySet(TreeQuerySet["Genre"]):
           def popular(self):
               return self.filter(popular=True)

       class Genre(MPTTModel[GenreQuerySet]):
           ...
           objects = TreeManager.from_queryset(GenreQuerySet)()

   With the default manager use ``MPTTModel["TreeQuerySet[Genre]"]``. The
   brackets are optional and make no difference at runtime. Without them the
   results aren't checked.
3. mypy ignores the hints, as django-mptt isn't marked as a typed package. To use
   them anyway, add this to your ``mypy.ini``::

       [mypy-mptt.*]
       follow_untyped_imports = True
       ignore_errors = True

   ``ignore_errors`` only hides errors in the code of django-mptt itself. mypy
   then also reports errors in valid code, mostly for models with their own
   manager, such as for ``objects`` in the example above.

.. _`django-stubs`: https://github.com/typeddjango/django-stubs


More recipes
============

* :ref:`Lock the tree <concurrency>` against simultaneous writes
* :ref:`Report broken trees <check-trees>` with ``manage.py check``
* :ref:`Add MPTT to an existing model <existing-model>`, also in a migration
