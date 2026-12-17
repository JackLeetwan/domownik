"""Bank statement import: parsing an mBank-like CSV, proposals (dup / task / income / rule / bank category),
booking, learning rules and never offering a line twice."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select

from domownik import bankimport
from domownik.models import (
    BankLine,
    BankRule,
    BudgetCategory,
    Completion,
    Item,
    RecurringIncome,
    Task,
    Transaction,
)

MBANK = """mBank S.A. Bankowość Detaliczna;
Lista operacji;

#Za okres:;01.11.2026;30.11.2026;
#Waluta;#Wpływy;#Wydatki;
PLN;12 000,00;-3 000,00;

#Data operacji;#Opis operacji;#Rachunek;#Kategoria;#Kwota;
2026-11-03;"ZAKUP PRZY UŻYCIU KARTY BIEDRONKA 1234 WARSZAWA";"eKonto 1111";"Żywność i chemia domowa";-54,90 PLN;
2026-11-03;"ZAKUP PRZY UŻYCIU KARTY BIEDRONKA 1234 WARSZAWA";"eKonto 1111";"Żywność i chemia domowa";-54,90 PLN;
2026-11-10;"PRZELEW WYCHODZĄCY LEASING RATA 3";"eKonto 1111";"Opłaty";-1 250,00 PLN;
2026-11-10;"PRZELEW PRZYCHODZĄCY WYNAGRODZENIE";"eKonto 1111";"Wpływy";8 000,00 PLN;
2026-11-12;"ZAKUP PRZY UŻYCIU KARTY APTEKA POD LIPAMI";"eKonto 1111";"Zdrowie i uroda";-32,10 PLN;
2026-11-13;"PRZELEW WŁASNY NA OSZCZĘDNOŚCI";"eKonto 1111";"Przelew własny";-500,00 PLN;
2026-11-14;"ZAKUP PRZY UŻYCIU KARTY ORLEN 77";"eKonto 1111";"Paliwo";-250,00 PLN;
;;;#Saldo końcowe;10 000,00 PLN;
"""


def raw(text: str = MBANK) -> bytes:
    return text.encode("cp1250")


def test_parse_mbank_and_generic():
    lines = bankimport.parse_statement(raw())
    assert len(lines) == 7
    first = lines[0]
    assert first.booked_on == date(2026, 11, 3) and first.amount_gr == -5490
    assert "BIEDRONKA" in first.description and first.bank_category == "Żywność i chemia domowa"
    assert lines[0].ref != lines[1].ref  # two identical purchases are two lines
    assert lines[3].amount_gr == 800000
    generic = bankimport.parse_statement(b'Data,Opis,Kwota\n03.11.2026,Kawiarnia,"-12,50"\n')
    assert generic[0].amount_gr == -1250 and generic[0].booked_on == date(2026, 11, 3)
    with pytest.raises(bankimport.StatementError):
        bankimport.parse_statement(b"cos;innego\n1;2\n")


def test_pending_card_payment_is_the_same_line_once_settled():
    row = '2026-11-08;"PARKING  ZAKUP PRZY UŻYCIU KARTY W KRAJU {}";"eKonto 1111";"Parking";-7,00 PLN;'
    head = "#Data operacji;#Opis operacji;#Rachunek;#Kategoria;#Kwota;\n"
    pending = bankimport.parse_statement((head + row.format("transakcja nierozliczona")).encode())
    settled = bankimport.parse_statement((head + row.format("")).encode())
    assert pending[0].ref == settled[0].ref and "nierozliczona" not in pending[0].description


def test_amounts_and_merchant_key():
    assert bankimport.parse_amount("-1 234,56 PLN") == -123456
    assert bankimport.parse_amount("1.234,50") == 123450
    assert bankimport.parse_amount("12.5") == 1250
    assert bankimport.parse_amount("abc") is None
    assert bankimport.merchant_key("ZAKUP PRZY UŻYCIU KARTY BIEDRONKA 1234 WARSZAWA") == "biedronka warszawa"
    assert bankimport.merchant_key("Płatność BLIK · Allegro") == "allegro"
    assert bankimport.merchant_key("ZAKUP PRZY UŻYCIU KARTY EURO-NET 12 KRAKÓW") == "euro net"  # not "o net"
    assert bankimport.merchant_key("EUROCASH REPUBLIKA") == "eurocash republika"


def test_merchant_key_skips_the_banks_words():
    """mBank's own words never become the rule – "kraju" once sent every card payment to one category."""
    mk = bankimport.merchant_key
    assert mk("OSK 12 ZAKUP PRZY UŻYCIU KARTY W KRAJU") == "osk"
    assert mk("Orlen ZAKUP PRZY UŻYCIU KARTY W KRAJU") == "orlen"
    assert mk("Jumbo ZAKUP PRZY UŻYCIU KARTY ZA GRANICĄ") == "jumbo"
    assert mk("HBO Max ZAKUP PRZY UŻYCIU KARTY - INTERNET") == "hbo max"
    assert mk("OPTIDIET.PL BLIK ZAKUP E-COMMERCE") == "optidiet"
    assert mk("PLAY, F/50516244/11/26 PRZELEW WEWNĘTRZNY WYCHODZĄCY 7311402134") == "play"
    assert mk("ARTUR ., PRZELEW ŚRODKÓW . BLIK P2P-WYCHODZĄCY 6911602202") == "artur"
    assert mk("Amazon AMAZON.PL BLIK KOR. ZAKUPU E-COMMERCE") == "amazon amazon"
    assert mk("12 ZAKUP PRZY UŻYCIU KARTY W KRAJU") == ""  # nothing left – no rule


