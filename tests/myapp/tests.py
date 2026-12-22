import contextlib
import datetime
import functools
import io
import os
import re
import sys
import unittest
import unittest.mock
import warnings

import django
from django.apps import apps
from django.contrib.admin import AdminSite, ModelAdmin, site
from django.contrib.admin.options import IncorrectLookupParameters
from django.contrib.admin.views.main import ChangeList
from django.contrib.auth.models import Group, Permission, User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied
from django.core.management.color import no_style
from django.db import IntegrityError, connection, connections, models, transaction
from django.db.migrations.state import ModelState
from django.db.models import Index, ProtectedError, Q, RestrictedError
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_delete, post_init, post_save, pre_save
from django.template import Context, Template, TemplateSyntaxError
from django.test import (
    RequestFactory,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.test.utils import CaptureQueriesContext, isolate_apps
from model_bakery import baker

from mptt.admin import MPTTModelAdmin, TreeRelatedFieldListFilter
from mptt.forms import MoveNodeForm, TreeNodeMultipleChoiceField
from mptt.querysets import TreeQuerySet


try:
    from mock_django import mock_signal_receiver
except ImportError:
    mock_signal_receiver = None

from myapp.models import (
    AutoNowDateFieldModel,
    Book,
    Category,
    ConcreteModel,
    CustomParentAttrModel,
    CustomPKName,
    CustomQuerySetNode,
    CustomTreeManager,
    CustomTreeQueryset,
    DoubleProxyModel,
    FilteredDefaultManagerModel,
    GameReview,
    Genre,
    Item,
    MultiOrder,
    MultipleManagerModel,
    MultiTableInheritanceA1,
    MultiTableInheritanceA2,
    Node,
    NodeQuerySet,
    NotConcreteFieldModel,
    NullableDescOrderedInsertionModel,
    NullableMultiOrderModel,
    NullableOrderedInsertionModel,
    OrderedInsertion,
    ParentToField,
    Person,
    ProtectedGenreRef,
    RestrictedGenreRef,
    RootLevelOrderedInsertion,
    SecondLevelOrderedInsertion,
    SingleProxyModel,
    Student,
    SubItem,
    UniqueTogetherModel,
    UUIDNode,
)

from mptt.exceptions import CantDisableUpdates, InvalidMove
from mptt.managers import TreeManager
from mptt.models import MPTTModel, TreeForeignKey
from mptt.signals import node_moved
from mptt.templatetags.mptt_tags import cache_tree_children
from mptt.utils import get_cached_trees, print_debug_info


def get_tree_details(nodes):
    """
    Creates pertinent tree details for the given list of nodes.
    The fields are:
        id  parent_id  tree_id  level  left  right
    """
    if hasattr(nodes, "order_by"):
        nodes = list(nodes.order_by("tree_id", "lft", "pk"))
    nodes = list(nodes)
    opts = nodes[0]._mptt_meta
    return "\n".join(
        [
            "{} {} {} {} {} {}".format(
                n.pk,
                getattr(n, "%s_id" % opts.parent_attr) or "-",
                getattr(n, opts.tree_id_attr),
                getattr(n, opts.level_attr),
                getattr(n, opts.left_attr),
                getattr(n, opts.right_attr),
            )
            for n in nodes
        ]
    )


leading_whitespace_re = re.compile(r"^\s+", re.MULTILINE)


def tree_details(text):
    """
    Trims leading whitespace from the given text specifying tree details
    so triple-quoted strings can be used to provide tree details in a
    readable format (says who?), to be compared with the result of using
    the ``get_tree_details`` function.
    """
    return leading_whitespace_re.sub("", text.rstrip())


def relative_keys(text):
    """
    Replaces the primary keys in the pk and parent columns of tree details by
    their rank, for MySQL: its AUTO_INCREMENT counter doesn't go back on
    rollback, and resetting it (ALTER TABLE) commits, which would keep the
    fixtures loaded for a test class. Keys grow in creation order on every
    database, so the structure and which node is where can still be compared.
    """
    rows = [line.split() for line in text.splitlines()]
    keys = sorted({int(key) for row in rows for key in row[:2] if key.isdigit()})
    rank = {str(key): str(index) for index, key in enumerate(keys, 1)}
    return "\n".join(
        " ".join([rank.get(key, key) for key in row[:2]] + row[2:]) for row in rows
    )


def skip_on_mysql(reason):
    """For tests which depend on primary keys in ways relative_keys() can't fix."""
    return unittest.skipIf(connection.vendor == "mysql", f"MySQL: {reason}")


def mirror(nodes, using="secondary"):
    """
    Saves copies of ``nodes`` (parents first) with the same primary keys on
    another database: the counters of two databases don't agree on MySQL,
    and tests move or delete nodes there by the key of one from the other.
    """
    for node in nodes:
        copy = type(node)(pk=node.pk, name=node.name, parent_id=node.parent_id)
        copy.save(using=using)


def replicated_genre_tree():
    """The same tree on both databases, like on a primary and its replica."""
    r = Genre.objects.create(name="r")
    x = Genre.objects.create(name="x", parent=r)
    y = Genre.objects.create(name="y", parent=r)
    mirror([r, x, y])
    return r, x, y


@functools.cache
def _sequence_reset_sql(alias):
    connection = connections[alias]
    # Only models with a table: tests define models of their own.
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
    models = [m for m in apps.get_models() if m._meta.db_table in tables]
    return "\n".join(connection.ops.sequence_reset_sql(no_style(), models))


class TreeCheckMixin:
    # Every test must leave valid trees behind; tests that break trees on
    # purpose set this to False. A mixin, so that TransactionTestCase
    # classes get the check too.
    check_trees = True

    def run(self, result=None):
        # Many tests expect primary keys counting from 1 for the rows they
        # create. SQLite gives out max(pk) + 1, so a rolled back test frees
        # its keys again; other databases' sequences keep counting. Reset them
        # the same way, for every test, as setval() isn't rolled back. In
        # run(): Django has loaded the fixtures and class data by then, and
        # the setUp() methods of the test classes don't call super().
        for alias in self.databases:
            if sql := _sequence_reset_sql(alias):
                with connections[alias].cursor() as cursor:
                    cursor.execute(sql)
        return super().run(result)

    def tearDown(self):
        if self.check_trees:
            self.assertValidTrees()
        super().tearDown()

    def assertValidTrees(self):
        tree_models = [
            model
            for model in apps.get_models()
            if issubclass(model, MPTTModel)
            and model._tree_manager.tree_model is model
            and not model._meta.swapped
            # MultiTableInheritanceB1 has the tree fields, but its parent
            # field is on the child model, so it isn't a tree of its own.
            and any(f.name == model._mptt_meta.parent_attr for f in model._meta.fields)
        ]
        for alias in self.databases:
            for model in tree_models:
                self.assertEqual(
                    model._tree_manager.db_manager(alias).check_tree(),
                    [],
                    f"{model.__name__} on {alias}",
                )


class TreeTestCase(TreeCheckMixin, TestCase):
    def assertTreeEqual(self, tree1, tree2):
        if not isinstance(tree1, str):
            tree1 = get_tree_details(tree1)
        tree1 = tree_details(tree1)
        if not isinstance(tree2, str):
            tree2 = get_tree_details(tree2)
        tree2 = tree_details(tree2)
        if connection.vendor == "mysql":
            tree1, tree2 = relative_keys(tree1), relative_keys(tree2)
        return self.assertEqual(tree1, tree2, f"\n{tree1!r}\n != \n{tree2!r}")


class DocTestTestCase(TreeTestCase):
    @skip_on_mysql("compares primary keys")
    def test_run_doctest(self):
        import doctest

        class DummyStream:
            content = ""
            encoding = "utf8"

            def write(self, text):
                self.content += text

            def flush(self):
                pass

        dummy_stream = DummyStream()
        before = sys.stdout
        sys.stdout = dummy_stream

        doctest.testfile(
            os.path.join(os.path.dirname(__file__), "doctests.txt"),
            module_relative=False,
            optionflags=doctest.IGNORE_EXCEPTION_DETAIL | doctest.ELLIPSIS,
            encoding="utf-8",
        )
        sys.stdout = before
        content = dummy_stream.content
        if content:
            before.write(content + "\n")
            self.fail()


# genres.json defines the following tree structure
#
# 1 - 1 0 1 16   action
# 2 1 1 1 2 9    +-- platformer
# 3 2 1 2 3 4    |   |-- platformer_2d
# 4 2 1 2 5 6    |   |-- platformer_3d
# 5 2 1 2 7 8    |   +-- platformer_4d
# 6 1 1 1 10 15  +-- shmup
# 7 6 1 2 11 12      |-- shmup_vertical
# 8 6 1 2 13 14      +-- shmup_horizontal
# 9 - 2 0 1 6    rpg
# 10 9 2 1 2 3   |-- arpg
# 11 9 2 1 4 5   +-- trpg


class ReparentingTestCase(TreeTestCase):
    """
    Test that trees are in the appropriate state after reparenting and
    that reparented items have the correct tree attributes defined,
    should they be required for use after a save.
    """

    fixtures = ["genres.json"]

    def test_new_root_from_subtree(self):
        shmup = Genre.objects.get(id=6)
        shmup.parent = None
        shmup.save()
        self.assertTreeEqual([shmup], "6 - 3 0 1 6")
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 10
            2 1 1 1 2 9
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 2 1 2 7 8
            9 - 2 0 1 6
            10 9 2 1 2 3
            11 9 2 1 4 5
            6 - 3 0 1 6
            7 6 3 1 2 3
            8 6 3 1 4 5
        """,
        )

    def test_new_root_from_leaf_with_siblings(self):
        platformer_2d = Genre.objects.get(id=3)
        platformer_2d.parent = None
        platformer_2d.save()
        self.assertTreeEqual([platformer_2d], "3 - 3 0 1 2")
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 14
            2 1 1 1 2 7
            4 2 1 2 3 4
            5 2 1 2 5 6
            6 1 1 1 8 13
            7 6 1 2 9 10
            8 6 1 2 11 12
            9 - 2 0 1 6
            10 9 2 1 2 3
            11 9 2 1 4 5
            3 - 3 0 1 2
        """,
        )

    def test_new_child_from_root(self):
        action = Genre.objects.get(id=1)
        rpg = Genre.objects.get(id=9)
        action.parent = rpg
        action.save()
        self.assertTreeEqual([action], "1 9 2 1 6 21")
        self.assertTreeEqual([rpg], "9 - 2 0 1 22")
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            9 - 2 0 1 22
            10 9 2 1 2 3
            11 9 2 1 4 5
            1 9 2 1 6 21
            2 1 2 2 7 14
            3 2 2 3 8 9
            4 2 2 3 10 11
            5 2 2 3 12 13
            6 1 2 2 15 20
            7 6 2 3 16 17
            8 6 2 3 18 19
        """,
        )

    def test_move_leaf_to_other_tree(self):
        shmup_horizontal = Genre.objects.get(id=8)
        rpg = Genre.objects.get(id=9)
        shmup_horizontal.parent = rpg
        shmup_horizontal.save()
        self.assertTreeEqual([shmup_horizontal], "8 9 2 1 6 7")
        self.assertTreeEqual([rpg], "9 - 2 0 1 8")
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 14
            2 1 1 1 2 9
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 2 1 2 7 8
            6 1 1 1 10 13
            7 6 1 2 11 12
            9 - 2 0 1 8
            10 9 2 1 2 3
            11 9 2 1 4 5
            8 9 2 1 6 7
        """,
        )

    def test_move_subtree_to_other_tree(self):
        shmup = Genre.objects.get(id=6)
        trpg = Genre.objects.get(id=11)
        shmup.parent = trpg
        shmup.save()
        self.assertTreeEqual([shmup], "6 11 2 2 5 10")
        self.assertTreeEqual([trpg], "11 9 2 1 4 11")
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 10
            2 1 1 1 2 9
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 2 1 2 7 8
            9 - 2 0 1 12
            10 9 2 1 2 3
            11 9 2 1 4 11
            6 11 2 2 5 10
            7 6 2 3 6 7
            8 6 2 3 8 9
        """,
        )

    def test_move_child_up_level(self):
        shmup_horizontal = Genre.objects.get(id=8)
        action = Genre.objects.get(id=1)
        shmup_horizontal.parent = action
        shmup_horizontal.save()
        self.assertTreeEqual([shmup_horizontal], "8 1 1 1 14 15")
        self.assertTreeEqual([action], "1 - 1 0 1 16")
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 16
            2 1 1 1 2 9
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 2 1 2 7 8
            6 1 1 1 10 13
            7 6 1 2 11 12
            8 1 1 1 14 15
            9 - 2 0 1 6
            10 9 2 1 2 3
            11 9 2 1 4 5
        """,
        )

    def test_move_subtree_down_level(self):
        shmup = Genre.objects.get(id=6)
        platformer = Genre.objects.get(id=2)
        shmup.parent = platformer
        shmup.save()
        self.assertTreeEqual([shmup], "6 2 1 2 9 14")
        self.assertTreeEqual([platformer], "2 1 1 1 2 15")
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 16
            2 1 1 1 2 15
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 2 1 2 7 8
            6 2 1 2 9 14
            7 6 1 3 10 11
            8 6 1 3 12 13
            9 - 2 0 1 6
            10 9 2 1 2 3
            11 9 2 1 4 5
        """,
        )

    def test_move_to(self):
        rpg = Genre.objects.get(pk=9)
        action = Genre.objects.get(pk=1)
        rpg.move_to(action)
        rpg.save()
        self.assertEqual(rpg.parent, action)

    def test_invalid_moves(self):
        # A node may not be made a child of itself
        action = Genre.objects.get(id=1)
        action.parent = action
        platformer = Genre.objects.get(id=2)
        platformer.parent = platformer
        self.assertRaises(InvalidMove, action.save)
        self.assertRaises(InvalidMove, platformer.save)

        # A node may not be made a child of any of its descendants
        platformer_4d = Genre.objects.get(id=5)
        action.parent = platformer_4d
        platformer.parent = platformer_4d
        self.assertRaises(InvalidMove, action.save)
        self.assertRaises(InvalidMove, platformer.save)

        # New parent is still set when an error occurs
        self.assertEqual(action.parent, platformer_4d)
        self.assertEqual(platformer.parent, platformer_4d)


class ConcurrencyTestCase(TreeTestCase):
    """
    Test that tree structure remains intact when saving nodes (without setting new parent) after
    tree structure has been changed.
    """

    def setUp(self):
        fruit = ConcreteModel.objects.create(name="Fruit")
        vegie = ConcreteModel.objects.create(name="Vegie")
        ConcreteModel.objects.create(name="Apple", parent=fruit)
        ConcreteModel.objects.create(name="Pear", parent=fruit)
        ConcreteModel.objects.create(name="Tomato", parent=vegie)
        carrot = ConcreteModel.objects.create(name="Carrot", parent=vegie)
        self.fruit_pk, self.carrot_pk = fruit.pk, carrot.pk

        # sanity check
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            3 1 1 1 2 3
            4 1 1 1 4 5
            2 - 2 0 1 6
            5 2 2 1 2 3
            6 2 2 1 4 5
        """,
        )

    def _modify_tree(self):
        fruit = ConcreteModel.objects.get(name="Fruit")
        vegie = ConcreteModel.objects.get(name="Vegie")
        vegie.move_to(fruit)

    def _assert_modified_tree_state(self):
        carrot = ConcreteModel.objects.get(pk=self.carrot_pk)
        self.assertTreeEqual([carrot], "6 2 1 2 5 6")
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 12
            2 1 1 1 2 7
            5 2 1 2 3 4
            6 2 1 2 5 6
            3 1 1 1 8 9
            4 1 1 1 10 11
        """,
        )

    def test_node_save_after_tree_restructuring(self):
        carrot = ConcreteModel.objects.get(pk=self.carrot_pk)

        self._modify_tree()

        carrot.name = "Purple carrot"
        carrot.save()

        self._assert_modified_tree_state()

    def test_node_save_after_tree_restructuring_with_update_fields(self):
        """
        Test that model is saved properly when passing update_fields
        """
        carrot = ConcreteModel.objects.get(pk=self.carrot_pk)

        self._modify_tree()

        # update with kwargs
        carrot.name = "Won't change"
        carrot.ghosts = "Will get updated"
        carrot.save(update_fields=["ghosts"])

        self._assert_modified_tree_state()

        updated_carrot = ConcreteModel.objects.get(pk=self.carrot_pk)

        self.assertEqual(updated_carrot.ghosts, carrot.ghosts)
        self.assertNotEqual(updated_carrot.name, carrot.name)

        # Django 5.1 deprecated passing positional arguments to save().
        if django.VERSION < (5, 1):
            # update with positional arguments
            carrot.name = "Will change"
            carrot.ghosts = "Will not be updated"
            carrot.save(False, False, None, ["name"])

            updated_carrot = ConcreteModel.objects.get(pk=self.carrot_pk)
            self.assertNotEqual(updated_carrot.ghosts, carrot.ghosts)
            self.assertEqual(updated_carrot.name, carrot.name)

    @unittest.skipUnless(
        django.VERSION < (5, 1),
        "Django 5.1 deprecated passing positional arguments to save()",
    )
    def test_update_fields_positional(self):
        """
        Test that update_fields works as a positional argument

        Test for https://github.com/django-mptt/django-mptt/issues/384
        """

        carrot = ConcreteModel.objects.get(pk=self.carrot_pk)

        # Why would you do it this way? Meh.
        carrot.save(False, False, None, None)

    def test_empty_update_fields_skips_save(self):
        """
        ``save(update_fields=[])`` writes nothing and sends no signals, like
        Django's ``Model.save()``.
        """
        carrot = ConcreteModel.objects.get(pk=self.carrot_pk)
        name = carrot.name
        before = get_tree_details(ConcreteModel.objects.all())
        carrot.name = "changed"
        # A move must not run its tree SQL either: the save won't write
        # parent_id.
        carrot.parent = ConcreteModel.objects.get(pk=self.fruit_pk)
        sent = []

        def receiver(**kwargs):
            sent.append(kwargs)

        pre_save.connect(receiver, sender=ConcreteModel)
        post_save.connect(receiver, sender=ConcreteModel)
        try:
            with self.assertNumQueries(0):
                carrot.save(update_fields=[])
                # Django 5.1 deprecated passing positional arguments to save().
                if django.VERSION < (5, 1):
                    carrot.save(False, False, None, [])
        finally:
            pre_save.disconnect(receiver, sender=ConcreteModel)
            post_save.disconnect(receiver, sender=ConcreteModel)

        self.assertEqual(sent, [])
        self.assertEqual(ConcreteModel.objects.get(pk=self.carrot_pk).name, name)
        self.assertTreeEqual(ConcreteModel.objects.all(), before)


# categories.json defines the following tree structure:
#
# 1 - 1 0 1 20    games
# 2 1 1 1 2 7     +-- wii
# 3 2 1 2 3 4     |   |-- wii_games
# 4 2 1 2 5 6     |   +-- wii_hardware
# 5 1 1 1 8 13    +-- xbox360
# 6 5 1 2 9 10    |   |-- xbox360_games
# 7 5 1 2 11 12   |   +-- xbox360_hardware
# 8 1 1 1 14 19   +-- ps3
# 9 8 1 2 15 16       |-- ps3_games
# 10 8 1 2 17 18      +-- ps3_hardware


class DeletionTestCase(TreeTestCase):
    """
    Tests that the tree structure is maintained appropriately in various
    deletion scenarios.
    """

    fixtures = ["categories.json"]

    def test_delete_root_node(self):
        # Add a few other roots to verify that they aren't affected
        Category(name="Preceding root").insert_at(
            Category.objects.get(id=1), "left", save=True
        )
        Category(name="Following root").insert_at(
            Category.objects.get(id=1), "right", save=True
        )
        self.assertTreeEqual(
            Category.objects.all(),
            """
            11 - 1 0 1 2
            1 - 2 0 1 20
            2 1 2 1 2 7
            3 2 2 2 3 4
            4 2 2 2 5 6
            5 1 2 1 8 13
            6 5 2 2 9 10
            7 5 2 2 11 12
            8 1 2 1 14 19
            9 8 2 2 15 16
            10 8 2 2 17 18
            12 - 3 0 1 2
        """,
        )

        Category.objects.get(id=1).delete()
        self.assertTreeEqual(
            Category.objects.all(),
            """
            11 - 1 0 1 2
            12 - 3 0 1 2
        """,
        )

    def test_delete_last_node_with_siblings(self):
        Category.objects.get(id=9).delete()
        self.assertTreeEqual(
            Category.objects.all(),
            """
            1 - 1 0 1 18
            2 1 1 1 2 7
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 1 1 1 8 13
            6 5 1 2 9 10
            7 5 1 2 11 12
            8 1 1 1 14 17
            10 8 1 2 15 16
        """,
        )

    def test_delete_last_node_with_descendants(self):
        Category.objects.get(id=8).delete()
        self.assertTreeEqual(
            Category.objects.all(),
            """
            1 - 1 0 1 14
            2 1 1 1 2 7
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 1 1 1 8 13
            6 5 1 2 9 10
            7 5 1 2 11 12
        """,
        )

    def test_delete_node_with_siblings(self):
        child = Category.objects.get(id=6)
        parent = child.parent
        self.assertEqual(parent.get_descendant_count(), 2)
        child.delete()
        self.assertTreeEqual(
            Category.objects.all(),
            """
            1 - 1 0 1 18
            2 1 1 1 2 7
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 1 1 1 8 11
            7 5 1 2 9 10
            8 1 1 1 12 17
            9 8 1 2 13 14
            10 8 1 2 15 16
        """,
        )
        self.assertEqual(parent.get_descendant_count(), 1)
        parent = Category.objects.get(pk=parent.pk)
        self.assertEqual(parent.get_descendant_count(), 1)

    def test_delete_node_with_descendants_and_siblings(self):
        """
        Regression test for Issue 23 - we used to use pre_delete, which
        resulted in tree cleanup being performed for every node being
        deleted, rather than just the node on which ``delete()`` was
        called.
        """
        Category.objects.get(id=5).delete()
        self.assertTreeEqual(
            Category.objects.all(),
            """
            1 - 1 0 1 14
            2 1 1 1 2 7
            3 2 1 2 3 4
            4 2 1 2 5 6
            8 1 1 1 8 13
            9 8 1 2 9 10
            10 8 1 2 11 12
        """,
        )

    def test_delete_multiple_nodes(self):
        """Regression test for Issue 576."""
        queryset = Category.objects.filter(id__in=[6, 7])
        for category in queryset:
            category.delete()

        self.assertTreeEqual(
            Category.objects.all(),
            """
            1 - 1 0 1 16
            2 1 1 1 2 7
            3 2 1 2 3 4
            4 2 1 2 5 6
            5 1 1 1 8 9
            8 1 1 1 10 15
            9 8 1 2 11 12
            10 8 1 2 13 14""",
        )

    def test_protected_delete_keeps_tree(self):
        genre = Genre.objects.create(name="root")
        child = Genre.objects.create(name="child", parent=genre)
        Genre.objects.create(name="sibling", parent=genre)
        ProtectedGenreRef.objects.create(genre=child)

        with self.assertRaises(ProtectedError):
            child.delete()

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5""",
        )

    def _protected_delete_tree(self):
        root = Genre.objects.create(name="root")
        a = Genre.objects.create(name="a", parent=root)
        a1 = Genre.objects.create(name="a1", parent=a)
        Genre.objects.create(name="a2", parent=a)
        b = Genre.objects.create(name="b", parent=root)
        Genre.objects.create(name="b1", parent=b)
        return a, a1

    _protected_delete_tree_details = """
        1 - 1 0 1 12
        2 1 1 1 2 7
        3 2 1 2 3 4
        4 2 1 2 5 6
        5 1 1 1 8 11
        6 5 1 2 9 10"""

    def test_protected_descendant_delete_keeps_tree(self):
        a, a1 = self._protected_delete_tree()
        ProtectedGenreRef.objects.create(genre=a1)
        a1 = Genre.objects.select_related("parent").get(pk=a1.pk)

        with self.assertRaises(ProtectedError):
            a.delete()
        with self.assertRaises(ProtectedError):
            a1.delete()

        self.assertTreeEqual(Genre.objects.all(), self._protected_delete_tree_details)
        # The cached parent must not be updated either.
        self.assertEqual(a1.parent.rght, 7)

    def test_restricted_delete_keeps_tree(self):
        a, a1 = self._protected_delete_tree()
        RestrictedGenreRef.objects.create(genre=a1)

        with self.assertRaises(RestrictedError):
            a.delete()

        self.assertTreeEqual(Genre.objects.all(), self._protected_delete_tree_details)

    def test_restricted_delete_allowed_through_cascade(self):
        a, a1 = self._protected_delete_tree()
        RestrictedGenreRef.objects.create(genre=a1, owner=a)

        a.delete()

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 6
            5 1 1 1 2 5
            6 5 1 2 3 4""",
        )

    def test_post_delete_handler_deletes_node(self):
        """
        post_delete handlers may write to the tree, e.g. to remove a parent
        which lost its last child; the gap must already be closed then.
        """
        root = Genre.objects.create(name="root")
        Genre.objects.create(name="x", parent=root)
        a = Genre.objects.create(name="a", parent=root)
        a1 = Genre.objects.create(name="a1", parent=a)
        b = Genre.objects.create(name="b", parent=root)
        Genre.objects.create(name="b1", parent=b)

        def delete_empty_parent(sender, instance, **kwargs):
            if (
                instance.parent_id
                and not Genre.objects.filter(parent_id=instance.parent_id).exists()
            ):
                Genre.objects.get(pk=instance.parent_id).delete()

        post_delete.connect(delete_empty_parent, sender=Genre)
        try:
            Genre.objects.get(pk=a1.pk).delete()
        finally:
            post_delete.disconnect(delete_empty_parent, sender=Genre)

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 3
            5 1 1 1 4 7
            6 5 1 2 5 6""",
        )

    def _stale_delete_tree(self):
        root = Genre.objects.create(name="root")
        p = Genre.objects.create(name="p", parent=root)
        c = Genre.objects.create(name="c", parent=p)
        Genre.objects.create(name="z", parent=root)
        Genre.objects.create(name="zz", parent=root)
        return p, c

    _stale_delete_tree_details = """
        1 - 1 0 1 6
        4 1 1 1 2 3
        5 1 1 1 4 5"""

    def test_delete_descendant_after_ancestor(self):
        """
        The descendant's row is gone with the ancestor's subtree; deleting
        the stale instance must not close a gap again.
        """
        p, c = self._stale_delete_tree()
        for node in [p, Genre.objects.get(pk=c.pk)]:
            node.delete()

        self.assertTreeEqual(Genre.objects.all(), self._stale_delete_tree_details)

    def test_delete_descendant_after_cached_parent(self):
        # c.parent is p, whose pk is None after its delete().
        p, c = self._stale_delete_tree()
        p.delete()
        c.delete()

        self.assertTreeEqual(Genre.objects.all(), self._stale_delete_tree_details)

    def test_delete_second_instance_of_deleted_node(self):
        root = Genre.objects.create(name="root")
        a = Genre.objects.create(name="a", parent=root)
        Genre.objects.create(name="b", parent=root)
        a_copy = Genre.objects.get(pk=a.pk)
        a.delete()

        deleted = []

        def receiver(sender, instance, **kwargs):
            deleted.append(instance)

        post_delete.connect(receiver, sender=Genre)
        try:
            result = a_copy.delete()
        finally:
            post_delete.disconnect(receiver, sender=Genre)

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 4
            3 1 1 1 2 3""",
        )
        # Django's own delete() still runs, as for any stale instance.
        self.assertEqual(result[0], 0)
        self.assertEqual(deleted, [a_copy])


class DeleteUpdatesCachedParentTestCase(TreeTestCase):
    def test_cached_parent_right_after_deleting_subtree(self):
        root = Genre.objects.create(name="root")
        child = Genre.objects.create(name="child", parent=root)
        Genre.objects.create(name="grandchild", parent=child)
        root.refresh_from_db()
        child = Genre.objects.get(pk=child.pk)
        child.parent = root
        child.delete()
        self.assertEqual(Genre.objects.get(pk=root.pk).rght, 2)
        self.assertEqual(root.rght, 2)
        self.assertTrue(root.is_leaf_node())


class IntraTreeMovementTestCase(TreeTestCase):
    pass


class InterTreeMovementTestCase(TreeTestCase):
    pass


class PositionedInsertionTestCase(TreeTestCase):
    pass


class CustomPKNameTestCase(TreeTestCase):
    def setUp(self):
        manager = CustomPKName.objects
        c1 = manager.create(name="c1")
        manager.create(name="c11", parent=c1)
        manager.create(name="c12", parent=c1)

        c2 = manager.create(name="c2")
        manager.create(name="c21", parent=c2)
        manager.create(name="c22", parent=c2)

        manager.create(name="c3")

    def test_get_next_sibling(self):
        root = CustomPKName.objects.get(name="c12")
        sib = root.get_next_sibling()
        self.assertTrue(sib is None)


class DisabledUpdatesTestCase(TreeTestCase):
    # disable_mptt_updates() leaves broken trees behind until rebuild().
    check_trees = False

    def setUp(self):
        self.a = ConcreteModel.objects.create(name="a")
        self.b = ConcreteModel.objects.create(name="b", parent=self.a)
        self.c = ConcreteModel.objects.create(name="c", parent=self.a)
        self.d = ConcreteModel.objects.create(name="d")
        # state is now:
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            4 - 2 0 1 2
        """,
        )

    def test_single_proxy(self):
        self.assertTrue(ConcreteModel._mptt_updates_enabled)
        self.assertTrue(SingleProxyModel._mptt_updates_enabled)

        self.assertRaises(
            CantDisableUpdates,
            SingleProxyModel.objects.disable_mptt_updates().__enter__,
        )

        self.assertTrue(ConcreteModel._mptt_updates_enabled)
        self.assertTrue(SingleProxyModel._mptt_updates_enabled)

        with ConcreteModel.objects.disable_mptt_updates():
            self.assertFalse(ConcreteModel._mptt_updates_enabled)
            self.assertFalse(SingleProxyModel._mptt_updates_enabled)

        self.assertTrue(ConcreteModel._mptt_updates_enabled)
        self.assertTrue(SingleProxyModel._mptt_updates_enabled)

    def test_flags_read_only_on_instances(self):
        # The flags read thread state on the tracking base class. Assigning
        # them on an instance must fail instead of shadowing that state.
        node = ConcreteModel.objects.get(name="a")
        for flag in ("_mptt_updates_enabled", "_mptt_is_tracking"):
            with self.subTest(flag=flag), self.assertRaises(AttributeError):
                setattr(node, flag, False)
        self.assertTrue(node._mptt_updates_enabled)
        self.assertFalse(node._mptt_is_tracking)
        with ConcreteModel.objects.delay_mptt_updates():
            self.assertTrue(node._mptt_is_tracking)

    def test_double_proxy(self):
        self.assertTrue(ConcreteModel._mptt_updates_enabled)
        self.assertTrue(DoubleProxyModel._mptt_updates_enabled)

        self.assertRaises(
            CantDisableUpdates,
            DoubleProxyModel.objects.disable_mptt_updates().__enter__,
        )

        self.assertTrue(ConcreteModel._mptt_updates_enabled)
        self.assertTrue(DoubleProxyModel._mptt_updates_enabled)

        with ConcreteModel.objects.disable_mptt_updates():
            self.assertFalse(ConcreteModel._mptt_updates_enabled)
            self.assertFalse(DoubleProxyModel._mptt_updates_enabled)

        self.assertTrue(ConcreteModel._mptt_updates_enabled)
        self.assertTrue(DoubleProxyModel._mptt_updates_enabled)

    def test_insert_child(self):
        with self.assertNumQueries(2), ConcreteModel.objects.disable_mptt_updates():
            # 1 query here:
            with self.assertNumQueries(1):
                ConcreteModel.objects.create(name="e", parent=self.d)
            # 2nd query here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 - 2 0 1 2
                    5 4 2 1 2 3
                """,
            )

        # yes, this is wrong. that's what disable_mptt_updates() does :/
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            4 - 2 0 1 2
            5 4 2 1 2 3
        """,
        )

    def test_insert_root(self):
        with self.assertNumQueries(2), ConcreteModel.objects.disable_mptt_updates():
            with self.assertNumQueries(1):
                # 1 query here:
                ConcreteModel.objects.create(name="e")
            # 2nd query here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    5 - 0 0 1 2
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 - 2 0 1 2
                """,
            )
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            5 - 0 0 1 2
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            4 - 2 0 1 2
        """,
        )

    def test_move_node_same_tree(self):
        with self.assertNumQueries(2), ConcreteModel.objects.disable_mptt_updates():
            with self.assertNumQueries(1):
                # 2 queries here:
                #  (django does a query to determine if the row is in the db yet)
                self.c.parent = self.b
                self.c.save()
            # 3rd query here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 2 1 1 4 5
                    4 - 2 0 1 2
                """,
            )

        # yes, this is wrong. that's what disable_mptt_updates() does :/
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 2 1 1 4 5
            4 - 2 0 1 2
        """,
        )

    def test_move_node_different_tree(self):
        with self.assertNumQueries(2), ConcreteModel.objects.disable_mptt_updates():
            with self.assertNumQueries(1):
                # 1 update query
                self.c.parent = self.d
                self.c.save()
            # query 2 here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 4 1 1 4 5
                    4 - 2 0 1 2
                """,
            )

        # yes, this is wrong. that's what disable_mptt_updates() does :/
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 4 1 1 4 5
            4 - 2 0 1 2
        """,
        )

    def test_move_node_to_root(self):
        with self.assertNumQueries(2), ConcreteModel.objects.disable_mptt_updates():
            with self.assertNumQueries(1):
                # 1 update query
                self.c.parent = None
                self.c.save()
            # query 2 here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 - 1 1 4 5
                    4 - 2 0 1 2
                """,
            )

        # yes, this is wrong. that's what disable_mptt_updates() does :/
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 - 1 1 4 5
            4 - 2 0 1 2
        """,
        )

    def test_move_root_to_child(self):
        with self.assertNumQueries(2), ConcreteModel.objects.disable_mptt_updates():
            with self.assertNumQueries(1):
                # 1 update query
                self.d.parent = self.c
                self.d.save()
            # query 2 here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 3 2 0 1 2
                """,
            )

        # yes, this is wrong. that's what disable_mptt_updates() does :/
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            4 3 2 0 1 2
        """,
        )


