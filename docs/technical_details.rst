=================
Technical details
=================

.. contents::
   :depth: 3

Tree structure
==============

In addition to the left and right identifiers which form the core of how
MPTT works and the parent field, Django MPTT has the following
additional fields on each tree node.

Tree id
-------

**A unique identifier assigned to each root node and inherited by all its
descendants.**

This identifier is the means by which Django MPTT implements multiple
root nodes.

Since we can use it to identify all nodes which belong to a particular
tree, the subtree headed by each root node can have its edge indicators
starting at ``1`` - as long as tree operations are constrained to the
appropriate tree id(s), we don't have to worry about overlapping of left
and right edge indicator values with those of nodes in other trees.

This approach limits the number of rows affected when making space to
insert new nodes and removing gaps left by deleted nodes.

Root node ordering
~~~~~~~~~~~~~~~~~~

This field also defines the order in which root nodes are retrieved when
you create a ``QuerySet`` using ``TreeManager``, which by default
orders the resulting ``QuerySet`` by tree id, then left edge indicator
(for depth-first ordering).

When a new root node is created, it is assigned the next-largest tree id
available, so by default root nodes (and thus their subtrees) are
displayed in the order they were created.

Movement and volatility
~~~~~~~~~~~~~~~~~~~~~~~

Since root node ordering is defined by tree id, it can also be used to
implement movement of other nodes as siblings of a target root node.

When you use the node movement API to move a node to be a sibling of a
root node, tree ids are shuffled around to achieve the new ordering
required. Given this, you should consider the tree id to be
**volatile**, so it's recommended that you don't store tree ids in your
applications to identify particular trees.

Since *every* node has a tree id, movement of a node to be a sibling of
a root node can potentially result in a large number of rows being
modified, as the further away the node you're moving is from its target
location, the larger the number of rows affected - every node with a
tree id between that of the node being moved and the target root node
will require its tree id to be modified.

Level
-----

**The level (or "depth") at which a node sits in the tree.**

Root nodes are level ``0``, their immediate children are level ``1``,
*their* immediate children are level ``2`` and so on...

This field is purely denormalisation for convenience. It avoids the need
to examine the tree structure to determine the level of a particular
node and makes queries which need to take depth into account easier to
implement using Django's ORM. For example, limiting the number of levels
of nodes which are retrieved for the whole tree or any subtree::

   # Retrieve root nodes and their immediate children only
   SomeModel.objects.filter(level__lte=1)

   # Retrieve descendants of a node up to two levels below it
   node.get_descendants().filter(level__lte=node.level + 2)


.. _broken-trees:

What can break a tree
=====================

django-mptt keeps the tree fields right as long as all writes go through it,
one at a time. A tree can still break in these cases:

* **Simultaneous writes.** Two processes changing the tree at the same time can
  corrupt it, also with ``transaction.atomic()``. Unless only one process ever
  writes to the tree, you need a lock, see :ref:`concurrency`.
* **Changing the parent or an** ``order_insertion_by`` **field without**
  ``save()``: ``QuerySet.update()``, ``bulk_update()``, raw SQL and migrations,
  whose models don't have django-mptt's methods. The nodes aren't moved, call
  ``rebuild()`` afterwards, see :ref:`recipe-update`.
* **Creating nodes without** ``save()``, e.g. with ``bulk_create()``. Use
  ``build_tree_nodes()`` to set the tree fields, or call ``rebuild()``
  afterwards.
* **Deleting nodes without calling their** ``delete()``: ``QuerySet.delete()``,
  and cascades from other models. The order of the nodes stays right, but the
  deleted ones leave gaps, so ``get_descendant_count()`` and
  ``is_leaf_node()`` of their ancestors are wrong. Delete the nodes one by one
  instead, see :ref:`recipe-delete-many`.
* **Saving prepared nodes too late.** ``insert_node(save=False)`` and
  ``build_tree_nodes()`` calculate positions. Save the nodes before anything
  else changes the tree.
* **Using** ``delay_mptt_updates()`` **with another database.** It rebuilds the
  trees in the database of its manager, no matter which one the nodes were
  written to, see :ref:`recipe-other-database`.
* **An unsuitable parent field**, e.g. with ``on_delete=SET_NULL``, see
  :ref:`parent-field`.

``check_tree()`` finds broken trees, including gaps, and ``rebuild()`` repairs
them, see :doc:`models`. As ``rebuild()`` goes by the parents, siblings may end
up in another order if their positions were wrong, and it can't repair nodes
which are their own ancestors, e.g. after a wrong ``update()``.

.. _concurrency:

Concurrency
===========

Inserting, moving and deleting nodes reads the tree fields of the involved
nodes and then runs several ``UPDATE`` statements based on those values. If
two processes modify the tree at the same time these statements can
interleave and corrupt the tree. Wrapping the operations in
``transaction.atomic()`` is not enough: under ``READ COMMITTED``, which Django
uses by default on PostgreSQL and MySQL, another transaction can commit
between the reads and the updates.

django-mptt does not lock anything itself. There is no portable,
transaction-safe way to do so (MySQL's ``LOCK TABLES`` implicitly commits the
current transaction, SQLite has no table locks) and the right lock depends on
the application. Instead, serialize all writes to the tree in your code:

1. Run every operation which modifies the tree in a transaction and acquire
   a lock at its start. Use one lock for the whole table: some operations,
   e.g. inserting a root node, change the ``tree_id`` of other trees too, so
   locking only the affected tree is not sufficient.
