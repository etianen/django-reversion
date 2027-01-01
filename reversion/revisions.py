from contextvars import ContextVar
from collections import namedtuple, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from typing import Any
from django.apps import apps
from django.core import serializers
from django.core.exceptions import ObjectDoesNotExist
from django.db import models, transaction, router, connections
from django.db.models.query import QuerySet
from django.db.models.signals import post_save, m2m_changed
from django.utils.encoding import force_str
from django.utils import timezone
from reversion.errors import RevisionManagementError, RegistrationError
from reversion.signals import pre_revision_commit, post_revision_commit


_VersionOptions = namedtuple("VersionOptions", (
    "fields",
    "follow",
    "format",
    "for_concrete_model",
    "ignore_duplicates",
    "ignore_duplicates_exclude",
    "use_natural_foreign_keys",
    "object_id_field"
))


# The state of a revision, shared by the outermost block and all of its nested blocks.
@dataclass(eq=False, kw_only=True, slots=True)
class _RevisionState:
    user: Any
    comment: str
    date_created: datetime
    meta: list


# The state of a single block.
@dataclass(eq=False, kw_only=True, slots=True)
class _StackFrame:
    parent: "_StackFrame | None"
    manage_manually: bool
    state: _RevisionState
    db_versions: dict
    closed: bool


_frame = ContextVar("reversion-frame")


def is_active():
    frame = _frame.get(None)
    # A context copied inside a block still holds that block's frame after it exits.
    while frame is not None and frame.closed:
        frame = frame.parent
    return frame is not None


def _current_frame():
    if not is_active():
        raise RevisionManagementError("There is no active revision for this thread")
    frame = _frame.get()
    if frame.closed:
        raise RevisionManagementError("This context's revision block has exited, but an outer block is active")
    return frame


def _push_frame(manage_manually, using):
    if is_active():
        current_frame = _current_frame()
        # Share the versions with the outer frame, rather than copying them back on exit.
        db_versions = {**current_frame.db_versions}
        db_versions.setdefault(using, {})
        stack_frame = _StackFrame(
            parent=current_frame,
            manage_manually=manage_manually,
            state=current_frame.state,
            db_versions=db_versions,
            closed=False,
        )
    else:
        stack_frame = _StackFrame(
            parent=None,
            manage_manually=manage_manually,
            state=_RevisionState(
                user=None,
                comment="",
                date_created=timezone.now(),
                meta=[],
            ),
            db_versions={using: {}},
            closed=False,
        )
    return stack_frame, _frame.set(stack_frame)


def _pop_frame(stack_frame, token):
    stack_frame.closed = True
    _frame.reset(token)


def is_manage_manually():
    return _current_frame().manage_manually


def set_user(user):
    _current_frame().state.user = user


def get_user():
    return _current_frame().state.user


def set_comment(comment):
    _current_frame().state.comment = comment


def get_comment():
    return _current_frame().state.comment


def set_date_created(date_created):
    _current_frame().state.date_created = date_created


def get_date_created():
    return _current_frame().state.date_created


def add_meta(model, **values):
    _current_frame().state.meta.append((model, values))


def _follow_relations(obj):
    version_options = _get_options(obj.__class__)
    for follow_name in version_options.follow:
        try:
            follow_obj = getattr(obj, follow_name)
        except ObjectDoesNotExist:
            continue
        if isinstance(follow_obj, models.Model):
            yield follow_obj
        elif isinstance(follow_obj, (models.Manager, QuerySet)):
            yield from follow_obj.all()
        elif follow_obj is not None:
            raise RegistrationError("{name}.{follow_name} should be a Model or QuerySet".format(
                name=obj.__class__.__name__,
                follow_name=follow_name,
            ))


def _follow_relations_recursive(obj):
    def do_follow(obj):
        if obj not in relations:
            relations.add(obj)
            for related in _follow_relations(obj):
                do_follow(related)
    relations = set()
    do_follow(obj)
    return relations


def _comparison_fields(version, exclude):
    return {name: value for name, value in version._local_field_dict.items() if name not in exclude}


