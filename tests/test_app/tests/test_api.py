import asyncio
from contextvars import copy_context
from datetime import timedelta
from unittest.mock import MagicMock

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth.models import User
from django.db import models
from django.db.transaction import get_connection
from django.utils import timezone
import reversion
from reversion.models import Version
from test_app.models import TestModel, TestModelRelated, TestModelThrough, TestModelParent, TestMeta
from test_app.tests.base import TestBase, TestBaseTransaction, TestModelMixin, UserMixin


class SaveTest(TestModelMixin, TestBase):

    def testModelSave(self):
        TestModel.objects.create()
        self.assertNoRevision()


class IsRegisteredTest(TestModelMixin, TestBase):

    def testIsRegistered(self):
        self.assertTrue(reversion.is_registered(TestModel))


class IsRegisterUnregisteredTest(TestBase):

    def testIsRegisteredFalse(self):
        self.assertFalse(reversion.is_registered(TestModel))


class GetRegisteredModelsTest(TestModelMixin, TestBase):

    def testGetRegisteredModels(self):
        self.assertEqual(set(reversion.get_registered_models()), {TestModel})


class RegisterTest(TestBase):

    def testRegister(self):
        reversion.register(TestModel)
        self.assertTrue(reversion.is_registered(TestModel))

    def testRegisterDecorator(self):
        @reversion.register()
        class TestModelDecorater(models.Model):
            pass
        self.assertTrue(reversion.is_registered(TestModelDecorater))

    def testRegisterAlreadyRegistered(self):
        reversion.register(TestModel)
        with self.assertRaises(reversion.RegistrationError):
            reversion.register(TestModel)

    def testRegisterM2MSThroughLazy(self):
        # When register is used as a decorator in models.py, lazy relations haven't had a chance to be resolved, so
        # will still be a string.
        @reversion.register()
        class TestModelLazy(models.Model):
            related = models.ManyToManyField(
                TestModelRelated,
                through="TestModelThroughLazy",
            )

        class TestModelThroughLazy(models.Model):
            pass


class UnregisterTest(TestModelMixin, TestBase):

    def testUnregister(self):
        reversion.unregister(TestModel)
        self.assertFalse(reversion.is_registered(TestModel))


class UnregisterUnregisteredTest(TestBase):

    def testUnregisterNotRegistered(self):
        with self.assertRaises(reversion.RegistrationError):
            reversion.unregister(User)


class CreateRevisionTest(TestModelMixin, TestBase):

    def testCreateRevision(self):
        with reversion.create_revision():
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,))

    def testCreateRevisionNested(self):
        with reversion.create_revision():
            with reversion.create_revision():
                obj = TestModel.objects.create()
        self.assertSingleRevision((obj,))

    def testCreateRevisionEmpty(self):
        with reversion.create_revision():
            pass
        self.assertNoRevision()

    def testCreateRevisionException(self):
        try:
            with reversion.create_revision():
                TestModel.objects.create()
                raise Exception("Boom!")
        except Exception:
            pass
        self.assertNoRevision()

    def testCreateRevisionDecorator(self):
        obj = reversion.create_revision()(TestModel.objects.create)()
        self.assertSingleRevision((obj,))

    def testPreRevisionCommitSignal(self):
        _callback = MagicMock()
        reversion.signals.pre_revision_commit.connect(_callback)

        with reversion.create_revision():
            TestModel.objects.create()
        self.assertEqual(_callback.call_count, 1)

    def testPostRevisionCommitSignal(self):
        _callback = MagicMock()
        reversion.signals.post_revision_commit.connect(_callback)

        with reversion.create_revision():
            TestModel.objects.create()
        self.assertEqual(_callback.call_count, 1)