class DelayedUpdatesTestCase(TreeTestCase):
    def setUp(self):
        self.a = ConcreteModel.objects.create(name="a")
        self.b = ConcreteModel.objects.create(name="b", parent=self.a)
        self.c = ConcreteModel.objects.create(name="c", parent=self.a)
        self.d = ConcreteModel.objects.create(name="d")
        self.z = ConcreteModel.objects.create(name="z")
        # state is now:
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            4 - 2 0 1 2
            5 - 3 0 1 2
        """,
        )

    def test_proxy(self):
        self.assertFalse(ConcreteModel._mptt_is_tracking)
        self.assertFalse(SingleProxyModel._mptt_is_tracking)

        self.assertRaises(
            CantDisableUpdates, SingleProxyModel.objects.delay_mptt_updates().__enter__
        )

        self.assertFalse(ConcreteModel._mptt_is_tracking)
        self.assertFalse(SingleProxyModel._mptt_is_tracking)

        with ConcreteModel.objects.delay_mptt_updates():
            self.assertTrue(ConcreteModel._mptt_is_tracking)
            self.assertTrue(SingleProxyModel._mptt_is_tracking)

        self.assertFalse(ConcreteModel._mptt_is_tracking)
        self.assertFalse(SingleProxyModel._mptt_is_tracking)

    def test_double_context_manager(self):
        with ConcreteModel.objects.delay_mptt_updates():
            self.assertTrue(ConcreteModel._mptt_is_tracking)
            with ConcreteModel.objects.delay_mptt_updates():
                self.assertTrue(ConcreteModel._mptt_is_tracking)
            self.assertTrue(ConcreteModel._mptt_is_tracking)
        self.assertFalse(ConcreteModel._mptt_is_tracking)

    def test_insert_child(self):
        with self.assertNumQueries(8), ConcreteModel.objects.delay_mptt_updates():
            with self.assertNumQueries(3):
                # 1 query for target stale check,
                # 1 query for the last sibling,
                # 1 query to save node.
                ConcreteModel.objects.create(name="e", parent=self.d)
            # 3rd query here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 - 2 0 1 2
                    6 4 2 1 2 3
                    5 - 3 0 1 2
                """,
            )
            # remaining queries (4 through 7) are the partial rebuild process.

        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            4 - 2 0 1 4
            6 4 2 1 2 3
            5 - 3 0 1 2
        """,
        )

    def test_insert_root(self):
        with self.assertNumQueries(3), ConcreteModel.objects.delay_mptt_updates():
            with self.assertNumQueries(2):
                # 2 queries required here:
                # (one to get the correct tree_id, then one to insert)
                ConcreteModel.objects.create(name="e")
            # 3rd query here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 - 2 0 1 2
                    5 - 3 0 1 2
                    6 - 4 0 1 2
                """,
            )
            # no partial rebuild necessary, as no trees were modified
            # (newly created tree is already okay)
        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            4 - 2 0 1 2
            5 - 3 0 1 2
            6 - 4 0 1 2
        """,
        )

    def test_move_node_same_tree(self):
        with self.assertNumQueries(12), ConcreteModel.objects.delay_mptt_updates():
            with self.assertNumQueries(7):
                # 2 queries for the transaction around the tree writes (#871),
                # 1 to reload the stored positions of the node and its new parent
                # 1 query to find descendants to take along
                # 1 query for the last sibling
                # 1 for its new place, 1 for the user's fields
                self.c.parent = self.b
                self.c.save()
            # query 3 here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 2 1 2 3 4
                    4 - 2 0 1 2
                    5 - 3 0 1 2
                """,
            )
            # the remaining 4 queries are the partial rebuild.

        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 5
            3 2 1 2 3 4
            4 - 2 0 1 2
            5 - 3 0 1 2
        """,
        )

    def test_move_node_different_tree(self):
        with self.assertNumQueries(12), ConcreteModel.objects.delay_mptt_updates():
            with self.assertNumQueries(7):
                # 2 queries for the transaction around the tree writes (#871),
                # 1 to reload the stored positions of the node and its new parent
                # 1 query to find descendants to take along
                # 1 query for the last sibling
                # 1 for its new place, 1 for the user's fields
                self.d.parent = self.c
                self.d.save()
            # query 3 here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 3 1 2 5 6
                    5 - 3 0 1 2
                """,
            )
            # the other 4 queries are the partial rebuild

        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 3
            3 1 1 1 4 7
            4 3 1 2 5 6
            5 - 3 0 1 2
        """,
        )

    def test_move_node_to_root(self):
        with self.assertNumQueries(13), ConcreteModel.objects.delay_mptt_updates():
            with self.assertNumQueries(8):
                # 2 queries for the transaction around the tree writes (#871),
                # 1 to reload the stored position of the node
                # 1 to find the root it goes next to
                # 1 query to find descendants to take along
                # 1 to update the tree_id on all nodes to the right of that
                # 1 for its new place, 1 for the user's fields
                self.c.parent = None
                self.c.save()
            # 4th query here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    4 - 2 0 1 2
                    5 - 3 0 1 2
                    3 - 4 0 1 2
                """,
            )

        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 4
            2 1 1 1 2 3
            4 - 2 0 1 2
            5 - 3 0 1 2
            3 - 4 0 1 2
        """,
        )

    def test_move_root_to_child(self):
        with self.assertNumQueries(12), ConcreteModel.objects.delay_mptt_updates():
            with self.assertNumQueries(7):
                # 2 queries for the transaction around the tree writes (#871),
                # 1 to reload the stored positions of the node and its new parent
                # 1 query to find descendants to take along
                # 1 query for the last sibling
                # 1 for its new place, 1 for the user's fields
                self.d.parent = self.c
                self.d.save()
            # query 3 here:
            self.assertTreeEqual(
                ConcreteModel.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 3 1 2 5 6
                    5 - 3 0 1 2
                """,
            )
            # the remaining 4 queries are the partial rebuild.

        self.assertTreeEqual(
            ConcreteModel.objects.all(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 3
            3 1 1 1 4 7
            4 3 1 2 5 6
            5 - 3 0 1 2
        """,
        )


class InvalidPositionTests(TreeTestCase):
    def test_refused(self):
        root = Genre.objects.create(name="root")
        node = Genre.objects.create(name="node", parent=root)
        # Without a target, and by build_tree_nodes(), it was ignored.
        for target in (root, node, None):
            for write in (
                lambda target: Genre.objects.get(name="node").move_to(
                    target, "unknown"
                ),
                lambda target: Genre(name="new").insert_at(
                    target, "unknown", save=True
                ),
                lambda target: Genre.objects.build_tree_nodes(
                    {"name": "new"}, target, "unknown"
                ),
            ):
                with (
                    self.subTest(target=target),
                    self.assertRaisesMessage(ValueError, "invalid position"),
                ):
                    write(target)
        self.assertEqual(Genre.objects.count(), 2)


class DelayedPositionTests(TreeTestCase):
    """
    ``delay_mptt_updates()`` keeps the positions of moved and new nodes (#859).
    """

    def setUp(self):
        for name in "ab":
            root = Genre.objects.create(name=name)
            for number in "123":
                Genre.objects.create(name=name + number, parent=root)

    def get(self, name):
        return Genre.objects.get(name=name)

    def names(self):
        return [(node.name, node.level) for node in Genre.objects.all()]

    def assertSameResult(self, write):
        """``write()`` has the same result inside the block."""
        results = []
        for context in (contextlib.nullcontext, Genre.objects.delay_mptt_updates):
            with transaction.atomic():
                with context():
                    write()
                results.append(self.names())
                self.assertEqual(Genre.objects.check_tree(), [])
                transaction.set_rollback(True)
        self.assertEqual(*results)

    def test_single(self):
        for position in ("first-child", "last-child", "left", "right"):
            for target in ("a", "a1", "a2", "a3", "b1"):
                for name in ("a1", "a3", "b2"):
                    if name != target:
                        with self.subTest(name=name, target=target, position=position):
                            self.assertSameResult(
                                lambda name=name, target=target, position=position: (
                                    self.get(name).move_to(self.get(target), position)
                                )
                            )
                with self.subTest(target=target, position=position):
                    self.assertSameResult(
                        lambda target=target, position=position: (
                            Genre.objects.insert_node(
                                Genre(name="new"), self.get(target), position, save=True
                            )
                        )
                    )

    def test_several(self):
        def write():
            for name in ("b3", "b1"):
                self.get(name).move_to(self.get("a"), "last-child")
            Genre.objects.create(name="new", parent=self.get("a"))
            self.get("a2").move_to(self.get("b1"), "right")
            self.get("b3").move_to(self.get("a"), "first-child")
            self.get("a1").move_to(self.get("b3"), "left")
            self.get("a3").move_to(self.get("b2"))
            node = self.get("b2")
            node.parent = self.get("a")
            node.save()

        self.assertSameResult(write)
        write()
        self.assertEqual(
            [node.name for node in self.get("a").get_children()],
            ["a1", "b3", "b1", "a2", "new", "b2"],
        )


class DelayedUpdatesSubtreeMoveTestCase(TreeTestCase):
    """
    Moves of nodes with descendants inside delay_mptt_updates() must take
    the descendants along to the new tree.
    """

    def setUp(self):
        a = Genre.objects.create(name="a")
        a1 = Genre.objects.create(name="a1", parent=a)
        Genre.objects.create(name="a11", parent=a1)
        b = Genre.objects.create(name="b")
        Genre.objects.create(name="b1", parent=b)
        Genre.objects.create(name="c")

    def move(self, name, parent_name):
        with Genre.objects.delay_mptt_updates():
            node = Genre.objects.get(name=name)
            node.parent = parent_name and Genre.objects.get(name=parent_name)
            node.save()
        self.assertValidTrees()
        return Genre.objects.get(name=name)

    def test_move_subtree_to_other_tree(self):
        a1 = self.move("a1", "b")
        self.assertEqual([n.name for n in a1.get_descendants()], ["a11"])
        self.assertEqual(a1.parent.name, "b")

    def test_move_subtree_to_root(self):
        a1 = self.move("a1", None)
        self.assertEqual([n.name for n in a1.get_descendants()], ["a11"])
        self.assertTrue(a1.is_root_node())

    def test_move_root_with_children_into_other_tree(self):
        b = self.move("b", "a")
        self.assertEqual([n.name for n in b.get_descendants()], ["b1"])
        self.assertEqual([n.name for n in Genre.objects.root_nodes()], ["a", "c"])

    def test_move_root_with_children_into_later_tree(self):
        a = self.move("a", "c")
        self.assertEqual([n.name for n in a.get_descendants()], ["a1", "a11"])
        self.assertEqual([n.name for n in Genre.objects.root_nodes()], ["b", "c"])

    def test_move_subtree_next_to_root(self):
        with Genre.objects.delay_mptt_updates():
            a1 = Genre.objects.get(name="a1")
            Genre.objects.move_node(a1, Genre.objects.get(name="a"), "left")
        self.assertValidTrees()
        self.assertEqual(
            [n.name for n in Genre.objects.root_nodes()], ["a1", "a", "b", "c"]
        )
        a1 = Genre.objects.get(name="a1")
        self.assertEqual([n.name for n in a1.get_descendants()], ["a11"])


class TrackTreeInsertionsTestCase(TreeTestCase):
    def tracked(self):
        return Genre._mptt_tracking_base._threadlocal.mptt_delayed_tree_changes

    def test_collapsed_tree_is_forgotten(self):
        with Genre.objects.delay_mptt_updates():
            Genre._mptt_track_tree_modified(2)
            Genre._mptt_track_tree_modified(5)
            # Tree 2 was collapsed, the trees after it move down by one.
            Genre._mptt_track_tree_insertions(3, -1)
            self.assertEqual(self.tracked(), {4})

    def test_inserted_trees_shift_tracked_ids(self):
        with Genre.objects.delay_mptt_updates():
            Genre._mptt_track_tree_modified(1)
            Genre._mptt_track_tree_modified(3)
            Genre._mptt_track_tree_insertions(2, 2)
            self.assertEqual(self.tracked(), {1, 5})


class OrderedInsertionSortingTestCase(TreeTestCase):
    def test_insert_unordered_stuff(self):
        root = OrderedInsertion.objects.create(name="")

        # "b" gets inserted first,
        b = OrderedInsertion.objects.create(name="b", parent=root)

        # "a" gets inserted later,
        a = OrderedInsertion.objects.create(name="a", parent=root)
        # ... but specifying OrderedInsertion.MPTTMeta.order_insertion_by
        # tells django-mptt to order added items by the name. So basically
        # instance "a", added later, will get the first place in the
        # tree. So what's exactly seems to be the problem?
        #
        # The problem is, item "b" will not get refreshed in any
        # way. We need to reload it manually or else there will be problems
        # like the one demonstrated below:

        self.assertIn(a, a.get_ancestors(include_self=True))

        # This will raise an AssertionError, unless we reload the item from
        # the database. As long as we won't come up with a sensible way
        # of reloading all Django instances pointing to a given row in the
        # database...
        #   self.assertIn(b, b.get_ancestors(include_self=True)))
        self.assertRaises(
            AssertionError, self.assertIn, b, b.get_ancestors(include_self=True)
        )

        # ... we need to reload it properly ourselves:
        b.refresh_from_db()
        self.assertIn(b, b.get_ancestors(include_self=True))

    def test_reorder_root_nodes_no_duplicate_tree_ids(self):
        # Regression test for #687: saving a root node after changing its
        # order_insertion_by field could produce duplicate tree_ids,
        # especially when iterating over a queryset loaded before any moves.
        OrderedInsertion.objects.create(name="a")
        OrderedInsertion.objects.create(name="c")
        OrderedInsertion.objects.create(name="e")
        OrderedInsertion.objects.create(name="g")

        # Load all nodes at once — simulates the reporter's pattern of
        # iterating over a pre-loaded queryset and saving each.
        new_names = {"a": "d", "c": "b", "e": "f", "g": "h"}
        nodes = list(OrderedInsertion.objects.filter(parent=None))
        for node in nodes:
            node.name = new_names[node.name]
            node.save()

        tree_ids = list(
            OrderedInsertion.objects.filter(parent=None).values_list(
                "tree_id", flat=True
            )
        )
        self.assertEqual(
            len(tree_ids),
            len(set(tree_ids)),
            f"Duplicate tree_ids after reorder: {tree_ids}",
        )
        names = list(
            OrderedInsertion.objects.filter(parent=None).values_list("name", flat=True)
        )
        self.assertEqual(names, ["b", "d", "f", "h"])


class OrderedInsertionStaleParentTestCase(TreeTestCase):
    def test_stale_parent(self):
        root = OrderedInsertion.objects.create(name="root")
        other_root = OrderedInsertion.objects.get(pk=root.pk)
        OrderedInsertion.objects.create(name="b", parent=other_root)
        # root's in-memory rght still says it has no children
        OrderedInsertion.objects.create(name="a", parent=root)
        self.assertEqual(
            [n.name for n in OrderedInsertion.objects.get(pk=root.pk).get_children()],
            ["a", "b"],
        )


class OrderedInsertionDelayedUpdatesTestCase(TreeTestCase):
    def setUp(self):
        self.c = OrderedInsertion.objects.create(name="c")
        self.d = OrderedInsertion.objects.create(name="d", parent=self.c)
        self.e = OrderedInsertion.objects.create(name="e", parent=self.c)
        self.f = OrderedInsertion.objects.create(name="f")
        self.z = OrderedInsertion.objects.create(name="z")
        # state is now:
        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            4 - 2 0 1 2
            5 - 3 0 1 2
        """,
        )

    def test_insert_child(self):
        with self.assertNumQueries(7), OrderedInsertion.objects.delay_mptt_updates():
            with self.assertNumQueries(2):
                # 1 query here:
                OrderedInsertion.objects.create(name="dd", parent=self.c)
            # 2nd query here:
            self.assertTreeEqual(
                OrderedInsertion.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    6 1 1 1 6 7
                    4 - 2 0 1 2
                    5 - 3 0 1 2
                """,
            )
            # remaining 4 queries are the partial rebuild process.

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 3
            6 1 1 1 4 5
            3 1 1 1 6 7
            4 - 2 0 1 2
            5 - 3 0 1 2
        """,
        )

    def test_insert_root(self):
        with self.assertNumQueries(6), OrderedInsertion.objects.delay_mptt_updates():
            with self.assertNumQueries(5):
                # 2 queries for the transaction around the tree writes (#871),
                # 3 queries required here:
                #   1. get correct tree_id (delay_mptt_updates doesn't handle
                #       root-level ordering when using ordered insertion)
                #   2. increment tree_id of all following trees
                #   3. insert the object
                OrderedInsertion.objects.create(name="ee")
            # 4th query here:
            self.assertTreeEqual(
                OrderedInsertion.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    6 - 2 0 1 2
                    4 - 3 0 1 2
                    5 - 4 0 1 2
                """,
            )
            # no partial rebuild is required
        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
            6 - 2 0 1 2
            4 - 3 0 1 2
            5 - 4 0 1 2
        """,
        )

    def test_move_node_same_tree(self):
        with self.assertNumQueries(7), OrderedInsertion.objects.delay_mptt_updates():
            with self.assertNumQueries(2):
                # 1 to get the stored tree_id, 1 update query
                self.e.name = "before d"
                self.e.save()
            # query 2 here:
            self.assertTreeEqual(
                OrderedInsertion.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 - 2 0 1 2
                    5 - 3 0 1 2
                """,
            )
            # the remaining 4 queries are the partial rebuild.

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 6
            3 1 1 1 2 3
            2 1 1 1 4 5
            4 - 2 0 1 2
            5 - 3 0 1 2
        """,
        )

    def test_move_node_different_tree(self):
        with self.assertNumQueries(13), OrderedInsertion.objects.delay_mptt_updates():
            with self.assertNumQueries(8):
                # 2 queries for the transaction around the tree writes (#871),
                # 1 to reload the stored positions of the node and its new parent
                # 2 to find the new sibling and its parent
                # 1 query to find descendants to take along
                # 1 for its new place, 1 for the user's fields
                self.f.parent = self.c
                self.f.name = "dd"
                self.f.save()
            # query 3 here:
            self.assertTreeEqual(
                OrderedInsertion.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 1 1 1 4 5
                    5 - 3 0 1 2
                """,
            )
            # the remaining 4 queries are the partial rebuild

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 3
            4 1 1 1 4 5
            3 1 1 1 6 7
            5 - 3 0 1 2
        """,
        )

    def test_move_node_to_root(self):
        with self.assertNumQueries(13), OrderedInsertion.objects.delay_mptt_updates():
            with self.assertNumQueries(8):
                # 2 queries for the transaction around the tree writes (#871),
                # 1 to reload the stored position of the node
                # 1 to find the root it goes next to
                # 1 query to find descendants to take along
                # 1 to update the tree_id on all nodes to the right of that
                # 1 for its new place, 1 for the user's fields
                self.e.parent = None
                self.e.save()
            # query 4 here:
            self.assertTreeEqual(
                OrderedInsertion.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 - 2 0 1 2
                    4 - 3 0 1 2
                    5 - 4 0 1 2
                """,
            )

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 4
            2 1 1 1 2 3
            3 - 2 0 1 2
            4 - 3 0 1 2
            5 - 4 0 1 2
        """,
        )

    def test_move_root_to_child(self):
        with self.assertNumQueries(12), OrderedInsertion.objects.delay_mptt_updates():
            with self.assertNumQueries(7):
                # 2 queries for the transaction around the tree writes (#871),
                # 1 to reload the stored positions of the node and its new parent
                # 1 to find the new sibling
                # 1 query to find descendants to take along
                # 1 for its new place, 1 for the user's fields
                self.f.parent = self.e
                self.f.save()
            # query 3 here:
            self.assertTreeEqual(
                OrderedInsertion.objects.all(),
                """
                    1 - 1 0 1 6
                    2 1 1 1 2 3
                    3 1 1 1 4 5
                    4 3 1 2 5 6
                    5 - 3 0 1 2
                """,
            )
            # the remaining 4 queries are the partial rebuild.

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 3
            3 1 1 1 4 7
            4 3 1 2 5 6
            5 - 3 0 1 2
        """,
        )


class RebuildTests(TreeTestCase):
    def setUp(self):
        for name in "abc":
            Genre.objects.create(name=name)

    def test_rebuild_one_tree(self):
        Genre.objects.filter(name__in="bc").update(rght=9)
        Genre.objects.rebuild(tree_id=2)
        self.assertEqual(
            list(Genre.objects.values_list("name", "tree_id", "rght")),
            [("a", 1, 2), ("b", 2, 2), ("c", 3, 9)],
        )
        Genre.objects.rebuild()

    def test_rebuild_takes_no_other_filters(self):
        # Used to number the matching trees from 1, whatever other trees had
        # these ids already.
        for rebuild in (
            Genre.objects.rebuild,
            functools.partial(Genre.objects.partial_rebuild, 1),
        ):
            with self.assertRaises(TypeError):
                rebuild(name="c")
        self.assertEqual(
            list(Genre.objects.values_list("name", "tree_id")),
            [("a", 1), ("b", 2), ("c", 3)],
        )

    def test_rebuild_one_tree_with_two_roots(self):
        # Used to give the second root the id of the next tree.
        Genre.objects.filter(name="b").update(tree_id=1)
        Genre.objects.filter(name="c").update(tree_id=2)
        for rebuild in (Genre.objects.rebuild, Genre.objects.partial_rebuild):
            with self.assertRaisesMessage(RuntimeError, "do a full rebuild"):
                rebuild(tree_id=1)
        self.assertEqual(
            list(Genre.objects.order_by("name").values_list("name", "tree_id")),
            [("a", 1), ("b", 1), ("c", 2)],
        )
        Genre.objects.rebuild()


class ManagerTests(TreeTestCase):
    fixtures = ["categories.json", "genres.json", "persons.json"]

    def test_rebuild_writes_only_changed_nodes(self):
        before = get_tree_details(Genre.objects.all())
        # select roots, select children, no update
        with self.assertNumQueries(2):
            Genre.objects.rebuild()

        Genre.objects.filter(name="Action RPG").update(lft=0)
        with self.assertNumQueries(3):
            Genre.objects.rebuild()
        self.assertTreeEqual(Genre.objects.all(), before)

    def test_all_managers_are_different(self):
        # all tree managers should be different. otherwise, possible infinite recursion.
        seen = {}
        for model in apps.get_models():
            if not issubclass(model, MPTTModel):
                continue
            tm = model._tree_manager
            if id(tm) in seen:
                self.fail(
                    f"Tree managers for {model.__name__} and {seen[id(tm)].__name__} are the same manager"
                )
            seen[id(tm)] = model

    def test_manager_multi_table_inheritance(self):
        self.assertIs(Student._tree_manager.model, Student)
        self.assertIs(Student._tree_manager.tree_model, Person)

        self.assertIs(Person._tree_manager.model, Person)
        self.assertIs(Person._tree_manager.tree_model, Person)

    def test_all_managers_have_correct_model(self):
        # all tree managers should have the correct model.
        for model in apps.get_models():
            if not issubclass(model, MPTTModel):
                continue
            self.assertEqual(model._tree_manager.model, model)

    def test_base_manager_infinite_recursion(self):
        # repeatedly calling _base_manager should eventually return None
        for model in apps.get_models():
            if not issubclass(model, MPTTModel):
                continue
            manager = model._tree_manager
            for _i in range(20):
                manager = manager._base_manager
                if manager is None:
                    break
            else:
                self.fail(
                    "Detected infinite recursion in %s._tree_manager._base_manager"
                    % model
                )

    def test_proxy_custom_manager(self):
        self.assertIsInstance(SingleProxyModel._tree_manager, CustomTreeManager)
        # Proxy models delegate to a plain tree manager bound to the proxy.
        base_manager = SingleProxyModel._tree_manager._base_manager
        self.assertIs(type(base_manager), TreeManager)
        self.assertIs(base_manager.model, SingleProxyModel)

        self.assertIsInstance(SingleProxyModel.objects, CustomTreeManager)
        self.assertIs(type(SingleProxyModel.objects._base_manager), TreeManager)

    def test_proxy_queryset_returns_proxy_instances(self):
        # get_ancestors/get_descendants must return instances of the proxy class,
        # not the concrete class (regression test for #802).
        from myapp.models import ConcreteModel, SingleProxyModel

        root = ConcreteModel.objects.create(name="root")
        child = SingleProxyModel.objects.create(name="child", parent=root)
        grandchild = SingleProxyModel.objects.create(name="grandchild", parent=child)

        ancestors = grandchild.get_ancestors()
        self.assertTrue(
            all(isinstance(obj, SingleProxyModel) for obj in ancestors),
            "get_ancestors() returned non-proxy instances",
        )

        descendants = root.get_descendants()
        # descendants of a concrete root include proxy children
        self.assertIn(grandchild.pk, descendants.values_list("pk", flat=True))

    def test_proxy_filtered_manager_traversal(self):
        # Tree traversal must not be restricted by a proxy manager's
        # get_queryset() filters (#853).
        root = OrderedInsertion.objects.create(name="root")
        child = OrderedInsertion.objects.create(name="child", parent=root)
        OrderedInsertion.objects.create(name="grandchild", parent=child)

        grandchild = SecondLevelOrderedInsertion.objects.get(name="grandchild")
        self.assertEqual(grandchild.get_root().pk, root.pk)
        self.assertIsInstance(grandchild.get_root(), SecondLevelOrderedInsertion)
        self.assertEqual(
            [node.name for node in grandchild.get_ancestors()], ["root", "child"]
        )
        self.assertTrue(
            all(
                isinstance(node, SecondLevelOrderedInsertion)
                for node in grandchild.get_ancestors()
            )
        )

    def test_proxy_filtered_manager_insert_root(self):
        # Inserting a root node through a filtered proxy manager must shift
        # the tree_id of every node in the following trees, not only of the
        # nodes visible through the manager (#853).
        b = OrderedInsertion.objects.create(name="b")
        OrderedInsertion.objects.create(name="b-child", parent=b)
        RootLevelOrderedInsertion.objects.create(name="a")

        self.assertEqual(
            [
                (node.name, node.tree_id, node.lft, node.rght)
                for node in OrderedInsertion.objects.all()
            ],
            [("a", 1, 1, 2), ("b", 2, 1, 4), ("b-child", 2, 2, 3)],
        )

    def test_get_queryset_descendants(self):
        def get_desc_names(qs, include_self=False):
            desc = qs.model.objects.get_queryset_descendants(
                qs, include_self=include_self
            )
            return list(desc.values_list("name", flat=True).order_by("name"))

        qs = Category.objects.filter(Q(name="Nintendo Wii") | Q(name="PlayStation 3"))

        self.assertEqual(
            get_desc_names(qs),
            ["Games", "Games", "Hardware & Accessories", "Hardware & Accessories"],
        )

        self.assertEqual(
            get_desc_names(qs, include_self=True),
            [
                "Games",
                "Games",
                "Hardware & Accessories",
                "Hardware & Accessories",
                "Nintendo Wii",
                "PlayStation 3",
            ],
        )

        qs = Genre.objects.filter(parent=None)

        self.assertEqual(
            get_desc_names(qs),
            [
                "2D Platformer",
                "3D Platformer",
                "4D Platformer",
                "Action RPG",
                "Horizontal Scrolling Shootemup",
                "Platformer",
                "Shootemup",
                "Tactical RPG",
                "Vertical Scrolling Shootemup",
            ],
        )

        self.assertEqual(
            get_desc_names(qs, include_self=True),
            [
                "2D Platformer",
                "3D Platformer",
                "4D Platformer",
                "Action",
                "Action RPG",
                "Horizontal Scrolling Shootemup",
                "Platformer",
                "Role-playing Game",
                "Shootemup",
                "Tactical RPG",
                "Vertical Scrolling Shootemup",
            ],
        )

    def _get_anc_names(self, qs, include_self=False):
        ancestor = qs.model.objects.get_queryset_ancestors(
            qs, include_self=include_self
        )
        return list(ancestor.values_list("name", flat=True).order_by("name"))

    def test_get_queryset_ancestors(self):
        qs = Category.objects.filter(Q(name="Nintendo Wii") | Q(name="PlayStation 3"))

        self.assertEqual(self._get_anc_names(qs), ["PC & Video Games"])

        self.assertEqual(
            self._get_anc_names(qs, include_self=True),
            ["Nintendo Wii", "PC & Video Games", "PlayStation 3"],
        )

        qs = Genre.objects.filter(parent=None)
        self.assertEqual(self._get_anc_names(qs), [])
        self.assertEqual(
            self._get_anc_names(qs, include_self=True), ["Action", "Role-playing Game"]
        )

    def test_get_queryset_ancestors_regression_379(self):
        # https://github.com/django-mptt/django-mptt/issues/379
        qs = Genre.objects.all()
        self.assertEqual(
            self._get_anc_names(qs, include_self=True),
            list(Genre.objects.values_list("name", flat=True).order_by("name")),
        )

    def test_get_queryset_descendants_excludes_siblings_517(self):
        # https://github.com/django-mptt/django-mptt/issues/517
        # When siblings are contiguous, the bounding-box range used to
        # include intermediate siblings in the result.
        root = Genre.objects.create(name="Root517")
        child1 = Genre.objects.create(name="Child1", parent=root)
        child2 = Genre.objects.create(name="Child2", parent=root)
        child3 = Genre.objects.create(name="Child3", parent=root)
        Genre.objects.create(name="Grandchild1", parent=child1)
        Genre.objects.create(name="Grandchild2", parent=child2)
        Genre.objects.create(name="Grandchild3", parent=child3)
        Genre.objects.create(name="Grandchild4", parent=child3)

        level_1_qs = Genre.objects.filter(parent=root)
        desc_names = set(
            Genre.objects.get_queryset_descendants(
                level_1_qs, include_self=False
            ).values_list("name", flat=True)
        )
        self.assertNotIn("Child2", desc_names)
        self.assertNotIn("Child3", desc_names)
        self.assertEqual(
            desc_names,
            {"Grandchild1", "Grandchild2", "Grandchild3", "Grandchild4"},
        )

        anc_names = set(
            Genre.objects.get_queryset_ancestors(
                level_1_qs, include_self=False
            ).values_list("name", flat=True)
        )
        self.assertEqual(anc_names, {"Root517"})

    def test_custom_querysets(self):
        """
        Test that a custom manager also provides custom querysets.
        """

        self.assertTrue(isinstance(Person.objects.all(), CustomTreeQueryset))
        self.assertTrue(
            isinstance(Person.objects.all()[0].get_children(), CustomTreeQueryset)
        )
        self.assertTrue(hasattr(Person.objects.none(), "custom_method"))

        # Check that empty querysets get custom methods
        self.assertTrue(
            hasattr(Person.objects.all()[0].get_children().none(), "custom_method")
        )

        self.assertEqual(type(Person.objects.all()), type(Person.objects.root_nodes()))

    def test_manager_from_custom_queryset(self):
        """
        Test that a manager created from a custom queryset works.
        Regression test for #378.
        """
        TreeManager.from_queryset(CustomTreeQueryset)().contribute_to_class(
            Genre, "my_manager"
        )

        self.assertIsInstance(Genre.my_manager.get_queryset(), CustomTreeQueryset)

    def test_num_queries_on_get_queryset_descendants(self):
        """
        Test the number of queries to access descendants
        is not O(n).
        At the moment it is O(1)+1.
        Ideally we should aim for O(1).
        """
        with self.assertNumQueries(2):
            qs = Category.objects.get_queryset_descendants(
                Category.objects.all(), include_self=True
            )
            self.assertEqual(len(qs), 10)

    def test_default_manager_with_multiple_managers(self):
        """
        Test that a model with multiple managers defined always uses the
        default manager as the tree manager.
        """
        self.assertEqual(type(MultipleManagerModel._tree_manager), TreeManager)


class CacheTreeChildrenTestCase(TreeTestCase):
    """
    Tests for the ``cache_tree_children`` template filter.
    """

    fixtures = ["categories.json"]

    def test_cache_tree_children_caches_parents(self):
        """
        Ensures that each node's parent is cached by ``cache_tree_children``.
        """
        # Ensure only 1 query is used during this test
        with self.assertNumQueries(1):
            roots = cache_tree_children(Category.objects.all())
            games = roots[0]
            wii = games.get_children()[0]
            wii_games = wii.get_children()[0]
            # Ensure that ``wii`` is cached as ``parent`` on ``wii_games``, and
            # likewise for ``games`` being ``parent`` on the attached ``wii``
            self.assertEqual(wii, wii_games.parent)
            self.assertEqual(games, wii_games.parent.parent)

    def test_cache_tree_children_with_invalid_ordering(self):
        """
        Ensures that ``cache_tree_children`` fails with a ``ValueError`` when
        passed a list which is not in tree order.
        """

        with self.assertNumQueries(1), self.assertRaises(ValueError):
            cache_tree_children(list(Category.objects.order_by("-id")))

        # Passing a list with correct ordering should work, though.
        with self.assertNumQueries(1):
            cache_tree_children(list(Category.objects.all()))

        # The exact ordering tuple doesn't matter, long as the nodes end up in depth-first order.
        cache_tree_children(Category.objects.order_by("tree_id", "lft", "name"))
        cache_tree_children(Category.objects.filter(tree_id=1).order_by("lft"))

    def test_wide_level(self):
        root = Genre.objects.create(name="root")
        for i in range(20):
            child = Genre.objects.create(name=f"c{i}", parent=root)
            Genre.objects.create(name=f"g{i}", parent=child)

        for ordering in [("tree_id", "lft"), ("level", "tree_id", "lft")]:
            nodes = list(Genre.objects.order_by(*ordering))
            with self.assertNumQueries(0):
                (root,) = cache_tree_children(nodes)
                for child in root.get_children():
                    (grandchild,) = child.get_children()
                    self.assertEqual(grandchild.name, "g" + child.name[1:])

    def test_cached_ancestors_ordering(self):
        roots = cache_tree_children(Category.objects.all())
        cached = roots[0].get_children()[0].get_children()[0]
        wii_games = Category.objects.get(pk=cached.pk)
        expected = list(wii_games.get_ancestors(ascending=True))
        self.assertEqual(len(expected), 2)

        with self.assertNumQueries(0):
            self.assertEqual(list(cached.get_ancestors(ascending=True)), expected)
            self.assertEqual(list(cached.get_ancestors()), expected[::-1])
            self.assertEqual(
                list(cached.get_ancestors(ascending=True, include_self=True)),
                [wii_games, *expected],
            )


class RecurseTreeTestCase(TreeTestCase):
    """
    Tests for the ``recursetree`` template filter.
    """

    fixtures = ["categories.json"]
    template = re.sub(
        r"(?m)^[\s]+",
        "",
        """
        {% load mptt_tags %}
        <ul>
            {% recursetree nodes %}
                <li>
                    {{ node.name }}
                    {% if not node.is_leaf_node %}
                        <ul class="children">
                            {{ children }}
                        </ul>
                    {% endif %}
                </li>
            {% endrecursetree %}
        </ul>
    """,
    )

    def test_leaf_html(self):
        html = (
            Template(self.template)
            .render(
                Context(
                    {
                        "nodes": Category.objects.filter(pk=10),
                    }
                )
            )
            .replace("\n", "")
        )
        self.assertEqual(html, "<ul><li>Hardware &amp; Accessories</li></ul>")

    def test_nonleaf_html(self):
        qs = Category.objects.get(pk=8).get_descendants(include_self=True)
        html = (
            Template(self.template)
            .render(
                Context(
                    {
                        "nodes": qs,
                    }
                )
            )
            .replace("\n", "")
        )
        self.assertEqual(
            html,
            (
                '<ul><li>PlayStation 3<ul class="children">'
                "<li>Games</li><li>Hardware &amp; Accessories</li></ul></li></ul>"
            ),
        )

    def test_parsing_fail(self):
        self.assertRaises(
            TemplateSyntaxError,
            Template,
            "{% load mptt_tags %}{% recursetree %}{% endrecursetree %}",
        )

    def test_cached_ancestors(self):
        template = Template(
            """
            {% load mptt_tags %}
            {% recursetree nodes %}
                {{ node.get_ancestors|join:" > " }} {{ node.name }}
                {% if not node.is_leaf_node %}
                    {{ children }}
                {% endif %}
            {% endrecursetree %}
        """
        )
        with self.assertNumQueries(1):
            qs = Category.objects.all()
            template.render(Context({"nodes": qs}))


class TreeInfoTestCase(TreeTestCase):
    fixtures = ["genres.json"]
    template = re.sub(
        r"(?m)^[\s]+",
        "",
        """
        {% load mptt_tags %}
        {% for node, structure in nodes|tree_info %}
        {% if structure.new_level %}<ul><li>{% else %}</li><li>{% endif %}
        {{ node.pk }}
        {% for level in structure.closed_levels %}</li></ul>{% endfor %}
        {% endfor %}""",
    )

    template_with_ancestors = re.sub(
        r"(?m)^[\s]+",
        "",
        """
        {% load mptt_tags %}
        {% for node, structure in nodes|tree_info:"ancestors" %}
        {% if structure.new_level %}<ul><li>{% else %}</li><li>{% endif %}
        {{ node.pk }}
        {% for ancestor in structure.ancestors %}
            {% if forloop.first %}A:{% endif %}
            {{ ancestor }}{% if not forloop.last %},{% endif %}
        {% endfor %}
        {% for level in structure.closed_levels %}</li></ul>{% endfor %}
        {% endfor %}""",
    )

    def test_tree_info_html(self):
        html = (
            Template(self.template)
            .render(
                Context(
                    {
                        "nodes": Genre.objects.all(),
                    }
                )
            )
            .replace("\n", "")
        )

        self.assertEqual(
            html,
            "<ul><li>1<ul><li>2<ul><li>3</li><li>4</li><li>5</li></ul></li>"
            "<li>6<ul><li>7</li><li>8</li></ul></li></ul></li><li>9<ul>"
            "<li>10</li><li>11</li></ul></li></ul>",
        )

        html = (
            Template(self.template)
            .render(
                Context(
                    {
                        "nodes": Genre.objects.filter(
                            **{
                                "%s__gte" % Genre._mptt_meta.level_attr: 1,
                                "%s__lte" % Genre._mptt_meta.level_attr: 2,
                            }
                        ),
                    }
                )
            )
            .replace("\n", "")
        )

        self.assertEqual(
            html,
            "<ul><li>2<ul><li>3</li><li>4</li><li>5</li></ul></li><li>6<ul>"
            "<li>7</li><li>8</li></ul></li><li>10</li><li>11</li></ul>",
        )

        html = (
            Template(self.template_with_ancestors)
            .render(
                Context(
                    {
                        "nodes": Genre.objects.filter(
                            **{
                                "%s__gte" % Genre._mptt_meta.level_attr: 1,
                                "%s__lte" % Genre._mptt_meta.level_attr: 2,
                            }
                        ),
                    }
                )
            )
            .replace("\n", "")
        )

        self.assertEqual(
            html,
            "<ul><li>2<ul><li>3A:Platformer</li><li>4A:Platformer</li>"
            "<li>5A:Platformer</li></ul></li><li>6<ul><li>7A:Shootemup</li>"
            "<li>8A:Shootemup</li></ul></li><li>10</li><li>11</li></ul>",
        )


class FullTreeTestCase(TreeTestCase):
    fixtures = ["genres.json"]
    template = re.sub(
        r"(?m)^[\s]+",
        "",
        """
        {% load mptt_tags %}
        {% full_tree_for_model myapp.Genre as tree %}
        {% for node in tree %}{{ node.pk }},{% endfor %}
        """,
    )

    def test_full_tree_html(self):
        html = Template(self.template).render(Context({})).replace("\n", "")
        self.assertEqual(html, "1,2,3,4,5,6,7,8,9,10,11,")

    def test_invalid_model(self):
        for model in ("myapp.Nonexistent", "nonexistent.Genre", "Genre"):
            template = Template(
                "{%% load mptt_tags %%}{%% full_tree_for_model %s as tree %%}" % model
            )
            with self.subTest(model=model), self.assertRaises(TemplateSyntaxError):
                template.render(Context({}))


class DrilldownTreeTestCase(TreeTestCase):
    fixtures = ["genres.json"]
    template = re.sub(
        r"(?m)^[\s]+",
        "",
        """
        {% load mptt_tags %}
        {% drilldown_tree_for_node node as tree count myapp.Game.genre in game_count %}
        {% for n in tree %}
            {% if n == node %}[{% endif %}
            {{ n.pk }}:{{ n.game_count }}
            {% if n == node %}]{% endif %}{% if not forloop.last %},{% endif %}
        {% endfor %}
        """,
    )

    def render_for_node(self, pk, cumulative=False, m2m=False, all_descendants=False):
        template = self.template
        if all_descendants:
            template = template.replace(
                " count myapp.Game.genre in game_count ", " all_descendants "
            )
        if cumulative:
            template = template.replace(" count ", " cumulative count ")
        if m2m:
            template = template.replace("Game.genre", "Game.genres_m2m")

        return (
            Template(template)
            .render(
                Context(
                    {
                        "node": Genre.objects.get(pk=pk),
                    }
                )
            )
            .replace("\n", "")
        )

    def test_malformed_arguments(self):
        for arguments in (
            "node as tree typo",
            "node as tree cumulative count myapp.Game.genre in game_count all_descendants",
        ):
            with (
                self.subTest(arguments=arguments),
                self.assertRaises(TemplateSyntaxError),
            ):
                Template(
                    "{%% load mptt_tags %%}{%% drilldown_tree_for_node %s %%}"
                    % arguments
                )

    def test_invalid_foreign_key(self):
        # Unknown models and malformed specs are template errors, like in
        # full_tree_for_model, not LookupError / ValueError.
        for foreign_key in (
            "myapp.Nonexistent.genre",
            "nonexistent.Game.genre",
            "myapp.Game",
            "myapp.Game.genre.extra",
            "myapp.Game.nonexistent",
        ):
            template = Template(
                "{%% load mptt_tags %%}"
                "{%% drilldown_tree_for_node node as tree count %s in c %%}"
                % foreign_key
            )
            with (
                self.subTest(foreign_key=foreign_key),
                self.assertRaises(TemplateSyntaxError),
            ):
                template.render(Context({"node": Genre.objects.get(pk=1)}))

    def test_drilldown_html(self):
        for idx, genre in enumerate(Genre.objects.all()):
            for i in range(idx):
                game = genre.game_set.create(name="Game %s" % i)
                genre.games_m2m.add(game)

        self.assertEqual(self.render_for_node(1), "[1:],2:1,6:5")
        self.assertEqual(self.render_for_node(2), "1:,[2:],3:2,4:3,5:4")

        self.assertEqual(self.render_for_node(1, cumulative=True), "[1:],2:10,6:18")
        self.assertEqual(
            self.render_for_node(2, cumulative=True), "1:,[2:],3:2,4:3,5:4"
        )

        self.assertEqual(self.render_for_node(1, m2m=True), "[1:],2:1,6:5")
        self.assertEqual(self.render_for_node(2, m2m=True), "1:,[2:],3:2,4:3,5:4")

        self.assertEqual(
            self.render_for_node(1, cumulative=True, m2m=True), "[1:],2:10,6:18"
        )
        self.assertEqual(
            self.render_for_node(2, cumulative=True, m2m=True), "1:,[2:],3:2,4:3,5:4"
        )

        self.assertEqual(
            self.render_for_node(1, all_descendants=True), "[1:],2:,3:,4:,5:,6:,7:,8:"
        )
        self.assertEqual(
            self.render_for_node(2, all_descendants=True), "1:,[2:],3:,4:,5:"
        )


class TestAutoNowDateFieldModel(TreeTestCase):
    # https://github.com/django-mptt/django-mptt/issues/175

    def test_save_auto_now_date_field_model(self):
        a = AutoNowDateFieldModel()
        a.save()


class RegisteredRemoteModel(TreeTestCase):
    def test_save_registered_model(self):
        g1 = Group.objects.create(name="group 1")
        g1.save()


class TestAltersData(TreeTestCase):
    def test_alters_data(self):
        node = Node()
        output = Template("{{ node.save }}").render(
            Context(
                {
                    "node": node,
                }
            )
        )
        self.assertEqual(output, "")
        self.assertEqual(node.pk, None)

        node.save()
        self.assertNotEqual(node.pk, None)

        output = Template("{{ node.delete }}").render(
            Context(
                {
                    "node": node,
                }
            )
        )

        self.assertEqual(node, Node.objects.get(pk=node.pk))


class TestDebugInfo(TreeTestCase):
    fixtures = ["categories.json"]

    def test_debug_info(self):
        with io.StringIO() as out:
            print_debug_info(Category.objects.all(), file=out)
            output = out.getvalue()

        self.assertIn("1,0,,1,1,20", output)

    def test_debug_info_with_non_ascii_representations(self):
        Category.objects.create(name="El niño")

        with io.StringIO() as out:
            print_debug_info(Category.objects.all(), file=out)
            output = out.getvalue()

        self.assertIn("El niño", output)


class MPTTModelAdminFormfieldTestCase(TreeTestCase):
    def test_foreign_key_required(self):
        model_admin = MPTTModelAdmin(Item, AdminSite())
        category_pk = Item._meta.get_field("category_pk")  # null=True, blank=False
        self.assertTrue(
            model_admin.formfield_for_foreignkey(category_pk, None).required
        )
        self.assertFalse(
            model_admin.formfield_for_foreignkey(
                category_pk, None, required=False
            ).required
        )

        model_admin = MPTTModelAdmin(UUIDNode, AdminSite())
        parent = UUIDNode._meta.get_field("parent")  # blank=True
        self.assertFalse(model_admin.formfield_for_foreignkey(parent, None).required)


class AdminBatch(TreeTestCase):
    fixtures = ["categories.json"]

    def test_changelist(self):
        user = User.objects.create_superuser("admin", "test@example.com", "p")

        self.client.login(username=user.username, password="p")

        response = self.client.get("/admin/myapp/category/")
        self.assertContains(response, 'name="_selected_action"', 10)

        mptt_opts = Category._mptt_meta
        self.assertSequenceEqual(
            response.context["cl"].result_list.query.order_by[:2],
            [mptt_opts.tree_id_attr, mptt_opts.left_attr],
        )

        data = {
            "action": "delete_selected",
            "_selected_action": ["5", "8", "9"],
        }
        response = self.client.post("/admin/myapp/category/", data)
        self.assertRegex(response.rendered_content, r'value="Yes, I(\'|’)m sure"')

        data["post"] = "yes"
        response = self.client.post("/admin/myapp/category/", data)

        self.assertRedirects(response, "/admin/myapp/category/")

        self.assertEqual(Category.objects.count(), 4)

        # Batch deletion has not clobbered MPTT values, because our method
        # delete_selected_tree has been used.
        self.assertTreeEqual(
            Category.objects.all(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 7
            3 2 1 2 3 4
            4 2 1 2 5 6
        """,
        )

    def test_actions_without_deprecation_warnings(self):
        user = User.objects.create_superuser("admin", "test@example.com", "p")
        self.client.login(username=user.username, password="p")

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.client.get("/admin/myapp/category/")
            self.client.post(
                "/admin/myapp/category/",
                {"action": "delete_selected", "_selected_action": ["5"], "post": "yes"},
            )

        self.assertEqual(
            [str(w.message) for w in caught if "action" in str(w.message)], []
        )
        # delete_selected_tree removed node 5 with its descendants.
        self.assertEqual(Category.objects.count(), 7)

    def run_delete_selected_tree(self, user, model, related_models, queryset):
        admin_site = AdminSite(name="delete_selected_tree")
        modeladmin = MPTTModelAdmin(model, admin_site)
        admin_site.register(model, MPTTModelAdmin)
        for related_model in related_models:
            admin_site.register(related_model)
        request = RequestFactory().post("/", {"post": "yes"})
        request.user = user
        request.session = {}
        request._messages = FallbackStorage(request)
        return modeladmin.delete_selected_tree(modeladmin, request, queryset)

    def test_delete_selected_tree_cascade_permissions(self):
        user = User.objects.create_user("staff", "staff@example.com", "p")
        user.is_staff = True
        user.save()
        user.user_permissions.add(
            *Permission.objects.filter(
                codename__in=["delete_category", "view_category", "change_category"]
            )
        )
        user = User.objects.get(pk=user.pk)
        category = Category.objects.get(pk=5)
        Item.objects.create(name="item", category_pk=category)

        with self.assertRaises(PermissionDenied):
            self.run_delete_selected_tree(
                user, Category, [Item], Category.objects.filter(pk=5)
            )
        self.assertTrue(Item.objects.exists())
        self.assertTrue(Category.objects.filter(pk=5).exists())

    def test_delete_selected_tree_protected(self):
        user = User.objects.create_superuser("admin", "test@example.com", "p")
        root = Genre.objects.create(name="root")
        child = Genre.objects.create(name="child", parent=root)
        ProtectedGenreRef.objects.create(genre=child)

        response = self.run_delete_selected_tree(
            user, Genre, [ProtectedGenreRef], Genre.objects.filter(pk=root.pk)
        )
        # The confirmation page lists the protected objects instead.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Genre.objects.count(), 2)


class TestUnsaved(TreeTestCase):
    def test_unsaved(self):
        for method in [
            "get_ancestors",
            "get_family",
            "get_children",
            "get_descendants",
            "get_leafnodes",
            "get_next_sibling",
            "get_previous_sibling",
            "get_root",
            "get_siblings",
        ]:
            self.assertRaisesRegex(
                ValueError,
                "Cannot call %s on unsaved Genre instances" % method,
                getattr(Genre(), method),
            )


class CopyNodeTestCase(TreeTestCase):
    """
    Copying a node the way Django documents it (pk = None and
    _state.adding = True) inserts a new node instead of reusing the
    original's tree fields.
    """

    def _copy(self, node, name):
        node.pk = None
        node._state.adding = True
        node.name = name
        node.save()
        return node

    def test_copy_leaf(self):
        root = Genre.objects.create(name="root")
        a = Genre.objects.create(name="a", parent=root)
        Genre.objects.create(name="a1", parent=a)
        Genre.objects.create(name="b", parent=root)

        copy = Genre.objects.select_related("parent").get(name="b")
        parent = copy.parent
        self._copy(copy, "copy")

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 10
            2 1 1 1 2 5
            3 2 1 2 3 4
            4 1 1 1 6 7
            5 1 1 1 8 9""",
        )
        # The cached parent is updated by the size of the copy, not of the
        # original's stale lft/rght.
        self.assertEqual(parent.rght, 10)

    def test_copy_node_with_children(self):
        root = Genre.objects.create(name="root")
        a = Genre.objects.create(name="a", parent=root)
        Genre.objects.create(name="a1", parent=a)

        copy = Genre.objects.select_related("parent").get(name="a")
        parent = copy.parent
        self._copy(copy, "copy")

        # Descendants are not copied, the copy is a new leaf.
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 5
            3 2 1 2 3 4
            4 1 1 1 6 7""",
        )
        self.assertEqual(parent.rght, 8)

    def test_copy_root(self):
        root = Genre.objects.create(name="root")
        Genre.objects.create(name="a", parent=root)
        self._copy(Genre.objects.get(name="root"), "copy")

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 4
            2 1 1 1 2 3
            3 - 2 0 1 2""",
        )

    def test_save_after_delete(self):
        # Like plain Django, a deleted instance (pk None, _state.adding still
        # False) is inserted again when saved, as a new leaf.
        root = Genre.objects.create(name="root")
        a = Genre.objects.create(name="a", parent=root)
        Genre.objects.create(name="a1", parent=a)
        Genre.objects.create(name="b", parent=root)

        a = Genre.objects.get(name="a")
        a.delete()
        a.save()

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 6
            4 1 1 1 2 3
            5 1 1 1 4 5""",
        )
        self.assertEqual(a.pk, root.pk + 4)

    def test_copy_without_adding(self):
        # The older copy idiom only sets pk = None.
        root = Genre.objects.create(name="root")
        Genre.objects.create(name="a", parent=root)
        copy = Genre.objects.get(name="a")
        copy.pk = None
        copy.name = "copy"
        copy.save()

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5""",
        )

    def test_copy_ordered_insertion(self):
        root = OrderedInsertion.objects.create(name="root")
        OrderedInsertion.objects.create(name="b", parent=root)
        OrderedInsertion.objects.create(name="d", parent=root)

        copy = OrderedInsertion.objects.get(name="d")
        copy.pk = None
        copy._state.adding = True
        copy.name = "c"
        copy.save()

        self.assertEqual(
            [node.name for node in root.get_children()],
            ["b", "c", "d"],
        )

    def test_insert_node_then_save(self):
        root = Genre.objects.create(name="root")
        Genre.objects.create(name="a", parent=root)

        node = Genre(name="first")
        Genre.objects.insert_node(node, root, position="first-child")
        node.save()

        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 6
            3 1 1 1 2 3
            2 1 1 1 4 5""",
        )

        # The flag does not outlive the save, so a later copy is inserted.
        self._copy(node, "copy")
        self.assertTreeEqual(
            Genre.objects.all(),
            """
            1 - 1 0 1 8
            3 1 1 1 2 3
            2 1 1 1 4 5
            4 1 1 1 6 7""",
        )