def _add_to_revision(obj, using, model_db, explicit):
    from reversion.models import Version
    # Exit early if the object is not fully-formed.
    if obj.pk is None:
        return
    version_options = _get_options(obj.__class__)
    content_type = _get_content_type(obj.__class__, using)
    object_id = force_str(getattr(obj, version_options.object_id_field))
    version_key = (content_type, object_id)
    # If the obj is already in the revision, stop now.
    db_versions = _current_frame().db_versions
    versions = db_versions[using]
    if version_key in versions and not explicit:
        return
    # Get the version data.
    version = Version(
        content_type=content_type,
        object_id=object_id,
        db=model_db,
        format=version_options.format,
        serialized_data=serializers.serialize(
            version_options.format,
            (obj,),
            fields=version_options.fields,
            use_natural_foreign_keys=version_options.use_natural_foreign_keys,
        ),
        object_repr=force_str(obj),
    )
    # If the version is a duplicate, stop now.
    if version_options.ignore_duplicates and explicit:
        previous_version = Version.objects.using(using).get_for_object_reference(
            obj.__class__, object_id, model_db=model_db
        ).first()
        exclude = version_options.ignore_duplicates_exclude
        if previous_version and _comparison_fields(previous_version, exclude) == _comparison_fields(version, exclude):
            return
    # Store the version.
    versions[version_key] = version
    # Follow relations.
    for follow_obj in _follow_relations(obj):
        _add_to_revision(follow_obj, using, model_db, False)


def add_to_revision(obj, model_db=None):
    model_db = model_db or router.db_for_write(obj.__class__, instance=obj)
    for db in _current_frame().db_versions.keys():
        _add_to_revision(obj, db, model_db, True)


def _save_revision(versions, user=None, comment="", meta=(), date_created=None, using=None):
    from reversion.models import Revision
    from reversion.models import Version
    # Only save versions that exist in the database.
    # Use _base_manager so we don't have problems when _default_manager is overriden
    model_db_pks = defaultdict(lambda: defaultdict(set))
    for version in versions:
        model_db_pks[version._model][version.db].add(version.object_id)
    model_db_existing_pks = {
        model: {
            db: frozenset(map(
                force_str,
                model._base_manager.using(db).filter(
                    **{f"{_get_options(model).object_id_field}__in": pks}
                ).values_list(_get_options(model).object_id_field, flat=True),
            ))
            for db, pks in db_pks.items()
        }
        for model, db_pks in model_db_pks.items()
    }
    versions = [
        version for version in versions
        if version.object_id in model_db_existing_pks[version._model][version.db]
    ]
    # Bail early if there are no objects to save.
    if not versions:
        return
    # Save a new revision.
    revision = Revision(
        date_created=date_created,
        user=user,
        comment=comment,
    )
    # Send the pre_revision_commit signal.
    pre_revision_commit.send(
        sender=create_revision,
        revision=revision,
        versions=versions,
    )
    # Save the revision.
    revision.save(using=using)
    # Save version models.

    can_use_bulk_create = connections[using].features.can_return_rows_from_bulk_insert

    for version in versions:
        version.revision = revision
        if not can_use_bulk_create:
            version.save(using=using)

    if can_use_bulk_create:
        Version.objects.using(using).bulk_create(versions)

    # Save the meta information.
    for meta_model, meta_fields in meta:
        meta_model._base_manager.db_manager(using=using).create(
            revision=revision,
            **meta_fields
        )
    # Send the post_revision_commit signal.
    post_revision_commit.send(
        sender=create_revision,
        revision=revision,
        versions=versions,
    )


@contextmanager
def _dummy_context():
    yield


@contextmanager
def _create_revision_context(manage_manually, using, atomic):
    context = transaction.atomic(using=using) if atomic else _dummy_context()
    with context:
        stack_frame, token = _push_frame(manage_manually, using)
        try:
            yield
            if transaction.get_connection(using).in_atomic_block and transaction.get_rollback(using):
                # Transaction is in invalid state due to catched exception within yield statement.
                # Do not try to create Revision, otherwise it would lead to the transaction management error.
                #
                # Atomic block could be called manually around `create_revision` context manager.
                # That's why we have to check connection flag instead of `atomic` variable value.
                return
            if stack_frame.parent is not None and stack_frame.parent.closed:
                raise RevisionManagementError("The outer revision block exited before this block")
            if _frame.get(None) is not stack_frame:
                raise RevisionManagementError("This revision block is not the current block for this context")
            # Only save for a db if that's the last stack frame for that db.
            if stack_frame.parent is None or using not in stack_frame.parent.db_versions:
                _save_revision(
                    versions=[*stack_frame.db_versions[using].values()],
                    user=stack_frame.state.user,
                    comment=stack_frame.state.comment,
                    meta=tuple(stack_frame.state.meta),
                    date_created=stack_frame.state.date_created,
                    using=using,
                )
        finally:
            _pop_frame(stack_frame, token)