@pytest.fixture
def setup(db):
    food = BudgetCategory(name="Jedzenie", kind="variable")
    health = BudgetCategory(name="Zdrowie", kind="variable")
    fuel = BudgetCategory(name="Paliwo", kind="variable")
    salary_cat = BudgetCategory(name="Pensja", kind="income")
    car = Item(name="Auto", kind="car")
    db.add_all([food, health, fuel, salary_cat, car])
    db.commit()
    lease = Task(
        item_id=car.id,
        title="Leasing – rata",
        category="payment",
        recurrence={"mode": "interval", "every": 1, "unit": "month", "anchor": "due"},
        next_due_date=date(2026, 11, 10),
        lead_days=3,
        amount_gr=125000,
        direction="expense",
    )
    salary = RecurringIncome(
        name="Pensja Jana", amount_gr=800000, day=10, starts_on=date(2026, 1, 1), budget_category_id=salary_cat.id
    )
    # the first Biedronka was entered by hand already
    manual = Transaction(booked_on=date(2026, 11, 3), amount_gr=-5490, budget_category_id=food.id, note="zakupy")
    db.add_all([lease, salary, manual, BankRule(pattern="apteka", budget_category_id=health.id)])
    db.commit()
    return {"food": food, "health": health, "fuel": fuel, "lease": lease, "salary": salary, "manual": manual}


def test_task_ticked_by_hand_with_the_planned_amount_is_the_same_payment(db, setup):
    from domownik.services import complete_task

    lease = setup["lease"]
    complete_task(db, lease, user=None, done_on=date(2026, 11, 12), amount_gr=125000, km=None, vendor=None, notes=None)
    db.commit()
    paid = db.scalar(select(Transaction).where(Transaction.completion_id.is_not(None)))
    head = "#Data operacji;#Opis operacji;#Rachunek;#Kategoria;#Kwota;\n"
    lines = bankimport.parse_statement((head + '2026-11-10;"PRZELEW RATA";"eKonto 1";"Opłaty";-1 249,60 PLN;').encode())
    pv = bankimport.propose(db, lines, date(2026, 11, 20))
    assert [p.choice for p in pv.proposals] == [f"dup:{paid.id}"]
    bankimport.book(db, [(lines[0], f"dup:{paid.id}", False)], user=None, today=date(2026, 11, 20))
    db.refresh(paid)
    assert paid.amount_gr == -124960 and paid.completion.actual_amount_gr == 124960
    assert db.scalar(select(func.count()).select_from(Transaction)) == 2  # the manual one + this payment


