"""
Random sequences of tree writes, checked against the parent links.

The other tests cover scenarios somebody thought of; most tree corruption bugs
were combinations nobody had (outdated instances x ``update_fields`` x
``delay_mptt_updates()``). This looks for them mechanically.

Every node is held by two instances, "a" and "b", so that writing through one
leaves the other outdated; with ``fresh`` every operation loads the instances
it uses first. A sequence is a list of plain tuples, see ``Generator``: it can
be replayed, and is reduced to a minimal one on failure.

The default run is short and uses fixed seeds. For deep runs see "Running the
test suite" in ``docs/technical_details.rst``.
"""

import os
import random
from collections import Counter
from unittest import mock

from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError, transaction
from django.test import TestCase
from myapp.models import Category, OrderedInsertion

from mptt.compat import cached_field_value
from mptt.exceptions import InvalidMove
from mptt.models import MPTTModel


KEEP = "keep"  # Don't assign this field before saving.
POSITIONS = ("first-child", "last-child", "left", "right")


class Failure(Exception):
    def __init__(self, kind, detail=""):
        super().__init__(kind, detail)
        self.kind = kind
        self.detail = detail


class Refused(Exception):
    """The database would refuse this on commit, the sequence ends here."""


class Generator:
    """
    Generates operations. ``ref`` is ``(node, slot)``, one of the instances.

    - ``("create", node, parent ref or None, name)``
    - ``("insert", node, target ref or None, position, name)``
    - ``("load", ref)``: replace the instance by a fresh one
    - ``("load_deferred", ref)``: the same, but only the name is loaded
    - ``("refresh", ref)``: ``refresh_from_db()``
    - ``("save", ref, parent ref, None or KEEP, name or KEEP, update_fields)``
    - ``("move", ref, target ref or None, position)``
    - ``("delete", ref)``
    - ``("delay", [operations])``: inside ``delay_mptt_updates()``
    """

    def __init__(self, seed, delay):
        self.random = random.Random(seed)
        self.delay = delay
        self.nodes = 0

    def sequence(self):
        ops = [self.create() for _ in range(self.random.randint(2, 6))]
        for _ in range(self.random.randint(1, 10)):
            if self.delay and self.random.random() < 0.3:
                ops.append(
                    ("delay", [self.op() for _ in range(self.random.randint(1, 4))])
                )
            else:
                ops.append(self.op())
        return ops

    def ref(self):
        return (self.random.randrange(self.nodes), self.random.choice("ab"))

    def ref_or_none(self, probability=0.2):
        if not self.nodes or self.random.random() < probability:
            return None
        return self.ref()

    def name(self):
        return self.random.choice("bdfh")

    def create(self):
        parent = self.ref_or_none(0.4)
        self.nodes += 1
        return ("create", self.nodes - 1, parent, self.name())

    def op(self):
        kind = self.random.choices(
            [
                "save",
                "move",
                "load",
                "load_deferred",
                "refresh",
                "create",
                "insert",
                "delete",
            ],
            [40, 20, 9, 6, 4, 10, 6, 8],
        )[0]
        if kind == "create":
            return self.create()
        if kind == "insert":
            target = self.ref_or_none()
            self.nodes += 1
            position = self.random.choice(POSITIONS)
            return ("insert", self.nodes - 1, target, position, self.name())
        if kind == "save":
            return (
                "save",
                self.ref(),
                self.ref_or_none() if self.random.random() < 0.6 else KEEP,
                self.name() if self.random.random() < 0.5 else KEEP,
                self.random.choice(
                    [None, None, ("name",), ("parent",), ("name", "parent")]
                ),
            )
        if kind == "move":
            return (
                "move",
                self.ref(),
                self.ref_or_none(),
                self.random.choice(POSITIONS),
            )
        return (kind, self.ref())


