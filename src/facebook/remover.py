from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import urlparse

from playwright.sync_api import Locator, Page

from src.facebook.errors import FacebookPostingError
from src.facebook.poster import _save_debug
from src.facebook.util import env_int
from src.models import Vehicle

RemovalAction = Literal["delete", "mark_sold"]

SELLING_URL = "https://www.facebook.com/marketplace/you/selling"
DASHBOARD_URL = "https://www.facebook.com/marketplace/you/dashboard"


def _dom_settle_ms(default: int = 900) -> int:
    """Post-navigation settle; override with ``FB_DOM_SETTLE_MS`` (default ~0.9s)."""
    return max(200, env_int("FB_DOM_SETTLE_MS", default))


def _settle(page: Page, ms: int | None = None) -> None:
    try:
        page.wait_for_timeout(int(ms if ms is not None else _dom_settle_ms()))
    except Exception:
        pass


def _shelf_confirm_passes() -> int:
    """Thorough shelf confirm passes (default 1; was 2)."""
    return max(1, env_int("FB_SHELF_CONFIRM_PASSES", 1))

_ALREADY_GONE_PHRASES = (
    "isn't available",
    "is not available",
    "isn't available right now",
    "content isn't available",
    "this content isn't available",
    "this content is no longer available",
    "no longer available",
    "no está disponible",
    "no esta disponible",
    "contenido no está disponible",
    "contenido no esta disponible",
    "este contenido no está disponible",
    "this listing is unavailable",
    "listing is unavailable",
    "listing unavailable",
    "esta publicación no está disponible",
    "publicación no disponible",
    "item not available",
    "not available right now",
    "has been deleted",
    "ha sido eliminada",
    "ha sido eliminado",
    "was deleted",
    "se eliminó",
    "se elimino",
    "page isn't available",
    "la página no está disponible",
    "sorry, this content isn't available",
    "lo sentimos, este contenido no está disponible",
)

# Sold / pending / out-of-stock counts as deactivated for repost (FB allows re-list).
_SOLD_OR_INACTIVE_PHRASES = (
    "marcado como vendido",
    "marked as sold",
    "you marked this as sold",
    "marcaste esto como vendido",
    "this item has been sold",
    "this listing has been sold",
    "this item is sold",
    "listing is sold",
    "item is sold",
    "está vendido",
    "esta vendido",
    "artículo vendido",
    "articulo vendido",
    "publicación vendida",
    "publicacion vendida",
    "sold out",
    "out of stock",
    "agotado",
    "sin existencias",
    "no disponible",
    "not available for sale",
    "marcar como disponible",  # mark-as-available control label in body scrape
    "mark as available",
    "marcado como pendiente",
    "marked as pending",
    "en pendiente",
    "pending sale",
)

# Standalone status chips on detail / shelf cards (ES/EN).
_SOLD_STATUS_TOKEN = re.compile(
    r"(?:^|[\s|•·/\-–—\[\('\"])"
    r"(?:vendido|sold|pending|pendiente|agotado)"
    r"(?:$|[\s|•·/\-–—\]\),'\"])",
    re.I | re.M,
)

# Active inventory only — sold items often remain linked under “Vendidos”.
_ACTIVE_SELLING_SHELVES = (
    SELLING_URL,
    f"{SELLING_URL}?status=ACTIVE",
    f"{SELLING_URL}?state=LIVE",
    f"{SELLING_URL}/?status=ACTIVE",
    "https://www.facebook.com/marketplace/you/selling/?status=IN_STOCK",
    "https://www.facebook.com/marketplace/you/selling?status=IN_STOCK",
)

_MARK_AVAILABLE = re.compile(
    r"mark as available|marcar como disponible",
    re.I,
)
_MARK_SOLD = re.compile(
    r"mark as sold|marcar como vendido|marcar vendido|mark sold|"
    r"^\s*sold\s*$",
    re.I,
)
_MARK_PENDING = re.compile(
    r"mark as pending|marcar como pendiente|mark pending|"
    r"^\s*pending\s*$",
    re.I,
)
_EDIT_LISTING = re.compile(
    r"^\s*edit\s*$|^\s*editar\s*$|edit listing|editar publicación|"
    r"edit item|editar anuncio",
    re.I,
)
_MANAGE_LISTING = re.compile(
    r"manage listing|administrar publicación|administrar anuncio|"
    r"^\s*manage\s*$|^\s*administrar\s*$",
    re.I,
)
_MESSAGE_SELLER = re.compile(
    r"send message|enviar mensaje|message seller|enviar un mensaje|"
    r"message the seller|mensajear al vendedor",
    re.I,
)
_DELETE_PATTERNS = (
    # Needs attention / duplicates primary CTA (EN + ES).
    re.compile(
        r"delete and try again|"
        r"elim[ií]nala y vuelve a intentarlo|"
        r"elim[ií]nalo y vuelve a intentarlo|"
        r"eliminar y volver a intentar|"
        r"borra(?:r)? y vuelve a intentarlo",
        re.I,
    ),
    re.compile(
        r"delete listing|eliminar publicación|delete this listing|"
        r"eliminar esta publicación|eliminar anuncio|delete item|"
        r"eliminar artículo|remove listing|delete forever|"
        r"eliminar para siempre|borrar publicación|borrar anuncio|"
        r"delete post|delete this post",
        re.I,
    ),
    re.compile(r"^\s*delete\s*$|^\s*eliminar\s*$|^\s*borrar\s*$", re.I),
)
_MORE_MENU = re.compile(
    r"more options|more|más opciones|opciones|manage|administrar|"
    r"see more|ver más|actions|acciones|listing options|"
    r"opciones de la publicación|opciones del anuncio",
    re.I,
)
# Direct aria-labels (EN + ES) for owner listing controls.
_OWNER_ACTION_ARIA = (
    '[aria-label="Mark as sold"]',
    '[aria-label="Mark as pending"]',
    '[aria-label="Delete listing"]',
    '[aria-label="Delete"]',
    '[aria-label="Edit"]',
    '[aria-label="Edit listing"]',
    '[aria-label="Marcar como vendido"]',
    '[aria-label="Marcar como pendiente"]',
    '[aria-label="Eliminar publicación"]',
    '[aria-label="Eliminar"]',
    '[aria-label="Editar"]',
    '[aria-label="Editar publicación"]',
    '[aria-label*="Mark as sold" i]',
    '[aria-label*="Mark as pending" i]',
    '[aria-label*="Delete listing" i]',
    '[aria-label*="Marcar como vendido" i]',
    '[aria-label*="Marcar como pendiente" i]',
    '[aria-label*="Eliminar publicación" i]',
)
_MORE_ARIA_SELECTORS = (
    '[aria-label="Más opciones"]',
    '[aria-label="More options"]',
    '[aria-label="Más"]',
    '[aria-label="More"]',
    '[aria-label*="Más opciones" i]',
    '[aria-label*="More options" i]',
    '[aria-label*="Opciones" i]',
    '[aria-label*="Options" i]',
    '[aria-label*="Administrar" i]',
    '[aria-label*="Manage" i]',
    '[aria-label*="acciones" i]',
    '[aria-label*="Actions" i]',
)

# Owner selling dashboards — active, pending, attention, draft, sold, dashboard.
_SELLING_SHELVES = (
    SELLING_URL,
    f"{SELLING_URL}?status=ACTIVE",
    f"{SELLING_URL}?status=LIVE",
    f"{SELLING_URL}?state=LIVE",
    f"{SELLING_URL}?status=IN_STOCK",
    f"{SELLING_URL}?status=PENDING",
    f"{SELLING_URL}?status=PENDING_SALE",
    f"{SELLING_URL}?status=NEED_ATTENTION",
    f"{SELLING_URL}?status=NEEDS_ATTENTION",
    f"{SELLING_URL}?status=IN_REVIEW",
    f"{SELLING_URL}?status=DRAFT",
    f"{SELLING_URL}?status=HIDDEN",
    f"{SELLING_URL}?status=INACTIVE",
    f"{SELLING_URL}?status=SOLD",
    "https://www.facebook.com/marketplace/you/pending",
    DASHBOARD_URL,
    "https://www.facebook.com/marketplace/you/selling/?status=IN_STOCK",
)


def extract_item_id(listing_url: str) -> str | None:
    """Pull Marketplace item id from a listing URL."""
    if not listing_url:
        return None
    match = re.search(r"/item/(\d+)", listing_url)
    if match:
        return match.group(1)
    path = urlparse(listing_url).path.rstrip("/")
    tail = path.split("/")[-1] if path else ""
    return tail if tail.isdigit() else None


