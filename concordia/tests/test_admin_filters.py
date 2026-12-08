from django.contrib.admin import ModelAdmin
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from concordia.admin import (
    CardAdmin,
    ConcordiaUserAdmin,
    HelpfulLinkAdmin,
    ItemAdmin,
    ProjectAdmin,
    SiteReportAdmin,
    TranscriptionAdmin,
)
from concordia.admin.filters import (
    CardCampaignListFilter,
    ItemProjectListFilter,
    LockedAccountFilter,
    NextAssetCampaignListFilter,
    OcrGeneratedFilter,
    ProjectCampaignListFilter,
    ProjectCampaignStatusListFilter,
    SiteReportCampaignListFilter,
    SubmittedFilter,
    SupersededListFilter,
    TopicListFilter,
)
from concordia.admin_site import ConcordiaAdminSite
from concordia.models import (
    Campaign,
    Card,
    ConcordiaUser,
    HelpfulLink,
    Item,
    NextTranscribableCampaignAsset,
    Project,
    SiteReport,
    Transcription,
)
from concordia.tests.utils import (
    CreateTestUsers,
    create_asset,
    create_card,
    create_card_family,
    create_helpful_link,
    create_item,
    create_project,
    create_site_report,
    create_topic,
    create_transcription,
)


class NullableTimestampFilterTest(CreateTestUsers, TestCase):
    def setUp(self):
        user = self.create_user(username="tester")
        create_transcription(user=user, submitted=timezone.now())

    def test_lookups(self):
        f = SubmittedFilter(
            None, {"submitted": ("null",)}, Transcription, TranscriptionAdmin
        )
        transcriptions = f.queryset(None, Transcription.objects.all())
        self.assertEqual(transcriptions.count(), 0)

        f = SubmittedFilter(
            None, {"submitted": ("not-null",)}, Transcription, TranscriptionAdmin
        )
        transcriptions = f.queryset(None, Transcription.objects.all())
        self.assertEqual(transcriptions.count(), 1)

        f = SubmittedFilter(
            None, {"submitted": (timezone.now(),)}, Transcription, TranscriptionAdmin
        )
        transcriptions = f.queryset(None, Transcription.objects.all())
        self.assertEqual(transcriptions.count(), 1)


class CampaignListFilterTests(CreateTestUsers, TestCase):
    def setUp(self):
        self.campaign = create_project().campaign

    def test_card_filter(self):
        request = RequestFactory().get("/admin/concordia/card/?campaign=")
        f = CardCampaignListFilter(request, {}, Card, CardAdmin)
        cards = f.queryset(None, Card.objects.all())
        self.assertEqual(cards.count(), 0)

        request = RequestFactory().get(
            "/admin/concordia/card/?campaign=%s" % self.campaign.id
        )
        f = CardCampaignListFilter(
            request, {"campaign": (self.campaign.id,)}, Card, CardAdmin
        )
        cards = f.queryset(None, Card.objects.all())
        self.assertEqual(cards.count(), 0)

        self.campaign.card_family = create_card_family()
        self.campaign.card_family.cards.add(create_card())
        self.campaign.save()
        cards = f.queryset(None, Card.objects.all())
        self.assertEqual(cards.count(), 1)

    def test_project_filter(self):
        request = RequestFactory().get(
            "/admin/concordia/project/?campaign__id__exact=%s" % self.campaign.id
        )
        f = ProjectCampaignListFilter(
            request,
            {"campaign__id__exact": (self.campaign.id,)},
            Project,
            ProjectAdmin,
        )
        projects = f.queryset(None, Project.objects.all())
        self.assertEqual(projects.count(), 1)

        request = RequestFactory().get("/admin/concordia/project/?campaign__status=1")
        f = ProjectCampaignListFilter(
            request,
            {"campaign__status": (Campaign.Status.ACTIVE,)},
            Project,
            ProjectAdmin,
        )
        projects = f.queryset(None, Project.objects.all())
        self.assertEqual(projects.count(), 1)

    def test_site_report_filter(self):
        create_site_report(campaign=self.campaign)
        param = "campaign__id__exact"
        request = RequestFactory().get(
            "/admin/concordia/sitereport/?%s=%s" % (param, self.campaign.id)
        )
        site_report_admin = SiteReportAdmin(SiteReport, ConcordiaAdminSite())
        f = SiteReportCampaignListFilter(
            request,
            {param: (self.campaign.id,)},
            SiteReport,
            site_report_admin,
        )
        self.assertTrue(f.has_output())

        self.assertIn(param, f.expected_parameters())

        self.login_user()
        request.user = self.user
        changelist = site_report_admin.get_changelist_instance(request)
        choices = list(f.choices(changelist))
        self.assertEqual(choices[0]["display"], "All")

        self.assertEqual(choices[1]["display"], "Test Campaign")

        self.assertEqual(choices[-1]["display"], "-")

        f.include_empty_choice = False
        self.assertFalse(f.has_output())

        choices = list(f.choices(changelist))
        self.assertEqual(choices[-1]["display"], "Test Campaign")


