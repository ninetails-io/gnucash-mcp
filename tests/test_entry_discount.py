"""Line discounts, written by the server.

Before this, ``i_discount_num`` was hardcoded to 0 and ``i_disc_type``
/ ``i_disc_how`` to gncEntryCreate's defaults: the read and posting
paths understood a discounted line (``_entry_line_values``,
``_entry_math``), the oracle corpus was full of them, and nothing the
server could write ever had one. The only way to discount an invoice
was to open GnuCash desktop and set the cell by hand.

Two halves, as ``test_entry_math_desktop.py`` has:

* behaviour and guards, on a book in a tmpdir — runs everywhere;
* a live oracle: lines written through ``add_invoice_entry``, totalled
  by GnuCash's own engine, whenever ``gnucash-cli`` is on the machine.
  The recorded corpus proves the server READS a discounted row the way
  the engine does; this proves the row the server WRITES is one the
  engine reads back the same way.
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from gnucash_mcp.book import GnuCashBook
from gnucash_mcp.book import _entry_math as em

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
import desktop_totals  # noqa: E402


def _tax_account(gb):
    gb.create_account(
        name="HST Payable", account_type="LIABILITY", parent="Liabilities",
    )
    return "Liabilities:HST Payable"


def _entry_row(book_path):
    """The one ``entries`` row in the book, as the columns hold it.

    Raw SQL on purpose: piecash's ORM folds ``i_discount_num`` /
    ``i_discount_denom`` into a single hybrid, and these assertions
    are about what reaches the columns GnuCash reads.
    """
    import sqlite3

    con = sqlite3.connect(str(book_path))
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT i_discount_num, i_discount_denom, i_disc_type, "
        "i_disc_how FROM entries"
    ).fetchall()
    con.close()
    assert len(rows) == 1
    return rows[0]


class TestDiscountRoundTrip:
    """What goes in the column, and what comes back out."""

    def _invoice(self, business_book):
        gb = GnuCashBook(str(business_book))
        gb.create_customer(name="Enso Connect")
        gb.create_invoice(customer_id="000001")
        return gb

    def test_percent_discount_stored_as_gnucash_stores_it(
        self, business_book,
    ):
        gb = self._invoice(business_book)
        result = gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting", quantity="1", price="1000",
            discount="10", discount_type="percent",
        )
        assert result["discount"] == "10"
        assert result["discount_type"] == "percent"
        assert result["discount_how"] == "pretax"
        row = _entry_row(business_book)
        assert Fraction(row["i_discount_num"], row["i_discount_denom"]) == 10
        assert row["i_disc_type"] == em.AMT_PERCENT
        assert row["i_disc_how"] == em.DISC_PRETAX

    def test_value_discount_keeps_its_cents(self, business_book):
        gb = self._invoice(business_book)
        gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting", quantity="1", price="13330",
            discount="615.38", discount_type="value",
        )
        row = _entry_row(business_book)
        assert (row["i_discount_num"], row["i_discount_denom"]) == (61538, 100)
        assert row["i_disc_type"] == em.AMT_VALUE

    @pytest.mark.parametrize("how,stored", [
        ("pretax", em.DISC_PRETAX),
        ("sametime", em.DISC_SAMETIME),
        ("posttax", em.DISC_POSTTAX),
    ])
    def test_every_discount_how_reaches_the_column(
        self, business_book, how, stored,
    ):
        gb = self._invoice(business_book)
        gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting", quantity="1", price="100",
            discount="5", discount_type="percent", discount_how=how,
        )
        assert _entry_row(business_book)["i_disc_how"] == stored

    def test_undiscounted_line_is_byte_identical_to_before(
        self, business_book,
    ):
        """The defaults this change had to leave alone: gncEntryCreate
        writes PERCENT/PRETAX on a line nobody discounted."""
        gb = self._invoice(business_book)
        result = gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting", quantity="1", price="100",
        )
        assert "discount" not in result
        assert "discount_type" not in result
        row = _entry_row(business_book)
        assert (row["i_discount_num"], row["i_discount_denom"]) == (0, 1)
        assert (row["i_disc_type"], row["i_disc_how"]) == ("PERCENT", "PRETAX")

    def test_a_zero_discount_reports_as_no_discount(
        self, business_book,
    ):
        """A no-op, and get_document gates its discount keys on a
        non-zero amount — so the write must echo the same thing, or
        the two surfaces disagree about the same line."""
        gb = self._invoice(business_book)
        result = gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting", quantity="1", price="100",
            discount="0", discount_type="percent",
        )
        assert "discount" not in result
        assert "discount" not in gb.get_invoice("000001")["entries"][0]

    def test_get_document_reads_back_what_was_written(
        self, business_book,
    ):
        gb = self._invoice(business_book)
        gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting", quantity="1", price="1000",
            discount="12.5", discount_type="percent",
            discount_how="sametime",
        )
        entry = gb.get_invoice("000001")["entries"][0]
        assert entry["discount"] == "12.5"
        assert entry["discount_type"] == "percent"
        assert entry["discount_how"] == "sametime"
        # ``total`` stays the gross, as it does for a desktop-written
        # discount — the document total is where the discount lands.
        assert Decimal(entry["total"]) == Decimal("1000")


class TestDiscountReachesTheTotal:
    """The point of the whole exercise: a posted invoice that is
    smaller by the discount."""

    def test_untaxed_percent_discount(self, business_book):
        gb = GnuCashBook(str(business_book))
        gb.create_customer(name="Acme Corp")
        gb.create_invoice(customer_id="000001")
        gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting", quantity="1", price="1000",
            discount="10", discount_type="percent",
        )
        result = gb.post_invoice(
            invoice_id="000001",
            post_account="Assets:Accounts Receivable",
            post_date="2026-12-15",
        )
        assert Decimal(result["total"]) == Decimal("900.00")

    def test_pretax_value_discount_under_sales_tax(self, business_book):
        """The shape of James's Enso invoice: a month's consulting,
        one day taken off before tax, HST on what is left — which is
        what a value discount PRETAX means and why it is the default
        ``discount_how``."""
        gb = GnuCashBook(str(business_book))
        hst = _tax_account(gb)
        gb.create_taxtable(
            name="HST 13%",
            entries=[{"type": "percentage", "amount": "13",
                      "account": hst}],
        )
        gb.create_customer(name="Enso Connect")
        gb.create_invoice(customer_id="000001")
        gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting Services", quantity="1",
            price="13330.00", taxtable="HST 13%",
            discount="615.38", discount_type="value",
        )
        result = gb.post_invoice(
            invoice_id="000001",
            post_account="Assets:Accounts Receivable",
            post_date="2026-12-15",
        )
        # 13330.00 - 615.38 = 12714.62 net; 13% of that is 1652.9006,
        # 1652.90 rounded; 14367.52 total.
        assert Decimal(result["total"]) == Decimal("14367.52")
        splits = {}
        txn = gb.get_transaction(result["transaction_guid"])
        for split in txn["splits"]:
            splits[split["account"]] = Decimal(split["value"])
        assert splits["Income:Sales"] == Decimal("-12714.62")
        assert splits["Liabilities:HST Payable"] == Decimal("-1652.90")
        assert splits["Assets:Accounts Receivable"] == Decimal("14367.52")

    def test_sametime_taxes_the_undiscounted_line(self, business_book):
        """SAMETIME is the reason ``discount_how`` is exposed at all:
        same line, same discount, tax on the full price."""
        gb = GnuCashBook(str(business_book))
        hst = _tax_account(gb)
        gb.create_taxtable(
            name="HST 13%",
            entries=[{"type": "percentage", "amount": "13",
                      "account": hst}],
        )
        gb.create_customer(name="Acme Corp")
        gb.create_invoice(customer_id="000001")
        gb.add_invoice_entry(
            invoice_id="000001", account="Income:Sales",
            description="Consulting", quantity="1", price="1000",
            taxtable="HST 13%", discount="100",
            discount_type="value", discount_how="sametime",
        )
        result = gb.post_invoice(
            invoice_id="000001",
            post_account="Assets:Accounts Receivable",
            post_date="2026-12-15",
        )
        # Net 900, but tax is 13% of 1000 = 130, not of 900.
        assert Decimal(result["total"]) == Decimal("1030.00")


class TestDiscountGuards:
    """Every way a discount can be asked for wrongly, refused in
    words that say what to pass instead."""

    def _invoice(self, business_book):
        gb = GnuCashBook(str(business_book))
        gb.create_customer(name="Acme Corp")
        gb.create_invoice(customer_id="000001")
        return gb

    def test_discount_without_type_is_refused(self, business_book):
        """'10' is 10% or 10.00 depending on a word the caller did not
        say. Guessing is a two-orders-of-magnitude error on a real
        invoice."""
        gb = self._invoice(business_book)
        with pytest.raises(ValueError, match="discount needs discount_type"):
            gb.add_invoice_entry(
                invoice_id="000001", account="Income:Sales",
                description="Consulting", quantity="1", price="1000",
                discount="10",
            )

    def test_type_without_amount_is_refused(self, business_book):
        gb = self._invoice(business_book)
        with pytest.raises(ValueError, match="discount_type without discount"):
            gb.add_invoice_entry(
                invoice_id="000001", account="Income:Sales",
                description="Consulting", quantity="1", price="1000",
                discount_type="percent",
            )

    def test_how_without_amount_is_refused(self, business_book):
        gb = self._invoice(business_book)
        with pytest.raises(ValueError, match="discount_how.*without discount"):
            gb.add_invoice_entry(
                invoice_id="000001", account="Income:Sales",
                description="Consulting", quantity="1", price="1000",
                discount_how="posttax",
            )

    @pytest.mark.parametrize("kwargs,pattern", [
        ({"discount": "10", "discount_type": "pct"},
         "discount_type must be"),
        ({"discount": "10", "discount_type": "percent",
          "discount_how": "later"}, "discount_how must be"),
        ({"discount": "-5", "discount_type": "value"},
         "cannot be negative"),
        ({"discount": "615.38", "discount_type": "percent"},
         "drives the line past zero"),
    ])
    def test_nonsense_values_are_refused(
        self, business_book, kwargs, pattern,
    ):
        gb = self._invoice(business_book)
        with pytest.raises(ValueError, match=pattern):
            gb.add_invoice_entry(
                invoice_id="000001", account="Income:Sales",
                description="Consulting", quantity="1", price="1000",
                **kwargs,
            )

    def test_bill_side_has_nowhere_to_put_it(self, business_book):
        """GnuCash's entries table has no ``b_discount`` column — the
        bill ledger has no discount cell either. Refuse, rather than
        write a discount the bill's own math will never read."""
        gb = GnuCashBook(str(business_book))
        gb.create_vendor(name="Supplier")
        gb.create_bill(vendor_id="000001")
        with pytest.raises(ValueError, match="cannot carry a discount"):
            gb._add_entry(
                owner_type=4, doc_id="000001",
                account="Expenses:Services", description="Parts",
                quantity="1", price="100", discount="10",
                discount_type="percent",
            )

    def test_vendor_credit_note_is_refused_in_its_own_words(
        self, business_book,
    ):
        """It reaches the bill columns, so the refusal is the same —
        but a caller told "a bill line cannot..." about a credit note
        would go looking for a bill."""
        gb = GnuCashBook(str(business_book))
        gb.create_vendor(name="Supplier")
        gb.create_credit_note(owner_id="000001", owner_type="vendor")
        with pytest.raises(
            ValueError, match="vendor credit note cannot carry",
        ):
            gb.add_credit_note_entry(
                credit_note_id="000001", owner_type="vendor",
                account="Expenses:Services", description="Refund",
                quantity="1", price="100", discount="10",
                discount_type="percent",
            )

    def test_value_discount_on_a_credit_note_warns(self, business_book):
        """GnuCash subtracts the stored positive discount from an
        already-negative pretax, so a 'value' discount makes a credit
        note BIGGER. Recorded behaviour, not a guess — the oracle
        corpus holds credit notes with value discounts. Writing it is
        allowed (parity), announcing it is mandatory."""
        gb = GnuCashBook(str(business_book))
        gb.create_customer(name="Acme Corp")
        gb.create_credit_note(owner_id="000001", owner_type="customer")
        result = gb.add_credit_note_entry(
            credit_note_id="000001", owner_type="customer",
            account="Income:Sales", description="Refund",
            quantity="1", price="100", discount="10",
            discount_type="value",
        )
        assert "INCREASES it by 10" in result["warning"]

    def test_percent_discount_on_a_credit_note_does_not_warn(
        self, business_book,
    ):
        gb = GnuCashBook(str(business_book))
        gb.create_customer(name="Acme Corp")
        gb.create_credit_note(owner_id="000001", owner_type="customer")
        result = gb.add_credit_note_entry(
            credit_note_id="000001", owner_type="customer",
            account="Income:Sales", description="Refund",
            quantity="1", price="100", discount="10",
            discount_type="percent",
        )
        assert "warning" not in result