class CreateRevisionContextTest(TestModelMixin, TestBase):

    def testCreateRevisionTasks(self):
        async def create():
            return await asyncio.gather(TestModel.objects.acreate(), TestModel.objects.acreate())

        with reversion.create_revision():
            objs = async_to_sync(create)()
        self.assertSingleRevision(objs)

    def testCreateRevisionTasksNested(self):
        async def create_nested():
            with reversion.create_revision(atomic=False):
                return await TestModel.objects.acreate()

        async def create():
            return await asyncio.gather(create_nested(), create_nested())

        with reversion.create_revision():
            objs = async_to_sync(create)()
        self.assertSingleRevision(objs)

    def testCreateRevisionCopiedContextNestedOverlapping(self):
        with reversion.create_revision():
            context_1 = copy_context()
            context_2 = copy_context()
            block_1 = reversion.create_revision(atomic=False)
            block_2 = reversion.create_revision(atomic=False)
            context_1.run(block_1.__enter__)
            context_2.run(block_2.__enter__)
            obj_1 = context_1.run(TestModel.objects.create)
            obj_2 = context_2.run(TestModel.objects.create)
            context_2.run(block_2.__exit__, None, None, None)
            context_1.run(block_1.__exit__, None, None, None)
        self.assertSingleRevision((obj_1, obj_2))

    def testCreateRevisionCopiedContextBeforeNested(self):
        with reversion.create_revision():
            context = copy_context()
            with reversion.create_revision():
                pass
            obj = context.run(TestModel.objects.create)
        self.assertSingleRevision((obj,))

    def testCreateRevisionCopiedContextNestedUpdate(self):
        with reversion.create_revision():
            obj = TestModel.objects.create()
            context = copy_context()
            block = reversion.create_revision(atomic=False)
            context.run(block.__enter__)
            obj.name = "v2"
            obj.save()
            context.run(block.__exit__, None, None, None)
        self.assertSingleRevision((obj,))
        self.assertEqual(Version.objects.get_for_object(obj).get().field_dict["name"], "v2")

    def testCreateRevisionCopiedContextNestedAfterBlock(self):
        block = reversion.create_revision(atomic=False)
        with reversion.create_revision():
            context = copy_context()
            context.run(block.__enter__)
        with self.assertRaises(reversion.RevisionManagementError) as ex:
            context.run(block.__exit__, None, None, None)
        self.assertEqual(str(ex.exception), "The outer revision block exited before this block")

    def testCreateRevisionCopiedContextAfterNested(self):
        with reversion.create_revision():
            with reversion.create_revision():
                context = copy_context()
            self.assertTrue(context.run(reversion.is_active))
            with self.assertRaises(reversion.RevisionManagementError) as ex:
                context.run(TestModel.objects.create)
        self.assertEqual(str(ex.exception), "This context's revision block has exited, but an outer block is active")

    def testCreateRevisionCopiedContextAfterBlock(self):
        with reversion.create_revision():
            context = copy_context()
        self.assertFalse(context.run(reversion.is_active))
        obj = context.run(reversion.create_revision()(TestModel.objects.create))
        self.assertSingleRevision((obj,))

    def testCreateRevisionNestedAfterBlock(self):
        block = reversion.create_revision(atomic=False)
        with self.assertRaises(reversion.RevisionManagementError) as ex:
            with reversion.create_revision():
                block.__enter__()
        self.assertEqual(str(ex.exception), "This revision block is not the current block for this context")
        with self.assertRaises(reversion.RevisionManagementError) as ex:
            block.__exit__(None, None, None)
        self.assertEqual(str(ex.exception), "The outer revision block exited before this block")

    def testCreateRevisionSyncToAsyncEnterExit(self):
        async def enter_exit():
            block = reversion.create_revision(atomic=False)
            await sync_to_async(block.__enter__)()
            await sync_to_async(block.__exit__)(None, None, None)

        with self.assertRaises(ValueError):
            with reversion.create_revision():
                async_to_sync(enter_exit)()
        obj = reversion.create_revision()(TestModel.objects.create)()
        self.assertSingleRevision((obj,))


class CreateRevisionAtomicTest(TestModelMixin, TestBaseTransaction):
    def testCreateRevisionAtomic(self):
        self.assertFalse(get_connection().in_atomic_block)
        with reversion.create_revision():
            self.assertTrue(get_connection().in_atomic_block)

    def testCreateRevisionNonAtomic(self):
        self.assertFalse(get_connection().in_atomic_block)
        with reversion.create_revision(atomic=False):
            self.assertFalse(get_connection().in_atomic_block)

    def testCreateRevisionInOnCommitHandler(self):
        from django.db import transaction
        from reversion.models import Revision

        self.assertEqual(Revision.objects.all().count(), 0)

        with reversion.create_revision(atomic=True):
            model = TestModel.objects.create()

            def on_commit():
                with reversion.create_revision(atomic=True):
                    model.name = 'oncommit'
                    model.save()

            transaction.on_commit(on_commit)

        self.assertEqual(Revision.objects.all().count(), 2)


