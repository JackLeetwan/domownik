"""Shared shopping list: /zakupy (full page, auto-refresh) + a card on the dashboard."""

from __future__ import annotations

from collections import Counter
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from domownik import services
from domownik.config import today
from domownik.db import get_db
from domownik.domain.grocery_names import key as name_key
from domownik.domain.money import parse_pln
from domownik.domain.shopping import SECTIONS, add_qty, guess_section, parse_entry
from domownik.models import Item, LoyaltyCard, ShoppingBasket, ShoppingItem, Transaction, User
from domownik.security import current_user, verify_csrf
from domownik.web import is_quick, quick_saved, render

router = APIRouter(prefix="/zakupy")
LIST_TARGET = "shopping-list"
COMMON_SHOPS = ("Lidl", "Biedronka", "Rossmann", "Inne")  # offered for a new basket after the shops of the cards


def open_items(db: Session) -> list[ShoppingItem]:
    return list(db.scalars(select(ShoppingItem).where(ShoppingItem.bought_on.is_(None)).order_by(ShoppingItem.id)))


def grouped(items: list[ShoppingItem]) -> list[tuple[str, str, list[ShoppingItem]]]:
    """[(section, label, items)] in walking order, only non-empty, items not in the cart yet."""
    out = []
    for key, label in SECTIONS.items():
        rows = [i for i in items if i.checked_at is None and (i.section if i.section in SECTIONS else "inne") == key]
        if rows:
            out.append((key, label, rows))
    return out


def baskets(db: Session) -> list[ShoppingBasket]:
    return list(db.scalars(select(ShoppingBasket).order_by(ShoppingBasket.id)))


def _shop_ideas(db: Session, taken: list[ShoppingBasket], limit: int = 6) -> list[str]:
    """Shops offered with one tap for a new basket: the usual ones and those with a loyalty card."""
    seen = {b.name.lower() for b in taken}
    out = []
    cards = db.scalars(select(LoyaltyCard.name).order_by(LoyaltyCard.used_at.desc(), LoyaltyCard.id))
    for name in (*COMMON_SHOPS, *cards):
        if name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out[:limit]


def suggestions(db: Session, limit: int = 300) -> list[str]:
    """Names bought or added before, most frequent first – for the input's autocomplete."""
    counts = Counter(n.strip() for n in db.scalars(select(ShoppingItem.name)) if n)
    return [n for n, _ in counts.most_common(limit)]


def _known_form(db: Session, name: str) -> str:
    """The spelling used on the list before for the same product ('Rabarbar' for a recipe's 'Rabarbaru')."""
    k = name_key(name)
    counts = Counter(n for n in db.scalars(select(ShoppingItem.name)) if n and n != name and name_key(n) == k)
    return counts.most_common(1)[0][0] if counts else name


def _section_for(db: Session, name: str) -> str:
    last = db.scalar(
        select(ShoppingItem.section)
        .where(func.lower(ShoppingItem.name) == name.lower())
        .order_by(ShoppingItem.id.desc())
        .limit(1)
    )
    return last or guess_section(name)


def add_entries(
    db: Session,
    entries: list[str],
    *,
    user: User,
    note: str | None = None,
    item_id: int | None = None,
    add_up: bool = False,
    qty: str | None = None,
) -> int:
    """Put entries ('2 mleko', 'masło') on the list; one already there is refreshed, not doubled.

    add_up (ingredients of recipes): the quantity of one already there grows – 250 g + 250 g → 500 g.
    qty (the form's own quantity field): for every entry that does not name its own ('2 mleko' keeps 2).

    Returns how many were new. The caller commits. Used by /zakupy and the kitchen (recipes, pantry).
    """
    qty_field = (qty or "").strip()[:30] or None
    added = 0
    for part in entries:
        name, own_qty = parse_entry(part)
        if not name:
            continue
        qty = own_qty or qty_field
        k = name_key(name)
        existing = next((i for i in open_items(db) if name_key(i.name) == k), None)
        if existing:  # already on the list (any form of the name: 'Mleka' = 'mleko') – just refresh it
            existing.checked_at = None
            old_form = parse_entry(existing.name)[0]
            if old_form and old_form != existing.name:  # a row from before: 'Mleka' takes the list's form
                existing.name = old_form
            existing.qty = add_qty(existing.qty, qty) if add_up else qty or existing.qty
            continue
        name = _known_form(db, name)
        db.add(
            ShoppingItem(
                name=name, qty=qty, section=_section_for(db, name), note=note, item_id=item_id, added_by_id=user.id
            )
        )
        db.flush()  # the next entry of the same name finds this one
        added += 1
    return added