class TestDiscountToolSurface:
    """``add_document_entry``'s own guard: a bill never reaches the
    book layer, because ``add_bill_entry`` has no discount parameter
    to refuse."""

    @pytest.fixture
    def entry_tool(self, business_book, monkeypatch):
        from gnucash_mcp import server as server_module

        monkeypatch.setenv("GNUCASH_BOOK_PATH", str(business_book))
        server_module._book = None
        server_module._reset_lazy_load_state()
        server_module._apply_module_filter("all")
        tool = server_module.mcp._tool_manager._tools[
            "add_document_entry"
        ].fn
        yield tool
        server_module._book = None
        server_module._reset_lazy_load_state()

    @pytest.mark.parametrize("document_type", ["bill", "voucher"])
    def test_discount_on_a_bill_or_voucher_is_refused(
        self, entry_tool, document_type,
    ):
        data = json.loads(entry_tool(
            document_type=document_type, id="000001",
            account="Expenses:Services", description="Parts",
            quantity="1", price="100", discount="10",
            discount_type="percent",
        ))
        assert data["error_type"] == "validation_error"
        assert "invoice-side only" in data["error"]

    @pytest.mark.parametrize("kwargs", [
        {"discount_type": "percent"},
        {"discount_how": "posttax"},
    ])
    def test_bare_discount_options_on_a_bill_are_refused(
        self, entry_tool, kwargs,
    ):
        """Not just the amount: a declared parameter that the dispatch
        would drop is the silent-kwarg-loss class."""
        data = json.loads(entry_tool(
            document_type="bill", id="000001",
            account="Expenses:Services", description="Parts",
            quantity="1", price="100", **kwargs,
        ))
        assert data["error_type"] == "validation_error"
        assert "invoice-side only" in data["error"]

    def test_invoice_discount_goes_through(self, entry_tool):
        from gnucash_mcp import server as server_module

        gb = server_module.get_book()
        gb.create_customer(name="Acme Corp")
        gb.create_invoice(customer_id="000001")
        result = json.loads(entry_tool(
            document_type="invoice", id="000001",
            account="Income:Sales", description="Consulting",
            quantity="1", price="1000", discount="10",
            discount_type="percent",
        ))
        assert result["discount"] == "10"
        assert result["discount_type"] == "percent"