class CreateRevisionManageManuallyTest(TestModelMixin, TestBase):

    def testCreateRevisionManageManually(self):
        with reversion.create_revision(manage_manually=True):
            TestModel.objects.create()
        self.assertNoRevision()

    def testCreateRevisionManageManuallyNested(self):
        with reversion.create_revision():
            with reversion.create_revision(manage_manually=True):
                TestModel.objects.create()
        self.assertNoRevision()


class CreateRevisionDbTest(TestModelMixin, TestBase):
    databases = {"default", "mysql", "postgres"}

    def testCreateRevisionMultiDb(self):
        with reversion.create_revision(using="mysql"), reversion.create_revision(using="postgres"):
            obj = TestModel.objects.create()
        self.assertNoRevision()
        self.assertSingleRevision((obj,), using="mysql")
        self.assertSingleRevision((obj,), using="postgres")


class CreateRevisionFollowTest(TestBase):

    def testCreateRevisionFollow(self):
        reversion.register(TestModel, follow=("related",))
        reversion.register(TestModelRelated)
        obj_related = TestModelRelated.objects.create()
        with reversion.create_revision():
            obj = TestModel.objects.create()
            obj.related.add(obj_related)
        self.assertSingleRevision((obj, obj_related))

    def testCreateRevisionFollowThrough(self):
        reversion.register(TestModel, follow=("related_through",))
        reversion.register(TestModelThrough, follow=("test_model", "test_model_related",))
        reversion.register(TestModelRelated)
        obj_related = TestModelRelated.objects.create()
        with reversion.create_revision():
            obj = TestModel.objects.create()
            obj_through = TestModelThrough.objects.create(
                test_model=obj,
                test_model_related=obj_related,
            )
        self.assertSingleRevision((obj, obj_through, obj_related))

    def testCreateRevisionFollowInvalid(self):
        reversion.register(TestModel, follow=("name",))
        with reversion.create_revision():
            with self.assertRaises(reversion.RegistrationError):
                TestModel.objects.create()


class CreateRevisionIgnoreDuplicatesTest(TestBase):

    def testCreateRevisionIgnoreDuplicates(self):
        reversion.register(TestModel, ignore_duplicates=True)
        with reversion.create_revision():
            obj = TestModel.objects.create()
        with reversion.create_revision():
            obj.save()
        self.assertSingleRevision((obj,))

    def testIgnoreDuplicatesExclude(self):
        reversion.register(TestModelThrough, ignore_duplicates=True, ignore_duplicates_exclude=["test_model"])
        with reversion.create_revision():
            obj = TestModelThrough.objects.create(
                test_model=TestModel.objects.create(),
                test_model_related=TestModelRelated.objects.create(),
            )
        with reversion.create_revision():
            obj.test_model = TestModel.objects.create()
            obj.save()
        self.assertEqual(Version.objects.get_for_object(obj).count(), 1)
        with reversion.create_revision():
            obj.name = "v2"
            obj.save()
        versions = Version.objects.get_for_object(obj)
        self.assertEqual(versions.count(), 2)
        self.assertEqual(versions[0].field_dict["test_model_id"], obj.test_model_id)


class CreateRevisionInheritanceTest(TestModelMixin, TestBase):

    def testCreateRevisionInheritance(self):
        reversion.register(TestModelParent, follow=("testmodel_ptr",))
        with reversion.create_revision():
            obj = TestModelParent.objects.create()
        self.assertSingleRevision((obj, obj.testmodel_ptr))


class SetCommentTest(TestModelMixin, TestBase):

    def testSetComment(self):
        with reversion.create_revision():
            reversion.set_comment("comment v1")
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), comment="comment v1")

    def testSetCommentNested(self):
        with reversion.create_revision():
            with reversion.create_revision():
                reversion.set_comment("comment v1")
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), comment="comment v1")

    def testSetCommentCopiedContext(self):
        with reversion.create_revision():
            copy_context().run(reversion.set_comment, "comment v1")
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), comment="comment v1")

    def testSetCommentCopiedContextNested(self):
        with reversion.create_revision():
            context = copy_context()
            block = reversion.create_revision(atomic=False)
            context.run(block.__enter__)
            reversion.set_comment("comment v1")
            context.run(block.__exit__, None, None, None)
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), comment="comment v1")

    def testSetCommentNoBlock(self):
        with self.assertRaises(reversion.RevisionManagementError):
            reversion.set_comment("comment v1")