class ItemFilterTests(CreateTestUsers, TestCase):
    def setUp(self):
        self.project = create_item().project

    def test_project_filter(self):
        request = RequestFactory().get(
            "/admin/concordia/item/?project__in=%s" % self.project.pk
        )
        f = ItemProjectListFilter(
            request, {"project__in": (self.project.id,)}, Item, ItemAdmin
        )
        items = f.queryset(None, Item.objects.all())
        self.assertEqual(items.count(), 1)

        request = RequestFactory().get(
            "/admin/concordia/item/?project__campaign__id__exact=%s"
            % self.project.campaign.pk
        )
        f = ItemProjectListFilter(
            request,
            {"project__campaign__id__exact": (self.project.campaign.pk,)},
            Item,
            ItemAdmin,
        )
        items = f.queryset(None, Item.objects.all())
        self.assertEqual(items.count(), 1)


class ProjectFilterTests(TestCase):
    def setUp(self):
        self.project = create_item().project

    def test_project_campaign_status_list_filter(self):
        f = ProjectCampaignStatusListFilter(None, {}, Project, ProjectAdmin)
        projects = f.queryset(None, Project.objects.all())
        self.assertEqual(projects.count(), 1)

        f = ProjectCampaignStatusListFilter(
            None, {"campaign__status": (Campaign.Status.ACTIVE,)}, Project, ProjectAdmin
        )
        projects = f.queryset(None, Project.objects.all())
        self.assertEqual(projects.count(), 1)


class TranscriptionFilterTests(CreateTestUsers, TestCase):
    def setUp(self):
        user = self.create_user(username="tester")
        create_transcription(user=user)

    def test_ocr_filter(self):
        f = OcrGeneratedFilter("No", {}, Transcription, TranscriptionAdmin)
        transcriptions = f.queryset(None, Transcription.objects.all())
        self.assertEqual(transcriptions.count(), 1)

        f = OcrGeneratedFilter(
            "No", {"ocr_generated": (False,)}, Transcription, TranscriptionAdmin
        )
        transcriptions = f.queryset(None, Transcription.objects.all())
        self.assertEqual(transcriptions.count(), 1)


class TopicListFilterTests(TestCase):
    def setUp(self):
        self.topic = create_topic()
        self.helpful_link_1 = create_helpful_link(topic=self.topic)
        self.helpful_link_2 = create_helpful_link()

    def test_helpfullink_topic_list_filter(self):
        topic_filter = TopicListFilter(None, {}, HelpfulLink, HelpfulLinkAdmin)
        helpful_links = topic_filter.queryset(None, HelpfulLink.objects.all())
        self.assertEqual(helpful_links.count(), 2)

        topic_filter = TopicListFilter(
            None, {"topic__id__exact": (self.topic.id,)}, HelpfulLink, HelpfulLinkAdmin
        )
        helpful_links = topic_filter.queryset(None, HelpfulLink.objects.all())
        self.assertEqual(helpful_links.count(), 1)


class NextAssetCampaignListFilterTests(TestCase):
    def setUp(self):
        asset = create_asset()
        NextTranscribableCampaignAsset.objects.create(
            asset=asset,
            campaign=asset.campaign,
            item=asset.item,
            item_item_id=asset.item.item_id,
            project=asset.item.project,
            project_slug=asset.item.project.slug,
            sequence=asset.sequence,
            transcription_status=asset.transcription_status,
        )
        self.campaign = asset.campaign

    def test_lookups_only_includes_used_campaigns(self):
        class DummyAdmin(ModelAdmin):
            model = NextTranscribableCampaignAsset

        request = RequestFactory().get(
            "/admin/concordia/nexttranscribablecampaignasset/"
        )
        dummy_admin = DummyAdmin(NextTranscribableCampaignAsset, None)
        fil = NextAssetCampaignListFilter(
            request, {}, NextTranscribableCampaignAsset, dummy_admin
        )

        lookups = list(fil.lookups(request, dummy_admin))
        self.assertEqual(len(lookups), 1)
        self.assertEqual(lookups[0][0], self.campaign.id)
        self.assertEqual(lookups[0][1], self.campaign.title)