class TestDiscountInTheAuditTrail:
    """``total`` in the trail is the gross, so a trail without the
    discount beside it reads as the wrong number."""

    def _render(self, **fields):
        from gnucash_mcp.logging_config import _fmt_entry_create

        return "\n".join(_fmt_entry_create({
            "timestamp": "2026-12-15T10:00:00",
            "params": {"id": "000025", "document_type": "invoice"},
            "after_state": dict(
                description="Consulting Services",
                total="13330.00", **fields,
            ),
        }))

    def test_value_discount_is_named_as_a_value(self):
        assert "discount: 615.38 value, pretax" in self._render(
            discount="615.38", discount_type="value",
            discount_how="pretax",
        )

    def test_percent_discount_needs_no_second_word(self):
        assert "discount: 10%, sametime" in self._render(
            discount="10", discount_type="percent",
            discount_how="sametime",
        )

    def test_an_undiscounted_entry_gains_no_line(self):
        assert "discount" not in self._render()


@pytest.mark.skipif(
    desktop_totals.find_gnucash_cli() is None,
    reason="gnucash-cli not installed (set GNUCASH_CLI to its path)",
)
class TestLiveDesktopOracleOnWrittenDiscounts:
    def test_the_engine_totals_server_written_discounts_our_way(
        self, tmp_path,
    ):
        """Every discount type x how, taxed and untaxed, drafted
        through ``add_invoice_entry`` — then GnuCash's engine asked
        what each invoice comes to.

        The recorded corpus sets its discounts by raw SQL, on purpose:
        the oracle's input must not come from the code under test.
        That leaves the writer unproven, which is exactly what this
        covers.
        """
        import piecash

        path = tmp_path / "written.gnucash"
        book = piecash.create_book(
            str(path), currency="USD", overwrite=True,
        )
        root, usd = book.root_account, book.default_currency

        def acct(name, type_, parent, placeholder=False):
            return piecash.Account(
                name=name, type=type_, parent=parent, commodity=usd,
                placeholder=placeholder,
            )

        assets = acct("Assets", "ASSET", root, True)
        acct("Accounts Receivable", "RECEIVABLE", assets)
        liabilities = acct("Liabilities", "LIABILITY", root, True)
        acct("GST Payable", "LIABILITY", liabilities)
        acct("PST Payable", "LIABILITY", liabilities)
        income = acct("Income", "INCOME", root, True)
        acct("Sales", "INCOME", income)
        book.save()
        book.close()

        gb = GnuCashBook(str(path))
        gb.create_customer(name="Acme Corp")
        gb.create_taxtable(name="GST 5%", entries=[
            {"type": "percentage", "amount": "5",
             "account": "Liabilities:GST Payable"},
        ])
        gb.create_taxtable(name="GST+PST", entries=[
            {"type": "percentage", "amount": "5",
             "account": "Liabilities:GST Payable"},
            {"type": "percentage", "amount": "7.25",
             "account": "Liabilities:PST Payable"},
        ])
        gb.create_taxtable(name="Flat eco fee", entries=[
            {"type": "value", "amount": "3.33",
             "account": "Liabilities:PST Payable"},
        ])

        # Awkward on purpose: prices and discounts that do not divide
        # cleanly, so a rounding difference would show.
        cases = [
            (dtype, how, table, included)
            for dtype, amount in (("percent", "12.5"), ("value", "615.38"))
            for how in ("pretax", "sametime", "posttax")
            for table in (None, "GST 5%", "GST+PST", "Flat eco fee")
            for included in ((False,) if table is None else (False, True))
        ]
        for i, (dtype, how, table, included) in enumerate(cases, 1):
            doc = gb.create_invoice(customer_id="000001")
            kwargs = {}
            if table:
                kwargs.update(taxtable=table, tax_included=included)
            gb.add_invoice_entry(
                invoice_id=doc["id"], account="Income:Sales",
                description=f"line {i}", quantity="2.5",
                price="1234.567",
                discount="12.5" if dtype == "percent" else "615.38",
                discount_type=dtype, discount_how=how, **kwargs,
            )

        ours = desktop_totals.server_totals(path)
        assert len(ours) == len(cases)
        theirs = desktop_totals.desktop_totals(path, list(ours))
        problems = []
        for guid, mine in ours.items():
            if guid not in theirs:
                problems.append(f"{guid}: GnuCash did not answer")
            elif tuple(Fraction(x) for x in mine) != theirs[guid]:
                problems.append(
                    f"{guid}: server {[str(x) for x in mine]} != "
                    f"GnuCash {[str(float(x)) for x in theirs[guid]]}"
                )
        assert not problems, (
            f"{len(problems)} of {len(cases)} server-written "
            f"discounted invoices differ from GnuCash's engine:\n  "
            + "\n  ".join(problems[:15])
        )