def remove_vehicle_listing(
    page: Page,
    listing_url: str,
    *,
    autosell_id: str,
    removal_action: str,
    log_dir: Path,
    require_verified: bool = False,
    store: object | None = None,
    account_id: str | None = None,
    vehicle: Vehicle | None = None,
    title_needles: list[str] | None = None,
    skip_graphql: bool = False,
) -> bool:
    """Remove a Marketplace listing.

    Returns True when the listing is confirmed gone/unavailable.

    When ``require_verified`` is True (repost/bump path), **always hard-deletes**
    (never Mark as sold) and requires shelf absence before create.

    Soft failures (controls not found) return False with a WARNING instead of
    raising, so the caller can continue the queue.

    Optional ``store`` + ``account_id``: call ``mark_fb_listing_removed`` when
    treating visitor-chrome orphans (not on selling shelf) as already deleted.

    Strategies (in order):
    1. Open ``listing_url`` — treat 404 / unavailable as already removed
    2. Delete via listing detail menu (ES/EN + three-dot aria-labels)
    3. Fallback: find item on ``/marketplace/you/selling`` by item id
    4. Fallback: titled ``Más opciones para {title}`` / ``More options for`` menu
    """
    action = (removal_action or "delete").strip().lower()
    if action not in ("delete", "mark_sold"):
        action = "delete"

    from src.facebook.graphql.mode import (
        graphql_enabled,
        graphql_ui_fallback,
        project_root_from_log_dir,
    )

    # Repost/bump (7-day rotation): never Mark as sold — hard-delete only.
    if require_verified and action != "delete":
        print(
            f"  {autosell_id}: require_verified bump path — "
            f"coerce {action!r} → hard delete (no Mark as sold)",
            flush=True,
        )
        action = "delete"

    # GraphQL has no mark_sold mutation — sold/removed catalog units hard-delete.
    if graphql_enabled() and action == "mark_sold":
        print(
            f"  {autosell_id}: GraphQL mode — coerce mark_sold → hard delete",
            flush=True,
        )
        action = "delete"

    item_id = extract_item_id(listing_url)
    must_purge = bool(require_verified and action == "delete")
    print(
        f"  {autosell_id}: remove start action={action} "
        f"item_id={item_id or '?'} url={listing_url}"
        f"{' (must leave selling shelf before create)' if must_purge else ''}"
    )

    # Direct GraphQL hard-delete (skips fragile UI menus) when enabled.
    # On failure / rate-limit / unconfirmed HTTP: always try Playwright shelf
    # delete when FB_GQL_FALLBACK_UI=1 (default).
    if action == "delete" and graphql_enabled() and not skip_graphql:
        from src.facebook.graphql.errors import (
            FacebookGraphqlFallback,
            is_rate_limit_error,
        )
        from src.facebook.graphql.remover import remove_vehicle_listing_graphql

        allow_ui = graphql_ui_fallback()
        try:
            ok = remove_vehicle_listing_graphql(
                page.context,
                listing_url,
                autosell_id=autosell_id,
                removal_action="delete",
                log_dir=log_dir,
                page=page,
                root=project_root_from_log_dir(log_dir),
                store=store,
                account_id=account_id,
            )
            if ok:
                print(f"  {autosell_id}: GraphQL hard-delete verified", flush=True)
                return True
            if allow_ui:
                print(
                    f"  {autosell_id}: GraphQL delete unconfirmed → Playwright UI",
                    flush=True,
                )
            elif require_verified:
                raise FacebookPostingError(
                    f"GraphQL delete unconfirmed for {autosell_id} "
                    f"and UI fallback disabled"
                )
            else:
                print(
                    f"  WARNING: {autosell_id}: GraphQL delete unconfirmed "
                    f"(UI fallback disabled)",
                    flush=True,
                )
                return False
        except FacebookGraphqlFallback as exc:
            if not allow_ui:
                if require_verified:
                    raise FacebookPostingError(
                        f"GraphQL delete unavailable and UI fallback disabled: {exc}"
                    ) from exc
                print(
                    f"  WARNING: {autosell_id}: GraphQL delete unavailable: {exc}",
                    flush=True,
                )
                return False
            print(
                f"  {autosell_id}: GraphQL delete fallback → UI ({exc})",
                flush=True,
            )
        except FacebookPostingError as exc:
            # Unconfirmed HTTP / rate-limit → Playwright, never soft-skip.
            if not allow_ui:
                raise
            why = "rate-limit" if is_rate_limit_error(exc) else "failed"
            print(
                f"  {autosell_id}: GraphQL delete {why} → Playwright UI ({exc})",
                flush=True,
            )
        except Exception as exc:
            if not allow_ui:
                raise
            why = "rate-limit" if is_rate_limit_error(exc) else "error"
            print(
                f"  {autosell_id}: GraphQL delete {why} → Playwright UI ({exc})",
                flush=True,
            )

    def _needles() -> list[str]:
        if title_needles:
            return list(title_needles)
        if vehicle is not None:
            from src.facebook.renewer import _match_needles

            return _match_needles(vehicle)
        return []

    def _scrape_detail_title_needles() -> list[str]:
        try:
            title = page.evaluate(
                """() => {
                  const h = document.querySelector("h1");
                  if (h && h.innerText) return h.innerText.trim();
                  const t = document.title || "";
                  return t.replace(/\\s*\\|\\s*Facebook.*/i, "")
                          .replace(/^Marketplace\\s*-\\s*/i, "").trim();
                }"""
            )
            if isinstance(title, str) and len(title.strip()) >= 5:
                return [title.strip()]
        except Exception:
            pass
        return []

    def _try_title_menu_remove() -> bool:
        needles = _needles() or _scrape_detail_title_needles()
        if not needles:
            print(
                f"  {autosell_id}: no title needles for shelf title-menu delete",
                flush=True,
            )
            return False
        print(
            f"  {autosell_id}: trying title-menu shelf removal "
            f"needles={needles[:3]!r}",
            flush=True,
        )
        # Year-lock title match (2019 Porsche must not hit 2023 Porsche Cayenne).
        if remove_from_selling_by_title(
            page,
            needles,
            action=action,
            require_year=True,
            item_id=item_id or "",
            listing_url=listing_url or "",
        ):
            return True
        # Never fall back to Mark as sold on delete/bump — sold ghosts cause
        # FB "This looks like a duplicate" when recreating.
        return False

    def _confirm_already_removed() -> bool:
        """Manual delete/sold: detail gone + title absent from selling shelf."""
        try:
            page.goto(listing_url, wait_until="domcontentloaded", timeout=60_000)
            _settle(page)
        except Exception as exc:
            print(
                f"  {autosell_id}: ALREADY_REMOVED check nav failed ({exc})",
                flush=True,
            )
        detail_gone = _detail_looks_manually_gone(page)
        if not detail_gone:
            print(
                f"  {autosell_id}: not ALREADY_REMOVED — detail still looks live "
                f"(owner Mark as sold / active chrome)",
                flush=True,
            )
            return False

        needles = _needles() or _scrape_detail_title_needles()
        # Year-locked presence check — 2019 must not see 2023 Porsche as "still live".
        if needles and selling_title_present(
            page, needles, max_scrolls=20, require_year=True
        ):
            print(
                f"  {autosell_id}: not ALREADY_REMOVED — title still on selling shelf",
                flush=True,
            )
            return False

        if not needles and not _is_content_unavailable(page):
            # Without a title we only trust hard unavailable/404 pages.
            print(
                f"  {autosell_id}: not ALREADY_REMOVED — no title needles and "
                f"detail not clearly unavailable",
                flush=True,
            )
            return False

        print(
            f"  {autosell_id}: ALREADY_REMOVED — detail unavailable/sold and "
            f"title not on selling shelf; clearing sync.db for CREATE_NEW",
            flush=True,
        )
        return True

    def _purge_orphan_mapping(
        reason: str, *, allow_already_removed: bool = False
    ) -> bool:
        # Modern selling UI lists cards via "Más opciones para {title}" with
        # zero /marketplace/item/ anchors. Absence of item_id links must NOT
        # clear sync.db (false "already gone" → lost mappings / duplicates).
        if must_purge and not allow_already_removed:
            try:
                page.goto(SELLING_URL, wait_until="domcontentloaded", timeout=90_000)
                _settle(page)
            except Exception:
                pass
            if _shelf_title_ui_without_item_links(page):
                print(
                    f"WARNING: {autosell_id}: refusing orphan purge ({reason}) — "
                    f"selling shelf has title menus but no item links; "
                    f"attempting title-menu delete",
                    flush=True,
                )
                if _try_title_menu_remove():
                    reason = f"verified title-menu remove after: {reason}"
                elif _confirm_already_removed():
                    reason = f"ALREADY_REMOVED after: {reason}"
                else:
                    return False
        print(
            f"WARNING: {autosell_id}: {reason} — treating as already "
            f"deleted/unavailable; purging sync.db mapping"
        )
        if store is not None and account_id:
            try:
                store.mark_fb_listing_removed(  # type: ignore[attr-defined]
                    autosell_id,
                    account_id,
                    clear_url=True,
                )
                print(
                    f"  {autosell_id}: sync.db cleared "
                    f"(status=removed, url=null) account={account_id}"
                )
            except Exception as exc:
                print(f"WARNING: {autosell_id}: sync.db purge failed: {exc}")
        return True

    # --- Primary: listing detail URL ---
    try:
        page.goto(listing_url, wait_until="domcontentloaded", timeout=90_000)
        _settle(page, _dom_settle_ms(1_100))
    except Exception as exc:
        print(f"  {autosell_id}: listing URL navigation failed ({exc}) — checking if gone")

    if _is_content_unavailable(page):
        if must_purge and item_id:
            if _item_on_active_selling_shelf(page, item_id):
                print(
                    f"  {autosell_id}: detail unavailable but item still on "
                    f"selling shelf — will delete from shelf"
                )
            else:
                return _purge_orphan_mapping(
                    "listing content isn't available and not on selling shelf "
                    "(already deleted/unavailable)"
                )
        else:
            return _purge_orphan_mapping(
                "listing content isn't available (already deleted/unavailable)"
            )

    if _listing_already_gone(page, listing_url=listing_url, item_id=item_id):
        if must_purge and item_id:
            if not _item_on_active_selling_shelf(page, item_id):
                return _purge_orphan_mapping(
                    "listing already gone and not on selling shelf"
                )
            print(
                f"  {autosell_id}: detail looks gone/sold but card still on "
                f"shelf — will delete listing (avoid FB duplicate)"
            )
        else:
            return _purge_orphan_mapping(
                "listing already sold/unavailable on detail view"
            )

    visitor_detail = _is_visitor_listing_view(page)
    owner_detail = _is_owner_listing_view(page)
    saw_visitor_only = bool(visitor_detail and not owner_detail)
    if saw_visitor_only:
        print(
            f"  {autosell_id}: detail looks like buyer/visitor view "
            f"(Enviar mensaje / Message seller present; no Edit / Mark as sold) — "
            f"skipping detail menus, going to selling shelf"
        )
        last_error = FacebookPostingError(
            "Listing detail is visitor chrome (not owner). "
            "Usually wrong Facebook account owns this listing, or posting Page ≠ session."
        )
    else:
        last_error = None
        try:
            _perform_removal_on_current_page(page, action=action)
            page.wait_for_timeout(2_000)
        except Exception as exc:
            last_error = exc
            print(f"  {autosell_id}: detail-page remove failed: {exc}")
            # No Mark as sold fallback — bump/delete path must hard-delete only.

    if _is_content_unavailable(page) or _listing_already_gone(
        page, listing_url=listing_url, item_id=item_id
    ):
        print(f"  {autosell_id}: listing gone after detail remove")
        if must_purge and item_id:
            if not _item_on_active_selling_shelf(page, item_id):
                return _purge_orphan_mapping(
                    "listing gone after detail remove and left selling shelf"
                )
            print(
                f"  {autosell_id}: still on selling shelf after detail remove"
            )
        else:
            return _purge_orphan_mapping("listing gone after detail remove")

    # --- Fallback: selling shelf (scroll-loaded inventory) ---
    # After a failed detail delete: thorough find + delete. Never treat a
    # shallow "not found" as success (lazy-load false negative → duplicates).
    shelf_removed = False
    if item_id:
        try:
            print(f"  {autosell_id}: trying selling-shelf removal for item {item_id}")
            if _remove_from_selling_shelf(
                page,
                item_id,
                action=action,
                confirm_gone=must_purge,
                quick=False,
            ):
                shelf_removed = True
                page.wait_for_timeout(1_000)
            # No mark_sold shelf retry — hard-delete only.
        except Exception as exc:
            last_error = exc
            print(f"  {autosell_id}: selling-shelf remove failed: {exc}")

    # Modern shelf: no /marketplace/item/ anchors — match by vehicle title.
    if not shelf_removed and (
        must_purge or _shelf_title_ui_without_item_links(page)
    ):
        if _try_title_menu_remove():
            shelf_removed = True
            page.wait_for_timeout(1_000)

    # Visitor chrome + thorough shelf absence → orphan / already-deleted URL.
    if saw_visitor_only and item_id and not shelf_removed:
        if not _item_on_active_selling_shelf(page, item_id):
            return _purge_orphan_mapping(
                "visitor/buyer detail chrome and item not found on selling shelf"
            )

    if must_purge and item_id:
        # Only purge sync.db after verified shelf delete, or detail dead +
        # thorough shelf absence (never on a shallow first-paint miss).
        if shelf_removed:
            print(f"  {autosell_id}: selling-shelf purge confirmed — safe to create")
            return _purge_orphan_mapping(
                "verified delete — item left selling shelf",
                allow_already_removed=True,
            )

        detail_dead = _is_content_unavailable(page) or _listing_already_gone(
            page, listing_url=listing_url, item_id=item_id
        )
        if detail_dead and not _item_on_active_selling_shelf(page, item_id):
            return _purge_orphan_mapping(
                "detail unavailable and thorough shelf search found no card"
            )

        # Manual delete/sold: detail gone + title not on shelf → clear URL, CREATE_NEW.
        if _confirm_already_removed():
            return _purge_orphan_mapping(
                "ALREADY_REMOVED — listing missing/sold on Facebook",
                allow_already_removed=True,
            )

        print(
            f"WARNING: {autosell_id}: removal UNCONFIRMED after detail+shelf "
            f"attempts — SKIP_CREATE to avoid 'publicación duplicada' (FAILED)"
        )
        _save_debug(page, log_dir, autosell_id, "remove_unconfirmed")
        return False

    if _is_content_unavailable(page) or _listing_already_gone(
        page, listing_url=listing_url, item_id=item_id
    ):
        return _purge_orphan_mapping("listing gone after selling-shelf remove")

    # Detail again after opening from selling
    try:
        page.goto(listing_url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(2_000)
        if _is_content_unavailable(page):
            return _purge_orphan_mapping(
                "content isn't available after shelf attempt"
            )
        if _listing_already_gone(page, listing_url=listing_url, item_id=item_id):
            if require_verified and not _is_content_unavailable(page):
                _assert_removed_or_raise(page, listing_url, autosell_id, log_dir)
            return True
        # Hard-delete only — no Mark as sold alternate.
        if action != "delete":
            try:
                print(f"  {autosell_id}: fallback action=delete")
                _perform_removal_on_current_page(page, action="delete")
                page.wait_for_timeout(2_000)
            except Exception as exc:
                last_error = exc
    except Exception as exc:
        last_error = exc

    if saw_visitor_only and item_id and not _item_on_any_selling_shelf(page, item_id):
        return _purge_orphan_mapping(
            "visitor/buyer detail chrome and item not found on selling shelf"
        )

    if require_verified:
        if _verify_listing_removed(page, listing_url):
            print(f"  {autosell_id}: removal verified (listing gone/sold)")
            return True
        if _is_content_unavailable(page):
            return _purge_orphan_mapping(
                "content isn't available on final check"
            )
        _save_debug(page, log_dir, autosell_id, "remove_failed")
        ownership_hint = ""
        try:
            if _is_visitor_listing_view(page) and not _is_owner_listing_view(page):
                ownership_hint = (
                    " Detail page is still visitor/buyer chrome — this Facebook "
                    "session likely does not own the listing (wrong account or Page). "
                    "Refresh the correct seller profile or remap sync.db account."
                )
        except Exception:
            pass
        detail = f": {last_error}" if last_error else ""
        print(
            f"WARNING: {autosell_id}: Delete/mark-sold controls not found "
            f"(EN: 'Mark as sold' / 'Delete listing'; "
            f"ES: 'Marcar como vendido' / 'Eliminar publicación') "
            f"and listing still active{detail}.{ownership_hint} "
            f"— skipping this item; continuing queue"
        )
        return False

    if _listing_already_gone(page, listing_url=listing_url, item_id=item_id):
        return True
    if _is_content_unavailable(page):
        return _purge_orphan_mapping("content isn't available")
    if last_error is not None:
        _save_debug(page, log_dir, autosell_id, "remove_failed")
        print(
            f"WARNING: {autosell_id}: remove failed ({last_error}) "
            f"— skipping this item; continuing queue"
        )
        return False
    if _listing_already_gone(page, listing_url=listing_url, item_id=item_id):
        return True
    print(
        f"WARNING: {autosell_id}: could not confirm removal "
        f"— skipping this item; continuing queue"
    )
    return False



def _item_on_any_selling_shelf(page: Page, item_id: str) -> bool:
    """True if item appears on any owner selling/dashboard shelf (scrolled)."""
    for shelf in _SELLING_SHELVES:
        try:
            page.goto(shelf, wait_until="domcontentloaded", timeout=90_000)
            _settle(page)
        except Exception:
            continue
        if _find_item_link_scrolled(page, item_id, max_scrolls=12) is not None:
            return True
    return False


def _item_on_active_selling_shelf(
    page: Page, item_id: str, *, max_scrolls: int = 12
) -> bool:
    """Thorough search of *active* selling shelves with forced lazy-load scroll.

    A shallow first-paint miss must NOT be treated as "already gone" — FB
    virtualizes the selling list, so we scroll until the card appears or the
    scroll budget is exhausted.
    """
    for shelf in _ACTIVE_SELLING_SHELVES:
        try:
            page.goto(shelf, wait_until="domcontentloaded", timeout=45_000)
            _settle(page)
        except Exception:
            continue
        if _find_item_link_scrolled(page, item_id, max_scrolls=max_scrolls) is not None:
            return True
    return False


def _item_on_selling_shelf_quick(page: Page, item_id: str) -> bool:
    """Back-compat alias — still does a real scrolled active-shelf search."""
    return _item_on_active_selling_shelf(page, item_id, max_scrolls=10)


_BRAND_STOP = frozenset({"the", "and", "de", "la", "el", "del"})


def _norm_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def vehicle_shelf_match_spec(vehicle: Vehicle) -> tuple[str, list[str], list[str], str]:
    """year, brand_words, model_tokens, autosell_id — used to match shelf cards."""
    year = re.sub(r"\D", "", vehicle.year or "")[:4]
    brand_words = [w for w in _norm_words(vehicle.brand) if w not in _BRAND_STOP]
    brand_set = set(brand_words)
    model_tokens = [
        w
        for w in _norm_words(vehicle.title)
        if w not in _BRAND_STOP and w not in brand_set and len(w) >= 2
    ]
    return year, brand_words, model_tokens, (vehicle.autosell_id or "").lower()


def card_text_matches_vehicle(card_text: str, vehicle: Vehicle, *, item_id: str | None = None) -> bool:
    """True if shelf-card text/href looks like this catalog vehicle."""
    blob = (card_text or "").lower()
    if item_id and item_id in blob:
        return True
    year, brand_words, model_tokens, autosell_id = vehicle_shelf_match_spec(vehicle)
    if autosell_id and autosell_id in blob:
        return True
    words = set(_norm_words(card_text))
    if year and year not in words and year not in blob:
        return False
    # Brand: require the first distinctive token (mercedes, bmw, ram, …).
    if brand_words:
        primary = brand_words[0]
        if primary not in words and primary not in blob:
            return False
    if not model_tokens:
        # Year+brand only is too broad unless stock id was already matched.
        return False
    return all(tok in words or tok in blob for tok in model_tokens)


def assert_hard_delete_verified(
    page: Page,
    *,
    listing_url: str | None,
    item_id: str | None = None,
    vehicle: Vehicle | None = None,
    autosell_id: str = "",
) -> bool:
    """Blocking post-DELETE gate: old listing must be fully gone before CREATE.

    Fail-closed. Sold/deactivated-only is NOT enough — Facebook still flags
    duplicates when the prior post remains under Needs attention / review.
    Checks:
      1. Detail URL is unavailable/gone (not live owner chrome)
      2. ``item_id`` absent from *all* selling shelves (incl. NEED_ATTENTION)
      3. No title/model-matching cards remain on those shelves
    """
    label = autosell_id or (vehicle.autosell_id if vehicle else "?")
    resolved_id = item_id or (extract_item_id(listing_url) if listing_url else None)

    # Settle CDN / dashboard lag after delete click.
    try:
        page.wait_for_timeout(2_500)
    except Exception:
        pass

    if listing_url:
        try:
            page.goto(listing_url, wait_until="domcontentloaded", timeout=60_000)
            _settle(page, 2_000)
        except Exception as exc:
            print(
                f"  {label}: HARD_DELETE detail nav failed ({exc}) — "
                f"treating as gone for URL check",
                flush=True,
            )
        else:
            if _is_owner_listing_view(page) or _looks_like_live_listing(page):
                print(
                    f"WARNING: {label}: HARD_DELETE fail — detail still live "
                    f"owner listing at {listing_url}",
                    flush=True,
                )
                return False
            if _still_has_mark_sold_control(page) or _dialog_open(page):
                print(
                    f"WARNING: {label}: HARD_DELETE fail — delete/sold dialog "
                    f"or Mark-as-sold still present",
                    flush=True,
                )
                return False
            # Soft sold UI without unavailable banner → still in FB inventory.
            if _is_sold_or_deactivated(page) and not _is_content_unavailable(page):
                print(
                    f"WARNING: {label}: HARD_DELETE fail — detail shows "
                    f"sold/deactivated but not removed (duplicate risk)",
                    flush=True,
                )
                return False
            if not (
                _is_content_unavailable(page)
                or _listing_already_gone(
                    page, listing_url=listing_url, item_id=resolved_id
                )
            ):
                # Redirected off item without live controls counts as gone.
                try:
                    url = (page.url or "").lower()
                except Exception:
                    url = ""
                on_item = bool(re.search(r"/marketplace/item/\d+", url))
                if on_item:
                    print(
                        f"WARNING: {label}: HARD_DELETE fail — still on item "
                        f"detail and not clearly unavailable ({page.url})",
                        flush=True,
                    )
                    return False

    if resolved_id:
        if _item_on_any_selling_shelf(page, resolved_id):
            print(
                f"WARNING: {label}: HARD_DELETE fail — item_id={resolved_id} "
                f"still on a selling/dashboard shelf (incl. Needs attention)",
                flush=True,
            )
            return False
        # Second thorough pass on active shelves (lazy-load miss guard).
        if _item_on_active_selling_shelf(page, resolved_id, max_scrolls=14):
            print(
                f"WARNING: {label}: HARD_DELETE fail — item_id={resolved_id} "
                f"found on active selling after deep scroll",
                flush=True,
            )
            return False

    if vehicle is not None:
        leftover = _collect_matching_shelf_links(
            page, vehicle, item_id=resolved_id
        )
        if leftover:
            print(
                f"WARNING: {label}: HARD_DELETE fail — {len(leftover)} "
                f"title/model match(es) still on selling shelves",
                flush=True,
            )
            return False

    print(
        f"  {label}: HARD_DELETE verified — detail gone, shelves clear; "
        f"CREATE allowed",
        flush=True,
    )
    return True


def ensure_no_matching_shelf_listings(
    page: Page,
    vehicle: Vehicle,
    *,
    item_id: str | None = None,
    autosell_id: str = "",
    max_passes: int = 1,
) -> bool:
    """Delete every selling-shelf card that matches this vehicle.

    Searches active / pending / attention / draft / sold tabs. Returns True
    only when no matching card remains. Used as a hard gate before create.
    """
    label = autosell_id or vehicle.autosell_id
    for attempt in range(max_passes):
        remaining = _collect_matching_shelf_links(page, vehicle, item_id=item_id)
        if not remaining:
            print(f"  {label}: no matching cards on selling shelves — create allowed")
            return True
        print(
            f"  {label}: found {len(remaining)} matching shelf card(s) "
            f"(pass {attempt + 1}/{max_passes}) — deleting before create"
        )
        deleted = 0
        for href, link in remaining:
            print(f"  {label}: deleting shelf match {href}")
            if _delete_shelf_link(page, link):
                deleted += 1
                _settle(page, 700)
        if deleted == 0:
            print(
                f"WARNING: {label}: could not click Delete on matching shelf "
                f"card(s) — SKIP_CREATE"
            )
            return False
    leftover = _collect_matching_shelf_links(page, vehicle, item_id=item_id)
    if leftover:
        print(
            f"WARNING: {label}: {len(leftover)} matching card(s) still on shelf "
            f"after delete — SKIP_CREATE to avoid 'publicación duplicada'"
        )
        return False
    print(f"  {label}: matching shelf cards purged — create allowed")
    return True


def _collect_matching_shelf_links(
    page: Page, vehicle: Vehicle, *, item_id: str | None
) -> list[tuple[str, Locator]]:
    found: list[tuple[str, Locator]] = []
    seen: set[str] = set()
    for shelf in _SELLING_SHELVES:
        try:
            page.goto(shelf, wait_until="domcontentloaded", timeout=90_000)
            _settle(page)
        except Exception:
            continue
        for _ in range(8):
            links = page.locator('a[href*="/marketplace/item/"]')
            try:
                count = links.count()
            except Exception:
                count = 0
            if not isinstance(count, int):
                count = 0
            for i in range(min(count, 80)):
                loc = links.nth(i)
                try:
                    href = loc.get_attribute("href") or ""
                except Exception:
                    continue
                if not href or href in seen:
                    continue
                card_id = extract_item_id(href)
                try:
                    text = loc.inner_text(timeout=1_000) or ""
                except Exception:
                    text = ""
                try:
                    parent_text = loc.locator("xpath=ancestor::div[4]").inner_text(
                        timeout=1_000
                    )
                    if parent_text:
                        text = f"{text} {parent_text}"
                except Exception:
                    pass
                haystack = f"{href} {text}"
                matched = card_text_matches_vehicle(
                    haystack, vehicle, item_id=item_id
                )
                if not matched and item_id and card_id == item_id:
                    matched = True
                if not matched:
                    continue
                seen.add(href)
                found.append((href, loc))
            try:
                page.mouse.wheel(0, 2200)
                page.wait_for_timeout(700)
            except Exception:
                break
    return found


def _reveal_shelf_card_actions(
    card: Locator, anchor: Locator | None = None
) -> None:
    """Hover the listing card so FB reveals hidden ⋮ / Delete on Needs attention cards."""
    for target in (card, anchor):
        if target is None:
            continue
        try:
            target.hover(timeout=3_000)
            return
        except Exception:
            try:
                target.hover(timeout=3_000, force=True)
                return
            except Exception:
                continue


def _delete_shelf_link(page: Page, link: Locator) -> bool:
    """Delete a shelf card via ⋮ menu, or fall back to opening the item detail."""
    href = ""
    try:
        href = link.get_attribute("href") or ""
    except Exception:
        href = ""
    card = _shelf_card_root(link)
    _reveal_shelf_card_actions(card, link)
    try:
        link.scroll_into_view_if_needed(timeout=4_000)
    except Exception:
        pass
    if _click_more_on_shelf_card(page, card, link):
        if _click_menu_action(page, action="delete"):
            _confirm_if_needed(page, prefer_delete=True)
            page.wait_for_timeout(1_200)
            return True
    # Sold / Needs-attention cards often bury Delete — open detail and delete there.
    if href and "/marketplace/item/" in href:
        return _delete_matching_via_detail(page, href)
    return False


def _delete_matching_via_detail(page: Page, href: str) -> bool:
    """Open listing detail and hard-delete (covers sold-history cards)."""
    url = href if href.startswith("http") else f"https://www.facebook.com{href}"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        _settle(page, 1_000)
    except Exception:
        return False
    try:
        _perform_removal_on_current_page(page, action="delete")
        _confirm_if_needed(page, prefer_delete=True)
        page.wait_for_timeout(1_200)
        return True
    except Exception as exc:
        print(f"  detail-delete failed for {url}: {exc}", flush=True)
        return False


def _is_content_unavailable(page: Page) -> bool:
    """True when FB shows the deleted/unavailable content banner (EN/ES)."""
    phrases = (
        "this content isn't available right now",
        "this content isn't available",
        "this content is no longer available",
        "sorry, this content isn't available",
        "content isn't available",
        "este contenido no está disponible",
        "este contenido no esta disponible",
        "lo sentimos, este contenido no está disponible",
        "contenido no está disponible",
        "contenido no esta disponible",
        "page isn't available",
        "la página no está disponible",
    )
    try:
        for phrase in phrases:
            loc = page.get_by_text(re.compile(re.escape(phrase), re.I))
            try:
                count = loc.count()
            except Exception:
                count = 0
            if not isinstance(count, int) or count <= 0:
                continue
            try:
                if loc.first.is_visible():
                    return True
            except Exception:
                continue
    except Exception:
        pass
    try:
        raw = page.locator("body").inner_text(timeout=4_000)
    except Exception:
        raw = ""
    if not isinstance(raw, str):
        return False
    body = raw.lower()
    if body and any(p in body for p in phrases):
        # Avoid matching generic marketplace chrome; require "content/contenido" cue.
        if "content" in body or "contenido" in body or "página" in body or "page isn't" in body:
            return True
    return False


def _perform_removal_on_current_page(page: Page, *, action: str) -> None:
    if action == "delete":
        _delete_listing(page)
    else:
        _mark_sold(page)


def _is_owner_listing_view(page: Page) -> bool:
    """Seller chrome: Edit / Mark as sold / Mark as pending (EN + ES)."""
    for pattern in (_MARK_SOLD, _MARK_PENDING, _EDIT_LISTING, _MANAGE_LISTING):
        try:
            for role in ("button", "link", "menuitem"):
                loc = page.get_by_role(role, name=pattern)
                try:
                    count = loc.count()
                except Exception:
                    count = 0
                if not isinstance(count, int) or count <= 0:
                    continue
                try:
                    if loc.first.is_visible():
                        return True
                except Exception:
                    continue
        except Exception:
            continue
    for selector in _OWNER_ACTION_ARIA:
        try:
            loc = page.locator(selector)
            try:
                count = loc.count()
            except Exception:
                count = 0
            if not isinstance(count, int) or count <= 0:
                continue
            try:
                if loc.first.is_visible():
                    return True
            except Exception:
                continue
        except Exception:
            continue
    return False


def _is_visitor_listing_view(page: Page) -> bool:
    """Buyer chrome: Enviar mensaje / message-seller composer, no owner actions."""
    if _is_owner_listing_view(page):
        return False
    try:
        msg = page.get_by_role("button", name=_MESSAGE_SELLER)
        if msg.count() and msg.first.is_visible():
            return True
    except Exception:
        pass
    try:
        body = page.locator("body").inner_text(timeout=3_000).lower()
    except Exception:
        body = ""
    if "envía un mensaje al vendedor" in body or "send the seller a message" in body:
        return True
    return False


def _click_role_name(page: Page, pattern: re.Pattern[str], *, roles: tuple[str, ...] = ("button", "menuitem", "link")) -> bool:
    for role in roles:
        try:
            loc = page.get_by_role(role, name=pattern)
            for i in range(min(loc.count() or 0, 6)):
                item = loc.nth(i)
                try:
                    if not item.is_visible():
                        continue
                    item.scroll_into_view_if_needed(timeout=2_000)
                    item.click(timeout=8_000)
                    page.wait_for_timeout(1_500)
                    return True
                except Exception:
                    continue
        except Exception:
            continue
    # Text-filtered buttons (roles sometimes missing on FB)
    try:
        alt = page.locator('[role="button"], button, [role="menuitem"]').filter(has_text=pattern)
        for i in range(min(alt.count() or 0, 6)):
            item = alt.nth(i)
            try:
                if item.is_visible():
                    item.click(timeout=8_000)
                    page.wait_for_timeout(1_500)
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _shelf_title_ui_without_item_links(page: Page) -> bool:
    """True when selling cards use title 'Más opciones' menus, not item hrefs."""
    try:
        item_links = page.locator('a[href*="/marketplace/item/"]').count()
    except Exception:
        item_links = 0
    if isinstance(item_links, int) and item_links > 0:
        return False
    try:
        titled = page.get_by_role(
            "button",
            name=re.compile(r"Más opciones para |More options for ", re.I),
        ).count()
    except Exception:
        titled = 0
    return bool(isinstance(titled, int) and titled > 0)


def _sort_selling_oldest_first(page: Page) -> None:
    """Prefer oldest cards first so age-based purge finds targets sooner."""
    try:
        oldest = page.get_by_text(
            re.compile(
                r"Fecha de publicación:\s*más antiguas|más antiguas|Oldest first",
                re.I,
            )
        )
        if oldest.count():
            target = oldest.first
            try:
                if target.is_visible():
                    target.click(timeout=3_000)
                    page.wait_for_timeout(1_500)
                    return
            except Exception:
                pass
            try:
                target.click(timeout=3_000, force=True)
                page.wait_for_timeout(1_500)
                return
            except Exception:
                pass
    except Exception:
        pass
    try:
        sort_btn = page.get_by_role(
            "button",
            name=re.compile(
                r"Fecha de publicación|Date listed|más recientes|Newest|Sort",
                re.I,
            ),
        )
        if sort_btn.count():
            sort_btn.first.click(timeout=3_000)
            page.wait_for_timeout(800)
        oldest_item = page.get_by_role(
            "menuitem",
            name=re.compile(r"más antiguas|Oldest|antigu", re.I),
        )
        if oldest_item.count():
            oldest_item.first.click(timeout=3_000)
            page.wait_for_timeout(1_500)
            return
        oldest_txt = page.get_by_text(
            re.compile(r"más antiguas|Oldest first", re.I)
        )
        if oldest_txt.count():
            loc = oldest_txt.first
            if loc.is_visible():
                loc.click(timeout=3_000)
                page.wait_for_timeout(1_500)
    except Exception:
        # Non-fatal — title scroll still works without sort.
        pass


_TITLE_NOISE_RE = re.compile(
    r"(?i)(?:\s*[·|]\s*)?\b(?:listed\s+on(?:\s+marketplace)?|publicado(?:\s+el|\s+en)?"
    r"|clicks?\s+on\s+listing|clics?\s+en(?:\s+la)?\s+publicaci[oó]n"
    r"|marketplace|visualizaciones)\b.*$"
)
_TITLE_PRICE_RE = re.compile(r"(?i)\$[\d,]+(?:\.\d+)?|\b\d{1,3}(?:,\d{3})+\s*(?:mxn|usd)?\b")
_TITLE_STOP = frozenset(
    {
        "the",
        "and",
        "for",
        "con",
        "del",
        "los",
        "las",
        "una",
        "uno",
        "de",
        "en",
        "el",
        "la",
        "km",
        "mi",
    }
)


def _strip_title_noise(value: str) -> str:
    """Drop Listed-on / clicks / price tails so needles match the visible heading."""
    text = re.sub(r"\s+", " ", (value or "").strip())
    text = _TITLE_NOISE_RE.sub("", text)
    text = _TITLE_PRICE_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip(" ·|-–,")


def _extract_model_year(text: str) -> str | None:
    m = re.search(r"\b((?:19|20)\d{2})\b", text or "")
    return m.group(1) if m else None


def _title_label_matches(label: str, needle: str) -> bool:
    """True when ``needle`` is a substring of ``label``, or core tokens overlap.

    When ``needle`` includes a model year (``2019``), the label **must** contain
    that same year — prevents ``2019 Porsche Cayenne`` matching ``2023 Porsche Cayenne``.
    """
    lab = re.sub(r"\s+", " ", (label or "").lower()).strip()
    ned = re.sub(r"\s+", " ", _strip_title_noise(needle).lower()).strip()
    if len(ned) < 4:
        return False
    year = _extract_model_year(ned)
    if year and year not in lab:
        return False
    if ned in lab:
        return True
    if ned.replace(" ", "") in lab.replace(" ", ""):
        return True
    # Partial: year+brand+model tokens (e.g. needle "2018 Kia Forte EX Aut"
    # vs label "…2018 Kia Forte EX…").
    tokens = [
        t
        for t in re.findall(r"[a-z0-9áéíóúñ]{2,}", ned)
        if t not in _TITLE_STOP
    ]
    if len(tokens) >= 2:
        hit = sum(1 for t in tokens if t in lab)
        # Require most distinctive tokens (year + brand/model).
        need = min(len(tokens), 3)
        if hit >= need:
            return True
        if hit >= 2 and year and year in lab:
            return True
    return False


def _expand_partial_title_needles(
    title_needles: list[str],
    *,
    require_year: bool = False,
) -> list[str]:
    """Expand full titles into shorter cores for contains/partial matching.

    ``2019 Porsche Cayenne s + · Listed on Marketplace`` →
    ``2019 Porsche Cayenne s +``, ``2019 Porsche Cayenne s``, ``2019 Porsche Cayenne``.

    When ``require_year`` (sync.db fallbacks) or the source title has a year, never
    emit yearless ``Porsche Cayenne`` cores that would hit other model years.
    """
    out: list[str] = []

    def add(value: str, *, year_lock: str | None) -> None:
        cleaned = _strip_title_noise(value)
        if len(cleaned) < 4:
            return
        if year_lock and year_lock not in cleaned:
            return
        if cleaned not in out:
            out.append(cleaned)

    for raw in title_needles:
        cleaned = _strip_title_noise(raw)
        if not cleaned:
            continue
        year = _extract_model_year(cleaned)
        if require_year and not year:
            continue
        # Always keep year in cores when the source title had one.
        lock = year
        add(cleaned, year_lock=lock)
        words = cleaned.split()
        # Year + next 2–4 words: "2019 Porsche Cayenne s"
        if words and re.fullmatch(r"(?:19|20)\d{2}", words[0]):
            for n in (5, 4, 3, 2):
                if len(words) >= n:
                    add(" ".join(words[:n]), year_lock=lock)
            # Yearless brand+model ONLY when no year was present in source.
            if not year and not require_year and len(words) >= 2:
                add(" ".join(words[1:4]), year_lock=None)
        elif len(words) >= 2 and not require_year and not year:
            add(" ".join(words[:3]), year_lock=None)
            add(" ".join(words[:2]), year_lock=None)
        # Regex-friendly year+brand+model chunk from noisy blob.
        m = re.search(
            r"\b((?:19|20)\d{2}\s+[A-Za-zÁÉÍÓÚÑáéíóúñ]"
            r"[A-Za-zÁÉÍÓÚÑáéíóúñ0-9\-]*(?:\s+[A-Za-zÁÉÍÓÚÑáéíóúñ0-9\-]{1,20}){0,3})",
            cleaned,
        )
        if m:
            add(m.group(1), year_lock=lock)
    # Prefer longer cores first, then shorter partials (min 4 chars).
    return sorted({n for n in out if len(n) >= 4}, key=len, reverse=True)


def _normalize_title_needles(
    title_needles: list[str],
    *,
    require_year: bool = False,
) -> list[str]:
    return _expand_partial_title_needles(
        title_needles, require_year=require_year
    )


def _needle_text_regex(needle: str) -> re.Pattern[str]:
    """Case-insensitive regex: needle words with flexible whitespace."""
    parts = [re.escape(p) for p in needle.split() if p]
    if not parts:
        return re.compile(r"$a")  # never matches
    return re.compile(r"\s+".join(parts), re.I)


def _more_button_in_card(card: Locator) -> Locator | None:
    """Find ⋮ / More options / Más opciones inside a specific card container."""
    # Prefer titled more-buttons scoped to this card.
    try:
        titled = card.get_by_role(
            "button",
            name=re.compile(
                r"Más opciones(?:\s+para)?|More options(?:\s+for)?|"
                r"^Más$|^More$|Opciones|Options",
                re.I,
            ),
        )
        if titled.count() > 0:
            for i in range(min(titled.count(), 6)):
                btn = titled.nth(i)
                try:
                    if btn.is_visible():
                        return btn
                except Exception:
                    return btn
    except Exception:
        pass
    for selector in _MORE_ARIA_SELECTORS:
        try:
            btn = card.locator(selector)
            if btn.count() == 0:
                continue
            for i in range(min(btn.count(), 4)):
                target = btn.nth(i)
                try:
                    if target.is_visible():
                        return target
                except Exception:
                    return target
        except Exception:
            continue
    try:
        popup = card.locator('[aria-haspopup="menu"], [data-visualcompletion] [role="button"]').first
        if popup.count() > 0:
            return popup
    except Exception:
        pass
    try:
        named = card.get_by_role("button", name=_MORE_MENU)
        if named.count() > 0:
            return named.first
    except Exception:
        pass
    return None


def _card_root_from_title_node(node: Locator) -> Locator | None:
    """Climb from a title text node to the listing card that owns a ⋮ control."""
    for xpath in (
        "xpath=ancestor::div[.//*[@aria-label='Más opciones' or "
        "@aria-label='More options' or contains(@aria-label,'Más opciones') or "
        "contains(@aria-label,'More options') or contains(@aria-label,'Más opciones para') or "
        "contains(@aria-label,'More options for') or "
        "contains(@aria-label,'More') or contains(@aria-label,'Más')]][1]",
        "xpath=ancestor::div[.//*[@aria-haspopup='menu']][1]",
        "xpath=ancestor::div[.//div[@role='button']][2]",
        "xpath=ancestor::div[8]",
        "xpath=ancestor::div[6]",
        "xpath=ancestor::div[4]",
    ):
        try:
            card = node.locator(xpath).first
            if card.count() == 0:
                continue
            if _more_button_in_card(card) is not None:
                return card
            # Accept sized card even if menu selector is delayed.
            try:
                txt = (card.inner_text(timeout=600) or "").strip()
            except Exception:
                txt = ""
            if 20 <= len(txt) <= 2500:
                return card
        except Exception:
            continue
    return None


def _find_selling_title_more_button(
    page: Page,
    needles: list[str],
    *,
    require_year: bool = False,
) -> Locator | None:
    """Return the first visible ``Más opciones para`` / ``More options for`` match."""
    needles = _normalize_title_needles(needles, require_year=require_year)
    if not needles:
        return None
    buttons = page.get_by_role(
        "button",
        name=re.compile(
            r"Más opciones(?:\s+para)?|More options(?:\s+for)?",
            re.I,
        ),
    )
    try:
        count = buttons.count()
    except Exception:
        count = 0
    if not isinstance(count, int):
        count = 0
    for i in range(min(count, 100)):
        btn = buttons.nth(i)
        try:
            label = (
                btn.get_attribute("aria-label")
                or btn.inner_text(timeout=500)
                or ""
            )
        except Exception:
            continue
        for needle in needles:
            if _title_label_matches(label, needle):
                return btn
    return None


def _iter_title_hit_locators(page: Page, needle: str):
    """Yield Playwright locators that may contain a partial title match."""
    pattern = _needle_text_regex(needle)
    # 1) Regex text match (flexible whitespace).
    try:
        yield page.get_by_text(pattern)
    except Exception:
        pass
    # 2) Substring contains (exact=False).
    try:
        yield page.get_by_text(needle, exact=False)
    except Exception:
        pass
    # 3) XPath contains() — last resort (skip needles with quotes).
    if "'" not in needle and '"' not in needle:
        try:
            low = needle.lower()
            yield page.locator(
                "xpath=//*[contains(translate(normalize-space(.),"
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZÁÉÍÓÚÑ',"
                f"'abcdefghijklmnopqrstuvwxyzáéíóúñ'), '{low}')]"
            )
        except Exception:
            pass


def _find_selling_card_anchor_by_title(
    page: Page,
    needles: list[str],
    *,
    require_year: bool = False,
) -> Locator | None:
    """Locate a selling-hub card via partial/core vehicle title (no item_id href).

    Matches substrings such as ``2018 Kia Forte EX`` inside longer headings, climbs
    to the card wrapper, then returns that card's ⋮ / Más opciones control.
    When ``require_year``, needles must include a model year and labels must match it.
    """
    needles = _normalize_title_needles(needles, require_year=require_year)
    if not needles:
        return None
    for needle in needles:
        for hits in _iter_title_hit_locators(page, needle):
            try:
                count = hits.count()
            except Exception:
                continue
            if not isinstance(count, int) or count == 0:
                continue
            for i in range(min(count, 50)):
                node = hits.nth(i)
                try:
                    if not node.is_visible():
                        continue
                    text = (node.inner_text(timeout=800) or "").strip()
                except Exception:
                    continue
                if not _title_label_matches(text, needle) and needle.lower() not in text.lower():
                    # XPath may return huge ancestors — require token overlap.
                    if not _title_label_matches(text[:400], needle):
                        continue
                # Prefer compact title nodes, not the whole page blob.
                if len(text) > 400 and not _title_label_matches(text[:300], needle):
                    continue
                card = _card_root_from_title_node(node)
                if card is None:
                    continue
                more = _more_button_in_card(card)
                if more is not None:
                    return more
                return card
    return None


def selling_title_present(
    page: Page,
    title_needles: list[str],
    *,
    max_scrolls: int = 24,
    navigate: bool = True,
    require_year: bool = False,
) -> bool:
    """True when a titled more-menu for this vehicle is on the selling shelf."""
    needles = _normalize_title_needles(title_needles, require_year=require_year)
    if not needles:
        return False
    if navigate:
        try:
            page.goto(SELLING_URL, wait_until="domcontentloaded", timeout=90_000)
            _settle(page)
        except Exception:
            return False
        _sort_selling_oldest_first(page)
    for _ in range(max_scrolls):
        if (
            _find_selling_title_more_button(
                page, needles, require_year=require_year
            )
            is not None
        ):
            return True
        if (
            _find_selling_card_anchor_by_title(
                page, needles, require_year=require_year
            )
            is not None
        ):
            return True
        try:
            page.mouse.wheel(0, 2600)
            page.wait_for_timeout(700)
        except Exception:
            break
    return False


def _detail_looks_manually_gone(page: Page) -> bool:
    """True when detail shows unavailable/sold or non-owner chrome (no Delete/Mark sold).

    Still-live owner listings (``Mark as sold`` visible) return False — Delete may
    be missing on owner chrome while the listing remains Active.
    """
    if _is_content_unavailable(page):
        return True
    if _still_has_mark_sold_control(page):
        return False
    if _is_sold_or_deactivated(page):
        return True
    if _is_visitor_listing_view(page) and not _is_owner_listing_view(page):
        return True
    # Delete missing and no owner sell controls → treat as already removed.
    if not _is_owner_listing_view(page) and not _has_live_controls(page):
        return True
    return False


def _title_still_on_selling_shelf(
    page: Page,
    needles: list[str],
    *,
    max_scrolls: int = 12,
    require_year: bool = False,
) -> bool:
    """True when titled more-menu or visible title text is still on the shelf."""
    for _ in range(max_scrolls):
        if (
            _find_selling_title_more_button(
                page, needles, require_year=require_year
            )
            is not None
        ):
            return True
        if (
            _find_selling_card_anchor_by_title(
                page, needles, require_year=require_year
            )
            is not None
        ):
            return True
        try:
            page.mouse.wheel(0, 2600)
            page.wait_for_timeout(600)
        except Exception:
            break
    return False


def _reload_selling_shelf_fresh(page: Page) -> None:
    """Hard-navigate + reload selling shelf to drop stale React card cache.

    After Delete confirm the current DOM often still shows the deleted card
    until a full reload; soft waits alone cause false ``still sees title``.
    """
    try:
        page.goto(SELLING_URL, wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(600)
    except Exception:
        pass
    try:
        page.reload(wait_until="domcontentloaded", timeout=90_000)
    except Exception:
        try:
            page.goto(SELLING_URL, wait_until="domcontentloaded", timeout=90_000)
        except Exception:
            pass
    try:
        page.wait_for_timeout(2_000)
    except Exception:
        pass
    _sort_selling_oldest_first(page)
    for _ in range(3):
        try:
            page.mouse.wheel(0, 1_800)
            page.wait_for_timeout(400)
        except Exception:
            break
    try:
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(400)
    except Exception:
        pass


def _item_listing_unreachable(
    page: Page,
    *,
    item_id: str = "",
    listing_url: str = "",
) -> bool:
    """True when ``/marketplace/item/<id>/`` is 404 / unavailable after delete."""
    url = (listing_url or "").strip()
    if url and not url.startswith("http"):
        url = f"https://www.facebook.com{url}"
    iid = (item_id or "").strip()
    if not url and iid.isdigit():
        url = f"https://www.facebook.com/marketplace/item/{iid}/"
    if not url:
        return False
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(1_200)
    except Exception as exc:
        print(
            f"  shelf title: item URL nav failed (treat as gone) url={url!r}: {exc}",
            flush=True,
        )
        return True
    gone = (
        _is_content_unavailable(page)
        or _listing_already_gone(page, listing_url=url, item_id=iid)
        or _detail_looks_manually_gone(page)
    )
    if gone:
        print(
            f"  shelf title: item URL unreachable/deleted url={url!r}",
            flush=True,
        )
    return gone


def _verify_title_delete_after_reload(
    page: Page,
    needles: list[str],
    *,
    max_scrolls: int = 12,
    require_year: bool = False,
    item_id: str = "",
    listing_url: str = "",
) -> bool:
    """Confirm title-match delete via fresh shelf reload (+ optional item URL).

    Returns True when the year-locked title is gone after reload, or when the
    direct item URL is no longer reachable. Stale in-place DOM is ignored.
    """
    scrolls = max(4, min(int(max_scrolls), 12))
    for attempt in (1, 2):
        print(
            f"  shelf title: post-delete verify reload pass={attempt}/2 "
            f"(needles={needles[:2]!r})",
            flush=True,
        )
        _reload_selling_shelf_fresh(page)
        if not _title_still_on_selling_shelf(
            page,
            needles,
            max_scrolls=scrolls if attempt == 1 else min(scrolls, 8),
            require_year=require_year,
        ):
            print(
                f"  shelf title delete verified — card gone after reload "
                f"pass={attempt} (needles={needles[:2]!r})",
                flush=True,
            )
            return True
        if attempt == 1:
            try:
                page.wait_for_timeout(2_500)
            except Exception:
                pass

    if item_id or listing_url:
        if _item_listing_unreachable(
            page, item_id=item_id, listing_url=listing_url
        ):
            # Confirm shelf once more after detail check.
            _reload_selling_shelf_fresh(page)
            if not _title_still_on_selling_shelf(
                page,
                needles,
                max_scrolls=min(scrolls, 8),
                require_year=require_year,
            ):
                print(
                    f"  shelf title delete verified — item URL gone + shelf clear "
                    f"(needles={needles[:2]!r})",
                    flush=True,
                )
                return True
            # Item URL dead is enough when Delete was confirmed — shelf may still
            # show a ghost of an identical duplicate title.
            print(
                f"  shelf title delete verified — item URL unreachable "
                f"(needles={needles[:2]!r} item_id={item_id!r})",
                flush=True,
            )
            return True
    return False


def remove_from_selling_by_title(
    page: Page,
    title_needles: list[str],
    *,
    action: str = "delete",
    max_scrolls: int = 24,
    require_year: bool = False,
    item_id: str = "",
    listing_url: str = "",
) -> bool:
    """Hard-delete via selling shelf matched by vehicle title.

    Order:
      1. ``Más opciones para {title}`` / ``More options for {title}`` aria menu
      2. Visible title text on the card (e.g. ``2018 Audi Q5``) → ⋮ on that card
      3. Click Delete listing / Eliminar publicación → confirm dialog
      4. Settle mutation, **hard-reload** selling shelf, verify title gone
         (optional: item URL unreachable → confirmed)

    ``require_year`` (sync.db fallbacks): only match cards that share the needle's
    model year so ``2019 Porsche Cayenne`` cannot hit ``2023 Porsche Cayenne``.
    """
    needles = _normalize_title_needles(
        title_needles, require_year=require_year
    )
    if not needles:
        return False

    try:
        page.goto(SELLING_URL, wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(2_000)
    except Exception:
        return False

    _sort_selling_oldest_first(page)

    matched = None
    match_via = ""
    for _ in range(max_scrolls):
        matched = _find_selling_title_more_button(
            page, needles, require_year=require_year
        )
        if matched is not None:
            match_via = "aria-title-menu"
            break
        matched = _find_selling_card_anchor_by_title(
            page, needles, require_year=require_year
        )
        if matched is not None:
            match_via = "partial-title-menu"
            break
        try:
            page.mouse.wheel(0, 2600)
            page.wait_for_timeout(700)
        except Exception:
            break

    if matched is None:
        print(
            f"  shelf title match not found for needles={needles[:5]!r}",
            flush=True,
        )
        return False

    print(
        f"  shelf title match via={match_via} needles={needles[:4]!r}",
        flush=True,
    )
    try:
        matched.scroll_into_view_if_needed(timeout=5_000)
    except Exception:
        pass

    # Open ⋮ — matched is preferably the more-button; else card root → find ⋮.
    menu_opened = False
    try:
        matched.click(timeout=8_000, force=True)
        page.wait_for_timeout(1_200)
        menu_opened = _menu_open(page)
    except Exception as exc:
        print(f"  shelf title more-click failed: {exc}", flush=True)

    if not menu_opened:
        # Card container: locate ⋮ inside it, then near-locator fallback.
        more = _more_button_in_card(matched)
        if more is not None:
            try:
                more.click(timeout=8_000, force=True)
                page.wait_for_timeout(1_200)
                menu_opened = _menu_open(page)
            except Exception as exc:
                print(f"  shelf card ⋮ click failed: {exc}", flush=True)
        if not menu_opened and _click_more_near_locator(page, matched):
            menu_opened = True
        if not menu_opened:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            print(
                f"  shelf title ⋮ menu did not open for needles={needles[:4]!r}",
                flush=True,
            )
            return False

    if not _click_menu_action(page, action=action):
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        print(
            f"  shelf title Delete/Eliminar not clicked "
            f"(needles={needles[:2]!r})",
            flush=True,
        )
        return False
    # Attention / duplicate cards open a secondary modal — wait + click Delete.
    confirmed = _confirm_if_needed(page, prefer_delete=(action == "delete"))
    if action == "delete":
        _dismiss_delete_survey_if_needed(page)
        # Retry confirm once if the dialog is still up / first click raced.
        if not confirmed:
            page.wait_for_timeout(800)
            _confirm_if_needed(page, prefer_delete=True)
            _dismiss_delete_survey_if_needed(page)
        # Wait for delete mutation; do NOT trust the live React shelf DOM.
        _wait_deleted_card_settle(page, matched, settle_ms=2_800)
        # Soft wait only — final authority is hard reload below.
        _wait_title_needles_hidden(
            page, needles, timeout_ms=4_000, require_year=require_year
        )
        if _verify_title_delete_after_reload(
            page,
            needles,
            max_scrolls=min(max_scrolls, 12),
            require_year=require_year,
            item_id=item_id,
            listing_url=listing_url,
        ):
            return True
        # Last-chance: lingering confirm modal, then hard reload again.
        _confirm_if_needed(page, prefer_delete=True)
        _dismiss_delete_survey_if_needed(page)
        page.wait_for_timeout(1_500)
        if _verify_title_delete_after_reload(
            page,
            needles,
            max_scrolls=8,
            require_year=require_year,
            item_id=item_id,
            listing_url=listing_url,
        ):
            return True
        print(
            f"  shelf title action={action} clicked; post-check still sees title "
            f"after reload (treating as unconfirmed)",
            flush=True,
        )
        return False

    page.wait_for_timeout(1_800)
    _reload_selling_shelf_fresh(page)
    if not _title_still_on_selling_shelf(
        page,
        needles,
        max_scrolls=min(max_scrolls, 12),
        require_year=require_year,
    ):
        print(
            f"  shelf title action={action} verified — card gone "
            f"(needles={needles[:2]!r})",
            flush=True,
        )
        return True
    print(
        f"  shelf title action={action} clicked; post-check still sees title "
        f"(treating as unconfirmed)",
        flush=True,
    )
    return False


def _remove_from_selling_shelf(
    page: Page,
    item_id: str,
    *,
    action: str,
    confirm_gone: bool = False,
    quick: bool = False,
) -> bool:
    """Locate the item card on selling dashboard and act via its ⋮ menu.

    Delete path: card "…" → "Delete listing" / "Eliminar publicación".
    When ``confirm_gone`` (repost), returns True **only** after a Delete click
    and a thorough shelf-absence check. A lazy-load miss is **never** treated
    as "already gone" (that caused Facebook duplicate-listing publishes).
    """
    shelves = _ACTIVE_SELLING_SHELVES if (quick or confirm_gone) else _SELLING_SHELVES
    # Deep scroll when we must confirm — FB virtualizes the selling list.
    max_scrolls = 4 if quick and not confirm_gone else 12
    saw_card = False
    deleted = False

    for shelf in shelves:
        try:
            page.goto(shelf, wait_until="domcontentloaded", timeout=90_000)
            _settle(page)
        except Exception:
            continue

        link = _find_item_link_scrolled(page, item_id, max_scrolls=max_scrolls)
        if link is None:
            # Keep searching other shelves — do NOT treat miss as deleted.
            continue

        saw_card = True
        card = _shelf_card_root(link)
        _reveal_shelf_card_actions(card, link)
        try:
            link.scroll_into_view_if_needed(timeout=5_000)
        except Exception:
            pass
        page.wait_for_timeout(400)

        already_sold = _shelf_card_is_sold(card)

        if already_sold and action == "mark_sold" and not confirm_gone:
            print(
                f"  shelf item {item_id}: already sold "
                f"(Mark as available) — treating as removed"
            )
            return True

        # Required path: open this card's "…" then Delete (hard-delete only).
        if _click_more_on_shelf_card(page, card, link):
            if action == "delete":
                if _click_menu_action(page, action="delete"):
                    _confirm_if_needed(page, prefer_delete=True)
                    page.wait_for_timeout(1_500)
                    deleted = True
                    if confirm_gone:
                        if _wait_until_item_gone_from_shelf(
                            page, item_id, thorough=True
                        ):
                            return True
                        print(
                            f"  shelf item {item_id}: Delete clicked but card "
                            f"still on shelf — UNCONFIRMED"
                        )
                        return False
                    return True
                # No Mark as sold fallback — bump/rotation must hard-delete.
                if already_sold and not confirm_gone:
                    print(
                        f"  shelf item {item_id}: already sold badge and "
                        f"no Delete in menu — treating as handled"
                    )
                    return True
            else:
                # Legacy mark_sold callers: prefer Delete first, then sold.
                if _click_menu_action(page, action="delete"):
                    _confirm_if_needed(page, prefer_delete=True)
                    deleted = True
                    if confirm_gone:
                        return _wait_until_item_gone_from_shelf(
                            page, item_id, thorough=True
                        )
                    return True
                if _click_menu_action(page, action="mark_sold"):
                    return _finish_mark_sold_flow(page)
                if already_sold and not confirm_gone:
                    return True

        if already_sold and not confirm_gone:
            print(
                f"  shelf item {item_id}: already sold badge on card — "
                f"treating as handled"
            )
            return True

        # Last resort: open listing detail from the card (owner chrome).
        try:
            href = None
            try:
                href = link.get_attribute("href")
            except Exception:
                href = None
            if href and href.startswith("/"):
                page.goto(
                    f"https://www.facebook.com{href}",
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
            else:
                link.click(timeout=8_000)
            page.wait_for_timeout(2_000)
            if _is_sold_or_deactivated(page) or _is_content_unavailable(page):
                if confirm_gone:
                    if _wait_until_item_gone_from_shelf(page, item_id, thorough=True):
                        return True
                    continue
                return True
            try:
                _perform_removal_on_current_page(page, action="delete")
                deleted = True
                if confirm_gone:
                    return _wait_until_item_gone_from_shelf(
                        page, item_id, thorough=True
                    )
                return True
            except Exception:
                # No Mark as sold alternate — hard-delete only.
                if confirm_gone:
                    continue
                continue
        except Exception:
            continue

    if confirm_gone:
        # Critical: never return True just because the card was not found.
        # Lazy-loaded shelves often hide live listings on first paint.
        if deleted:
            return _wait_until_item_gone_from_shelf(page, item_id, thorough=True)
        if saw_card:
            print(
                f"  shelf item {item_id}: found but Delete failed — UNCONFIRMED"
            )
        else:
            print(
                f"  shelf item {item_id}: not found after thorough scroll — "
                f"UNCONFIRMED (will not treat as already gone)"
            )
        return False
    return False


def _wait_until_item_gone_from_shelf(
    page: Page,
    item_id: str,
    *,
    timeout_ms: int = 40_000,
    quick: bool = False,
    thorough: bool = False,
) -> bool:
    """Confirm item left the selling shelf after a delete.

    Prefer ``thorough=True`` on the repost path. ``quick`` alone is insufficient
    for must-purge decisions (lazy-load false negatives).
    """
    if thorough or not quick:
        # Default one thorough pass (FB_SHELF_CONFIRM_PASSES); second only if needed.
        # Always hard-reload before scanning — stale React DOM keeps deleted cards.
        passes = max(2, _shelf_confirm_passes())
        for attempt in range(passes):
            try:
                page.wait_for_timeout(2_500 if attempt == 0 else 1_500)
            except Exception:
                pass
            _reload_selling_shelf_fresh(page)
            if not _item_on_active_selling_shelf(page, item_id, max_scrolls=10):
                print(
                    f"  shelf confirm (thorough): item {item_id} gone "
                    f"(pass {attempt + 1}/{passes} after reload)"
                )
                return True
            print(
                f"  shelf confirm (thorough): item {item_id} still listed "
                f"(pass {attempt + 1}/{passes} after reload)"
            )
        # Item URL unreachable → treat as confirmed delete.
        if _item_listing_unreachable(page, item_id=item_id):
            print(
                f"  shelf confirm: item {item_id} URL unreachable — confirmed gone"
            )
            return True
        print(f"  shelf confirm: item {item_id} still on selling dashboard")
        return False

    if quick:
        if not _item_on_active_selling_shelf(page, item_id, max_scrolls=10):
            print(f"  shelf confirm (quick): item {item_id} gone")
            return True
        print(f"  shelf confirm (quick): item {item_id} still listed")
        return False

    deadline = time.monotonic() + (timeout_ms / 1000)
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        if not _item_on_any_selling_shelf(page, item_id):
            print(f"  shelf confirm: item {item_id} gone (attempt {attempt})")
            return True
        print(f"  shelf confirm: item {item_id} still listed — waiting")
        try:
            page.wait_for_timeout(2_000)
        except Exception:
            break
    print(f"  shelf confirm: item {item_id} still on selling dashboard")
    return False


def _shelf_card_root(anchor: Locator) -> Locator:
    """Best-effort card/row container around a marketplace item link."""
    for xpath in (
        "xpath=ancestor::div[@role='article'][1]",
        "xpath=ancestor::div[.//a[contains(@href,'/marketplace/item/')]]"
        "[.//*[@aria-label='More options' or @aria-label='Más opciones' or "
        "@aria-label='More' or @aria-label='Más' or "
        "contains(@aria-label,'Mark as available') or "
        "contains(@aria-label,'Marcar como disponible')]][1]",
        "xpath=ancestor::div[8]",
        "xpath=ancestor::div[6]",
        "xpath=ancestor::div[4]",
    ):
        try:
            card = anchor.locator(xpath)
            if card.count() > 0:
                return card.first
        except Exception:
            continue
    return anchor


def _shelf_card_is_sold(card: Locator) -> bool:
    """True when this shelf card shows sold / Mark as available (EN+ES)."""
    try:
        for role in ("button", "menuitem", "link"):
            loc = card.get_by_role(role, name=_MARK_AVAILABLE)
            count = loc.count() if hasattr(loc, "count") else 0
            if isinstance(count, int) and count > 0:
                try:
                    if loc.first.is_visible():
                        return True
                except Exception:
                    return True
    except Exception:
        pass
    try:
        text = (card.inner_text(timeout=2_000) or "").lower()
    except Exception:
        text = ""
    if not text:
        return False
    if "mark as available" in text or "marcar como disponible" in text:
        return True
    # Status badge "Vendido"/"Sold" without the active "Mark as sold" CTA.
    if "vendido" in text and "marcar como vendido" not in text:
        return True
    if re.search(r"\bsold\b", text) and "mark as sold" not in text:
        return True
    return False


def _click_more_on_shelf_card(page: Page, card: Locator, anchor: Locator) -> bool:
    """Click the card-local ⋮ / More options control (required before Delete).

    Hovers the listing card first so Needs attention / duplicate UIs reveal
    hidden action buttons before scroll + force-click.
    """
    _reveal_shelf_card_actions(card, anchor)
    selectors = list(_MORE_ARIA_SELECTORS) + [
        '[aria-label*="More" i]',
        '[aria-label*="Más" i]',
        'div[aria-haspopup="menu"]',
        '[role="button"][aria-haspopup="menu"]',
    ]
    for selector in selectors:
        try:
            btns = card.locator(selector)
            count = btns.count()
            if not isinstance(count, int) or count <= 0:
                continue
            for i in range(min(count, 6)):
                btn = btns.nth(i)
                try:
                    if not btn.is_visible():
                        continue
                    label = (btn.get_attribute("aria-label") or "").lower()
                    # Skip promote / boost / share lookalikes when possible.
                    if any(x in label for x in ("boost", "promote", "share", "compartir")):
                        continue
                    _reveal_shelf_card_actions(card, btn)
                    try:
                        btn.scroll_into_view_if_needed(timeout=2_000)
                    except Exception:
                        pass
                    btn.click(timeout=5_000, force=True)
                    page.wait_for_timeout(1_200)
                    if _menu_open(page):
                        return True
                except Exception:
                    continue
        except Exception:
            continue
    # Role/name fallback inside card
    try:
        named = card.get_by_role("button", name=_MORE_MENU)
        for i in range(min(named.count() or 0, 4)):
            try:
                b = named.nth(i)
                if b.is_visible():
                    _reveal_shelf_card_actions(card, b)
                    try:
                        b.scroll_into_view_if_needed(timeout=2_000)
                    except Exception:
                        pass
                    b.click(timeout=5_000, force=True)
                    page.wait_for_timeout(1_200)
                    if _menu_open(page):
                        return True
            except Exception:
                continue
    except Exception:
        pass
    return _click_more_near_locator(page, anchor)


def _find_item_link_scrolled(
    page: Page, item_id: str, *, max_scrolls: int = 12
) -> Locator | None:
    """Find item link; scroll selling inventory if needed (lazy lists)."""
    for _ in range(max(1, max_scrolls)):
        link = _find_item_link(page, item_id)
        if link is not None:
            return link
        try:
            page.mouse.wheel(0, 2800)
            page.wait_for_timeout(600)
        except Exception:
            try:
                page.evaluate("window.scrollBy(0, 2800)")
                page.wait_for_timeout(600)
            except Exception:
                break
    return _find_item_link(page, item_id)


def _find_item_link(page: Page, item_id: str) -> Locator | None:
    try:
        links = page.locator(f'a[href*="/marketplace/item/{item_id}"]')
        count = links.count()
        if count == 0:
            # Some cards use commerce redirect URLs containing the id as query
            links = page.locator(f'a[href*="{item_id}"]')
            count = links.count()
            if count == 0:
                return None
        for i in range(min(count, 16)):
            loc = links.nth(i)
            try:
                if loc.is_visible():
                    return loc
            except Exception:
                continue
        return links.first
    except Exception:
        return None


def _click_more_near_locator(page: Page, anchor: Locator) -> bool:
    """Open a ⋮ / Más opciones control in the same card as ``anchor``."""
    # Climb to a reasonable card ancestor and look for more-buttons inside
    for xpath in (
        "xpath=ancestor::div[.//*[@aria-label='Más opciones' or "
        "@aria-label='More options' or @aria-label='Más' or "
        "@aria-label='More']][1]",
        "xpath=ancestor::div[4]",
        "xpath=ancestor::div[6]",
        "xpath=ancestor::div[8]",
    ):
        try:
            card = anchor.locator(xpath)
            if card.count() == 0:
                continue
            root = card.first
            _reveal_shelf_card_actions(root, anchor)
            for selector in _MORE_ARIA_SELECTORS:
                btn = root.locator(selector)
                if btn.count() == 0:
                    continue
                try:
                    target = btn.first
                    if target.is_visible():
                        _reveal_shelf_card_actions(root, target)
                        try:
                            target.scroll_into_view_if_needed(timeout=2_000)
                        except Exception:
                            pass
                        target.click(timeout=5_000, force=True)
                        page.wait_for_timeout(1_200)
                        if _menu_open(page):
                            return True
                except Exception:
                    continue
            # Role/name based inside card
            named = root.get_by_role("button", name=_MORE_MENU)
            for i in range(min(named.count() or 0, 4)):
                try:
                    b = named.nth(i)
                    if b.is_visible():
                        _reveal_shelf_card_actions(root, b)
                        try:
                            b.scroll_into_view_if_needed(timeout=2_000)
                        except Exception:
                            pass
                        b.click(timeout=5_000, force=True)
                        page.wait_for_timeout(1_200)
                        if _menu_open(page):
                            return True
                except Exception:
                    continue
        except Exception:
            continue
    return _open_listing_menu(page)


def _menu_open(page: Page) -> bool:
    try:
        if page.get_by_role("menuitem").count() > 0:
            return True
        if page.get_by_role("menu").count() > 0:
            return True
    except Exception:
        pass
    return False


def _assert_removed_or_raise(
    page: Page,
    listing_url: str,
    autosell_id: str,
    log_dir: Path,
) -> None:
    if _is_content_unavailable(page):
        print(
            f"WARNING: {autosell_id}: content isn't available — removal verified"
        )
        return
    # Settlement buffer: FB CDN/detail cache often lags behind mark_sold UI.
    print(f"  {autosell_id}: waiting for Marketplace cache to settle…")
    page.wait_for_timeout(4_000)
    if _verify_listing_removed(page, listing_url):
        print(f"  {autosell_id}: removal verified (listing gone/sold)")
        return
    if _is_content_unavailable(page):
        print(
            f"WARNING: {autosell_id}: content isn't available after settle — "
            f"removal verified"
        )
        return
    _save_debug(page, log_dir, autosell_id, "remove_unverified")
    raise FacebookPostingError(
        f"Remove not verified for {autosell_id}: listing still appears active "
        f"at {listing_url}. Skipping create to avoid Facebook duplicate warning."
    )


def _verify_listing_removed(page: Page, listing_url: str) -> bool:
    """Reload listing URL / active shelf; True when deleted, sold, or inactive.

    Marked-sold / Vendido / pending / out-of-stock count as removed for repost
    (Marketplace allows a fresh create after deactivation; no hard 404 required).
    Retries with a multi-second settlement buffer because FB can show a stale
    active detail page briefly after mark-sold.
    """
    item_id = extract_item_id(listing_url)

    for attempt in range(2):
        # attempt 0: 2s, then 3s — avoid long multi-pass CDN waits
        settle_ms = 2_000 if attempt == 0 else 3_000
        page.wait_for_timeout(settle_ms)
        try:
            page.goto(listing_url, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(2_500)
        except Exception:
            return True

        if _is_content_unavailable(page):
            print(
                f"  verify attempt {attempt + 1}: content isn't available — ok"
            )
            return True

        if _dialog_open(page):
            _finish_mark_sold_flow(page)
            page.wait_for_timeout(2_000)
            try:
                page.goto(listing_url, wait_until="domcontentloaded", timeout=45_000)
                page.wait_for_timeout(2_000)
            except Exception:
                return True
            if _is_content_unavailable(page):
                return True

        if _listing_already_gone(page, listing_url=listing_url, item_id=item_id):
            return True
        if _is_sold_or_deactivated(page):
            print(f"  verify attempt {attempt + 1}: sold/deactivated UI — ok")
            return True
        if not _looks_like_live_listing(page) and not _still_has_mark_sold_control(page):
            return True

        # Off active selling shelf is enough even if public URL still caches.
        if item_id and not _item_visible_on_active_selling(page, item_id):
            print(
                f"  verify attempt {attempt + 1}: not on active selling shelf — "
                "treating as deactivated"
            )
            try:
                page.goto(listing_url, wait_until="domcontentloaded", timeout=45_000)
                page.wait_for_timeout(2_000)
            except Exception:
                return True
            if _is_content_unavailable(page):
                return True
            if _listing_already_gone(page, listing_url=listing_url, item_id=item_id):
                return True
            if _is_sold_or_deactivated(page):
                return True
            if not _looks_like_live_listing(page) and not _still_has_mark_sold_control(page):
                return True
            if not _has_live_controls(page) and not _still_has_mark_sold_control(page):
                return True
            # Shelf gone + owner no longer has Mark as sold → accept despite URL cache
            if not _still_has_mark_sold_control(page):
                return True

        print(
            f"  verify attempt {attempt + 1}/4: still looks active "
            f"(cache lag?) — retrying"
        )

    return False


def _looks_like_live_listing(page: Page) -> bool:
    """True if listing still looks actively for sale (not sold/pending/deleted)."""
    if _is_sold_or_deactivated(page):
        return False
    if _listing_already_gone(page):
        return False
    try:
        if page.get_by_role("button", name=_MARK_AVAILABLE).count():
            return False
        if page.get_by_role("menuitem", name=_MARK_AVAILABLE).count():
            return False
    except Exception:
        pass
    try:
        if page.get_by_role("button", name=_MARK_SOLD).count():
            return True
        if page.get_by_role("menuitem", name=_MARK_SOLD).count():
            return True
    except Exception:
        pass
    # Owner edit without mark-sold still implies live inventory.
    try:
        if page.get_by_role("button", name=_EDIT_LISTING).count():
            return True
    except Exception:
        pass
    return _has_live_controls(page)


def _item_visible_on_selling(page: Page, item_id: str) -> bool:
    """Back-compat: True if item appears under active selling shelves only."""
    return _item_visible_on_active_selling(page, item_id)


def _item_visible_on_active_selling(page: Page, item_id: str) -> bool:
    """True if item id still links from *active* selling inventory (not sold tab)."""
    for shelf_url in _ACTIVE_SELLING_SHELVES:
        try:
            page.goto(shelf_url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(2_500)
        except Exception:
            continue
        # Light scroll — FB lazy-loads the shelf.
        for _ in range(4):
            if _find_item_link(page, item_id) is not None:
                # Card may still show with a Vendido badge under a mixed feed.
                if _item_card_looks_sold(page, item_id):
                    return False
                return True
            try:
                page.mouse.wheel(0, 1400)
                page.wait_for_timeout(800)
            except Exception:
                break
    return False


def _item_card_looks_sold(page: Page, item_id: str) -> bool:
    """True when the shelf card for item_id carries sold/pending UI."""
    try:
        link = page.locator(f'a[href*="/marketplace/item/{item_id}"]').first
        if not link.count():
            return False
        # Walk up a couple of ancestors for nearby status text.
        for depth in range(1, 5):
            try:
                node = link
                for _ in range(depth):
                    node = node.locator("xpath=..")
                text = (node.inner_text(timeout=1_500) or "").lower()
            except Exception:
                continue
            if any(p in text for p in _SOLD_OR_INACTIVE_PHRASES):
                return True
            if _SOLD_STATUS_TOKEN.search(text or ""):
                return True
    except Exception:
        pass
    return False


def _is_sold_or_deactivated(page: Page) -> bool:
    """Detail or post-action page shows Vendido / sold / pending / out of stock."""
    try:
        available = page.get_by_role("button", name=_MARK_AVAILABLE)
        if available.count() and available.first.is_visible():
            return True
        if page.get_by_role("menuitem", name=_MARK_AVAILABLE).count():
            return True
    except Exception:
        pass

    try:
        body = page.locator("body").inner_text(timeout=5_000) or ""
    except Exception:
        body = ""
    body_l = body.lower()
    if body_l and any(p in body_l for p in _SOLD_OR_INACTIVE_PHRASES):
        return True

    # Status chips only — strip action labels that contain "sold"/"vendido" as verbs.
    cleaned = re.sub(
        r"mark(?:ing)? as sold|marcar como vendido|marcar vendido|mark sold|"
        r"mark as pending|marcar como pendiente|mark pending",
        " ",
        body,
        flags=re.I,
    )
    if cleaned and _SOLD_STATUS_TOKEN.search(cleaned):
        try:
            still_can_sell = bool(page.get_by_role("button", name=_MARK_SOLD).count())
            still_can_sell = still_can_sell or bool(
                page.get_by_role("menuitem", name=_MARK_SOLD).count()
            )
        except Exception:
            still_can_sell = False
        if not still_can_sell:
            return True
    return False


def _listing_already_gone(
    page: Page,
    *,
    listing_url: str | None = None,
    item_id: str | None = None,
) -> bool:
    """True when the FB listing is already sold, deleted, or unavailable."""
    # Hard veto: open confirm dialog or still-visible Mark as sold → not removed.
    if _dialog_open(page):
        return False
    if _still_has_mark_sold_control(page):
        return False

    if _is_sold_or_deactivated(page):
        return True

    try:
        available = page.get_by_role("button", name=_MARK_AVAILABLE)
        if available.count() and available.first.is_visible():
            return True
    except Exception:
        pass

    try:
        url = (page.url or "").lower()
    except Exception:
        url = ""

    # On selling/dashboard shelves: never treat inventory chrome alone as "item gone".
    # (Shelf pages often contain words like "Vendido" in filters/tabs.)
    inventory_ui = any(
        marker in url
        for marker in (
            "/marketplace/you/",
            "/you/selling",
            "/you/dashboard",
            "/marketplace/create",
        )
    )
    if inventory_ui:
        return False

    # Redirected off the item detail (deleted / 404 shell) without login wall.
    if url and "login" not in url and "checkpoint" not in url:
        on_item = bool(re.search(r"/marketplace/item/\d+", url))
        if listing_url and item_id and not on_item:
            if "marketplace" in url or "facebook.com" in url:
                if not _has_live_controls(page):
                    return True
        if "unavailable" in url or "error" in url:
            return True

    try:
        body = page.locator("body").inner_text(timeout=5_000).lower()
    except Exception:
        body = ""

    if body and any(phrase in body for phrase in _ALREADY_GONE_PHRASES):
        return True

    # Empty-ish error pages often have very little text + no listing actions
    if body and len(body) < 400 and not _has_live_controls(page):
        if any(token in body for token in ("not found", "no encontrada", "404", "unavailable")):
            return True

    return False


def _still_has_mark_sold_control(page: Page) -> bool:
    """True if the seller can still 'Mark as sold' (listing still active for sale)."""
    try:
        for role in ("button", "menuitem"):
            loc = page.get_by_role(role, name=_MARK_SOLD)
            for i in range(min(loc.count() or 0, 4)):
                try:
                    if loc.nth(i).is_visible():
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def _still_has_mark_pending_control(page: Page) -> bool:
    try:
        for role in ("button", "menuitem"):
            loc = page.get_by_role(role, name=_MARK_PENDING)
            for i in range(min(loc.count() or 0, 4)):
                try:
                    if loc.nth(i).is_visible():
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def _dialog_open(page: Page) -> bool:
    try:
        dialogs = page.locator('[role="dialog"], [aria-modal="true"]')
        for i in range(min(dialogs.count() or 0, 5)):
            try:
                if dialogs.nth(i).is_visible():
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _removal_postcondition_ok(page: Page) -> bool:
    """True only when listing is deactivated.

    Hiding Marcar como vendido behind an open confirm dialog does NOT count.
    """
    if _dialog_open(page):
        return False
    if _is_sold_or_deactivated(page):
        return True
    if _still_has_mark_sold_control(page):
        return False
    if _still_has_mark_pending_control(page):
        return False
    # No for-sale buttons and no dialog → accept as deactivated for repost.
    return True


def _has_live_controls(page: Page) -> bool:
    """For-sale owner actions only (not Mark as available after sold)."""
    try:
        if page.get_by_role("button", name=_MARK_AVAILABLE).count():
            return False
        if page.get_by_role("menuitem", name=_MARK_AVAILABLE).count():
            return False
    except Exception:
        pass
    if _still_has_mark_sold_control(page):
        return True
    try:
        if page.get_by_role("button", name=_EDIT_LISTING).count():
            # Edit alone is weak — only count with other for-sale cues or pending.
            if page.get_by_role("button", name=_MARK_PENDING).count():
                return True
        for pattern in _DELETE_PATTERNS:
            if page.get_by_role("menuitem", name=pattern).count():
                return True
            if page.get_by_role("button", name=pattern).count():
                return True
    except Exception:
        pass
    return False


def _click_aria_action(page: Page, *, action: str) -> bool:
    """Click EN/ES aria-labelled owner controls (Mark as sold / Delete / …)."""
    if action == "mark_sold":
        selectors = [
            s
            for s in _OWNER_ACTION_ARIA
            if "sold" in s.lower() or "vendido" in s.lower()
        ]
    elif action == "delete":
        selectors = [
            s
            for s in _OWNER_ACTION_ARIA
            if "delete" in s.lower() or "eliminar" in s.lower()
        ]
    else:
        selectors = list(_OWNER_ACTION_ARIA)
    for selector in selectors:
        try:
            loc = page.locator(selector)
            for i in range(min(loc.count() or 0, 4)):
                item = loc.nth(i)
                try:
                    if not item.is_visible():
                        continue
                    item.scroll_into_view_if_needed(timeout=2_000)
                    item.click(timeout=8_000)
                    page.wait_for_timeout(1_500)
                    return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


def _mark_sold(page: Page) -> None:
    """Mark listing sold; require post-condition (sold UI / no Mark as sold button)."""
    # Owner detail: blue "Mark as sold" / "Marcar como vendido" (role or aria-label)
    clicked = _click_role_name(page, _MARK_SOLD) or _click_aria_action(
        page, action="mark_sold"
    )
    if not clicked:
        _open_listing_menu(page)
        clicked = _click_menu_action(page, action="mark_sold")
    if not clicked:
        if _is_sold_or_deactivated(page) or not _still_has_mark_sold_control(page):
            if _is_sold_or_deactivated(page) or _listing_still_inactive_hint(page):
                return
        raise FacebookPostingError(
            "Mark-as-sold control not found "
            "(expected 'Mark as sold' / 'Marcar como vendido' as button or menu item)"
        )

    if not _finish_mark_sold_flow(page):
        raise FacebookPostingError(
            "Mark as sold clicked but listing still shows for-sale control "
            "(dialog not confirmed or Facebook rejected the status change)"
        )


def _listing_still_inactive_hint(page: Page) -> bool:
    """Weak inactive signal when Mark as sold is already gone."""
    return _is_sold_or_deactivated(page) or not _still_has_mark_sold_control(page)


def _finish_mark_sold_flow(page: Page) -> bool:
    """Confirm multi-step mark-sold dialogs until sold or for-sale control disappears."""
    # FB often opens a layered dialog: Confirm → sometimes Next/Done / buyer picker.
    confirm_patterns = (
        re.compile(
            r"mark as sold|marcar como vendido|marcar vendido",
            re.I,
        ),
        re.compile(r"confirm|confirmar|sí, marcar|si, marcar|yes, mark", re.I),
        re.compile(
            r"next|siguiente|continue|continuar|done|listo|guardar|save|"
            r"publish|publicar|finish|finalizar|aplicar|apply",
            re.I,
        ),
        re.compile(r"^\s*yes\s*$|^\s*sí\s*$|^\s*si\s*$|^\s*ok\s*$|^\s*aceptar\s*$", re.I),
    )
    dialog_sel = (
        '[role="dialog"], [aria-modal="true"], div[data-pagelet*="Dialog"], '
        'div[aria-label*="vendido" i], div[aria-label*="sold" i]'
    )

    def _click_in_scope(scope, pattern: re.Pattern[str]) -> bool:
        try:
            # Prefer primary filled buttons inside dialogs first.
            primaries = scope.locator(
                '[aria-label*="vendido" i], [aria-label*="sold" i], '
                '[aria-label*="confirmar" i], [aria-label*="confirm" i], '
                '[aria-label*="siguiente" i], [aria-label*="next" i], '
                '[aria-label*="listo" i], [aria-label*="done" i]'
            )
            for i in range(min(primaries.count() or 0, 6)):
                item = primaries.nth(i)
                try:
                    if item.is_visible():
                        item.click(timeout=5_000)
                        page.wait_for_timeout(1_500)
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        try:
            btn = scope.get_by_role("button", name=pattern)
            for i in range(min(btn.count() or 0, 4)):
                item = btn.nth(i)
                try:
                    if not item.is_visible():
                        continue
                    item.click(timeout=5_000)
                    page.wait_for_timeout(1_500)
                    return True
                except Exception:
                    continue
        except Exception:
            pass
        try:
            alt = scope.locator(
                '[role="button"], [role="menuitem"], button'
            ).filter(has_text=pattern)
            for i in range(min(alt.count() or 0, 4)):
                item = alt.nth(i)
                try:
                    if not item.is_visible():
                        continue
                    item.click(timeout=5_000)
                    page.wait_for_timeout(1_500)
                    return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    for _round in range(8):
        page.wait_for_timeout(1_000)
        if _removal_postcondition_ok(page):
            return True

        progressed = False
        # Dialog-scoped clicks first (avoids re-hitting page-level Mark as sold).
        try:
            dialogs = page.locator(dialog_sel)
            dcount = dialogs.count() or 0
        except Exception:
            dcount = 0
        if dcount:
            scope = dialogs.last
            for pattern in confirm_patterns:
                if _click_in_scope(scope, pattern):
                    progressed = True
                    break
            # Radio / list options inside sold dialog (e.g. sold outside Marketplace)
            if not progressed:
                try:
                    opts = scope.locator(
                        '[role="radio"], [role="option"], label, '
                        '[role="listitem"], div[role="button"]'
                    )
                    for i in range(min(opts.count() or 0, 8)):
                        item = opts.nth(i)
                        try:
                            txt = (item.inner_text(timeout=600) or "").lower()
                            if not item.is_visible():
                                continue
                            if any(
                                t in txt
                                for t in (
                                    "fuera",
                                    "otro",
                                    "other",
                                    "marketplace",
                                    "facebook",
                                    "no se",
                                    "prefer not",
                                    "prefiero no",
                                )
                            ):
                                item.click(timeout=4_000)
                                page.wait_for_timeout(1_000)
                                progressed = True
                                break
                        except Exception:
                            continue
                except Exception:
                    pass
        else:
            for pattern in confirm_patterns:
                # Avoid the still-visible page-level Mark as sold (would loop).
                if pattern.search("mark as sold") or pattern.search("marcar como vendido"):
                    continue
                if _click_in_scope(page, pattern):
                    progressed = True
                    break

        if not progressed:
            _confirm_if_needed(page)
            page.wait_for_timeout(1_200)
            if _removal_postcondition_ok(page):
                return True
            # Force-reclick mark sold once if no dialog appeared (flaky first click).
            if _round == 2 and _still_has_mark_sold_control(page):
                _click_role_name(page, _MARK_SOLD)
            if _round >= 4:
                break

    return _removal_postcondition_ok(page)


def _delete_listing(page: Page) -> None:
    # Rare: delete visible without ⋮ (EN + ES role / aria)
    for pattern in _DELETE_PATTERNS:
        if _click_role_name(page, pattern):
            _confirm_if_needed(page, prefer_delete=True)
            if not _still_has_mark_sold_control(page) or _listing_already_gone(page):
                return
            return
    if _click_aria_action(page, action="delete"):
        _confirm_if_needed(page, prefer_delete=True)
        return

    _open_listing_menu(page)
    if _click_menu_action(page, action="delete"):
        _confirm_if_needed(page, prefer_delete=True)
        return

    # Manage / Edit → nested delete
    if _click_role_name(page, _MANAGE_LISTING) or _click_role_name(page, _EDIT_LISTING):
        page.wait_for_timeout(1_500)
        _open_listing_menu(page)
        if _click_menu_action(page, action="delete"):
            _confirm_if_needed(page, prefer_delete=True)
            return
        for pattern in _DELETE_PATTERNS:
            if _click_role_name(page, pattern):
                _confirm_if_needed(page, prefer_delete=True)
                return

    if _listing_already_gone(page) or _is_content_unavailable(page):
        return
    raise FacebookPostingError(
        "Delete control not found "
        "(expected 'Delete listing' / 'Eliminar publicación')"
    )


def _click_menu_action(page: Page, *, action: str) -> bool:
    """Click delete or mark-sold from an open menu or page-level control."""
    patterns = _DELETE_PATTERNS if action == "delete" else (_MARK_SOLD,)
    getters: list[Callable[[], Locator]] = []
    for pattern in patterns:
        getters.extend(
            [
                lambda p=pattern: page.get_by_role("menuitem", name=p),
                lambda p=pattern: page.get_by_role("button", name=p),
                lambda p=pattern: page.get_by_role("link", name=p),
                lambda p=pattern: page.locator('[role="menuitem"]').filter(has_text=p),
                lambda p=pattern: page.locator('[role="button"]').filter(has_text=p),
                lambda p=pattern: page.get_by_text(p),
            ]
        )

    for getter in getters:
        try:
            target = getter()
            count = target.count()
            if count == 0:
                continue
            for i in range(min(count, 6)):
                item = target.nth(i)
                try:
                    if not item.is_visible():
                        continue
                    # Hover first — attention/duplicate cards hide Delete until hover.
                    try:
                        item.hover(timeout=2_000)
                    except Exception:
                        try:
                            item.hover(timeout=2_000, force=True)
                        except Exception:
                            pass
                    try:
                        item.scroll_into_view_if_needed(timeout=2_000)
                    except Exception:
                        pass
                    item.click(timeout=8_000, force=True)
                    page.wait_for_timeout(1_500)
                    return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


def _open_listing_menu(page: Page) -> bool:
    """Open listing ⋮ / Más opciones menu. Returns True if a menu appears open."""
    # Exact aria-labels first (common on es-MX Marketplace)
    for selector in _MORE_ARIA_SELECTORS:
        try:
            buttons = page.locator(selector)
            for i in range(min(buttons.count() or 0, 8)):
                btn = buttons.nth(i)
                try:
                    if not btn.is_visible():
                        continue
                    btn.click(timeout=5_000)
                    page.wait_for_timeout(1_200)
                    if (
                        page.get_by_role("menuitem").count()
                        or page.locator('[role="menuitem"]').count()
                    ):
                        return True
                except Exception:
                    continue
        except Exception:
            continue

    candidates = [
        lambda: page.get_by_role("button", name=_MORE_MENU),
        lambda: page.get_by_label(_MORE_MENU),
        lambda: page.locator(
            '[aria-label*="More" i], [aria-label*="Más" i], '
            '[aria-label*="Options" i], [aria-label*="Opciones" i], '
            '[aria-label*="actions" i], [aria-label*="Acciones" i]'
        ),
    ]
    for getter in candidates:
        try:
            button = getter()
            if button.count() == 0:
                continue
            for i in range(min(button.count(), 10)):
                btn = button.nth(i)
                try:
                    if not btn.is_visible():
                        continue
                    btn.click(timeout=5_000)
                    page.wait_for_timeout(1_200)
                    if page.get_by_role("menuitem").count() or page.locator(
                        '[role="menuitem"]'
                    ).count():
                        return True
                except Exception:
                    continue
        except Exception:
            continue
    return _menu_open(page)


_SURVEY_PREFER_NOT = re.compile(
    r"prefer not to answer|prefer not to say|"
    r"prefiero no responder|prefiero no decirlo|"
    r"preferiría no responder|rather not say|"
    r"no quiero responder",
    re.I,
)
_SURVEY_SUBMIT = re.compile(
    r"^\s*submit\s*$|^\s*enviar\s*$|^\s*done\s*$|^\s*listo\s*$|"
    r"^\s*continue\s*$|^\s*continuar\s*$|^\s*next\s*$|^\s*siguiente\s*$|"
    r"^\s*skip\s*$|^\s*omitir\s*$|^\s*close\s*$|^\s*cerrar\s*$|"
    r"^\s*ok\s*$|^\s*okay\s*$|send feedback|enviar comentarios",
    re.I,
)


def _dismiss_delete_survey_if_needed(page: Page, *, timeout_ms: int = 2_500) -> bool:
    """Dismiss FB post-deletion feedback survey so purge loops do not stall.

    Looks for EN/ES ``Prefer not to answer`` / ``Prefiero no responder`` radio
    (or label), then the survey Submit/Done/Continue button. Best-effort —
    returns True if anything was clicked.
    """
    clicked = False
    try:
        # Brief pause for survey modal to appear after delete confirm.
        page.wait_for_timeout(400)
    except Exception:
        pass

    # Radio / option: Prefer not to answer (EN + ES).
    prefer_getters = (
        lambda: page.get_by_role("radio", name=_SURVEY_PREFER_NOT),
        lambda: page.locator('[role="radio"]').filter(has_text=_SURVEY_PREFER_NOT),
        lambda: page.get_by_role("option", name=_SURVEY_PREFER_NOT),
        lambda: page.get_by_label(_SURVEY_PREFER_NOT),
        lambda: page.locator('label').filter(has_text=_SURVEY_PREFER_NOT),
        lambda: page.get_by_text(_SURVEY_PREFER_NOT),
    )
    for getter in prefer_getters:
        try:
            loc = getter()
            try:
                loc.first.wait_for(state="visible", timeout=timeout_ms)
            except Exception:
                pass
            if loc.count() == 0 or not loc.first.is_visible():
                continue
            target = loc.first
            try:
                target.scroll_into_view_if_needed(timeout=1_500)
            except Exception:
                pass
            try:
                target.click(timeout=timeout_ms, force=True)
                clicked = True
                page.wait_for_timeout(300)
                break
            except Exception:
                continue
        except Exception:
            continue

    # Submit / Done / Continuar / Enviar on the survey dialog.
    submit_getters = (
        lambda: page.get_by_role("button", name=_SURVEY_SUBMIT),
        lambda: page.locator('[role="dialog"] button').filter(has_text=_SURVEY_SUBMIT),
        lambda: page.locator('[role="alertdialog"] button').filter(
            has_text=_SURVEY_SUBMIT
        ),
        lambda: page.locator('[role="button"]').filter(has_text=_SURVEY_SUBMIT),
    )
    for getter in submit_getters:
        try:
            loc = getter()
            try:
                loc.first.wait_for(state="visible", timeout=timeout_ms)
            except Exception:
                pass
            if loc.count() == 0 or not loc.first.is_visible():
                continue
            btn = loc.first
            try:
                btn.scroll_into_view_if_needed(timeout=1_500)
            except Exception:
                pass
            try:
                btn.click(timeout=timeout_ms, force=True)
                clicked = True
                page.wait_for_timeout(500)
                break
            except Exception:
                continue
        except Exception:
            continue

    if not clicked:
        # Last resort: Escape closes many FB overlays without answering.
        try:
            dlg = page.locator('[role="dialog"], [role="alertdialog"]')
            if dlg.count() and dlg.first.is_visible():
                # Only Escape if survey-ish text is present.
                blob = ""
                try:
                    blob = (dlg.first.inner_text(timeout=800) or "").lower()
                except Exception:
                    blob = ""
                if any(
                    m in blob
                    for m in (
                        "prefer not",
                        "prefiero no",
                        "feedback",
                        "comentarios",
                        "why did you",
                        "por qué",
                        "survey",
                        "encuesta",
                    )
                ):
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(300)
                    clicked = True
        except Exception:
            pass
    return clicked


def _wait_deleted_card_settle(
    page: Page,
    card_locator=None,
    *,
    settle_ms: int = 2_800,
) -> None:
    """Wait for the deleted shelf card to detach, else a fixed DOM settle.

    Immediate post-checks race Facebook's shelf refresh and falsely report
    ``post-check still sees title`` after a successful Delete/Eliminar.
    """
    wait_ms = max(2_500, int(settle_ms))
    if card_locator is not None:
        try:
            card_locator.wait_for(state="detached", timeout=wait_ms)
            print(
                f"  shelf title: deleted card detached ({wait_ms}ms budget)",
                flush=True,
            )
            return
        except Exception:
            pass
        try:
            card_locator.wait_for(state="hidden", timeout=min(1_500, wait_ms))
            print(
                "  shelf title: deleted card hidden before post-check",
                flush=True,
            )
            return
        except Exception:
            pass
    try:
        page.wait_for_timeout(wait_ms)
    except Exception:
        pass
    print(
        f"  shelf title: settled {wait_ms}ms after Delete confirm "
        f"(before post-check)",
        flush=True,
    )


def _wait_title_needles_hidden(
    page: Page,
    needles: list[str],
    *,
    timeout_ms: int = 8_000,
    require_year: bool = False,
) -> bool:
    """Best-effort wait until a matched shelf title node is gone (DOM settle)."""
    from time import monotonic

    # Always allow FB a short lag before the first visibility probe.
    try:
        page.wait_for_timeout(800)
    except Exception:
        pass
    deadline = monotonic() + max(1.0, timeout_ms / 1000.0)
    norms = [
        re.sub(r"\s+", " ", (n or "").strip())
        for n in needles
        if n and len(str(n).strip()) >= 4
    ]
    if not norms:
        page.wait_for_timeout(min(timeout_ms, 2_000))
        return True
    # Prefer waiting on the longest (most specific) needle.
    norms.sort(key=len, reverse=True)
    needle = norms[0]
    try:
        loc = page.get_by_text(re.compile(re.escape(needle), re.I)).first
        loc.wait_for(state="hidden", timeout=timeout_ms)
        return True
    except Exception:
        pass
    while monotonic() < deadline:
        if not _title_still_on_selling_shelf(
            page, needles, max_scrolls=2, require_year=require_year
        ):
            return True
        try:
            page.wait_for_timeout(400)
        except Exception:
            break
    return False


def _confirm_if_needed(page: Page, *, prefer_delete: bool = False) -> bool:
    """Click EN/ES confirmation modal (Delete / Eliminar / Confirm / Confirmar).

    Waits for the secondary dialog after ``Delete listing`` / ``Eliminar
    publicación``, clicks the confirm button, then waits for the dialog to
    hide. Returns True when a confirm click was performed.
    """
    patterns = (
        [
            re.compile(
                r"delete listing|eliminar publicación|"
                r"delete and try again|"
                r"elim[ií]nala y vuelve a intentarlo|"
                r"^\s*delete\s*$|^\s*eliminar\s*$|^\s*borrar\s*$|remove",
                re.I,
            ),
            re.compile(r"confirm|confirmar", re.I),
            re.compile(r"yes|sí|ok|aceptar|continuar", re.I),
        ]
        if prefer_delete
        else [
            re.compile(r"confirm|confirmar", re.I),
            re.compile(r"mark as sold|marcar como vendido", re.I),
            re.compile(
                r"delete listing|eliminar publicación|"
                r"^\s*delete\s*$|^\s*eliminar\s*$",
                re.I,
            ),
            re.compile(r"yes|sí|ok|aceptar", re.I),
        ]
    )
    dialog_sel = '[role="dialog"], [role="alertdialog"]'
    # Attention cards: modal often appears 300–1500ms after menu Delete.
    try:
        page.locator(dialog_sel).first.wait_for(state="visible", timeout=3_500)
    except Exception:
        page.wait_for_timeout(600)

    confirmed = False
    for pattern in patterns:
        # Dialog-scoped first — avoids re-clicking the menu Delete item.
        try:
            dlg = page.locator(dialog_sel)
            if dlg.count() > 0:
                scoped = dlg.last.get_by_role("button", name=pattern)
                if scoped.count() and scoped.first.is_visible():
                    try:
                        scoped.first.scroll_into_view_if_needed(timeout=2_000)
                    except Exception:
                        pass
                    scoped.first.click(timeout=5_000, force=True)
                    confirmed = True
                    break
                scoped_alt = dlg.last.locator('[role="button"]').filter(has_text=pattern)
                if scoped_alt.count() and scoped_alt.first.is_visible():
                    scoped_alt.first.click(timeout=5_000, force=True)
                    confirmed = True
                    break
        except Exception:
            pass
        try:
            button = page.get_by_role("button", name=pattern)
            if button.count() and button.first.is_visible():
                try:
                    button.first.scroll_into_view_if_needed(timeout=2_000)
                except Exception:
                    pass
                button.first.click(timeout=5_000, force=True)
                confirmed = True
                break
        except Exception:
            pass
        if confirmed:
            break
        try:
            alt = page.locator('[role="button"]').filter(has_text=pattern)
            if alt.count() and alt.first.is_visible():
                try:
                    alt.first.scroll_into_view_if_needed(timeout=2_000)
                except Exception:
                    pass
                alt.first.click(timeout=5_000, force=True)
                confirmed = True
                break
        except Exception:
            pass
        if confirmed:
            break

    if confirmed:
        # Wait for modal to dismiss before any post-check reload.
        try:
            page.locator(dialog_sel).first.wait_for(state="hidden", timeout=5_000)
        except Exception:
            page.wait_for_timeout(1_500)
        page.wait_for_timeout(800)
    else:
        page.wait_for_timeout(400)

    # Always attempt survey dismiss after a delete confirm (or if already open).
    if prefer_delete or confirmed:
        _dismiss_delete_survey_if_needed(page)
    return confirmed
