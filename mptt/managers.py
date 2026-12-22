"""
A custom manager for working with trees of objects.
"""

from __future__ import annotations

import contextlib
import functools
from collections import defaultdict
from itertools import groupby
from typing import TYPE_CHECKING, Any, Literal, TypeVar, get_args

from django.db import connections, models, router, transaction
from django.db.models import (
    F,
    IntegerField,
    ManyToManyField,
    Max,
    OuterRef,
    Q,
    Subquery,
)
from django.utils.translation import gettext as _

from mptt.compat import cached_field_value
from mptt.exceptions import CantDisableUpdates, InvalidMove
from mptt.querysets import TreeQuerySet
from mptt.signals import node_moved
from mptt.utils import _get_tree_model


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from mptt.models import MPTTModel


__all__ = ("TreeManager",)

_Method = TypeVar("_Method", bound="Callable[..., Any]")
_Node = TypeVar("_Node", bound="MPTTModel")
_QuerySet = TypeVar("_QuerySet", bound=models.QuerySet)

# Where to put a node relative to a target.
Position = Literal["first-child", "last-child", "left", "right"]


def _check_position(position: str) -> None:
    """
    For the public methods, so that all others can rely on a valid position.
    """
    if position not in get_args(Position):
        raise ValueError(_("An invalid position was given: %s.") % position)


class SQCount(Subquery):
    template = "(SELECT count(*) FROM (%(subquery)s) _count)"
    output_field = IntegerField()


class _TreeError(Exception):
    pass


def _expect(pk, field, value, expected):
    if value != expected:
        raise _TreeError(f"node {pk}: {field} {value}, expected {expected}")


# Default of optional arguments for which None is a value of its own.
_UNSET = object()


def delegate_manager(method: _Method) -> _Method:
    """
    Delegate method calls to base manager, if exists.
    """

    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        if self._base_manager:
            manager = self._base_manager
            if self._db:
                manager = manager.db_manager(self._db)
            return getattr(manager, method.__name__)(*args, **kwargs)
        return method(self, *args, **kwargs)

    return wrapped


def unfiltered_manager(method: _Method) -> _Method:
    """
    Run tree writes on a manager which sees every row, even if this manager
    filters its ``get_queryset()``.
    """

    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        manager = self._unfiltered()
        if manager is not self:
            return getattr(manager, method.__name__)(*args, **kwargs)
        return method(self, *args, **kwargs)

    return wrapped