def test_proposals(db, setup):
    pv = bankimport.propose(db, bankimport.parse_statement(raw()), date(2026, 11, 20))
    by_desc = [(p.line.description, p.choice) for p in pv.proposals]
    choices = [c for _, c in by_desc]
    assert choices[0] == f"dup:{setup['manual'].id}"
    assert choices[1] != choices[0]  # the 2nd identical purchase is not the same dup again
    assert f"task:{setup['lease'].id}" in choices
    assert f"inc:{setup['salary'].id}" in choices
    apteka = next(p for p in pv.proposals if "APTEKA" in p.line.description)
    assert apteka.choice == f"cat:{setup['health'].id}" and apteka.learned
    own = next(p for p in pv.proposals if "WŁASNY" in p.line.description)
    assert own.choice == "skip"
    orlen = next(p for p in pv.proposals if "ORLEN" in p.line.description)
    assert orlen.choice == f"cat:{setup['fuel'].id}"  # the bank's category "Paliwo" names ours


def test_preview_and_save(auth_client, db, setup):
    page = auth_client.post("/budzet/import", files={"file": ("historia.csv", raw(), "text/csv")})
    assert page.status_code == 200 and "Zapisz w budżecie" in page.text and "Leasing – rata" in page.text
    lines = bankimport.parse_statement(raw())
    pv = bankimport.propose(db, lines, date(2026, 11, 20))
    form = {"remember": "1"}
    for i, p in enumerate(pv.proposals):
        ln = p.line
        choice = p.choice
        if "BIEDRONKA" in ln.description and choice == "skip":
            choice = f"cat:{setup['food'].id}"  # picked by hand → learned
        form |= {
            f"ref_{i}": ln.ref,
            f"d_{i}": ln.booked_on.isoformat(),
            f"a_{i}": str(ln.amount_gr),
            f"t_{i}": ln.description,
            f"p_{i}": p.choice,
            f"c_{i}": choice,
        } | ({f"r_{i}": "1"} if p.learned else {})
    r = auth_client.post("/budzet/import/zapisz", data=form)
    assert r.status_code == 200 and "Zaimportowano" in r.text

    db.expire_all()
    lease = db.get(Task, setup["lease"].id)
    assert lease.next_due_date == date(2026, 12, 10)
    comp = db.scalar(select(Completion).where(Completion.task_id == lease.id))
    assert comp.actual_amount_gr == 125000 and comp.done_on == date(2026, 11, 10)
    assert db.scalar(select(Transaction).where(Transaction.income_id == setup["salary"].id)).amount_gr == 800000
    food_tx = db.scalars(select(Transaction).where(Transaction.budget_category_id == setup["food"].id)).all()
    assert len(food_tx) == 2  # the hand-entered one + the second purchase, not three
    assert (
        db.scalar(select(BankRule).where(BankRule.pattern == "biedronka warszawa")).budget_category_id
        == setup["food"].id
    )
    assert db.scalar(select(func.count(BankLine.ref))) == 7

    # the same file again: nothing new
    again = auth_client.post("/budzet/import", files={"file": ("historia.csv", raw(), "text/csv")})
    assert "Nic nowego" in again.text


def test_bad_file_and_rules_page(auth_client, db, setup):
    r = auth_client.post("/budzet/import", files={"file": ("x.csv", b"nic tu nie ma", "text/csv")})
    assert r.status_code == 200 and "nagłówka" in r.text
    page = auth_client.get("/budzet/import").text
    assert "apteka" in page
    rule = db.scalar(select(BankRule))
    auth_client.post(f"/budzet/import/reguly/{rule.id}/usun")
    db.expire_all()
    assert db.scalar(select(func.count(BankRule.id))) == 0
    assert "Import z banku" in auth_client.get("/budzet").text


