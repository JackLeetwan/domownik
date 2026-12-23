from sqlalchemy import select

from domownik.config import today
from domownik.models import ShoppingBasket, ShoppingItem, Transaction

HX = {"HX-Request": "true", "HX-Target": "shopping-list"}


def _items(db):
    db.expire_all()
    return {s.name: s for s in db.scalars(select(ShoppingItem))}


def test_add_parses_dedups_and_sections(auth_client, db):
    r = auth_client.post("/zakupy", data={"text": "2 mleko, chleb, papier ścierny 2000"}, headers=HX)
    assert r.status_code == 200 and 'id="shopping-list"' in r.text
    items = _items(db)
    assert items["Mleko"].qty == "2" and items["Mleko"].section == "nabial"
    assert items["Chleb"].section == "pieczywo" and items["Papier ścierny 2000"].section == "budowlane"
    # adding again does not duplicate, updates the quantity
    auth_client.post("/zakupy", data={"text": "mleko x3"}, headers=HX)
    items = _items(db)
    assert len(items) == 3 and items["Mleko"].qty == "×3"


def test_add_with_qty_field(auth_client, db):
    page = auth_client.get("/zakupy").text
    assert 'name="qty" class="shop-add-qty"' in page
    auth_client.post("/zakupy", data={"text": "mąka", "qty": "1 kg"}, headers=HX)
    # the field fills only entries without their own quantity
    auth_client.post("/zakupy", data={"text": "3 jajka, cukier", "qty": "2"}, headers=HX)
    items = _items(db)
    assert items["Mąka"].qty == "1 kg" and items["Cukier"].qty == "2"
    assert next(s for n, s in items.items() if n.lower().startswith("jaj")).qty == "3"
    # an item already on the list takes the new quantity
    auth_client.post("/zakupy", data={"text": "mąka", "qty": "2 kg"}, headers=HX)
    assert _items(db)["Mąka"].qty == "2 kg"


def test_qty_in_the_row(auth_client, db):
    auth_client.post("/zakupy", data={"text": "kołdra", "note": "180x200"}, headers=HX)
    s = _items(db)["Kołdra"]
    r = auth_client.post(f"/zakupy/{s.id}/qty", data={"qty": " 2 "}, headers=HX)
    assert r.status_code == 200 and f'hx-post="/zakupy/{s.id}/qty"' in r.text and 'value="2"' in r.text
    s = _items(db)["Kołdra"]
    assert s.qty == "2" and s.note == "180x200"  # only the quantity changes
    auth_client.post(f"/zakupy/{s.id}/qty", data={"qty": ""}, headers=HX)
    assert _items(db)["Kołdra"].qty is None


