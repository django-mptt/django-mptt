==========
Change log
==========

Next version
============

- ``TreeManager.add_related_count()`` (and ``drilldown_tree_for_node`` with
  ``count``) raised ``AttributeError`` for related models without an
  ``objects`` manager. It now uses the related model's default manager.
- ``MPTTModel.get_children()``, ``get_siblings()``, ``get_descendants()``,
  ``get_family()``, ``get_leafnodes()`` and ``TreeManager.root_nodes()``
  returned nodes in database order instead of tree order when the tree
  manager's ``get_queryset()`` didn't keep the tree ordering (e.g. an
  override not calling ``super()``), so ``get_children()`` disagreed with
  ``get_next_sibling()``. They now order by tree if the queryset isn't
  ordered at all; an ordering set by the manager or ``Meta.ordering`` is
  kept.
- ``TreeManager.check_tree()`` checks the stored MPTT fields against the
  parent links without changing anything and returns one message per broken
  tree. The docs show how to run it as a Django system check.
- ``TreeManager.build_tree_nodes()`` with a ``target`` positioned the top
  record below or next to the target but left its parent empty unless the
  data contained it, so the tree was broken after ``bulk_create()``. The top
  record's parent is now set from ``target`` and ``position``.
- ``MPTTModel.save()`` now also refreshes the new parent's tree fields from
  the database before moving, so reparenting onto a stale parent instance
  no longer corrupts the tree (#872).
- **Backwards incompatible:** ``node_moved`` was sent by
  ``MPTTModel.save()`` before the node was saved, so receivers saw the old
  parent in the database, and also when the save failed. It is now sent
  after the save, like ``move_node()`` does. Changes a receiver makes to
  ``instance`` are no longer saved by that ``save()``, the receiver has to
  save them itself (#873).
- ``MPTTModel.save()``, ``TreeManager.move_node()`` (and ``move_to()``) and
  ``TreeManager.insert_node(save=True)`` (and ``insert_at(save=True)``) ran
  their tree SQL outside a transaction, so a save failing afterwards (a
  raising ``pre_save`` handler, a constraint violation) left the tree
  shifted. Inserts and moves now run the tree SQL and the save in one
  ``transaction.atomic()`` on the database they are written to, which costs
  two queries (``SAVEPOINT``/``RELEASE``) inside a transaction. ``node_moved``
  is sent inside that transaction, so a receiver raising an exception rolls
  the move back too. On failure the
  node's in-memory state is restored, so the call can simply be repeated;
  after a failed ``insert_node(save=True)`` that means repeating
  ``insert_node()``, a plain ``save()`` inserts at the default position
  (#871).
- **Backwards incompatible:** because of the above, a raising ``post_save``
  handler now rolls back inserts and moves (the row and the tree changes).
  Saves of unmoved nodes, and inserts that run no tree SQL (nodes prepared
  with ``insert_node(save=False)``, most inserts inside
  ``delay_mptt_updates()``), get no transaction and keep their row, as in
  plain Django (#871).
- ``MPTTModel.save()`` inside ``delay_mptt_updates()`` closed the gap of a
  root node made a child even if the save failed, giving two trees the same
  ``tree_id``. The gap is now left open, see below (#871).
- ``MPTTModel.save()`` of a node prepared with ``insert_node(save=False)``
  whose ``post_save`` handler raised left the node looking unsaved to
  django-mptt; saving it again raised ``InvalidMove`` (#871).
- ``MPTTModel.delete()`` of an instance not loaded from the database (e.g.
  ``Model(pk=pk).delete()``) closed the gap in a transaction on the database
  for reads instead of the one for writes when a database router
  distinguishes them, so a refused delete left the gap closed (#874).
- ``TreeManager.move_node()`` (and ``move_to()``) left the target instance
  with its tree fields from before the move, so e.g. ``target.get_children()``
  right after moving a node below a leaf returned nothing. The target's tree
  fields are now reloaded after the move, before ``node_moved`` is sent.
- ``MPTTModel.save()``, ``delete()``, ``insert_at()`` and
  ``TreeManager.move_node()`` (``move_to()``) and ``insert_node()`` ran the
  tree updates, and the reads they depend on, on the database the instance
  was loaded from, while Django wrote the row to the database the router
  picks for writes. With a read-replica router the tree was changed on the
  replica (or the update failed there) and the primary's tree broke. They now
  use the write database, like Django: ``using`` if given, else
  ``router.db_for_write()``, which without routers is still the database the
  instance was loaded from. ``delete(using=...)`` now respects ``using``.
  Like after Django's ``save()``, the instance stays bound to the write
  database (#875).
- ``MPTTModel.save()`` wrote ``parent_id`` without moving the node, or
  moved the node without writing ``parent_id``, leaving the two
  inconsistent: an outdated instance (e.g. loaded before another request
  moved the node) put back its old parent on any save, and
  ``save(update_fields=[...])`` without the parent moved the node anyway.
  ``save()`` now writes the parent only together with a move, doesn't move
  a node whose parent and ``order_insertion_by`` fields aren't part of
  ``update_fields`` (a later save still moves it), and skips the save for an
  empty ``update_fields`` like Django's ``Model.save()``, which also no
  longer sends ``pre_save``/``post_save`` (#878).
- ``MPTTModel.save()`` corrupted the tree when it moved a node which had been
  changed from a root node to a child node through another instance since it
  was loaded: it reloaded the node's position but not its old parent, and
  moved the node as if it was still a root node. After a
  ``refresh_from_db()`` it could raise ``InvalidMove`` instead. The old
  parent is now reloaded too, in the same query.
- ``MPTTModel.save()`` corrupted the tree instead of raising ``InvalidMove``
  when the parent was set to another, outdated instance of the node itself.
- ``MPTTModel.save(update_fields=[...])`` with an ``order_insertion_by`` field
  but without the parent moved a node with a changed parent below the new
  parent without writing ``parent_id``. The parent is now saved as well.
- ``TreeManager.delay_mptt_updates()``: saving or moving an outdated instance
  inside the block, even just renaming it, wrote its old position and parent
  back, and ``save(update_fields=["parent"])`` lost the node's new position.
  The rebuild then left a broken tree or raised ``RuntimeError``. Saves and
  moves now go by the stored position and parent, as outside the block, which
  costs one to three more queries by primary key per moved node.
- ``TreeManager.delay_mptt_updates()``: moving a node below itself or one of
  its descendants inside the block now raises ``InvalidMove``. Before, the
  nodes ended up in a cycle without a root node, which ``rebuild()`` can't
  repair.
- ``MPTTModel.save()`` of a new node which failed inside
  ``delay_mptt_updates()`` (e.g. because of a unique constraint) made a later
  ``save()`` of the same instance reuse the position from the failed one. If
  the tree had changed since, it was corrupted.
- ``MPTTModel.save()`` making a root node a child inside
  ``delay_mptt_updates()`` now sends ``node_moved``, like all other moves, and
  no longer renumbers the trees after it: like outside the block, its former
  ``tree_id`` stays unused.
- ``TreeManager.move_node()`` (``move_to()``) and ``insert_node()``
  (``insert_at()``) with ``left`` or ``right`` used the target's parent in
  memory. If that was outdated or not saved yet, the node ended up below the
  wrong parent, or the tree was corrupted. The stored parent is now used.
- ``MPTTModel.save()`` no longer writes the tree fields again when it moves a
  node, so ``pre_save`` and ``post_save`` receivers get ``update_fields`` for
  moves too, as they already did for all other saves of existing nodes.
- ``MPTTModel.save()``, ``delete()`` and ``TreeManager.insert_node()`` raised
  ``InvalidMove`` or ``TypeError`` for valid writes, ``delete()`` even after
  deleting the row, when instances reachable through cached parents were
  outdated, deleted or had an unsaved invalid parent.
- ``{% drilldown_tree_for_node %}`` raised ``LookupError`` for an unknown model
  in ``count app_label.Model.field`` and ``ValueError`` for a spec without
  exactly two dots, instead of ``TemplateSyntaxError``. Its check for an
  unknown model was dead code: ``apps.get_model()`` never returns ``None``.
- ``MPTTModel.save()`` of a deleted instance, or of a copy made by only
  setting ``pk = None``, raised ``ValueError: Cannot force an update in
  save() with no primary key``. Like in plain Django, such an instance is
  now inserted as a new node.
- Trees whose parent foreign key has a ``to_field`` other than the primary
  key: moving a node with descendants inside ``delay_mptt_updates()`` broke the
  tree, moving it below one of them wasn't refused, ``move_to()`` raised
  ``InvalidMove`` for root nodes or put nodes last whatever the position, and
  ``get_siblings()``, ``get_next_sibling()`` and ``get_previous_sibling()``
  raised ``ValueError`` or found no siblings.
- Multiple databases: ``insert_node()`` and ``move_node()`` of a manager bound
  to a database (``db_manager("other")``) changed the tree there but could save
  the node to another database, which broke the tree in one of them. The node
  is now bound to the manager's database, also for a later ``save()`` after
  ``insert_node(save=False)``. ``get_descendants()`` and ``get_ancestors()`` of
  a queryset with ``using("other")`` looked up the result in the default
  database, and ``MoveNodeForm`` offered targets from there.
- New system check ``mptt.W001``: warns if the parent field of a tree uses an
  ``on_delete`` like ``SET_NULL``. When a node was deleted, Django changed the
  parent of its children without moving them, which broke the tree. Use
  ``CASCADE``, ``PROTECT`` or ``RESTRICT``, and see the docs for how to keep the
  children.
- **Backwards incompatible:** ``TreeManager.rebuild()`` and
  ``partial_rebuild()`` no longer accept arbitrary filters, only ``tree_id``.
  They were undocumented and broke trees: ``rebuild(name="x")`` numbered the
  matching trees from 1, although other trees had these ids already, and
  left out children not matching the filter. ``rebuild(tree_id=...)`` now
  raises ``RuntimeError`` if several root nodes have that ``tree_id``, like
  ``partial_rebuild()``; it gave them the ids of the following trees.
- ``TreeManager.delay_mptt_updates()`` now keeps the positions of nodes moved
  or inserted next to or below other nodes in the block, e.g. with
  ``move_to(target, "left")`` or just ``move_to(target)``. They ended up
  somewhere among their siblings. Costs one more query per node, not for
  models with ``order_insertion_by`` (#859).
- ``move_to()``, ``insert_at()`` and the ``TreeManager`` methods
  ``move_node()``, ``insert_node()`` and ``build_tree_nodes()`` now always raise
  ``ValueError`` for an unknown ``position``. ``build_tree_nodes()`` treated it
  as ``last-child``, the others ignored it if ``target`` was ``None``.
- The public methods and functions have type hints where they are simple. The
  package isn't marked as typed (``py.typed``), so mypy still ignores them;
  editors and Pyright use them.
- ``MPTTModel[GenreQuerySet]`` tells type checkers which querysets
  ``get_children()`` and similar methods return. Optional, without any effect at
  runtime. The docs have a recipe for using type hints.
- ``MPTTModel.refresh_from_db()`` didn't update the parent and
  ``order_insertion_by`` values ``save()`` compares against to detect a move.
  After a refresh of a node moved elsewhere in the meantime, ``save()`` moved
  it again (re-sorting its siblings), and moving it back to its old parent
  corrupted the tree. Loading a deferred parent or ``order_insertion_by``
  field made ``save()`` move the node and send ``node_moved`` although
  nothing had changed. Reloaded fields now become the new baseline (#877).
  This also means that ``save()`` after ``refresh_from_db()`` no longer moves
  a node whose parent or order fields were changed with
  ``QuerySet.update()``, as it never did for freshly loaded instances. Use
  ``rebuild()`` after such updates.
- ``MPTTModel.save()`` ignored a new parent if the instance had been loaded
  without its parent (``only()``, ``defer()``) and the model has no
  ``order_insertion_by``.
- ``MPTTModel.refresh_from_db()`` of one of the tree fields now reloads all four
  of them. Django loads deferred fields through it, one by one, so after
  ``only("name")`` a node could get ``lft`` and ``rght`` from before and after
  a change of the tree. Methods like ``get_ancestors()`` also need fewer
  queries for such nodes.
- ``MPTTModel.save()`` of a node which isn't moved loaded all deferred fields
  (``only()``, ``defer()``) and wrote them back, which could overwrite changes
  made in between. They are now left out, as in plain Django and for moves,
  also of the ``update_fields`` which ``pre_save`` and ``post_save`` receivers
  get.
- ``MPTTModel.refresh_from_db()`` without ``fields`` now drops the children
  cached by ``get_cached_trees()`` and ``{% recursetree %}``, like Django does
  with prefetched objects. ``get_children()`` returned the outdated ones.
- ``mptt.models.classproperty`` and ``mptt.models.classpropertytype`` are
  removed. They were unused, and unusable: using ``classproperty`` as a
  decorator raised ``TypeError: 'classpropertytype' object is not callable``.
- ``order_insertion_by`` with a nullable field on PostgreSQL (and Oracle):
  NULL counts as the smallest value when a node is inserted or moved, but the
  sibling to insert before was picked with the database's sorting, which puts
  NULLs last, so nodes ended up in the wrong place. ``TreeManager.rebuild()``
  sorted NULLs last too. Both now sort NULLs first, last with a ``-`` field,
  as SQLite and MySQL always did. After updating, rebuild the trees of such
  models on PostgreSQL to fix positions taken before.
- ``order_insertion_by`` with a descending (``-``) nullable field: a node with
  a value was inserted after its siblings with NULL instead of before them,
  and a node with NULL before the other NULLs instead of after them, unlike
  other equal values.

0.25 (2026-12-20)
=================

- ``MPTTModel.get_next_sibling()`` returned an arbitrary later sibling when
  the tree manager's ``get_queryset()`` didn't keep the tree order (e.g. an
  override not calling ``super()``). It now orders explicitly, like
  ``get_previous_sibling()``.
- ``TreeManager.move_node()`` with ``left`` or ``right`` of a root node moved
  the node to the wrong position or not at all when root nodes were hidden
  by the default manager's filter, or when the manager didn't keep the tree
  order. Finding the neighbouring tree now sees all root nodes.
- ``DraggableMPTTAdmin`` also requires the new parent of a node moved
  "left" or "right" of another node to be in the admin's ``get_queryset()``.
  Before, admins restricting ``get_queryset()`` to a subtree let users move
  nodes below a parent hidden from them.
- ``MPTTModel.delete()`` corrupted the tree when the node's row was already
  gone, e.g. when deleting a list of nodes containing a node and one of its
  descendants, or two instances of the same node. It closed a gap using the
  instance's outdated tree fields, and crashed if the cached parent had been
  deleted before. Such deletes now leave the tree fields alone.

0.24 (2026-12-19)
=================

- ``MPTTModel.save()``, ``MPTTModel.delete()`` and ``TreeManager.move_node()``
  reload the tree fields without instantiating the model. With
  ``refresh_from_db()``, a custom ``__init__`` or a ``post_init`` handler
  reading another field made Django copy that field's database value over
  unsaved changes, which were then lost when moving the node to another
  parent.

0.23.1 (2026-12-18)
===================

- ``MPTTModelAdmin`` made foreign keys to MPTT models optional in the admin
  even when the model field has ``blank=False``, so clearing them passed the
  form validation.
- ``DraggableMPTTAdmin`` crashed with a server error when moving nodes of
  models with UUID primary keys and a malformed ``cut_item`` or
  ``pasted_on`` pk.

0.23 (2026-12-17)
=================

- ``DraggableMPTTAdmin`` now also requires the change permission on the new
  parent when moving a node (this only matters with object permissions).
- Added ``DraggableMPTTAdmin.move_node(request, cut_item, pasted_on,
  position)``, which can be overridden to validate moves (raise
  ``InvalidMove``) or to do more work after moving a node.
- ``DraggableMPTTAdmin``'s JavaScript uses ``.on()`` and ``.off()`` instead of
  ``.bind()`` and ``.unbind()``, which jQuery 4 removes.
- ``DraggableMPTTAdmin``'s JavaScript now ends a drag on every mouseup.
  Releasing a drag handle before a drop target was found left the drag
  running, so the next click anywhere moved the node. The Escape handler is
  no longer added again on every drag, and other ``mousemove`` and
  ``mouseup`` handlers on ``<body>`` are left alone.
- ``TreeManager.add_related_count(cumulative=True)``,
  ``TreeManager.build_tree_nodes(target=...)`` and ``print_debug_info()``
  crashed for models with custom ``tree_id_attr`` or ``left_attr`` names.
- ``MoveNodeForm.save()`` raised a ``TypeError`` instead of re-raising
  ``InvalidMove`` with the error added to the form.
- ``MPTTModel.get_ancestors(ascending=True)`` returned the root first for
  nodes from ``get_cached_trees()``, ``cache_tree_children`` or
  ``recursetree``. The cached ancestors are also only used now when the
  cached trees start at the root level.
- ``MPTTModel.delete()`` left a too large ``rght`` on the cached parent
  instance (and its cached ancestors) when the deleted node had
  descendants.
- ``MPTTModel.save()`` no longer moves a node and sends ``node_moved`` when
  an ``order_insertion_by`` field was deferred and is still unloaded.
- ``order_insertion_by`` with several fields ignored the later fields for
  nodes whose earlier field is ``NULL``: the filter compared the later
  siblings' field with ``False`` instead of ``IS NULL``.
- ``order_insertion_by`` no longer appends a node as the last child when the
  parent instance passed in is stale and doesn't know about its children
  yet. This costs one query when inserting the first child of a parent.
- ``TreeRelatedFieldListFilter`` matched the wrong rows on Django 5.0 and
  newer when a descendant's id had more than one digit, ignored
  ``to_field`` foreign keys when filtering by hierarchy, and crashed with a
  server error for unknown or invalid ids instead of showing Django's
  invalid lookup message.
- ``MPTTModelAdmin``'s ``delete_selected`` action now does Django's checks
  before deleting: it refuses when the user may not delete objects removed
  by cascade, and shows the confirmation page listing protected objects
  instead of failing with a ``ProtectedError``.
- ``MPTTModel.move_to()`` and ``TreeManager.move_node()`` now run all
  queries on the node's database. Before, part of the move went to the
  default database and corrupted the trees in both. The instance methods
  reading the tree (``get_children()``, ``get_descendants()``,
  ``get_next_sibling()`` etc.) also query the instance's database now
  instead of the default one.
- ``TreeManager.delay_mptt_updates()`` lost the descendants of a node moved
  to another tree, to the root level, or of a root node moved below another
  node: they kept their old ``tree_id``, so the rebuild at the end found
  them in neither tree. Each move inside the block now costs one more query.
- ``TreeManager.move_node()`` inside ``delay_mptt_updates()`` no longer
  ignores the position relative to a root node. ``save()`` saw the changed
  parent and moved the node again, making it the last root node.
- ``{% full_tree_for_model %}`` raises ``TemplateSyntaxError`` for unknown
  or malformed model names as intended, instead of ``LookupError`` or
  ``ValueError``.
- ``MoveNodeForm`` lists ``valid_targets`` in tree order, so the indented
  labels match the tree also when the queryset is ordered differently
  (#862).
- ``{% drilldown_tree_for_node %}`` raises ``TemplateSyntaxError`` for four
  or nine arguments without ``all_descendants`` as the fourth argument
  instead of silently ignoring the arguments (#863).
- ``delay_mptt_updates()`` no longer rebuilds an extra tree after a root
  node was moved below another node (#864).
- ``TreeManager.build_tree_nodes()`` with a root node as ``target`` and
  position ``left`` or ``right`` builds a new tree next to the target's
  instead of a second root node in the target's tree (#860).
- ``TreeManager.add_related_count()`` counts each related object once.
  With ``cumulative=True`` and a many-to-many field, an object linked to
  several nodes of a subtree was counted once per link (#861). This also
  changes the counts of ``{% drilldown_tree_for_node ... cumulative ... %}``.

0.22 (2026-11-21)
=================

- Added support for Python 3.15 (with Django 6.1 and newer).
- ``MPTTModelAdmin.get_actions()`` accepts Django 6.1's ``action_location``
  argument and keeps the ``Action`` object for ``delete_selected``, which
  silences Django's deprecation warnings for overriding ``get_actions()``
  and unpacking action tuples.
- ``MPTTModel.delete()`` no longer shifts the tree when Django refuses the
  delete because of a ``PROTECT`` or ``RESTRICT`` foreign key; closing the
  gap and deleting now happen in one transaction (#855).
- ``MPTTModel.save()`` now inserts a copy made with ``pk = None`` and
  ``_state.adding = True`` as a new node instead of writing it over the
  original's tree position (#856). Preset tree fields of new nodes are only
  kept when they were set up by ``insert_node()`` or ``insert_at()``.
- ``get_cached_trees()`` no longer scans the whole parent level for every
  node, which made it quadratic for wide trees (#857).
- ``TreeManager.rebuild()`` and ``partial_rebuild()`` only write nodes whose
  tree fields actually change (#858).

0.21.1 (2026-11-03)
===================

- ``TreeRelatedFieldListFilter`` now reuses Django's
  ``RelatedFieldListFilter.queryset()`` instead of an outdated copy of it,
  which fixes the filter on Django 5 and newer (#854).

0.21 (2026-10-27)
=================

- Fixed tree methods of proxy models with a filtering custom manager (e.g.
  ``get_queryset().filter(level=2)``) only seeing the filtered rows: e.g.
  ``get_root()`` raised ``DoesNotExist``, and inserting nodes through such a
  manager corrupted the tree. Tree operations now use an unfiltered tree
  manager bound to the proxy model, so they still return proxy instances
  (fixes #853, regression in 0.19).
- ``TreeManager.db_manager()`` now passes the database on to the manager
  that proxy and multi-table inheritance models delegate tree operations to.
- Tree writes (inserting, moving and deleting nodes, ``rebuild()``,
  ``partial_rebuild()``, ``build_tree_nodes()``) now always see every row,
  even if the model's tree manager is a ``TreeManager`` subclass which
  filters ``get_queryset()``. Previously, hidden nodes could lead to crashes
  or a corrupted tree, e.g. duplicate tree ids or child nodes left behind
  in the wrong tree. Positions for ``order_insertion_by`` now also take
  hidden siblings into account. Read methods such as ``get_children()``
  still apply the filter.

0.20 (2026-10-20)
=================

- ``DraggableMPTTAdmin`` now uses ``Script(src, **attrs)`` instead of the
  deprecated ``JS(src, {...})`` form of django-js-asset, and requires
  ``django-js-asset>=4.0``.

0.19.1 (2026-10-16)
===================

- Fixed ``move_to()`` / ``TreeManager.move_node()`` corrupting the tree when
  the node or the target instance was loaded before other nodes were moved;
  their tree fields (and the node's parent) are now reloaded from the
  database before the move (#257, #568).
- Fixed ``delay_mptt_updates()`` leaving a gap in the old tree when a node
  was moved out of it; the old tree is now rebuilt as well when the block
  exits (fixes #483).
- Documented why ``transaction.atomic()`` alone does not prevent concurrent
  writes from corrupting the tree and how to serialize tree writes.

0.19 (2026-10-16)
=================

- Added support for Python 3.14, Django 6.0 and Django 6.1.
- Fixed ``is_root_node()`` incorrectly returning ``True`` for unsaved instances
  that have a parent assigned but not yet saved (fixes #617).
- Fixed ``_is_saved()`` always returning ``True`` for models with a UUID primary
  key or any other auto-generated non-``None`` PK by using ``_state.adding``
  instead of checking ``pk is None`` (fixes #514).
- Removed the unnecessary ``get_absolute_url()`` call per row in
  ``DraggableMPTTAdmin.tree_actions()``; the resulting ``data-url`` attribute
  was not used by the drag-and-drop JavaScript and caused N+1 queries when
  ``get_absolute_url()`` traversed the tree (fixes #782).
- Fixed ``delete_selected_tree`` admin action crashing with
  ``CantDisableUpdates`` when used with a proxy model; it now correctly calls
  ``delay_mptt_updates()`` on the underlying concrete model (fixes #615).
- Fixed ``save(using=...)`` and ``delete(using=...)`` ignoring the specified
  database for MPTT tree management queries; they now route raw SQL and
  queryset operations to the correct database instead of always falling
  back to ``default`` (fixes #685).
- Fixed duplicate ``tree_id`` values when saving a root node after changing
  its ``order_insertion_by`` field while other root nodes have already been
  reshuffled since the instance was loaded. The MPTT tree fields are now
  refreshed from the database before the repositioning move so that
  ``_make_sibling_of_root_node`` operates on the correct rows (fixes #687).
- Fixed ``TreeRelatedFieldListFilter`` crashing with a ``KeyError`` when the
  foreign key uses ``to_field`` pointing to a non-PK field; both
  ``field_choices()`` and ``queryset()`` now look up related objects by the
  referenced field rather than always assuming ``pk`` (fixes #693).
- Fixed ``get_queryset_descendants()`` and ``get_queryset_ancestors()``
  incorrectly including contiguous input siblings in their results when the
  bounding-box range spanned intermediate siblings; a level constraint is now
  added to each range filter (fixes #517).
- Fixed ``get_family()`` bypassing the ``_base_manager`` delegation used by
  MTI-based models such as django-polymorphic-tree (fixes #709).
- Fixed ``get_ancestors()``, ``get_descendants()``, ``get_children()`` and
  related methods returning instances of the concrete model instead of the
  proxy model when called on a proxy model instance. The tree manager for
  proxy models no longer delegates queryset operations to the concrete model's
  manager, since proxy models share the same database table (fixes #802).
- Fixed ``get_children()`` issuing a slow ``pk__in`` query after
  ``get_cached_trees()``; it now filters by parent and reuses the cached
  children as the queryset's result cache (fixes #587).
- Fixed validation errors from ``list_editable`` forms not being shown in the
  MPTT admin change list; ``mptt_results()`` now yields Django's
  ``ResultList`` so the template can access the row's form (fixes #726).
- Fixed the model_bakery guard crashing with an ``IndexError`` on Windows
  because it split the caller's path on ``/`` (#852).

0.18 (2025-08-26)
=================

- Fixed the way indexes are defined for Django 5 and better.

0.17 (2025-04-04)
=================

- Added support for Python 3.13 and Django 5.1 and 5.2.
- Dropped Django < 4.2.

0.16 (2024-01-16)
=================

- Fixed ``get_cached_trees`` if there are multiple trees in the queryset.
- Added support for Python 3.12, Django 5.0.
- Added codespell and ruff checks to the CI.
- Fixed rebuilding using custom managers not named ``objects``.


0.15 (2023-09-27)
=================

- **Since I unfortunately still depend on django-mptt in prehistoric projects I
  took it upon me to make it runnable again. This doesn't mean I want to
  maintain the package.**
- Added Django 4.2.
- Dropped Python < 3.9, Django < 3.2.
- Started using ruff and more rules.
- Dropped the ``index_together`` check on Django 5 and better. Django 5 only
  supports ``Meta.indexes``.
- Optimized tree rebuilding.
- Added support for the Django admin theme switcher.
- Switched to hatchling.


0.14 (2022-09-27)
=================

- Merged the ``docs/upgrade.rst`` file into the main ``CHANGELOG.rst``.
- Fixed the Sphinx autodoc configuration to also work locally. Ensured that
  readthedocs is able to build the docs again.
- Fixed a bug where ``DraggableMPTTAdmin`` assumed that the user model's
  primary key is called ``id``.
- Ensured that we do not install the ``tests.myapp`` package.
- Added dark mode support to the draggable model admin.
- Started using pre-commit, for the fun of it.


0.13 (2021-08-20) — 0.13.4 (2021-09-27)
========================================

- **MARKED THE PROJECT AS UNMAINTAINED, WHICH IT STILL IS**
- Reformatted everything using black, isort etc.
- Switched from Travis CI to GitHub actions.
- Switched to a declarative setup.
- Verified compatibility with Django up to 3.2 and Python up to 3.9. Dropped
  compatibility guarantees (ha!) with anything older than Django 2.2 and Python
  3.6.
- Renamed the main development branch to main.
- Fixed a problem where our ``_get_user_field_names`` mistakenly returned
  abstract fields.
- Added a workaround for the ``default_app_config`` warning.
- Changed saving to always call ``get_ordered_insertion_target`` when using
  ordered insertion.
- Made it possible to override the starting level when using the tree node
  choice field.


0.12 (2021-03-04)
=================

- Add support for Django 3.1
- Drop support for Django 1.11.
- Drop support for Python 3.5.
- Fix an issue where the `rebuild()` method would not work correctly if you were using multiple databases.
- Update spanish translations.

0.11 (2020-01-18)
=================

- Add support for Django 3.0.
- Add support for Python 3.8.
- Add an admin log message when moving nodes when using the `DraggableMPTTAdmin` admin method.
- Fix `_is_saved` returning `False` when `pk == 0`.
- Add an `all_descendants` argument to `drilldown_tree_for_node`.
- Add traditional Chinese localization.
- properly log error user messages at the error level in the admin.

0.10 (2019-04-13)
=================

- Drop support for Pythons 3.4 and Python 2.
- Add support for Python 3.7.
- Add support for Django 2.1 and 2.2.
- Fix `get_cached_trees` to cleanly handle cases where nodes' parents were not included in the original queryset.
- Add a `build_tree_nodes` method to the `TreeManager` Model manager to allow for efficient bulk inserting of a tree (as represented by a bulk dictionary).

0.9.1 (2018-08-02)
==================

Support for Python 3.3 has been removed.
Support for Django 2.1 has been added, support for Django<1.11 is removed.
Support for deprecated South has been removed.

Some updates have been made on the documentation such as:

- Misc updates in the docs (formatting)
- Added italian translation
- Remove unnecessary `db_index=True` from doc examples
- Include on_delete in all TreeForeignKey examples in docs
- Use https:// URLs throughout docs where available
- Document project as stable and ready for use in production
- Add an example of add_related_count usage with the admin
- Updates README.rst with svg badge
- Update tutorial

Bug fixes:

- Fix django-grappelli rendering bug (#661)
- Fixing MPTT models (use explicit db)

Misc:

- Update pypi.python.org URL to pypi.org
- Remove redundant tox.ini options that respecify defaults
- Remove unused argument from `_inter_tree_move_and_close_gap()`
- Trim trailing white space throughout the project
- Pass python_requires argument to setuptools
- Added MpttConfig
- Add test case to support ancestor coercion callbacks.
- Extend tree_item_iterator with ancestor coercion callback.

0.9.0 (2017-12-09)
==================

Now supports django 1.11 and 2.0.

Removed tests for unsupported django versions (django 1.9, 1.10)

0.8.6 (2016-08-23)
==================

Now supports django 1.10. After upgrading, you may come across this error when running migrations::

    Unhandled exception in thread started by <function wrapper at 0x7f32e681faa0>
    Traceback (most recent call last):
      #...
      File "venv/lib/python2.7/site-packages/django/db/models/manager.py", line 120, in contribute_to_class
        setattr(model, name, ManagerDescriptor(self))
    AttributeError: can't set attribute

To fix this, please replace ``._default_manager`` in your historic migrations with ``.objects``. For more detailed information see `#469`_, `#498`_

.. _`#469`: https://github.com/django-mptt/django-mptt/issues/469
.. _`#498`: https://github.com/django-mptt/django-mptt/issues/498

0.8.0 (2015-12-21)
==================

Dropped support for old Django versions and Python 2.6
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Unsupported versions of django (1.4, 1.5, 1.6, 1.7) are no longer supported, and Python 2.6 is no longer supported.

These versions of python/django no longer receive security patches. You should upgrade to Python 2.7 and Django 1.8+.

Django 1.9 support has been added.

0.7.0 (2015-04-04)
==================

Dropped support for Django 1.5, Added support for 1.8
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Django 1.5 support has been removed since django 1.5 is not supported upstream any longer.

Django 1.8 support has been added.

Deprecated: Calling ``recursetree``/``cache_tree_children`` with incorrectly-ordered querysets
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Previously, when given a queryset argument, ``cache_tree_children`` called ``.order_by`` to ensure that the queryset
was in the correct order. In 0.7, calling ``cache_tree_children`` with an incorrectly-ordered queryset will cause a deprecation warning. In 0.8, it will raise an error.

This also applies to ``recursetree``, since it calls ``cache_tree_children``.

This probably doesn't affect many usages, since the default ordering for mptt models will work fine.

Minor: ``TreeManager.get_queryset`` no longer provided on Django < 1.6
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Django renamed ``get_query_set`` to ``get_queryset`` in Django 1.6. For backward compatibility django-mptt had both methods
available for 1.4-1.5 users.

This has been removed. You should use ``get_query_set`` on Django 1.4-1.5, and ``get_queryset`` if you're on 1.6+.

Removed FeinCMSModelAdmin
~~~~~~~~~~~~~~~~~~~~~~~~~

Deprecated in 0.6.0, this has now been removed.

0.6.0 (2013-08-07)
==================

mptt now requires Python 2.6+, and supports Python 3.2+
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

mptt 0.6 drops support for both Python 2.4 and 2.5.

This was done to make it easier to support Python 3, as well as support the new context managers (delay_mptt_updates and disable_mptt_updates).

If you absolutely can't upgrade your Python version, you'll need to stick to mptt 0.5.5 until you can.

No more implicit ``empty_label=True`` on form fields
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Until 0.5, ``TreeNodeChoiceField`` and ``TreeNodeMultipleChoiceField`` implicitly set ``empty_label=True``.
This was around since a long time ago, for unknown reasons. It has been removed in 0.6.0 as it caused occasional headaches for users.

If you were relying on this behavior, you'll need to explicitly pass ``empty_label=True`` to any of those fields you use,
otherwise you will start seeing new '--------' choices appearing in them.

Deprecated FeinCMSModelAdmin
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

If you were using ``mptt.admin.FeinCMSModelAdmin``, you should switch to using
``feincms.admin.tree_editor.TreeEditor`` instead, or you'll get a loud deprecation warning.

0.4.2 (2010-11-01) to 0.5.5 (2012-12-10)
==========================================

``TreeManager`` is now the default manager, ``YourModel.tree`` removed
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

In 0.5, ``TreeManager`` now behaves just like a normal django manager. If you don't override anything,
you'll now get a ``TreeManager`` by default (``.objects``.)

Before 0.5, ``.tree`` was the default name for the ``TreeManager``. That's been removed, so we recommend
updating your code to use ``.objects``.

If you don't want to update ``.tree`` to ``.objects`` everywhere just yet, you should add an explicit ``TreeManager``
to your models::

    objects = tree = TreeManager()

``save(raw=True)`` keyword argument removed
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

In earlier versions, MPTTModel.save() had a ``raw`` keyword argument.
If True, the MPTT fields would not be updated during the save.
This (undocumented) argument has now been removed.

``_meta`` attributes moved to ``_mptt_meta``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

In 0.4, we deprecated all these attributes on model._meta. These have now been removed::

    MyModel._meta.left_attr
    MyModel._meta.right_attr
    MyModel._meta.tree_id_attr
    MyModel._meta.level_attr
    MyModel._meta.tree_manager_attr
    MyModel._meta.parent_attr
    MyModel._meta.order_insertion_by

If you're still using any of these, you'll need to update by simply renaming ``_meta`` to ``_mptt_meta``.

Running the tests
~~~~~~~~~~~~~~~~~

Tests are now run with::

    cd tests/
    ./runtests.sh

The previous method (``python setup.py test``) no longer works since we switched to plain distutils.

0.3 (2010-04-12) to 0.4.2 (2010-11-01)
========================================


Model changes
~~~~~~~~~~~~~

MPTT attributes on ``MyModel._meta`` deprecated, moved to ``MyModel._mptt_meta``
----------------------------------------------------------------------------------

Most people won't need to worry about this, but if you're using any of the following, note that these are deprecated and will be removed in 0.5::

    MyModel._meta.left_attr
    MyModel._meta.right_attr
    MyModel._meta.tree_id_attr
    MyModel._meta.level_attr
    MyModel._meta.tree_manager_attr
    MyModel._meta.parent_attr
    MyModel._meta.order_insertion_by

They'll continue to work as previously for now, but you should upgrade your code if you can. Simply replace ``_meta`` with ``_mptt_meta``.


Use model inheritance where possible
------------------------------------

The preferred way to do model registration in ``django-mptt`` 0.4 is via model inheritance.

Suppose you start with this::

    class Node(models.Model):
        ...

    mptt.register(Node, order_insertion_by=['name'], parent_attr='padre')


First, Make your model a subclass of ``MPTTModel``, instead of ``models.Model``::

    from mptt.models import MPTTModel

    class Node(MPTTModel):
        ...

Then remove your call to ``mptt.register()``. If you were passing it keyword arguments, you should add them to an ``MPTTMeta`` inner class on the model::

    class Node(MPTTModel):
        ...
        class MPTTMeta:
            order_insertion_by = ['name']
            parent_attr = 'padre'

If necessary you can still use ``mptt.register``. It was removed in 0.4.0 but restored in 0.4.2, since people reported use cases that didn't work without it.)

For instance, if you need to register models where the code isn't under your control, you'll need to use ``mptt.register()``.

Behind the scenes, ``mptt.register()`` in 0.4 will actually add MPTTModel to ``Node.__bases__``,
thus achieving the same result as subclassing ``MPTTModel``.
If you're already inheriting from something other than ``Model``, that means multiple inheritance.

You're probably all upgraded at this point :) A couple more notes for more complex scenarios:


More complicated scenarios
~~~~~~~~~~~~~~~~~~~~~~~~~~

What if I'm already inheriting from something?
----------------------------------------------

If your model is already a subclass of an abstract model, you should use multiple inheritance::

    class Node(MPTTModel, ParentModel):
        ...

You should always put MPTTModel as the first model base. This is because there's some
complicated metaclass stuff going on behind the scenes, and if Django's model metaclass
gets called before the MPTT one, strange things can happen.

Isn't multiple inheritance evil? Well, maybe. However, the
`Django model docs`_ don't forbid this, and as long as your other model doesn't have conflicting methods, it should be fine.

.. note::
   As always when dealing with multiple inheritance, approach with a bit of caution.

   Our brief testing says it works, but if you find that the Django internals are somehow
   breaking this approach for you, please `create an issue`_ with specifics.

.. _`create an issue`: https://github.com/django-mptt/django-mptt/issues
.. _`Django model docs`: https://docs.djangoproject.com/en/dev/topics/db/models/#multiple-inheritance


Compatibility with 0.3
----------------------

``MPTTModel`` was added in 0.4. If you're writing a library or reusable app that needs to work with 0.3,
you should use the ``mptt.register()`` function instead, as above.