class QuerySetTests(TreeTestCase):
    fixtures = ["categories.json"]

    def test_get_ancestors(self):
        self.assertEqual(
            [
                c.pk
                for c in Category.objects.get(name="Nintendo Wii").get_ancestors(
                    include_self=False
                )
            ],
            [
                c.pk
                for c in Category.objects.filter(name="Nintendo Wii").get_ancestors(
                    include_self=False
                )
            ],
        )
        self.assertEqual(
            [
                c.pk
                for c in Category.objects.get(name="Nintendo Wii").get_ancestors(
                    include_self=True
                )
            ],
            [
                c.pk
                for c in Category.objects.filter(name="Nintendo Wii").get_ancestors(
                    include_self=True
                )
            ],
        )

    def test_get_descendants(self):
        self.assertEqual(
            [
                c.pk
                for c in Category.objects.get(name="Nintendo Wii").get_descendants(
                    include_self=False
                )
            ],
            [
                c.pk
                for c in Category.objects.filter(name="Nintendo Wii").get_descendants(
                    include_self=False
                )
            ],
        )
        self.assertEqual(
            [
                c.pk
                for c in Category.objects.get(name="Nintendo Wii").get_descendants(
                    include_self=True
                )
            ],
            [
                c.pk
                for c in Category.objects.filter(name="Nintendo Wii").get_descendants(
                    include_self=True
                )
            ],
        )

    def test_as_manager(self):
        self.assertTrue(issubclass(TreeQuerySet.as_manager().__class__, TreeManager))