def test_migration_0025(tmp_path):
    import sqlalchemy as sa
    from alembic import command

    from domownik import cli
    from domownik.db import make_engine

    eng = make_engine(f"sqlite:///{tmp_path / 'm.sqlite'}")
    cfg = cli.alembic_config()
    with eng.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        with conn.begin():
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            assert "item_id" in {r[1] for r in conn.execute(sa.text('PRAGMA table_info("recurring_income")'))}
            command.downgrade(cfg, "8f2d6a4c0e93")
            assert "item_id" not in {r[1] for r in conn.execute(sa.text('PRAGMA table_info("recurring_income")'))}
            command.upgrade(cfg, "head")


def test_card_purchase_is_not_a_bill(db):
    """Fuel for exactly the amount of some payment is not that payment – a card purchase needs a common word."""
    item = Item(name="Dom", kind="house")
    food = BudgetCategory(name="Jedzenie", kind="variable")
    db.add_all([item, food])
    db.commit()
    db.add(
        Task(
            item_id=item.id,
            title="Zajęcia sportowe",
            category="payment",
            recurrence={"mode": "once"},
            next_due_date=date(2026, 11, 10),
            amount_gr=26000,
        )
    )
    db.commit()
    text = (
        "#Data operacji;#Opis operacji;#Kategoria;#Kwota;\n"
        '2026-11-09;"ZAKUP PRZY UŻYCIU KARTY ORLEN 12";"Paliwo";-260,00;\n'
        '2026-11-09;"ZAKUP PRZY UŻYCIU KARTY LIDL";"Żywność i chemia domowa";-40,00;\n'
    )
    pv = bankimport.propose(db, bankimport.parse_statement(text.encode()), date(2026, 11, 20))
    assert pv.proposals[0].choice == "skip"
    assert pv.proposals[1].choice == f"cat:{food.id}"  # mBank's "Żywność…" → our "Jedzenie"


def test_stale_preview_does_not_pay_twice(db, setup, user):
    """Ticked off by hand / income confirmed between preview and save: no second payment, no overwrite."""
    from domownik import budget
    from domownik.services import complete_task

    lines = bankimport.parse_statement(raw())
    pv = bankimport.propose(db, lines, date(2026, 11, 20))
    lease, salary = setup["lease"], setup["salary"]
    complete_task(db, lease, user=user, done_on=date(2026, 11, 9), amount_gr=125000, km=None, vendor=None, notes=None)
    budget.confirm_income(db, salary, 2026, 11, amount_gr=790000, today=date(2026, 11, 20), user_id=user.id)
    db.commit()
    chosen = [(p.line, p.choice, False) for p in pv.proposals if p.choice.startswith(("task:", "inc:"))]
    res = bankimport.book(db, chosen, user=user, today=date(2026, 11, 20))
    db.expire_all()
    assert db.get(Task, lease.id).next_due_date == date(2026, 12, 10)  # one cycle, not two
    assert db.scalar(select(func.count(Completion.id)).where(Completion.task_id == lease.id)) == 1
    inc_tx = db.scalars(select(Transaction).where(Transaction.income_id == salary.id)).all()
    assert len(inc_tx) == 1 and inc_tx[0].amount_gr == 790000  # linked, the hand-typed amount kept
    assert res.paid == 0 and res.linked == 1


def test_big_statement_saves(auth_client, db, setup):
    """~1400 form fields (200 lines) – more than Starlette's default 1000."""
    form = {}
    for i in range(200):
        form |= {
            f"ref_{i}": f"r{i:038d}",
            f"d_{i}": "2026-11-05",
            f"a_{i}": "-1000",
            f"t_{i}": f"Zakup {i}",
            f"p_{i}": "skip",
            f"c_{i}": "skip",
            f"r_{i}": "0",
        }
    r = auth_client.post("/budzet/import/zapisz", data=form)
    assert r.status_code == 200 and db.scalar(select(func.count(BankLine.ref))) == 200


