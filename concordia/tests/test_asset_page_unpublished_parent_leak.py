"""
An asset whose parent project or campaign has been unpublished (via the generic
admin unpublish action, which does not cascade published=False to child assets)
must not remain viewable on the asset detail page. The contribution endpoints
were given this item/project/campaign published check in get_visible_asset_or_404;
the detail page must enforce the same chain.
"""

from django.test import TestCase
from django.urls import reverse

from .utils import CreateTestUsers, create_asset, create_transcription

SENSITIVE = "SENSITIVE_UNPUBLISHED_PARENT_TEXT"


class AssetPageUnpublishedParentLeakTests(CreateTestUsers, TestCase):
    def _make_asset_with_text(self):
        asset = create_asset()
        create_transcription(
            asset=asset,
            user=self.create_test_user("transcriber"),
            text=SENSITIVE,
        )
        asset.refresh_from_db()
        return asset

    def _url(self, asset):
        return reverse(
            "transcriptions:asset-detail",
            kwargs={
                "campaign_slug": asset.item.project.campaign.slug,
                "project_slug": asset.item.project.slug,
                "item_id": asset.item.item_id,
                "slug": asset.slug,
            },
        )

    def test_control_fully_published_asset_is_served(self):
        asset = self._make_asset_with_text()
        response = self.client.get(self._url(asset))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["transcription"].text, SENSITIVE)

    def test_asset_under_unpublished_project_is_hidden(self):
        asset = self._make_asset_with_text()
        project = asset.item.project
        project.published = False
        project.save()
        asset.refresh_from_db()
        self.assertTrue(asset.published, "setup: asset itself must stay published")
        response = self.client.get(self._url(asset))
        self.assertNotEqual(
            response.status_code,
            200,
            "asset under an unpublished project is still served (leak)",
        )

    def test_asset_under_unpublished_campaign_is_hidden(self):
        asset = self._make_asset_with_text()
        campaign = asset.item.project.campaign
        campaign.published = False
        campaign.save()
        asset.refresh_from_db()
        self.assertTrue(asset.published, "setup: asset itself must stay published")
        response = self.client.get(self._url(asset))
        self.assertNotEqual(
            response.status_code,
            200,
            "asset under an unpublished campaign is still served (leak)",
        )

    def test_asset_under_unpublished_item_is_hidden(self):
        asset = self._make_asset_with_text()
        item = asset.item
        item.published = False
        item.save()
        asset.refresh_from_db()
        self.assertTrue(asset.published, "setup: asset itself must stay published")
        response = self.client.get(self._url(asset))
        self.assertNotEqual(
            response.status_code,
            200,
            "asset under an unpublished item is still served (leak)",
        )
