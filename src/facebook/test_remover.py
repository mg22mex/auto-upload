"""Unit tests — resilient Marketplace listing removal."""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.facebook.errors import FacebookPostingError
from src.facebook.remover import (
    extract_item_id,
    remove_vehicle_listing,
    _is_sold_or_deactivated,
    _listing_already_gone,
    _verify_listing_removed,
)
from src.facebook.session import format_session_login_error, session_health_report
from src.models import Vehicle


def _veh(autosell_id: str) -> Vehicle:
    return Vehicle(
        autosell_id=autosell_id,
        slug=autosell_id,
        title=f"Model {autosell_id}",
        brand="Audi",
        year="2020",
        price="100000",
        mileage="10000 km",
        version="",
        url=f"https://www.autosell.mx/{autosell_id}",
        image_urls=["https://example.com/a.jpg"],
    )


class TestListingAlreadyGone(unittest.TestCase):
    def test_body_unavailable_es(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"
        page.get_by_role.return_value.count.return_value = 0
        page.locator.return_value.inner_text.return_value = (
            "Este contenido no está disponible en este momento"
        )
        self.assertTrue(
            _listing_already_gone(page, listing_url=page.url, item_id="1")
        )

    def test_body_unavailable_en(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"
        page.get_by_role.return_value.count.return_value = 0
        page.locator.return_value.inner_text.return_value = (
            "Sorry, this content isn't available right now"
        )
        self.assertTrue(
            _listing_already_gone(page, listing_url=page.url, item_id="1")
        )

    def test_redirected_off_item_without_live_controls(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/"
        # Mark-as-available not present, no live controls
        role_loc = MagicMock()
        role_loc.count.return_value = 0
        page.get_by_role.return_value = role_loc
        page.locator.return_value.inner_text.return_value = "Marketplace"
        page.locator.return_value.count.return_value = 0
        self.assertTrue(
            _listing_already_gone(
                page,
                listing_url="https://www.facebook.com/marketplace/item/99/",
                item_id="99",
            )
        )

    def test_live_listing_not_gone(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/99/"
        # No mark-as-available (first call)
        # body without gone phrases
        role_loc = MagicMock()
        role_loc.count.return_value = 0
        page.get_by_role.return_value = role_loc
        page.locator.return_value.inner_text.return_value = (
            "2021 GMC Sierra Denali $850,000 Mark as sold"
        )
        page.locator.return_value.count.return_value = 0
        # _has_live_controls may be false with our mock; body has mark as sold text
        # Phrase list does not include mark sold → not gone if short body path not hit
        gone = _listing_already_gone(
            page,
            listing_url=page.url,
            item_id="99",
        )
        # Body length > 400 or no 404 tokens → still False is ideal
        self.assertFalse(gone)


    def test_sold_badge_es_is_gone(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"
        role_loc = MagicMock()
        role_loc.count.return_value = 0
        role_loc.first.is_visible.return_value = False
        page.get_by_role.return_value = role_loc
        page.locator.return_value.inner_text.return_value = (
            "2021 Chevrolet Tahoe\nVendido\nMarcar como disponible"
        )
        self.assertTrue(_is_sold_or_deactivated(page))
        self.assertTrue(
            _listing_already_gone(page, listing_url=page.url, item_id="1")
        )

    def test_mark_as_available_button_means_sold(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"

        def get_by_role(role, name=None, **_k):
            loc = MagicMock()
            if isinstance(name, re.Pattern) and name.search("Marcar como disponible"):
                loc.count.return_value = 1
                loc.first.is_visible.return_value = True
            else:
                loc.count.return_value = 0
                loc.first.is_visible.return_value = False
            return loc

        page.get_by_role.side_effect = get_by_role
        page.locator.return_value.inner_text.return_value = "listing body"
        self.assertTrue(_is_sold_or_deactivated(page))

    def test_verify_accepts_sold_detail_without_404(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/99/"
        log_calls = {"n": 0}

        def goto(url, **_k):
            page.url = url
            log_calls["n"] += 1

        page.goto.side_effect = goto
        page.wait_for_timeout = MagicMock()
        role_loc = MagicMock()
        role_loc.count.return_value = 0
        role_loc.first.is_visible.return_value = False
        page.get_by_role.return_value = role_loc
        page.locator.return_value.inner_text.return_value = (
            "Infiniti QX80\nVendido\n$450,000 MXN"
        )
        page.locator.return_value.count.return_value = 0
        self.assertTrue(
            _verify_listing_removed(
                page, "https://www.facebook.com/marketplace/item/99/"
            )
        )

    def test_selling_shelf_url_not_already_gone(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/you/selling"
        role_loc = MagicMock()
        role_loc.count.return_value = 0
        page.get_by_role.return_value = role_loc
        page.locator.return_value.inner_text.return_value = "En venta Activas"
        page.locator.return_value.count.return_value = 0
        # Being on selling shelf must not count as the item being removed.
        self.assertFalse(
            _listing_already_gone(
                page,
                listing_url="https://www.facebook.com/marketplace/item/99/",
                item_id="99",
            )
        )


class TestRemoveVehicleListingFallbacks(unittest.TestCase):
    def test_already_gone_skips_delete_and_returns_true(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"
        log_dir = Path(tempfile.mkdtemp())
        store = MagicMock()

        with (
            patch(
                "src.facebook.remover._listing_already_gone",
                return_value=True,
            ),
            patch(
                "src.facebook.remover._wait_until_item_gone_from_shelf",
                return_value=True,
            ),
            patch("src.facebook.remover._delete_listing") as delete,
            patch("src.facebook.remover._remove_from_selling_shelf") as shelf,
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/123/",
                autosell_id="obj1",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
                store=store,
                account_id="account_1",
            )
        self.assertTrue(ok)
        delete.assert_not_called()
        shelf.assert_not_called()
        store.mark_fb_listing_removed.assert_called_once_with(
            "obj1", "account_1", clear_url=True
        )

    def test_selling_shelf_fallback_when_detail_delete_fails(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1773123456/"
        log_dir = Path(tempfile.mkdtemp())
        state = {"gone_after_shelf": False}

        def already_gone(*_a, **_k):
            return state["gone_after_shelf"]

        def shelf_ok(*_a, **_k):
            state["gone_after_shelf"] = True
            return True

        with (
            patch(
                "src.facebook.remover._listing_already_gone",
                side_effect=already_gone,
            ),
            patch(
                "src.facebook.remover._perform_removal_on_current_page",
                side_effect=FacebookPostingError("Delete control not found"),
            ),
            patch(
                "src.facebook.remover._remove_from_selling_shelf",
                side_effect=shelf_ok,
            ) as shelf,
            patch(
                "src.facebook.remover._wait_until_item_gone_from_shelf",
                return_value=True,
            ),
            patch(
                "src.facebook.remover._verify_listing_removed",
                return_value=True,
            ),
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/1773123456/",
                autosell_id="obj954",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
            )
        self.assertTrue(ok)
        shelf.assert_called_once()
        self.assertEqual(shelf.call_args.args[1], "1773123456")
        self.assertEqual(shelf.call_args.kwargs.get("action"), "delete")

    def test_soft_false_when_all_strategies_fail(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"
        log_dir = Path(tempfile.mkdtemp())

        with (
            patch("src.facebook.remover._listing_already_gone", return_value=False),
            patch("src.facebook.remover._is_content_unavailable", return_value=False),
            patch("src.facebook.remover._is_visitor_listing_view", return_value=False),
            patch("src.facebook.remover._is_owner_listing_view", return_value=True),
            patch("src.facebook.remover._item_on_any_selling_shelf", return_value=True),
            patch(
                "src.facebook.remover._perform_removal_on_current_page",
                side_effect=FacebookPostingError("Delete control not found"),
            ),
            patch(
                "src.facebook.remover._remove_from_selling_shelf",
                return_value=False,
            ),
            patch(
                "src.facebook.remover._wait_until_item_gone_from_shelf",
                return_value=False,
            ),
            patch("src.facebook.remover._verify_listing_removed", return_value=False),
            patch("src.facebook.remover._save_debug"),
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/123/",
                autosell_id="obj1102",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
            )
        self.assertFalse(ok)

    def test_title_menu_delete_when_item_href_shelf_misses(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1570658508431664/"
        log_dir = Path(tempfile.mkdtemp())
        store = MagicMock()
        vehicle = _veh("obj1014")
        vehicle.title = "Cx 30 IGT"
        vehicle.brand = "Mazda"
        vehicle.year = "2021"

        with (
            patch("src.facebook.remover._is_content_unavailable", return_value=False),
            patch("src.facebook.remover._listing_already_gone", return_value=False),
            patch("src.facebook.remover._is_visitor_listing_view", return_value=False),
            patch("src.facebook.remover._is_owner_listing_view", return_value=True),
            patch(
                "src.facebook.remover._perform_removal_on_current_page",
                side_effect=FacebookPostingError("Delete control not found"),
            ),
            patch("src.facebook.remover._remove_from_selling_shelf", return_value=False),
            patch(
                "src.facebook.remover._shelf_title_ui_without_item_links",
                return_value=True,
            ),
            patch(
                "src.facebook.remover.remove_from_selling_by_title",
                return_value=True,
            ) as title_rm,
            patch("src.facebook.remover._item_on_active_selling_shelf", return_value=False),
            patch("src.facebook.remover._save_debug"),
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/1570658508431664/",
                autosell_id="obj1014",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
                store=store,
                account_id="account_1",
                vehicle=vehicle,
            )
        self.assertTrue(ok)
        title_rm.assert_called()
        store.mark_fb_listing_removed.assert_called()

    def test_already_removed_clears_db_when_detail_gone_and_title_absent(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/999/"
        log_dir = Path(tempfile.mkdtemp())
        store = MagicMock()
        vehicle = _veh("obj_manual")
        vehicle.title = "Macan S"
        vehicle.brand = "Porsche"
        vehicle.year = "2018"

        with (
            patch("src.facebook.remover._is_content_unavailable", return_value=True),
            patch("src.facebook.remover._listing_already_gone", return_value=False),
            patch("src.facebook.remover._item_on_active_selling_shelf", return_value=False),
            patch(
                "src.facebook.remover._shelf_title_ui_without_item_links",
                return_value=True,
            ),
            patch(
                "src.facebook.remover.remove_from_selling_by_title",
                return_value=False,
            ),
            patch(
                "src.facebook.remover._detail_looks_manually_gone",
                return_value=True,
            ),
            patch(
                "src.facebook.remover.selling_title_present",
                return_value=False,
            ),
            patch("src.facebook.remover._save_debug"),
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/999/",
                autosell_id="obj_manual",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
                store=store,
                account_id="account_1",
                vehicle=vehicle,
            )
        self.assertTrue(ok)
        store.mark_fb_listing_removed.assert_called_with(
            "obj_manual", "account_1", clear_url=True
        )

    def test_still_live_owner_chrome_not_already_removed(self):
        from src.facebook.remover import _detail_looks_manually_gone

        page = MagicMock()
        with (
            patch("src.facebook.remover._is_content_unavailable", return_value=False),
            patch("src.facebook.remover._still_has_mark_sold_control", return_value=True),
        ):
            self.assertFalse(_detail_looks_manually_gone(page))

    def test_content_unavailable_returns_true_without_assert(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"
        log_dir = Path(tempfile.mkdtemp())

        with (
            patch("src.facebook.remover._is_content_unavailable", return_value=True),
            patch(
                "src.facebook.remover._item_on_active_selling_shelf",
                return_value=False,
            ),
            patch("src.facebook.remover._assert_removed_or_raise") as assert_rm,
            patch("src.facebook.remover._delete_listing") as delete,
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/123/",
                autosell_id="obj_gone",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
            )
        self.assertTrue(ok)
        assert_rm.assert_not_called()
        delete.assert_not_called()

    def test_visitor_and_missing_shelf_treats_as_removed(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/999/"
        log_dir = Path(tempfile.mkdtemp())
        store = MagicMock()

        with (
            patch("src.facebook.remover._is_content_unavailable", return_value=False),
            patch("src.facebook.remover._listing_already_gone", return_value=False),
            patch("src.facebook.remover._is_visitor_listing_view", return_value=True),
            patch("src.facebook.remover._is_owner_listing_view", return_value=False),
            patch("src.facebook.remover._remove_from_selling_shelf", return_value=False),
            patch(
                "src.facebook.remover._item_on_active_selling_shelf",
                return_value=False,
            ),
            patch("src.facebook.remover._perform_removal_on_current_page") as perform,
            patch("src.facebook.remover._save_debug"),
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/999/",
                autosell_id="obj_orphan",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
                store=store,
                account_id="account_1",
            )
        self.assertTrue(ok)
        perform.assert_not_called()
        store.mark_fb_listing_removed.assert_called_once_with(
            "obj_orphan", "account_1", clear_url=True
        )


class TestOwnerVsVisitorChrome(unittest.TestCase):
    def test_owner_chrome_mark_sold(self):
        from src.facebook.remover import _is_owner_listing_view, _is_visitor_listing_view

        page = MagicMock()

        def get_by_role(role, name=None, **_k):
            loc = MagicMock()
            pat = getattr(name, "pattern", str(name or ""))
            if "marcar como vendido|mark as sold" in pat or (
                isinstance(name, re.Pattern) and name.search("Marcar como vendido")
            ):
                loc.count.return_value = 1
                loc.first.is_visible.return_value = True
            else:
                loc.count.return_value = 0
                loc.first.is_visible.return_value = False
            return loc

        page.get_by_role.side_effect = get_by_role
        self.assertTrue(_is_owner_listing_view(page))
        self.assertFalse(_is_visitor_listing_view(page))

    def test_visitor_chrome_message(self):
        from src.facebook.remover import _is_owner_listing_view, _is_visitor_listing_view

        page = MagicMock()

        def get_by_role(role, name=None, **_k):
            loc = MagicMock()
            if isinstance(name, re.Pattern) and name.search("Enviar mensaje"):
                loc.count.return_value = 1
                loc.first.is_visible.return_value = True
            else:
                loc.count.return_value = 0
                loc.first.is_visible.return_value = False
            return loc

        page.get_by_role.side_effect = get_by_role
        page.locator.return_value.inner_text.return_value = "x"
        self.assertFalse(_is_owner_listing_view(page))
        self.assertTrue(_is_visitor_listing_view(page))


class TestSellingShelfCardRemove(unittest.TestCase):
    def test_card_mark_as_available_is_sold(self):
        from src.facebook.remover import _shelf_card_is_sold

        card = MagicMock()

        def get_by_role(role, name=None, **_k):
            loc = MagicMock()
            if isinstance(name, re.Pattern) and name.search("Mark as available"):
                loc.count.return_value = 1
                loc.first.is_visible.return_value = True
            else:
                loc.count.return_value = 0
            return loc

        card.get_by_role.side_effect = get_by_role
        card.inner_text.return_value = "Toyota\nMark as available"
        self.assertTrue(_shelf_card_is_sold(card))

    def test_card_active_listing_not_sold(self):
        from src.facebook.remover import _shelf_card_is_sold

        card = MagicMock()
        empty = MagicMock()
        empty.count.return_value = 0
        card.get_by_role.return_value = empty
        card.inner_text.return_value = "Toyota\n$10,000\nMark as sold"
        self.assertFalse(_shelf_card_is_sold(card))

    def test_delete_clicks_more_then_delete_listing(self):
        from src.facebook.remover import _remove_from_selling_shelf

        page = MagicMock()
        link = MagicMock()
        link.get_attribute.return_value = "/marketplace/item/111/"
        card = MagicMock()

        with (
            patch("src.facebook.remover._find_item_link_scrolled", return_value=link),
            patch("src.facebook.remover._shelf_card_root", return_value=card),
            patch("src.facebook.remover._shelf_card_is_sold", return_value=False),
            patch("src.facebook.remover._click_more_on_shelf_card", return_value=True) as more,
            patch("src.facebook.remover._click_menu_action", return_value=True) as menu,
            patch("src.facebook.remover._confirm_if_needed") as confirm,
            patch("src.facebook.remover._perform_removal_on_current_page") as detail,
        ):
            ok = _remove_from_selling_shelf(page, "111", action="delete")

        self.assertTrue(ok)
        more.assert_called_once()
        menu.assert_called_with(page, action="delete")
        confirm.assert_called_once()
        detail.assert_not_called()

    def test_already_sold_mark_sold_action_returns_true(self):
        from src.facebook.remover import _remove_from_selling_shelf

        page = MagicMock()
        link = MagicMock()

        with (
            patch("src.facebook.remover._find_item_link_scrolled", return_value=link),
            patch("src.facebook.remover._shelf_card_root", return_value=MagicMock()),
            patch("src.facebook.remover._shelf_card_is_sold", return_value=True),
            patch("src.facebook.remover._click_more_on_shelf_card") as more,
            patch("src.facebook.remover._click_menu_action") as menu,
        ):
            ok = _remove_from_selling_shelf(page, "222", action="mark_sold")

        self.assertTrue(ok)
        more.assert_not_called()
        menu.assert_not_called()

    def test_already_sold_delete_tries_purge_then_accepts(self):
        from src.facebook.remover import _remove_from_selling_shelf

        page = MagicMock()
        link = MagicMock()

        with (
            patch("src.facebook.remover._find_item_link_scrolled", return_value=link),
            patch("src.facebook.remover._shelf_card_root", return_value=MagicMock()),
            patch("src.facebook.remover._shelf_card_is_sold", return_value=True),
            patch("src.facebook.remover._click_more_on_shelf_card", return_value=True),
            patch("src.facebook.remover._click_menu_action", return_value=False) as menu,
            patch("src.facebook.remover._perform_removal_on_current_page") as detail,
        ):
            ok = _remove_from_selling_shelf(page, "333", action="delete")

        self.assertTrue(ok)
        menu.assert_any_call(page, action="delete")
        detail.assert_not_called()

    def test_confirm_gone_false_when_card_stays_on_shelf(self):
        from src.facebook.remover import _remove_from_selling_shelf

        page = MagicMock()
        link = MagicMock()
        link.get_attribute.return_value = "/marketplace/item/444/"

        with (
            patch("src.facebook.remover._find_item_link_scrolled", return_value=link),
            patch("src.facebook.remover._shelf_card_root", return_value=MagicMock()),
            patch("src.facebook.remover._shelf_card_is_sold", return_value=False),
            patch("src.facebook.remover._click_more_on_shelf_card", return_value=True),
            patch("src.facebook.remover._click_menu_action", return_value=True),
            patch("src.facebook.remover._confirm_if_needed"),
            patch(
                "src.facebook.remover._wait_until_item_gone_from_shelf",
                return_value=False,
            ),
        ):
            ok = _remove_from_selling_shelf(
                page, "444", action="delete", confirm_gone=True
            )
        self.assertFalse(ok)

    def test_confirm_gone_false_when_lazy_load_misses_card(self):
        """Shallow miss must NOT be treated as already gone (duplicate risk)."""
        from src.facebook.remover import _remove_from_selling_shelf

        page = MagicMock()

        with (
            patch("src.facebook.remover._find_item_link_scrolled", return_value=None),
            patch(
                "src.facebook.remover._wait_until_item_gone_from_shelf",
                return_value=True,
            ) as wait_gone,
        ):
            ok = _remove_from_selling_shelf(
                page, "555", action="delete", confirm_gone=True
            )
        self.assertFalse(ok)
        wait_gone.assert_not_called()

    def test_repost_delete_skips_when_still_on_shelf(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"
        log_dir = Path(tempfile.mkdtemp())

        with (
            patch("src.facebook.remover._is_content_unavailable", return_value=False),
            patch("src.facebook.remover._listing_already_gone", return_value=False),
            patch("src.facebook.remover._is_visitor_listing_view", return_value=False),
            patch("src.facebook.remover._is_owner_listing_view", return_value=True),
            patch(
                "src.facebook.remover._perform_removal_on_current_page",
                side_effect=FacebookPostingError("no delete"),
            ),
            patch("src.facebook.remover._remove_from_selling_shelf", return_value=False),
            patch(
                "src.facebook.remover._item_on_active_selling_shelf",
                return_value=True,
            ),
            patch("src.facebook.remover._save_debug"),
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/123/",
                autosell_id="obj_dup",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
                store=MagicMock(),
                account_id="account_1",
            )
        self.assertFalse(ok)

    def test_unconfirmed_remove_does_not_purge_sync_db(self):
        page = MagicMock()
        page.url = "https://www.facebook.com/marketplace/item/1/"
        log_dir = Path(tempfile.mkdtemp())
        store = MagicMock()

        with (
            patch("src.facebook.remover._is_content_unavailable", return_value=False),
            patch("src.facebook.remover._listing_already_gone", return_value=False),
            patch("src.facebook.remover._is_visitor_listing_view", return_value=False),
            patch("src.facebook.remover._is_owner_listing_view", return_value=True),
            patch(
                "src.facebook.remover._perform_removal_on_current_page",
                side_effect=FacebookPostingError("no delete"),
            ),
            patch("src.facebook.remover._remove_from_selling_shelf", return_value=False),
            patch(
                "src.facebook.remover._item_on_active_selling_shelf",
                return_value=False,
            ),
            patch("src.facebook.remover._save_debug"),
        ):
            ok = remove_vehicle_listing(
                page,
                "https://www.facebook.com/marketplace/item/999/",
                autosell_id="obj_keep",
                removal_action="delete",
                log_dir=log_dir,
                require_verified=True,
                store=store,
                account_id="account_1",
            )
        self.assertFalse(ok)
        store.mark_fb_listing_removed.assert_not_called()


class TestShelfVehicleMatch(unittest.TestCase):
    def test_g63_title_matches_card(self):
        from src.facebook.remover import card_text_matches_vehicle

        v = _veh("obj858")
        v.brand = "Mercedes-Benz"
        v.year = "2021"
        v.title = "G63 AMG"
        card = "2021 Mercedes-Benz G63 AMG · $3,399,000 · Needs attention"
        self.assertTrue(card_text_matches_vehicle(card, v))
        self.assertFalse(
            card_text_matches_vehicle("2021 Mercedes-Benz C 200 AMG", v)
        )
        self.assertTrue(
            card_text_matches_vehicle(
                "https://www.facebook.com/marketplace/item/999/",
                v,
                item_id="999",
            )
        )

    def test_stock_id_in_card_text(self):
        from src.facebook.remover import card_text_matches_vehicle

        v = _veh("obj858")
        self.assertTrue(card_text_matches_vehicle("Listing obj858 Chihuahua", v))

    def test_ensure_skips_when_delete_fails(self):
        from src.facebook.remover import ensure_no_matching_shelf_listings

        page = MagicMock()
        v = _veh("obj858")
        v.brand = "Mercedes-Benz"
        v.year = "2021"
        v.title = "G63 AMG"
        link = MagicMock()
        with (
            patch(
                "src.facebook.remover._collect_matching_shelf_links",
                return_value=[("/marketplace/item/1/", link)],
            ),
            patch("src.facebook.remover._delete_shelf_link", return_value=False),
        ):
            ok = ensure_no_matching_shelf_listings(page, v, autosell_id="obj858")
        self.assertFalse(ok)


class TestSessionHealth(unittest.TestCase):
    def test_missing_dir_looks_empty(self):
        path = Path(tempfile.mkdtemp()) / "nope"
        health = session_health_report(path)
        self.assertFalse(health["exists"])
        self.assertTrue(health["looks_empty"])
        msg = format_session_login_error("account_1", path)
        self.assertIn("account_1", msg)
        self.assertIn("fb_login.py", msg)
        self.assertIn("missing", msg.lower())

    def test_empty_dir_looks_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            health = session_health_report(Path(tmp))
            self.assertTrue(health["exists"])
            self.assertTrue(health["looks_empty"])

    def test_cookies_file_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cookies = root / "Default" / "Cookies"
            cookies.parent.mkdir(parents=True)
            cookies.write_bytes(b"x" * 100)
            (root / "Default" / "Preferences").write_text("{}", encoding="utf-8")
            (root / "Local State").write_text("{}", encoding="utf-8")
            health = session_health_report(root)
            self.assertTrue(health["has_cookies_file"])
            self.assertFalse(health["looks_empty"])


class TestExtractItemId(unittest.TestCase):
    def test_id(self):
        self.assertEqual(
            extract_item_id(
                "https://www.facebook.com/marketplace/item/236275427101637/"
            ),
            "236275427101637",
        )


class TestRemoveFromSellingByTitle(unittest.TestCase):
    def test_partial_title_needles_expand_core_substrings(self):
        from src.facebook.remover import (
            _expand_partial_title_needles,
            _strip_title_noise,
            _title_label_matches,
        )

        noisy = "2018 Kia Forte EX Aut · Listed on Marketplace · 12 clicks on listing"
        cleaned = _strip_title_noise(noisy)
        self.assertIn("2018 Kia Forte", cleaned)
        self.assertNotIn("Marketplace", cleaned)
        cores = _expand_partial_title_needles([noisy])
        self.assertTrue(any(c == "2018 Kia Forte EX" or "2018 Kia Forte" in c for c in cores))
        self.assertTrue(
            _title_label_matches(
                "Más opciones para 2018 Kia Forte EX Aut $185,000",
                "2018 Kia Forte EX Aut Listed on Marketplace",
            )
        )
        self.assertTrue(
            _title_label_matches(
                "2018 Kia Forte EX · Active",
                "2018 Kia Forte EX Aut",
            )
        )

    def test_year_lock_rejects_other_model_year(self):
        from src.facebook.remover import (
            _expand_partial_title_needles,
            _title_label_matches,
        )

        cores = _expand_partial_title_needles(
            ["2019 Porsche Cayenne s +"], require_year=True
        )
        self.assertTrue(all("2019" in c for c in cores))
        self.assertFalse(any(c.lower() == "porsche cayenne" for c in cores))
        self.assertTrue(
            _title_label_matches(
                "Más opciones para 2019 Porsche Cayenne s + $890000",
                "2019 Porsche Cayenne",
            )
        )
        self.assertFalse(
            _title_label_matches(
                "Más opciones para 2023 Porsche Cayenne $1200000",
                "2019 Porsche Cayenne",
            )
        )

    def test_visible_title_opens_menu_deletes_and_verifies_gone(self):
        from src.facebook.remover import remove_from_selling_by_title

        page = MagicMock()
        more_btn = MagicMock()
        with (
            patch(
                "src.facebook.remover._sort_selling_oldest_first",
            ),
            patch(
                "src.facebook.remover._find_selling_title_more_button",
                return_value=None,
            ),
            patch(
                "src.facebook.remover._find_selling_card_anchor_by_title",
                return_value=more_btn,
            ),
            patch("src.facebook.remover._menu_open", return_value=True),
            patch(
                "src.facebook.remover._click_menu_action",
                return_value=True,
            ) as menu,
            patch("src.facebook.remover._confirm_if_needed", return_value=True) as confirm,
            patch("src.facebook.remover._dismiss_delete_survey_if_needed"),
            patch("src.facebook.remover._wait_deleted_card_settle") as settle,
            patch("src.facebook.remover._wait_title_needles_hidden", return_value=True),
            patch(
                "src.facebook.remover._verify_title_delete_after_reload",
                return_value=True,
            ) as verify,
        ):
            ok = remove_from_selling_by_title(
                page, ["2018 Audi Q5"], action="delete"
            )
        self.assertTrue(ok)
        more_btn.click.assert_called()
        menu.assert_called_with(page, action="delete")
        confirm.assert_called()
        settle.assert_called()
        verify.assert_called()

    def test_unconfirmed_when_title_still_visible(self):
        from src.facebook.remover import remove_from_selling_by_title

        page = MagicMock()
        more_btn = MagicMock()
        with (
            patch("src.facebook.remover._sort_selling_oldest_first"),
            patch(
                "src.facebook.remover._find_selling_title_more_button",
                return_value=more_btn,
            ),
            patch("src.facebook.remover._menu_open", return_value=True),
            patch("src.facebook.remover._click_menu_action", return_value=True),
            patch("src.facebook.remover._confirm_if_needed", return_value=True),
            patch("src.facebook.remover._dismiss_delete_survey_if_needed"),
            patch("src.facebook.remover._wait_deleted_card_settle"),
            patch("src.facebook.remover._wait_title_needles_hidden", return_value=False),
            patch(
                "src.facebook.remover._verify_title_delete_after_reload",
                return_value=False,
            ),
        ):
            ok = remove_from_selling_by_title(
                page, ["2018 Audi Q5"], action="delete"
            )
        self.assertFalse(ok)

    def test_settle_then_hard_reload_before_post_check(self):
        """Settle → soft hidden wait → hard reload verify (not stale DOM)."""
        from src.facebook.remover import remove_from_selling_by_title

        page = MagicMock()
        more_btn = MagicMock()
        order: list[str] = []

        def _settle(*_a, **_k):
            order.append("settle")

        def _hidden(*_a, **_k):
            order.append("hidden")
            return True

        def _verify(*_a, **_k):
            order.append("reload_verify")
            return True

        with (
            patch("src.facebook.remover._sort_selling_oldest_first"),
            patch(
                "src.facebook.remover._find_selling_title_more_button",
                return_value=more_btn,
            ),
            patch("src.facebook.remover._menu_open", return_value=True),
            patch("src.facebook.remover._click_menu_action", return_value=True),
            patch("src.facebook.remover._confirm_if_needed", return_value=True),
            patch("src.facebook.remover._dismiss_delete_survey_if_needed"),
            patch(
                "src.facebook.remover._wait_deleted_card_settle",
                side_effect=_settle,
            ),
            patch(
                "src.facebook.remover._wait_title_needles_hidden",
                side_effect=_hidden,
            ),
            patch(
                "src.facebook.remover._verify_title_delete_after_reload",
                side_effect=_verify,
            ),
        ):
            ok = remove_from_selling_by_title(
                page, ["2018 Audi Q5"], action="delete"
            )
        self.assertTrue(ok)
        self.assertEqual(order[:3], ["settle", "hidden", "reload_verify"])

    def test_verify_after_reload_ok_when_stale_dom_cleared(self):
        """Title still in live DOM is ignored; gone after page.reload → OK."""
        from src.facebook.remover import _verify_title_delete_after_reload

        page = MagicMock()
        with (
            patch("src.facebook.remover._reload_selling_shelf_fresh") as reload_fn,
            patch(
                "src.facebook.remover._title_still_on_selling_shelf",
                return_value=False,
            ),
        ):
            ok = _verify_title_delete_after_reload(
                page, ["2018 Audi Q5"], require_year=True
            )
        self.assertTrue(ok)
        reload_fn.assert_called()

    def test_verify_ok_when_item_url_unreachable(self):
        from src.facebook.remover import _verify_title_delete_after_reload

        page = MagicMock()
        with (
            patch("src.facebook.remover._reload_selling_shelf_fresh"),
            patch(
                "src.facebook.remover._title_still_on_selling_shelf",
                return_value=True,
            ),
            patch(
                "src.facebook.remover._item_listing_unreachable",
                return_value=True,
            ),
        ):
            ok = _verify_title_delete_after_reload(
                page,
                ["2018 Audi Q5"],
                item_id="555",
                listing_url="https://www.facebook.com/marketplace/item/555/",
            )
        self.assertTrue(ok)

    def test_reload_selling_shelf_fresh_calls_reload(self):
        from src.facebook.remover import _reload_selling_shelf_fresh

        page = MagicMock()
        with patch("src.facebook.remover._sort_selling_oldest_first"):
            _reload_selling_shelf_fresh(page)
        page.goto.assert_called()
        page.reload.assert_called_with(
            wait_until="domcontentloaded", timeout=90_000
        )

    def test_wait_deleted_card_settle_waits_detached(self):
        from src.facebook.remover import _wait_deleted_card_settle

        page = MagicMock()
        card = MagicMock()
        _wait_deleted_card_settle(page, card, settle_ms=2_800)
        card.wait_for.assert_any_call(state="detached", timeout=2_800)

    def test_card_root_opens_more_when_first_click_misses(self):
        from src.facebook.remover import remove_from_selling_by_title

        page = MagicMock()
        card = MagicMock()
        more_btn = MagicMock()
        with (
            patch("src.facebook.remover._sort_selling_oldest_first"),
            patch(
                "src.facebook.remover._find_selling_title_more_button",
                return_value=None,
            ),
            patch(
                "src.facebook.remover._find_selling_card_anchor_by_title",
                return_value=card,
            ),
            patch(
                "src.facebook.remover._menu_open",
                side_effect=[False, True],
            ),
            patch(
                "src.facebook.remover._more_button_in_card",
                return_value=more_btn,
            ),
            patch("src.facebook.remover._click_menu_action", return_value=True),
            patch("src.facebook.remover._confirm_if_needed", return_value=True),
            patch("src.facebook.remover._dismiss_delete_survey_if_needed"),
            patch("src.facebook.remover._wait_deleted_card_settle"),
            patch("src.facebook.remover._wait_title_needles_hidden", return_value=True),
            patch(
                "src.facebook.remover._verify_title_delete_after_reload",
                return_value=True,
            ),
        ):
            ok = remove_from_selling_by_title(
                page, ["2018 Kia Forte EX"], action="delete"
            )
        self.assertTrue(ok)
        more_btn.click.assert_called()

    def test_confirm_if_needed_prefers_dialog_button(self):
        from src.facebook.remover import _confirm_if_needed

        page = MagicMock()
        dialog = MagicMock()
        btn = MagicMock()
        btn.count.return_value = 1
        btn.first.is_visible.return_value = True
        dialog.count.return_value = 1
        dialog.last.get_by_role.return_value = btn
        dialog.last.locator.return_value.count.return_value = 0
        page.locator.return_value = dialog
        page.locator.return_value.first.wait_for = MagicMock()
        # After confirm, hidden wait on dialog.
        page.get_by_role.return_value.count.return_value = 0

        with patch("src.facebook.remover._dismiss_delete_survey_if_needed"):
            ok = _confirm_if_needed(page, prefer_delete=True)
        self.assertTrue(ok)
        btn.first.click.assert_called()


if __name__ == "__main__":
    unittest.main()