class Runner:
    def __init__(self, model, fresh):
        self.model = model
        self.fresh = fresh
        self.manager = model._tree_manager
        self.ordered = bool(model._mptt_meta.order_insertion_by)
        self.instances = {}
        self.delayed = False
        # An instance is fresh if nothing was written since it was loaded or
        # written itself. Only then must a save do exactly what was asked for;
        # with an outdated one an update may be lost, but the tree stays valid.
        self.writes = 0
        self.seen = {}

    def run(self, ops):
        """Returns the ``Failure`` or ``None``; leaves the database unchanged."""
        try:
            with transaction.atomic():
                for op in ops:
                    if op[0] == "delay":
                        self.delay(op[1])
                    else:
                        self.step(op)
                    self.check_tree()
                transaction.set_rollback(True)
        except Refused:
            pass
        except Failure as e:
            return e
        return None

    def delay(self, ops):
        self.delayed = True
        try:
            with transaction.atomic(), self.manager.delay_mptt_updates():
                for op in ops:
                    self.step(op)
                self.check_links()
                siblings = self.siblings()
            # Models with order_insertion_by are sorted by the rebuild.
            if not self.ordered and self.siblings() != siblings:
                raise Failure("delayed rebuild changed the order of siblings")
        except (Failure, Refused):
            raise
        except Exception as e:
            raise Failure(f"delayed rebuild raised {type(e).__name__}", str(e)) from e
        finally:
            self.delayed = False
        self.seen.clear()

    def step(self, op):
        kind, *args = op
        expected = None
        links = self.links()
        try:
            with transaction.atomic():
                expected = getattr(self, f"do_{kind}")(*args)
        except (
            InvalidMove,
            ObjectDoesNotExist,
            DatabaseError,
            AttributeError,
            TypeError,
            ValueError,
        ) as e:
            self.check_exception(op, e, links)
            self.seen.pop(args[0], None)
            return
        except (Failure, Refused):
            raise
        except Exception as e:
            raise Failure(f"{kind} raised {type(e).__name__}", str(e)) from e
        if expected is None:
            return
        self.writes += 1
        instance, parent, position = expected
        self.check_links()
        if parent is not KEEP:
            self.check_place(kind, instance, parent, position)

    # Operations. They return None if nothing was written, else the instance,
    # the pk of the parent it must have now (KEEP: unknown), and None or
    # (position, target pk).

    def get(self, ref):
        instance = self.instances.get(ref)
        if instance is None or not instance.pk:
            return None
        if self.fresh:
            instance = self.model._base_manager.filter(pk=instance.pk).first()
            if instance is not None:
                self.instances[ref] = instance
                self.seen[ref] = self.writes
        return instance

    def get_target(self, ref):
        """
        Like ``get()``, but only if the row still exists: the database would
        refuse nodes below it anyway.
        """
        target = self.get(ref)
        return target if target is not None and target.pk in self.links() else None

    def add(self, node, instance):
        self.instances[node, "a"] = instance
        self.instances[node, "b"] = self.model._base_manager.get(pk=instance.pk)
        self.seen[node, "a"] = self.seen[node, "b"] = self.writes + 1

    def do_create(self, node, parent, name):
        if parent is not None:
            parent = self.get_target(parent)
            if parent is None:
                return None
        instance = self.model.objects.create(name=name, parent=parent)
        self.add(node, instance)
        return instance, parent and parent.pk, None

    def do_insert(self, node, target, position, name):
        if target is not None:
            target = self.get_target(target)
            if target is None:
                return None
        instance = self.manager.insert_node(
            self.model(name=name), target, position, save=True
        )
        self.add(node, instance)
        return instance, *self.expected_place(target, position)

    def do_load(self, ref, deferred=False):
        instance = self.get(ref)
        if instance is not None:
            queryset = self.model._base_manager.all()
            if deferred:
                queryset = queryset.only("name")
            self.instances[ref] = queryset.get(pk=instance.pk)
            self.seen[ref] = self.writes

    def do_load_deferred(self, ref):
        self.do_load(ref, deferred=True)

    def do_refresh(self, ref):
        instance = self.get(ref)
        if instance is not None:
            instance.refresh_from_db()
            self.seen[ref] = self.writes

    def do_save(self, ref, parent, name, update_fields):
        # Saving a deleted instance is fine, it's inserted again.
        instance = self.get(ref)
        if instance is None and not self.fresh:
            instance = self.instances.get(ref)
        if instance is None:
            return None
        if parent is not KEEP:
            if parent is not None:
                parent = self.get_target(parent)
                if parent is None:
                    return None
            instance.parent = parent
            self.instances[ref] = instance  # Replaced if it's also the parent.
        if name is not KEEP:
            instance.name = name
        fresh = self.seen.get(ref) == self.writes
        parent_id = instance.parent_id
        instance.save(update_fields=update_fields)
        if not fresh:
            self.seen.pop(ref, None)
            return instance, KEEP, None
        self.seen[ref] = self.writes + 1
        if update_fields is not None and "parent" not in update_fields:
            return instance, KEEP, None
        return instance, parent_id, None

    def do_move(self, ref, target, position):
        instance = self.get(ref)
        if instance is None:
            return None
        if target is not None:
            target = self.get_target(target)
            if target is None:
                return None
        instance.move_to(target, position)
        self.seen[ref] = self.writes + 1
        return instance, *self.expected_place(target, position)

    def do_delete(self, ref):
        instance = self.get(ref)
        if instance is None:
            return None
        instance.delete()
        self.seen.pop(ref, None)
        return instance, KEEP, None

    def is_below(self, parent_id, pk, links):
        seen = set()
        while parent_id is not None and parent_id not in seen:
            if parent_id == pk:
                return True
            seen.add(parent_id)
            parent_id = links.get(parent_id)
        return False

    # Checks

    def links(self):
        return dict(self.model._base_manager.values_list("pk", "parent_id"))

    def siblings(self):
        """The nodes by parent, in order."""
        siblings = {}
        for pk, parent_id in self.model._base_manager.order_by(
            "tree_id", "lft"
        ).values_list("pk", "parent_id"):
            siblings.setdefault(parent_id, []).append(pk)
        return siblings

    def expected_place(self, target, position):
        if target is None:
            return None, None
        if position in ("first-child", "last-child"):
            return target.pk, (position, target.pk)
        return self.links().get(target.pk), (position, target.pk)

    def check_links(self):
        links = self.links()
        if any(p is not None and p not in links for p in links.values()):
            raise Refused
        for pk in links:
            seen = set()
            while pk is not None:
                if pk in seen:
                    raise Failure("parent links form a cycle")
                seen.add(pk)
                pk = links[pk]

    def check_tree(self):
        problems = self.manager.check_tree()
        if problems:
            raise Failure("broken tree", "; ".join(problems))

    def check_exception(self, op, e, links):
        """An operation may refuse, but only for a reason."""
        kind, ref, *args = op
        if kind == "save":
            parent = cached_field_value(self.instances[ref], "parent")
            if parent is not None and parent.pk is None:
                return  # The parent has been deleted.
        if isinstance(e, InvalidMove) and kind in ("save", "move"):
            instance = self.instances[ref]
            if kind == "save":
                parent_id = instance.parent_id
            else:
                target = self.instances[args[0]]
                parent_id = target.pk
                if args[1] in ("left", "right") and target.pk != instance.pk:
                    parent_id = links.get(target.pk)
            if self.is_below(parent_id, instance.pk, links):
                # Rightly refused. Don't keep using the instance with its
                # invalid parent.
                instance.parent = None
                self.instances[ref] = self.model._base_manager.filter(
                    pk=instance.pk
                ).first()
                return
            if parent_id is not None and parent_id not in links:
                return  # The parent is gone.
            raise Failure(f"{kind} refused a valid move", str(e))
        if isinstance(e, ObjectDoesNotExist):
            return  # The row is gone.
        if isinstance(e, ValueError) and (
            "unsaved" in str(e) or "with no primary key" in str(e)
        ):
            return  # Like Django: unsaved parent, update_fields when deleted.
        if isinstance(e, DatabaseError) and "did not affect any rows" in str(e):
            return
        if isinstance(e, AttributeError) and "retrieve deferred field" in str(e):
            return  # Like Django: deleted, so the rest can't be loaded any more.
        raise Failure(f"{kind} raised {type(e).__name__}", str(e))

    def check_place(self, kind, instance, parent_id, position):
        fields = ["pk", "parent_id", *self.model._mptt_meta.tree_fields]
        row = self.model._base_manager.filter(pk=instance.pk).values(*fields).get()
        if row["parent_id"] != parent_id:
            raise Failure(
                f"{kind}: wrong parent", f"{row['parent_id']}, expected {parent_id}"
            )
        if self.delayed:
            # The tree fields are only right after the block, but their order
            # among siblings is, unless the rebuild sorts them.
            if self.ordered:
                return
        else:
            self.check_tree()
            memory = {field: getattr(instance, field) for field in fields}
            if memory != row:
                raise Failure(f"{kind}: outdated in memory", f"{memory}, stored {row}")
        if position is not None:
            position, target = position
            siblings = self.siblings()[parent_id]
            index = siblings.index(instance.pk)
            if (
                index
                != {
                    "first-child": lambda: 0,
                    "last-child": lambda: len(siblings) - 1,
                    "left": lambda: siblings.index(target) - 1,
                    "right": lambda: siblings.index(target) + 1,
                }[position]()
            ):
                raise Failure(f"{kind}: wrong position", f"{position}: {siblings}")