class TreeManager(models.Manager.from_queryset(TreeQuerySet)):
    """
    A manager for working with trees of objects.
    """

    def contribute_to_class(self, model, name):
        super().contribute_to_class(model, name)

        if not model._meta.abstract:
            self.tree_model = _get_tree_model(model)

            self._unfiltered_manager = None
            if type(self).get_queryset is not TreeManager.get_queryset:
                # A custom get_queryset() may filter rows, but tree writes
                # need to see all of them (#853). Use a plain tree manager
                # bound to the same model for those.
                self._unfiltered_manager = TreeManager()
                self._unfiltered_manager.model = model
                self._unfiltered_manager.name = name
                self._unfiltered_manager.tree_model = self.tree_model
                self._unfiltered_manager._base_manager = None
                self._unfiltered_manager._unfiltered_manager = None

            self._base_manager = None
            if self.tree_model and self.tree_model is not model:
                if model._meta.concrete_model is self.tree_model:
                    # Proxies use the unfiltered manager for reads too, as
                    # they did up to 0.18 by delegating to the concrete
                    # model, but still return proxy instances (#802).
                    self._base_manager = self._unfiltered_manager
                else:
                    # _base_manager is the treemanager on tree_model (MTI)
                    self._base_manager = self.tree_model._tree_manager

    def get_queryset(self, *args, **kwargs):
        """
        Ensures that this manager always returns nodes in tree order.
        """
        return (
            super()
            .get_queryset(*args, **kwargs)
            .order_by(self.tree_id_attr, self.left_attr)
        )

    def _get_queryset_relatives(
        self,
        queryset: models.QuerySet,
        direction: Literal["asc", "desc"],
        include_self: bool,
    ):
        """
        Returns a queryset containing either the descendants
        ``direction == desc`` or the ancestors ``direction == asc`` of a given
        queryset.

        This function is not meant to be called directly, although there is no
        harm in doing so.

        Instead, it should be used via ``get_queryset_descendants()`` and/or
        ``get_queryset_ancestors()``.

        This function works by grouping contiguous siblings and using them to create
        a range that selects all nodes between the range, instead of querying for each
        node individually. Three variables are required when querying for ancestors or
        descendants: tree_id_attr, left_attr, right_attr. If we weren't using ranges
        and our queryset contained 100 results, the resulting SQL query would contain
        300 variables. However, when using ranges, if the same queryset contained 10
        sets of contiguous siblings, then the resulting SQL query should only contain
        30 variables.

        The attributes used to create the range are completely
        dependent upon whether you are ascending or descending the tree.

        * Ascending (ancestor nodes): select all nodes whose right_attr is greater
          than (or equal to, if include_self = True) the smallest right_attr within
          the set of contiguous siblings, and whose left_attr is less than (or equal
          to) the largest left_attr within the set of contiguous siblings.

        * Descending (descendant nodes): select all nodes whose left_attr is greater
          than (or equal to, if include_self = True) the smallest left_attr within
          the set of contiguous siblings, and whose right_attr is less than (or equal
          to) the largest right_attr within the set of contiguous siblings.

        The result is the more contiguous siblings in the original queryset, the fewer
        SQL variables will be required to execute the query.
        """
        assert self.model is queryset.model

        if self._db is None and queryset._db is not None:
            # The ranges are only valid in the database they are read from.
            return self.db_manager(queryset._db)._get_queryset_relatives(
                queryset, direction, include_self
            )

        opts = queryset.model._mptt_meta

        filters = Q()

        e = "e" if include_self else ""
        max_op = "lt" + e
        min_op = "gt" + e
        if direction == "asc":
            max_attr = opts.left_attr
            min_attr = opts.right_attr
            level_op = max_op  # ancestors are at a lower (smaller) level
        elif direction == "desc":
            max_attr = opts.right_attr
            min_attr = opts.left_attr
            level_op = min_op  # descendants are at a higher (larger) level

        tree_key = opts.tree_id_attr
        min_key = f"{min_attr}__{min_op}"
        max_key = f"{max_attr}__{max_op}"
        level_key = f"{opts.level_attr}__{level_op}"

        q = queryset.order_by(opts.tree_id_attr, opts.parent_attr, opts.left_attr).only(
            *opts.tree_fields,
            min_attr,
            max_attr,
            opts.parent_attr,
        )

        if not q:
            return self.none()

        for group in groupby(
            q,
            key=lambda n: (
                getattr(n, opts.tree_id_attr),
                getattr(n, opts.parent_attr + "_id"),
            ),
        ):
            next_lft = None
            for node in list(group[1]):
                tree, lft, rght, min_val, max_val, level = (
                    getattr(node, opts.tree_id_attr),
                    getattr(node, opts.left_attr),
                    getattr(node, opts.right_attr),
                    getattr(node, min_attr),
                    getattr(node, max_attr),
                    getattr(node, opts.level_attr),
                )
                if next_lft is None:
                    next_lft = rght + 1
                    min_max = {"min": min_val, "max": max_val, "level": level}
                elif lft == next_lft:
                    min_max["min"] = min(min_max["min"], min_val)
                    min_max["max"] = max(min_max["max"], max_val)
                    min_max["level"] = min(min_max["level"], level)
                    next_lft = rght + 1
                elif lft != next_lft:
                    filters |= Q(
                        **{
                            tree_key: tree,
                            level_key: min_max["level"],
                            min_key: min_max["min"],
                            max_key: min_max["max"],
                        }
                    )
                    min_max = {"min": min_val, "max": max_val, "level": level}
                    next_lft = rght + 1
            filters |= Q(
                **{
                    tree_key: tree,
                    level_key: min_max["level"],
                    min_key: min_max["min"],
                    max_key: min_max["max"],
                }
            )

        return self.filter(filters)

    def get_queryset_descendants(
        self, queryset: models.QuerySet, include_self: bool = False
    ):
        """
        Returns a queryset containing the descendants of all nodes in the
        given queryset.

        If ``include_self=True``, nodes in ``queryset`` will also
        be included in the result.
        """
        return self._get_queryset_relatives(queryset, "desc", include_self)

    def get_queryset_ancestors(
        self, queryset: models.QuerySet, include_self: bool = False
    ):
        """
        Returns a queryset containing the ancestors
        of all nodes in the given queryset.

        If ``include_self=True``, nodes in ``queryset`` will also
        be included in the result.
        """
        return self._get_queryset_relatives(queryset, "asc", include_self)

    @contextlib.contextmanager
    def disable_mptt_updates(self) -> Iterator[None]:
        """
        Context manager. Disables mptt updates.

        NOTE that this context manager causes inconsistencies! MPTT model
        methods are not guaranteed to return the correct results.

        When to use this method:
            If used correctly, this method can be used to speed up bulk
            updates.

            This doesn't do anything clever. It *will* mess up your tree.  You
            should follow this method with a call to ``TreeManager.rebuild()``
            to ensure your tree stays sane, and you should wrap both calls in a
            transaction.

            This is best for updates that span a large part of the table.  If
            you are doing localised changes (one tree, or a few trees) consider
            using ``delay_mptt_updates``.

            If you are making only minor changes to your tree, just let the
            updates happen.

        Transactions:
            This doesn't enforce any transactional behavior.  You should wrap
            this in a transaction to ensure database consistency.

        If updates are already disabled on the model, this is a noop.

        Usage::

            with transaction.atomic():
                with MyNode.objects.disable_mptt_updates():
                    ## bulk updates.
                MyNode.objects.rebuild()

        See also :ref:`recipe-create-many`.
        """
        # Error cases:
        if self.model._meta.abstract:
            #  an abstract model. Design decision needed - do we disable
            #  updates for all concrete models that derive from this model?  I
            #  vote no - that's a bit implicit and it's a weird use-case
            #  anyway.  Open to further discussion :)
            raise CantDisableUpdates(
                "You can't disable/delay mptt updates on %s,"
                " it's an abstract model" % self.model.__name__
            )
        elif self.model._meta.proxy:
            #  a proxy model. disabling updates would implicitly affect other
            #  models using the db table. Caller should call this on the
            #  manager for the concrete model instead, to make the behavior
            #  explicit.
            raise CantDisableUpdates(
                "You can't disable/delay mptt updates on %s, it's a proxy"
                " model. Call the concrete model instead." % self.model.__name__
            )
        elif self.tree_model is not self.model:
            #  a multiple-inheritance child of an MPTTModel.  Disabling
            #  updates may affect instances of other models in the tree.
            raise CantDisableUpdates(
                "You can't disable/delay mptt updates on %s, it doesn't"
                " contain the mptt fields." % self.model.__name__
            )

        if not self.model._mptt_updates_enabled:
            # already disabled, noop.
            yield
        else:
            self.model._set_mptt_updates_enabled(False)
            try:
                yield
            finally:
                self.model._set_mptt_updates_enabled(True)

    @contextlib.contextmanager
    def delay_mptt_updates(self) -> Iterator[None]:
        """
        Context manager. Delays mptt updates until the end of a block of bulk
        processing.

        NOTE that this context manager causes inconsistencies! MPTT model
        methods are not guaranteed to return the correct results until the end
        of the context block.

        When to use this method:
            If used correctly, this method can be used to speed up bulk
            updates.  This is best for updates in a localised area of the db
            table, especially if all the updates happen in a single tree and
            the rest of the forest is left untouched.  No subsequent rebuild is
            necessary.

            ``delay_mptt_updates`` does a partial rebuild of the modified trees
            (not the whole table).  If used indiscriminately, this can actually
            be much slower than just letting the updates occur when they're
            required.

            The worst case occurs when every tree in the table is modified just
            once.  That results in a full rebuild of the table, which can be
            *very* slow.

            If your updates will modify most of the trees in the table (not a
            small number of trees), you should consider using
            ``TreeManager.disable_mptt_updates``, as it does much fewer
            queries.

        Positions:
            Nodes end up at the same positions as without this context manager.
            With ``order_insertion_by``, siblings are sorted at the end of the
            block.

        Databases:
            The trees are rebuilt in the database of this manager. If you
            write to another one inside the block, its trees stay broken.
            Use a manager bound to that database for everything, see
            :ref:`recipe-other-database`.

        Transactions:
            This doesn't enforce any transactional behavior.  You should wrap
            this in a transaction to ensure database consistency.

        Exceptions:
            If an exception occurs before the processing of the block, delayed
            updates will not be applied.

        Usage::

            with transaction.atomic():
                with MyNode.objects.delay_mptt_updates():
                    ## bulk updates.

        See also :ref:`recipe-create-many` and :ref:`recipe-delete-many`.
        """
        with self.disable_mptt_updates():
            if self.model._mptt_is_tracking:
                # already tracking, noop.
                yield
            else:
                self.model._mptt_start_tracking()
                try:
                    yield
                except Exception:
                    # stop tracking, but discard results
                    self.model._mptt_stop_tracking()
                    raise
                results = self.model._mptt_stop_tracking()
                partial_rebuild = self.partial_rebuild
                for tree_id in results:
                    partial_rebuild(tree_id)

    @property
    def parent_attr(self) -> str:
        return self.model._mptt_meta.parent_attr

    @property
    def left_attr(self) -> str:
        return self.model._mptt_meta.left_attr

    @property
    def right_attr(self) -> str:
        return self.model._mptt_meta.right_attr

    @property
    def tree_id_attr(self) -> str:
        return self.model._mptt_meta.tree_id_attr

    @property
    def level_attr(self) -> str:
        return self.model._mptt_meta.level_attr

    def _translate_lookups(self, **lookups):
        return {
            "__".join(getattr(self, part + "_attr", part) for part in k.split("__")): v
            for k, v in lookups.items()
        }

    @delegate_manager
    def _mptt_filter(self, qs=None, **filters):
        """
        Like ``self.filter()``, but translates name-agnostic filters for MPTT
        fields.
        """
        if qs is None:
            qs = self
        return qs.filter(**self._translate_lookups(**filters))

    @unfiltered_manager
    def _mptt_update(self, qs=None, **items):
        """
        Like ``self.update()``, but translates name-agnostic MPTT fields.
        """
        if qs is None:
            qs = self
        return qs.update(**self._translate_lookups(**items))

    def _unfiltered(self):
        """
        Returns the manager tree writes should use: one which sees every row
        of the tree, regardless of filters in a custom ``get_queryset()``.
        """
        if self._base_manager:
            manager = self._base_manager._unfiltered()
        else:
            manager = self._unfiltered_manager or self
        if self._db and manager is not self:
            manager = manager.db_manager(self._db)
        return manager

    def _get_connection(self, **hints):
        if self._db:
            return connections[self._db]
        return connections[router.db_for_write(self.model, **hints)]

    def _execute_tree_sql(self, query, params, **hints):
        """
        Runs a raw ``UPDATE`` on the tree table. ``{table}``, ``{left}``,
        ``{right}``, ``{level}`` and ``{tree_id}`` in ``query`` are replaced
        by the quoted table and column names; ``params`` is a dict for the
        ``%(name)s`` placeholders.
        """
        connection = self._get_connection(**hints)
        qn = connection.ops.quote_name
        opts = self.model._meta
        query = query.format(
            table=qn(self.tree_model._meta.db_table),
            left=qn(opts.get_field(self.left_attr).column),
            right=qn(opts.get_field(self.right_attr).column),
            level=qn(opts.get_field(self.level_attr).column),
            tree_id=qn(opts.get_field(self.tree_id_attr).column),
        )
        with connection.cursor() as cursor:
            cursor.execute(query, params)

    def add_related_count(
        self,
        queryset: _QuerySet,
        rel_model: type[models.Model],
        rel_field: str,
        count_attr: str,
        cumulative: bool = False,
        extra_filters: dict[str, Any] | None = None,
    ) -> _QuerySet:
        """
        Adds a related item count to a given ``QuerySet`` using its
        ``extra`` method, for a ``Model`` class which has a relation to
        this ``Manager``'s ``Model`` class.

        Arguments:

        ``rel_model``
           A ``Model`` class which has a relation to this `Manager``'s
           ``Model`` class.

        ``rel_field``
           The name of the field in ``rel_model`` which holds the
           relation.

        ``count_attr``
           The name of an attribute which should be added to each item in
           this ``QuerySet``, containing a count of how many instances
           of ``rel_model`` are related to it through ``rel_field``.

        ``cumulative``
           If ``True``, the count will be for each item and all of its
           descendants, otherwise it will be for each item itself.

        ``extra_filters``
           Dict with additional parameters filtering the related queryset.
        """
        if extra_filters is None:
            extra_filters = {}
        if cumulative:
            subquery_filters = {
                f"{rel_field}__{self.tree_id_attr}": OuterRef(self.tree_id_attr),
                f"{rel_field}__{self.left_attr}__gte": OuterRef(self.left_attr),
                f"{rel_field}__{self.left_attr}__lte": OuterRef(self.right_attr),
            }
        else:
            current_rel_model = rel_model
            for rel_field_part in rel_field.split("__"):
                current_mptt_field = current_rel_model._meta.get_field(rel_field_part)
                current_rel_model = current_mptt_field.related_model
            mptt_field = current_mptt_field

            if isinstance(mptt_field, ManyToManyField):
                field_name = "pk"
            else:
                field_name = mptt_field.remote_field.field_name

            subquery_filters = {
                rel_field: OuterRef(field_name),
            }
        # Distinct: an object related to several nodes of a subtree (e.g.
        # through a many-to-many field) counts once.
        subquery = (
            rel_model._default_manager.filter(**subquery_filters, **extra_filters)
            .values("pk")
            .distinct()
        )
        return queryset.annotate(**{count_attr: SQCount(subquery)})

    @unfiltered_manager
    def insert_node(
        self,
        node: _Node,
        target: MPTTModel | None,
        position: Position = "last-child",
        save: bool = False,
        allow_existing_pk: bool = False,
        refresh_target: bool = True,
    ) -> _Node:
        """
        Sets up the tree state for ``node`` (which has not yet been
        inserted into in the database) so it will be positioned relative
        to a given ``target`` node as specified by ``position`` (when
        appropriate) it is inserted, with any necessary space already
        having been made for it.

        A ``target`` of ``None`` indicates that ``node`` should be
        the last root node.

        If ``save`` is ``True``, ``node``'s ``save()`` method will be
        called before it is returned, in the same transaction as the tree
        changes.

        NOTE: This is a low-level method; it does NOT respect
        ``MPTTMeta.order_insertion_by``.  In most cases you should just
        set the node's parent and let mptt call this during save.
        """

        _check_position(position)
        if self._db is None:
            # Like move_node(): all queries go to the node's write database.
            node._mptt_use_write_db()
            return self.db_manager(node._state.db).insert_node(
                node,
                target,
                position,
                save,
                allow_existing_pk=allow_existing_pk,
                refresh_target=refresh_target,
            )
        # Also for a later save() by the caller: the position is only valid in
        # this database.
        node._mptt_use_write_db(self._db)
        if node.pk and not allow_existing_pk and self.filter(pk=node.pk).exists():
            raise ValueError(_("Cannot insert a node which has already been saved."))

        # With save=False the caller saves later, outside of anything we
        # could wrap. With save=True a failure rolls back both the space and
        # the node's in-memory state, so retrying means repeating the call.
        with self._atomic_tree_write(node) if save else contextlib.nullcontext():
            with (
                self._stored_position(target, position)
                if refresh_target
                else contextlib.nullcontext()
            ):
                self._prepare_insert(node, target, position)
            if save:
                self._save_node(node)
        return node

    def _save_node(self, node):
        """
        Saves ``node`` in this manager's database, where the tree SQL ran.
        """
        # The node is bound to it already. ``using`` is only necessary if a
        # router decides otherwise, and overrides of save() may not take it.
        if router.db_for_write(type(node), instance=node) == self._db:
            node.save()
        else:
            node.save(using=self._db)

    @contextlib.contextmanager
    def _atomic_tree_write(self, node):
        """
        Runs the tree SQL and the save of ``node`` in one transaction (a
        savepoint inside an outer one): a failing save must not leave the tree
        shifted (#871). Restores ``node``'s in-memory state when rolling back.
        """
        using = self._get_connection().alias
        with (
            node._mptt_restore_on_error(),
            transaction.atomic(using=using),
        ):
            yield

    @contextlib.contextmanager
    def _stored_position(self, target, position):
        """
        Reloads the tree fields of ``target``, which may be outdated, and for
        ``left`` and ``right`` also its parent, as that becomes the parent of
        the node placed next to it. An unsaved change of the target's parent
        doesn't count for that, and is put back at the end of the block.
        """
        if target is None or not target.pk:
            yield
            return
        if position not in ("left", "right"):
            self._refresh_tree_fields(target)
            yield
            return
        field = target._meta.get_field(self.parent_attr)
        unsaved = (
            field.attname in target.__dict__
            and target.__dict__[field.attname]
            != target._mptt_cached_fields[self.parent_attr]
        )
        parent_id = target.__dict__.get(field.attname)
        parent = cached_field_value(target, self.parent_attr)
        self._refresh_tree_fields(target, include_parent=True)
        try:
            yield
        finally:
            if unsaved:
                setattr(target, field.attname, parent_id)
                if parent is not None:
                    setattr(target, self.parent_attr, parent)

    def _prepare_insert(
        self, node: MPTTModel, target: MPTTModel | None, position: Position
    ) -> None:
        """
        Sets the tree fields of ``node`` for ``insert_node()`` and makes
        space for it.
        """
        if target is None:
            tree_id = self._get_next_tree_id()
            self._set_tree_position(
                node, left=1, right=2, level=0, tree_id=tree_id, parent=None
            )
        elif target.is_root_node() and position in ["left", "right"]:
            target_tree_id = getattr(target, self.tree_id_attr)
            if position == "left":
                tree_id = target_tree_id
                space_target = target_tree_id - 1
            else:
                tree_id = target_tree_id + 1
                space_target = target_tree_id
            self._create_tree_space(space_target)

            self._set_tree_position(
                node, left=1, right=2, level=0, tree_id=tree_id, parent=None
            )
        else:
            self._set_tree_position(node, left=0, level=0)

            (
                space_target,
                level_change,
                left_right_change,
                parent,
                right_shift,
            ) = self._calculate_inter_tree_move_values(node, target, position)
            # The changes are to be subtracted from the 0 set above.
            left = -left_right_change

            tree_id = getattr(target, self.tree_id_attr)
            self._create_space(2, space_target, tree_id)
            if self.tree_model._mptt_is_tracking:
                left = self._delayed_left(target, position, parent, left)

            self._set_tree_position(
                node,
                left=left,
                right=left + 1,
                level=-level_change,
                tree_id=tree_id,
                parent=parent,
            )

            if parent:
                self._post_insert_update_cached_parent_right(parent, right_shift, node)

        # Tells save() to keep the tree fields set up above.
        node._mptt_insert_prepared = True

    def _delayed_left(
        self,
        target: MPTTModel,
        position: Position,
        parent: MPTTModel,
        left: int,
    ) -> int:
        """
        Returns the left value for a node placed at ``position`` inside
        ``delay_mptt_updates()``. There it only decides the order of siblings,
        in the rebuild at the end. ``_create_space()`` makes no space, so
        ``left`` may be the one of a sibling too (#859): shift the siblings
        after the node, their descendants don't matter.
        """
        if self.model._mptt_meta.order_insertion_by:
            return left  # The rebuild sorts by these fields.
        siblings = self._mptt_filter(parent=parent)
        if position == "last-child":
            last = siblings.aggregate(last=Max(self.left_attr))["last"]
            return left if last is None else last + 1
        if position == "first-child":
            left = 0
        else:
            left = getattr(target, self.left_attr) + (position == "right")
        following = self._mptt_filter(siblings, left__gte=left)
        self._mptt_update(following, left=F(self.left_attr) + 1)
        return left

    @unfiltered_manager
    def _move_node(self, node, target, position="last-child"):
        """
        Moves ``node``. Its tree fields and parent, and the ones of
        ``target``, must be the stored ones, callers reload them.
        """
        # The node is moved now, the next save() has to write its parent even
        # though it sees no change any more (#878).
        node._mptt_parent_moved = True
        if self.tree_model._mptt_is_tracking:
            self._move_node_delayed(node, target, position)
        else:
            if target is None:
                if node.is_child_node():
                    self._make_child_root_node(node)
            elif target.is_root_node() and position in ("left", "right"):
                self._make_sibling_of_root_node(node, target, position)
            else:
                if node.is_root_node():
                    self._move_root_node(node, target, position)
                else:
                    self._move_child_node(node, target, position)

    def _move_node_delayed(self, node, target, position):
        """
        ``_move_node()`` inside ``delay_mptt_updates()``. The rebuild at the
        end of the block goes by the parent links and finds the nodes of a
        tree by their ``tree_id``. So these two always have to be right in the
        database, and are written here, for the descendants too. The other
        tree fields only matter for the order of siblings until then.
        """
        if target is None:
            if node.is_root_node():
                return
            new_parent = None
        elif position in ("left", "right"):
            if node == target:
                raise InvalidMove(_("A node may not be made a sibling of itself."))
            new_parent = getattr(target, self.parent_attr)
        else:
            if node == target:
                raise InvalidMove(_("A node may not be made a child of itself."))
            new_parent = target

        # By the parent links, lft and rght are outdated while tracking.
        descendants = []
        seen = {node.pk}  # Broken trees may contain cycles.
        pks = [node.pk]
        while pks:
            # parent__pk: the parent link may refer to another field (to_field).
            children = self._mptt_filter(parent__pk__in=pks)
            children = children.values_list("pk", flat=True)
            pks = [pk for pk in children if pk not in seen]
            seen.update(pks)
            if pks:
                descendants.append(pks)
        if new_parent is not None and new_parent.pk in seen:
            # Also if it's the node itself: next to one of its children.
            raise InvalidMove(
                _("A node may not be made a child of any of its descendants.")
            )

        if node.is_child_node():
            # The tree the node is leaving needs a rebuild too, otherwise the
            # gap stays in its ancestors' rght values (#483). Before making
            # space for a new tree, which changes the tracked tree ids like the
            # stored ones.
            self.tree_model._mptt_track_tree_modified(getattr(node, self.tree_id_attr))
        self._prepare_insert(node, target, position)
        del node._mptt_insert_prepared
        opts = self.model._mptt_meta
        self.filter(pk=node.pk).update(
            **{field: getattr(node, field) for field in opts.tree_fields},
            **{self.parent_attr: new_parent},
        )
        # (A node without descendants is right already if it's a root now, or
        # _prepare_insert() has marked the tree as modified.)
        if descendants:
            tree_id = getattr(node, self.tree_id_attr)
            for pks in descendants:
                self._mptt_update(self.filter(pk__in=pks), tree_id=tree_id)
            self.tree_model._mptt_track_tree_modified(tree_id)
        # Without this, save() would see a changed parent and move the node
        # again to the default position.
        self._sync_cached_parent(node)

    def move_node(
        self,
        node: MPTTModel,
        target: MPTTModel | None,
        position: Position = "last-child",
    ) -> None:
        """
        Moves ``node`` relative to a given ``target`` node as specified
        by ``position`` (when appropriate), by examining both nodes and
        calling the appropriate method to perform the move.

        A ``target`` of ``None`` indicates that ``node`` should be
        turned into a root node.

        Valid values for ``position`` are ``'first-child'``,
        ``'last-child'``, ``'left'`` or ``'right'``.

        ``node`` will be modified to reflect its new tree state in the
        database.

        This method explicitly checks for ``node`` being made a sibling
        of a root node, as this is a special case due to our use of tree
        ids to order root nodes.

        NOTE: This is a low-level method; it does NOT respect
        ``MPTTMeta.order_insertion_by``.  In most cases you should just
        move the node yourself by setting node.parent.
        """
        _check_position(position)
        if self._db is None:
            # All raw SQL and ORM queries of the move have to go to the
            # database the node is written to (#685), not to a read replica
            # it was loaded from (#875).
            node._mptt_use_write_db()
            return self.db_manager(node._state.db).move_node(node, target, position)
        node._mptt_use_write_db(self._db)
        # The move calculations use the in-memory tree fields of both nodes.
        # If another move has happened since the instances were loaded these
        # are stale and the raw SQL would corrupt the tree (#257, #568).
        self._refresh_tree_fields(node, include_parent=True)
        # _move_node() sets the parent to the target; restoring the node's
        # state on errors prevents a later save() from repeating the move.
        # node_moved is sent inside the transaction, like from save(): a
        # raising receiver rolls the move back.
        with self._atomic_tree_write(node):
            with self._stored_position(target, position):
                self._move_node(node, target, position=position)
            self._save_node(node)
            if target is not None and not self.tree_model._mptt_is_tracking:
                # The move shifts the target too (its rght as the new
                # parent, lft/rght as a sibling). Reload it so the caller's
                # instance and receivers see its new place, e.g. for
                # target.get_children(). Not restored if the transaction is
                # rolled back; the next tree write reloads it anyway.
                self._refresh_tree_fields(target)
            node_moved.send(
                sender=node.__class__, instance=node, target=target, position=position
            )

    def _set_tree_position(
        self,
        node,
        *,
        left=_UNSET,
        right=_UNSET,
        level=_UNSET,
        tree_id=_UNSET,
        parent=_UNSET,
    ):
        """
        Sets the tree fields and the parent of ``node`` in memory, e.g. to
        match the database after moving it with raw SQL. Values not given are
        left alone; ``parent=None`` makes the node a root node.
        """
        for attr, value in (
            (self.left_attr, left),
            (self.right_attr, right),
            (self.level_attr, level),
            (self.tree_id_attr, tree_id),
            (self.parent_attr, parent),
        ):
            if value is not _UNSET:
                setattr(node, attr, value)

    def _refresh_tree_fields(self, node, include_parent=False):
        fields = list(self.model._mptt_meta.tree_fields)
        if include_parent:
            fields.append(self.parent_attr)
        # From this manager's database: the target of a move may come from
        # a read replica (#875).
        node._mptt_refresh_fields(fields, using=self.db)
        if include_parent:
            self._sync_cached_parent(node)

    def _sync_cached_parent(self, node):
        """
        Makes the parent of ``node`` the one ``save()`` compares with to detect
        a move. That's the raw value of the parent link, not necessarily the
        parent's primary key (``to_field``).
        """
        node._mptt_meta.update_mptt_cached_fields(node, [self.parent_attr])

    @delegate_manager
    def root_node(self, tree_id: int):
        """
        Returns the root node of the tree with the given id.
        """
        return self._mptt_filter(tree_id=tree_id, parent=None).get()

    @delegate_manager
    def root_nodes(self):
        """
        Creates a ``QuerySet`` containing root nodes.
        """
        return self._tree_ordered(self._mptt_filter(parent=None))

    def _tree_ordered(self, queryset):
        """
        Returns ``queryset`` in tree order, unless it is ordered already.

        ``get_queryset()`` orders by tree, but an override that doesn't call
        ``super()`` loses that, and the "tree order" methods would return
        database order (often pk order). An ordering the manager or
        ``Meta.ordering`` chose on purpose is kept, so this doesn't change
        behaviour for projects that sort their trees differently.
        """
        if queryset.ordered:
            return queryset
        return queryset.order_by(self.tree_id_attr, self.left_attr)

    def _find_out_rebuild_fields(self):
        """
        Due to the behavior of the metaclass, it is not possible
        to find out the fields in the __init__ correctly.
        """
        lookups = self._translate_lookups(
            left="left", right="right", level="level", tree_id="tree_id"
        )
        self._rebuild_fields = {value: key for key, value in lookups.items()}

    def _get_parents(self, **filters):
        opts = self.model._mptt_meta
        qs = self._mptt_filter(parent=None, **filters)
        if opts.order_insertion_by:
            qs = qs.order_by(*opts.order_insertion_by_ordering(self.model))
        return list(qs.only("pk", *self._rebuild_fields.values()))

    def _get_children(self, **filters):
        opts = self.model._mptt_meta
        qs = self._mptt_filter(parent__isnull=False, **filters)
        if opts.order_insertion_by:
            qs = qs.order_by(*opts.order_insertion_by_ordering(self.model))

        children = defaultdict(list)
        for child in qs.select_related(opts.parent_attr):
            children[getattr(child, opts.parent_attr).pk].append(child)
        return children

    @unfiltered_manager
    def rebuild(self, batch_size: int = 1000, tree_id: int | None = None) -> None:
        """
        Rebuilds all trees in the database table, or only the tree
        ``tree_id``, using `parent` link.
        """
        # No other filters: nodes they leave out would keep their old place,
        # in a tree or with a tree id which is given to other nodes here.
        filters = {} if tree_id is None else {"tree_id": tree_id}
        self._find_out_rebuild_fields()

        parents = self._get_parents(**filters)
        if tree_id is None:
            tree_id = 1
        elif len(parents) > 1:
            # The second one would get the id of the next tree.
            raise RuntimeError(
                "More than one root node with tree_id %d. That's invalid,"
                " do a full rebuild." % tree_id
            )
        children = self._get_children(**filters)

        nodes_to_update = []
        for index, parent in enumerate(parents):
            self._rebuild_helper(
                node=parent,
                left=1,
                tree_id=tree_id + index,
                children=children,
                nodes_to_update=nodes_to_update,
                level=0,
            )
        self.bulk_update(
            nodes_to_update,
            self._rebuild_fields.values(),
            batch_size=batch_size,
        )

    rebuild.alters_data = True

    def _rebuild_helper(self, node, left, tree_id, children, nodes_to_update, level):
        right = left + 1

        for child in children[node.pk]:
            right = self._rebuild_helper(
                node=child,
                left=right,
                tree_id=tree_id,
                children=children,
                nodes_to_update=nodes_to_update,
                level=level + 1,
            )

        values = {"left": left, "right": right, "level": level, "tree_id": tree_id}
        # bulk_update() is slow per row, leave out nodes which are correct already.
        if any(
            getattr(node, self._rebuild_fields[key]) != value
            for key, value in values.items()
        ):
            self._set_tree_position(node, **values)
            nodes_to_update.append(node)

        return right + 1

    @unfiltered_manager
    def partial_rebuild(self, tree_id: int, batch_size: int = 1000) -> None:
        """
        Partially rebuilds a tree i.e. It rebuilds only the tree with given
        ``tree_id`` in database table using ``parent`` link.
        """
        # The tree may be gone at the end of delay_mptt_updates().
        if self._mptt_filter(parent=None, tree_id=tree_id).exists():
            self.rebuild(batch_size=batch_size, tree_id=tree_id)

    @unfiltered_manager
    def check_tree(self, tree_id: int | None = None) -> list[str]:
        """
        Checks the stored tree fields against the parent links, without
        changing anything. Returns one message per broken tree, describing
        its first problem; an empty list means every node of the table (or
        of the tree ``tree_id``) is consistent. ``rebuild()`` repairs broken
        trees.

        Not checked: sibling order against ``order_insertion_by`` and gaps
        between tree ids, neither breaks the tree.
        """
        parent_field = self.model._meta.get_field(self.parent_attr)
        qs = self.all() if tree_id is None else self._mptt_filter(tree_id=tree_id)
        # The parent link holds the parent's to_field value, usually its pk.
        rows = qs.order_by(self.tree_id_attr, self.left_attr).values_list(
            self.tree_id_attr,
            "pk",
            parent_field.target_field.attname,
            self.parent_attr,
            self.left_attr,
            self.right_attr,
            self.level_attr,
        )
        problems = []
        # Parent links are only compared, never followed: every row is read
        # exactly once, in left order, so cycles or dangling links can't make
        # the walk loop or skip rows. After the first problem the rest of
        # the tree is off as well, so only that one is reported.
        for tree, tree_rows in groupby(rows.iterator(), key=lambda row: row[0]):
            # Fetched before the recursion, so a too deep tree only hits the
            # recursion limit in _check_subtree(), not inside the database
            # cursor.
            tree_rows = iter([row[1:] for row in tree_rows])
            try:
                _, row = self._check_subtree(tree_rows, next(tree_rows), None, 0, 1)
                if row:
                    # Not inside the root's range.
                    raise _TreeError(f"node {row[0]}: second root")
            except _TreeError as e:
                problems.append(f"tree {tree}: {e}")
            except RecursionError:
                problems.append(f"tree {tree}: too deep to check")
        return problems

    def _check_subtree(self, rows, row, parent, level, left):
        """
        Checks the subtree starting at ``row``, whose parent link must be
        ``parent`` and whose left and level values must be ``left`` and
        ``level``. ``rows`` yields the rows after it in left order. Returns
        the subtree's right value and the first row after the subtree.
        """
        pk, key, row_parent, row_left, row_right, row_level = row
        _expect(pk, self.parent_attr, row_parent, parent)
        _expect(pk, self.left_attr, row_left, left)
        _expect(pk, self.level_attr, row_level, level)
        right = row_left + 1
        row = next(rows, None)
        while row and row[3] < row_right:  # left inside this node: a child
            right, row = self._check_subtree(rows, row, key, level + 1, right)
            right += 1
        # A child reaching beyond this node fails here, too.
        _expect(pk, self.right_attr, row_right, right)
        return row_right, row

    @unfiltered_manager
    def build_tree_nodes(
        self,
        data: dict[str, Any],
        target: MPTTModel | None = None,
        position: Position = "last-child",
    ) -> list[Any]:
        """
        Load a tree from a nested dictionary for bulk insert, returning an
        array of records. Use to efficiently insert many nodes within a tree
        without an expensive `rebuild`.

        ::

            records = MyModel.objects.build_tree_nodes({
                'id': 7,
                'name': 'parent',
                'children': [
                    {
                        'id': 8,
                        'parent_id': 7,
                        'name': 'child',
                        'children': [
                            {
                                'id': 9,
                                'parent_id': 8,
                                'name': 'grandchild',
                            }
                        ]
                    }
                ]
            })
            MyModel.objects.bulk_create(records)

        ``target`` and ``position`` work like in ``insert_node()``; with a
        root node as target and ``left`` or ``right`` the records form a new
        tree next to the target's. The top record's parent is set from
        ``target`` and ``position`` unless ``data`` gives one; the parents of
        the other records must be in ``data``.
        """
        _check_position(position)
        opts = self.model._mptt_meta
        if target and target.is_root_node() and position in ("left", "right"):
            # A sibling of a root node is a new tree next to the target's.
            tree_id = getattr(target, opts.tree_id_attr)
            if position == "right":
                tree_id += 1
            self._create_tree_space(tree_id - 1)
            target = None
            cursor = 1
            level = 0
        elif target:
            tree_id = getattr(target, opts.tree_id_attr)
            if position in ("left", "right"):
                level = getattr(target, opts.level_attr)
                if position == "left":
                    cursor = getattr(target, opts.left_attr)
                else:
                    cursor = getattr(target, opts.right_attr) + 1
            else:
                level = getattr(target, opts.level_attr) + 1
                if position == "first-child":
                    cursor = getattr(target, opts.left_attr) + 1
                else:
                    cursor = getattr(target, opts.right_attr)
        else:
            tree_id = self._get_next_tree_id()
            cursor = 1
            level = 0

        stack = []

        def treeify(data, cursor=1, level=0):
            data = dict(data)
            children = data.pop("children", [])
            node = self.model(**data)
            stack.append(node)
            self._set_tree_position(node, left=cursor, level=level, tree_id=tree_id)
            for child in children:
                cursor = treeify(child, cursor=cursor + 1, level=level + 1)
            cursor += 1
            self._set_tree_position(node, right=cursor)
            return cursor

        treeify(data, cursor=cursor, level=level)

        if target:
            # The positions computed above put the top record below the
            # target (or next to it); its parent link must say the same, or
            # the tree is broken after bulk_create().
            parent_field = self.model._meta.get_field(opts.parent_attr)
            top = stack[0]
            if getattr(top, parent_field.attname) is None:
                if position in ("left", "right"):
                    parent = getattr(target, parent_field.attname)
                else:
                    parent = getattr(target, parent_field.target_field.attname)
                setattr(top, parent_field.attname, parent)
            self._create_space(2 * len(stack), cursor - 1, tree_id)

        return stack

    def _post_insert_update_cached_parent_right(self, instance, right_shift, node):
        """
        Updates the right values of the ancestors of ``node`` in memory, as far
        as they are loaded, starting with ``instance``. Never raises: these
        instances may be outdated, deleted or have an unsaved parent, even in a
        cycle, which doesn't make the write invalid. Whether a move is valid is
        decided by the stored tree.
        """
        # By identity: deleted instances can't be hashed, and several
        # instances of the same node have to be updated each. Not node itself,
        # an outdated ancestor may still have it as a parent: its position is
        # already right.
        seen = {id(node)}
        while instance is not None and id(instance) not in seen:
            seen.add(id(instance))
            right = getattr(instance, self.right_attr)
            if right is not None:
                self._set_tree_position(instance, right=right + right_shift)
            instance = cached_field_value(instance, self.parent_attr)

    def _calculate_inter_tree_move_values(self, node, target, position):
        """
        Calculates values required when moving ``node`` relative to
        ``target`` as specified by ``position``.
        """
        left = getattr(node, self.left_attr)
        level = getattr(node, self.level_attr)
        target_left = getattr(target, self.left_attr)
        target_right = getattr(target, self.right_attr)
        target_level = getattr(target, self.level_attr)

        if position == "last-child" or position == "first-child":
            space_target = target_right - 1 if position == "last-child" else target_left
            level_change = level - target_level - 1
            parent = target
        else:
            space_target = target_left - 1 if position == "left" else target_right
            level_change = level - target_level
            parent = getattr(target, self.parent_attr)

        left_right_change = left - space_target - 1

        right_shift = 0
        if parent:
            right_shift = 2 * (node.get_descendant_count() + 1)

        return space_target, level_change, left_right_change, parent, right_shift

    def _close_gap(self, size, target, tree_id):
        """
        Closes a gap of a certain ``size`` after the given ``target``
        point in the tree identified by ``tree_id``.
        """
        self._manage_space(-size, target, tree_id)

    def _create_space(self, size, target, tree_id):
        """
        Creates a space of a certain ``size`` after the given ``target``
        point in the tree identified by ``tree_id``.
        """
        self._manage_space(size, target, tree_id)

    @unfiltered_manager
    def _create_tree_space(self, target_tree_id, num_trees=1):
        """
        Creates space for a new tree by incrementing all tree ids
        greater than ``target_tree_id``.
        """
        qs = self._mptt_filter(tree_id__gt=target_tree_id)
        self._mptt_update(qs, tree_id=F(self.tree_id_attr) + num_trees)
        self.tree_model._mptt_track_tree_insertions(target_tree_id + 1, num_trees)

    @unfiltered_manager
    def _get_next_tree_id(self):
        """
        Determines the next largest unused tree id for the tree managed
        by this manager.
        """
        max_tree_id = next(iter(self.aggregate(Max(self.tree_id_attr)).values()))
        max_tree_id = max_tree_id or 0
        return max_tree_id + 1

    def _inter_tree_move_and_close_gap(
        self, node, level_change, left_right_change, new_tree_id
    ):
        """
        Removes ``node`` from its current tree, with the given set of
        changes being applied to ``node`` and its descendants, closing
        the gap left by moving ``node`` as it does so.
        """
        left = getattr(node, self.left_attr)
        right = getattr(node, self.right_attr)
        self._execute_tree_sql(
            """
            UPDATE {table}
            SET {level} = CASE
                    WHEN {left} >= %(node_left)s AND {left} <= %(node_right)s
                        THEN {level} - %(level_change)s
                    ELSE {level} END,
                {tree_id} = CASE
                    WHEN {left} >= %(node_left)s AND {left} <= %(node_right)s
                        THEN %(new_tree_id)s
                    ELSE {tree_id} END,
                {left} = CASE
                    WHEN {left} >= %(node_left)s AND {left} <= %(node_right)s
                        THEN {left} - %(left_right_change)s
                    WHEN {left} > %(gap_target_left)s
                        THEN {left} - %(gap_size)s
                    ELSE {left} END,
                {right} = CASE
                    WHEN {right} >= %(node_left)s AND {right} <= %(node_right)s
                        THEN {right} - %(left_right_change)s
                    WHEN {right} > %(gap_target_left)s
                        THEN {right} - %(gap_size)s
                    ELSE {right} END
            WHERE {tree_id} = %(node_tree_id)s""",
            {
                "node_left": left,
                "node_right": right,
                "node_tree_id": getattr(node, self.tree_id_attr),
                "level_change": level_change,
                "left_right_change": left_right_change,
                "new_tree_id": new_tree_id,
                "gap_target_left": left - 1,
                "gap_size": right - left + 1,
            },
            instance=node,
        )

    def _make_child_root_node(self, node, new_tree_id=None):
        """
        Removes ``node`` from its tree, making it the root node of a new
        tree.

        If ``new_tree_id`` is not specified a new tree id will be
        generated.

        ``node`` will be modified to reflect its new tree state in the
        database.
        """
        left = getattr(node, self.left_attr)
        right = getattr(node, self.right_attr)
        level = getattr(node, self.level_attr)
        if not new_tree_id:
            new_tree_id = self._get_next_tree_id()
        left_right_change = left - 1

        self._inter_tree_move_and_close_gap(node, level, left_right_change, new_tree_id)

        # Update the node to be consistent with the updated
        # tree in the database.
        self._set_tree_position(
            node,
            left=left - left_right_change,
            right=right - left_right_change,
            level=0,
            tree_id=new_tree_id,
            parent=None,
        )
        self._sync_cached_parent(node)

    def _make_sibling_of_root_node(self, node, target, position):
        """
        Moves ``node``, making it a sibling of the given ``target`` root
        node as specified by ``position``.

        ``node`` will be modified to reflect its new tree state in the
        database.

        Since we use tree ids to reduce the number of rows affected by
        tree management during insertion and deletion, root nodes are not
        true siblings; thus, making an item a sibling of a root node is
        a special case which involves shuffling tree ids around.
        """
        if node == target:
            raise InvalidMove(_("A node may not be made a sibling of itself."))

        tree_id = getattr(node, self.tree_id_attr)
        target_tree_id = getattr(target, self.tree_id_attr)

        if node.is_child_node():
            if position == "left":
                space_target = target_tree_id - 1
                new_tree_id = target_tree_id
            else:
                space_target = target_tree_id
                new_tree_id = target_tree_id + 1

            self._create_tree_space(space_target)
            if tree_id > space_target:
                # The node's tree id has been incremented in the
                # database - this change must be reflected in the node
                # object for the method call below to operate on the
                # correct tree.
                self._set_tree_position(node, tree_id=tree_id + 1)
            self._make_child_root_node(node, new_tree_id)
        else:
            if position == "left":
                if target_tree_id > tree_id:
                    left_sibling = target._get_sibling(False, manager=self)
                    if node == left_sibling:
                        return
                    new_tree_id = getattr(left_sibling, self.tree_id_attr)
                    lower_bound, upper_bound = tree_id, new_tree_id
                    shift = -1
                else:
                    new_tree_id = target_tree_id
                    lower_bound, upper_bound = new_tree_id, tree_id
                    shift = 1
            else:
                if target_tree_id > tree_id:
                    new_tree_id = target_tree_id
                    lower_bound, upper_bound = tree_id, target_tree_id
                    shift = -1
                else:
                    right_sibling = target._get_sibling(True, manager=self)
                    if node == right_sibling:
                        return
                    new_tree_id = getattr(right_sibling, self.tree_id_attr)
                    lower_bound, upper_bound = new_tree_id, tree_id
                    shift = 1

            self._execute_tree_sql(
                """
                UPDATE {table}
                SET {tree_id} = CASE
                    WHEN {tree_id} = %(node_tree_id)s
                        THEN %(new_tree_id)s
                    ELSE {tree_id} + %(shift)s END
                WHERE {tree_id} >= %(lower_bound)s
                  AND {tree_id} <= %(upper_bound)s""",
                {
                    "node_tree_id": tree_id,
                    "new_tree_id": new_tree_id,
                    "shift": shift,
                    "lower_bound": lower_bound,
                    "upper_bound": upper_bound,
                },
                instance=node,
            )
            self._set_tree_position(node, tree_id=new_tree_id)

    def _manage_space(self, size, target, tree_id):
        """
        Manages spaces in the tree identified by ``tree_id`` by changing
        the values of the left and right columns by ``size`` after the
        given ``target`` point.
        """
        if self.tree_model._mptt_is_tracking:
            self.tree_model._mptt_track_tree_modified(tree_id)
        else:
            self._execute_tree_sql(
                """
                UPDATE {table}
                SET {left} = CASE
                        WHEN {left} > %(target)s
                            THEN {left} + %(size)s
                        ELSE {left} END,
                    {right} = CASE
                        WHEN {right} > %(target)s
                            THEN {right} + %(size)s
                        ELSE {right} END
                WHERE {tree_id} = %(space_tree_id)s
                  AND ({left} > %(target)s OR {right} > %(target)s)""",
                {"target": target, "size": size, "space_tree_id": tree_id},
            )

    def _move_child_node(self, node, target, position):
        """
        Calls the appropriate method to move child node ``node``
        relative to the given ``target`` node as specified by
        ``position``.
        """
        tree_id = getattr(node, self.tree_id_attr)
        target_tree_id = getattr(target, self.tree_id_attr)

        if tree_id == target_tree_id:
            self._move_child_within_tree(node, target, position)
        else:
            self._move_child_to_new_tree(node, target, position)

    def _move_child_to_new_tree(self, node, target, position):
        """
        Moves child node ``node`` to a different tree, inserting it
        relative to the given ``target`` node in the new tree as
        specified by ``position``.

        ``node`` will be modified to reflect its new tree state in the
        database.
        """
        left = getattr(node, self.left_attr)
        right = getattr(node, self.right_attr)
        level = getattr(node, self.level_attr)
        new_tree_id = getattr(target, self.tree_id_attr)

        (
            space_target,
            level_change,
            left_right_change,
            parent,
            _new_parent_right,
        ) = self._calculate_inter_tree_move_values(node, target, position)

        tree_width = right - left + 1

        # Make space for the subtree which will be moved
        self._create_space(tree_width, space_target, new_tree_id)
        # Move the subtree
        self._inter_tree_move_and_close_gap(
            node, level_change, left_right_change, new_tree_id
        )

        # Update the node to be consistent with the updated
        # tree in the database.
        self._set_tree_position(
            node,
            left=left - left_right_change,
            right=right - left_right_change,
            level=level - level_change,
            tree_id=new_tree_id,
            parent=parent,
        )

        self._sync_cached_parent(node)

    def _move_child_within_tree(self, node, target, position):
        """
        Moves child node ``node`` within its current tree relative to
        the given ``target`` node as specified by ``position``.

        ``node`` will be modified to reflect its new tree state in the
        database.
        """
        left = getattr(node, self.left_attr)
        right = getattr(node, self.right_attr)
        level = getattr(node, self.level_attr)
        width = right - left + 1
        tree_id = getattr(node, self.tree_id_attr)
        target_left = getattr(target, self.left_attr)
        target_right = getattr(target, self.right_attr)
        target_level = getattr(target, self.level_attr)

        if position == "last-child" or position == "first-child":
            if node == target:
                raise InvalidMove(_("A node may not be made a child of itself."))
            elif left < target_left < right:
                raise InvalidMove(
                    _("A node may not be made a child of any of its descendants.")
                )
            if position == "last-child":
                if target_right > right:
                    new_left = target_right - width
                    new_right = target_right - 1
                else:
                    new_left = target_right
                    new_right = target_right + width - 1
            else:
                if target_left > left:
                    new_left = target_left - width + 1
                    new_right = target_left
                else:
                    new_left = target_left + 1
                    new_right = target_left + width
            level_change = level - target_level - 1
            parent = target
        else:
            if node == target:
                raise InvalidMove(_("A node may not be made a sibling of itself."))
            elif left < target_left < right:
                raise InvalidMove(
                    _("A node may not be made a sibling of any of its descendants.")
                )
            if position == "left":
                if target_left > left:
                    new_left = target_left - width
                    new_right = target_left - 1
                else:
                    new_left = target_left
                    new_right = target_left + width - 1
            else:
                if target_right > right:
                    new_left = target_right - width + 1
                    new_right = target_right
                else:
                    new_left = target_right + 1
                    new_right = target_right + width
            level_change = level - target_level
            parent = getattr(target, self.parent_attr)

        left_boundary = min(left, new_left)
        right_boundary = max(right, new_right)
        left_right_change = new_left - left
        gap_size = width
        if left_right_change > 0:
            gap_size = -gap_size

        # The level update must come before the left update to keep
        # MySQL happy - left seems to refer to the updated value
        # immediately after its update has been specified in the query
        # with MySQL, but not with SQLite or Postgres.
        self._execute_tree_sql(
            """
            UPDATE {table}
            SET {level} = CASE
                    WHEN {left} >= %(node_left)s AND {left} <= %(node_right)s
                      THEN {level} - %(level_change)s
                    ELSE {level} END,
                {left} = CASE
                    WHEN {left} >= %(node_left)s AND {left} <= %(node_right)s
                      THEN {left} + %(left_right_change)s
                    WHEN {left} >= %(left_boundary)s AND {left} <= %(right_boundary)s
                      THEN {left} + %(gap_size)s
                    ELSE {left} END,
                {right} = CASE
                    WHEN {right} >= %(node_left)s AND {right} <= %(node_right)s
                      THEN {right} + %(left_right_change)s
                    WHEN {right} >= %(left_boundary)s AND {right} <= %(right_boundary)s
                      THEN {right} + %(gap_size)s
                    ELSE {right} END
            WHERE {tree_id} = %(node_tree_id)s""",
            {
                "node_left": left,
                "node_right": right,
                "node_tree_id": tree_id,
                "level_change": level_change,
                "left_right_change": left_right_change,
                "left_boundary": left_boundary,
                "right_boundary": right_boundary,
                "gap_size": gap_size,
            },
            instance=node,
        )

        # Update the node to be consistent with the updated
        # tree in the database.
        self._set_tree_position(
            node,
            left=new_left,
            right=new_right,
            level=level - level_change,
            parent=parent,
        )
        self._sync_cached_parent(node)

    def _move_root_node(self, node, target, position):
        """
        Moves root node``node`` to a different tree, inserting it
        relative to the given ``target`` node as specified by
        ``position``.

        ``node`` will be modified to reflect its new tree state in the
        database.
        """
        left = getattr(node, self.left_attr)
        right = getattr(node, self.right_attr)
        level = getattr(node, self.level_attr)
        tree_id = getattr(node, self.tree_id_attr)
        new_tree_id = getattr(target, self.tree_id_attr)
        width = right - left + 1

        if node == target:
            raise InvalidMove(_("A node may not be made a child of itself."))
        elif tree_id == new_tree_id:
            raise InvalidMove(
                _("A node may not be made a child of any of its descendants.")
            )

        (
            space_target,
            level_change,
            left_right_change,
            parent,
            _right_shift,
        ) = self._calculate_inter_tree_move_values(node, target, position)

        # Create space for the tree which will be inserted
        self._create_space(width, space_target, new_tree_id)

        # Move the root node, making it a child node
        self._execute_tree_sql(
            """
            UPDATE {table}
            SET {level} = {level} - %(level_change)s,
                {left} = {left} - %(left_right_change)s,
                {right} = {right} - %(left_right_change)s,
                {tree_id} = %(new_tree_id)s
            WHERE {left} >= %(node_left)s AND {left} <= %(node_right)s
              AND {tree_id} = %(node_tree_id)s""",
            {
                "node_left": left,
                "node_right": right,
                "node_tree_id": tree_id,
                "level_change": level_change,
                "left_right_change": left_right_change,
                "new_tree_id": new_tree_id,
            },
            instance=node,
        )

        # Update the former root node to be consistent with the updated
        # tree in the database.
        self._set_tree_position(
            node,
            left=left - left_right_change,
            right=right - left_right_change,
            level=level - level_change,
            tree_id=new_tree_id,
            parent=parent,
        )
        self._sync_cached_parent(node)
