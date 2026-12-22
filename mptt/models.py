from __future__ import annotations

import contextlib
import copy
import inspect
import operator
import os
import sys
import threading
from functools import reduce, wraps
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core import checks
from django.db import models, router, transaction
from django.db.backends.utils import truncate_name
from django.db.models import F
from django.db.models.base import ModelBase
from django.db.models.query import Q
from django.db.models.query_utils import DeferredAttribute
from django.utils.translation import gettext as _

from mptt.compat import cached_field_value
from mptt.fields import TreeForeignKey, TreeManyToManyField, TreeOneToOneField
from mptt.managers import Position, TreeManager, _Method
from mptt.signals import node_moved
from mptt.utils import _get_tree_model


if TYPE_CHECKING:
    from typing import Generic

    from typing_extensions import Self, TypeVar

    # The queryset class of the model's manager, see MPTTModel.
    _QuerySet = TypeVar("_QuerySet", bound=models.QuerySet, default=Any)

    class _TypedModel(models.Model, Generic[_QuerySet]):
        class Meta:
            abstract = True

else:
    _QuerySet = None

    class _TypedModel:
        """
        ``_TypedModel[...]`` is just Django's model. Not ``typing.Generic``: Django
        would add that to the bases of the user's models in migrations.
        """

        def __class_getitem__(cls, queryset_class):
            return models.Model


__all__ = (
    "MPTTModel",
    "MPTTModelBase",
    "MPTTOptions",
    "TreeForeignKey",
    "TreeManager",
    "TreeManyToManyField",
    "TreeOneToOneField",
)


class _classproperty:
    """
    A read-only property whose getter gets the class, so it works on the
    class and on instances alike.

    ``__set__`` makes it a data descriptor: assigning on an instance raises
    instead of creating an instance attribute that would shadow the getter.
    Assigning on the class replaces the descriptor, a descriptor can't
    prevent that; the flags have their own setter classmethods.
    """

    def __init__(self, getter):
        self.fget = getter

    def __get__(self, instance, owner):
        return self.fget(owner)

    def __set__(self, instance, value):
        raise AttributeError("This classproperty is read only")


class MPTTOptions:
    """
    Options class for MPTT models. Use this as an inner class called ``MPTTMeta``::

        class MyModel(MPTTModel):
            class MPTTMeta:
                order_insertion_by = ['name']
                parent_attr = 'myparent'
    """

    order_insertion_by = []
    left_attr = "lft"
    right_attr = "rght"
    tree_id_attr = "tree_id"
    level_attr = "level"
    parent_attr = "parent"

    def __init__(self, opts=None, **kwargs):
        # Override defaults with options provided
        opts = list(opts.__dict__.items()) if opts else []
        opts.extend(list(kwargs.items()))

        if "tree_manager_attr" in [opt[0] for opt in opts]:
            raise ValueError(
                "`tree_manager_attr` has been removed; you should instantiate"
                " a TreeManager as a normal manager on your model instead."
            )

        for key, value in opts:
            if key[:2] == "__":
                continue
            setattr(self, key, value)

        # Normalize order_insertion_by to a list
        if isinstance(self.order_insertion_by, str):
            self.order_insertion_by = [self.order_insertion_by]
        elif isinstance(self.order_insertion_by, tuple):
            self.order_insertion_by = list(self.order_insertion_by)
        elif self.order_insertion_by is None:
            self.order_insertion_by = []

    def __iter__(self):
        return ((k, v) for k, v in self.__dict__.items() if k[0] != "_")

    @property
    def tree_fields(self):
        """
        The names of the four tree fields. The order is the order in which
        the metaclass adds them to models, keep it stable for migrations.
        """
        return (self.left_attr, self.right_attr, self.tree_id_attr, self.level_attr)

    def order_insertion_by_ordering(self, model):
        """
        ``order_insertion_by`` for ``order_by()``. NULL is the smallest value,
        as in ``insertion_target_filters()``: first in ascending, last in
        descending order. SQLite and MySQL sort it like that anyway,
        PostgreSQL and Oracle as the largest value. Only nullable fields get
        the explicit placement, an index on the field may not serve it.
        """
        ordering = []
        for name in self.order_insertion_by:
            field_name = name.removeprefix("-")
            if not model._meta.get_field(field_name).null:
                ordering.append(name)
            elif name.startswith("-"):
                ordering.append(F(field_name).desc(nulls_last=True))
            else:
                ordering.append(F(field_name).asc(nulls_first=True))
        return ordering

    # Helper methods for accessing tree attributes on models.
    def get_raw_field_value(self, instance, field_name):
        """
        Gets the value of the given fieldname for the instance.
        This is not the same as getattr().
        This function will return IDs for foreignkeys etc, rather than doing
        a database query.
        """
        field = instance._meta.get_field(field_name)
        return field.value_from_object(instance)

    def set_raw_field_value(self, instance, field_name, value):
        """
        Sets the value of the given fieldname for the instance.
        This is not the same as setattr().
        This function requires an ID for a foreignkey (etc) rather than an instance.
        """
        field = instance._meta.get_field(field_name)
        setattr(instance, field.attname, value)

    def update_mptt_cached_fields(self, instance, fields=None):
        """
        Caches (in an instance._mptt_cached_fields dict) the original values of:
         - parent pk
         - fields specified in order_insertion_by

        These are used in save() to determine if the relevant fields have changed,
        so that the MPTT fields need to be updated.

        With ``fields`` (names or attnames) only the values of these are updated.
        """
        # The dict doesn't exist yet if a post_init handler loads a deferred field.
        if fields is None or not hasattr(instance, "_mptt_cached_fields"):
            instance._mptt_cached_fields = {}
        field_names = {self.parent_attr}
        if self.order_insertion_by:
            for f in self.order_insertion_by:
                if f[0] == "-":
                    f = f[1:]
                field_names.add(f)
        deferred_fields = instance.get_deferred_fields()
        for field_name in field_names:
            field = instance._meta.get_field(field_name)
            if fields is not None and {field.name, field.attname}.isdisjoint(fields):
                continue
            if field.attname in deferred_fields:
                # deferred attribute (i.e. via .only() or .defer())
                # It'd be silly to cache this (that'd do a database query)
                # Instead, we mark it as a deferred attribute here, then
                # assume it hasn't changed during save(), unless it's no
                # longer deferred.
                instance._mptt_cached_fields[field_name] = DeferredAttribute
                continue
            instance._mptt_cached_fields[field_name] = self.get_raw_field_value(
                instance, field_name
            )

    def insertion_target_filters(self, instance, order_insertion_by):
        """
        Creates a filter which matches suitable right siblings for ``node``,
        where insertion should maintain ordering according to the list of
        fields in ``order_insertion_by``.

        For example, given an ``order_insertion_by`` of
        ``['field1', 'field2', 'field3']``, the resulting filter should
        correspond to the following SQL::

           field1 > %s
           OR (field1 = %s AND field2 > %s)
           OR (field1 = %s AND field2 = %s AND field3 > %s)

        """
        fields = []
        filters = []
        for field_name in order_insertion_by:
            descending = field_name[0] == "-"
            field_name = field_name.removeprefix("-")
            field = instance._meta.get_field(field_name)
            value = getattr(instance, field_name)
            if value is None:
                # node isn't saved yet. get the insertion value from pre_save.
                value = field.pre_save(instance, True)

            # NULL is the smallest value (order_insertion_by_ordering()), but
            # SQL comparisons with it never match: use __isnull.
            if value is None:
                # Ascending, all values are larger. Descending, none is
                # smaller, the node goes after other NULLs like after other
                # equal values.
                q = Q(pk__in=[]) if descending else Q(**{field_name + "__isnull": False})
                equal = Q(**{field_name + "__isnull": True})
            else:
                q = Q(**{field_name + ("__lt" if descending else "__gt"): value})
                if descending and field.null:
                    q |= Q(**{field_name + "__isnull": True})
                equal = Q(**{field_name: value})

            filters.append(reduce(operator.and_, [*fields, q]))
            fields.append(equal)
        return reduce(operator.or_, filters)

    def get_ordered_insertion_target(self, node, parent):
        """
        Attempts to retrieve a suitable right sibling for ``node``
        underneath ``parent`` (which may be ``None`` in the case of root
        nodes) so that ordering by the fields specified by the node's class'
        ``order_insertion_by`` option is maintained.

        Returns ``None`` if no suitable sibling can be found.
        """
        right_sibling = None
        # The parent instance's left and right values may be stale (children
        # added through another instance), so always ask the database.
        if self.order_insertion_by:
            opts = node._mptt_meta
            filters = self.insertion_target_filters(node, opts.order_insertion_by)
            order_by = opts.order_insertion_by_ordering(node.__class__)
            if parent:
                filters = filters & Q(**{opts.parent_attr: parent})
                # Fall back on tree ordering if multiple child nodes have
                # the same values.
                order_by.append(opts.left_attr)
            else:
                filters = filters & Q(**{opts.parent_attr: None})
                # Fall back on tree id ordering if multiple root nodes have
                # the same values.
                order_by.append(opts.tree_id_attr)
            # Siblings hidden by a filtering manager matter for the position.
            manager = node.__class__._tree_manager
            manager = manager._unfiltered_manager or manager
            queryset = (
                manager.db_manager(node._state.db).filter(filters).order_by(*order_by)
            )
            if node.pk:
                queryset = queryset.exclude(pk=node.pk)
            try:
                right_sibling = queryset[:1][0]
            except IndexError:
                # No suitable right sibling could be found
                pass
        return right_sibling