class GetCommentTest(TestBase):

    def testGetComment(self):
        with reversion.create_revision():
            reversion.set_comment("comment v1")
            self.assertEqual(reversion.get_comment(), "comment v1")

    def testGetCommentDefault(self):
        with reversion.create_revision():
            self.assertEqual(reversion.get_comment(), "")

    def testGetCommentCopiedContextNested(self):
        with reversion.create_revision():
            context = copy_context()
            block = reversion.create_revision(atomic=False)
            context.run(block.__enter__)
            reversion.set_comment("comment v1")
            self.assertEqual(context.run(reversion.get_comment), "comment v1")
            context.run(block.__exit__, None, None, None)

    def testGetCommentNoBlock(self):
        with self.assertRaises(reversion.RevisionManagementError):
            reversion.get_comment()


class SetUserTest(UserMixin, TestModelMixin, TestBase):

    def testSetUser(self):
        with reversion.create_revision():
            reversion.set_user(self.user)
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), user=self.user)

    def testSetUserNoBlock(self):
        with self.assertRaises(reversion.RevisionManagementError):
            reversion.set_user(self.user)


class GetUserTest(UserMixin, TestBase):

    def testGetUser(self):
        with reversion.create_revision():
            reversion.set_user(self.user)
            self.assertEqual(reversion.get_user(), self.user)

    def testGetUserDefault(self):
        with reversion.create_revision():
            self.assertEqual(reversion.get_user(), None)

    def testGetUserNoBlock(self):
        with self.assertRaises(reversion.RevisionManagementError):
            reversion.get_user()


class SetDateCreatedTest(TestModelMixin, TestBase):

    def testSetDateCreated(self):
        date_created = timezone.now() - timedelta(days=20)
        with reversion.create_revision():
            reversion.set_date_created(date_created)
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), date_created=date_created)

    def testDateCreatedNoBlock(self):
        with self.assertRaises(reversion.RevisionManagementError):
            reversion.set_date_created(timezone.now())


class GetDateCreatedTest(TestBase):

    def testGetDateCreated(self):
        date_created = timezone.now() - timedelta(days=20)
        with reversion.create_revision():
            reversion.set_date_created(date_created)
            self.assertEqual(reversion.get_date_created(), date_created)

    def testGetDateCreatedDefault(self):
        with reversion.create_revision():
            self.assertAlmostEqual(reversion.get_date_created(), timezone.now(), delta=timedelta(seconds=1))

    def testGetDateCreatedNoBlock(self):
        with self.assertRaises(reversion.RevisionManagementError):
            reversion.get_date_created()


class AddMetaTest(TestModelMixin, TestBase):
    databases = {"default", "mysql", "postgres"}

    def testAddMeta(self):
        with reversion.create_revision():
            reversion.add_meta(TestMeta, name="meta v1")
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), meta_names=("meta v1",))

    def testAddMetaCopiedContextNested(self):
        with reversion.create_revision():
            context = copy_context()
            block = reversion.create_revision(atomic=False)
            context.run(block.__enter__)
            reversion.add_meta(TestMeta, name="meta v1")
            context.run(reversion.add_meta, TestMeta, name="meta v2")
            context.run(block.__exit__, None, None, None)
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), meta_names=("meta v1", "meta v2"))

    def testAddMetaPreRevisionCommit(self):
        def add_meta(**kwargs):
            reversion.add_meta(TestMeta, name="meta v2")

        reversion.signals.pre_revision_commit.connect(add_meta)
        self.addCleanup(reversion.signals.pre_revision_commit.disconnect, add_meta)
        with reversion.create_revision():
            reversion.add_meta(TestMeta, name="meta v1")
            obj = TestModel.objects.create()
        self.assertSingleRevision((obj,), meta_names=("meta v1",))

    def testAddMetaNoBlock(self):
        with self.assertRaises(reversion.RevisionManagementError):
            reversion.add_meta(TestMeta, name="meta v1")

    def testAddMetaMultDb(self):
        with reversion.create_revision(using="mysql"), reversion.create_revision(using="postgres"):
            obj = TestModel.objects.create()
            reversion.add_meta(TestMeta, name="meta v1")
        self.assertNoRevision()
        self.assertSingleRevision((obj,), meta_names=("meta v1",), using="mysql")
        self.assertSingleRevision((obj,), meta_names=("meta v1",), using="postgres")