def create_revision(manage_manually=False, using=None, atomic=True):
    from reversion.models import Revision
    using = using or router.db_for_write(Revision)
    return _ContextWrapper(_create_revision_context, (manage_manually, using, atomic))


class _ContextWrapper:

    def __init__(self, func, args):
        self._func = func
        self._args = args
        self._context = func(*args)

    def __enter__(self):
        return self._context.__enter__()

    def __exit__(self, exc_type, exc_value, traceback):
        return self._context.__exit__(exc_type, exc_value, traceback)

    def __call__(self, func):
        @wraps(func)
        def do_revision_context(*args, **kwargs):
            with self._func(*self._args):
                return func(*args, **kwargs)
        return do_revision_context


def _post_save_receiver(sender, instance, using, **kwargs):
    if is_registered(sender) and is_active() and not is_manage_manually():
        add_to_revision(instance, model_db=using)


def _m2m_changed_receiver(instance, using, action, model, reverse, **kwargs):
    if action.startswith("post_") and not reverse:
        if is_registered(instance) and is_active() and not is_manage_manually():
            add_to_revision(instance, model_db=using)


def _get_registration_key(model):
    return (model._meta.app_label, model._meta.model_name)


_registered_models = {}


def is_registered(model):
    return _get_registration_key(model) in _registered_models


def get_registered_models():
    return (apps.get_model(*key) for key in _registered_models.keys())


def _get_senders_and_signals(model):
    yield model, post_save, _post_save_receiver
    opts = model._meta.concrete_model._meta
    for field in opts.local_many_to_many:
        m2m_model = field.remote_field.through
        if isinstance(m2m_model, str):
            if "." not in m2m_model:
                m2m_model = "{app_label}.{m2m_model}".format(
                    app_label=opts.app_label,
                    m2m_model=m2m_model
                )
        yield m2m_model, m2m_changed, _m2m_changed_receiver


def register(model=None, fields=None, exclude=(), follow=(), format="json",
             for_concrete_model=True, ignore_duplicates=False, use_natural_foreign_keys=False, object_id_field=None,
             ignore_duplicates_exclude=()):
    def register(model):
        # Prevent multiple registration.
        if is_registered(model):
            raise RegistrationError("{model} has already been registered with django-reversion".format(
                model=model,
            ))
        # Parse fields.
        opts = model._meta.concrete_model._meta
        if object_id_field is None:
            id_field = model._meta.pk.attname
        else:
            model._meta.get_field(object_id_field)
            id_field = object_id_field

        version_options = _VersionOptions(
            fields=tuple(
                field_name
                for field_name
                in ([
                    field.name
                    for field
                    in opts.local_fields + opts.local_many_to_many
                ] if fields is None else fields)
                if field_name not in exclude
            ),
            follow=tuple(follow),
            format=format,
            for_concrete_model=for_concrete_model,
            ignore_duplicates=ignore_duplicates,
            ignore_duplicates_exclude=frozenset(
                opts.get_field(field_name).attname for field_name in ignore_duplicates_exclude
            ),
            use_natural_foreign_keys=use_natural_foreign_keys,
            object_id_field=id_field,
        )
        # Register the model.
        _registered_models[_get_registration_key(model)] = version_options
        # Connect signals.
        for sender, signal, signal_receiver in _get_senders_and_signals(model):
            signal.connect(signal_receiver, sender=sender)
        # All done!
        return model
    # Return a class decorator if model is not given
    if model is None:
        return register
    # Register the model.
    return register(model)


def _assert_registered(model):
    if not is_registered(model):
        raise RegistrationError("{model} has not been registered with django-reversion".format(
            model=model,
        ))


def _get_options(model):
    _assert_registered(model)
    return _registered_models[_get_registration_key(model)]


def unregister(model):
    _assert_registered(model)
    del _registered_models[_get_registration_key(model)]
    # Disconnect signals.
    for sender, signal, signal_receiver in _get_senders_and_signals(model):
        signal.disconnect(signal_receiver, sender=sender)


def _get_content_type(model, using):
    from django.contrib.contenttypes.models import ContentType
    version_options = _get_options(model)
    return ContentType.objects.db_manager(using).get_for_model(
        model,
        for_concrete_model=version_options.for_concrete_model,
    )