def _defining_mptt_model():
    """
    Whether ``MPTTModel`` itself is being created right now: the metaclass
    runs for it before the module-level name exists.
    """
    return "MPTTModel" not in globals()


class MPTTModelBase(ModelBase):
    """
    Metaclass for MPTT models
    """

    def __new__(meta, class_name, bases, class_dict):
        """
        Create subclasses of MPTTModel. This:
         - adds the MPTT fields to the class
         - adds a TreeManager to the model
        """
        is_MPTTModel = _defining_mptt_model()

        MPTTMeta = class_dict.pop("MPTTMeta", None)
        if not MPTTMeta:

            class MPTTMeta:
                pass

        initial_options = frozenset(dir(MPTTMeta))

        # extend MPTTMeta from base classes
        for base in bases:
            if hasattr(base, "_mptt_meta"):
                for name, value in base._mptt_meta:
                    if name not in initial_options:
                        setattr(MPTTMeta, name, value)

        class_dict["_mptt_meta"] = MPTTOptions(MPTTMeta)
        super_new = super().__new__
        cls = super_new(meta, class_name, bases, class_dict)
        cls = meta.register(cls)

        # see error cases in TreeManager.disable_mptt_updates for the reasoning here.
        cls._mptt_tracking_base = None
        if is_MPTTModel:
            bases = [cls]
        else:
            bases = [base for base in cls.mro() if issubclass(base, MPTTModel)]
        for base in bases:
            if (
                not (base._meta.abstract or base._meta.proxy)
                and base._tree_manager.tree_model is base
            ):
                cls._mptt_tracking_base = base
                break
        if cls is cls._mptt_tracking_base:
            cls._threadlocal = threading.local()
            # set on first access (to make threading errors more obvious):
            #    cls._threadlocal.mptt_delayed_tree_changes = None

        return cls

    @classmethod
    def register(meta, cls, **kwargs):
        """
        For the weird cases when you need to add tree-ness to an *existing*
        class. For other cases you should subclass MPTTModel instead of calling this.
        """

        if not issubclass(cls, models.Model):
            raise ValueError(  # noqa: TRY004
                _("register() expects a Django model class argument")
            )

        if not hasattr(cls, "_mptt_meta"):
            cls._mptt_meta = MPTTOptions(**kwargs)

        abstract = getattr(cls._meta, "abstract", False)

        # Nothing to do for MPTTModel itself, only for subclasses (otherwise
        # customized field names would be added twice).
        if not _defining_mptt_model():
            if not issubclass(cls, MPTTModel):
                bases = list(cls.__bases__)

                # strip out bases that are strict superclasses of MPTTModel.
                # (i.e. Model, object)
                # this helps linearize the type hierarchy if possible
                for i in range(len(bases) - 1, -1, -1):
                    if issubclass(MPTTModel, bases[i]):
                        del bases[i]

                bases.insert(0, MPTTModel)
                cls.__bases__ = tuple(bases)

            is_cls_tree_model = _get_tree_model(cls) is cls

            if is_cls_tree_model:
                # HACK: _meta.get_field() doesn't work before AppCache.ready in Django>=1.8
                # ( see https://code.djangoproject.com/ticket/24231 )
                # So the only way to get existing fields is using local_fields on all superclasses.
                existing_field_names = set()
                for base in cls.mro():
                    if hasattr(base, "_meta"):
                        existing_field_names.update(
                            [f.name for f in base._meta.local_fields]
                        )

                mptt_meta = cls._mptt_meta
                indexed_attrs = (mptt_meta.tree_id_attr,)
                for field_name in mptt_meta.tree_fields:
                    if field_name not in existing_field_names:
                        field = models.PositiveIntegerField(
                            db_index=field_name in indexed_attrs, editable=False
                        )
                        field.contribute_to_class(cls, field_name)

                index_fields = (
                    cls._mptt_meta.tree_id_attr,
                    cls._mptt_meta.left_attr,
                )
                for index in cls._meta.indexes:
                    if tuple(index.fields) == index_fields:
                        break
                else:
                    cls._meta.indexes.append(
                        models.Index(
                            fields=index_fields,
                            name=truncate_name(
                                f"{cls._meta.app_label}_{cls._meta.model_name}_"
                                f"{cls._mptt_meta.tree_id_attr}_{cls._mptt_meta.left_attr}_idx",
                                models.Index.max_name_length,
                            ),
                        )
                    )

            # Add a tree manager, if there isn't one already
            if not abstract:
                # make sure we have a tree manager somewhere
                tree_manager = None
                # Use the default manager defined on the class if any
                if cls._default_manager and isinstance(
                    cls._default_manager, TreeManager
                ):
                    tree_manager = cls._default_manager
                else:
                    for cls_manager in cls._meta.managers:
                        # prefer any locally defined manager (i.e. keep going if not local)
                        if (
                            isinstance(cls_manager, TreeManager)
                            and cls_manager.model is cls
                        ):
                            tree_manager = cls_manager
                            break

                if tree_manager and tree_manager.model is not cls:
                    tree_manager = tree_manager._copy_to_model(cls)
                elif tree_manager is None:
                    tree_manager = TreeManager()
                tree_manager.contribute_to_class(cls, "_tree_manager")

                # avoid using ManagerDescriptor, so instances can refer to self._tree_manager
                cls._tree_manager = tree_manager
        return cls