def _context(db: Session, user: User) -> dict:
    items = open_items(db)
    shops = baskets(db)
    order = {key: n for n, key in enumerate(SECTIONS)}  # in a basket: the walking order, without headings
    in_basket: dict[int, list[ShoppingItem]] = {b.id: [] for b in shops}
    for i in sorted(items, key=lambda i: (order.get(i.section, len(order)), i.id)):
        if i.checked_at is None and i.basket_id in in_basket:
            in_basket[i.basket_id].append(i)
    cart_shops = {i.basket.name if i.basket else None for i in items if i.checked_at}
    return {
        "user": user,
        "baskets": [(b, in_basket[b.id]) for b in shops],
        "shop_ideas": _shop_ideas(db, shops),
        "cart_shop": next(iter(cart_shops)) if len(cart_shops) == 1 else None,
        "groups": grouped([i for i in items if i.basket_id not in in_basket]),
        "cart": sorted((i for i in items if i.checked_at), key=lambda i: i.checked_at, reverse=True),
        "open_count": sum(1 for i in items if i.checked_at is None),
        "sections": SECTIONS,
        "suggestions": suggestions(db),
    }


def _respond(request: Request, db: Session, user: User):
    """HTMX call from /zakupy → fresh list fragment; anything else → back to where it came from."""
    if is_quick(request):
        return quick_saved("Dopisano do zakupów")
    if request.headers.get("hx-target") == LIST_TARGET:
        return render(request, "partials/shopping_list.html", _context(db, user))
    nxt = request.query_params.get("next") or "/zakupy"
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/zakupy"
    resp = RedirectResponse(nxt, status_code=303)
    resp.headers["HX-Redirect"] = nxt
    return resp


def _get(db: Session, sid: int) -> ShoppingItem:
    s = db.get(ShoppingItem, sid)
    if s is None:
        raise HTTPException(404, "Nie ma takiej pozycji")
    return s