class SupersededListFilterTests(CreateTestUsers, TestCase):
    def setUp(self):
        self.user = self.create_user(username="tester")
        self.base = create_transcription(user=self.user, text="base")
        self.superseding = create_transcription(
            user=self.user,
            supersedes=self.base,
            text="superseding",
            asset=self.base.asset,
        )
        asset2 = create_asset(item=self.base.asset.item, slug="asset-2")
        self.independent = create_transcription(
            user=self.user, text="independent", asset=asset2
        )

    def test_lookups(self):
        request = RequestFactory().get("/admin/concordia/transcription/")
        f = SupersededListFilter(request, {}, Transcription, TranscriptionAdmin)
        lookups = dict(f.lookups(request, TranscriptionAdmin(Transcription, None)))
        self.assertIn("yes", lookups)
        self.assertIn("no", lookups)
        self.assertEqual(lookups["yes"], "Superseded")
        self.assertEqual(lookups["no"], "Not superseded")

    def test_queryset_superseded_yes(self):
        f = SupersededListFilter(
            None, {"superseded": ("yes",)}, Transcription, TranscriptionAdmin
        )
        qs = f.queryset(None, Transcription.objects.all())
        self.assertQuerySetEqual(
            qs.order_by("id").values_list("id", flat=True),
            [self.base.id],
            transform=lambda x: x,
        )

    def test_queryset_superseded_no(self):
        f = SupersededListFilter(
            None, {"superseded": ("no",)}, Transcription, TranscriptionAdmin
        )
        qs = f.queryset(None, Transcription.objects.all())
        ids = set(qs.values_list("id", flat=True))
        self.assertEqual(ids, {self.superseding.id, self.independent.id})

    def test_queryset_no_param_returns_all(self):
        f = SupersededListFilter(None, {}, Transcription, TranscriptionAdmin)
        qs = f.queryset(None, Transcription.objects.all())
        ids = set(qs.values_list("id", flat=True))
        self.assertEqual(ids, {self.base.id, self.superseding.id, self.independent.id})

    def test_queryset_ignores_unknown_value(self):
        f = SupersededListFilter(
            None, {"superseded": ("maybe",)}, Transcription, TranscriptionAdmin
        )
        qs = f.queryset(None, Transcription.objects.all())
        ids = set(qs.values_list("id", flat=True))
        self.assertEqual(ids, {self.base.id, self.superseding.id, self.independent.id})


class LockedAccountFilterTests(CreateTestUsers, TestCase):
    def setUp(self):
        self.locked = self.create_user("locked-user")
        self.unlocked = self.create_user("unlocked-user")
        self.never_locked = self.create_user("never-locked-user")
        ConcordiaUser.objects.get(pk=self.locked.pk).lock("spamming")
        # A row that exists but was unlocked again (not the same as no row).
        proxy = ConcordiaUser.objects.get(pk=self.unlocked.pk)
        proxy.lock("mistake")
        proxy.unlock()

    def _filter(self, params):
        return LockedAccountFilter(None, params, User, ConcordiaUserAdmin)

    def test_lookups(self):
        request = RequestFactory().get("/admin/auth/user/")
        lookups = dict(
            self._filter({}).lookups(request, ConcordiaUserAdmin(User, None))
        )
        self.assertEqual(lookups["yes"], "Locked")
        self.assertEqual(lookups["no"], "Not locked")

    def test_queryset_locked_yes(self):
        qs = self._filter({"locked": ("yes",)}).queryset(None, User.objects.all())
        self.assertEqual(set(qs.values_list("pk", flat=True)), {self.locked.pk})

    def test_queryset_locked_no_includes_users_without_status_row(self):
        qs = self._filter({"locked": ("no",)}).queryset(None, User.objects.all())
        self.assertEqual(
            set(qs.values_list("pk", flat=True)),
            {self.unlocked.pk, self.never_locked.pk},
        )

    def test_queryset_no_param_returns_all(self):
        qs = self._filter({}).queryset(None, User.objects.all())
        self.assertEqual(
            set(qs.values_list("pk", flat=True)),
            {self.locked.pk, self.unlocked.pk, self.never_locked.pk},
        )

    def test_queryset_ignores_unknown_value(self):
        qs = self._filter({"locked": ("maybe",)}).queryset(None, User.objects.all())
        self.assertEqual(
            set(qs.values_list("pk", flat=True)),
            {self.locked.pk, self.unlocked.pk, self.never_locked.pk},
        )

    def test_filter_is_registered_on_user_admin(self):
        self.assertIn(LockedAccountFilter, ConcordiaUserAdmin.list_filter)

    def test_changelist_filters_by_locked(self):
        admin_user = self.create_super_user()
        self.client.force_login(admin_user)

        response = self.client.get(
            reverse("admin:auth_user_changelist"), {"locked": "yes"}
        )

        self.assertEqual(response.status_code, 200)
        usernames = {u.username for u in response.context["cl"].result_list}
        self.assertEqual(usernames, {"locked-user"})