class TreeManagerTestCase(TreeTestCase):
    fixtures = ["categories.json", "items.json", "subitems.json"]

    def test_add_related_count_with_fk_to_natural_key(self):
        # Regression test for #284
        queryset = Category.objects.filter(name="Xbox 360").order_by("id")

        # Test using FK that doesn't point to a primary key
        for c in Category.objects.add_related_count(
            queryset, Item, "category_fk", "item_count", cumulative=False
        ):
            self.assertEqual(c.item_count, c.items_by_pk.count())

        # Also works when using the FK that *does* point to a primary key
        for c in Category.objects.add_related_count(
            queryset, Item, "category_pk", "item_count", cumulative=False
        ):
            self.assertEqual(c.item_count, c.items_by_pk.count())

    def test_add_related_count_without_objects_manager(self):
        root = Genre.objects.create(name="Root")
        child = Genre.objects.create(name="Child", parent=root)
        GameReview.reviews.create(genre=root)
        GameReview.reviews.create(genre=child)
        GameReview.reviews.create(genre=child)
        root.refresh_from_db()
        queryset = Genre.objects.filter(pk__in=[root.pk, child.pk])

        counts = {
            g.name: g.review_count
            for g in Genre.objects.add_related_count(
                queryset, GameReview, "genre", "review_count"
            )
        }
        self.assertEqual(counts, {"Root": 1, "Child": 2})

        counts = {
            g.name: g.review_count
            for g in Genre.objects.add_related_count(
                queryset, GameReview, "genre", "review_count", cumulative=True
            )
        }
        self.assertEqual(counts, {"Root": 3, "Child": 2})

    def test_add_related_count_multistep(self):
        queryset = Category.objects.filter(name="Xbox 360").order_by("id")
        topqueryset = Category.objects.filter(name="PC & Video Games").order_by("id")

        # Test using FK that doesn't point to a primary key
        for c in Category.objects.add_related_count(
            queryset, SubItem, "item__category_fk", "subitem_count", cumulative=False
        ):
            self.assertEqual(c.subitem_count, 1)
        for topc in Category.objects.add_related_count(
            topqueryset, SubItem, "item__category_fk", "subitem_count", cumulative=False
        ):
            self.assertEqual(topc.subitem_count, 1)

        # Also works when using the FK that *does* point to a primary key
        for c in Category.objects.add_related_count(
            queryset, SubItem, "item__category_pk", "subitem_count", cumulative=False
        ):
            self.assertEqual(c.subitem_count, 1)
        for topc in Category.objects.add_related_count(
            topqueryset, SubItem, "item__category_pk", "subitem_count", cumulative=False
        ):
            self.assertEqual(topc.subitem_count, 1)

        # Test using FK that doesn't point to a primary key, cumulative
        for c in Category.objects.add_related_count(
            queryset, SubItem, "item__category_fk", "subitem_count", cumulative=True
        ):
            self.assertEqual(c.subitem_count, 1)
        for topc in Category.objects.add_related_count(
            topqueryset, SubItem, "item__category_fk", "subitem_count", cumulative=True
        ):
            self.assertEqual(topc.subitem_count, 2)

        # Also works when using the FK that *does* point to a primary key, cumulative
        for c in Category.objects.add_related_count(
            queryset, SubItem, "item__category_pk", "subitem_count", cumulative=True
        ):
            self.assertEqual(c.subitem_count, 1)
        for topc in Category.objects.add_related_count(
            topqueryset, SubItem, "item__category_pk", "subitem_count", cumulative=True
        ):
            self.assertEqual(topc.subitem_count, 2)

    def test_add_related_count_with_extra_filters(self):
        """Test that filtering by extra_filters works"""
        queryset = Category.objects.all()

        # Test using FK that doesn't point to a primary key
        for c in Category.objects.add_related_count(
            queryset,
            Item,
            "category_fk",
            "item_count",
            cumulative=False,
            extra_filters={"name": "Halo: Reach"},
        ):
            if c.pk == 5:
                self.assertEqual(c.item_count, 1)
            else:
                self.assertEqual(c.item_count, 0)

        # Also works when using the FK that *does* point to a primary key
        for c in Category.objects.add_related_count(
            queryset,
            Item,
            "category_pk",
            "item_count",
            cumulative=False,
            extra_filters={"name": "Halo: Reach"},
        ):
            if c.pk == 5:
                self.assertEqual(c.item_count, 1)
            else:
                self.assertEqual(c.item_count, 0)

        # Test using FK that doesn't point to a primary key
        for c in Category.objects.add_related_count(
            queryset,
            Item,
            "category_fk",
            "item_count",
            cumulative=True,
            extra_filters={"name": "Halo: Reach"},
        ):
            if c.pk in (5, 1):
                self.assertEqual(c.item_count, 1)
            else:
                self.assertEqual(c.item_count, 0)

        # Also works when using the FK that *does* point to a primary key
        for c in Category.objects.add_related_count(
            queryset,
            Item,
            "category_pk",
            "item_count",
            cumulative=True,
            extra_filters={"name": "Halo: Reach"},
        ):
            if c.pk in (5, 1):
                self.assertEqual(c.item_count, 1)
            else:
                self.assertEqual(c.item_count, 0)


class TestOrderedInsertionBFS(TreeTestCase):
    def test_insert_ordered_DFS_backwards_root_nodes(self):
        rock = OrderedInsertion.objects.create(name="Rock")

        OrderedInsertion.objects.create(name="Led Zeppelin", parent=rock)

        OrderedInsertion.objects.create(name="Classical")

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            3 - 1 0 1 2
            1 - 2 0 1 4
            2 1 2 1 2 3
        """,
        )

    def test_insert_ordered_BFS_backwards_root_nodes(self):
        rock = OrderedInsertion.objects.create(name="Rock")

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 2
        """,
        )

        OrderedInsertion.objects.create(name="Classical")

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            2 - 1 0 1 2
            1 - 2 0 1 2
        """,
        )

        # This tends to fail if it uses `rock.tree_id`, which is 1, although
        # in the database Rock's tree_id has been updated to 2.

        OrderedInsertion.objects.create(name="Led Zeppelin", parent=rock)
        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            2 - 1 0 1 2
            1 - 2 0 1 4
            3 1 2 1 2 3
        """,
        )

    def test_insert_ordered_DFS_backwards_nonroot_nodes(self):
        music = OrderedInsertion.objects.create(name="music")
        rock = OrderedInsertion.objects.create(name="Rock", parent=music)

        OrderedInsertion.objects.create(name="Led Zeppelin", parent=rock)

        OrderedInsertion.objects.create(name="Classical", parent=music)

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 8
            4 1 1 1 2 3
            2 1 1 1 4 7
            3 2 1 2 5 6
        """,
        )

    def test_insert_ordered_BFS_backwards_nonroot_nodes(self):
        music = OrderedInsertion.objects.create(name="music")
        rock = OrderedInsertion.objects.create(name="Rock", parent=music)
        OrderedInsertion.objects.create(name="Classical", parent=music)

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 6
            3 1 1 1 2 3
            2 1 1 1 4 5
        """,
        )

        OrderedInsertion.objects.create(name="Led Zeppelin", parent=rock)

        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            """
            1 - 1 0 1 8
            3 1 1 1 2 3
            2 1 1 1 4 7
            4 2 1 2 5 6
        """,
        )


class CacheChildrenTestCase(TreeTestCase):
    """
    Tests that the queryset function `get_cached_trees` results in a minimum
    number of database queries.
    """

    fixtures = ["genres.json"]

    def test_genre_iter(self):
        """
        Test a query with two root nodes.
        """
        with self.assertNumQueries(1):
            root_nodes = Genre.objects.all().get_cached_trees()

        # `get_cached_trees` should only return the root nodes
        self.assertEqual(len(root_nodes), 2)

        # Getting the children of each node should not result in db hits.
        with self.assertNumQueries(0):
            for genre in root_nodes:
                self.assertIsInstance(genre, Genre)
                for child in genre.get_children():
                    self.assertIsInstance(child, Genre)
                    for child2 in child.get_children():
                        self.assertIsInstance(child2, Genre)

    @unittest.expectedFailure  # Not really, but the test didn't do anything before.
    def test_hide_nodes(self):
        """
        Test that caching a tree with missing nodes works
        """
        root = Category.objects.create(name="Root", visible=False)
        child = Category.objects.create(name="Child", parent=root)
        root2 = Category.objects.create(name="Root2")

        self.assertEqual(
            list(Category.objects.all().get_cached_trees()), [root, child, root2]
        )
        self.assertEqual(
            list(Category.objects.filter(visible=True).get_cached_trees()),
            [child, root2],
        )

    def test_nodes_from_different_trees(self):
        """
        Ensure that get_cached_trees returns correct tree even if multiple trees are given
        This was reported as issue #658.
        """

        # Create two separate trees
        self.root1 = Category.objects.create(name="Root 1")
        self.child1 = Category.objects.create(name="Child 1", parent=self.root1)

        self.root2 = Category.objects.create(name="Root 2")
        self.child2 = Category.objects.create(name="Child 2", parent=self.root2)

        # Create a queryset with nodes from both trees
        queryset = Category.objects.filter(
            id__in=[self.root1.id, self.child2.id]
        ).order_by("level")

        # Process the queryset with get_cached_trees
        top_nodes = queryset.get_cached_trees()

        # Assert that child2's parent is not root1
        self.assertNotEqual(self.child2.parent, self.root1)

        # Assert that the top nodes list contains both root1 and child2
        self.assertIn(self.root1, top_nodes)
        self.assertIn(self.child2, top_nodes)

    def test_value_error_on_wrong_order(self):
        self.root = Category.objects.create(name="Root 1")
        self.child1 = Category.objects.create(name="Child 1", parent=self.root)
        self.child2 = Category.objects.create(name="Child 2", parent=self.child1)

        # Create a queryset with nodes not in depth-first order
        queryset = Category.objects.order_by("-level")

        # Assert that calling get_cached_trees raises ValueError
        with self.assertRaisesRegex(
            ValueError,
            "Node <class 'mptt.querysets.TreeQuerySet'> not in depth-first order",
        ):
            queryset.get_cached_trees()


@unittest.skipUnless(
    mock_signal_receiver, "Signals tests require mock_django installed"
)
class Signals(TreeTestCase):
    fixtures = ["categories.json"]

    def setUp(self):
        self.signal = node_moved
        self.wii = Category.objects.get(pk=2)
        self.ps3 = Category.objects.get(pk=8)

    def test_signal_should_not_be_sent_when_parent_hasnt_changed(self):
        with mock_signal_receiver(self.signal, sender=Category) as receiver:
            self.wii.name = "Woo"
            self.wii.save()

            self.assertEqual(receiver.call_count, 0)

    def test_signal_should_not_be_sent_when_model_created(self):
        with mock_signal_receiver(self.signal, sender=Category) as receiver:
            Category.objects.create(name="Descriptive name")

            self.assertEqual(receiver.call_count, 0)

    def test_move_by_using_move_to_should_send_signal(self):
        with mock_signal_receiver(self.signal, sender=Category) as receiver:
            self.wii.move_to(self.ps3)

            receiver.assert_called_once_with(
                instance=self.wii,
                signal=self.signal,
                target=self.ps3,
                sender=Category,
                position="first-child",
            )

    def test_move_by_changing_parent_should_send_signal(self):
        """position is not set when sent from save(). I assume it
        would be the default(first-child) but didn't feel comfortable
        setting it.
        """
        with mock_signal_receiver(self.signal, sender=Category) as receiver:
            self.wii.parent = self.ps3
            self.wii.save()

            receiver.assert_called_once_with(
                instance=self.wii, signal=self.signal, target=self.ps3, sender=Category
            )


class DeferredAttributeTests(TreeTestCase):
    """
    Regression tests for #176 and #424
    """

    def setUp(self):
        OrderedInsertion.objects.create(name="a")

    def test_deferred_order_insertion_by(self):
        qs = OrderedInsertion.objects.defer("name")
        with self.assertNumQueries(1):
            nodes = list(qs)
        with self.assertNumQueries(0):
            self.assertTreeEqual(
                nodes,
                """
                1 - 1 0 1 2
            """,
            )

    def test_deferred_cached_field_undeferred(self):
        obj = OrderedInsertion.objects.defer("name").get()
        self.assertEqual(obj._mptt_cached_fields["name"], DeferredAttribute)

        with self.assertNumQueries(1):
            obj.name
        with self.assertNumQueries(1):
            # Loading the deferred name made it the baseline (#877), so the
            # node isn't moved: only the UPDATE.
            obj.save()

        self.assertEqual(obj._mptt_cached_fields["name"], "a")

    def test_deferred_parent_assigned(self):
        # The change was lost if the parent hadn't been loaded before.
        for model in (Genre, OrderedInsertion):
            a = model.objects.create(name="a-root")
            b = model.objects.create(name="b-root")
            pk = model.objects.create(name="x", parent=a).pk
            for parent in (b, None, a):
                with self.subTest(model=model.__name__, parent=parent):
                    node = model.objects.only("name").get(pk=pk)
                    node.parent = parent
                    with capture_signal(node_moved, model) as calls:
                        node.save()
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(model.objects.get(pk=pk).parent, parent)
                    self.assertEqual(model.objects.check_tree(), [])

    def test_deferred_parent_assigned_unchanged(self):
        root = Genre.objects.create(name="root")
        for name in "ab":
            Genre.objects.create(name=name, parent=root)
        node = Genre.objects.only("name").get(name="a")
        node.parent = root
        with capture_signal(node_moved, Genre) as calls:
            node.save()
        self.assertEqual(calls, [])
        self.assertEqual([n.name for n in Genre.objects.all()], ["root", "a", "b"])

    @unittest.skipUnless(hasattr(models, "FETCH_PEERS"), "Django 6.1")
    def test_deferred_fields_loaded_for_all_peers(self):
        # Django doesn't call refresh_from_db() then, the fields must not be
        # taken for changed ones.
        for model in (Genre, OrderedInsertion):
            root = model.objects.create(name="root")
            for name in "yx":  # Not in order_insertion_by order.
                model.objects.create(name=name, parent=root)
            model.objects.get(name="y").move_to(model.objects.get(name="x"), "left")
            queryset = model.objects.fetch_mode(models.FETCH_PEERS).only("id")
            nodes = list(queryset.filter(parent=root))
            with self.subTest(model=model.__name__):
                self.assertEqual([node.name for node in nodes], ["y", "x"])
                with capture_signal(node_moved, model) as calls:
                    nodes[0].save()
                self.assertEqual(calls, [])
                self.assertEqual(
                    [n.name for n in model.objects.filter(parent=root)], ["y", "x"]
                )

    def test_deferred_fields_not_saved(self):
        # As in plain Django. They were loaded and written back.
        node = Category.objects.create(name="a", category_uuid="old")
        other = Category.objects.create(name="b")
        for parent in (None, other):  # Without and with a move.
            with self.subTest(parent=parent):
                node = Category.objects.only("name", "parent").get(pk=node.pk)
                node.parent = parent
                with capture_signal(post_save, Category) as calls:
                    node.save()
                self.assertNotIn("category_uuid", calls[0]["update_fields"])
                self.assertIn("category_uuid", node.get_deferred_fields())
        self.assertEqual(Category.objects.get(pk=node.pk).category_uuid, "old")

    def test_deferred_field_saved_without_moving(self):
        root = OrderedInsertion.objects.create(name="root")
        a = OrderedInsertion.objects.create(name="a", parent=root)
        b = OrderedInsertion.objects.create(name="b", parent=root)
        # Children out of order_insertion_by order: b, a
        b.move_to(a, "left")

        moved = []

        def receiver(instance, **kwargs):
            moved.append(instance.pk)

        a = OrderedInsertion.objects.defer("name").get(pk=a.pk)
        node_moved.connect(receiver, sender=OrderedInsertion)
        try:
            a.save()
        finally:
            node_moved.disconnect(receiver, sender=OrderedInsertion)
        self.assertEqual(moved, [])
        self.assertEqual(
            [n.name for n in OrderedInsertion.objects.get(pk=root.pk).get_children()],
            ["b", "a"],
        )

    def test_deferred_cached_field_change(self):
        obj = OrderedInsertion.objects.defer("name").get()
        self.assertEqual(obj._mptt_cached_fields["name"], DeferredAttribute)

        with self.assertNumQueries(0):
            obj.name = "b"

        with self.assertNumQueries(7):
            # 1 query for the original name, it is compared with the new one,
            # 2 queries for the transaction around the tree writes (#871),
            # 1 query to refresh MPTT tree fields (stale-instance safety, #687)
            # 1 query to find ordered insertion target
            # 1 query to find rightmost sibling (fallback, no target found)
            # 1 update query
            obj.save()

        self.assertEqual(obj._mptt_cached_fields["name"], "b")