@router.get("")
def shopping_page(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return render(request, "shopping.html", _context(db, user))


@router.get("/lista")
def shopping_list(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return render(request, "partials/shopping_list.html", _context(db, user))


@router.post("", dependencies=[Depends(verify_csrf)])
async def add(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    form = await request.form()
    # several at once: 'mleko, 2 chleb, masło' or one per line
    raw = str(form.get("text") or "").replace("\n", ",")
    add_entries(
        db,
        raw.split(","),
        user=user,
        note=str(form.get("note") or "").strip() or None,
        item_id=int(form["item_id"]) if form.get("item_id") else None,
        qty=str(form.get("qty") or ""),
    )
    db.commit()
    return _respond(request, db, user)


@router.post("/{sid}/check", dependencies=[Depends(verify_csrf)])
async def check(request: Request, sid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Into / out of the cart. ?to=1|0 sets the state (replayed taps made offline must not toggle twice)."""
    s = _get(db, sid)
    to = request.query_params.get("to")
    if to in ("0", "1"):
        if (to == "1") != bool(s.checked_at):
            s.checked_at = datetime.now() if to == "1" else None
    else:
        s.checked_at = None if s.checked_at else datetime.now()
    db.commit()
    return _respond(request, db, user)


@router.post("/koszyki", dependencies=[Depends(verify_csrf)])
async def add_basket(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """A new basket (one of the same name is not doubled)."""
    form = await request.form()
    name = " ".join(str(form.get("name") or "").split())[:40]
    if name and name.lower() not in {b.name.lower() for b in baskets(db)}:
        db.add(ShoppingBasket(name=name))
        db.commit()
    return _respond(request, db, user)


@router.post("/koszyki/{bid}/delete", dependencies=[Depends(verify_csrf)])
def delete_basket(request: Request, bid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """The basket goes, what was in it stays on the list (without a basket)."""
    b = db.get(ShoppingBasket, bid)
    if b is not None:
        db.delete(b)
        db.commit()
        db.expire_all()  # basket_id of its positions is cleared by the database
    return _respond(request, db, user)


@router.post("/{sid}/koszyk", dependencies=[Depends(verify_csrf)])
def move(request: Request, sid: int, to: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Dragged into another basket; ?to=0 – out of any. A basket removed meanwhile (the other person) = none."""
    s = _get(db, sid)
    s.basket_id = to if to and db.get(ShoppingBasket, to) else None
    db.commit()
    return _respond(request, db, user)


@router.post("/{sid}/edit", dependencies=[Depends(verify_csrf)])
async def edit(request: Request, sid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    s = _get(db, sid)
    form = await request.form()
    s.name = (str(form.get("name") or "").strip() or s.name)[:120]
    s.qty = str(form.get("qty") or "").strip()[:30] or None
    s.note = str(form.get("note") or "").strip()[:200] or None
    if form.get("section") in SECTIONS:
        s.section = form["section"]
    if "basket" in form:
        raw = str(form["basket"])
        s.basket_id = int(raw) if raw.isdigit() and db.get(ShoppingBasket, int(raw)) else None
    db.commit()
    return _respond(request, db, user)


@router.post("/{sid}/qty", dependencies=[Depends(verify_csrf)])
async def set_qty(request: Request, sid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """The quantity field in the row itself – only the quantity changes."""
    s = _get(db, sid)
    form = await request.form()
    s.qty = str(form.get("qty") or "").strip()[:30] or None
    db.commit()
    return _respond(request, db, user)


@router.post("/{sid}/delete", dependencies=[Depends(verify_csrf)])
def delete(request: Request, sid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Off the list (found it at home, added by mistake) – the list shows "Cofnij" for a moment."""
    s = _get(db, sid)
    removed = {
        "name": s.name,
        "qty": s.qty or "",
        "section": s.section or "",
        "note": s.note or "",
        "item_id": s.item_id or "",
        "basket_id": s.basket_id or "",
        "added_by_id": s.added_by_id or "",
    }
    db.delete(s)
    db.commit()
    if request.headers.get("hx-target") == LIST_TARGET:
        return render(request, "partials/shopping_list.html", _context(db, user) | {"removed": removed})
    return _respond(request, db, user)


@router.post("/przywroc", dependencies=[Depends(verify_csrf)])
async def restore(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Undo of a removal: the same entry back on the list (unless it was added again meanwhile)."""
    form = await request.form()
    name = str(form.get("name") or "").strip()[:120]
    if name and not db.scalar(
        select(ShoppingItem).where(ShoppingItem.bought_on.is_(None), func.lower(ShoppingItem.name) == name.lower())
    ):

        def _id(key: str, model) -> int | None:
            raw = str(form.get(key) or "")
            return int(raw) if raw.isdigit() and db.get(model, int(raw)) else None

        section = str(form.get("section") or "")
        db.add(
            ShoppingItem(
                name=name,
                qty=str(form.get("qty") or "").strip()[:30] or None,
                section=section if section in SECTIONS else _section_for(db, name),
                note=str(form.get("note") or "").strip()[:200] or None,
                item_id=_id("item_id", Item),
                basket_id=_id("basket_id", ShoppingBasket),
                added_by_id=_id("added_by_id", User) or user.id,
            )
        )
        db.commit()
    return _respond(request, db, user)


@router.post("/zakoncz", dependencies=[Depends(verify_csrf)])
async def finish(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Everything in the cart is bought; optional receipt total goes to the budget (Jedzenie)."""
    form = await request.form()
    t = today()
    bought = [i for i in open_items(db) if i.checked_at]
    for i in bought:
        i.bought_on = t
    left = {i.basket_id for i in open_items(db)}  # the shop is done: its basket goes, unless something is left in it
    for bid in {i.basket_id for i in bought if i.basket_id} - left:
        db.delete(db.get(ShoppingBasket, bid))
    from domownik.supplements import bought_on_list

    bought_on_list(db, bought)  # 💊 put there for running out → the pack is in stock again
    if form.get("to_pantry"):
        from domownik.routers.kitchen import bought_to_pantry

        bought_to_pantry(db, bought, user)
    amount = parse_pln(form.get("amount"))
    if amount:
        cat = services.budget_category_by_name(db, "Jedzenie", "variable")
        shop = str(form.get("shop") or "").strip()
        db.add(
            Transaction(
                booked_on=t,
                amount_gr=-abs(amount),
                budget_category_id=cat.id if cat else None,
                note=f"Zakupy{' – ' + shop if shop else ''} ({len(bought)} poz.)",
                created_by_id=user.id,
            )
        )
    db.commit()
    resp = RedirectResponse("/zakupy", status_code=303)
    resp.headers["HX-Redirect"] = "/zakupy"
    return resp