SGB = "70866900013010010059920001"


def test_payee_of_earlier_payments_pays_the_instalment_a_month_ahead(db, user):
    """The mortgage taken on the 1st is sent ~2 weeks before the due date (end of the month) to the same account:
    the transfer pays the instalment; a small transfer to that account or a stranger's of that amount does not."""
    from domownik.services import complete_task

    loans = Item(name="Finanse", kind="group")
    credit = BudgetCategory(name="Kredyt i raty", kind="fixed")
    db.add_all([loans, credit])
    db.commit()
    task = Task(
        item_id=loans.id,
        title="Kredyt SGB – rata",
        category="payment",
        recurrence={"mode": "monthly", "day": 31},
        next_due_date=date(2026, 11, 30),
        amount_gr=683600,
        direction="expense",
        budget_category_id=credit.id,
    )
    db.add(task)
    db.commit()
    head = "#Data operacji;#Opis operacji;#Rachunek;#Kategoria;#Kwota;\n"
    wire = f'"PAULINA LITKOWSKA, WYPŁATA PRZELEW ZEWNĘTRZNY WYCHODZĄCY {SGB}";"eKonto 1";"Dom - inne"'
    # November: no payee known yet – 11 days early is outside the plain window, picked by hand
    nov = bankimport.parse_statement((head + f"2026-11-19;{wire};-6 720,00 PLN;").encode())
    assert bankimport.propose(db, nov, date(2026, 11, 20)).proposals[0].choice != f"task:{task.id}"
    complete_task(db, task, user=user, done_on=date(2026, 11, 19), amount_gr=672000, km=None, vendor=None, notes=None)
    paid = db.scalar(select(Transaction).where(Transaction.task_id == task.id))
    db.add(
        BankLine(
            ref=nov[0].ref,
            booked_on=nov[0].booked_on,
            amount_gr=-672000,
            description=nov[0].description,
            transaction_id=paid.id,
        )
    )
    db.commit()
    assert task.next_due_date == date(2026, 12, 31)

    dec = bankimport.parse_statement(
        (
            head
            + f'2026-12-03;"PAULINA LITKOWSKA, WYMIANA OLEJU PRZELEW ZEWNĘTRZNY WYCHODZĄCY {SGB}";"eKonto 1";"Auto";-700,00 PLN;\n'
            + '2026-12-10;"JAN KOWALSKI, ZA SAMOCHÓD PRZELEW ZEWNĘTRZNY WYCHODZĄCY 11114020040000380282601661";"eKonto 1";"Inne";-6 730,00 PLN;\n'
            + f"2026-12-17;{wire};-6 730,00 PLN;\n"
        ).encode()
    )
    pv = bankimport.propose(db, dec, date(2026, 12, 17))
    assert [p.choice == f"task:{task.id}" for p in pv.proposals] == [False, False, True]
    sgb = pv.proposals[2]
    res = bankimport.book(db, [(sgb.line, sgb.choice, False)], user=user, today=date(2026, 12, 17))
    db.expire_all()
    assert res.paid == 1 and db.get(Task, task.id).next_due_date == date(2027, 1, 31)
    tx = db.scalar(
        select(Transaction)
        .join(BankLine, BankLine.transaction_id == Transaction.id)
        .where(BankLine.ref == sgb.line.ref)
    )
    assert tx.task_id == task.id and tx.amount_gr == -673000 and tx.budget_category_id == credit.id
    # saved again from a stale preview: the task has moved on – not paid twice
    again = bankimport.parse_statement((head + f"2026-12-18;{wire};-6 730,00 PLN;").encode())
    res = bankimport.book(db, [(again[0], f"task:{task.id}", False)], user=user, today=date(2026, 12, 18))
    assert res.paid == 0 and db.get(Task, task.id).next_due_date == date(2027, 1, 31)