def raise_if_unsaved(func: _Method) -> _Method:
    @wraps(func)
    def _fn(self, *args, **kwargs):
        if self._state.adding:
            raise ValueError(
                "Cannot call %(function)s on unsaved %(class)s instances"
                % {"function": func.__name__, "class": self.__class__.__name__}
            )
        return func(self, *args, **kwargs)

    return _fn


class MPTTModel(_TypedModel[_QuerySet], metaclass=MPTTModelBase):
    """
    Base class for tree models.

    ``MPTTModel[GenreQuerySet]`` tells type checkers which querysets methods like
    ``get_children()`` return. It makes no difference at runtime.
    """

    class Meta:
        abstract = True

    objects = TreeManager()

    # Added by the metaclass.
    _tree_manager: TreeManager
    # Added as well, unless MPTTMeta renames them. Any, as the model may have
    # fields of its own with these names.
    lft: Any
    rght: Any
    tree_id: Any
    level: Any

    if not TYPE_CHECKING:

        def __class_getitem__(cls, queryset_class):
            return cls

    def __init__(self, *args, **kwargs):
        if hasattr(self, "_check_no_testing_generators"):
            self._check_no_testing_generators()

        super().__init__(*args, **kwargs)
        self._mptt_meta.update_mptt_cached_fields(self)

    @classmethod
    def check(cls, **kwargs):
        return [*super().check(**kwargs), *cls._check_parent_on_delete()]

    @classmethod
    def _check_parent_on_delete(cls):
        """
        Warns if deleting a node may change the parent of its children: Django
        does that without moving them, which breaks the tree.

        Handling this in ``delete()`` wouldn't be enough, ``QuerySet.delete()``
        and cascades from other models don't call it. Only a warning, projects
        may move the children themselves before they delete a node.
        """
        # Only for the model which defines the field: proxies and models using
        # multi-table inheritance would repeat it, or don't have the field.
        parent_attr = cls._mptt_meta.parent_attr
        field = next((f for f in cls._meta.local_fields if f.name == parent_attr), None)
        if field is None:
            return []
        on_delete = field.remote_field.on_delete
        safe = [models.CASCADE, models.PROTECT, models.RESTRICT]
        if hasattr(models, "DB_CASCADE"):  # Django 6.1
            safe.append(models.DB_CASCADE)
        if field.db_constraint:
            # The database refuses to delete nodes with children.
            safe.append(models.DO_NOTHING)
        if on_delete in safe:
            return []
        name = getattr(on_delete, "__name__", on_delete)
        return [
            checks.Warning(
                f"The tree may break when a node with children is deleted, as the"
                f" parent field uses on_delete={name}.",
                hint=(
                    "Django changes the children's parent without moving them. Use"
                    " CASCADE, PROTECT or RESTRICT. To keep the children, move them"
                    " before deleting the node."
                ),
                obj=field,
                id="mptt.W001",
            )
        ]

    @property
    def _db_tree_manager(self):
        """
        The tree manager bound to the database this instance was loaded from
        or saved to, so that tree queries don't go to the router's default.
        """
        if self._state.db:
            return self._tree_manager.db_manager(self._state.db)
        return self._tree_manager

    def _mptt_use_write_db(self, using=None):
        """
        Binds this instance to the database a tree write goes to: ``using``
        if given, else the one Django's ``save()`` / ``delete()`` would
        pick. Called at the start of every tree write, so that the tree SQL
        and the reads it depends on follow ``_state.db`` to that database,
        not to a read replica the instance was loaded from (#875). Without
        routers this is ``_state.db`` itself (#685).

        Not undone afterwards: Django's ``save()`` leaves the instance bound
        to the database it wrote to as well, and reading from the write
        database is never wrong.
        """
        self._state.db = using or router.db_for_write(type(self), instance=self)

    def _mpttfield(self, fieldname):
        translated_fieldname = getattr(self._mptt_meta, fieldname + "_attr")
        return getattr(self, translated_fieldname)

    @_classproperty
    def _mptt_updates_enabled(cls):
        if not cls._mptt_tracking_base:
            return True
        return getattr(
            cls._mptt_tracking_base._threadlocal, "mptt_updates_enabled", True
        )

    # A setter on the class can't be a descriptor (only a metaclass could
    # intercept class attribute assignment), hence a classmethod.
    @classmethod
    def _set_mptt_updates_enabled(cls, value):
        assert cls is cls._mptt_tracking_base, (
            "Can't enable or disable mptt updates on a non-tracking class."
        )
        cls._threadlocal.mptt_updates_enabled = value

    @_classproperty
    def _mptt_is_tracking(cls):
        if not cls._mptt_tracking_base:
            return False
        if not hasattr(cls._threadlocal, "mptt_delayed_tree_changes"):
            # happens the first time this is called from each thread
            cls._threadlocal.mptt_delayed_tree_changes = None
        return cls._threadlocal.mptt_delayed_tree_changes is not None

    @classmethod
    def _mptt_start_tracking(cls):
        assert cls is cls._mptt_tracking_base, (
            "Can't start or stop mptt tracking on a non-tracking class."
        )
        assert not cls._mptt_is_tracking, "mptt tracking is already started."
        cls._threadlocal.mptt_delayed_tree_changes = set()

    @classmethod
    def _mptt_stop_tracking(cls):
        assert cls is cls._mptt_tracking_base, (
            "Can't start or stop mptt tracking on a non-tracking class."
        )
        assert cls._mptt_is_tracking, "mptt tracking isn't started."
        results = cls._threadlocal.mptt_delayed_tree_changes
        cls._threadlocal.mptt_delayed_tree_changes = None
        return results

    @classmethod
    def _mptt_track_tree_modified(cls, tree_id):
        if not cls._mptt_is_tracking:
            return
        cls._threadlocal.mptt_delayed_tree_changes.add(tree_id)

    @classmethod
    def _mptt_track_tree_insertions(cls, tree_id, num_inserted):
        if not cls._mptt_is_tracking:
            return
        changes = cls._threadlocal.mptt_delayed_tree_changes
        if not num_inserted or not changes:
            return

        if num_inserted < 0:
            deleted = range(tree_id + num_inserted, tree_id)
            changes.difference_update(deleted)
        new_changes = {(t + num_inserted if t >= tree_id else t) for t in changes}
        cls._threadlocal.mptt_delayed_tree_changes = new_changes

    @raise_if_unsaved
    def get_ancestors(
        self, ascending: bool = False, include_self: bool = False
    ) -> _QuerySet:
        """
        Creates a ``QuerySet`` containing the ancestors of this model
        instance.

        This defaults to being in descending order (root ancestor first,
        immediate parent last); passing ``True`` for the ``ascending``
        argument will reverse the ordering (immediate parent first, root
        ancestor last).

        If ``include_self`` is ``True``, the ``QuerySet`` will also
        include this model instance.
        """
        opts = self._mptt_meta
        if self.is_root_node():
            if not include_self:
                return self._db_tree_manager.none()
            else:
                # Filter on pk for efficiency.
                qs = self._db_tree_manager.filter(pk=self.pk)
        else:
            order_by = opts.left_attr
            if ascending:
                order_by = "-" + order_by

            left = getattr(self, opts.left_attr)
            right = getattr(self, opts.right_attr)

            if not include_self:
                left -= 1
                right += 1

            qs = self._db_tree_manager._mptt_filter(
                left__lte=left,
                right__gte=right,
                tree_id=self._mpttfield("tree_id"),
            )

            qs = qs.order_by(order_by)

        if getattr(self, "_mptt_use_cached_ancestors", False):
            # Called during or after a `recursetree` tag.
            # There should be cached parents up to level 0.
            # So we can use them to avoid doing a query at all.
            ancestors = []
            p = self
            if not include_self:
                p = getattr(p, opts.parent_attr)

            while p is not None:
                ancestors.append(p)
                p = getattr(p, opts.parent_attr)

            if not ascending:
                ancestors.reverse()
            qs._result_cache = ancestors

        return qs

    @raise_if_unsaved
    def get_family(self) -> _QuerySet:
        """
        Returns a ``QuerySet`` containing the ancestors, the model itself
        and the descendants, in tree order.
        """
        opts = self._mptt_meta

        left = getattr(self, opts.left_attr)
        right = getattr(self, opts.right_attr)

        ancestors = Q(
            **{
                "%s__lte" % opts.left_attr: left,
                "%s__gte" % opts.right_attr: right,
                opts.tree_id_attr: self._mpttfield("tree_id"),
            }
        )

        descendants = Q(
            **{
                "%s__gte" % opts.left_attr: left,
                "%s__lte" % opts.left_attr: right,
                opts.tree_id_attr: self._mpttfield("tree_id"),
            }
        )

        manager = self._tree_manager._base_manager or self._tree_manager
        if self._state.db:
            manager = manager.db_manager(self._state.db)
        return manager._tree_ordered(manager.filter(ancestors | descendants))

    @raise_if_unsaved
    def get_children(self) -> _QuerySet:
        """
        Returns a ``QuerySet`` containing the immediate children of this
        model instance, in tree order.

        The benefit of using this method over the reverse relation
        provided by the ORM to the instance's children is that a
        database query can be avoided in the case where the instance is
        a leaf node (it has no children).

        If called from a template where the tree has been walked by the
        ``cache_tree_children`` filter, no database query is required.
        """
        tm = self._db_tree_manager
        if hasattr(self, "_cached_children"):
            qs = tm._tree_ordered(tm._mptt_filter(parent=self))
            qs._result_cache = list(self._cached_children)
            return qs
        else:
            if self.is_leaf_node():
                return tm.none()

            return tm._tree_ordered(tm._mptt_filter(parent=self))

    @raise_if_unsaved
    def get_descendants(self, include_self: bool = False) -> _QuerySet:
        """
        Creates a ``QuerySet`` containing descendants of this model
        instance, in tree order.

        If ``include_self`` is ``True``, the ``QuerySet`` will also
        include this model instance.
        """
        if self.is_leaf_node():
            if not include_self:
                return self._db_tree_manager.none()
            else:
                return self._db_tree_manager.filter(pk=self.pk)

        opts = self._mptt_meta
        left = getattr(self, opts.left_attr)
        right = getattr(self, opts.right_attr)

        if not include_self:
            left += 1
            right -= 1

        tm = self._db_tree_manager
        return tm._tree_ordered(
            tm._mptt_filter(
                tree_id=self._mpttfield("tree_id"), left__gte=left, left__lte=right
            )
        )

    def get_descendant_count(self) -> int:
        """
        Returns the number of descendants this model instance has.
        """
        if self._mpttfield("right") is None:
            # node not saved yet
            return 0
        else:
            return (self._mpttfield("right") - self._mpttfield("left") - 1) // 2

    @raise_if_unsaved
    def get_leafnodes(self, include_self: bool = False) -> _QuerySet:
        """
        Creates a ``QuerySet`` containing leafnodes of this model
        instance, in tree order.

        If ``include_self`` is ``True``, the ``QuerySet`` will also
        include this model instance (if it is a leaf node)
        """
        descendants = self.get_descendants(include_self=include_self)

        tm = self._db_tree_manager
        return tm._tree_ordered(
            tm._mptt_filter(
                descendants, left=(models.F(self._mptt_meta.right_attr) - 1)
            )
        )

    @raise_if_unsaved
    def get_next_sibling(self, *filter_args, **filter_kwargs) -> Self | None:
        """
        Returns this model instance's next sibling in the tree, or
        ``None`` if it doesn't have a next sibling.
        """
        return self._get_sibling(True, filter_args, filter_kwargs)

    @raise_if_unsaved
    def get_previous_sibling(self, *filter_args, **filter_kwargs) -> Self | None:
        """
        Returns this model instance's previous sibling in the tree, or
        ``None`` if it doesn't have a previous sibling.
        """
        return self._get_sibling(False, filter_args, filter_kwargs)

    def _get_sibling(self, after, filter_args=(), filter_kwargs=None, manager=None):
        """
        Returns the next (``after``) or previous sibling, or ``None``.

        Tree writes pass their unfiltered ``manager``, so that siblings
        hidden by the default manager's filter are found too (#853).
        """
        opts = self._mptt_meta
        tm = manager or self._db_tree_manager
        qs = tm.filter(*filter_args, **(filter_kwargs or {}))
        if self.is_root_node():
            siblings = {"parent": None}
            tree_id = self._mpttfield("tree_id")
            bound = {"tree_id__gt": tree_id} if after else {"tree_id__lt": tree_id}
            order = opts.tree_id_attr
        else:
            siblings = {"parent": opts.get_raw_field_value(self, opts.parent_attr)}
            bound = (
                {"left__gt": self._mpttfield("right")}
                if after
                else {"right__lt": self._mpttfield("left")}
            )
            # Siblings don't overlap, so lft and rght give the same order.
            order = opts.left_attr
        qs = tm._mptt_filter(qs, **siblings, **bound)
        # Order explicitly: the order decides which node is returned, and a
        # custom get_queryset() may not keep the tree order.
        return qs.order_by(order if after else "-" + order).first()

    @raise_if_unsaved
    def get_root(self) -> Self:
        """
        Returns the root node of this model instance's tree.
        """
        if self.is_root_node() and type(self) is self._tree_manager.tree_model:
            return self

        return self._db_tree_manager._mptt_filter(
            tree_id=self._mpttfield("tree_id"),
            parent=None,
        ).get()

    @raise_if_unsaved
    def get_siblings(self, include_self: bool = False) -> _QuerySet:
        """
        Creates a ``QuerySet`` containing siblings of this model
        instance. Root nodes are considered to be siblings of other root
        nodes.

        If ``include_self`` is ``True``, the ``QuerySet`` will also
        include this model instance.
        """
        if self.is_root_node():
            queryset = self._db_tree_manager._mptt_filter(parent=None)
        else:
            opts = self._mptt_meta
            parent_id = opts.get_raw_field_value(self, opts.parent_attr)
            queryset = self._db_tree_manager._mptt_filter(parent=parent_id)
        if not include_self:
            queryset = queryset.exclude(pk=self.pk)
        return self._db_tree_manager._tree_ordered(queryset)

    def get_level(self) -> int:
        """
        Returns the level of this node (distance from root)
        """
        return getattr(self, self._mptt_meta.level_attr)

    def insert_at(
        self,
        target: MPTTModel | None,
        position: Position = "first-child",
        save: bool = False,
        allow_existing_pk: bool = False,
        refresh_target: bool = True,
    ) -> None:
        """
        Convenience method for calling ``TreeManager.insert_node`` with this
        model instance.
        """
        if self._state.db is None:
            # A new instance. One that is bound already keeps its database:
            # save() binds it before calling this, respecting save(using=...).
            self._mptt_use_write_db()
        _tm = self._db_tree_manager
        _tm.insert_node(
            self,
            target,
            position,
            save,
            allow_existing_pk=allow_existing_pk,
            refresh_target=refresh_target,
        )

    def is_child_node(self) -> bool:
        """
        Returns ``True`` if this model instance is a child node, ``False``
        otherwise.
        """
        return not self.is_root_node()

    def is_leaf_node(self) -> bool:
        """
        Returns ``True`` if this model instance is a leaf node (it has no
        children), ``False`` otherwise.
        """
        return not self.get_descendant_count()

    def is_root_node(self) -> bool:
        """
        Returns ``True`` if this model instance is a root node,
        ``False`` otherwise.
        """
        opts = self._mptt_meta
        return (
            getattr(self, opts.parent_attr + "_id") is None
            and getattr(self, opts.parent_attr) is None
        )

    @raise_if_unsaved
    def is_descendant_of(self, other: MPTTModel, include_self: bool = False) -> bool:
        """
        Returns ``True`` if this model is a descendant of the given node,
        ``False`` otherwise.
        If include_self is True, also returns True if the two nodes are the same node.
        """
        opts = self._mptt_meta

        if include_self and other.pk == self.pk:
            return True

        if getattr(self, opts.tree_id_attr) != getattr(other, opts.tree_id_attr):
            return False
        else:
            left = getattr(self, opts.left_attr)
            right = getattr(self, opts.right_attr)

            return left > getattr(other, opts.left_attr) and right < getattr(
                other, opts.right_attr
            )

    @raise_if_unsaved
    def is_ancestor_of(self, other: MPTTModel, include_self: bool = False) -> bool:
        """
        Returns ``True`` if this model is an ancestor of the given node,
        ``False`` otherwise.
        If include_self is True, also returns True if the two nodes are the same node.
        """
        if include_self and other.pk == self.pk:
            return True
        return other.is_descendant_of(self)

    def move_to(
        self, target: MPTTModel | None, position: Position = "first-child"
    ) -> None:
        """
        Convenience method for calling ``TreeManager.move_node`` with this
        model instance.

        NOTE: This is a low-level method; it does NOT respect ``MPTTMeta.order_insertion_by``.
        In most cases you should just move the node yourself by setting node.parent.
        """
        self._tree_manager.move_node(self, target, position)

    def _is_saved(self, using=None):
        # No pk: deleted (Django sets pk to None but leaves _state.adding
        # False) or copied with pk = None. Django inserts such an instance
        # when it's saved, so it's a new node; save() then replaces its
        # outdated tree fields (#856).
        if self._state.adding or self.pk is None or self._mpttfield("tree_id") is None:
            return False
        opts = self._meta
        if opts.pk.remote_field is None:
            return True
        else:
            if not hasattr(self, "_mptt_saved"):
                manager = self.__class__._base_manager
                manager = manager.using(using)
                self._mptt_saved = manager.filter(pk=self.pk).exists()
            return self._mptt_saved

    def _get_user_field_names(self):
        """
        Returns the names of the user defined (i.e. non-mptt internal) fields
        which are loaded, for ``save()``.
        """
        # AutoFields are excluded by the primary_key check: Django requires
        # primary_key=True on them (system check fields.E100).
        internal_fields = self._mptt_meta.tree_fields
        deferred_fields = self.get_deferred_fields()
        return [
            field.name
            for field in self._meta.concrete_fields
            if field.name not in internal_fields
            and not field.primary_key
            and field.attname not in deferred_fields
        ]

    @contextlib.contextmanager
    def _mptt_restore_on_error(self):
        """
        Restores this instance's in-memory state if the block raises.

        Tree writes run in a transaction which is rolled back on errors.
        Restoring ``__dict__`` (with shallow copies of ``_state``, its
        ``fields_cache``, and ``_mptt_cached_fields``) puts back tree fields,
        parent, ``_mptt_insert_prepared``, deferred fields and
        ``pk``/``_state.adding`` (if ``post_save`` raises after an ``INSERT``)
        so a retried save does not corrupt the tree. Other instances changed
        on the way (a cached parent's ``rght``) are not restored; the next
        tree write reloads what it needs.
        """
        state = self.__dict__.copy()
        state["_state"] = copy.copy(self._state)
        state["_state"].fields_cache = self._state.fields_cache.copy()
        if "_mptt_cached_fields" in state:
            state["_mptt_cached_fields"] = state["_mptt_cached_fields"].copy()
        cls = self.__class__
        tracked = (
            set(cls._threadlocal.mptt_delayed_tree_changes)
            if cls._mptt_is_tracking
            else None
        )
        try:
            yield
        except BaseException:
            self.__dict__.clear()
            self.__dict__.update(state)
            if tracked is not None and cls._mptt_is_tracking:
                cls._threadlocal.mptt_delayed_tree_changes = tracked
            raise

    def save(self, *args, **kwargs) -> None:
        """
        If this is a new node, sets tree fields up before it is inserted
        into the database, making room in the tree structure as necessary,
        defaulting to making the new node the last child of its parent.

        Nodes prepared by ``TreeManager.insert_node(save=False)`` keep the
        tree fields set up there; any other tree field values of a new node
        are stale (e.g. when copying a node with ``pk = None``) and replaced.

        If this is an existing node and its parent has been changed,
        performs reparenting in the tree structure, defaulting to making the
        node the last child of its new parent.

        In either case, if the node's class has its ``order_insertion_by``
        tree option set, the node will be inserted or moved to the
        appropriate position to maintain ordering by the specified field.
        """
        update_fields = kwargs.get("update_fields", args[3] if len(args) > 3 else None)
        if update_fields is not None and not update_fields:
            # Like Django's save(): an empty update_fields skips the save,
            # without queries or signals. Checked first, so that no tree
            # SQL runs for a save that won't write parent_id.
            return

        self._mptt_use_write_db(kwargs.get("using"))

        do_updates = self.__class__._mptt_updates_enabled
        track_updates = self.__class__._mptt_is_tracking

        opts = self._mptt_meta
        _tm = self._db_tree_manager

        if not (do_updates or track_updates):
            # inside manager.disable_mptt_updates(), don't do any updates.
            # unless we're also inside TreeManager.delay_mptt_updates()
            if self._mpttfield("left") is None:
                # we need to set *some* values, though don't care too much what.
                parent = cached_field_value(self, opts.parent_attr)
                # if we have a cached parent, have a stab at getting
                # possibly-correct values.  otherwise, meh.
                if parent:
                    left = parent._mpttfield("left") + 1
                    _tm._set_tree_position(
                        self,
                        left=left,
                        right=left + 1,
                        level=parent._mpttfield("level") + 1,
                        tree_id=parent._mpttfield("tree_id"),
                    )
                    _tm._post_insert_update_cached_parent_right(parent, 2, self)
                else:
                    _tm._set_tree_position(self, left=1, right=2, level=0, tree_id=0)
            return super().save(*args, **kwargs)

        parent_id = opts.get_raw_field_value(self, opts.parent_attr)
        force_update = kwargs.get("force_update", False)
        force_insert = kwargs.get("force_insert", False)
        deferred_fields = self.get_deferred_fields()
        existing = force_update or (
            not force_insert and self._is_saved(using=self._state.db)
        )
        # Moving writes the tree fields, the parent has to be saved too, or
        # parent_id and the position disagree (#878). A save without the
        # parent and the order_insertion_by fields doesn't move.
        position_saved = update_fields is None or any(
            name in update_fields
            for field_name in self._mptt_cached_fields
            for name in (field_name, self._meta.get_field(field_name).attname)
        )
        if existing:
            change = (
                self._mptt_position_change(parent_id, deferred_fields)
                if position_saved
                else None
            )
            # Moves run tree SQL. Inside delay_mptt_updates() a change of
            # only order_insertion_by fields is just tracked.
            tree_sql = change == "parent" or (change == "order" and do_updates)
        else:
            change = None
            # Inserts make space in the tree, except for nodes insert_node()
            # has prepared, and inside delay_mptt_updates() where only
            # inserting a root in front of another one runs tree SQL.
            tree_sql = not getattr(self, "_mptt_insert_prepared", False) and (
                do_updates or (parent_id is None and bool(opts.order_insertion_by))
            )

        # The tree SQL runs before super().save(). If super().save() fails
        # (a pre_save or post_save handler raises, a constraint is violated)
        # it has to be rolled back too, or the tree is corrupted (#871), and
        # the in-memory state of the node restored, or a retried save would
        # corrupt it. Saves without tree SQL get no transaction, like in plain
        # Django. TreeSqlAtomicityTests checks that no tree SQL runs outside.
        if tree_sql:
            with (
                self._mptt_restore_on_error(),
                transaction.atomic(using=_tm._get_connection().alias),
            ):
                moved = self._mptt_save(args, kwargs, _tm, existing, change)
                self._mptt_saved_and_moved(moved, position_saved)
        else:
            was_adding = self._state.adding
            was_prepared = getattr(self, "_mptt_insert_prepared", False)
            try:
                moved = self._mptt_save(args, kwargs, _tm, existing, change)
            except BaseException:
                if was_adding and not self._state.adding:
                    # A post_save handler raised after the INSERT, which
                    # stays. A retried save has to see a saved node.
                    self._mptt_set_saved(position_saved)
                elif not was_prepared:
                    # The position is from this failed insert, inside
                    # delay_mptt_updates(). A retried save has to find it
                    # again, the tree may have changed by then. (If
                    # insert_node() has prepared the node, it has made space
                    # in the tree, which the retried save has to use.)
                    self.__dict__.pop("_mptt_insert_prepared", None)
                raise
            self._mptt_saved_and_moved(moved, position_saved)

    save.alters_data = True

    def _mptt_set_saved(self, position_saved=True):
        self.__dict__.pop("_mptt_insert_prepared", None)
        self.__dict__.pop("_mptt_parent_moved", None)
        self._mptt_saved = True
        if position_saved:
            self._mptt_meta.update_mptt_cached_fields(self)
        # else: the position fields weren't saved, keep their original values
        # so that a later save still moves the node.

    def _mptt_saved_and_moved(self, moved, position_saved=True):
        """
        Marks the node as saved and sends ``node_moved`` if it has been moved.

        Sent after the node is saved, so receivers see the new state (#873),
        and inside the tree write transaction if there is one: a raising
        receiver rolls the move back like a failing save, instead of
        ``save()`` raising for a move that stays. Moves currently always run
        tree SQL and so have a transaction; a move without one has nothing to
        roll back. The cached fields are updated first, so a receiver calling
        ``instance.save()`` doesn't move the node again.
        """
        self._mptt_set_saved(position_saved)
        if moved:
            node_moved.send(
                sender=self.__class__,
                instance=self,
                target=getattr(self, self._mptt_meta.parent_attr),
            )

    def _mptt_position_change(self, parent_id, deferred_fields):
        """
        Compares the parent and the ``order_insertion_by`` fields with the
        values cached when the node was loaded or last saved. Returns
        ``"parent"`` if the parent differs, ``"order"`` if only one of the
        other fields does, else ``None``.
        """
        opts = self._mptt_meta
        cached = self._mptt_cached_fields
        # Fields which still aren't loaded haven't been changed.
        loaded = [
            name
            for name in cached
            if self._meta.get_field(name).attname not in deferred_fields
        ]
        # The original value is unknown if a deferred field was assigned, or
        # loaded without refresh_from_db() (FETCH_PEERS). Use the stored one.
        unknown = [name for name in loaded if cached[name] is DeferredAttribute]
        if unknown:
            queryset = type(self)._base_manager.using(self._state.db)
            cached.update(queryset.filter(pk=self.pk).values(*unknown).first() or {})
        if cached[opts.parent_attr] != parent_id:
            return "parent"
        if any(cached[name] != opts.get_raw_field_value(self, name) for name in loaded):
            return "order"
        return None

    def _mptt_save(self, args, kwargs, _tm, existing, change):
        """
        The part of ``save()`` which runs in the tree write transaction, if
        there is one. Returns whether the node has been moved.
        """
        opts = self._mptt_meta
        do_updates = self.__class__._mptt_updates_enabled
        moved = False
        parent_id = opts.get_raw_field_value(self, opts.parent_attr)
        update_fields = kwargs.get("update_fields", args[3] if len(args) > 3 else None)
        parent_names = {
            opts.parent_attr,
            self._meta.get_field(opts.parent_attr).attname,
        }
        if existing:
            if change == "order" and not do_updates:
                # Inside delay_mptt_updates(): the rebuild at the end sorts the
                # node in. It needs the stored tree_id, the instance's may be
                # outdated.
                self._mptt_refresh_fields(opts.tree_fields)
                self.__class__._mptt_track_tree_modified(self._mpttfield("tree_id"))
            elif change is not None:
                moved = True
                parent = getattr(self, opts.parent_attr)
                # Refresh MPTT tree fields of this node and of the new parent
                # from the database before moving. Another save may have
                # reshuffled tree_ids (#687) or shifted parent.rght (#872)
                # since the instances were loaded; using stale in-memory
                # values corrupts the tree.
                # The old parent has to match the reloaded position too: it
                # decides whether the node is moved as a root or as a child,
                # and another instance may have moved it since. The new one is
                # put back below.
                self._mptt_refresh_fields(
                    opts.tree_fields, parent, own_fields=(opts.parent_attr,)
                )
                try:
                    right_sibling = opts.get_ordered_insertion_target(self, parent)

                    if parent_id is not None:
                        # If we aren't already a descendant of the new parent,
                        # we need to update the parent.rght so things like
                        # get_children and get_descendant_count work correctly.
                        #
                        # parent might be None if parent_id was assigned
                        # directly -- then we certainly do not have to update
                        # the cached parent.
                        update_cached_parent = parent and (
                            getattr(self, opts.tree_id_attr)
                            != getattr(parent, opts.tree_id_attr)
                            or getattr(self, opts.left_attr)
                            < getattr(parent, opts.left_attr)
                            or getattr(self, opts.right_attr)
                            > getattr(parent, opts.right_attr)
                        )

                    if right_sibling:
                        _tm._move_node(self, right_sibling, "left")
                    else:
                        # Default movement
                        if parent_id is None:
                            root_nodes = _tm._unfiltered().root_nodes()
                            try:
                                rightmost_sibling = root_nodes.exclude(
                                    pk=self.pk
                                ).order_by("-" + opts.tree_id_attr)[0]
                                _tm._move_node(self, rightmost_sibling, "right")
                            except IndexError:
                                pass
                        else:
                            _tm._move_node(self, parent, "last-child")

                    if parent_id is not None and update_cached_parent:
                        # Update rght of cached parent
                        right_shift = 2 * (self.get_descendant_count() + 1)
                        self._tree_manager._post_insert_update_cached_parent_right(
                            parent, right_shift, self
                        )
                finally:
                    # Make sure the new parent is always
                    # restored on the way out in case of errors.
                    opts.set_raw_field_value(self, opts.parent_attr, parent_id)

            # Write only the user's fields, never the tree fields: the tree SQL
            # has written them, the instance's may be outdated.
            if update_fields is None:
                update_fields = self._get_user_field_names()
            if moved:
                if parent_names.isdisjoint(update_fields):
                    # The node moves because an order_insertion_by field is in
                    # update_fields. The move goes below the instance's parent,
                    # so that has to be written as well (#878).
                    update_fields = [*update_fields, opts.parent_attr]
            elif not self.__dict__.pop("_mptt_parent_moved", False):
                # Not the parent either: without a move, an outdated instance
                # would put back its old parent while the tree fields keep the
                # position from the database (#878).
                update_fields = [
                    name for name in update_fields if name not in parent_names
                ]
            if len(args) > 3:
                args = (*args[:3], update_fields, *args[4:])
            else:
                kwargs["update_fields"] = update_fields

        else:
            # new node, do an insert
            if getattr(self, "_mptt_insert_prepared", False):
                # insert_node() has already made space for this node.
                pass
            else:
                # Anything else in the tree fields is stale, e.g. the original's
                # position when copying a node with pk = None.
                for attr in opts.tree_fields:
                    setattr(self, attr, None)
                parent = getattr(self, opts.parent_attr)

                right_sibling = None
                # if we're inside delay_mptt_updates, don't do queries to find
                # sibling position.  instead, do default insertion. correct
                # positions will be found during partial rebuild later.
                # *unless* this is a root node. (as update tracking doesn't
                # handle re-ordering of trees.)
                if (do_updates or parent is None) and opts.order_insertion_by:
                    right_sibling = opts.get_ordered_insertion_target(self, parent)

                if right_sibling:
                    self.insert_at(
                        right_sibling,
                        "left",
                        allow_existing_pk=True,
                        refresh_target=False,
                    )

                    if parent:
                        # since we didn't insert into parent, we have to update parent.rght
                        # here instead of in TreeManager.insert_node()
                        right_shift = 2 * (self.get_descendant_count() + 1)
                        self._tree_manager._post_insert_update_cached_parent_right(
                            parent, right_shift, self
                        )
                else:
                    # Default insertion
                    self.insert_at(
                        parent, position="last-child", allow_existing_pk=True
                    )
        super().save(*args, **kwargs)
        return moved

    def delete(self, *args, **kwargs) -> tuple[int, dict[str, int]]:
        """Calling ``delete`` on a node will delete it as well as its full
        subtree, as opposed to reattaching all the subnodes to its parent node.

        There are no argument specific to a MPTT model, all the arguments will
        be passed directly to the django's ``Model.delete``.

        ``delete`` will not return anything."""
        self._mptt_use_write_db(kwargs.get("using", args[0] if args else None))
        try:
            # We have to make sure we use database's mptt values, since they
            # could have changed between the moment the instance was retrieved and
            # the moment it is deleted.
            # This happens for example if you delete several nodes at once from a queryset.
            fields_to_refresh = [
                self._mptt_meta.right_attr,
                self._mptt_meta.left_attr,
                self._mptt_meta.tree_id_attr,
            ]
            self._mptt_refresh_fields(fields_to_refresh)
        except self.__class__.DoesNotExist:
            # Already deleted, e.g. together with an ancestor, which closed
            # the gap. Closing it again with our outdated tree fields would
            # corrupt the tree. Django's delete() still runs for signals and
            # related rows.
            return super().delete(*args, **kwargs)
        tree_width = self._mpttfield("right") - self._mpttfield("left") + 1
        target_right = self._mpttfield("right")
        tree_id = self._mpttfield("tree_id")
        _tm = self._db_tree_manager
        # Close the gap before deleting so that post_delete handlers see a
        # consistent tree, but roll it back if Django refuses the delete
        # (PROTECT, RESTRICT) or anything else fails.
        # The write database: _tm.db would be the read database for an
        # instance not bound to a database (#874), if _mptt_use_write_db()
        # hadn't bound it.
        with transaction.atomic(using=_tm._get_connection().alias):
            _tm._close_gap(tree_width, target_right, tree_id)
            result = super().delete(*args, **kwargs)
        parent = cached_field_value(self, self._mptt_meta.parent_attr)
        if parent:
            _tm._post_insert_update_cached_parent_right(parent, -tree_width, self)

        return result

    delete.alters_data = True

    def refresh_from_db(self, using=None, fields=None, *args, **kwargs):
        if fields is not None:
            fields = list(fields)
            tree_fields = self._mptt_meta.tree_fields
            if not set(fields).isdisjoint(tree_fields):
                # They only make sense together. Django loads deferred fields
                # one by one; if the tree changes in between, lft and rght don't
                # match. Not the parent: that would undo an unsaved change.
                fields += [name for name in tree_fields if name not in fields]
        super().refresh_from_db(using, fields, *args, **kwargs)
        # The reloaded parent and order_insertion_by fields are the new
        # baseline for detecting moves in save() (#877); otherwise a node moved
        # by someone else since it was loaded would be moved again, or, moved
        # back, not moved at all. Fields not reloaded keep their cached value,
        # so an unsaved change to them is still recognised. Django also loads
        # deferred fields through here, which makes them a real baseline.
        self._mptt_meta.update_mptt_cached_fields(self, fields)
        if fields is None:
            # Set by get_cached_trees(), like Django's prefetched objects.
            self.__dict__.pop("_cached_children", None)

    refresh_from_db.alters_data = True

    def _mptt_refresh_fields(self, fields, *others, own_fields=(), using=None):
        """
        Load the given fields of this node, and of the saved nodes in
        ``others``, from the database in one query. ``own_fields`` are only
        loaded for this node, the others may have unsaved changes there. Unlike
        ``refresh_from_db()`` this doesn't instantiate the model: a custom
        ``__init__`` or a ``post_init`` handler reading another (deferred)
        field there would make ``refresh_from_db()`` copy that field's
        database value over unsaved changes, too. Queries the tree model, so
        that MTI nodes of another subclass are found too. Queries ``using``,
        by default this node's database.
        """
        attnames = [self._meta.get_field(field).attname for field in fields]
        own_attnames = [self._meta.get_field(field).attname for field in own_fields]
        # A list, not a dict by pk: a node's new parent may be another instance
        # of the same node, which has to be reloaded for the move to be refused.
        nodes = [self, *(o for o in others if o is not None and o.pk is not None)]
        rows = (
            self._tree_manager.tree_model._base_manager.using(using or self._state.db)
            .filter(pk__in={node.pk for node in nodes})
            .values("pk", *attnames, *own_attnames)
        )
        found = False
        for row in rows:
            for node in nodes:
                if node.pk != row["pk"]:
                    continue
                found = found or node is self
                for attname in (*attnames, *own_attnames) if node is self else attnames:
                    setattr(node, attname, row[attname])
        if not found:
            raise type(self).DoesNotExist(
                f"{type(self)._meta.object_name} matching query does not exist."
            )


def _check_no_testing_generators(self):
    """Check that we are not generationg model from model_bakery"""
    if sys.argv[1:2] == ["test"]:  # in testing environment
        curframe = inspect.currentframe()
        call_frame = inspect.getouterframes(curframe, 0)
        call_file = call_frame[5][1]
        call_directory = os.path.basename(os.path.dirname(call_file))
        if "model_bakery" in call_file and not getattr(
            settings, "MPTT_ALLOW_TESTING_GENERATORS", False
        ):
            raise Exception(  # noqa: TRY002
                f"The {call_directory} populates django-mptt fields with random values which leads to unpredictable behavior. "
                "If you really want to generate this model that way, please set MPTT_ALLOW_TESTING_GENERATORS=True in your settings.",
            )


# Use _check_no_testing_generators function only if model_bakery is in the path.

try:
    import model_bakery  # noqa

    MPTTModel._check_no_testing_generators = _check_no_testing_generators
except ImportError:
    pass