def simplifications(ops):
    """Yields simpler variants of a sequence, for ``reduce()``."""
    for i, op in enumerate(ops):
        before, after = ops[:i], ops[i + 1 :]
        yield before + after
        if op[0] == "delay":
            yield before + op[1] + after
            for inner in simplifications(op[1]):
                yield [*before, ("delay", inner), *after]
        elif op[0] == "save":
            _, ref, parent, name, update_fields = op
            if update_fields is not None:
                yield [*before, ("save", ref, parent, name, None), *after]
            if name is not KEEP:
                yield [*before, ("save", ref, parent, KEEP, update_fields), *after]
            if parent is not KEEP:
                yield [*before, ("save", ref, KEEP, name, update_fields), *after]
        elif op[0] == "create" and op[2] is not None:
            yield [*before, ("create", op[1], None, op[3]), *after]


def reduce(model, fresh, ops, kind):
    """Simplifies ``ops`` as long as it still fails in the same way."""
    while True:
        for simpler in simplifications(ops):
            failure = Runner(model, fresh).run(simpler)
            if failure is not None and failure.kind == kind:
                ops = simpler
                break
        else:
            return ops


def signature(ops):
    """What a reduced sequence does, without the nodes it does it to."""

    def describe(op):
        if op[0] == "delay":
            return "delay({})".format(", ".join(map(describe, op[1])))
        if op[0] == "save":
            return "save(%s)" % ",".join(
                ["parent"] * (op[2] is not KEEP)
                + ["name"] * (op[3] is not KEEP)
                + ["update_fields=" + "+".join(op[4] or ())] * (op[4] is not None)
            )
        if op[0] in ("move", "insert"):
            return f"{op[0]}({op[3 if op[2] is not None else 2]})"
        return op[0]

    return ", ".join(describe(op) for op in ops if op[0] != "create")