def test_dashboard_card_and_redirect(auth_client, db):
    auth_client.post("/setup/zones")
    r = auth_client.post("/zakupy?next=/", data={"text": "masło"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    page = auth_client.get("/").text
    assert "🛒 Zakupy" in page and "Masło" in page
    r = auth_client.post("/zakupy?next=//evil.example", data={"text": "x"}, follow_redirects=False)
    assert r.headers["location"] == "/zakupy"


def test_cart_finish_and_budget(auth_client, db):
    auth_client.post("/zakupy", data={"text": "mleko, chleb, ser"}, headers=HX)
    items = _items(db)
    auth_client.post(f"/zakupy/{items['Mleko'].id}/check", headers=HX)
    auth_client.post(f"/zakupy/{items['Chleb'].id}/check", headers=HX)
    page = auth_client.get("/zakupy").text
    assert "W koszyku" in page and "Zakończ zakupy" in page
    auth_client.post("/zakupy/zakoncz", data={"amount": "45,90", "shop": "Biedronka"})
    items = _items(db)
    assert items["Mleko"].bought_on == today() and items["Chleb"].bought_on == today()
    assert items["Ser"].bought_on is None
    tr = db.scalar(select(Transaction))
    assert tr.amount_gr == -4590 and "Biedronka" in tr.note and tr.budget_category_id
    # bought items stay as suggestions and keep their section next time
    page = auth_client.get("/zakupy").text
    assert '<option value="Mleko">' in page
    auth_client.post("/zakupy", data={"text": "mleko"}, headers=HX)
    assert len([s for s in db.scalars(select(ShoppingItem)) if s.name == "Mleko"]) == 2


def test_section_memory_edit_delete(auth_client, db):
    auth_client.post("/zakupy", data={"text": "serwetki"}, headers=HX)
    s = _items(db)["Serwetki"]
    assert s.section == "inne"
    auth_client.post(
        f"/zakupy/{s.id}/edit",
        data={"name": "Serwetki", "qty": "1 op.", "section": "chemia", "note": "białe"},
        headers=HX,
    )
    s = _items(db)["Serwetki"]
    assert (s.qty, s.section, s.note) == ("1 op.", "chemia", "białe")
    auth_client.post(f"/zakupy/{s.id}/check", headers=HX)
    auth_client.post("/zakupy/zakoncz", data={})
    assert db.scalar(select(Transaction)) is None  # no amount → no transaction
    auth_client.post("/zakupy", data={"text": "serwetki"}, headers=HX)
    db.expire_all()
    new = next(x for x in db.scalars(select(ShoppingItem)) if x.bought_on is None)
    assert new.id != s.id
    assert new.section == "chemia"  # remembered
    auth_client.post(f"/zakupy/{new.id}/delete", headers=HX)
    db.expire_all()
    assert [x for x in db.scalars(select(ShoppingItem)) if x.bought_on is None] == []


def test_list_fragment(auth_client):
    r = auth_client.get("/zakupy/lista")
    assert r.status_code == 200 and "Lista jest pusta" in r.text and "<html" not in r.text


def test_finish_with_wrong_amount_is_a_message_not_a_500(auth_client, db):
    auth_client.post("/zakupy", data={"text": "mleko"}, headers=HX)
    auth_client.post(f"/zakupy/{_items(db)['Mleko'].id}/check", headers=HX)
    for bad in ("test", "nan", "1e999", "12,3,4"):
        r = auth_client.post("/zakupy/zakoncz", data={"amount": bad, "shop": "x"}, headers={"HX-Request": "true"})
        assert r.status_code == 400 and "Nieprawidłowa kwota" in r.text and r.headers["HX-Reswap"] == "none"
    # nothing happened: the cart is still there, no transaction
    assert _items(db)["Mleko"].bought_on is None
    assert db.scalar(select(Transaction)) is None
    # without htmx: an error page, not a crash
    r = auth_client.post("/zakupy/zakoncz", data={"amount": "test"})
    assert r.status_code == 400 and "Nieprawidłowa kwota" in r.text
    # the amount fields tell the browser what a valid amount is
    assert 'pattern="[0-9 ]*([.,][0-9]{1,2})?"' in auth_client.get("/zakupy").text


def test_remove_from_list_with_undo(auth_client, db):
    auth_client.post("/zakupy", data={"text": "2 jajka"}, headers=HX)
    s = _items(db)["Jajka"]
    sid, section = s.id, s.section
    page = auth_client.get("/zakupy").text
    assert f'hx-post="/zakupy/{sid}/delete"' in page and 'class="shop-del"' in page
    r = auth_client.post(f"/zakupy/{sid}/delete", headers=HX)
    assert r.status_code == 200 and "Usunięto „Jajka”" in r.text and 'hx-post="/zakupy/przywroc"' in r.text
    assert "Jajka" not in _items(db)
    # undo brings it back with quantity and section
    r = auth_client.post(
        "/zakupy/przywroc",
        data={"name": "Jajka", "qty": "2", "section": section, "item_id": "", "added_by_id": ""},
        headers=HX,
    )
    back = _items(db)["Jajka"]
    assert back.qty == "2" and back.section == section and back.bought_on is None
    # undo twice does not duplicate
    auth_client.post("/zakupy/przywroc", data={"name": "Jajka"}, headers=HX)
    assert len([x for x in db.scalars(select(ShoppingItem)) if x.name == "Jajka"]) == 1


def test_check_to_is_idempotent(auth_client, db):
    """Taps made offline are replayed with ?to= – sending the same state twice must not toggle back."""
    from domownik.models import ShoppingItem

    s = ShoppingItem(name="Mleko", section="nabial")
    db.add(s)
    db.commit()
    for _ in range(2):
        auth_client.post(f"/zakupy/{s.id}/check?to=1")
        db.refresh(s)
        assert s.checked_at is not None
    auth_client.post(f"/zakupy/{s.id}/check?to=0")
    db.refresh(s)
    assert s.checked_at is None
    auth_client.post(f"/zakupy/{s.id}/check")  # plain toggle still works
    db.refresh(s)
    assert s.checked_at is not None
    assert f"/zakupy/{s.id}/check?to=0" in auth_client.get("/zakupy").text


def test_polish_first_letter_dedups(auth_client, db):
    """SQLite's lower() is ASCII-only – 'Śmietana' and 'śmietana' must still be one row."""
    auth_client.post("/zakupy", data={"text": "śmietana"}, headers={"HX-Request": "true"})
    auth_client.post("/zakupy", data={"text": "Śmietana"}, headers={"HX-Request": "true"})
    assert len(db.scalars(select(ShoppingItem)).all()) == 1


def _baskets(db):
    db.expire_all()
    return {b.name: b for b in db.scalars(select(ShoppingBasket))}


def test_move_between_baskets(auth_client, db):
    auth_client.post("/zakupy", data={"text": "szampon, mleko"}, headers=HX)
    page = auth_client.get("/zakupy").text
    assert "data-grip" not in page and "Bez koszyka" not in page  # no baskets – the list as always
    for name in ("Rossmann", " Lidl ", "lidl"):
        r = auth_client.post("/zakupy/koszyki", data={"name": name}, headers=HX)
    shops = _baskets(db)
    assert set(shops) == {"Rossmann", "Lidl"} and "Bez koszyka" in r.text
    sid = _items(db)["Szampon"].id
    assert f'data-grip="{sid}"' in r.text
    rossmann, lidl = shops["Rossmann"].id, shops["Lidl"].id
    r = auth_client.post(f"/zakupy/{sid}/koszyk?to={rossmann}", headers=HX)
    assert r.status_code == 200 and f'data-basket="{rossmann}"' in r.text
    assert _items(db)["Szampon"].basket_id == rossmann
    auth_client.post(f"/zakupy/{sid}/koszyk?to={lidl}", headers=HX)
    assert _items(db)["Szampon"].basket_id == lidl
    auth_client.post(f"/zakupy/{sid}/koszyk?to=0", headers=HX)
    assert _items(db)["Szampon"].basket_id is None
    # without dragging: the field in the form; a form without the field leaves the basket alone
    auth_client.post(f"/zakupy/{sid}/edit", data={"name": "Szampon", "basket": str(lidl)}, headers=HX)
    auth_client.post(f"/zakupy/{sid}/edit", data={"name": "Szampon"}, headers=HX)
    assert _items(db)["Szampon"].basket_id == lidl
    # removing the basket keeps the position; a late move into it (offline queue) = no basket
    r = auth_client.post(f"/zakupy/koszyki/{lidl}/delete", headers=HX)
    assert "Szampon" in r.text and _items(db)["Szampon"].basket_id is None
    r = auth_client.post(f"/zakupy/{sid}/koszyk?to={lidl}", headers=HX)
    assert r.status_code == 200 and _items(db)["Szampon"].basket_id is None


def test_basket_goes_when_its_shopping_is_done(auth_client, db):
    auth_client.post("/zakupy", data={"text": "szampon, mydło, mleko"}, headers=HX)
    for name in ("Rossmann", "Lidl"):
        auth_client.post("/zakupy/koszyki", data={"name": name}, headers=HX)
    rossmann = _baskets(db)["Rossmann"].id
    ids = {n: s.id for n, s in _items(db).items()}
    for n in ("Szampon", "Mydło"):
        auth_client.post(f"/zakupy/{ids[n]}/koszyk?to={rossmann}", headers=HX)
    r = auth_client.post(f"/zakupy/{ids['Szampon']}/check?to=1", headers=HX)
    assert 'name="shop" value="Rossmann"' in r.text  # the shop of the receipt is known
    auth_client.post("/zakupy/zakoncz", data={})
    assert set(_baskets(db)) == {"Rossmann", "Lidl"}  # soap is still to buy there
    auth_client.post(f"/zakupy/{ids['Mydło']}/check?to=1", headers=HX)
    auth_client.post("/zakupy/zakoncz", data={})
    assert set(_baskets(db)) == {"Lidl"}  # not started yet – stays
    assert _items(db)["Mydło"].bought_on == today() and _items(db)["Mleko"].bought_on is None


def test_undo_returns_to_the_basket(auth_client, db):
    auth_client.post("/zakupy", data={"text": "mleko"}, headers=HX)
    auth_client.post("/zakupy/koszyki", data={"name": "Lidl"}, headers=HX)
    bid, sid = _baskets(db)["Lidl"].id, _items(db)["Mleko"].id
    auth_client.post(f"/zakupy/{sid}/koszyk?to={bid}", headers=HX)
    r = auth_client.post(f"/zakupy/{sid}/delete", headers=HX)
    assert f'name="basket_id" value="{bid}"' in r.text
    auth_client.post("/zakupy/przywroc", data={"name": "Mleko", "basket_id": str(bid)}, headers=HX)
    assert _items(db)["Mleko"].basket_id == bid