class DraggableMPTTAdminTestCase(TreeTestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("admin", "test@example.com", "p")
        self.client.login(username=self.user.username, password="p")

    def move(self, cut_item, pasted_on, position):
        return self.client.post(
            "/admin/myapp/person/",
            {
                "cmd": "move_node",
                "cut_item": cut_item.pk,
                "pasted_on": pasted_on.pk,
                "position": position,
            },
        )

    def test_move_node_needs_change_permission_on_new_parent(self):
        p1 = Person.objects.create(name="Franz")
        p2 = Person.objects.create(name="Fritz")
        p3 = Person.objects.create(name="Hans", parent=p2)
        model_admin = site._registry[Person]

        def has_change_permission(request, obj=None):
            return obj != p2

        with unittest.mock.patch.object(
            model_admin, "has_change_permission", has_change_permission
        ):
            for pasted_on, position in [(p2, "last-child"), (p3, "left")]:
                with self.subTest(position=position):
                    self.assertContains(
                        self.move(p1, pasted_on, position), "FAIL, no permission."
                    )
            # Moving to the root level doesn't need a permission on a parent
            self.assertContains(self.move(p3, p1, "right"), "OK, moved.")

        p1.refresh_from_db()
        p3.refresh_from_db()
        self.assertIsNone(p1.parent)
        self.assertIsNone(p3.parent)

    def test_move_node_needs_new_parent_in_queryset(self):
        p1 = Person.objects.create(name="Franz")
        p2 = Person.objects.create(name="Fritz")
        p3 = Person.objects.create(name="Hans", parent=p2)
        model_admin = site._registry[Person]
        get_queryset = model_admin.get_queryset

        with unittest.mock.patch.object(
            model_admin,
            "get_queryset",
            lambda request: get_queryset(request).exclude(pk=p2.pk),
        ):
            # p3 is visible, but moving next to it would put p1 below p2
            self.assertContains(self.move(p1, p3, "left"), "FAIL, no permission.")

        p1.refresh_from_db()
        self.assertIsNone(p1.parent)
        self.assertContains(self.move(p1, p3, "left"), "OK, moved.")

    def test_move_node_malformed_pk(self):
        node = UUIDNode.objects.create(name="node")
        for cut_item, pasted_on in [("abc", node.pk), (node.pk, "abc")]:
            with self.subTest(cut_item=cut_item, pasted_on=pasted_on):
                response = self.client.post(
                    "/admin/myapp/uuidnode/",
                    {
                        "cmd": "move_node",
                        "cut_item": cut_item,
                        "pasted_on": pasted_on,
                        "position": "last-child",
                    },
                )
                self.assertContains(response, "FAIL, invalid objects.")

    def test_move_node_hook(self):
        p1 = Person.objects.create(name="Franz")
        p2 = Person.objects.create(name="Fritz")
        model_admin = site._registry[Person]

        def move_node(request, cut_item, pasted_on, position):
            raise InvalidMove("Fritz doesn't take children.")

        with unittest.mock.patch.object(model_admin, "move_node", move_node):
            self.assertContains(self.move(p1, p2, "last-child"), "FAIL, invalid move.")

        p1.refresh_from_db()
        self.assertIsNone(p1.parent)
        response = self.client.get("/admin/myapp/person/")
        self.assertContains(response, "Fritz doesn&#x27;t take children.")

    def test_changelist(self):
        p1 = Person.objects.create(name="Franz")
        p2 = Person.objects.create(name="Fritz")
        p3 = Person.objects.create(name="Hans")

        self.assertNotEqual(p1._mpttfield("tree_id"), p2._mpttfield("tree_id"))

        response = self.client.get("/admin/myapp/person/")
        self.assertContains(response, 'class="drag-handle"', 3)
        self.assertContains(response, 'style="text-indent:0px"', 3)
        self.assertContains(
            response,
            'src="/static/mptt/draggable-admin.js" data-context="{&quot;',
        )
        self.assertContains(response, '}" id="draggable-admin-context"></script>')

        response = self.client.post(
            "/admin/myapp/person/",
            {
                "cmd": "move_node",
                "cut_item": p1.pk,
                "pasted_on": p2.pk,
                "position": "last-child",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)

        p1.refresh_from_db()
        p2.refresh_from_db()

        self.assertEqual(p1.parent, p2)

        self.assertTreeEqual(
            Person.objects.all(),
            """
            2 - 2 0 1 4
            1 2 2 1 2 3
            3 - 3 0 1 2
            """,
        )

        response = self.client.get("/admin/myapp/person/")
        self.assertContains(response, 'style="text-indent:0px"', 2)
        self.assertContains(response, 'style="text-indent:20px"', 1)

        response = self.client.post(
            "/admin/myapp/person/",
            {
                "cmd": "move_node",
                "cut_item": p3.pk,
                "pasted_on": p1.pk,
                "position": "left",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)

        self.assertTreeEqual(
            Person.objects.all(),
            """
            2 - 2 0 1 6
            3 2 2 1 2 3
            1 2 2 1 4 5
            """,
        )

        response = self.client.post(
            "/admin/myapp/person/",
            {
                "action": "delete_selected",
                "_selected_action": [p1.pk],
            },
        )
        if django.VERSION < (5, 2):
            self.assertContains(response, "Are you sure?")
        else:
            self.assertContains(response, "Delete multiple objects")
        response = self.client.post(
            "/admin/myapp/person/",
            {
                "action": "delete_selected",
                "_selected_action": [p1.pk],
                "post": "yes",
            },
        )

        self.assertRedirects(response, "/admin/myapp/person/")

        self.assertTreeEqual(
            Person.objects.all(),
            """
            2 - 2 0 1 4
            3 2 2 1 2 3
            """,
        )


class BookAdmin(ModelAdmin):
    list_filter = (
        ("fk", TreeRelatedFieldListFilter),
        ("m2m", TreeRelatedFieldListFilter),
    )
    ordering = ("id",)


class CategoryAdmin(ModelAdmin):
    list_filter = (
        ("books_fk", TreeRelatedFieldListFilter),
        ("books_m2m", TreeRelatedFieldListFilter),
    )
    ordering = ("id",)


class ListFiltersTests(TreeTestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("admin", "test@example.com", "p")
        self.request_factory = RequestFactory()

        self.parent_category = Category.objects.create(name="Parent category")
        self.child_category1 = Category.objects.create(
            name="Child category1", parent=self.parent_category
        )
        self.child_category2 = Category.objects.create(
            name="Child category2", parent=self.parent_category
        )
        self.simple_category = Category.objects.create(name="Simple category")

        self.book1 = Book.objects.create(name="book1", fk=self.child_category1)
        self.book2 = Book.objects.create(
            name="book2", fk=self.parent_category, parent=self.book1
        )
        self.book3 = Book.objects.create(
            name="book3", fk=self.simple_category, parent=self.book1
        )
        self.book4 = Book.objects.create(name="book4")

        self.book1.m2m.add(self.child_category1)
        self.book2.m2m.add(self.parent_category)
        self.book3.m2m.add(self.simple_category)

    def get_request(self, path, params=None):
        req = self.request_factory.get(path, params)
        req.user = self.user
        return req

    def get_changelist(self, request, model, modeladmin):
        args = [
            request,
            model,
            modeladmin.list_display,
            modeladmin.list_display_links,
            modeladmin.list_filter,
            modeladmin.date_hierarchy,
            modeladmin.search_fields,
            modeladmin.list_select_related,
            modeladmin.list_per_page,
            modeladmin.list_max_show_all,
            modeladmin.list_editable,
            modeladmin,
            modeladmin.sortable_by,
        ]
        if hasattr(modeladmin, "search_help_text"):
            # New in Django 4.0
            args.append(modeladmin.search_help_text)
        return ChangeList(*args)

    def test_treerelatedfieldlistfilter_foreignkey(self):
        modeladmin = BookAdmin(Book, site)

        request = self.get_request("/")
        changelist = self.get_changelist(request, Book, modeladmin)

        # Make sure that all categories are present in the referencing model's list filter
        filterspec = changelist.get_filters(request)[0][0]
        expected = [
            (
                self.parent_category.pk,
                self.parent_category.name,
                ' style="padding-left:0px"',
            ),
            (
                self.child_category1.pk,
                self.child_category1.name,
                ' style="padding-left:10px"',
            ),
            (
                self.child_category2.pk,
                self.child_category2.name,
                ' style="padding-left:10px"',
            ),
            (
                self.simple_category.pk,
                self.simple_category.name,
                ' style="padding-left:0px"',
            ),
        ]
        self.assertEqual(sorted(filterspec.lookup_choices), sorted(expected))

        request = self.get_request("/", {"fk__isnull": "True"})
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual(list(queryset), [self.book4])

        # Make sure the last choice is None and is selected
        filterspec = changelist.get_filters(request)[0][0]
        choices = list(filterspec.choices(changelist))
        self.assertEqual(choices[-1]["selected"], True)
        self.assertEqual(choices[-1]["query_string"], "?fk__isnull=True")

        # Make sure child's categories books included
        request = self.get_request(
            "/", {"fk__id__inhierarchy": self.parent_category.pk}
        )
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual((list(queryset)), [self.book1, self.book2])

        # Make sure filter for child category works as expected
        request = self.get_request(
            "/", {"fk__id__inhierarchy": self.child_category1.pk}
        )
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual((list(queryset)), [self.book1])

        # Make sure filter for empty category works as expected
        request = self.get_request(
            "/", {"fk__id__inhierarchy": self.child_category2.pk}
        )
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual(queryset.count(), 0)

        # Make sure filter for simple category with no hierarchy works as expected
        request = self.get_request(
            "/", {"fk__id__inhierarchy": self.simple_category.pk}
        )
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual((list(queryset)), [self.book3])

    def test_treerelatedfieldlistfilter_manytomany(self):
        modeladmin = BookAdmin(Book, site)

        request = self.get_request("/")
        changelist = self.get_changelist(request, Book, modeladmin)

        # Make sure that all categories are present in the referencing model's list filter
        filterspec = changelist.get_filters(request)[0][1]
        expected = [
            (
                self.parent_category.pk,
                self.parent_category.name,
                ' style="padding-left:0px"',
            ),
            (
                self.child_category1.pk,
                self.child_category1.name,
                ' style="padding-left:10px"',
            ),
            (
                self.child_category2.pk,
                self.child_category2.name,
                ' style="padding-left:10px"',
            ),
            (
                self.simple_category.pk,
                self.simple_category.name,
                ' style="padding-left:0px"',
            ),
        ]
        self.assertEqual(sorted(filterspec.lookup_choices), sorted(expected))

        request = self.get_request("/", {"m2m__isnull": "True"})
        changelist = self.get_changelist(request, Book, modeladmin)

        # Make sure the correct queryset is returned
        queryset = changelist.get_queryset(request)
        self.assertEqual(list(queryset), [self.book4])

        # Make sure the last choice is None and is selected
        filterspec = changelist.get_filters(request)[0][1]
        choices = list(filterspec.choices(changelist))
        self.assertEqual(choices[-1]["selected"], True)
        self.assertEqual(choices[-1]["query_string"], "?m2m__isnull=True")

        # Make sure child's categories books included
        request = self.get_request(
            "/", {"m2m__id__inhierarchy": self.parent_category.pk}
        )
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual((list(queryset)), [self.book1, self.book2])

        # Make sure filter for child category works as expected
        request = self.get_request(
            "/", {"m2m__id__inhierarchy": self.child_category1.pk}
        )
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual((list(queryset)), [self.book1])

        # Make sure filter for empty category works as expected
        request = self.get_request(
            "/", {"fk__id__inhierarchy": self.child_category2.pk}
        )
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual(queryset.count(), 0)

        # Make sure filter for simple category with no hierarchy works as expected
        request = self.get_request(
            "/", {"m2m__id__inhierarchy": self.simple_category.pk}
        )
        changelist = self.get_changelist(request, Book, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual((list(queryset)), [self.book3])

    def test_treerelatedfieldlistfilter_reverse_relationships(self):
        modeladmin = CategoryAdmin(Category, site)

        # FK relationship -----
        request = self.get_request("/", {"books_fk__isnull": "True"})
        changelist = self.get_changelist(request, Category, modeladmin)

        # Make sure the correct queryset is returned
        queryset = changelist.get_queryset(request)
        self.assertEqual(list(queryset), [self.child_category2])

        # Make sure the last choice is None and is selected
        filterspec = changelist.get_filters(request)[0][0]
        choices = list(filterspec.choices(changelist))
        self.assertEqual(choices[-1]["selected"], True)
        self.assertEqual(choices[-1]["query_string"], "?books_fk__isnull=True")

        # Make sure child's books categories included
        request = self.get_request("/", {"books_fk__id__inhierarchy": self.book1.pk})
        changelist = self.get_changelist(request, Category, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual(
            (list(queryset)),
            [self.parent_category, self.child_category1, self.simple_category],
        )

        # Make sure filter for child book works as expected
        request = self.get_request("/", {"books_fk__id__inhierarchy": self.book2.pk})
        changelist = self.get_changelist(request, Category, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual((list(queryset)), [self.parent_category])

        # Make sure filter for book with no category works as expected
        request = self.get_request("/", {"books_fk__id__inhierarchy": self.book4.pk})
        changelist = self.get_changelist(request, Category, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual(queryset.count(), 0)

        # M2M relationship -----
        request = self.get_request("/", {"books_m2m__isnull": "True"})
        changelist = self.get_changelist(request, Category, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual(list(queryset), [self.child_category2])

        # Make sure the last choice is None and is selected
        filterspec = changelist.get_filters(request)[0][1]
        choices = list(filterspec.choices(changelist))
        self.assertEqual(choices[-1]["selected"], True)
        self.assertEqual(choices[-1]["query_string"], "?books_m2m__isnull=True")

        # Make sure child's books categories included
        request = self.get_request("/", {"books_m2m__id__inhierarchy": self.book1.pk})
        changelist = self.get_changelist(request, Category, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual(
            (list(queryset)),
            [self.parent_category, self.child_category1, self.simple_category],
        )

        # Make sure filter for child book works as expected
        request = self.get_request("/", {"books_m2m__id__inhierarchy": self.book2.pk})
        changelist = self.get_changelist(request, Category, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual((list(queryset)), [self.parent_category])

        # Make sure filter for book with no category works as expected
        request = self.get_request("/", {"books_m2m__id__inhierarchy": self.book4.pk})
        changelist = self.get_changelist(request, Category, modeladmin)
        queryset = changelist.get_queryset(request)
        self.assertEqual(queryset.count(), 0)

    def filtered(self, model, modeladmin, params):
        request = self.get_request("/", params)
        changelist = self.get_changelist(request, model, modeladmin)
        return list(changelist.get_queryset(request))

    def test_inhierarchy_multi_digit_pk(self):
        for i in range(12):
            Category.objects.create(name=f"c{i}")
        parent = Category.objects.create(name="parent")
        child = Category.objects.create(name="child", parent=parent)
        self.assertGreaterEqual(child.pk, 10)
        book = Book.objects.create(name="in", fk=child)
        # Books in categories whose pk is one of the digits of child.pk
        for digit in {int(d) for d in str(child.pk)} - {0}:
            if Category.objects.filter(pk=digit).exists():
                Book.objects.create(name=f"out{digit}", fk_id=digit)

        self.assertEqual(
            self.filtered(
                Book, BookAdmin(Book, site), {"fk__id__inhierarchy": parent.pk}
            ),
            [book],
        )

    def test_inhierarchy_unknown_value(self):
        modeladmin = BookAdmin(Book, site)
        for value in ("999999", "abc"):
            with (
                self.subTest(value=value),
                self.assertRaises(IncorrectLookupParameters),
            ):
                self.filtered(Book, modeladmin, {"fk__id__inhierarchy": value})

    def test_inhierarchy_to_field(self):
        class ItemAdmin(ModelAdmin):
            list_filter = (("category_fk", TreeRelatedFieldListFilter),)
            ordering = ("id",)

        for category in (
            self.parent_category,
            self.child_category1,
            self.child_category2,
            self.simple_category,
        ):
            category.category_uuid = f"uuid-{category.pk}"
            category.save()
        in_child = Item.objects.create(name="in", category_fk=self.child_category1)
        in_parent = Item.objects.create(name="in", category_fk=self.parent_category)
        Item.objects.create(name="out", category_fk=self.simple_category)

        self.assertEqual(
            self.filtered(
                Item,
                ItemAdmin(Item, site),
                {
                    "category_fk__category_uuid__inhierarchy": "uuid-%s"
                    % self.parent_category.pk
                },
            ),
            [in_child, in_parent],
        )


class UUIDPrimaryKey(TreeTestCase):
    def test_save_uuid_model(self):
        n1 = UUIDNode.objects.create(name="node")
        n2 = UUIDNode.objects.create(name="sub_node", parent=n1)
        self.assertEqual(n1.name, "node")
        self.assertEqual(n1.tree_id, n2.tree_id)
        self.assertEqual(n2.parent, n1)

    def test_move_uuid_node(self):
        n1 = UUIDNode.objects.create(name="n1")
        n2 = UUIDNode.objects.create(name="n2", parent=n1)
        n3 = UUIDNode.objects.create(name="n3", parent=n1)
        self.assertEqual(list(n1.get_children()), [n2, n3])

        n3.move_to(n2, "left")

        self.assertEqual(list(n1.get_children()), [n3, n2])

    def test_move_root_node(self):
        root1 = UUIDNode.objects.create(name="n1")
        child = UUIDNode.objects.create(name="n2", parent=root1)
        root2 = UUIDNode.objects.create(name="n3")
        self.assertEqual(list(root1.get_children()), [child])

        root2.move_to(child, "left")

        self.assertEqual(list(root1.get_children()), [root2, child])

    def test_move_child_node(self):
        root1 = UUIDNode.objects.create(name="n1")
        child1 = UUIDNode.objects.create(name="n2", parent=root1)
        root2 = UUIDNode.objects.create(name="n3")
        child2 = UUIDNode.objects.create(name="n4", parent=root2)
        self.assertEqual(list(root1.get_children()), [child1])

        child2.move_to(child1, "left")

        self.assertEqual(list(root1.get_children()), [child2, child1])


class DirectParentAssignment(TreeTestCase):
    def test_assignment(self):
        """Regression test for #428"""
        n1 = Node.objects.create()
        n2 = Node.objects.create()
        n1.parent_id = n2.id
        n1.save()


class MovingNodeWithUniqueConstraint(TreeTestCase):
    def test_unique_together_move_to_same_parent_change_code(self):
        """Regression test for #466 1"""

        UniqueTogetherModel.objects.all().delete()

        a = UniqueTogetherModel.objects.create(code="a", parent=None)
        b = UniqueTogetherModel.objects.create(code="b", parent=None)
        UniqueTogetherModel.objects.create(code="1", parent=a)
        b1 = UniqueTogetherModel.objects.create(code="1", parent=b)
        b1.parent, b1.code = a, "2"  # b1 -> a2
        b1.save()

        self.assertTreeEqual(
            UniqueTogetherModel.objects.all(),
            """
            1 - 1 0 1 6
            3 1 1 1 2 3
            4 1 1 1 4 5
            2 - 2 0 1 2
        """,
        )

    def test_unique_together_move_to_same_code_change_parent(self):
        """Regression test for #466 1"""

        UniqueTogetherModel.objects.all().delete()

        a = UniqueTogetherModel.objects.create(code="a", parent=None)
        b = UniqueTogetherModel.objects.create(code="b", parent=None)
        UniqueTogetherModel.objects.create(code="1", parent=a)
        a2 = UniqueTogetherModel.objects.create(code="2", parent=a)
        a2.parent, a2.code = b, "1"  # a2 -> b1
        a2.save()

        self.assertTreeEqual(
            UniqueTogetherModel.objects.all(),
            """
            1 - 1 0 1 4
            3 1 1 1 2 3
            2 - 2 0 1 4
            4 2 2 1 2 3
        """,
        )


class NullableOrderedInsertion(TreeTestCase):
    def test_nullable_ordered_insertion(self):
        genreA = NullableOrderedInsertionModel.objects.create(name="A", parent=None)
        NullableOrderedInsertionModel.objects.create(name="A1", parent=genreA)
        NullableOrderedInsertionModel.objects.create(name=None, parent=genreA)

        self.assertTreeEqual(
            NullableOrderedInsertionModel.objects.all(),
            """
            1 - 1 0 1 6
            3 1 1 1 2 3
            2 1 1 1 4 5
        """,
        )

    def test_nullable_ordered_insertion_desc(self):
        genreA = NullableDescOrderedInsertionModel.objects.create(name="A", parent=None)
        NullableDescOrderedInsertionModel.objects.create(name="A1", parent=genreA)
        NullableDescOrderedInsertionModel.objects.create(name=None, parent=genreA)

        self.assertTreeEqual(
            NullableDescOrderedInsertionModel.objects.all(),
            """
            1 - 1 0 1 6
            2 1 1 1 2 3
            3 1 1 1 4 5
        """,
        )

    def test_nullable_ordered_insertion_desc_after_null(self):
        # NULL is the smallest value, so it comes last in descending order,
        # also when it was there first.
        root = NullableDescOrderedInsertionModel.objects.create(name="A")
        null1, a1, null2, b = (
            NullableDescOrderedInsertionModel.objects.create(name=name, parent=root)
            for name in (None, "A1", None, "B")
        )
        # The NULLs in insertion order, like other equal values.
        self.assertEqual(list(root.get_children()), [b, a1, null1, null2])

    def test_rebuild_keeps_null_order(self):
        # NULL is the smallest value, also for rebuild(), whatever the
        # database's default (PostgreSQL sorts NULLs as the largest value).
        for model, expected in (
            (NullableOrderedInsertionModel, [None, "A1", "B"]),
            (NullableDescOrderedInsertionModel, ["B", "A1", None]),
        ):
            with self.subTest(model=model.__name__):
                root = model.objects.create(name="A")
                for name in ("A1", None, "B"):
                    model.objects.create(name=name, parent=root)
                self.assertEqual([n.name for n in root.get_children()], expected)
                model.objects.rebuild()
                self.assertEqual([n.name for n in root.get_children()], expected)

    def test_null_in_multi_field_ordering(self):
        root = NullableMultiOrderModel.objects.create(name="root", size=0)
        for size in (5, 1, 3):
            NullableMultiOrderModel.objects.create(name=None, size=size, parent=root)
        self.assertEqual([n.size for n in root.get_children()], [1, 3, 5])

        for size in (5, 1, 3):
            NullableMultiOrderModel.objects.create(name=None, size=size)
        self.assertEqual(
            [
                n.size
                for n in NullableMultiOrderModel.objects.root_nodes().filter(
                    name__isnull=True
                )
            ],
            [1, 3, 5],
        )


class ModelMetaIndexes(TreeTestCase):
    def test_no_index_set(self):
        class SomeModel(MPTTModel):
            class Meta:
                app_label = "myapp"

        tree_id_attr = SomeModel._mptt_meta.tree_id_attr
        self.assertTrue(SomeModel._meta.get_field(tree_id_attr).db_index)

        for key in ("right_attr", "left_attr", "level_attr"):
            field_name = getattr(SomeModel._mptt_meta, key)
            self.assertFalse(SomeModel._meta.get_field(field_name).db_index)

    @staticmethod
    def index_fields(model):
        return (tuple(index.fields) for index in model._meta.indexes)

    def test_indexes(self):
        already_idx = [
            [
                Index(fields=["tree_id", "lft"], name="original_idx"),
                Index(fields=["tree_id", "lft"], name="duplicate_idx"),
            ],
        ]
        no_idx = [(), []]
        some_idx = [[Index(fields=["tree_id"], name="test_some_idx")]]

        for idx, case in enumerate(already_idx + no_idx + some_idx):

            class Meta:
                indexes = case
                app_label = "myapp"

            # Use type() here and in test_index_together_different_attr over
            # an explicit class X(MPTTModel):, as this throws a warning that
            # re-registering models with the same name (which is what an explicit
            # class does) could cause errors. Kind of... weird, but surprisingly
            # effective.

            SomeModel = type(
                str(f"model_{idx}"),
                (MPTTModel,),
                {
                    "Meta": Meta,
                    "__module__": __name__,
                },
            )

            self.assertIn(("tree_id", "lft"), self.index_fields(SomeModel))

    def test_index_together_different_attr(self):
        already_idx = [
            [
                Index(fields=["abc", "def"], name="original_idx"),
                Index(fields=("abc", "def"), name="duplicate_idx"),
            ]
        ]
        no_idx = [(), []]
        some_idx = [[Index(fields=["abc"], name="some_idx")]]

        for idx, case in enumerate(already_idx + no_idx + some_idx):

            class MPTTMeta:
                tree_id_attr = "abc"
                left_attr = "def"

            class Meta:
                indexes = case
                app_label = "myapp"

            SomeModel = type(
                str(f"model__different_attr_{idx}"),
                (MPTTModel,),
                {"MPTTMeta": MPTTMeta, "Meta": Meta, "__module__": str(__name__)},
            )

            self.assertIn(("abc", "def"), self.index_fields(SomeModel))


class BulkLoadTests(TreeTestCase):
    fixtures = ["categories.json"]

    def setUp(self):
        self.games = {
            "id": 11,
            "name": "Role-playing",
            "children": [
                {
                    "id": 12,
                    "parent_id": 11,
                    "name": "Single-player",
                },
                {
                    "id": 13,
                    "parent_id": 11,
                    "name": "Multi-player",
                },
            ],
        }

    def test_bulk_root(self):
        data = {
            "id": 11,
            "name": "Enterprise Software",
            "children": [
                {
                    "id": 12,
                    "parent_id": 11,
                    "name": "Databases",
                },
                {
                    "id": 13,
                    "parent_id": 11,
                    "name": "Timekeeping",
                },
            ],
        }
        records = Category.objects.build_tree_nodes(data)
        self.assertEqual(len(records), 3)
        self.assertEqual((records[0].lft, records[0].rght), (1, 6))
        self.assertEqual((records[1].lft, records[1].rght), (2, 3))
        self.assertEqual((records[2].lft, records[2].rght), (4, 5))

    def test_bulk_last_child(self):
        games = Category.objects.get(id=3)
        records = Category.objects.build_tree_nodes(self.games, target=games)
        Category.objects.bulk_create(records)
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0].parent_id, games.pk)
        for record in records:
            self.assertEqual(record.tree_id, games.tree_id)
        self.assertEqual((records[0].lft, records[0].rght), (4, 9))
        self.assertEqual((records[1].lft, records[1].rght), (5, 6))
        self.assertEqual((records[2].lft, records[2].rght), (7, 8))
        games.refresh_from_db()
        self.assertEqual((games.lft, games.rght), (3, 10))

    def test_bulk_left(self):
        games = Category.objects.get(id=3)
        records = Category.objects.build_tree_nodes(
            self.games, target=games, position="left"
        )
        Category.objects.bulk_create(records)
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0].parent_id, games.parent_id)
        for record in records:
            self.assertEqual(record.tree_id, games.tree_id)
        self.assertEqual((records[0].lft, records[0].rght), (3, 8))
        self.assertEqual((records[1].lft, records[1].rght), (4, 5))
        self.assertEqual((records[2].lft, records[2].rght), (6, 7))
        games.refresh_from_db()
        self.assertEqual((games.lft, games.rght), (9, 10))

    def test_bulk_next_to_root(self):
        for position, expected in (
            ("left", ["Enterprise", "PC & Video Games", "Books"]),
            ("right", ["PC & Video Games", "Enterprise", "Books"]),
        ):
            with self.subTest(position=position):
                Category.objects.all().delete()
                pc = Category.objects.create(name="PC & Video Games")
                Category.objects.create(name="Games", parent=pc)
                Category.objects.create(name="Books")
                records = Category.objects.build_tree_nodes(
                    {"name": "Enterprise"}, target=pc, position=position
                )
                Category.objects.bulk_create(records)
                self.assertEqual(
                    [c.name for c in Category.objects.root_nodes()], expected
                )
                self.assertEqual(
                    [
                        (c.tree_id, c.lft, c.rght, c.level)
                        for c in Category.objects.root_nodes()
                    ],
                    [
                        (i, 1, 4 if name == "PC & Video Games" else 2, 0)
                        for i, name in enumerate(expected, start=1)
                    ],
                )


class ModelMetaTests(TreeTestCase):
    def test_get_user_field_names_with_not_concrete_fields(self):
        """Make sure _get_user_field_names only returns concrete fields"""
        instance = NotConcreteFieldModel()
        field_names = instance._get_user_field_names()
        self.assertEqual(field_names, ["parent"])


class BakeryTest(TreeTestCase):
    @override_settings(MPTT_ALLOW_TESTING_GENERATORS=True)
    def test_create_by_bakery(self):
        book = baker.make("Book")
        self.assertQuerySetEqual(book.get_ancestors(), [])
        self.assertQuerySetEqual(book.get_descendants(), [])

    def test_create_by_bakery_exception(self):
        with self.assertRaisesRegex(
            Exception, "^The model_bakery populates django-mptt.*"
        ):
            book = baker.make("Book")
            self.assertQuerySetEqual(book.get_ancestors(), [])
            self.assertQuerySetEqual(book.get_descendants(), [])


class FormTests(TreeTestCase):
    def test_get_level_indicator(self):
        queryset = Category.objects.all()
        field = TreeNodeMultipleChoiceField(queryset=queryset)
        self.assertEqual(field._get_level_indicator(Category(level=0)), "")
        self.assertEqual(field._get_level_indicator(Category(level=1)), "---")
        self.assertEqual(field._get_level_indicator(Category(level=2)), "------")
        self.assertEqual(field._get_level_indicator(Category(level=3)), "---------")

        # Even high level should not eat up whole memory
        self.assertEqual(
            field._get_level_indicator(Category(level=10000000000000)), "---" * 100
        )

    def test_label_from_instance(self):
        queryset = Category.objects.all()
        field = TreeNodeMultipleChoiceField(queryset=queryset)
        self.assertEqual(
            field.label_from_instance(Category(level=0, name="test")), " test"
        )
        self.assertEqual(
            field.label_from_instance(Category(level=1, name="test")), "--- test"
        )
        self.assertEqual(
            field.label_from_instance(Category(level=2, name="test")), "------ test"
        )
        self.assertEqual(
            field.label_from_instance(Category(level=3, name="test")), "--------- test"
        )

        # Even high level should not eat up whole memory
        self.assertEqual(
            field.label_from_instance(Category(level=10000000000000, name="test")),
            "---" * 100 + " test",
        )

    def test_move_node_form_tree_order(self):
        z = Category.objects.create(name="z")
        Category.objects.create(name="a", parent=z)
        node = Category.objects.create(name="m")
        form = MoveNodeForm(
            node,
            valid_targets=Category.objects.exclude(pk=node.pk).order_by("name"),
        )
        self.assertEqual(
            [label for value, label in form.fields["target"].choices][1:],
            [" z", "--- a"],
        )

    def test_move_node_form_invalid_move(self):
        a = Category.objects.create(name="a")
        b = Category.objects.create(name="b", parent=a)
        form = MoveNodeForm(
            a,
            {"target": str(b.pk), "position": "first-child"},
            valid_targets=Category.objects.all(),
        )
        self.assertTrue(form.is_valid(), form.errors)
        with self.assertRaises(InvalidMove):
            form.save()
        self.assertEqual(len(form.non_field_errors()), 1)


class CustomParentAttrModelTestCase(TreeTestCase):
    def test_rebuild(self):
        root = CustomParentAttrModel.objects.create(name="root")
        child = CustomParentAttrModel.objects.create(name="child", custom_parent=root)
        CustomParentAttrModel.objects.rebuild()

        self.assertTreeEqual(
            CustomParentAttrModel.objects.all(),
            """
            1 - 1 0 1 4
            2 1 1 1 2 3
            """,
        )
        child.delete()
        CustomParentAttrModel.objects.rebuild()
        self.assertTreeEqual(
            CustomParentAttrModel.objects.all(),
            """
            1 - 1 0 1 2
            """,
        )


class AddRelatedCountDistinctTests(TreeTestCase):
    def test_m2m_cumulative_counts_objects(self):
        root = Category.objects.create(name="root")
        c1 = Category.objects.create(name="c1", parent=root)
        c2 = Category.objects.create(name="c2", parent=root)
        book = Book.objects.create(name="b")
        book.m2m.add(c1, c2)
        Book.objects.create(name="other").m2m.add(c1)

        for cumulative, expected in (
            (True, [("root", 2), ("c1", 2), ("c2", 1)]),
            (False, [("root", 0), ("c1", 2), ("c2", 1)]),
        ):
            with self.subTest(cumulative=cumulative):
                qs = Category.objects.add_related_count(
                    Category.objects.all(), Book, "m2m", "cnt", cumulative=cumulative
                )
                self.assertEqual([(c.name, c.cnt) for c in qs], expected)


class CustomTreeAttrNamesTests(TreeTestCase):
    """Helpers must use the configured tree field names (``Node`` uses
    ``does``/``zis``/``work`` instead of ``lft``/``rght``/``tree_id``)."""

    def test_add_related_count_cumulative(self):
        root = Node.objects.create()
        Node.objects.create(parent=root)
        qs = Node.objects.add_related_count(
            Node.objects.order_by("pk"), Node, "parent", "cnt", cumulative=True
        )
        self.assertEqual([n.cnt for n in qs], [1, 0])

    def test_build_tree_nodes_with_target(self):
        root = Node.objects.create()
        records = Node.objects.build_tree_nodes({}, target=root)
        Node.objects.bulk_create(records)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].parent_id, root.pk)
        self.assertEqual(records[0].work, root.work)

    def test_print_debug_info(self):
        node = Node.objects.create()
        with io.StringIO() as out:
            print_debug_info(Node.objects.all(), file=out)
            self.assertIn(f"{node.pk},0,,1,1,2", out.getvalue())


class MultiDatabaseTests(TreeTestCase):
    databases = {"default", "secondary"}

    def test_save_using_non_default_db(self):
        # Regression test for #685: save(using="secondary") should not
        # hit the default database for any tree management queries.
        root = Genre(name="Root")
        root.save(using="secondary")

        child = Genre(name="Child", parent=root)
        child.save(using="secondary")

        self.assertEqual(Genre.objects.using("secondary").count(), 2)
        self.assertEqual(Genre.objects.using("default").count(), 0)

        child.refresh_from_db(using="secondary")
        self.assertEqual(child._mpttfield("level"), 1)
        self.assertEqual(child._mpttfield("tree_id"), root._mpttfield("tree_id"))

    def test_delete_using_non_default_db(self):
        root = Genre(name="Root")
        root.save(using="secondary")
        child = Genre(name="Child", parent=root)
        child.save(using="secondary")

        child.delete(using="secondary")

        self.assertEqual(Genre.objects.using("secondary").count(), 1)
        # root's rght should have been updated correctly after delete
        root.refresh_from_db(using="secondary")
        self.assertEqual(root._mpttfield("right"), 2)

    def test_insert_node_with_bound_manager(self):
        # The position is one in the manager's database, the node has to be
        # saved there as well.
        Genre.objects.create(name="default")
        manager = Genre.objects.db_manager("secondary")
        root = manager.insert_node(Genre(name="root"), None, save=True)
        left = manager.insert_node(Genre(name="left"), root, "left", save=True)
        prepared = manager.insert_node(Genre(name="prepared"), None)
        prepared.save()
        for node in (root, left, prepared):
            self.assertEqual(node._state.db, "secondary")
        self.assertEqual(
            [node.name for node in Genre.objects.using("secondary")],
            ["left", "root", "prepared"],
        )
        self.assertEqual([node.name for node in Genre.objects.all()], ["default"])

    def test_move_node_with_bound_manager(self):
        # Same rows in both databases, the node is from the default one.
        mirror([Genre.objects.create(name=name) for name in "ab"])
        a, default_b = Genre.objects.all()
        b = Genre.objects.using("secondary").get(name="b")
        manager = Genre.objects.db_manager("secondary")

        # Like in plain Django, the parent must be from the same database.
        with self.assertRaisesMessage(ValueError, "router prevents this relation"):
            manager.move_node(a, default_b)
        self.assertIsNone(Genre.objects.using("secondary").get(name="a").parent)

        manager.move_node(Genre.objects.get(name="a"), b)
        self.assertEqual(Genre.objects.using("secondary").get(name="a").parent, b)
        manager.move_node(Genre.objects.get(name="a"), None)
        self.assertIsNone(Genre.objects.using("secondary").get(name="a").parent)
        self.assertEqual(Genre.objects.get(name="a").tree_id, 1)

    def test_bound_manager_wins_over_router(self):
        class DefaultRouter:
            def db_for_write(self, model, **hints):
                return "default"

        manager = Genre.objects.db_manager("secondary")
        with override_settings(DATABASE_ROUTERS=[DefaultRouter()]):
            node = manager.insert_node(Genre(name="a"), None, save=True)
            manager.insert_node(Genre(name="b"), None, save=True)
            manager.move_node(node, None)
        self.assertEqual(Genre.objects.using("secondary").count(), 2)
        self.assertEqual(Genre.objects.count(), 0)

    def test_queryset_relatives_on_non_default_db(self):
        for db in ("default", "secondary"):
            root = Genre(name=f"{db} root")
            root.save(using=db)
            Genre(name=f"{db} child", parent=root).save(using=db)
        queryset = Genre.objects.using("secondary")
        roots, children = queryset.filter(level=0), queryset.filter(level=1)
        for result, names in (
            (roots.get_descendants(), ["secondary child"]),
            (children.get_ancestors(), ["secondary root"]),
            (Genre.objects.get_queryset_descendants(roots), ["secondary child"]),
            (roots.none().get_descendants(), []),
        ):
            self.assertEqual(result.db, "secondary")
            self.assertEqual([node.name for node in result], names)
        # A database set on the manager wins.
        manager = Genre.objects.db_manager("default")
        self.assertEqual(manager.get_queryset_descendants(roots).db, "default")

    def test_move_node_form_on_non_default_db(self):
        for name in "ab":
            Genre(name=name).save(using="secondary")
        a, b = Genre.objects.using("secondary")
        form = MoveNodeForm(a, {"target": b.pk, "position": "first-child"})
        self.assertEqual(list(form.fields["target"].queryset), [b])
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        a.refresh_from_db()
        self.assertEqual(a.parent, b)

    def test_move_to_on_non_default_db(self):
        def tree(using):
            return [
                (n.name, n.parent_id, n.tree_id, n.lft, n.rght, n.level)
                for n in Category.objects.using(using).order_by("tree_id", "lft")
            ]

        for db in ("default", "secondary"):
            a = Category(name="a")
            a.save(using=db)
            Category(name="a1", parent=a).save(using=db)
            b = Category(name="b")
            b.save(using=db)
            Category(name="b1", parent=b).save(using=db)
        before = tree("default")

        a1 = Category.objects.using("secondary").get(name="a1")
        a1.move_to(Category.objects.using("secondary").get(name="b1"), "last-child")
        Category.objects.move_node(
            Category.objects.using("secondary").get(name="b"),
            Category.objects.using("secondary").get(name="a"),
            "first-child",
        )

        self.assertEqual(tree("default"), before)
        a_pk = Category.objects.using("secondary").get(name="a").pk
        b_pk = Category.objects.using("secondary").get(name="b").pk
        b1_pk = Category.objects.using("secondary").get(name="b1").pk
        self.assertEqual(
            tree("secondary"),
            [
                ("a", None, 1, 1, 8, 0),
                ("b", a_pk, 1, 2, 7, 1),
                ("b1", b_pk, 1, 3, 6, 2),
                ("a1", b1_pk, 1, 4, 5, 3),
            ],
        )

    def test_failed_moves_rolled_back_on_non_default_db(self):
        def tree(using):
            return get_tree_details(Genre.objects.using(using).all())

        for db in ("default", "secondary"):
            a = Genre(name="a")
            a.save(using=db)
            Genre(name="a1", parent=a).save(using=db)
            Genre(name="b").save(using=db)
        before = {db: tree(db) for db in ("default", "secondary")}

        def get(name):
            return Genre.objects.using("secondary").get(name=name)

        with failing_save(Genre):
            b = get("b")
            b.parent = get("a1")
            with self.assertRaises(SaveFailed):
                b.save(using="secondary")
            with self.assertRaises(SaveFailed):
                get("a1").move_to(get("b"))
            with self.assertRaises(SaveFailed):
                Genre.objects.move_node(get("a1"), None)

        self.assertEqual({db: tree(db) for db in ("default", "secondary")}, before)

    def test_tree_reads_and_root_moves_on_non_default_db(self):
        for db in ("default", "secondary"):
            for name in ("a", "b", "c"):
                Category(name=name).save(using=db)
        a = Category.objects.using("secondary").get(name="a")
        Category(name="a1", parent=a).save(using="secondary")
        a.refresh_from_db()

        self.assertEqual([n.name for n in a.get_children()], ["a1"])
        self.assertEqual([n.name for n in a.get_descendants()], ["a1"])
        self.assertEqual(a.get_next_sibling().name, "b")
        a1 = a.get_children()[0]
        self.assertEqual(a1._state.db, "secondary")
        self.assertEqual(list(a1.get_ancestors()), [a])

        c = Category.objects.using("secondary").get(name="c")
        c.move_to(a, "right")
        self.assertEqual(
            [n.name for n in Category.objects.db_manager("secondary").root_nodes()],
            ["a", "c", "b"],
        )
        self.assertEqual(
            [n.name for n in Category.objects.root_nodes()], ["a", "b", "c"]
        )

    def test_proxy_save_using_non_default_db(self):
        # Delegated tree operations of proxy models must keep the database.
        OrderedInsertion(name="b").save(using="default")
        RootLevelOrderedInsertion(name="b").save(using="secondary")
        RootLevelOrderedInsertion(name="a").save(using="secondary")

        self.assertEqual(
            [
                (node.name, node.tree_id)
                for node in OrderedInsertion.objects.using("secondary")
            ],
            [("a", 1), ("b", 2)],
        )
        self.assertEqual(
            [(node.name, node.tree_id) for node in OrderedInsertion.objects.all()],
            [("b", 1)],
        )


class FilteredDefaultManagerTests(TreeTestCase):
    """
    Tree writes must see every row even if the default manager filters
    ``get_queryset()``; reads keep the manager's filter.
    """

    def tree(self):
        return [
            (node.name, node.tree_id, node.lft, node.rght, node.level)
            for node in FilteredDefaultManagerModel.all_objects.all()
        ]

    def test_insert_below_hidden_parent(self):
        root = FilteredDefaultManagerModel.objects.create(name="root")
        hidden = FilteredDefaultManagerModel.objects.create(
            name="hidden", parent=root, visible=False
        )
        FilteredDefaultManagerModel.objects.create(name="child", parent=hidden)

        self.assertEqual(
            self.tree(),
            [("root", 1, 1, 6, 0), ("hidden", 1, 2, 5, 1), ("child", 1, 3, 4, 2)],
        )

    def test_insert_root_before_hidden_nodes(self):
        b = FilteredDefaultManagerModel.objects.create(name="b")
        FilteredDefaultManagerModel.objects.create(
            name="b-hidden", parent=b, visible=False
        )
        FilteredDefaultManagerModel.objects.create(name="c", visible=False)
        FilteredDefaultManagerModel.objects.create(name="a")

        self.assertEqual(
            self.tree(),
            [
                ("a", 1, 1, 2, 0),
                ("b", 2, 1, 4, 0),
                ("b-hidden", 2, 2, 3, 1),
                ("c", 3, 1, 2, 0),
            ],
        )

    def test_next_tree_id_with_hidden_root(self):
        FilteredDefaultManagerModel.objects.create(name="a")
        FilteredDefaultManagerModel.objects.create(name="b", visible=False)
        FilteredDefaultManagerModel.objects.insert_node(
            FilteredDefaultManagerModel(name="c"), None, save=True
        )

        self.assertEqual(
            self.tree(),
            [("a", 1, 1, 2, 0), ("b", 2, 1, 2, 0), ("c", 3, 1, 2, 0)],
        )

    def test_ordered_insertion_with_hidden_sibling(self):
        root = FilteredDefaultManagerModel.objects.create(name="root")
        FilteredDefaultManagerModel.objects.create(name="a", parent=root)
        FilteredDefaultManagerModel.objects.create(name="c", parent=root, visible=False)
        FilteredDefaultManagerModel.objects.create(name="b", parent=root)

        self.assertEqual(
            self.tree(),
            [
                ("root", 1, 1, 8, 0),
                ("a", 1, 2, 3, 1),
                ("b", 1, 4, 5, 1),
                ("c", 1, 6, 7, 1),
            ],
        )

    def test_rebuild(self):
        root = FilteredDefaultManagerModel.objects.create(name="root")
        FilteredDefaultManagerModel.objects.create(
            name="hidden", parent=root, visible=False
        )
        FilteredDefaultManagerModel.all_objects.update(lft=0, rght=0, tree_id=0)
        FilteredDefaultManagerModel.objects.rebuild()

        self.assertEqual(self.tree(), [("root", 1, 1, 4, 0), ("hidden", 1, 2, 3, 1)])

    def test_reads_stay_filtered(self):
        root = FilteredDefaultManagerModel.objects.create(name="root")
        FilteredDefaultManagerModel.objects.create(
            name="hidden", parent=root, visible=False
        )
        FilteredDefaultManagerModel.objects.create(name="visible", parent=root)

        self.assertEqual([node.name for node in root.get_children()], ["visible"])
        self.assertEqual([node.name for node in root.get_descendants()], ["visible"])

    def root_names(self):
        return [name for name, *_ in self.tree()]

    def test_move_root_left_past_hidden_root(self):
        a = FilteredDefaultManagerModel.objects.create(name="a")
        FilteredDefaultManagerModel.objects.create(name="b", visible=False)
        c = FilteredDefaultManagerModel.objects.create(name="c")

        a.move_to(c, "left")

        self.assertEqual(self.root_names(), ["b", "a", "c"])

    def test_move_root_right_past_hidden_root(self):
        a = FilteredDefaultManagerModel.objects.create(name="a")
        FilteredDefaultManagerModel.objects.create(name="b", visible=False)
        c = FilteredDefaultManagerModel.objects.create(name="c")

        c.move_to(a, "right")

        self.assertEqual(self.root_names(), ["a", "c", "b"])


class UnorderedManagerSiblingTests(TreeTestCase):
    """
    ``Person.objects`` returns a queryset without tree ordering. Sibling
    lookups and root moves must not depend on the manager's ordering, and
    the "tree order" methods add it when the queryset isn't ordered.
    Nodes are inserted from the right, so pk order is the reverse of tree
    order.
    """

    def create_reversed(self, names, parent=None):
        node = Person.objects.create(name=names[-1], parent=parent)
        for name in reversed(names[:-1]):
            new = Person(name=name)
            new.insert_at(node, "left", save=True)
            node = new

    def get(self, name):
        return Person.objects.get(name=name)

    def root_names(self):
        return list(
            Person._tree_manager._unfiltered()
            .filter(parent=None)
            .values_list("name", flat=True)
        )

    def test_child_siblings(self):
        root = Person.objects.create(name="root")
        self.create_reversed(["a", "b", "c"], parent=root)

        self.assertEqual(self.get("a").get_next_sibling().name, "b")
        self.assertEqual(self.get("c").get_previous_sibling().name, "b")
        self.assertIsNone(self.get("c").get_next_sibling())
        self.assertIsNone(self.get("a").get_previous_sibling())

    def test_root_siblings(self):
        self.create_reversed(["T1", "T2", "T3"])

        self.assertEqual(self.get("T1").get_next_sibling().name, "T2")
        self.assertEqual(self.get("T3").get_previous_sibling().name, "T2")

    def test_move_root_right(self):
        self.create_reversed(["T1", "T2", "T3", "T4"])

        self.get("T4").move_to(self.get("T1"), "right")

        self.assertEqual(self.root_names(), ["T1", "T4", "T2", "T3"])

    def test_move_root_right_in_memory_tree_id(self):
        self.create_reversed(["T1", "T2", "T3", "T4"])
        t3 = self.get("T3")

        t3.move_to(self.get("T1"), "right")

        self.assertEqual(self.root_names(), ["T1", "T3", "T2", "T4"])
        self.assertEqual(t3.tree_id, 2)

    def names(self, queryset):
        return [node.name for node in queryset]

    def test_tree_order_methods(self):
        # get_children()[0] and get_next_sibling() have to agree.
        root = Person.objects.create(name="root")
        self.create_reversed(["a", "b", "c"], parent=root)
        self.create_reversed(["a1", "a2"], parent=self.get("a"))
        root = self.get("root")

        self.assertEqual(self.names(root.get_children()), ["a", "b", "c"])
        self.assertEqual(
            self.names(self.get("b").get_siblings(include_self=True)), ["a", "b", "c"]
        )
        self.assertEqual(
            self.names(root.get_descendants()), ["a", "a1", "a2", "b", "c"]
        )
        self.assertEqual(self.names(root.get_leafnodes()), ["a1", "a2", "b", "c"])
        self.assertEqual(
            self.names(self.get("a").get_family()), ["root", "a", "a1", "a2"]
        )

    def test_range_queries_are_ordered(self):
        # get_descendants(), get_leafnodes() and get_family() filter on a
        # tree_id/lft range, so SQLite reads them through the (tree_id, lft)
        # index and returns tree order even without ORDER BY; other databases
        # don't have to. Check the query instead of the results.
        root = Person.objects.create(name="root")
        self.create_reversed(["a", "b"], parent=root)
        root = self.get("root")

        for qs in [
            root.get_descendants(),
            root.get_leafnodes(),
            self.get("a").get_family(),
        ]:
            with self.subTest(query=str(qs.query)):
                self.assertEqual(qs.query.order_by, ("tree_id", "lft"))

    def test_root_order(self):
        self.create_reversed(["T1", "T2", "T3"])

        self.assertEqual(self.names(Person.objects.root_nodes()), ["T1", "T2", "T3"])
        self.assertEqual(
            self.names(self.get("T2").get_siblings(include_self=True)),
            ["T1", "T2", "T3"],
        )

    def test_manager_ordering_is_kept(self):
        # Tree order b, c, a; pk order a, c, b; name order a, b, c.
        root = Person.objects.create(name="root")
        self.create_reversed(["b", "c", "a"], parent=root)
        root = self.get("root")

        def get_queryset(manager):
            return CustomTreeQueryset(model=manager.model, using=manager._db).order_by(
                "name"
            )

        with unittest.mock.patch.object(
            CustomTreeManager, "get_queryset", get_queryset
        ):
            self.assertEqual(self.names(root.get_children()), ["a", "b", "c"])


class StaleInstanceMoveTests(TreeTestCase):
    """
    ``move_to()`` must use the database state of both nodes, not possibly
    stale in-memory tree fields (#257, #568).
    """

    def setUp(self):
        root = Genre.objects.create(name="root")
        cat1 = Genre.objects.create(name="cat1", parent=root)
        x = Genre.objects.create(name="x", parent=cat1)
        for name in "abc":
            Genre.objects.create(name=name, parent=x)
        Genre.objects.create(name="y", parent=cat1)

    def get(self, name):
        return Genre.objects.get(name=name)

    def test_stale_node(self):
        # Moving all children of x to cat1 using instances loaded up front
        children = list(self.get("x").get_children())
        for child in children:
            child.move_to(self.get("cat1"), "last-child")
        self.assertValidTrees()
        self.assertEqual(
            [node.name for node in self.get("cat1").get_children()],
            ["x", "y", "a", "b", "c"],
        )

    def test_stale_target(self):
        target = self.get("y")
        # Shifts y's lft/rght in the database
        Genre.objects.create(name="z", parent=self.get("x"))
        self.get("c").move_to(target, "last-child")
        self.assertValidTrees()
        self.assertEqual(self.get("c").parent, self.get("y"))

    def test_stale_parent(self):
        a = self.get("a")
        self.get("a").move_to(self.get("y"), "last-child")
        a.move_to(self.get("root"), "last-child")
        self.assertValidTrees()
        self.assertEqual(self.get("a").parent, self.get("root"))

    def test_stale_root_node(self):
        other = Genre.objects.create(name="other")
        self.get("other").move_to(self.get("y"), "last-child")
        other.move_to(self.get("x"), "first-child")
        self.assertValidTrees()
        self.assertEqual(self.get("other").parent, self.get("x"))

    def test_target_updated_after_move(self):
        """
        The target's tree fields change with the move (its rght as the new
        parent, its lft/rght as a sibling moved behind). Its in-memory
        fields have to follow, or reads like ``get_children()`` are wrong.
        """
        fields = ("tree_id", "lft", "rght", "level")
        for position in ("first-child", "last-child", "left", "right"):
            with self.subTest(position=position):
                target = self.get("y")
                self.get("a").move_to(target, position)
                self.assertEqual(
                    [getattr(target, field) for field in fields],
                    [getattr(self.get("y"), field) for field in fields],
                )
                self.assertEqual(
                    list(target.get_children()), list(self.get("y").get_children())
                )


class RefreshKeepsUnsavedChangesTestCase(TreeTestCase):
    """
    Refreshing the tree fields before a move must not overwrite other fields
    which were changed in memory, even when something reads them while an
    instance is initialized (a custom __init__ or a post_init handler).
    """

    def setUp(self):
        self.a = Genre.objects.create(name="a")
        self.b = Genre.objects.create(name="b")
        self.child = Genre.objects.create(name="child", parent=self.a)

        def read_name(sender, instance, **kwargs):
            instance.name

        post_init.connect(read_name, sender=Genre)
        self.addCleanup(post_init.disconnect, read_name, sender=Genre)

    def assertMovedTree(self):
        a, b, child = self.a.pk, self.b.pk, self.child.pk
        self.assertTreeEqual(
            Genre.objects.all(),
            f"""
            {a} - 1 0 1 2
            {b} - 2 0 1 4
            {child} {b} 2 1 2 3
            """,
        )

    def test_save_with_new_parent(self):
        child = Genre.objects.get(pk=self.child.pk)
        child.name = "renamed"
        child.parent = self.b
        child.save()
        self.assertEqual(child.name, "renamed")
        self.assertEqual(Genre.objects.get(pk=child.pk).name, "renamed")
        self.assertMovedTree()

    def test_move_node(self):
        child = Genre.objects.get(pk=self.child.pk)
        child.name = "renamed"
        Genre.objects.move_node(child, self.b)
        self.assertEqual(child.name, "renamed")
        self.assertEqual(Genre.objects.get(pk=child.pk).name, "renamed")
        self.assertEqual(Genre.objects.get(pk=child.pk).parent, self.b)
        self.assertMovedTree()


class CheckTreeTests(TreeTestCase):
    """
    ``check_tree()`` reports the first problem of every broken tree. The
    trees are broken with ``update()``, which bypasses MPTT.
    """

    fixtures = ["genres.json"]
    check_trees = False

    def corrupt(self, pk, **fields):
        # MySQL checks foreign keys at once, not at commit like the others:
        # test_dangling_parent restores its parent before that.
        mysql = connection.vendor == "mysql"
        with connection.cursor() as cursor:
            if mysql:
                cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
            try:
                Genre.objects.filter(pk=pk).update(**fields)
            finally:
                if mysql:
                    cursor.execute("SET FOREIGN_KEY_CHECKS = 1")

    def test_valid_trees(self):
        with self.assertNumQueries(1):
            self.assertEqual(Genre.objects.check_tree(), [])
        self.assertEqual(Genre.objects.check_tree(tree_id=2), [])

    def test_wrong_right(self):
        self.corrupt(4, rght=7)  # 3D Platformer
        self.assertEqual(
            Genre.objects.check_tree(), ["tree 1: node 4: rght 7, expected 6"]
        )

    def test_child_beyond_parent(self):
        self.corrupt(2, rght=11)  # Platformer reaches into Shootemup
        self.assertEqual(
            Genre.objects.check_tree(), ["tree 1: node 6: parent 1, expected 2"]
        )

    def test_wrong_level(self):
        self.corrupt(7, level=1)
        self.assertEqual(
            Genre.objects.check_tree(), ["tree 1: node 7: level 1, expected 2"]
        )

    def test_wrong_parent(self):
        self.corrupt(7, parent=2)  # positioned below Shootemup (6)
        self.assertEqual(
            Genre.objects.check_tree(), ["tree 1: node 7: parent 2, expected 6"]
        )

    def test_dangling_parent(self):
        self.corrupt(7, parent_id=999)
        self.assertEqual(
            Genre.objects.check_tree(), ["tree 1: node 7: parent 999, expected 6"]
        )
        # Restore it, the test teardown checks foreign keys.
        self.corrupt(7, parent_id=6)

    def test_cycle(self):
        self.corrupt(2, parent=3)  # 3's parent is 2
        self.assertEqual(
            Genre.objects.check_tree(), ["tree 1: node 2: parent 3, expected 1"]
        )

    def test_tree_without_root(self):
        self.corrupt(9, tree_id=3)  # the root of tree 2 moves away alone
        self.assertEqual(
            Genre.objects.check_tree(),
            [
                "tree 2: node 10: parent 9, expected None",
                "tree 3: node 9: rght 6, expected 2",
            ],
        )

    def test_second_root(self):
        self.corrupt(9, rght=4)
        self.corrupt(11, parent=None, lft=5, rght=6, level=0)
        self.assertEqual(Genre.objects.check_tree(), ["tree 2: node 11: second root"])

    def test_root_inside_tree(self):
        self.corrupt(11, parent=None, level=0)
        self.assertEqual(
            Genre.objects.check_tree(), ["tree 2: node 11: parent None, expected 9"]
        )

    def test_tree_id(self):
        self.corrupt(11, level=2)
        self.assertEqual(Genre.objects.check_tree(tree_id=1), [])
        self.assertEqual(
            Genre.objects.check_tree(tree_id=2),
            ["tree 2: node 11: level 2, expected 1"],
        )

    def test_too_deep(self):
        depth = 200
        Genre.objects.bulk_create(
            Genre(
                pk=100 + i,
                name=f"deep {i}",
                parent_id=100 + i - 1 if i else None,
                tree_id=3,
                lft=i + 1,
                rght=2 * depth - i,
                level=i,
            )
            for i in range(depth)
        )
        self.assertEqual(Genre.objects.check_tree(), [])

        frames, frame = 0, sys._getframe()
        while frame:
            frames, frame = frames + 1, frame.f_back
        limit = sys.getrecursionlimit()
        # Room for fetching the rows, but not for 200 levels of recursion.
        sys.setrecursionlimit(frames + depth // 2)
        try:
            problems = Genre.objects.check_tree()
        finally:
            sys.setrecursionlimit(limit)
        self.assertEqual(problems, ["tree 3: too deep to check"])

    def test_hidden_nodes(self):
        root = FilteredDefaultManagerModel.objects.create(name="root")
        hidden = FilteredDefaultManagerModel.objects.create(
            name="hidden", parent=root, visible=False
        )
        FilteredDefaultManagerModel.all_objects.filter(pk=hidden.pk).update(level=3)
        self.assertEqual(
            FilteredDefaultManagerModel.objects.check_tree(),
            [f"tree 1: node {hidden.pk}: level 3, expected 1"],
        )

    def test_custom_field_names(self):
        root = Node.objects.create()
        child = Node.objects.create(parent=root)
        Node.objects.filter(pk=child.pk).update(zis=5)
        self.assertEqual(
            Node.objects.check_tree(), [f"tree 1: node {child.pk}: zis 5, expected 3"]
        )

    def test_multi_table_inheritance(self):
        root = MultiTableInheritanceA2.objects.create(name="root")
        child = MultiTableInheritanceA2.objects.create(name="child", parent=root)
        MultiTableInheritanceA1.objects.filter(pk=child.pk).update(level=0)
        self.assertEqual(
            MultiTableInheritanceA2.objects.check_tree(),
            [f"tree 1: node {child.pk}: level 0, expected 1"],
        )


class StaleParentMoveTests(TreeTestCase):
    """
    ``save()`` reloads the tree fields of the new parent before moving a node
    under it. A parent instance loaded before other writes changed its
    subtree would put the node at an outdated position (#872).
    """

    def test_reparent_onto_stale_parent(self):
        a = Genre.objects.create(name="a")
        a1 = Genre.objects.create(name="a1", parent=a)
        a2 = Genre.objects.create(name="a2", parent=a)
        b = Genre.objects.create(name="b")
        b1 = Genre.objects.create(name="b1", parent=b)
        stale_a = Genre.objects.get(pk=a.pk)
        a2x = Genre.objects.create(name="a2x", parent=a2)

        b = Genre.objects.get(pk=b.pk)
        b.parent = stale_a
        b.save()

        self.assertTreeEqual(
            Genre.objects.all(),
            f"""
            {a.pk} - 1 0 1 12
            {a1.pk} {a.pk} 1 1 2 3
            {a2.pk} {a.pk} 1 1 4 7
            {a2x.pk} {a2.pk} 1 2 5 6
            {b.pk} {a.pk} 1 1 8 11
            {b1.pk} {b.pk} 1 2 9 10""",
        )


class NodeMovedFromSaveTests(TreeTestCase):
    """
    ``save()`` (and ``move_to()``) send ``node_moved`` after the node has been
    saved, and not at all if saving fails (#873).
    """

    def setUp(self):
        self.a = Genre.objects.create(name="a")
        self.a2 = Genre.objects.create(name="a2", parent=self.a)
        self.b = Genre.objects.create(name="b")
        self.b1 = Genre.objects.create(name="b1", parent=self.b)

    def assertReceiverSeesSavedNode(self, move):
        seen = []

        def receiver(instance, target, **kwargs):
            node = Genre.objects.get(pk=instance.pk)
            seen.append(
                (
                    node.parent_id,
                    node.name,
                    node.tree_id,
                    [child.name for child in target.get_children()],
                )
            )

        node_moved.connect(receiver, sender=Genre)
        try:
            a2 = Genre.objects.get(pk=self.a2.pk)
            a2.name = "renamed"
            move(a2, Genre.objects.get(pk=self.b1.pk))
        finally:
            node_moved.disconnect(receiver, sender=Genre)

        self.assertEqual(seen, [(self.b1.pk, "renamed", 2, ["renamed"])])

    def test_receiver_sees_saved_node(self):
        def move(node, target):
            node.parent = target
            node.save()

        self.assertReceiverSeesSavedNode(move)

    def test_receiver_sees_saved_node_move_to(self):
        self.assertReceiverSeesSavedNode(lambda node, target: node.move_to(target))

    def test_receiver_saving_instance_does_not_move_again(self):
        calls = []

        def receiver(instance, **kwargs):
            calls.append(instance.pk)
            instance.name = "renamed"
            instance.save()

        node_moved.connect(receiver, sender=Genre)
        try:
            a2 = Genre.objects.get(pk=self.a2.pk)
            a2.parent = self.b1
            a2.save()
        finally:
            node_moved.disconnect(receiver, sender=Genre)

        self.assertEqual(calls, [self.a2.pk])
        a2 = Genre.objects.get(pk=self.a2.pk)
        self.assertEqual((a2.name, a2.parent_id), ("renamed", self.b1.pk))

    def test_not_sent_if_save_fails(self):
        calls = []

        def receiver(**kwargs):
            calls.append(kwargs)

        def fail(**kwargs):
            raise ValueError

        node_moved.connect(receiver, sender=Genre)
        pre_save.connect(fail, sender=Genre)
        try:
            a2 = Genre.objects.get(pk=self.a2.pk)
            a2.parent = self.b
            with self.assertRaises(ValueError):
                a2.save()
        finally:
            node_moved.disconnect(receiver, sender=Genre)
            pre_save.disconnect(fail, sender=Genre)

        self.assertEqual(calls, [])


class ReadReplicaRouter:
    def db_for_read(self, model, **hints):
        return "secondary"

    def db_for_write(self, model, **hints):
        return "default"

    def allow_relation(self, obj1, obj2, **hints):
        # Primary and replica hold the same data.
        return True


class DeleteTransactionDatabaseTests(TreeTestCase):
    """
    ``delete()`` opens its transaction on the database it writes to, also
    for instances not bound to a database and with a router sending reads
    elsewhere (#874).
    """

    databases = {"default", "secondary"}

    def test_refused_delete_of_unloaded_instance(self):
        _, x, _ = replicated_genre_tree()
        ProtectedGenreRef.objects.create(genre=x)
        before = get_tree_details(Genre.objects.using("default").all())

        with (
            override_settings(DATABASE_ROUTERS=["myapp.tests.ReadReplicaRouter"]),
            self.assertRaises(ProtectedError),
        ):
            Genre(pk=x.pk).delete()

        self.assertTreeEqual(Genre.objects.using("default").all(), before)


@override_settings(DATABASE_ROUTERS=["myapp.tests.ReadReplicaRouter"])
class ReadReplicaWriteTests(TreeTestCase):
    """
    Tree writes go to the write database, also for instances loaded from a
    read replica (#875). ``secondary`` plays the replica: it has the same
    tree, but no write may touch it, and no read during a write either, a
    real replica may lag behind.
    """

    databases = {"default", "secondary"}

    def setUp(self):
        replicated_genre_tree()
        self.replica_before = get_tree_details(Genre.objects.using("secondary").all())

    def get(self, name):
        node = Genre.objects.get(name=name)
        self.assertEqual(node._state.db, "secondary")
        return node

    def assertWritesToPrimary(self, write, expected):
        with CaptureQueriesContext(connections["secondary"]) as replica:
            write()
        self.assertEqual([q["sql"] for q in replica.captured_queries], [])
        self.assertTreeEqual(Genre.objects.using("default").all(), expected)
        self.assertTreeEqual(
            Genre.objects.using("secondary").all(), self.replica_before
        )

    def test_delete(self):
        self.assertWritesToPrimary(
            self.get("x").delete,
            """
            1 - 1 0 1 4
            3 1 1 1 2 3
            """,
        )

    def test_delete_using(self):
        x = Genre.objects.using("secondary").get(name="x")
        with CaptureQueriesContext(connections["secondary"]) as replica:
            x.delete(using="default")
        self.assertEqual([q["sql"] for q in replica.captured_queries], [])
        self.assertFalse(Genre.objects.using("default").filter(name="x").exists())

    def test_move_by_save(self):
        y = self.get("y")
        y.parent = self.get("x")
        self.assertWritesToPrimary(
            y.save,
            """
            1 - 1 0 1 6
            2 1 1 1 2 5
            3 2 1 2 3 4
            """,
        )

    def test_move_to(self):
        y, x = self.get("y"), self.get("x")
        self.assertWritesToPrimary(
            lambda: y.move_to(x),
            """
            1 - 1 0 1 6
            2 1 1 1 2 5
            3 2 1 2 3 4
            """,
        )

    def test_insert_by_save(self):
        x = self.get("x")
        self.assertWritesToPrimary(
            lambda: Genre(name="z", parent=x).save(),
            """
            1 - 1 0 1 8
            2 1 1 1 2 5
            4 2 1 2 3 4
            3 1 1 1 6 7
            """,
        )

    def test_insert_at(self):
        x = self.get("x")
        self.assertWritesToPrimary(
            lambda: Genre(name="z").insert_at(x, "first-child", save=True),
            """
            1 - 1 0 1 8
            2 1 1 1 2 5
            4 2 1 2 3 4
            3 1 1 1 6 7
            """,
        )


class SaveFailed(Exception):
    pass


@contextlib.contextmanager
def failing_save(model, signal=pre_save):
    """
    Makes ``save()`` of ``model`` fail inside Django's ``save()``, i.e. after
    MPTT has run its tree SQL.
    """

    def receiver(**kwargs):
        raise SaveFailed

    signal.connect(receiver, sender=model, weak=False)
    try:
        yield
    finally:
        signal.disconnect(receiver, sender=model)


@contextlib.contextmanager
def capture_signal(signal, sender):
    calls = []

    def receiver(**kwargs):
        calls.append(kwargs)

    signal.connect(receiver, sender=sender, weak=False)
    try:
        yield calls
    finally:
        signal.disconnect(receiver, sender=sender)


class SaveAtomicityAutocommitTests(TreeCheckMixin, TransactionTestCase):
    """
    ``TestCase`` wraps every test in a transaction, so in
    ``SaveAtomicityTests`` ``atomic()`` only creates savepoints. Here
    django-mptt's ``atomic()`` is the outermost block in autocommit mode.
    """

    def setUp(self):
        self.a = Genre.objects.create(name="a")
        self.a1 = Genre.objects.create(name="a1", parent=self.a)
        self.b = Genre.objects.create(name="b")
        self.before = get_tree_details(Genre.objects.all())

    def assertRolledBack(self, save):
        self.assertFalse(transaction.get_connection().in_atomic_block)
        with failing_save(Genre), self.assertRaises(SaveFailed):
            save()
        self.assertEqual(get_tree_details(Genre.objects.all()), self.before)

    def test_move(self):
        self.b.parent = self.a1
        self.assertRolledBack(self.b.save)

    def test_insert(self):
        self.assertRolledBack(Genre(name="a2", parent=self.a).save)

    def test_move_to(self):
        self.assertRolledBack(lambda: self.a1.move_to(self.b))


class SaveAtomicityTests(TreeTestCase):
    """
    Tree SQL is rolled back if saving the node fails (#871), ``node_moved`` is
    only sent after a successful save (#873) and a root node made a child
    inside ``delay_mptt_updates()`` only closes its old tree on success (#871).
    """

    def setUp(self):
        self.a = Genre.objects.create(name="a")
        self.a1 = Genre.objects.create(name="a1", parent=self.a)
        self.a2 = Genre.objects.create(name="a2", parent=self.a)
        self.b = Genre.objects.create(name="b")
        self.b1 = Genre.objects.create(name="b1", parent=self.b)
        self.c = Genre.objects.create(name="c")
        self.before = get_tree_details(Genre.objects.all())

    def get(self, name):
        return Genre.objects.get(name=name)

    def named_tree(self):
        """
        ``get_tree_details()`` with names instead of primary keys, which
        depend on the database: PostgreSQL doesn't reset sequences when a
        test's transaction is rolled back.
        """
        names = dict(Genre.objects.values_list("pk", "name"))
        rows = []
        for line in get_tree_details(Genre.objects.all()).splitlines():
            pk, parent, *fields = line.split()
            parent = parent if parent == "-" else names[int(parent)]
            rows.append(" ".join([names[int(pk)], parent, *fields]))
        return "\n".join(rows)

    def assertSaveRolledBack(self, node, parent):
        node.parent = parent
        with (
            capture_signal(node_moved, Genre) as calls,
            failing_save(Genre),
            self.assertRaises(SaveFailed),
        ):
            node.save()
        self.assertTreeEqual(Genre.objects.all(), self.before)
        self.assertEqual(len(calls), 0)

    def test_move_within_tree_rolled_back(self):
        self.assertSaveRolledBack(self.get("a2"), self.get("a1"))

    def test_move_to_other_tree_rolled_back(self):
        self.assertSaveRolledBack(self.get("b1"), self.get("a1"))

    def test_root_to_child_rolled_back(self):
        self.assertSaveRolledBack(self.get("b"), self.get("a1"))

    def test_child_to_root_rolled_back(self):
        self.assertSaveRolledBack(self.get("a1"), None)

    def test_insert_rolled_back(self):
        self.assertSaveRolledBack(Genre(name="new"), self.get("a1"))

    def test_unique_violation_rolled_back(self):
        a2 = self.get("a2")
        a2.parent = self.get("b")
        a2.name = "c"
        with (
            capture_signal(node_moved, Genre) as calls,
            self.assertRaises(IntegrityError),
        ):
            a2.save()
        self.assertTreeEqual(Genre.objects.all(), self.before)
        self.assertEqual(len(calls), 0)

    def assertMoveRolledBack(self, move):
        with (
            capture_signal(node_moved, Genre) as calls,
            failing_save(Genre),
            self.assertRaises(SaveFailed),
        ):
            move()
        self.assertTreeEqual(Genre.objects.all(), self.before)
        self.assertEqual(len(calls), 0)

    def test_move_to_rolled_back(self):
        self.assertMoveRolledBack(lambda: self.get("a2").move_to(self.get("b1")))
        self.assertMoveRolledBack(lambda: self.get("b").move_to(self.get("a1")))

    def test_move_node_rolled_back(self):
        self.assertMoveRolledBack(lambda: Genre.objects.move_node(self.get("a1"), None))
        self.assertMoveRolledBack(
            lambda: Genre.objects.move_node(self.get("c"), self.get("a"), "left")
        )

    @contextlib.contextmanager
    def raising_node_moved_receiver(self):
        """
        A ``node_moved`` receiver that writes to another node and raises:
        the move, the other fields of the moved node and the receiver's
        write have to be rolled back.
        """

        def receiver(**kwargs):
            Genre.objects.filter(name="c").update(name="c-changed")
            raise SaveFailed

        node_moved.connect(receiver, sender=Genre, weak=False)
        try:
            with self.assertRaises(SaveFailed):
                yield
        finally:
            node_moved.disconnect(receiver, sender=Genre)
        self.assertTreeEqual(Genre.objects.all(), self.before)
        self.assertEqual(
            sorted(Genre.objects.values_list("name", flat=True)),
            ["a", "a1", "a2", "b", "b1", "c"],
        )

    def test_raising_node_moved_receiver_rolls_back_save(self):
        a2 = self.get("a2")
        a2.parent = self.get("b1")
        a2.name = "a2-renamed"
        with self.raising_node_moved_receiver():
            a2.save()
        # The in-memory state is restored, so retrying saves everything.
        a2.save()
        a2 = Genre.objects.get(pk=a2.pk)
        self.assertEqual((a2.name, a2.parent_id), ("a2-renamed", self.get("b1").pk))

    def test_raising_node_moved_receiver_rolls_back_move_to(self):
        a2 = self.get("a2")
        a2.name = "a2-renamed"
        with self.raising_node_moved_receiver():
            a2.move_to(self.get("b1"))

    def test_failed_save_keeps_outer_transaction_usable(self):
        with transaction.atomic():
            a2 = self.get("a2")
            a2.parent = self.get("b1")
            with failing_save(Genre):
                try:
                    a2.save()
                except SaveFailed:
                    pass
            # Would raise TransactionManagementError if the failed save
            # had broken the outer transaction.
            Genre.objects.create(name="c1", parent=self.get("c"))
        self.assertTreeEqual(
            self.named_tree(),
            """
            a - 1 0 1 6
            a1 a 1 1 2 3
            a2 a 1 1 4 5
            b - 2 0 1 4
            b1 b 2 1 2 3
            c - 3 0 1 4
            c1 c 3 1 2 3""",
        )

    def test_failed_root_to_child_in_delay_mptt_updates(self):
        b = self.get("b")
        b.parent = self.get("a1")
        with Genre.objects.delay_mptt_updates():
            with failing_save(Genre), self.assertRaises(SaveFailed):
                b.save()
            # Closing the gap of b's tree would give c the tree_id of b.
            self.assertTreeEqual(Genre.objects.all(), self.before)
        self.assertTreeEqual(Genre.objects.all(), self.before)

    def assertTreeValid(self, model):
        """
        A valid tree survives a rebuild unchanged (rebuild keeps the sibling
        order of lft).
        """
        tree = get_tree_details(model.objects.all())
        model.objects.rebuild()
        self.assertTreeEqual(model.objects.all(), tree)

    def test_retry_move_after_integrity_error(self):
        a2 = self.get("a2")
        a2.parent = self.get("b")
        a2.name = "c"
        with self.assertRaises(IntegrityError):
            a2.save()
        self.assertTreeEqual(Genre.objects.all(), self.before)

        a2.name = "a2"
        with capture_signal(node_moved, Genre) as calls:
            a2.save()
        self.assertTreeEqual(
            self.named_tree(),
            """
            a - 1 0 1 4
            a1 a 1 1 2 3
            b - 2 0 1 6
            b1 b 2 1 2 3
            a2 b 2 1 4 5
            c - 3 0 1 2""",
        )
        self.assertEqual(get_tree_details([a2]), get_tree_details([self.get("a2")]))
        self.assertEqual(len(calls), 1)

    def test_retry_insert_after_integrity_error(self):
        node = Genre(name="a1", parent=self.get("a"))
        with self.assertRaises(IntegrityError):
            node.save()
        self.assertTreeEqual(Genre.objects.all(), self.before)

        node.name = "a3"
        node.save()
        self.assertTreeEqual(
            self.named_tree(),
            """
            a - 1 0 1 8
            a1 a 1 1 2 3
            a2 a 1 1 4 5
            a3 a 1 1 6 7
            b - 2 0 1 4
            b1 b 2 1 2 3
            c - 3 0 1 2""",
        )
        self.assertEqual(
            get_tree_details([node]), get_tree_details([Genre.objects.get(pk=node.pk)])
        )

    def test_retry_insert_failed_in_delay_mptt_updates(self):
        # Without tree SQL there's no transaction to restore the instance.
        node = Genre(name="a1", parent=self.get("a"))
        with (
            Genre.objects.delay_mptt_updates(),
            self.assertRaises(IntegrityError),
            transaction.atomic(),
        ):
            node.save()
        Genre.objects.create(name="a3", parent=self.get("a"))

        node.name = "a4"
        node.save()
        self.assertTreeEqual(
            self.named_tree(),
            """
            a - 1 0 1 10
            a1 a 1 1 2 3
            a2 a 1 1 4 5
            a3 a 1 1 6 7
            a4 a 1 1 8 9
            b - 2 0 1 4
            b1 b 2 1 2 3
            c - 3 0 1 2""",
        )

    def test_retry_prepared_insert_after_integrity_error(self):
        # insert_node() has made space already, the retry must not do it again.
        node = Genre.objects.insert_node(Genre(name="a1"), self.get("a"))
        with self.assertRaises(IntegrityError), transaction.atomic():
            node.save()

        node.name = "a3"
        node.save()
        self.assertTreeEqual(
            self.named_tree(),
            """
            a - 1 0 1 8
            a1 a 1 1 2 3
            a2 a 1 1 4 5
            a3 a 1 1 6 7
            b - 2 0 1 4
            b1 b 2 1 2 3
            c - 3 0 1 2""",
        )

    def test_plain_save_after_failed_move_to(self):
        a2 = self.get("a2")
        with failing_save(Genre), self.assertRaises(SaveFailed):
            a2.move_to(self.get("b1"))
        self.assertTreeEqual(Genre.objects.all(), self.before)

        a2.name = "renamed"
        a2.save()
        self.assertTreeEqual(Genre.objects.all(), self.before)
        a2 = Genre.objects.get(pk=a2.pk)
        self.assertEqual(a2.name, "renamed")
        self.assertEqual(a2.parent_id, self.a.pk)

    def test_retry_root_to_child_in_delay_mptt_updates(self):
        with Genre.objects.delay_mptt_updates():
            b = self.get("b")
            b.parent = self.get("a1")
            with failing_save(Genre), self.assertRaises(SaveFailed):
                b.save()
            b.save()
        self.assertTreeEqual(
            self.named_tree(),
            """
            a - 1 0 1 10
            a1 a 1 1 2 7
            b a1 1 2 3 6
            b1 b 1 3 4 5
            a2 a 1 1 8 9
            c - 3 0 1 2""",
        )

    def test_insert_node_save_rolled_back(self):
        for insert in (
            lambda: Genre.objects.insert_node(
                Genre(name="x"), self.get("a1"), save=True
            ),
            lambda: Genre(name="y").insert_at(self.get("a1"), save=True),
            lambda: Genre(name="z").insert_at(self.get("b"), "left", save=True),
            lambda: Genre(name="z").insert_at(self.get("a"), "right", save=True),
        ):
            with failing_save(Genre), self.assertRaises(SaveFailed):
                insert()
            self.assertTreeEqual(Genre.objects.all(), self.before)

    def test_retry_insert_node_save(self):
        node = Genre(name="x")
        with failing_save(Genre), self.assertRaises(SaveFailed):
            Genre.objects.insert_node(node, self.get("a1"), save=True)
        self.assertIsNone(node.parent_id)
        Genre.objects.insert_node(node, self.get("a1"), save=True)
        self.assertEqual(node.parent_id, self.a1.pk)
        self.assertTreeEqual(
            self.named_tree(),
            """
            a - 1 0 1 8
            a1 a 1 1 2 5
            x a1 1 2 3 4
            a2 a 1 1 6 7
            b - 2 0 1 4
            b1 b 2 1 2 3
            c - 3 0 1 2""",
        )

    def test_retry_insert_at_root_save(self):
        for target, position in (("b", "left"), ("a", "right")):
            node = Genre(name=f"z-{target}")
            with failing_save(Genre), self.assertRaises(SaveFailed):
                node.insert_at(self.get(target), position, save=True)
            node.insert_at(self.get(target), position, save=True)
            self.assertIsNone(node.parent_id)
            # Both ("b", "left") and ("a", "right") place the new root as tree 2.
            self.assertEqual(node.tree_id, 2)
            self.assertEqual(Genre.objects.count(), len(self.before.split("\n")) + 1)
            self.assertTreeValid(Genre)
            Genre.objects.filter(pk=node.pk).delete()
            Genre.objects.rebuild()
            self.assertTreeEqual(Genre.objects.all(), self.before)

    def test_retry_copied_node_after_post_save_error(self):
        node = self.get("a1")
        node.pk = None
        node._state.adding = True
        node.name = "a1-copy"
        with failing_save(Genre, signal=post_save), self.assertRaises(SaveFailed):
            node.save()
        self.assertIsNone(node.pk)
        self.assertTrue(node._state.adding)
        self.assertTreeEqual(Genre.objects.all(), self.before)

        node.save()
        self.assertIsNotNone(node.pk)
        self.assertTreeValid(Genre)
        self.assertEqual(Genre.objects.get(pk=node.pk).parent_id, self.a.pk)

    def test_post_save_error_on_prepared_insert_keeps_pk(self):
        root = ConcreteModel.objects.create(name="r")
        node = ConcreteModel(name="c")
        ConcreteModel.objects.insert_node(node, root, save=False)
        with (
            failing_save(ConcreteModel, signal=post_save),
            self.assertRaises(SaveFailed),
        ):
            node.save()
        # No savepoint ran, so the INSERT persisted and pk must stay set.
        saved_pk = node.pk
        self.assertIsNotNone(saved_pk)
        self.assertFalse(node._state.adding)
        # Retrying save() must UPDATE the existing row, not insert a duplicate.
        node.name = "c2"
        node.save()
        self.assertEqual(node.pk, saved_pk)
        self.assertEqual(ConcreteModel.objects.count(), 2)
        self.assertTreeValid(ConcreteModel)

    def test_post_save_error_on_delayed_child_insert_keeps_pk(self):
        root = ConcreteModel.objects.create(name="r")
        node = ConcreteModel(name="c", parent=root)
        with ConcreteModel.objects.delay_mptt_updates():
            with (
                failing_save(ConcreteModel, signal=post_save),
                self.assertRaises(SaveFailed),
            ):
                node.save()
            saved_pk = node.pk
            self.assertIsNotNone(saved_pk)
            self.assertFalse(node._state.adding)
            node.name = "c2"
            node.save()
            self.assertEqual(node.pk, saved_pk)
        self.assertEqual(ConcreteModel.objects.count(), 2)
        self.assertTreeValid(ConcreteModel)

    def test_prepared_insert_needs_no_savepoint(self):
        node = Genre(name="x")
        Genre.objects.insert_node(node, self.get("a1"), save=False)
        with self.assertNumQueries(1):
            # Only the INSERT, insert_node() has already made space.
            node.save()

    def test_failed_root_insert_keeps_delayed_tree_changes(self):
        b, c, d = (OrderedInsertion.objects.create(name=name) for name in "bcd")
        with OrderedInsertion.objects.delay_mptt_updates():
            # Marks tree 3 as modified.
            OrderedInsertion.objects.create(name="d1", parent=d)
            # Makes space for a tree in front of b, shifting the tracked
            # tree_id to 4, then fails and is rolled back.
            with failing_save(OrderedInsertion), self.assertRaises(SaveFailed):
                OrderedInsertion.objects.create(name="a")
        d1 = OrderedInsertion.objects.get(name="d1")
        self.assertTreeEqual(
            OrderedInsertion.objects.all(),
            f"""
            {b.pk} - 1 0 1 2
            {c.pk} - 2 0 1 2
            {d.pk} - 3 0 1 4
            {d1.pk} {d.pk} 3 1 2 3""",
        )


class TreeSqlAtomicityTests(TreeTestCase):
    """
    The tree writes of every public write operation run inside an atomic
    block opened by django-mptt, so that they are rolled back together with
    a failing save (#871). Guards the up-front decision in ``MPTTModel.save()``
    whether a save runs tree SQL: a path it misses fails here.
    """

    @contextlib.contextmanager
    def assertTreeWritesAtomic(self):
        baseline = len(connection.atomic_blocks)
        outside = []

        def check(method):
            def wrapper(manager, *args, **kwargs):
                if len(connection.atomic_blocks) <= baseline:
                    outside.append(method.__name__)
                return method(manager, *args, **kwargs)

            return wrapper

        with (
            unittest.mock.patch.object(
                TreeManager,
                "_execute_tree_sql",
                check(TreeManager._execute_tree_sql),
            ),
            unittest.mock.patch.object(
                TreeManager, "_mptt_update", check(TreeManager._mptt_update)
            ),
        ):
            yield
        self.assertEqual(outside, [])

    def setUp(self):
        self.a = Genre.objects.create(name="a")
        self.a1 = Genre.objects.create(name="a1", parent=self.a)
        self.a2 = Genre.objects.create(name="a2", parent=self.a)
        self.b = Genre.objects.create(name="b")
        self.b1 = Genre.objects.create(name="b1", parent=self.b)

    def get(self, name):
        return Genre.objects.get(name=name)

    def move(self, name, parent):
        node = self.get(name)
        node.parent = parent and self.get(parent)
        with self.assertTreeWritesAtomic():
            node.save()

    def test_inserts(self):
        with self.assertTreeWritesAtomic():
            Genre.objects.create(name="a3", parent=self.a)
            Genre.objects.create(name="c")
            Genre.objects.insert_node(Genre(name="x"), self.b, save=True)
            Genre(name="y").insert_at(self.b1, "left", save=True)

    def test_moves(self):
        self.move("a2", "a1")
        self.move("b1", "a1")
        self.move("b", "a2")
        self.move("a1", None)
        with self.assertTreeWritesAtomic():
            self.get("a2").move_to(self.get("b1"), "right")
            self.get("a").delete()

    def test_ordered(self):
        OrderedInsertion.objects.create(name="m")
        with self.assertTreeWritesAtomic():
            node = OrderedInsertion.objects.create(name="c")
            OrderedInsertion.objects.create(name="d", parent=node)
            node.name = "z"
            node.save()

    def test_delay_root_to_child(self):
        with Genre.objects.delay_mptt_updates():
            self.move("b", "a1")

    def test_delay_reparent(self):
        with Genre.objects.delay_mptt_updates():
            self.move("a2", "b1")

    def test_delay_ordered_root_insert(self):
        OrderedInsertion.objects.create(name="m")
        with (
            OrderedInsertion.objects.delay_mptt_updates(),
            self.assertTreeWritesAtomic(),
        ):
            OrderedInsertion.objects.create(name="c")


class ParentWrittenWithMoveTests(TreeTestCase):
    """
    ``save()`` writes the parent exactly when it moves the node (#878):
    otherwise ``parent_id`` and the position in the tree disagree.
    """

    def setUp(self):
        self.a = Genre.objects.create(name="a")
        self.b = Genre.objects.create(name="b")
        self.x = Genre.objects.create(name="x", parent=self.a)

    def get(self, node):
        return Genre.objects.get(pk=node.pk)

    def assertXBelow(self, parent, name="x"):
        if parent == self.a:
            tree = f"""
                {self.a.pk} - 1 0 1 4
                {self.x.pk} {self.a.pk} 1 1 2 3
                {self.b.pk} - 2 0 1 2"""
        else:
            tree = f"""
                {self.a.pk} - 1 0 1 2
                {self.b.pk} - 2 0 1 4
                {self.x.pk} {self.b.pk} 2 1 2 3"""
        self.assertTreeEqual(Genre.objects.all(), tree)
        self.assertEqual(self.get(self.x).name, name)

    def test_outdated_instance_keeps_move_from_elsewhere(self):
        x = self.get(self.x)
        self.get(self.x).move_to(self.get(self.b))
        x.name = "renamed"
        x.save()
        self.assertXBelow(self.b, "renamed")

    def test_move_after_refresh_is_lost_not_corrupting(self):
        x = self.get(self.x)
        x.refresh_from_db()
        self.get(self.x).move_to(self.get(self.b))
        # Last writer wins would put x back below a; the parent equals the
        # cached one, so save() sees no move and must not write it either.
        x.parent = self.get(self.a)
        x.save()
        self.assertXBelow(self.b)

    def test_update_fields_without_parent_does_not_move(self):
        x = self.get(self.x)
        x.parent = self.get(self.b)
        x.name = "renamed"
        x.save(update_fields=["name"])
        self.assertXBelow(self.a, "renamed")
        # The parent change is still pending and a full save carries it out.
        x.save()
        self.assertXBelow(self.b, "renamed")

    def test_update_fields_with_parent_moves(self):
        x = self.get(self.x)
        x.parent = self.get(self.b)
        x.save(update_fields=["parent"])
        self.assertXBelow(self.b)

    def test_update_fields_with_parent_moves_delayed(self):
        for new_parent in (None, self.b):  # child to root, root to child
            with Genre.objects.delay_mptt_updates():
                x = self.get(self.x)
                x.parent = new_parent and self.get(new_parent)
                x.save(update_fields=["parent"])
            self.assertEqual(Genre.objects.check_tree(), [])
        self.assertXBelow(self.b)

    def test_reparent_root_moved_below_a_node_elsewhere(self):
        # The outdated instance is a root in memory and a child in the
        # database: the gap in the old tree has to be closed.
        c = Genre.objects.create(name="c")
        outdated = self.get(c)
        c.move_to(self.get(self.a), "first-child")
        outdated.parent = self.get(self.b)
        outdated.save()
        self.assertTreeEqual(
            Genre.objects.all(),
            f"""
            {self.a.pk} - 1 0 1 4
            {self.x.pk} {self.a.pk} 1 1 2 3
            {self.b.pk} - 2 0 1 4
            {c.pk} {self.b.pk} 2 1 2 3""",
        )

    def test_move_below_outdated_instance_of_itself(self):
        # The outdated instance is still a root in memory, only its reloaded
        # position shows that the move is invalid.
        c = Genre.objects.create(name="c")
        outdated = self.get(c)
        c.move_to(self.get(self.a))
        c.parent = outdated
        with self.assertRaises(InvalidMove):
            c.save()

    def test_move_keeps_unsaved_parent_of_new_parent(self):
        # Reloading the new parent before the move must not touch its own
        # parent, which may have been changed but not saved yet.
        b = self.get(self.b)
        b.parent = self.get(self.a)
        x = self.get(self.x)
        x.parent = b
        x.save()
        self.assertEqual(b.parent_id, self.a.pk)
        self.assertXBelow(self.b)


class OutdatedInstanceTests(TreeTestCase):
    """
    Tree writes go by the stored position and parent of all nodes involved,
    not by the instances', also inside ``delay_mptt_updates()``.
    """

    def setUp(self):
        self.a = Genre.objects.create(name="a")
        self.b = Genre.objects.create(name="b", parent=self.a)
        self.c = Genre.objects.create(name="c")

    def get(self, node):
        return Genre.objects.get(pk=node.pk)

    def assertParent(self, node, parent):
        self.assertEqual(self.get(node).parent_id, parent and parent.pk)
        self.assertEqual(Genre.objects.check_tree(), [])

    def place_left(self, target):
        """Puts nodes left of ``target`` using all methods for that."""
        self.get(self.c).move_to(target, "left")
        yield self.c
        yield Genre.objects.insert_node(Genre(name="x"), target, "left", save=True)
        with Genre.objects.delay_mptt_updates():
            node = Genre.objects.create(name="y")
            node.move_to(target, "left")
        yield node

    def test_next_to_target_moved_elsewhere(self):
        outdated = self.get(self.b)
        self.get(self.b).move_to(None)
        for node in self.place_left(outdated):
            self.assertParent(node, None)

    def test_next_to_target_with_unsaved_parent(self):
        target = self.get(self.b)
        target.parent = self.get(self.c)
        for node in self.place_left(target):
            self.assertParent(node, self.a)
            self.assertEqual(target.parent_id, self.c.pk)

        # The change is still pending, saving the target carries it out. (c
        # is next to the target by now, so this isn't a move below itself.)
        target.save()
        self.assertParent(target, self.c)

    def test_delayed_save_keeps_stored_position(self):
        a, b = self.get(self.a), self.get(self.b)
        Genre.objects.create(name="a1", parent=self.get(self.a))
        self.get(self.b).move_to(self.get(self.c))
        with Genre.objects.delay_mptt_updates():
            for node in (a, b):
                node.name += " renamed"
                node.save()
        self.assertParent(self.a, None)
        self.assertParent(self.b, self.c)
        self.assertEqual(self.get(self.b).name, "b renamed")

    def test_delayed_move_of_outdated_instance(self):
        for move in (
            lambda node, parent: node.move_to(parent),
            lambda node, parent: (setattr(node, "parent", parent), node.save()),
        ):
            outdated = self.get(self.b)
            self.get(self.b).move_to(None)
            with Genre.objects.delay_mptt_updates():
                move(outdated, self.get(self.c))
            self.assertParent(self.b, self.c)
            self.get(self.b).move_to(self.get(self.a))

    def test_delayed_move_next_to_own_child(self):
        with (
            self.assertRaises(InvalidMove),
            transaction.atomic(),
            Genre.objects.delay_mptt_updates(),
        ):
            self.get(self.a).move_to(self.get(self.b), "left")

    def test_move_below_former_child(self):
        # b's cached parent is the moved instance itself, which must not be
        # updated as an ancestor of itself.
        a, b = self.get(self.a), self.get(self.b)
        b.parent = a
        self.get(self.b).move_to(None)
        a.parent = b
        a.save()
        self.assertParent(a, self.b)
        self.assertEqual((a.lft, a.rght), (2, 3))

    def test_unsaved_parents_in_memory_do_not_fail_writes(self):
        # A cycle of unsaved parents in memory, the stored tree is fine.
        a, b = self.get(self.a), self.get(self.b)
        b.parent = a
        a.parent = b
        node = Genre.objects.create(name="x", parent=b)
        self.assertParent(node, self.b)
        node.delete()
        self.assertParent(self.b, self.a)

    def test_deleted_parent_in_memory_does_not_fail_delete(self):
        a, b = self.get(self.a), self.get(self.b)
        self.get(self.b).move_to(None)
        b.parent = a
        a.delete()
        b.delete()
        self.assertFalse(Genre.objects.filter(pk=self.b.pk).exists())


class ParentWrittenWithOrderedMoveTests(TreeTestCase):
    """
    Like ``ParentWrittenWithMoveTests``, for moves caused by a changed
    ``order_insertion_by`` field.
    """

    def setUp(self):
        self.a = OrderedInsertion.objects.create(name="a")
        self.b = OrderedInsertion.objects.create(name="b")
        self.x = OrderedInsertion.objects.create(name="x")

    def get(self, node):
        return OrderedInsertion.objects.get(pk=node.pk)

    def test_rename_root_moved_below_a_node_elsewhere(self):
        # Used to renumber the whole tree the node is in by now, and to
        # write parent=None for a node inside of it.
        outdated = self.get(self.x)
        self.x.parent = self.get(self.a)
        self.x.save()
        outdated.name = "aa"
        outdated.save()
        self.assertEqual(OrderedInsertion.objects.check_tree(), [])
        self.assertEqual(
            [node.name for node in OrderedInsertion.objects.root_nodes()],
            ["a", "aa", "b"],
        )

    def test_rename_after_refresh(self):
        # Used to raise InvalidMove.
        x = self.get(self.x)
        self.x.parent = self.get(self.a)
        self.x.save()
        x.refresh_from_db()
        x.name = "renamed"
        x.save()
        self.assertEqual(self.get(x).parent_id, self.a.pk)
        self.assertEqual(self.get(x).name, "renamed")

    def move_and_save_name(self):
        x = self.get(self.x)
        x.parent = self.get(self.b)
        x.name = "renamed"
        x.save(update_fields=["name"])

    def assertXBelowB(self):
        x = self.get(self.x)
        self.assertEqual((x.name, x.parent_id), ("renamed", self.b.pk))
        self.assertEqual(OrderedInsertion.objects.check_tree(), [])

    def test_update_fields_with_order_field_writes_parent(self):
        self.move_and_save_name()
        self.assertXBelowB()

    def test_update_fields_with_order_field_writes_parent_delayed(self):
        with OrderedInsertion.objects.delay_mptt_updates():
            self.move_and_save_name()
        self.assertXBelowB()


class ParentToFieldTests(TreeTestCase):
    """
    The parent foreign key may refer to another unique field than the primary
    key; its raw values must not be mixed up with primary keys.
    """

    def setUp(self):
        self.create("a")
        self.create("a1", "a")
        self.create("a2", "a")
        self.create("a11", "a1")
        self.create("b")
        self.create("b1", "b")

    def create(self, name, parent=None):
        ParentToField.objects.create(name=name, parent=parent and self.get(parent))

    def get(self, name):
        return ParentToField.objects.get(name=name)

    def assertChildren(self, name, children):
        self.assertEqual([n.name for n in self.get(name).get_children()], children)
        self.assertEqual(ParentToField.objects.check_tree(), [])

    def test_siblings(self):
        a1, a2 = self.get("a1"), self.get("a2")
        self.assertEqual(list(a1.get_siblings()), [a2])
        self.assertEqual(list(a1.get_siblings(include_self=True)), [a1, a2])
        self.assertEqual(a1.get_next_sibling(), a2)
        self.assertEqual(a2.get_previous_sibling(), a1)
        self.assertIsNone(a2.get_next_sibling())

    def test_move_keeps_position(self):
        # save() at the end of the move saw a changed parent and moved the
        # node again, as the last child.
        for name in ("a", "a2"):  # A root node and a child.
            with self.subTest(name=name):
                node = self.get(name)
                node.move_to(self.get("b"), "first-child")
                self.assertEqual(node._mptt_cached_fields["parent"], "b")
                self.assertEqual(self.get("b").get_children()[0], node)
        self.assertChildren("b", ["a2", "a", "b1"])

        node = self.get("b1")
        node.move_to(self.get("a2"), "left")
        self.assertChildren("b", ["b1", "a2", "a"])

    def test_delayed_move_with_descendants(self):
        with ParentToField.objects.delay_mptt_updates():
            self.get("a").move_to(self.get("b"), "last-child")
        self.assertChildren("b", ["b1", "a"])
        self.assertChildren("a1", ["a11"])

    def test_delayed_move_below_itself(self):
        for target in ("a1", "a11"):
            with (
                self.subTest(target=target),
                self.assertRaises(InvalidMove),
                transaction.atomic(),
                ParentToField.objects.delay_mptt_updates(),
            ):
                self.get("a").move_to(self.get(target))


@isolate_apps("myapp")
class ParentOnDeleteCheckTests(TreeTestCase):
    """
    Django changes the parent of the children of a deleted node for some
    ``on_delete`` values, without moving them.
    """

    def warnings(self, model):
        return [e for e in model.check() if e.id == "mptt.W001"]

    def model(self, on_delete, **kwargs):
        class CheckedNode(MPTTModel):
            parent = TreeForeignKey("self", on_delete=on_delete, null=True, **kwargs)

            class Meta:
                app_label = "myapp"

        return CheckedNode

    def test_safe(self):
        for name in ("CASCADE", "PROTECT", "RESTRICT", "DO_NOTHING", "DB_CASCADE"):
            on_delete = getattr(models, name, None)  # DB_CASCADE: Django 6.1
            if on_delete is not None:
                with self.subTest(name=name):
                    self.assertEqual(self.warnings(self.model(on_delete)), [])

    def test_unsafe(self):
        for name in ("SET_NULL", "SET_DEFAULT", "DB_SET_NULL"):
            on_delete = getattr(models, name, None)
            if on_delete is not None:
                with self.subTest(name=name):
                    model = self.model(on_delete)
                    (warning,) = self.warnings(model)
                    self.assertEqual(warning.obj, model._meta.get_field("parent"))
                    self.assertIn(f"on_delete={name}", warning.msg)
        self.assertEqual(len(self.warnings(self.model(models.SET(None)))), 1)
        # No constraint which keeps nodes with children from being deleted.
        model = self.model(models.DO_NOTHING, db_constraint=False)
        self.assertEqual(len(self.warnings(model)), 1)

    def test_only_the_parent_of_the_tree(self):
        class CheckedParent(MPTTModel):
            up = TreeForeignKey(
                "self", on_delete=models.SET_NULL, null=True, related_name="children"
            )
            moved_to = TreeForeignKey(
                "self", on_delete=models.SET_NULL, null=True, related_name="+"
            )

            class Meta:
                app_label = "myapp"

            class MPTTMeta:
                parent_attr = "up"

        class CheckedChild(CheckedParent):
            class Meta:
                app_label = "myapp"

        class CheckedProxy(CheckedParent):
            class Meta:
                app_label = "myapp"
                proxy = True

        (warning,) = self.warnings(CheckedParent)
        self.assertEqual(warning.obj.name, "up")
        # Reported once, for the model with the field.
        self.assertEqual(self.warnings(CheckedChild), [])
        self.assertEqual(self.warnings(CheckedProxy), [])


class RefreshFromDbTests(TreeTestCase):
    """
    ``refresh_from_db()`` updates the parent and ``order_insertion_by``
    values ``save()`` compares against to detect a move (#877).
    """

    def setUp(self):
        self.a = Genre.objects.create(name="a")
        self.b = Genre.objects.create(name="b")
        self.b1 = Genre.objects.create(name="b1", parent=self.b)
        x = Genre.objects.create(name="x", parent=self.a)
        # Loaded below a, then moved in front of b1 through another instance.
        self.x = Genre.objects.get(pk=x.pk)
        Genre.objects.get(pk=x.pk).move_to(Genre.objects.get(pk=self.b1.pk), "left")

    def assertXBelowB(self):
        self.assertTreeEqual(
            Genre.objects.all(),
            f"""
            {self.a.pk} - 1 0 1 2
            {self.b.pk} - 2 0 1 6
            {self.x.pk} {self.b.pk} 2 1 2 3
            {self.b1.pk} {self.b.pk} 2 1 4 5""",
        )

    def assertXBelowA(self):
        self.assertTreeEqual(
            Genre.objects.all(),
            f"""
            {self.a.pk} - 1 0 1 4
            {self.x.pk} {self.a.pk} 1 1 2 3
            {self.b.pk} - 2 0 1 4
            {self.b1.pk} {self.b.pk} 2 1 2 3""",
        )

    def test_save_after_refresh_does_not_move_again(self):
        self.x.refresh_from_db()
        self.x.name = "x2"
        self.x.save()
        self.assertXBelowB()

    def test_move_back_after_refresh(self):
        self.x.refresh_from_db()
        self.x.parent = Genre.objects.get(pk=self.a.pk)
        self.x.save()
        self.assertXBelowA()

    def test_parent_change_kept_when_not_refreshed(self):
        self.x.refresh_from_db()
        self.x.parent = Genre.objects.get(pk=self.a.pk)
        self.x.refresh_from_db(fields=["name"])
        self.x.save()
        self.assertXBelowA()

    def test_positional_arguments_passed_on(self):
        self.x.refresh_from_db("default", ["parent"])
        self.x.name = "x2"
        self.x.save()
        self.assertXBelowB()

    def test_post_init_handler_loading_a_deferred_field(self):
        # It runs before the instance has its cached values.
        def receiver(instance, **kwargs):
            instance.name

        post_init.connect(receiver, sender=Genre)
        try:
            node = Genre.objects.only("parent").get(pk=self.x.pk)
        finally:
            post_init.disconnect(receiver, sender=Genre)
        node.parent = Genre.objects.get(pk=self.a.pk)
        node.save()
        self.assertXBelowA()

    def test_deferred_tree_fields_are_loaded_together(self):
        node = Genre.objects.only("name").get(pk=self.b.pk)
        with self.assertNumQueries(1):
            before = (node.tree_id, node.lft, node.rght, node.level)
        self.assertEqual(before, (2, 1, 6, 0))

        # Loaded one by one, lft and rght would be from different trees.
        node = Genre.objects.only("name").get(pk=self.b.pk)
        self.assertEqual(node.lft, 1)
        Genre.objects.create(name="b2", parent=Genre.objects.get(pk=self.b.pk))
        self.assertEqual(node.get_descendant_count(), 2)

    def test_refreshing_tree_fields_keeps_unsaved_parent(self):
        self.x.refresh_from_db()
        self.x.parent = Genre.objects.get(pk=self.a.pk)
        self.x.refresh_from_db(fields=["lft"])
        self.x.save()
        self.assertXBelowA()

    def test_cached_children_dropped(self):
        def names(node):
            return [child.name for child in node.get_children()]

        _, b = get_cached_trees(Genre.objects.defer("name"))
        self.assertEqual(names(b), ["x", "b1"])
        Genre.objects.create(name="b2", parent=Genre.objects.get(pk=b.pk))
        # Loading a deferred field must not throw the cached tree away.
        with self.assertNumQueries(1):
            self.assertEqual(b.name, "b")
        with self.assertNumQueries(0):
            b.get_children()[0]
        b.refresh_from_db()
        self.assertEqual(names(b), ["x", "b1", "b2"])

    def test_loading_deferred_fields_is_no_move(self):
        node = MultiOrder.objects.create(
            name="x", size=1, date=datetime.date(2020, 1, 1)
        )
        node = MultiOrder.objects.only("name").get(pk=node.pk)
        calls = []

        def receiver(**kwargs):
            calls.append(kwargs)

        node_moved.connect(receiver, sender=MultiOrder)
        try:
            node.save()
        finally:
            node_moved.disconnect(receiver, sender=MultiOrder)
        self.assertEqual(calls, [])


class RecipeTests(TreeTestCase):
    """
    The code in ``docs/recipes.rst``, keep them in sync.
    """

    databases = {"default", "secondary"}

    def create_trees(self, using="default"):
        genres = Genre.objects.db_manager(using)
        for name in "ab":
            root = genres.create(name=name)
            for number in "12":
                genres.create(name=name + number, parent=root)

    def assertGenres(self, expected, using="default"):
        genres = Genre.objects.db_manager(using)
        self.assertEqual(list(genres.values_list("name", "parent__name")), expected)
        self.assertEqual(genres.check_tree(), [])

    def test_delete_but_keep_children(self):
        root = Genre.objects.create(name="root")
        node = Genre.objects.create(name="node", parent=root)
        for name in "ab":
            child = Genre.objects.create(name=name, parent=node)
            Genre.objects.create(name=name + "1", parent=child)

        for name in ("node", "root"):
            node = Genre.objects.get(name=name)
            for child in node.get_children():
                child.parent = node.parent
                child.save()
            node.delete()
            self.assertEqual(Genre.objects.check_tree(), [])
        self.assertEqual(
            list(Genre.objects.values_list("name", "parent__name")),
            [("a", None), ("a1", "a"), ("b", None), ("b1", "b")],
        )

    def test_delete_many(self):
        self.create_trees()
        queryset = Genre.objects.filter(name__in=["a", "a1", "b1"])
        with transaction.atomic(), Genre.objects.delay_mptt_updates():
            for node in queryset:
                node.delete()
        self.assertGenres([("b", None), ("b2", "b")])

    def test_create_many_in_few_trees(self):
        parent = Genre.objects.create(name="a")
        with transaction.atomic(), Genre.objects.delay_mptt_updates():
            for name in ("a1", "a2"):
                Genre.objects.create(name=name, parent=parent)
        self.assertGenres([("a", None), ("a1", "a"), ("a2", "a")])

    def test_create_many_in_most_trees(self):
        self.create_trees()
        nodes = [("c", None), ("a3", Genre.objects.get(name="a"))]
        with transaction.atomic():
            with Genre.objects.disable_mptt_updates():
                for name, parent in nodes:
                    Genre.objects.create(name=name, parent=parent)
            Genre.objects.rebuild()
        # Anywhere among their siblings.
        self.assertEqual(Genre.objects.root_nodes().count(), 3)
        self.assertEqual(Genre.objects.get(name="a").get_children().count(), 3)

    def test_update_parent(self):
        self.create_trees()
        old, new = Genre.objects.get(name="a"), Genre.objects.get(name="b")
        with transaction.atomic():
            Genre.objects.filter(parent=old).update(parent=new)
            Genre.objects.rebuild()
        self.assertCountEqual(
            Genre.objects.filter(parent=new).values_list("name", flat=True),
            ["a1", "a2", "b1", "b2"],
        )
        self.assertEqual(new.get_children().count(), 4)

    def test_change_parent_of_node_loaded_earlier(self):
        self.create_trees()
        node, parent = Genre.objects.get(name="a1"), Genre.objects.get(name="a")
        Genre.objects.get(name="a1").move_to(Genre.objects.get(name="b"))
        node.refresh_from_db()
        node.parent = parent
        node.save()
        self.assertEqual(Genre.objects.get(name="a1").parent, parent)

    def test_other_database(self):
        self.create_trees("secondary")
        genres = Genre.objects.db_manager("secondary")
        with genres.delay_mptt_updates():
            node = genres.get(name="a")
            node.move_to(genres.get(name="b1"))
        self.assertGenres(
            [
                ("b", None),
                ("b1", "b"),
                ("a", "b1"),
                ("a1", "a"),
                ("a2", "a"),
                ("b2", "b"),
            ],
            "secondary",
        )
        self.assertGenres([])

    def test_only(self):
        self.create_trees()
        queryset = Genre.objects.only(
            "name", "parent", "lft", "rght", "tree_id", "level"
        )
        node = queryset.get(name="a")
        with self.assertNumQueries(1):
            list(node.get_children())
        with self.assertNumQueries(1):
            node.save()


class QuerySetTypeTests(TreeTestCase):
    """
    ``MPTTModel[MyQuerySet]`` is only for type checkers.
    """

    @isolate_apps("myapp")
    def test_no_difference_at_runtime(self):
        self.assertIs(MPTTModel[TreeQuerySet], MPTTModel)

        class Shelf(MPTTModel["TreeQuerySet[Shelf]"]):
            parent = TreeForeignKey("self", null=True, on_delete=models.CASCADE)

            class Meta:
                app_label = "myapp"

        self.assertEqual(Shelf.__mro__, (Shelf, *MPTTModel.__mro__))
        self.assertEqual(MPTTModel.__bases__, (models.Model,))
        # What migrations contain.
        self.assertEqual(ModelState.from_model(Shelf).bases, (models.Model,))

    def test_methods_return_the_managers_queryset_class(self):
        # What the brackets promise.
        root = CustomQuerySetNode.objects.create(name="root")
        node = CustomQuerySetNode.objects.create(name="node", parent=root)
        CustomQuerySetNode.objects.create(name="leaf", parent=node)
        for name in ("root", "node", "leaf"):
            node = CustomQuerySetNode.objects.get(name=name)
            for method in (
                "get_ancestors",
                "get_children",
                "get_descendants",
                "get_family",
                "get_leafnodes",
                "get_siblings",
            ):
                with self.subTest(name=name, method=method):
                    queryset = getattr(node, method)()
                    self.assertIsInstance(queryset, NodeQuerySet)