# Inspects the whole call stack for every instance if model_bakery is installed,
# which takes far longer than everything else here.
@mock.patch.object(
    MPTTModel, "_check_no_testing_generators", lambda self: None, create=True
)
class FuzzTests(TestCase):
    models = (Category, OrderedInsertion)
    sequences = 20

    def check(self, *, fresh, delay):
        deep = int(os.environ.get("MPTT_FUZZ_SEQUENCES", "0"))
        start = int(os.environ.get("MPTT_FUZZ_SEED", "0"))
        found = Counter()
        examples = {}
        for model in self.models:
            for seed in range(start, start + (deep or self.sequences)):
                ops = Generator(seed, delay).sequence()
                failure = Runner(model, fresh).run(ops)
                if failure is None:
                    continue
                ops = reduce(model, fresh, ops, failure.kind)
                failure = Runner(model, fresh).run(ops)
                key = (failure.kind, signature(ops))
                found[key] += 1
                if key not in examples or len(ops) < len(examples[key][2]):
                    examples[key] = (model.__name__, seed, ops, failure.detail)
                if not deep:
                    break
        self.assertFalse(
            found,
            "\n"
            + "\n".join(
                "{}x {}: {}\n    {}, seed {}: {}\n    {}".format(
                    count, *key, *examples[key]
                )
                for key, count in found.most_common()
            ),
        )

    def test_fresh(self):
        self.check(fresh=True, delay=False)

    def test_outdated(self):
        self.check(fresh=False, delay=False)

    def test_fresh_delayed(self):
        self.check(fresh=True, delay=True)

    def test_outdated_delayed(self):
        self.check(fresh=False, delay=True)

    def test_delayed_move_below_itself(self):
        for model in self.models:
            for how in ("save", "move_to"):
                with self.subTest(model=model.__name__, how=how):
                    parent = model.objects.create(name="a")
                    child = model.objects.create(name="b", parent=parent)
                    parent = model.objects.get(pk=parent.pk)
                    child = model.objects.get(pk=child.pk)
                    with (
                        self.assertRaises(InvalidMove),
                        transaction.atomic(),
                        model.objects.delay_mptt_updates(),
                    ):
                        if how == "save":
                            parent.parent = child
                            parent.save()
                        else:
                            parent.move_to(child)