2. Acquire the lock before django-mptt reads the tree. django-mptt reloads
   the tree fields of the involved nodes from the database when inserting,
   moving and deleting, and ``save()`` only writes the parent of a node it
   moves, so under ``READ COMMITTED`` it doesn't matter if your instances
   were loaded before the lock was acquired. Changes made since then by
   others can still be overwritten by the other fields of your instance, as
   with any Django model.

A portable lock is ``select_for_update()`` on a dedicated row:

.. code-block:: python

    from django.db import models


    class TreeLock(models.Model):
        """Contains exactly one row, create it in a data migration."""


    def lock_tree():
        TreeLock.objects.select_for_update().get(pk=1)

On PostgreSQL a transaction-level advisory lock works without an additional
table:

.. code-block:: python

    from django.db import connection


    def lock_tree():
        with connection.cursor() as cursor:
            # Any constant which is unique within your project
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [4711])

Then acquire the lock in all code paths which modify the tree, including the
admin, by overriding the model methods:

.. code-block:: python

    from django.db import transaction
    from mptt.models import MPTTModel


    class Category(MPTTModel):
        ...

        def save(self, *args, **kwargs):
            with transaction.atomic():
                lock_tree()
                super().save(*args, **kwargs)

        def delete(self, *args, **kwargs):
            with transaction.atomic():
                lock_tree()
                return super().delete(*args, **kwargs)

        def move_to(self, target, position="first-child"):
            with transaction.atomic():
                lock_tree()
                super().move_to(target, position)

Calls to manager methods such as ``rebuild()``, ``partial_rebuild()``,
``insert_node()`` and ``move_node()``, and ``delay_mptt_updates()`` or
``disable_mptt_updates()`` blocks have to be wrapped the same way.

Some notes on other configurations:

* SQLite only allows one writer at a time, ``select_for_update()`` is a no-op
  there.
* With ``REPEATABLE READ`` (e.g. configured using the ``isolation_level``
  option on MySQL) reads see a snapshot taken at the first read of the
  transaction. Acquire the lock before reading anything else in the
  transaction, otherwise django-mptt still sees outdated tree fields.
* With PostgreSQL's ``SERIALIZABLE`` isolation level conflicting
  transactions fail with serialization errors instead of corrupting the
  tree; they have to be retried.


.. _outdated-instances:

Outdated instances
==================

``save()`` detects a move by comparing the parent and the
``order_insertion_by`` fields with the values they had when the instance was
loaded, refreshed or last saved, and it writes the parent only when it moves
the node. An outdated instance therefore can't corrupt the tree, but ``save()``
can't always tell what you meant either: if the node was moved elsewhere in the
meantime, setting the parent the instance was loaded with is no change, and the
node isn't moved back.

Load a fresh instance or call ``refresh_from_db()`` before changing the parent
of a node which may have been moved since it was loaded.

``QuerySet.update()`` and ``bulk_update()`` don't call ``save()`` and never move
a node, see :ref:`recipe-update`.




Running the test suite
======================

The ``tests`` directory is a Django project whose ``myapp`` app has the tests
and the models they use. The tests run on an in-memory SQLite database. Use
`tox`_ to run them; ``tox --listenvs`` shows the available combinations of
Python and Django versions::

    tox -e py313-djmain

Arguments after ``--`` are passed on to Django's ``test`` command, e.g. to run
a single test class::

    tox -e py313-djmain -- myapp.tests.OrderedInsertionSortingTestCase

To run them on PostgreSQL or MySQL instead, add the ``pg`` or ``mysql``
factor; ``DB_HOST``, ``DB_PORT``, ``DB_USER`` and ``DB_PASSWORD`` say where the
server is (``localhost`` or ``127.0.0.1``, the default port, and
``postgres``/``postgres`` or ``root``/``mysql`` by default). The tests create their databases themselves,
e.g. in a throwaway container::

    docker run -d --rm --name mptt-pg -p 15432:5432 \
        -e POSTGRES_PASSWORD=postgres postgres:18-alpine
    DB_PORT=15432 tox -e py313-dj60-pg

    docker run -d --rm --name mptt-mysql -p 13306:3306 \
        -e MYSQL_ROOT_PASSWORD=mysql mysql:8.4
    DB_PORT=13306 tox -e py313-dj60-mysql

The ``mysql`` factor installs mysqlclient, which needs MySQL's client library
to build. Without it, ``MPTT_MYSQL_DRIVER=PyMySQL`` installs the pure Python
PyMySQL instead.

On MySQL, tests compare primary keys only relative to each other, and the
doctest is skipped: its AUTO_INCREMENT counter doesn't go back when a test is
rolled back.

CI runs one such combination for each database besides the SQLite ones.

The browser tests for the JavaScript of the draggable admin need Playwright
and Chromium, which this environment installs. They are skipped in the others::

    tox -e e2e

.. _`tox`: https://tox.wiki/

Fuzz test
---------

``tests/myapp/test_fuzz.py`` runs random sequences of inserts, moves, saves
and deletes, also with outdated instances and inside
``delay_mptt_updates()``, and checks the tree after each step. A failing
sequence is reduced to a minimal one before it is reported.

The normal test run, also in CI, only includes a few sequences, always the
same ones. After changing code which writes to the tree, do a deep run, which
takes about ten minutes::

    MPTT_FUZZ_SEQUENCES=1000 tox -e py313-djmain -- myapp.test_fuzz

``MPTT_FUZZ_SEQUENCES``
    The number of sequences for each combination of test and model. If it is
    set, all distinct failures are collected instead of stopping at the first
    one.

``MPTT_FUZZ_SEED``
    The seed of the first sequence, 0 by default; the following sequences
    count up from it. Set it to try other sequences than in the last run, or,
    together with ``MPTT_FUZZ_SEQUENCES=1``, to the seed from a failure report
    to repeat that sequence.
