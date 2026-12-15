"""BusinessMixin — customers, vendors, billterms, invoices, bills.

Covers the piecash business ledger surface: CRUD for customers and
vendors, customer invoices and vendor bills with entries, posting,
payment, outstanding-balance reporting, and per-vendor spending
summaries.

Depends on shared helpers from BaseGnuCashBook (via MRO):
  - self.open, self._find_account, self._require_default_currency

Several tools require raw-SQL inserts because piecash blocks the
constructors for Billterm, Invoice, and Entry (they are read-only
in the ORM). All raw inserts are paired with `_verify_write` /
`_verify_composite_write` from _base.
"""

import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

import piecash

from gnucash_mcp.book import _entry_math
from gnucash_mcp.book._base import (
    _check_text,
    _TAXTABLE_NAME_WIDTH,
    _TEXT_WIDTH,
    _lot_cache_flag,
    _LOT_CLOSED_UNKNOWN,
    _LOT_OPEN,
    _lot_hold_open,
    _set_split_amounts,
    _commodity_quantum,
    _dialect_name,
    _gnc_bool,
    _money_precision_error,
    _new_split,
    _rollback_if_aborted,
    _slot_value_str,
    _to_decimal,
    _unique_prefix,
    _verify_composite_write,
    _neutral_time,
    _verify_delete,
    _verify_write,
    _SLOT_TEXT_WIDTH,
    _check_one_line,
    _check_ledger_date,
    _check_report_range,
    _far_date_warning,
)
from gnucash_mcp._format import (
    _GROUP_BY_VALUES,
    _enumerate_periods,
    _format_amount,
    _format_exact,
    _format_grouped_tsv,
    _format_number,
    _paginate,
    _partial_period_labels,
    _period_label,
    _tsv_cell,
    _one_line,
    _format_rate,
)


debug_logger = logging.getLogger("gnucash_mcp.debug")


# The tool-facing spelling of a line discount, mapped to the strings
# GnuCash stores in ``entries.i_disc_type`` / ``i_disc_how``
# (gncAmountTypeToString / gncEntryDiscountHowToString). Lowercase on
# the way in, matching how ``get_document`` already reports them back.
_DISC_TYPES = {
    "percent": _entry_math.AMT_PERCENT,
    "value": _entry_math.AMT_VALUE,
}
_DISC_HOWS = {
    "pretax": _entry_math.DISC_PRETAX,
    "sametime": _entry_math.DISC_SAMETIME,
    "posttax": _entry_math.DISC_POSTTAX,
}


class _PlannedAccount:
    """Stand-in for an account a rehearsal WOULD create.

    The FX/discount resolvers auto-create their canonical account on
    first use; a ``pay_invoice`` dry run must not (no piecash objects
    during dry_run — the batch precedent). Carries exactly what the
    rehearsal path reads; ``planned`` lets the response mark it.
    """

    placeholder = False
    planned = True

    def __init__(self, fullname: str, commodity, type: str):
        self.fullname = fullname
        self.commodity = commodity
        self.type = type


def _safe_invoice_date(inv, attr: str):
    """Read an invoice datetime column defensively.

    Returns the datetime when the named column holds a real value;
    ``None`` when it's NULL, empty, or malformed enough that
    piecash's ``_DateTime`` TypeDecorator raises ``ValueError``.

    The piecash hazard: a freshly auto-id'd bill's ``date_posted``
    can come back as ``''`` in SQL, and SQLAlchemy's regex-based
    DATETIME parser hard-crashes reading it. Same failure mode for
    ``date_opened`` and any other ``_DateTime`` column; one helper,
    parameterized on the attribute name, covers every caller.
    """
    try:
        value = getattr(inv, attr)
        return value if value else None
    except (ValueError, TypeError):
        return None


def _is_invoice_posted(inv) -> bool:
    """True iff ``inv`` has a real datetime in ``date_posted``.

    The single "is this document posted?" chokepoint. Built on
    ``_safe_invoice_date``, so None / "" / unparseable all read
    as not-posted.
    """
    return _safe_invoice_date(inv, "date_posted") is not None


def _format_vendor_spending_compact(
    vendors_list: list[dict],
    *,
    grand_billed: Decimal,
    grand_paid: Decimal,
    grand_outstanding: Decimal,
    currency: str = "USD",
) -> str:
    """Render vendor-spending breakdown as a compact aligned text table.

    Format::

        BookkeepingCo  4 bills  USD 1,800 billed  USD 1,800 paid  USD 0 outstanding
        JetBrains      1 bill     USD 289 billed    USD 289 paid  USD 0 outstanding
        TOTAL          5 bills  USD 2,089 billed  USD 2,089 paid  USD 0 outstanding

    Currency prefix is the book's default; the amount columns are
    width-aligned across rows.
    """
    if not vendors_list:
        return "No vendor activity in period."

    # Single-pass widths.
    name_width = max(len(v["vendor_name"]) for v in vendors_list)
    bills_strs = [
        f"{v['bill_count']} {'bill' if v['bill_count'] == 1 else 'bills'}"
        for v in vendors_list
    ]
    bills_width = max(len(s) for s in bills_strs)

    def _money(s: str) -> str:
        d = Decimal(s)
        if d == d.to_integral_value():
            return f"{currency} {int(d):,}"
        return f"{currency} {_format_exact(d)}"

    billed_strs = [_money(v["total_billed"]) for v in vendors_list]
    paid_strs = [_money(v["total_paid"]) for v in vendors_list]
    out_strs = [_money(v["outstanding"]) for v in vendors_list]
    billed_w = max(len(s) for s in billed_strs)
    paid_w = max(len(s) for s in paid_strs)
    out_w = max(len(s) for s in out_strs)

    lines = []
    for v, bills, billed, paid, out in zip(
        vendors_list, bills_strs, billed_strs, paid_strs, out_strs,
    ):
        lines.append(
            f"{_one_line(v['vendor_name']):<{name_width}}  "
            f"{bills:<{bills_width}}  "
            f"{billed:>{billed_w}} billed  "
            f"{paid:>{paid_w}} paid  "
            f"{out:>{out_w}} outstanding"
        )

    total_bill_count = sum(v["bill_count"] for v in vendors_list)
    total_label = f"{total_bill_count} {'bill' if total_bill_count == 1 else 'bills'}"
    lines.append(
        f"{'TOTAL':<{name_width}}  "
        f"{total_label:<{bills_width}}  "
        f"{_money(str(grand_billed)):>{billed_w}} billed  "
        f"{_money(str(grand_paid)):>{paid_w}} paid  "
        f"{_money(str(grand_outstanding)):>{out_w}} outstanding"
    )
    return "\n".join(lines)


def _format_outstanding_invoices_compact(rows: list[dict]) -> str:
    """Render outstanding invoices/bills/credit-notes as a
    one-line-per-doc string.

    Format per row:

        000028  Berlin Digital GmbH  EUR 4,200  posted:2026-02-01  due:2026-03-03  55 days past due

    ``(BILL)`` tags vendor bills so receivables and payables read
    apart at a glance. ``(CN)`` marks credit notes — their amount is
    unsettled credit available to apply or refund, not money owed,
    so the due column reads "credit available" instead of an aging
    count. The due date is desktop's: the document's terms over
    the posting date, or the posting date itself with no terms.
    """
    if not rows:
        return ""
    lines = []
    for r in rows:
        owner = _tsv_cell(r.get("owner_name")) or f"#{r['id']}"
        is_credit_note = r.get("is_credit_note", False)
        # (CN) wins over (BILL): the credit-note tag changes how
        # the whole amount column reads.
        if is_credit_note:
            owner = f"{owner} (CN)"
        elif r.get("type") == "bill":
            owner = f"{owner} (BILL)"
        # Job annotation appends after any (CN)/(BILL) tag:
        # ``Customer (CN) (job:JOB-001)``.
        job_id = r.get("job_id")
        if job_id:
            owner = f"{owner} (job:{job_id})"
        ccy = r.get("currency") or ""
        # Strip trailing zeros for compact display: "4200.00" → "4,200".
        amount_dec = Decimal(r.get("amount_due") or "0")
        amount_str = f"{int(amount_dec):,}" if amount_dec == int(amount_dec) else _format_exact(amount_dec)
        posted = r.get("date_posted") or "?"
        # Credit notes have no due date — they sit as available
        # credit until applied or refunded.
        if is_credit_note:
            action_str = "  credit available"
            lines.append(
                f"{r['id']}\t{owner}\t{ccy} {amount_str}\t"
                f"posted:{posted}{action_str}"
            )
            continue
        # Overpaid doc: the counterparty holds a credit, so the
        # aging-clock columns would invite double-collection.
        # Surface the direction explicitly instead.
        if r.get("overpaid"):
            lines.append(
                f"{r['id']}\t{owner}\t{ccy} {amount_str}\t"
                f"posted:{posted}  OVERPAID — credit balance"
            )
            continue
        due = r.get("due_date") or "?"
        days = r.get("days_past_due")
        if days is None:
            days_str = ""
        elif days > 0:
            days_str = f"  {days} day{'s' if days != 1 else ''} past due"
        elif days == 0:
            days_str = "  due today"
        else:
            days_str = f"  due in {-days} days"
        lines.append(
            f"{r['id']}\t{owner}\t{ccy} {amount_str}\t"
            f"posted:{posted}\tdue:{due}{days_str}"
        )
    return "\n".join(lines)


class BusinessMixin:
    """Customer/vendor/invoice/bill operations."""

    # ── Finders and dict converters ───────────────────────────────

    @staticmethod
    def _exact(query, attr: str, value: str):
        """The first row of ``query`` whose ``attr`` IS ``value``,
        compared in Python.

        The database's own ``=`` is not that comparison everywhere. A
        book GnuCash desktop created in MariaDB uses a
        case-insensitive collation that also ignores accents and
        trailing spaces, so ``name = 'Sales Tax'`` returns
        ``SALES TAX``: ``delete_taxtable("Sales Tax")`` deleted the
        other table and reported the name it was given (adversarial
        review 2026-09-30, C66). Every name or ID lookup goes through
        here; on SQLite and PostgreSQL it changes nothing.
        """
        for row in query.all():
            if getattr(row, attr) == value:
                return row
        return None

    @staticmethod
    def _find_customer(book, customer_id: str):
        """Find a customer by their human-readable ID (e.g., '000001').

        Indexed ``filter_by`` query, not a ``book.customers`` scan —
        a real hot-path cost in workflows that look up the same
        customer repeatedly.
        """
        from piecash.business.person import Customer
        return BusinessMixin._exact(
            book.session.query(Customer).filter_by(id=customer_id),
            "id", customer_id,
        )

    @staticmethod
    def _find_vendor(book, vendor_id: str):
        """Find a vendor by their human-readable ID (e.g., '000001')."""
        from piecash.business.person import Vendor
        return BusinessMixin._exact(
            book.session.query(Vendor).filter_by(id=vendor_id),
            "id", vendor_id,
        )

    @staticmethod
    def _find_customer_by_guid(book, guid: str):
        """Find a customer by GUID (indexed)."""
        from piecash.business.person import Customer
        return book.session.query(Customer).filter_by(guid=guid).first()

    @staticmethod
    def _find_vendor_by_guid(book, guid: str):
        """Find a vendor by GUID (indexed)."""
        from piecash.business.person import Vendor
        return book.session.query(Vendor).filter_by(guid=guid).first()

    @staticmethod
    def _find_employee_by_guid(book, guid: str):
        """Find an employee by GUID (indexed)."""
        from piecash.business.person import Employee
        return book.session.query(Employee).filter_by(guid=guid).first()

    @staticmethod
    def _find_invoice_owner_by_guid(book, owner_type: int, guid: str):
        """Find any invoice/bill/voucher owner by their (type, guid)
        pair. ``invoices.owner_guid`` is a generic FK — the row
        points at the customer/vendor/employee/job table depending
        on ``owner_type``; this helper picks the right table.

        For owner_type=3 (Job), chases through the Job to the
        underlying customer/vendor — the counterparty a bookkeeper
        cares about. Callers that need the Job itself should use
        ``_find_job_by_guid``.
        """
        if owner_type == 2:
            return BusinessMixin._find_customer_by_guid(book, guid)
        if owner_type == 4:
            return BusinessMixin._find_vendor_by_guid(book, guid)
        if owner_type == 5:
            return BusinessMixin._find_employee_by_guid(book, guid)
        if owner_type == 3:
            job = BusinessMixin._find_job_by_guid(book, guid)
            if job is None:
                return None
            return BusinessMixin._find_invoice_owner_by_guid(
                book, job.owner_type, job.owner_guid,
            )
        return None

    @staticmethod
    def _document_owner_clause(
        book, owner_type: int | None = None, owner_guid: str | None = None,
    ):
        """SQL filter matching every document owned by the given
        side and/or party — DIRECTLY (``owner_type`` 2/4/5 on the
        invoice row) or THROUGH A JOB (``owner_type=3`` whose Job
        carries the requested side / party).

        THE owner-filter chokepoint. ``invoices.owner_guid`` is a
        polymorphic pointer: on a job-attached document it names the
        Job, not the customer or vendor, so any site that filters on
        ``Invoice.owner_type == N`` or ``Invoice.owner_guid == guid``
        by hand silently drops every job-attached document — the
        whole-tree review (2026-09-04) found six such sites, from the
        collections list to the customer-delete guard. Every owner
        filter routes here so the job indirection is handled once.

        Employees (5) have no jobs, so their clause stays direct.
        Both arguments ``None`` matches everything.
        """
        from sqlalchemy import and_, or_, true
        from piecash.business.invoice import Invoice, Job

        direct = []
        via_job = []
        if owner_type is not None:
            direct.append(Invoice.owner_type == owner_type)
            via_job.append(Job.owner_type == owner_type)
        if owner_guid is not None:
            direct.append(Invoice.owner_guid == owner_guid)
            via_job.append(Job.owner_guid == owner_guid)
        if not direct:
            return true()
        if owner_type == 5:
            return and_(*direct)
        job_guid_sq = book.session.query(Job.guid).filter(
            *via_job
        ).subquery()
        return or_(
            and_(*direct),
            and_(
                Invoice.owner_type == 3,
                Invoice.owner_guid.in_(job_guid_sq),
            ),
        )

    # Path for the auto-created realized-FX-gain/loss income account.
    # Single credit-natural account: positive balance = net gain, negative
    # = net loss across the period. Named to match GAAP convention
    # ("Foreign Exchange Gain (Loss)") while staying one account for
    # simplicity.
    FX_GAIN_LOSS_PATH = "Income:Foreign Exchange Gain/Loss"

    # Substrings that identify a user-named FX gain/loss account on
    # the leaf-name match. Books in the wild use many conventions
    # ("FX Gain Loss", "Currency Translation", …). Bare ``currency``
    # is excluded deliberately — accounts like "Foreign Currency
    # Cash" aren't gain/loss accounts.
    _FX_NAME_KEYWORDS = (
        "fx",
        "forex",
        "foreign exchange",
        "currency gain",
        "currency loss",
        "exchange gain",
        "exchange loss",
        "currency translation",
    )

    # ── Early-payment discount account convention ────────────────────
    #
    # Standard small-business GAAP routing: a discount given to a
    # customer is an expense (the cost of getting paid faster); a
    # discount taken on a supplier bill is income (a cost reduction).
    # Larger businesses sometimes prefer contra-revenue / contra-
    # expense treatment — the ``discount_account`` parameter on
    # pay_invoice overrides the default routing.
    SALES_DISCOUNTS_PATH = "Expenses:Sales Discounts"
    PURCHASE_DISCOUNTS_PATH = "Income:Purchase Discounts Taken"

    _SALES_DISCOUNT_NAME_KEYWORDS = (
        "sales discount",
        "sales discounts",
        "discounts given",
        "customer discount",
        "customer discounts",
    )
    _PURCHASE_DISCOUNT_NAME_KEYWORDS = (
        "purchase discount",
        "purchase discounts",
        "discounts taken",
        "vendor discount",
        "vendor discounts",
    )

    # ── Designated-account KVP slots (Layer 0 of the resolvers) ──────
    #
    # Once the FX / discount account is first resolved or created, its
    # GUID is stored in a book-global slot on the root account. Every
    # later resolution reads that GUID directly (Layer 0) — immune to
    # both account renames and the book's locale, because the name no
    # longer participates once the slot is populated. A stale or missing
    # slot falls through to the lower layers, which re-populate it on the
    # next create, so the designation self-heals.
    #
    # Path-style ``gnc-mcp/<role>`` keys (hierarchical sub-slots in the
    # KVP store) per the slot-naming convention. One account per role,
    # each denominated in the book default currency, so a single slot on
    # the root account suffices — no per-source-account/per-commodity
    # path is needed.
    _FX_ACCOUNT_SLOT_KEY = "gnc-mcp/fx-gain-loss-acct"
    _SALES_DISCOUNT_SLOT_KEY = "gnc-mcp/sales-discount-acct"
    _PURCHASE_DISCOUNT_SLOT_KEY = "gnc-mcp/purchase-discount-acct"

    def _resolve_designated_account(self, book, slot_key):
        """Layer 0: resolve a designated FX/discount account from its
        root-account KVP slot.

        Returns the Account iff the slot holds a GUID that still
        resolves to an INCOME/EXPENSE account in the book default
        currency. A missing, empty, or stale slot (the account was
        deleted, retyped, or re-denominated) returns ``None`` — the
        caller falls through to the lower layers and re-writes the slot
        on the next create, so the designation self-heals.

        GUID-based, hence locale- and rename-proof: the account can be
        renamed or re-parented freely after first use and still resolve.
        """
        try:
            raw = book.root_account[slot_key]
        except KeyError:
            return None
        guid = _slot_value_str(raw)
        if not guid:
            return None
        acct = self._resolve_account(book, guid)
        if acct is None:
            return None
        if acct.type not in {"INCOME", "EXPENSE"}:
            return None
        if acct.commodity != self._require_default_currency(book):
            return None
        # A placeholder can't receive postings (GnuCash's UI treats
        # them as non-postable organizers); a designation that became
        # a placeholder falls through and re-resolves.
        if acct.placeholder:
            return None
        return acct

    def _store_designated_account(self, book, slot_key, account) -> None:
        """Persist ``account``'s GUID to a root-account KVP slot so
        future resolutions hit Layer 0 (a direct, locale-/rename-proof
        GUID lookup) instead of re-deriving the account by name.

        Called once the FX/discount account is definitively resolved
        (found at its canonical path or freshly created). piecash
        assigns ``guid`` at flush, not construction, and we cannot
        flush mid-payment-build (orphan splits would trip a NOT NULL on
        ``splits.tx_guid``); so a freshly created account is still
        guid-less here. Assign the canonical guid now — piecash uses it
        at INSERT — and the slot persists with the caller's final
        ``book.save()``.
        """
        if account.guid is None:
            import uuid
            account.guid = uuid.uuid4().hex
        book.root_account[slot_key] = account.guid

    def _get_or_create_fx_account(
        self, book, fx_account: str | None = None,
        dry_run: bool = False,
    ):
        """Find or lazily create the FX-gain/loss account.

        Returns ``(account, notice)``; ``notice`` is ``None`` except
        when the fuzzy match found multiple candidates and fell back
        to the canonical default.

        ``dry_run=True`` resolves without side effects: no account
        construction (a would-be create returns a
        ``_PlannedAccount``) and no designation-slot writes (the
        self-heal happens on the real run instead).

        Resolution order:

        0. **Stored designation** — a GUID written to the
           ``gnc-mcp/fx-gain-loss-acct`` root slot on a prior resolve/
           create. Consulted only when no explicit ``fx_account`` is
           given; GUID-based, so it is immune to a rename of the FX
           account and to the book's locale. The primary path after
           first use.
        1. **Explicit ``fx_account``** (path, ``%short``, or full
           GUID) — validated for existence and INCOME/EXPENSE type.
           A per-call override; wins over the stored designation and
           is not itself persisted.
        2. **Fuzzy match**, leaf-name substring against
           ``_FX_NAME_KEYWORDS`` over INCOME/EXPENSE accounts:
           exactly one match → use it; zero → fall through; more
           than one → fall through *and* return a notice asking the
           caller to pass ``fx_account``. Don't guess between
           user-created accounts.
        3. **Canonical default**: existing ``Income:Foreign Exchange
           Gain/Loss``, else auto-create it under the top-level INCOME
           account resolved *by type* — locale-robust, so it works on
           a book whose income root is "Erträge"/"Ingresos"/… (and
           survives a user rename), instead of throwing on a missing
           English "Income". Falls back to creating a top-level INCOME
           account only if the book has none at all.

        Raises:
            ValueError: ``fx_account`` supplied but missing, not
                INCOME/EXPENSE, or denominated in a non-default
                currency.
        """
        default_currency = self._require_default_currency(book)

        # Layer 1: caller-supplied account wins.
        if fx_account is not None:
            acct = self._resolve_account(book, fx_account)
            if acct is None:
                raise ValueError(
                    f"fx_account not found: {fx_account!r}. Pass a "
                    f"full path, %short GUID, or full 32-char GUID "
                    f"of an INCOME or EXPENSE account."
                )
            if acct.type not in {"INCOME", "EXPENSE"}:
                raise ValueError(
                    f"fx_account {acct.fullname!r} is type "
                    f"{acct.type}; must be INCOME or EXPENSE to "
                    f"receive realized FX gain/loss."
                )
            # Realized FX gain/loss is a reporting-currency figure;
            # the gain is booked as a default-currency quantity. A
            # non-default-commodity FX account would record it in the
            # wrong commodity (a $42 gain becoming €42). Reject rather
            # than silently corrupt.
            if acct.commodity != default_currency:
                raise ValueError(
                    f"fx_account {acct.fullname!r} is denominated in "
                    f"{acct.commodity.mnemonic}; the realized FX "
                    f"gain/loss account must be in the book default "
                    f"currency ({default_currency.mnemonic})."
                )
            if acct.placeholder:
                raise ValueError(
                    f"fx_account {acct.fullname!r} is a placeholder; "
                    f"placeholders organize the tree and cannot "
                    f"receive postings. Pass a leaf INCOME/EXPENSE "
                    f"account."
                )
            return acct, None

        # Layer 0: a stored designation wins for the no-explicit-arg
        # case (the usual pay_invoice path). GUID-based, so it survives
        # a rename of the FX account and works on any locale.
        slotted = self._resolve_designated_account(
            book, self._FX_ACCOUNT_SLOT_KEY
        )
        if slotted is not None:
            return slotted, None

        # Layer 2: fuzzy match by leaf-name substring, plus exact
        # match against the leaf THIS BOOK's machinery generates (the
        # book's inferred-locale translation and the English default)
        # — a stale slot on a German book would otherwise miss
        # "Realisierter Gewinn/Verlust" and collide at Layer 3.
        # Deliberately NOT all 47 shipped localizations: an English
        # book where the user happens to have a German-named account
        # is a coincidence, not this machinery re-finding its own
        # name, and must not be silently adopted — let alone
        # permanently designated. Only default-currency,
        # non-placeholder candidates qualify — see the commodity
        # rationale on the explicit-account path above.
        own_fx_leaf = self._locale_account_name(
            "fx_gain_loss", "Foreign Exchange Gain/Loss",
            self._infer_book_locale(book),
        )
        own_fx_leaves = {
            own_fx_leaf.lower(),
            "foreign exchange gain/loss",
        }
        template_guids = self._template_account_guids(book)
        candidates = []
        for account in book.accounts:
            if account.guid in template_guids:
                continue
            if account.type not in {"INCOME", "EXPENSE"}:
                continue
            if account.commodity != default_currency:
                continue
            if account.placeholder:
                continue
            name_lower = account.name.lower()
            if (
                name_lower in own_fx_leaves
                or any(kw in name_lower for kw in self._FX_NAME_KEYWORDS)
            ):
                candidates.append(account)

        if len(candidates) == 1:
            only = candidates[0]
            # A fuzzy keyword match stays per-call (don't permanently
            # designate a guess), but an EXACT match on the leaf this
            # book's machinery generates is the resolver re-finding
            # its own account — designate it so the next call hits
            # Layer 0 and the healed slot survives renames.
            if only.name.lower() in own_fx_leaves and not dry_run:
                self._store_designated_account(
                    book, self._FX_ACCOUNT_SLOT_KEY, only
                )
            return only, None

        # Multi-candidate ambiguity: fall through to the canonical
        # default and report where the split actually went. The
        # message is built AFTER resolution — on a localized book the
        # destination is the localized leaf under the type-resolved
        # income root, not the English canonical path.
        ambiguous_paths = (
            sorted(c.fullname for c in candidates)
            if len(candidates) > 1 else None
        )

        def _ambiguity_notice(destination: str) -> dict | None:
            if ambiguous_paths is None:
                return None
            return {
                "type": "ambiguous_fx_account",
                "candidates": ambiguous_paths,
                "message": (
                    f"Found {len(ambiguous_paths)} candidate FX "
                    f"accounts ({', '.join(ambiguous_paths)}). Routed "
                    f"to {destination} as the default; pass fx_account "
                    f"explicitly to disambiguate."
                ),
            }

        # Layer 3: canonical default (existing or auto-create). An
        # existing canonical account is adopted only if it passes the
        # same gates Layers 0 and 1 enforce — adopting (and slotting)
        # e.g. a EUR-denominated account here would book a
        # default-currency delta as EUR (silent corruption) and store
        # a designation Layer 0 rejects on every later call.
        fx_acct = self._find_account(book, self.FX_GAIN_LOSS_PATH)
        if (
            fx_acct is not None
            and fx_acct.type in {"INCOME", "EXPENSE"}
            and fx_acct.commodity == default_currency
            and not fx_acct.placeholder
        ):
            # Lock in the designation so the next call hits Layer 0
            # directly — even on a book that already had this account.
            if not dry_run:
                self._store_designated_account(
                    book, self._FX_ACCOUNT_SLOT_KEY, fx_acct
                )
            return fx_acct, _ambiguity_notice(fx_acct.fullname)

        # Past this point the resolver CREATES — same fail-safe rule
        # as the discount resolver (ruling 4(b)), with one deliberate
        # difference: a DETERMINED foreign locale still creates,
        # because every vote-determinable locale ships an fx_gain_loss
        # translation (§6.3) and gets its own-language leaf. The hole
        # is the UNDETERMINED chart (DATEV/SKR03 numbered top-levels
        # infer None) — there the English fallback leaf would land in
        # a non-English ledger and be permanently designated. None
        # means undetermined, not English: require the affirmative
        # read before creating in English.
        locale = self._infer_book_locale(book)
        if locale is None and not self._book_reads_english(book):
            raise ValueError(
                f"No realized FX gain/loss account is designated on "
                f"this book, and auto-creating the English default "
                f"({self.FX_GAIN_LOSS_PATH!r}) is unsafe: the chart "
                f"does not affirmatively read as English (locale "
                f"undetermined — numbered or custom top-level "
                f"account names). Pass fx_account with the account "
                f"that should absorb realized FX gain/loss (a "
                f"non-placeholder INCOME or EXPENSE account "
                f"denominated in the book default currency)."
            )

        # Resolve the parent by TYPE, not the English name "Income".
        # On a localized book the income root is "Erträge"/"Ingresos"/…,
        # so _find_account(book, "Income") returns None and the old
        # code threw here — the first cross-currency payment failing.
        # Fall back to creating a top-level INCOME account only if the
        # book genuinely has none.
        income, parent_notice = self._top_level_account_of_type(
            book, "INCOME"
        )
        income_fullname = income.fullname if income is not None else "Income"
        if income is None and not dry_run:
            income = piecash.Account(
                name="Income",
                type="INCOME",
                parent=book.root_account,
                commodity=default_currency,
                placeholder=1,
            )

        # Localized leaf (§6.3) — already resolved for the Layer-2
        # exact-match set above. Cosmetic only: the slot write below
        # makes the next resolve GUID-based, so the localized name
        # never has to be matched again.
        fx_leaf = own_fx_leaf

        # Sibling-collision check BEFORE constructing: if the intended
        # leaf already exists under this parent, adopt it when it
        # passes the gates — otherwise raise a clear error instead of
        # letting book.save() fail with piecash's opaque "two children
        # with the same name". That failure never persisted anything,
        # so the slot never self-healed and every retry failed
        # identically — a permanently wedged cross-currency pay path.
        existing = next(
            (c for c in income.children if c.name == fx_leaf), None
        ) if income is not None else None
        if existing is not None:
            if (
                existing.type in {"INCOME", "EXPENSE"}
                and existing.commodity == default_currency
                and not existing.placeholder
                and existing.guid not in template_guids
            ):
                if not dry_run:
                    self._store_designated_account(
                        book, self._FX_ACCOUNT_SLOT_KEY, existing
                    )
                adopted_notice = _ambiguity_notice(existing.fullname)
                return existing, (
                    adopted_notice if adopted_notice is not None
                    else parent_notice
                )
            raise ValueError(
                f"An account named {fx_leaf!r} already exists under "
                f"{income.name!r} but cannot receive realized FX "
                f"gain/loss (type {existing.type}, denominated "
                f"{existing.commodity.mnemonic}"
                f"{', placeholder' if existing.placeholder else ''}; "
                f"needs a non-placeholder INCOME/EXPENSE account in "
                f"the book default currency "
                f"{default_currency.mnemonic}). Pass fx_account "
                f"explicitly to choose a different account."
            )

        # Rehearsal: report the planned account instead of creating.
        if dry_run:
            planned = _PlannedAccount(
                f"{income_fullname}:{fx_leaf}",
                default_currency, "INCOME",
            )
            notice = _ambiguity_notice(planned.fullname)
            return planned, notice if notice is not None else parent_notice

        # Construct — piecash.Account auto-adds to the session via the
        # parent linkage. Don't flush here: the caller is still building
        # the payment transaction, and orphan Split objects already in
        # the session would trip a NOT NULL on splits.tx_guid. The
        # final book.save() at the end of pay_invoice flushes everything
        # together with their now-set tx_guids.
        fx_acct = piecash.Account(
            name=fx_leaf,
            type="INCOME",
            parent=income,
            commodity=default_currency,
            description=(
                "Realized gains and losses from cross-currency "
                "invoice settlements (rate drift between post-date "
                "and pay-date). Auto-created on first use."
            ),
        )
        self._store_designated_account(
            book, self._FX_ACCOUNT_SLOT_KEY, fx_acct
        )
        notice = _ambiguity_notice(fx_acct.fullname)
        return fx_acct, notice if notice is not None else parent_notice

    def _get_or_create_discount_account(
        self, book, owner_type_is_bill: bool,
        discount_account: str | None = None,
        dry_run: bool = False,
    ):
        """Find or lazily create the early-payment-discount account.

        Direct parallel to ``_get_or_create_fx_account`` — same
        four-layer resolution (stored designation > explicit > fuzzy
        match > canonical default with auto-create), the same
        ``(account, notice)`` return shape, and the same
        ``dry_run`` contract (no creates, no slot writes; a would-be
        create returns a ``_PlannedAccount``). The Layer-0 slot is
        per-side, so the sales and purchase designations are
        independent.

        ``owner_type_is_bill`` selects the side: True → vendor-bill
        payment (or customer credit-note refund), discount is INCOME
        (Purchase Discounts Taken); False → customer invoice
        payment, discount is EXPENSE (Sales Discounts).
        """
        if owner_type_is_bill:
            canonical_path = self.PURCHASE_DISCOUNTS_PATH
            canonical_type = "INCOME"
            canonical_parent_path = "Income"
            keywords = self._PURCHASE_DISCOUNT_NAME_KEYWORDS
            side_label = "purchase discounts taken"
            slot_key = self._PURCHASE_DISCOUNT_SLOT_KEY
            concept = "purchase_discount"
        else:
            canonical_path = self.SALES_DISCOUNTS_PATH
            canonical_type = "EXPENSE"
            canonical_parent_path = "Expenses"
            keywords = self._SALES_DISCOUNT_NAME_KEYWORDS
            side_label = "sales discounts"
            slot_key = self._SALES_DISCOUNT_SLOT_KEY
            concept = "sales_discount"

        # Layer 1: caller-supplied account wins.
        if discount_account is not None:
            acct = self._resolve_account(book, discount_account)
            if acct is None:
                raise ValueError(
                    f"discount_account not found: {discount_account!r}. "
                    f"Pass a full path, %short GUID, or full 32-char "
                    f"GUID of an INCOME or EXPENSE account."
                )
            if acct.type not in {"INCOME", "EXPENSE"}:
                raise ValueError(
                    f"discount_account {acct.fullname!r} is type "
                    f"{acct.type}; must be INCOME or EXPENSE to "
                    f"receive an early-payment-discount split."
                )
            if acct.placeholder:
                raise ValueError(
                    f"discount_account {acct.fullname!r} is a "
                    f"placeholder; placeholders organize the tree "
                    f"and cannot receive postings. Pass a leaf "
                    f"INCOME/EXPENSE account."
                )
            return acct, None

        # Layer 0: a stored designation wins for the no-explicit-arg
        # case. Per-side slot, GUID-based — rename- and locale-proof.
        slotted = self._resolve_designated_account(book, slot_key)
        if slotted is not None:
            return slotted, None

        # Layer 2: fuzzy match by leaf-name substring. Placeholders
        # are excluded — they can't receive postings.
        template_guids = self._template_account_guids(book)
        candidates = []
        for account in book.accounts:
            if account.guid in template_guids:
                continue
            if account.type not in {"INCOME", "EXPENSE"}:
                continue
            if account.placeholder:
                continue
            name_lower = account.name.lower()
            if any(kw in name_lower for kw in keywords):
                candidates.append(account)

        if len(candidates) == 1:
            return candidates[0], None

        # Multi-candidate ambiguity: fall through to the canonical
        # default; the message names the ACTUAL destination, built
        # after resolution (parallel to the FX resolver).
        ambiguous_paths = (
            sorted(c.fullname for c in candidates)
            if len(candidates) > 1 else None
        )

        def _ambiguity_notice(destination: str) -> dict | None:
            if ambiguous_paths is None:
                return None
            return {
                "type": "ambiguous_discount_account",
                "candidates": ambiguous_paths,
                "message": (
                    f"Found {len(ambiguous_paths)} candidate "
                    f"{side_label} accounts "
                    f"({', '.join(ambiguous_paths)}). Routed to "
                    f"{destination} as the default; pass "
                    f"discount_account explicitly to disambiguate."
                ),
            }

        # Layer 3: canonical default (existing or auto-create). Adopt
        # only a type-valid account — the discount side deliberately
        # has no commodity gate (the discount split converts via
        # _convert), so type is the one invariant to enforce.
        disc_acct = self._find_account(book, canonical_path)
        if (
            disc_acct is not None
            and disc_acct.type in {"INCOME", "EXPENSE"}
            and not disc_acct.placeholder
        ):
            if not dry_run:
                self._store_designated_account(book, slot_key, disc_acct)
            return disc_acct, _ambiguity_notice(disc_acct.fullname)

        # Battery ruling 4(b): past this point the resolver CREATES.
        # On a non-English book, silently creating the English
        # default misstates the ledger twice over — an English leaf
        # in a localized chart, and (on the sales side) an EXPENSE
        # account where the textbook treatment is contra-revenue.
        # The gate requires an AFFIRMATIVE English read (the
        # bookkeeper's Sabine repro, 2026-09-01): a DATEV-numbered German chart infers
        # locale None, and None means undetermined, not English — so
        # provably-foreign and can't-tell both refuse; only a chart
        # that matches the English structural names creates. Existing
        # accounts remain adoptable through the explicit/slot/fuzzy/
        # canonical layers above. Ruling 4(a) — resolve the default
        # by ROLE — is the destination that lifts this refusal.
        locale = self._infer_book_locale(book)
        if locale != "en" and not (
            locale is None and self._book_reads_english(book)
        ):
            chart_reads = (
                f"reads as locale {locale!r}"
                if locale is not None
                else "does not affirmatively read as English "
                     "(locale undetermined — numbered or custom "
                     "top-level account names)"
            )
            raise ValueError(
                f"No {side_label} account is designated on this "
                f"book, and auto-creating the English default "
                f"({canonical_path!r}) could misstate a localized "
                f"ledger: the chart {chart_reads}. Pass "
                f"discount_account with the account that should "
                f"absorb the discount (path, %short GUID, or full "
                f"32-char GUID of a non-placeholder INCOME or "
                f"EXPENSE account)."
            )

        # Resolve the parent by TYPE (INCOME/EXPENSE), not the English
        # name "Income"/"Expenses" — locale-robust and rename-proof.
        # Fall back to creating the top-level account only if the book
        # has none of that type.
        parent, parent_notice = self._top_level_account_of_type(
            book, canonical_type
        )
        default_currency = self._require_default_currency(book)
        parent_fullname = (
            parent.fullname if parent is not None
            else canonical_parent_path
        )
        if parent is None and not dry_run:
            parent = piecash.Account(
                name=canonical_parent_path,
                type=canonical_type,
                parent=book.root_account,
                commodity=default_currency,
                placeholder=1,
            )

        # Don't flush here; the caller is still building the payment
        # transaction. Same rationale as the FX-account auto-create.
        # Localized leaf on a non-English book (§6.3); falls back to the
        # English canonical leaf when no translation exists for the
        # concept (the discount concepts have none shipped yet).
        leaf_name = self._locale_account_name(
            concept, canonical_path.split(":")[-1],
            self._infer_book_locale(book),
        )

        # Sibling-collision check BEFORE constructing — same wedge as
        # the FX resolver: an unadoptable same-named child would make
        # book.save() fail with piecash's opaque duplicate-children
        # error on every retry. Matters today for an English book
        # whose canonical account exists with a non-INCOME/EXPENSE
        # type, and future-proofs the day discount leaf translations
        # ship.
        existing = next(
            (c for c in parent.children if c.name == leaf_name), None
        ) if parent is not None else None
        if existing is not None:
            if (
                existing.type in {"INCOME", "EXPENSE"}
                and not existing.placeholder
                and existing.guid not in template_guids
            ):
                if not dry_run:
                    self._store_designated_account(
                        book, slot_key, existing
                    )
                adopted_notice = _ambiguity_notice(existing.fullname)
                return existing, (
                    adopted_notice if adopted_notice is not None
                    else parent_notice
                )
            raise ValueError(
                f"An account named {leaf_name!r} already exists under "
                f"{parent.name!r} but is "
                f"{'a placeholder' if existing.placeholder else f'type {existing.type}'}; "
                f"the {side_label} account must be a non-placeholder "
                f"INCOME or EXPENSE account. Pass discount_account "
                f"explicitly to choose a different account."
            )
        # Rehearsal: report the planned account instead of creating.
        if dry_run:
            planned = _PlannedAccount(
                f"{parent_fullname}:{leaf_name}",
                default_currency, canonical_type,
            )
            notice = _ambiguity_notice(planned.fullname)
            return planned, (
                notice if notice is not None else parent_notice
            )

        disc_acct = piecash.Account(
            name=leaf_name,
            type=canonical_type,
            parent=parent,
            commodity=default_currency,
            description=(
                f"Early-payment discounts {'taken on supplier bills' if owner_type_is_bill else 'given to customers'}, "
                f"booked when pay_document is called with "
                f"apply_discount=True and the term + window + amount "
                f"validation passes. Auto-created on first use."
            ),
        )
        self._store_designated_account(book, slot_key, disc_acct)
        notice = _ambiguity_notice(disc_acct.fullname)
        return disc_acct, notice if notice is not None else parent_notice

    def _get_invoice_billterm(self, book, inv):
        """Return the piecash Billterm linked to the invoice, or None.

        Reads the ``terms`` column via raw SQL — the ORM
        ``inv.terms`` relationship is reliable only through specific
        access paths (same pattern as ``_resolve_invoice_due_date``).
        """
        from sqlalchemy import text
        from piecash.business.invoice import Billterm

        terms_row = book.session.execute(
            text("SELECT terms FROM invoices WHERE guid = :guid"),
            {"guid": inv.guid},
        ).first()
        term_guid = terms_row[0] if terms_row else None
        if not term_guid:
            return None
        return (
            book.session.query(Billterm)
            .filter_by(guid=term_guid)
            .first()
        )

    def _compute_discount_summary(self, book, inv) -> dict | None:
        """Return discount summary for an invoice, or None when not
        applicable.

        Surfaced by ``get_invoice`` verbose mode and referenced by
        ``pay_invoice`` validation. Pure read. None when the invoice
        isn't posted, has no billterm, or the billterm has no
        discount configured.

        Returned dict shape::

            {
                "discount_days": int,
                "discount_percent": Decimal,
                "expected_discount": Decimal,  # in invoice currency
                "eligible_until": date,
                "currency": str,
            }

        ``expected_discount`` is computed off the pre-tax
        ``subtotal`` deliberately: tax is collected on behalf of the
        authority at the gross rate; discounting it would short the
        remittance.
        """
        if not _is_invoice_posted(inv):
            return None
        bt = self._get_invoice_billterm(book, inv)
        if bt is None:
            return None
        discount_days = int(bt.discountdays) if bt.discountdays else 0
        discount_pct = Decimal(str(bt.discount)) if bt.discount else Decimal("0")
        if discount_days <= 0 or discount_pct <= 0:
            return None

        # The window runs from the posting date, by the same rule as
        # the due date (C46): a window anchored on date_opened could
        # close before the document was even posted.
        posted = inv.date_posted
        if isinstance(posted, datetime):
            posted = posted.date()
        eligible_until = self._billterm_discount_date(bt, posted)

        # Pre-tax principal for discount calculation. Catch the rare
        # corrupted-entries case the same way other callers do.
        try:
            totals = self._get_invoice_entries_and_total(book, inv)
            subtotal = totals["subtotal"]
        except (ValueError, KeyError):
            return None

        # A credit note applied to the document takes its share of
        # the principal with it: what was credited back was never
        # going to be paid, early or otherwise. Measuring the
        # discount on the full subtotal regardless, a 1,000 invoice
        # with 900 credited and "2/10" terms REFUSED the correct 98
        # ("adjust amount to 80.00") and booked a 20.00 discount on
        # a 100 balance when 80 was paid (adversarial review
        # 2026-09-30, C47). Cash already paid does not reduce it: the
        # settling payment takes the whole discount, as before.
        credited_share = self._credited_share(book, inv)
        expected = (
            subtotal * (Decimal(1) - credited_share)
            * discount_pct / Decimal(100)
        ).quantize(_commodity_quantum(inv.currency), rounding=ROUND_HALF_UP)

        return {
            "discount_days": discount_days,
            "discount_percent": discount_pct,
            "expected_discount": expected,
            "eligible_until": eligible_until,
            "currency": inv.currency.mnemonic,
        }

    def _credited_share(self, book, inv) -> Decimal:
        """The fraction of a posted document's total that credit
        notes have settled (0 when none, 1 when all of it). A lot
        split is a credit application, not a payment, when the other
        leg of its transaction sits in a lot too — the lot-link
        transaction ``apply_credit_note`` writes, and desktop's
        (``_document_payments`` names its source the same way)."""
        settlement = self._document_settlement(book, inv)
        if settlement is None or settlement["grand_total"] <= 0:
            return Decimal(0)
        post_guid = inv.post_txn_guid
        doc_currency_guid = inv.currency_guid
        credited = Decimal(0)
        for split in settlement["lot"].splits:
            txn = split.transaction
            if txn.guid == post_guid or split.reconcile_state == "v":
                continue
            # Only a lot-LINK transaction is a credit application. A
            # payment that also fed a prepayment lot, or a desktop
            # payment covering several documents, has another leg in
            # a lot too and was counted as credit, shrinking the
            # early-payment discount (scoped review 2026-10-06, BM-2).
            if str(txn.get("trans-txn-type") or "") == "L" and any(
                o.lot is not None for o in txn.splits if o is not split
            ):
                credited += -settlement["sign"] * self._lot_split_amount(
                    split, doc_currency_guid,
                )
        share = credited / settlement["grand_total"]
        return min(max(share, Decimal(0)), Decimal(1))

    @staticmethod
    def _rate_from_post_transaction(post_txn, target_commodity):
        """Derive the exchange rate from post_txn currency to
        ``target_commodity`` from the post transaction's own splits:
        the ratio |quantity| / |value| on a split whose account
        commodity matches the target is the rate in force at posting.

        The explicit target matters: taking the FIRST
        non-invoice-currency split would, in a multi-cross-currency
        post (EUR invoice with USD income + GBP A/R), silently pick
        whichever split comes first.

        Returns the Decimal rate, or None if no matching split is
        present (caller falls back to the price table at post-date).
        """
        for s in post_txn.splits:
            if s.account.commodity != target_commodity:
                continue
            s_value = abs(Decimal(str(s.value)))
            s_quantity = abs(Decimal(str(s.quantity)))
            if s_value > 0:
                return s_quantity / s_value
        return None

    def _record_payment_price(
        self, book, doc_currency, pay_currency, doc_amount: Decimal,
        pay_amount: Decimal, when: date, *, cash_leaves: bool,
    ) -> None:
        """The price a cross-currency payment leaves for its day: the
        rate actually paid, through the exchange dialog's port
        (desktop specimen, 2026-09-30: a EUR 900 receivable settled
        with USD 1,000 left ``EUR/USD 10/9 user:xfer-dialog``).
        ``cash_leaves`` is the direction: a bill payment or a
        customer refund sends the pay currency out."""
        from fractions import Fraction

        from gnucash_mcp.book._piecash_shapes import _record_dialog_price

        doc = Fraction(doc_amount)
        paid = Fraction(pay_amount)
        if not doc or not paid:
            return
        if cash_leaves:
            frm, to, rate = pay_currency, doc_currency, abs(doc / paid)
        else:
            frm, to, rate = doc_currency, pay_currency, abs(paid / doc)
        try:
            default = self._require_default_currency(book)
        except Exception:
            default = None
        _record_dialog_price(
            book.session, frm, to, rate, _neutral_time(when), default,
        )
        self._invalidate_price_caches(book)

    def _compute_fx_gain_loss(
        self,
        book,
        *,
        inv,
        is_bill: bool,
        pay_acct,
        payment_amount: Decimal,
        pay_quantity: Decimal,
        parsed_date: date,
        exchange_rate: Decimal,
        fx_account: str | None,
        default_currency,
        discount_amount: Decimal = Decimal("0"),
        discount_quantity: Decimal | None = None,
        discount_commodity=None,
        dry_run: bool = False,
        txn_currency=None,
    ) -> dict | None:
        """Compute the realized FX gain/loss for a cross-currency payment.

        ``txn_currency`` is the payment transaction's currency. When
        it is the pay account's (desktop's rule,
        ``gncOwnerCreatePaymentLotSecs``) the FX split carries a real
        value in it — the drift itself, so the receivable/payable leg
        can be relieved at its carrying amount and the transaction
        balances in money. ``None`` or the invoice currency is the
        pre-2026-09-30 form the server still uses for a document
        posted to an account in another currency: value 0, the drift
        in the quantity alone. ``"value"`` in the result is that
        signed transaction-currency amount.

        ``dry_run=True`` computes identically but constructs no Split
        (``"split"`` is None) and resolves the FX account without
        side effects; ``"quantity"`` / ``"memo"`` carry what the
        split would hold, for rehearsal rendering.

        When ``pay_invoice`` settles a foreign-currency invoice and
        the rate moved between post-date and pay-date, the amount
        actually received/spent differs from what was recorded at
        posting. This helper computes that delta, converts it to the
        book default currency, and prepares the split
        ``pay_invoice`` appends to the payment transaction.

        Caller invariants: ``exchange_rate`` is non-None (the
        cross-currency path is already taken); ``pay_quantity`` and
        ``payment_amount`` are already quantized; ``inv.post_txn``
        exists.

        The discount leg (``discount_amount`` / ``discount_quantity``
        / ``discount_commodity``) carries the same drift as the
        payment leg — ``discount × (pay_rate − post_rate)`` is
        realized FX too; leaving it unbooked puts assets ≠ equity by
        that amount on any cross-currency discount settlement.

        Returns:
            ``None`` when no FX split should be booked: no
            rate-at-post available (post txn had no matching split
            and no price on the post date — the payment still
            records; the delta just isn't surfaced), or the delta is
            below the default currency's smallest unit. Otherwise::

                {
                    "split": piecash.Split,     # ready to append
                    "fx_diff_default": Decimal, # signed, default ccy
                    "fx_acct": piecash.Account,
                    "fx_notice": str | None,    # multi-candidate fallback
                }

            Sign convention on ``fx_diff_default``: positive means
            the pay-side commodity received more units than expected
            at the post-date rate — a gain for customer invoices, a
            loss for vendor bills. The Split's ``quantity`` sign
            flips so the account is credited (gain) or debited
            (loss) conventionally.
        """
        # Rate at posting: prefer the post transaction's own splits
        # (if the price table was re-quoted after posting, realized
        # gain must still use the original posting rate); fall back
        # to the price table at post-date when the post txn has no
        # split in ``pay_acct.commodity`` (third-currency pay account).
        rate_at_post = self._rate_from_post_transaction(
            inv.post_txn, pay_acct.commodity,
        )
        if rate_at_post is None:
            post_date_obj = inv.post_txn.post_date
            if hasattr(post_date_obj, "date") and callable(
                post_date_obj.date
            ):
                post_date_obj = post_date_obj.date()
            rate_at_post = self._find_exchange_rate(
                book,
                from_commodity=inv.currency,
                to_commodity=pay_acct.commodity,
                as_of=post_date_obj,
            )
        if rate_at_post is None:
            return None

        # ``expected_at_post`` is in pay-account commodity (we'll
        # subtract pay_quantity from it). Quantize to that commodity's
        # smallest fraction.
        expected_at_post = (
            payment_amount * rate_at_post
        ).quantize(_commodity_quantum(pay_acct.commodity))
        fx_diff_pay = pay_quantity - expected_at_post

        # Convert to book default before booking: the FX account's
        # commodity is the default, so a quantity in any other
        # commodity (book=USD, invoice=EUR, pay=GBP: a £5 gain)
        # would render as "$5" — silently wrong.
        if pay_acct.commodity != default_currency:
            pay_to_default_rate = self._find_exchange_rate(
                book,
                from_commodity=pay_acct.commodity,
                to_commodity=default_currency,
                as_of=parsed_date,
            )
            if pay_to_default_rate is None:
                # Missing third-currency rate: skip the FX booking
                # gracefully (mirror the rate_at_post branch above).
                # Raising here would block the entire payment over
                # an unsurfaced gain/loss split — worse than
                # omitting it.
                return None
            fx_diff_default = (
                fx_diff_pay * pay_to_default_rate
            ).quantize(_commodity_quantum(default_currency))
        else:
            fx_diff_default = fx_diff_pay
        # The same drift in the transaction's currency, when that is
        # the pay account's: the payment leg is already in it.
        in_pay_currency = (
            txn_currency is not None and txn_currency == pay_acct.commodity
        )
        fx_diff_txn = fx_diff_pay if in_pay_currency else Decimal("0")

        # Discount leg: booked at the pay-date rate while the A/R it
        # relieved was carried at the post-date rate — the difference
        # is realized FX. Skipped when the discount is in the invoice
        # currency (no drift) or a needed rate is missing.
        if (
            discount_amount > 0
            and discount_quantity is not None
            and discount_commodity is not None
            and discount_commodity != inv.currency
        ):
            rate_at_post_disc = self._rate_from_post_transaction(
                inv.post_txn, discount_commodity,
            )
            if rate_at_post_disc is None:
                post_date_obj = inv.post_txn.post_date
                if hasattr(post_date_obj, "date") and callable(
                    post_date_obj.date
                ):
                    post_date_obj = post_date_obj.date()
                rate_at_post_disc = self._find_exchange_rate(
                    book,
                    from_commodity=inv.currency,
                    to_commodity=discount_commodity,
                    as_of=post_date_obj,
                )
            if rate_at_post_disc is not None:
                expected_disc_at_post = (
                    discount_amount * rate_at_post_disc
                ).quantize(_commodity_quantum(discount_commodity))
                diff_disc = discount_quantity - expected_disc_at_post
                if in_pay_currency:
                    if discount_commodity == pay_acct.commodity:
                        fx_diff_txn += diff_disc
                    else:
                        disc_to_txn = self._find_exchange_rate(
                            book,
                            from_commodity=discount_commodity,
                            to_commodity=pay_acct.commodity,
                            as_of=parsed_date,
                        )
                        if disc_to_txn is not None:
                            fx_diff_txn += (
                                diff_disc * disc_to_txn
                            ).quantize(_commodity_quantum(pay_acct.commodity))
                if discount_commodity != default_currency:
                    disc_to_default = self._find_exchange_rate(
                        book,
                        from_commodity=discount_commodity,
                        to_commodity=default_currency,
                        as_of=parsed_date,
                    )
                    if disc_to_default is not None:
                        fx_diff_default += (
                            diff_disc * disc_to_default
                        ).quantize(_commodity_quantum(default_currency))
                else:
                    fx_diff_default += diff_disc

        # Skip booking the FX split when the realized delta is below
        # the smallest representable unit in the FX account's
        # commodity (e.g., $0.01 for USD, ¥0 for JPY).
        if abs(fx_diff_default) < _commodity_quantum(default_currency):
            return None

        fx_acct, fx_notice = self._get_or_create_fx_account(
            book, fx_account=fx_account, dry_run=dry_run,
        )

        # Customer (is_bill=False): received more → gain → credit
        # income (quantity = -fx_diff for gain, +|fx_diff| for loss).
        # Vendor bill (is_bill=True): spent more → loss → debit income
        # (quantity = +fx_diff for loss, -|fx_diff| for gain).
        quantity_sign = 1 if is_bill else -1
        is_loss = (
            (is_bill and fx_diff_default > 0)
            or (not is_bill and fx_diff_default < 0)
        )
        fx_quantity = quantity_sign * fx_diff_default
        if not in_pay_currency:
            fx_value = Decimal("0")
        elif fx_acct.commodity == txn_currency:
            # Same currency as the transaction: value IS quantity.
            fx_value = fx_quantity
        else:
            fx_value = quantity_sign * fx_diff_txn
        fx_memo = (
            f"FX {'loss' if is_loss else 'gain'} on invoice "
            f"{inv.id}: post-rate {rate_at_post:.4f}, pay-rate "
            f"{_format_rate(exchange_rate)}"
        )
        split = None
        if not dry_run:
            split = _new_split(
                fx_acct, fx_value, fx_quantity,
                txn_currency if in_pay_currency else inv.currency,
                memo=fx_memo,
                action="Payment",
            )
        return {
            "split": split,
            "fx_diff_default": fx_diff_default,
            "fx_acct": fx_acct,
            "fx_notice": fx_notice,
            "quantity": fx_quantity,
            "value": fx_value,
            "memo": fx_memo,
        }

    @staticmethod
    def _find_employee(book, employee_id: str):
        """Find an employee by their human-readable ID (e.g., '000001')."""
        from piecash.business.person import Employee
        return BusinessMixin._exact(
            book.session.query(Employee).filter_by(id=employee_id),
            "id", employee_id,
        )

    @staticmethod
    def _find_job(book, job_id: str):
        """Find a job by its human-readable ID (e.g., '000001').

        Unlike invoices, job IDs are unambiguous across owner types
        — a single ``counter_job`` advances for customer and vendor
        jobs alike.
        """
        from piecash.business.invoice import Job
        return BusinessMixin._exact(
            book.session.query(Job).filter_by(id=job_id), "id", job_id,
        )

    @staticmethod
    def _find_taxtable(book, name: str):
        """Find a Taxtable by exact name.

        Taxtable names are unique book-wide — no per-jurisdiction
        namespace. Returns None if not found; callers raise.
        """
        from piecash.business.tax import Taxtable
        # Never a hidden copy: desktop makes one (same name,
        # ``invisible`` 1, ``parent`` set) when it posts a document,
        # and a name lookup that returned it would attach new lines
        # to a frozen table and edit the wrong row.
        return BusinessMixin._exact(
            book.session.query(Taxtable).filter(
                Taxtable.name == name,
                Taxtable.invisible == 0,
                Taxtable.parent_guid.is_(None),
            ),
            "name", name,
        )

    @staticmethod
    def _find_taxtable_by_guid(book, guid: str):
        """Find a Taxtable by full GUID. Caller passes a 32-char hex
        string (resolved via :meth:`_resolve_guid` upstream when the
        input was a short prefix). Returns None if not found.
        """
        from piecash.business.tax import Taxtable
        return book.session.query(Taxtable).filter_by(guid=guid).first()

    @staticmethod
    def _find_job_by_guid(book, guid: str):
        """Find a job by GUID. Used to resolve invoice→job links
        where the invoice's ``owner_guid`` (with owner_type=3)
        points at the job."""
        from piecash.business.invoice import Job
        return book.session.query(Job).filter_by(guid=guid).first()

    @staticmethod
    def _parse_owner_type(owner_type: str | None) -> int | None:
        """Map an owner_type string to its piecash integer code.

        ``None`` → ``None`` (no filter); ``"customer"`` → 2;
        ``"vendor"`` → 4; ``"employee"`` → 5 (the third counterparty
        type in piecash's polymorphic invoice table). Anything else
        raises ``ValueError`` naming the valid options.
        """
        if owner_type is None:
            return None
        if owner_type == "customer":
            return 2
        if owner_type == "vendor":
            return 4
        if owner_type == "employee":
            return 5
        raise ValueError(
            f"Invalid party_type {owner_type!r}. "
            f"Must be 'customer', 'vendor', or 'employee'."
        )

    @staticmethod
    def _find_invoice(book, invoice_id: str, owner_type: int | None = None):
        """Find an invoice/bill by human-readable ID.

        On SQLite books, self-heals malformed ``date_posted=''``
        values to NULL before the ORM query runs: piecash's
        ``_DateTime`` TypeDecorator hard-crashes loading a row whose
        ``date_posted`` is an empty string (a state some persistence
        paths leave on auto-id'd bills), blocking every subsequent
        invoice operation. piecash exposes no readonly flag, so the
        heal is attempted on every SQLite lookup and the try/except
        absorbs the failure on readonly sessions — one write
        operation heals the book permanently.

        PostgreSQL and MySQL books skip the heal: an empty string can
        only reach a datetime column under SQLite's dynamic typing,
        and on PostgreSQL the comparison itself is fatal (see the
        guard below).

        Args:
            book: piecash Book instance.
            invoice_id: Human-readable ID (e.g., '000001').
            owner_type: Filter by owner type (2=customer, 4=vendor).
                        None requires the ID to be unambiguous —
                        see Raises.

        Raises:
            ValueError: When ``owner_type=None`` and the ID matches
                multiple documents. Customer and vendor sequences
                share one ``invoices`` table, so collisions are
                normal; returning whichever row surfaces first would
                silently route writes to the wrong document. The
                error lists candidates so the caller can pass
                ``owner_type``.
        """
        from piecash.business.invoice import Invoice
        from sqlalchemy import text

        # SQLite-only. PostgreSQL types ``date_posted`` as
        # ``timestamp`` and rejects the ``''`` literal outright:
        # psycopg2 raises InvalidDatetimeFormat, which aborts the
        # whole transaction, so the ORM query below then failed with
        # InFailedSqlTransaction — every get/post/pay/entry on every
        # invoice, on every PostgreSQL book, with an error naming the
        # wrong statement. Found and fixed by @JamesRao98 on the
        # 10xtechnology fork.
        if _dialect_name(book) == "sqlite":
            try:
                # Look before writing. The UPDATE ran on every lookup,
                # in read-only sessions too, and an UPDATE takes
                # SQLite's RESERVED lock whether or not a row matches:
                # every document READ held GnuCash desktop out of the
                # file until it finished (adversarial review
                # 2026-09-30, DS-12).
                stale = book.session.execute(
                    text(
                        "SELECT 1 FROM invoices WHERE date_posted = '' "
                        "LIMIT 1"
                    )
                ).first()
                if stale is not None:
                    book.session.execute(
                        text(
                            "UPDATE invoices SET date_posted = NULL "
                            "WHERE date_posted = ''"
                        )
                    )
                    book.session.flush()
            except Exception:
                # Best-effort heal — readonly sessions, locked
                # connections, and other rare failures fall through;
                # never break a lookup over a self-heal attempt. The
                # rollback keeps "fall through" honest on a backend
                # that aborts the transaction on error.
                _rollback_if_aborted(book.session)

        query = book.session.query(Invoice).filter(Invoice.id == invoice_id)
        if owner_type is not None:
            # An owner_type=2/4 lookup must match BOTH direct
            # documents AND job-attached ones (owner_type=3 whose
            # Job carries the requested owner_type) — without the
            # job-GUID subquery, every owner_type-filtered tool
            # fails "not found" on job-attached invoices. Employee
            # (owner_type=5) is exempt: piecash jobs are
            # customer/vendor only.
            return BusinessMixin._exact(
                query.filter(
                    BusinessMixin._document_owner_clause(
                        book, owner_type=owner_type,
                    )
                ),
                "id", invoice_id,
            )

        # owner_type=None: pull all matches and fail loud on
        # collision rather than returning a row-order-dependent pick.
        # Exact matches only (see ``_exact``).
        matches = [m for m in query.all() if m.id == invoice_id]
        if len(matches) <= 1:
            return matches[0] if matches else None

        candidates = []
        # Collisions can include vouchers — label all three types.
        _COLLISION_LABELS = {
            2: "customer invoice",
            4: "vendor bill",
            5: "employee voucher",
        }
        for m in matches:
            label = _COLLISION_LABELS.get(
                m.owner_type, f"unknown owner_type={m.owner_type}",
            )
            currency = m.currency.mnemonic if m.currency else "?"
            candidates.append(f"{label} (currency={currency})")
        raise ValueError(
            f"Found {len(matches)} documents with ID {invoice_id!r}: "
            f"{', '.join(candidates)}. Narrow the lookup with "
            f"document_type ('invoice', 'bill', or 'voucher') or "
            f"party_type ('customer', 'vendor', or 'employee')."
        )

    @staticmethod
    def _address_to_dict(entity) -> dict:
        """Build an address dict from a piecash Customer/Vendor,
        omitting empty fields and dropping ``fax`` entirely.

        Returns {} when no address data is set — caller should drop
        the whole "address" key rather than emit an empty dict.

        ``fax`` is write-only by design: the create/update paths
        accept and store it, but it never round-trips back through
        this serializer.
        """
        fields = {
            "name": entity.addr_name,
            "addr1": entity.addr_addr1,
            "addr2": entity.addr_addr2,
            "addr3": entity.addr_addr3,
            "addr4": entity.addr_addr4,
            "phone": entity.addr_phone,
            "email": entity.addr_email,
        }
        return {k: v for k, v in fields.items() if v}

    @staticmethod
    def _customer_to_dict(customer) -> dict:
        """Convert a piecash Customer to a serializable dict.

        Business-object GUIDs are omitted from responses: every
        consumer addresses these entities by human-readable ``id``,
        so the 32-char GUID is dead weight. The same rule covers
        vendor, employee, job, billterm, taxtable, invoice, and
        entry response shapes.
        """
        result = {
            "id": customer.id,
            "name": customer.name,
            "currency": customer.currency.mnemonic if customer.currency else None,
            "notes": customer.notes or "",
            "active": bool(customer.active),
        }
        address = BusinessMixin._address_to_dict(customer)
        if address:
            result["address"] = address
        return result

    @staticmethod
    def _vendor_to_dict(vendor) -> dict:
        """Convert a piecash Vendor to a serializable dict.

        ``guid`` omitted — see _customer_to_dict for the rationale.
        """
        result = {
            "id": vendor.id,
            "name": vendor.name,
            "currency": vendor.currency.mnemonic if vendor.currency else None,
            "notes": vendor.notes or "",
            "active": bool(vendor.active),
        }
        address = BusinessMixin._address_to_dict(vendor)
        if address:
            result["address"] = address
        return result

    @staticmethod
    def _employee_to_dict(employee) -> dict:
        """Convert a piecash Employee to a serializable dict.

        Employee's schema has no ``notes`` column (unlike Customer/
        Vendor), so the response omits the key. Employee-specific
        fields (``acl``/``language``/``workday``/``rate``) are not
        serialized. ``guid`` omitted — see _customer_to_dict.
        """
        result = {
            "id": employee.id,
            "name": employee.name,
            "currency": employee.currency.mnemonic if employee.currency else None,
            "active": bool(employee.active),
        }
        address = BusinessMixin._address_to_dict(employee)
        if address:
            result["address"] = address
        return result

    @staticmethod
    def _customer_to_compact_line(customer) -> str:
        """One-line compact: 'id  name  currency'."""
        return f"{customer.id}\t{_tsv_cell(customer.name)}\t{customer.currency.mnemonic}"

    @staticmethod
    def _vendor_to_compact_line(vendor) -> str:
        """One-line compact: 'id  name  currency'."""
        return f"{vendor.id}\t{_tsv_cell(vendor.name)}\t{vendor.currency.mnemonic}"

    @staticmethod
    def _employee_to_compact_line(employee) -> str:
        """One-line compact: 'id  name  currency'."""
        return f"{employee.id}\t{_tsv_cell(employee.name)}\t{employee.currency.mnemonic}"

    @staticmethod
    def _job_to_dict(job, owner_name: str | None = None) -> dict:
        """Convert a piecash Job to a serializable dict.

        The stored ``owner_type`` (2/4) is surfaced as the
        human-readable string for symmetry with other owner-typed
        responses. ``owner_name`` is resolved by the caller (a
        staticmethod can't query the session). ``guid`` omitted.
        """
        return {
            "id": job.id,
            "name": job.name,
            "reference": job.reference or "",
            "active": bool(job.active),
            # ``party_type``: the tool-surface name (create_job takes
            # party_type), so the field a client is handed round-trips.
            "party_type": (
                "customer" if job.owner_type == 2 else "vendor"
            ),
            "owner_name": owner_name,
        }

    @staticmethod
    def _job_to_compact_line(job, owner_name: str | None = None) -> str:
        """One-line compact: ``id  name  CUSTOMER/VENDOR  owner_name``.

        The owner tag is what a bookkeeper scans for — customer jobs
        are revenue-side, vendor jobs cost-side. Active state isn't
        shown; list_jobs filters by active_only upstream.
        """
        owner_tag = (
            "CUSTOMER" if job.owner_type == 2 else "VENDOR"
        )
        owner_str = _tsv_cell(owner_name) or "?"
        ref_part = (
            f"  ref:{_tsv_cell(job.reference)}" if job.reference else ""
        )
        return (
            f"{job.id}\t{_tsv_cell(job.name)}\t{owner_tag}\t"
            f"{owner_str}{ref_part}"
        )

    @staticmethod
    def _billterm_to_dict(bt) -> dict:
        """Convert a Billterm to a serializable dict.

        ``guid`` omitted — billterms are addressed by ``name``.
        """
        return {
            "name": bt.name,
            "description": bt.description or "",
            "type": bt.type,
            "due_days": bt.duedays,
            "discount_days": bt.discountdays if bt.discountdays else 0,
            "discount": str(bt.discount) if bt.discount else "0",
        }

    @staticmethod
    def _taxtable_entry_to_dict(
        tte,
        account_paths: dict | None = None,
    ) -> dict:
        """Serialize a TaxtableEntry to a dict.

        When ``account_paths`` (``{account_guid: fullname}``) is
        given, the entry's ``account`` field is the resolved path;
        otherwise the raw GUID appears as ``account_guid``. Same
        pattern as ``_entry_to_dict``.
        """
        result = {
            "id": tte.id,
            "type": tte.type,
            "amount": str(tte.amount),
        }
        if account_paths is not None:
            result["account"] = account_paths.get(
                tte.account_guid, tte.account_guid,
            )
        else:
            result["account_guid"] = tte.account_guid
        return result

    @staticmethod
    def _taxtable_to_dict(
        tt,
        account_paths: dict | None = None,
        refcount: int | None = None,
    ) -> dict:
        """Serialize a Taxtable to a dict.

        ``account_paths`` is pre-built by the caller (one query
        rather than N). ``refcount``, when given, replaces the
        stored ``Taxtable.refcount`` column in the response — the
        stored value tracks GnuCash desktop's bookkeeping; the
        SQL-computed value is authoritative for lifecycle checks.
        """
        entries = [
            BusinessMixin._taxtable_entry_to_dict(
                e, account_paths=account_paths,
            )
            for e in tt.entries
        ]
        # ``guid`` omitted — taxtables are addressed by ``name``.
        return {
            "name": tt.name,
            "refcount": (
                refcount if refcount is not None else tt.refcount
            ),
            "entries": entries,
        }

    @staticmethod
    def _decimal_to_num_denom(value: Decimal) -> tuple[int, int]:
        """Convert a Decimal to numerator/denominator pair.

        E.g., ``Decimal("25.50")`` → ``(2550, 100)``.

        Normalizes through ``Decimal(str(value))`` first: a
        scientific-notation Decimal (``1.5E-3``) reports the
        scientific exponent in ``as_tuple().exp``, not the printed
        decimal places. Unreachable from current call sites, but
        the normalization keeps the helper safe in isolation.
        """
        value = Decimal(str(value))
        sign, digits, exp = value.as_tuple()
        if exp < 0:
            denom = 10 ** (-exp)
            num = int(value * denom)
        else:
            num = int(value)
            denom = 1
        return num, denom

    @staticmethod
    def _invoice_to_dict(
        invoice,
        entries=None,
        owner_name: str | None = None,
        applies_to: dict | None = None,
        job: dict | None = None,
        tax_summary: dict | None = None,
    ) -> dict:
        """Convert a piecash Invoice to a serializable dict.

        Dropped fields: numeric ``owner_type`` (redundant with
        ``type``), ``is_posted`` (derivable from ``date_posted``),
        ``owner_guid`` (replaced by caller-resolved ``owner_name``),
        ``guid``.

        Conditional keys — emitted only when set, so normal
        documents keep their original shape: ``is_credit_note`` /
        ``applies_to`` (credit notes), ``job`` (job-attached
        invoices), ``entries``, ``tax_summary``.

        For job-attached invoices the ``type`` field stays semantic
        (invoice/bill per the job's underlying customer/vendor); the
        ``job`` kwarg carries the caller's resolution (a staticmethod
        can't query the session), and ``owner_name`` is the
        underlying counterparty via ``_find_invoice_owner_by_guid``.
        """
        if invoice.owner_type == 3 and job is not None:
            # job['party_type'] is the string form from the caller.
            type_field = (
                "invoice" if job.get("party_type") == "customer"
                else "bill"
            )
        else:
            type_field = BusinessMixin._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                invoice.owner_type, "invoice",
            )

        # ``guid`` omitted — invoices are addressed by ``id``.
        result = {
            "id": invoice.id,
            "type": type_field,
            "owner_name": owner_name,
            "date_opened": (
                str(_safe_invoice_date(invoice, "date_opened").date())
                if _safe_invoice_date(invoice, "date_opened") else None
            ),
            "date_posted": (
                str(_safe_invoice_date(invoice, "date_posted").date())
                if _safe_invoice_date(invoice, "date_posted") else None
            ),
            "notes": invoice.notes or "",
            "active": bool(invoice.active),
            "currency": invoice.currency.mnemonic if invoice.currency else None,
        }
        # ``applies_to`` further requires the link to be set —
        # floating credit notes are unusual but valid.
        if BusinessMixin._get_is_credit_note(invoice):
            # ``type`` must agree with the delete/unpost responses,
            # which already report credit notes as their own type —
            # owner_type alone can't see the slot.
            result["type"] = "credit_note"
            result["is_credit_note"] = True
            if applies_to:
                result["applies_to"] = applies_to
        if job is not None:
            result["job"] = {"id": job["id"], "name": job["name"]}
        if entries is not None:
            result["entries"] = entries
        if tax_summary is not None:
            result["tax_summary"] = tax_summary
        return result

    def _invoice_to_compact_line(self, book, invoice) -> str:
        """One-line compact format with action columns:

            ``id  TYPE  owner_name  CCY total  date_opened  status``

        Owner and total are what make a hundred-invoice list
        scannable; currency keeps multi-currency books unambiguous.
        """
        # Type tag: INV/BILL/VCHR per owner_type, "(CN)" suffix for
        # credit notes (greppable, and preserves the owner-side info
        # a bare CN tag would hide). Job-attached invoices tag by
        # the underlying side — one Job lookup via
        # ``_resolve_owner_type_and_job`` feeds both the tag and the
        # job annotation.
        effective_ot, job = self._resolve_owner_type_and_job(
            book, invoice,
        )
        inv_type = self._OWNER_TYPE_TO_COMPACT_TAG.get(
            effective_ot, "INV"
        )
        if self._get_is_credit_note(invoice):
            inv_type = f"{inv_type} (CN)"
        opened = _safe_invoice_date(invoice, "date_opened")
        date_str = (
            str(opened.date()) if opened else "n/a"
        )
        # ``_find_invoice_owner_by_guid`` dispatches on owner_type,
        # chasing owner_type=3 through the Job to the counterparty.
        owner = self._find_invoice_owner_by_guid(
            book, invoice.owner_type, invoice.owner_guid,
        )
        owner_name = owner.name if owner else "?"

        # Job ID (not name) keeps the owner column narrow; the
        # name surfaces in get_job if needed.
        if job is not None:
            owner_name = f"{owner_name} (job:{job.id})"

        # Total: what a posted document was booked at (the
        # settlement's), the entries' sum for a draft. Falls back to
        # "?" when entries can't be loaded — keeps the row legible
        # even on data-corruption edge cases.
        status, settlement = self._document_status(
            book, invoice, is_bill=self._is_bill_side(effective_ot),
        )
        try:
            if settlement is not None:
                grand_total = settlement["grand_total"]
            else:
                grand_total = self._get_invoice_entries_and_total(
                    book, invoice,
                )["grand_total"]
            ccy = (
                invoice.currency.mnemonic
                if invoice.currency else ""
            )
            if grand_total == int(grand_total):
                amount_str = f"{ccy} {int(grand_total):,}".strip()
            else:
                amount_str = (
                    f"{ccy} "
                    f"{_format_amount(grand_total, invoice.currency, separators=True)}"
                ).strip()
        except ValueError:
            # A draft with no lines yet comes to nothing (scoped
            # review 2026-10-06, IN-19).
            amount_str = (
                f"{getattr(invoice.currency, 'mnemonic', '')} "
                f"{_format_amount(Decimal(0), invoice.currency, separators=True)}"
            ).strip()
        except (AttributeError, TypeError):
            # Limited to the predictable shapes "?" is right for —
            # a bare ``except Exception`` would swallow programming
            # errors (KeyError/NameError) silently too.
            amount_str = "?"

        return (
            f"{invoice.id}\t{inv_type}\t{_tsv_cell(owner_name)}\t{amount_str}\t"
            f"{date_str}\t{status}"
        )

    @staticmethod
    def _entry_to_dict(
        entry_row,
        is_bill: bool = False,
        account_paths: dict | None = None,
        taxtable_names: dict | None = None,
        is_credit_note: bool = False,
    ) -> dict:
        """Convert an entry row (from raw SQL) to a serializable dict.

        ``is_bill`` selects the ``b_*`` vs ``i_*`` column group.
        ``account_paths`` / ``taxtable_names`` are caller-built
        GUID→name maps (one query per invoice, not per entry); when
        present the response carries readable names, otherwise raw
        GUIDs. Tax fields are emitted only when the entry is
        taxable, so non-tax entries keep their original shape.
        """
        q_num = entry_row.quantity_num or 0
        q_denom = entry_row.quantity_denom or 1
        quantity = Decimal(q_num) / Decimal(q_denom)
        if is_credit_note:
            # Stored negated (gncEntryGetDocQuantity negates back).
            quantity = -quantity

        if is_bill:
            p_num = entry_row.b_price_num or 0
            p_denom = entry_row.b_price_denom or 1
            acct_guid = entry_row.b_acct
            taxable = bool(entry_row.b_taxable)
            tax_included = bool(entry_row.b_taxincluded)
            taxtable_guid = entry_row.b_taxtable
        else:
            p_num = entry_row.i_price_num or 0
            p_denom = entry_row.i_price_denom or 1
            acct_guid = entry_row.i_acct
            taxable = bool(entry_row.i_taxable)
            tax_included = bool(entry_row.i_taxincluded)
            taxtable_guid = entry_row.i_taxtable

        price = Decimal(p_num) / Decimal(p_denom)
        total = quantity * price

        # Raw SQL returns date as string; handle both str and datetime
        raw_date = entry_row.date
        if raw_date is None:
            date_str = None
        elif isinstance(raw_date, str):
            date_str = raw_date[:10]
        else:
            date_str = str(raw_date.date())

        # ``guid`` omitted — entries have no standalone tool surface.
        result = {
            "date": date_str,
            "description": entry_row.description or "",
            "quantity": str(quantity),
            "price": str(price),
            "total": str(total),
        }
        # Conditional keys — plain entries keep their shape.
        if not is_bill and (entry_row.i_discount_num or 0) != 0:
            # Only desktop writes a line discount; the document total
            # applies it (``_entry_math``), so the line must show it
            # or ``total`` beside the document total reads as an error.
            disc = Decimal(entry_row.i_discount_num) / Decimal(
                entry_row.i_discount_denom or 1
            )
            result["discount"] = str(disc)
            result["discount_type"] = (
                "value" if entry_row.i_disc_type == _entry_math.AMT_VALUE
                else "percent"
            )
            result["discount_how"] = (
                entry_row.i_disc_how
                if entry_row.i_disc_how in (
                    _entry_math.DISC_SAMETIME, _entry_math.DISC_POSTTAX,
                ) else _entry_math.DISC_PRETAX
            ).lower()
        if entry_row.notes:
            result["notes"] = entry_row.notes
        if entry_row.action:
            result["action"] = entry_row.action

        if account_paths is not None and acct_guid:
            # Surface the readable path. Falls back to the
            # raw GUID when a stale entry references a deleted account.
            result["account"] = account_paths.get(
                acct_guid, acct_guid,
            )
        else:
            result["account_guid"] = acct_guid or ""

        if taxable:
            result["taxable"] = True
            result["tax_included"] = tax_included
            if taxtable_guid:
                if taxtable_names is not None:
                    result["taxtable"] = taxtable_names.get(
                        taxtable_guid, taxtable_guid,
                    )
                else:
                    result["taxtable_guid"] = taxtable_guid
        return result

    # gnc-engine.h, verbatim — the link GnuCash walks from a posting
    # transaction or its lot back to the invoice (register "Jump to
    # Invoice", the lot viewer, Process Payment's open-lot list):
    #   #define GNC_INVOICE_ID    "gncInvoice"
    #   #define GNC_INVOICE_GUID  "invoice-guid"
    # On disk: a `gncInvoice` frame row on the object, and a GUID row
    # named by the FULL path on the frame's guid. Before 1.5 the child
    # was named `invoice`, which desktop never reads; the sweep below
    # renames it on the next business write.
    _GNC_INVOICE_ID = "gncInvoice"
    _GNC_INVOICE_GUID = "invoice-guid"
    _GNC_INVOICE_LINK = "gncInvoice/invoice-guid"
    # Two spellings of the pre-1.5 child. The server wrote the bare
    # ``invoice``; GnuCash desktop, on its next save of such a book,
    # re-serializes every child under the frame's full path — so a
    # book that has been through desktop since 1.2 carries
    # ``gncInvoice/invoice`` instead (found on the MariaDB loop, where
    # Save As did exactly that to all 108 of Alex's links). Neither is
    # the key desktop reads; both are renamed.
    _LEGACY_INVOICE_LINKS = ("invoice", "gncInvoice/invoice")
    _LEGACY_INVOICE_LINK = "invoice"

    @staticmethod
    def _write_gncinvoice_slot(book, obj_guid: str, invoice_guid: str):
        """Write the gncInvoice frame + GUID link from an object (the
        posting transaction, its lot) to its invoice, in GnuCash's
        own two-row shape:

          Row 1: obj_guid=<parent>, name='gncInvoice', slot_type=9
                 (FRAME), guid_val=<frame_guid>
          Row 2: obj_guid=<frame_guid>, name='gncInvoice/invoice-guid',
                 slot_type=5 (GUID), guid_val=<invoice_guid>
        """
        import uuid
        from piecash.kvp import Slot, KVP_Type

        frame_guid = uuid.uuid4().hex
        book.session.execute(
            Slot.__table__.insert().values(
                obj_guid=obj_guid,
                name="gncInvoice",
                slot_type=KVP_Type.KVP_TYPE_FRAME,
                guid_val=frame_guid,
            )
        )
        _verify_composite_write(
            book.session, Slot.__table__,
            {"obj_guid": obj_guid, "name": "gncInvoice"},
            f"gncInvoice frame slot for {obj_guid[:8]}",
        )
        book.session.execute(
            Slot.__table__.insert().values(
                obj_guid=frame_guid,
                name=BusinessMixin._GNC_INVOICE_LINK,
                slot_type=KVP_Type.KVP_TYPE_GUID,
                guid_val=invoice_guid,
            )
        )
        _verify_composite_write(
            book.session, Slot.__table__,
            {"obj_guid": frame_guid, "name": BusinessMixin._GNC_INVOICE_LINK},
            f"gncInvoice ref slot for frame {frame_guid[:8]}",
        )


    # ── Payment lots: a party's money with no document on it ─────────
    #
    # gncOwner.c, verbatim — how a lot says whose it is when no
    # document claims it (the excess of an overpayment, a payment
    # received ahead of its invoice, the payments left behind when a
    # document is unposted):
    #   #define GNC_OWNER_ID    "gncOwner"
    #   #define GNC_OWNER_TYPE  "owner-type"
    #   #define GNC_OWNER_GUID  "owner-guid"
    # ``gncOwnerAttachToLot`` writes the type as a gint64 and the GUID
    # as a GUID under the ``gncOwner`` frame (gnc-lot.cpp
    # PROP_OWNER_TYPE / PROP_OWNER_GUID). On disk, like the invoice
    # link: a frame row on the lot, the two children named by their
    # FULL path on the frame's guid. Pinned row for row against the
    # engine by tests/test_parity_prepayment.py.
    _GNC_OWNER_ID = "gncOwner"
    _GNC_OWNER_TYPE = "gncOwner/owner-type"
    _GNC_OWNER_GUID = "gncOwner/owner-guid"

    @staticmethod
    def _attach_owner_to_lot(
        book, lot_guid: str, owner_type: int, owner_guid: str,
    ) -> None:
        """``gncOwnerAttachToLot``: mark a lot as a party's."""
        import uuid
        from piecash.kvp import Slot, KVP_Type

        frame_guid = uuid.uuid4().hex
        book.session.execute(
            Slot.__table__.insert().values(
                obj_guid=lot_guid,
                name="gncOwner",
                slot_type=KVP_Type.KVP_TYPE_FRAME,
                guid_val=frame_guid,
            )
        )
        _verify_composite_write(
            book.session, Slot.__table__,
            {"obj_guid": lot_guid, "name": "gncOwner"},
            f"gncOwner frame slot for lot {lot_guid[:8]}",
        )
        book.session.execute(
            Slot.__table__.insert().values(
                obj_guid=frame_guid,
                name=BusinessMixin._GNC_OWNER_TYPE,
                slot_type=KVP_Type.KVP_TYPE_GINT64,
                int64_val=int(owner_type),
            )
        )
        _verify_composite_write(
            book.session, Slot.__table__,
            {"obj_guid": frame_guid, "name": BusinessMixin._GNC_OWNER_TYPE},
            f"gncOwner type slot for frame {frame_guid[:8]}",
        )
        book.session.execute(
            Slot.__table__.insert().values(
                obj_guid=frame_guid,
                name=BusinessMixin._GNC_OWNER_GUID,
                slot_type=KVP_Type.KVP_TYPE_GUID,
                guid_val=owner_guid,
            )
        )
        _verify_composite_write(
            book.session, Slot.__table__,
            {"obj_guid": frame_guid, "name": BusinessMixin._GNC_OWNER_GUID},
            f"gncOwner guid slot for frame {frame_guid[:8]}",
        )

    @staticmethod
    def _document_lot_guids(book) -> set[str]:
        """GUIDs of every object that carries a LIVE document link —
        a ``gncInvoice`` frame with a GUID inside it
        (``gncInvoiceGetInvoiceFromLot`` reads the child, not the
        frame). The frame alone is not a link: desktop leaves it
        behind, empty, on a lot it has unposted."""
        from sqlalchemy import text

        return {
            r[0] for r in book.session.execute(
                text(
                    "SELECT f.obj_guid FROM slots f "
                    "JOIN slots c ON c.obj_guid = f.guid_val "
                    "AND c.slot_type = 5 "
                    "WHERE f.name = 'gncInvoice' AND f.slot_type = 9"
                ),
            ).fetchall()
        }

    @staticmethod
    def _detach_invoice_from_lot(book, lot) -> None:
        """``gncInvoiceDetachFromLot``: take the document link off a
        lot, by raw SQL (the link is a GUID slot; see
        ``_strip_guid_slots`` for why the ORM must not delete it).
        The engine clears the value and leaves the ``gncInvoice``
        frame standing, empty; so does this."""
        from piecash.kvp import Slot
        from sqlalchemy import text

        frames = [
            r[0] for r in book.session.execute(
                text(
                    "SELECT guid_val FROM slots WHERE obj_guid = :g "
                    "AND name = 'gncInvoice' AND slot_type = 9"
                ),
                {"g": lot.guid},
            ).fetchall() if r[0]
        ]
        for frame in frames:
            book.session.execute(
                Slot.__table__.delete().where(
                    Slot.__table__.c.obj_guid == frame
                )
            )
            _verify_delete(
                book.session, Slot.__table__, {"obj_guid": frame},
                f"invoice link of lot {lot.guid[:8]}",
            )
        book.session.expire(lot, ["slots"])

    @staticmethod
    def _lots_held_for(book, owner_guid: str) -> int:
        """How many lots attached to this party or job still hold a
        split — money on the books in its name with no document. The
        lot names its owner by GUID; deleting the owner underneath it
        leaves a balance nobody can be asked about."""
        from sqlalchemy import text

        return book.session.execute(
            text(
                "SELECT COUNT(DISTINCT f.obj_guid) FROM slots g "
                "JOIN slots f ON f.guid_val = g.obj_guid "
                "AND f.name = 'gncOwner' AND f.slot_type = 9 "
                "JOIN splits s ON s.lot_guid = f.obj_guid "
                "WHERE g.name = :gn AND g.guid_val = :owner"
            ),
            {"gn": BusinessMixin._GNC_OWNER_GUID, "owner": owner_guid},
        ).scalar() or 0

    def _destroy_lot(self, book, lot, label: str) -> None:
        """``gnc_lot_destroy`` for a lot with nothing left in it."""
        self._strip_guid_slots(book, [lot.guid], label, objects=[lot])
        book.session.delete(lot)

    def _end_owner(self, book, inv) -> tuple[int, str]:
        """``gncOwnerGetEndOwner(gncInvoiceGetOwner(invoice))`` as
        ``(owner_type, owner_guid)``: the customer or vendor behind a
        job, the document's own owner otherwise. The party a payment
        lot is attached to."""
        _eff, job = self._resolve_owner_type_and_job(book, inv)
        if job is not None:
            return job.owner_type, job.owner_guid
        return inv.owner_type, inv.owner_guid

    @staticmethod
    def _txn_type(txn) -> str:
        """``xaccTransGetTxnType``: "I", "P", "L", or ""."""
        if txn is None:
            return ""
        try:
            return str(txn.get("trans-txn-type") or "")
        except Exception:
            return ""

    @staticmethod
    def _lot_amount(lot) -> Decimal:
        """``gnc_lot_get_balance``: the lot's split AMOUNTS summed, in
        the account's commodity. What the payment-lot ports compare;
        a document's settlement still reads through
        ``_calculate_lot_balance``."""
        return sum(
            (
                Decimal(str(s.quantity)) for s in lot.splits
                if s.reconcile_state != "v"
            ),
            Decimal(0),
        )

    def _payment_lots(self, book, account=None) -> list[dict]:
        """Every lot that is a party's and no document's, with money
        in it: ``[{"lot", "owner": (type, guid), "amount", "since"}]``.

        ``owner`` is the END owner (``gncOwnerLotMatchOwnerFunc``: a
        lot attached to a job counts for the job's customer or
        vendor). ``amount`` is ``_lot_amount`` — signed as the ledger
        has it: negative in a receivable account is the customer's
        credit, positive in a payable account is the business's with
        the vendor. Empty lots (desktop leaves one behind after every
        payment it moves into a document's lot, and sweeps them up
        lazily) and lots that net to zero are skipped.
        """
        from sqlalchemy import text

        rows = book.session.execute(
            text(
                "SELECT f.obj_guid, t.int64_val, g.guid_val "
                "FROM slots f "
                "JOIN slots t ON t.obj_guid = f.guid_val AND t.name = :tn "
                "JOIN slots g ON g.obj_guid = f.guid_val AND g.name = :gn "
                "WHERE f.name = :fn AND f.slot_type = 9"
            ),
            {
                "tn": self._GNC_OWNER_TYPE, "gn": self._GNC_OWNER_GUID,
                "fn": self._GNC_OWNER_ID,
            },
        ).fetchall()
        owners = {r[0]: (int(r[1]), r[2]) for r in rows if r[2]}
        if not owners:
            return []
        with_document = self._document_lot_guids(book)
        guids = sorted(g for g in owners if g not in with_document)
        out: list[dict] = []
        for start in range(0, len(guids), 500):
            query = book.session.query(piecash.Lot).filter(
                piecash.Lot.guid.in_(guids[start:start + 500])
            )
            if account is not None:
                query = query.filter(
                    piecash.Lot.account_guid == account.guid
                )
            for lot in query.all():
                splits = list(lot.splits)
                amount = self._lot_amount(lot)
                if not splits or amount == 0:
                    continue
                owner_type, owner_guid = owners[lot.guid]
                if owner_type == 3:
                    job = self._find_job_by_guid(book, owner_guid)
                    if job is not None:
                        owner_type, owner_guid = (
                            job.owner_type, job.owner_guid,
                        )
                dates = [
                    s.transaction.post_date for s in splits
                    if s.transaction is not None
                    and s.transaction.post_date
                ]
                out.append({
                    "lot": lot,
                    "owner": (owner_type, owner_guid),
                    "amount": amount,
                    "since": min(dates) if dates else None,
                })
        out.sort(key=lambda p: (p["since"] or date.min, p["lot"].guid))
        return out

    def _unapplied_payments(self, book) -> list[dict]:
        """What each party has paid that no document has absorbed —
        one row per party, account, and currency, oldest first.
        ``amount`` is positive: money the party can settle a document
        with (``pay_document`` with ``from_prepayment``). The one
        reader behind the outstanding list, the dashboard's overdue
        lines, and ``get_document``."""
        grouped: dict[tuple, dict] = {}
        for p in self._payment_lots(book):
            acct = p["lot"].account
            available = (
                -p["amount"] if acct.type == "RECEIVABLE" else p["amount"]
            )
            if available <= 0:
                continue
            key = (p["owner"], acct.guid)
            row = grouped.get(key)
            if row is None:
                owner = self._find_invoice_owner_by_guid(
                    book, p["owner"][0], p["owner"][1],
                )
                row = grouped[key] = {
                    "owner": p["owner"],
                    "owner_type": self._OWNER_TYPE_TO_PARTY.get(
                        p["owner"][0], "customer",
                    ),
                    "owner_id": getattr(owner, "id", None),
                    "owner_name": owner.name if owner else None,
                    "account": acct,
                    "currency": acct.commodity.mnemonic,
                    "amount": Decimal(0),
                    "since": p["since"],
                    "payments": 0,
                }
            row["amount"] += available
            row["payments"] += 1
            if p["since"] and (
                row["since"] is None or p["since"] < row["since"]
            ):
                row["since"] = p["since"]
        for row in grouped.values():
            row["amount"] = row["amount"].quantize(
                _commodity_quantum(row["account"].commodity)
            )
        return sorted(
            grouped.values(),
            key=lambda r: (r["since"] or date.min, r["owner_name"] or ""),
        )

    _OWNER_TYPE_TO_PARTY = {2: "customer", 4: "vendor", 5: "employee"}

    @staticmethod
    def _find_offsetting_split(lot, target_amount: Decimal):
        """``gncOwnerFindOffsettingSplit``: the split in a payment lot
        best suited to offset ``target_amount`` — opposite in sign,
        ranked equal > larger > smaller, a real payment over a lot
        link, and among equals the bigger amount."""
        best = None
        best_flags = 0
        best_amount = Decimal(0)
        for split in lot.splits:
            txn = split.transaction
            if txn is None:
                continue
            amount = Decimal(str(split.quantity))
            if (target_amount > 0) == (amount > 0):
                continue
            if abs(amount) == abs(target_amount):
                flags = 8
            elif abs(amount) > abs(target_amount):
                flags = 4
            else:
                flags = 2
            if BusinessMixin._txn_type(txn) != "L":
                flags += 1
            if flags >= best_flags and abs(amount) > abs(best_amount):
                best, best_flags, best_amount = split, flags, amount
        return best

    @staticmethod
    def _reduce_split_to(split, target_amount: Decimal) -> bool:
        """``gncOwnerReduceSplitTo``: cut a split down to
        ``target_amount`` and put the rest in a new split beside it —
        same transaction, same lot, same memo and action. The reduced
        split's value is the target at the split's own rate, rounded
        half-up to the transaction currency; the remainder's is what
        is left of the original value, so the transaction still
        balances to the cent."""
        from fractions import Fraction

        amount = Decimal(str(split.quantity))
        if (amount > 0) != (target_amount > 0):
            return False
        if amount == target_amount or amount == 0:
            return False
        txn = split.transaction
        value = Decimal(str(split.value))
        target_value = _entry_math.round_half_up(
            Fraction(target_amount) * Fraction(value) / Fraction(amount),
            txn.currency.fraction,
        )
        lot = split.lot
        _set_split_amounts(split, target_value, target_amount)
        remainder = _new_split(
            split.account, value - target_value, amount - target_amount,
            txn.currency,
            memo=split.memo, action=split.action,
            reconcile_state=split.reconcile_state,
            reconcile_date=split.reconcile_date,
        )
        remainder.transaction = txn
        if lot is not None:
            # _set_split_amounts reset the lot's flag to UNKNOWN (-1),
            # which piecash reads as closed and refuses to add to.
            _lot_hold_open(lot)
            remainder.lot = lot
        return True

    def _offset_lots(self, from_lot, to_lot, cap: Decimal | None = None):
        """``gncOwnerOffsetLots``: move a payment out of ``from_lot``
        (never a document's lot) into ``to_lot``, cutting it down
        first when it is more than ``to_lot`` needs. ``cap`` limits
        how much may move — desktop always offsets all it can; a
        caller applying a stated amount passes the rest of it.
        Returns the moved split, or ``None`` when nothing could
        move."""
        target = self._lot_amount(to_lot)
        if cap is not None and abs(target) > cap:
            target = cap if target > 0 else -cap
        if target == 0:
            return None
        split = self._find_offsetting_split(from_lot, target)
        if split is None:
            return None
        if abs(Decimal(str(split.quantity))) > abs(target):
            self._reduce_split_to(split, -target)
        _lot_hold_open(to_lot)
        split.lot = to_lot
        return split

    def _create_lot_link(self, book, from_lot, to_lot, owner_name: str):
        """``gncOwnerCreateLotLink``: offset two DOCUMENT lots against
        each other as far as the smaller allows, with one "Lot Link"
        split per lot in a TXN_TYPE_LINK transaction — an existing
        one on either lot extended, else a new one described by the
        party's name and dated at the later of the two lots' latest
        splits."""
        post_acct = from_lot.account
        from_balance = self._lot_amount(from_lot)
        to_balance = self._lot_amount(to_lot)
        if abs(from_balance) > abs(to_balance):
            from_balance = -to_balance
        else:
            to_balance = -from_balance
        link_date = self._lot_link_date(from_lot, to_lot)
        txn = self._lot_link_transaction(from_lot, to_lot)
        if txn is None:
            from_split = _new_split(
                post_acct, -from_balance, -from_balance,
                post_acct.commodity, memo="", action="Lot Link",
            )
            to_split = _new_split(
                post_acct, -to_balance, -to_balance,
                post_acct.commodity, memo="", action="Lot Link",
            )
            txn = piecash.Transaction(
                currency=post_acct.commodity,
                description=owner_name,
                post_date=link_date,
                num="",
                splits=[from_split, to_split],
            )
        else:
            # One split per lot in a link (BS-4; see _merge_into_link).
            from_split = self._merge_into_link(txn, from_lot, post_acct, -from_balance)
            to_split = self._merge_into_link(txn, to_lot, post_acct, -to_balance)
            if link_date > txn.post_date:
                txn.post_date = link_date
        _lot_hold_open(from_lot)
        from_split.lot = from_lot
        _lot_hold_open(to_lot)
        to_split.lot = to_lot
        book.flush()
        txn["trans-txn-type"] = "L"
        self._set_lot_link_memo(txn)
        self._drop_date_posted_slot(book, txn)
        return txn

    @staticmethod
    def _merge_into_link(txn, lot, post_acct, value):
        """The leg of link transaction ``txn`` for ``lot``: the split
        already in that lot with ``value`` added to it
        (``xaccScrubMergeLotSubSplits`` — one split per lot), or a
        new "Lot Link" split appended when there is none (scoped
        review 2026-10-06, BS-4). ``value`` is in the post account's
        commodity, the link's currency, so value and quantity agree."""
        existing = next((sp for sp in txn.splits if sp.lot is lot), None)
        if existing is None:
            split = _new_split(
                post_acct, value, value, post_acct.commodity,
                memo="", action="Lot Link",
            )
            txn.splits.append(split)
            return split
        total = Decimal(str(existing.value)) + value
        _set_split_amounts(existing, total, total)
        return existing

    def _auto_apply_lots(self, book, lots: list, owner_name: str) -> None:
        """``gncOwnerAutoApplyPaymentsWithLots``: balance a set of one
        party's lots against each other as far as they go. Two
        document lots get a lot link; two payment lots, the bigger
        closes the smaller; a document and a payment, the payment
        moves into the document's lot. Lots found empty are
        destroyed, as desktop destroys them.

        Balances are re-read before each pairing (desktop reads the
        left lot's once per pass and relies on the callee to notice
        there is nothing left to offset)."""
        from sqlalchemy import text

        lots = [lot for lot in lots if lot is not None]
        if not lots:
            return
        with_document = self._document_lot_guids(book)
        for lot in lots:
            # piecash refuses a split into a lot whose raw flag is
            # truthy, and -1 is. Every lot here is left at -1 again
            # by the caller once the session has flushed.
            _lot_hold_open(lot)
        slots = list(lots)

        def live(index: int):
            lot = slots[index]
            if lot is None:
                return None
            if not list(lot.splits):
                self._destroy_lot(book, lot, "empty lot")
                slots[index] = None
                return None
            return lot

        for i in range(len(slots)):
            left = live(i)
            if left is None or self._lot_amount(left) == 0:
                continue
            left_has_doc = left.guid in with_document
            for j in range(i + 1, len(slots)):
                right = live(j)
                if right is None:
                    continue
                left_balance = self._lot_amount(left)
                right_balance = self._lot_amount(right)
                if left_balance == 0:
                    break
                if right_balance == 0:
                    continue
                if right.account_guid != left.account_guid:
                    continue
                if (left_balance > 0) == (right_balance > 0):
                    continue
                right_has_doc = right.guid in with_document
                if left_has_doc and right_has_doc:
                    self._create_lot_link(book, left, right, owner_name)
                elif not left_has_doc and not right_has_doc:
                    if abs(left_balance) >= abs(right_balance):
                        self._offset_lots(left, right)
                    else:
                        self._offset_lots(right, left)
                elif left_has_doc:
                    self._offset_lots(right, left)
                else:
                    self._offset_lots(left, right)

    @staticmethod
    def _migrate_invoice_link_keys(book) -> int:
        """Write path only: rename every pre-1.5 link child (`invoice`,
        or `gncInvoice/invoice` once desktop has re-saved the book)
        under a `gncInvoice` frame to GnuCash's key. A rename of rows,
        nothing else changes and nothing posts; every business write
        calls it so the first one after the upgrade converts the whole
        book. Returns how many links were renamed."""
        from piecash.kvp import Slot
        from sqlalchemy import text

        bare, prefixed = BusinessMixin._LEGACY_INVOICE_LINKS
        frames = [
            r[0] for r in book.session.execute(
                text(
                    "SELECT s.obj_guid FROM slots s "
                    "WHERE s.name IN (:bare, :prefixed) "
                    "AND s.slot_type = 5 AND s.obj_guid IN "
                    "(SELECT guid_val FROM slots WHERE name = :frame "
                    "AND slot_type = 9)"
                ),
                {"bare": bare, "prefixed": prefixed,
                 "frame": BusinessMixin._GNC_INVOICE_ID},
            ).fetchall()
        ]
        for frame_guid in frames:
            book.session.execute(
                Slot.__table__.update()
                .where(
                    (Slot.__table__.c.obj_guid == frame_guid)
                    & (Slot.__table__.c.name.in_(
                        BusinessMixin._LEGACY_INVOICE_LINKS
                    ))
                )
                .values(name=BusinessMixin._GNC_INVOICE_LINK)
            )
            _verify_composite_write(
                book.session, Slot.__table__,
                {"obj_guid": frame_guid,
                 "name": BusinessMixin._GNC_INVOICE_LINK},
                f"renamed invoice link on frame {frame_guid[:8]}",
            )
        return len(frames)

    def _doc_type_string(self, book, inv) -> str:
        """gncInvoiceGetTypeString, verbatim: "Invoice", "Bill",
        "Expense" (voucher), "Credit Note". GnuCash uses it for the
        lot title ("%s %s" with the id) and every posting split's
        action; so do we."""
        if self._get_is_credit_note(inv):
            return "Credit Note"
        return {2: "Invoice", 4: "Bill", 5: "Expense"}.get(
            self._effective_owner_type(book, inv), "Invoice",
        )

    @staticmethod
    def _write_applies_to_slot(book, invoice_guid: str, source_guid: str):
        """Write the ``gnc-mcp/applies-to-invoice`` link via Core.

        piecash stores a path-style key as two rows: a FRAME slot on
        the invoice named ``gnc-mcp`` (``guid_val`` = a fresh frame
        guid) and the string value on the frame's guid under the full
        path name. This is the raw-SQL twin of the ORM write in
        ``_set_applies_to_invoice_guid``, for the one caller
        (``unpost_invoice``) that must write after the posting-
        transaction delete has swept the invoice's own slots — the
        ORM accessors are unreliable in that state. Any leftover
        ``gnc-mcp`` frame on the invoice is removed first so the key
        never doubles.
        """
        import uuid
        from piecash.kvp import KVP_Type, Slot

        stale = book.session.execute(
            Slot.__table__.select().where(
                (Slot.__table__.c.obj_guid == invoice_guid)
                & (Slot.__table__.c.name == "gnc-mcp")
            )
        ).fetchall()
        for row in stale:
            if row.guid_val:
                book.session.execute(
                    Slot.__table__.delete().where(
                        Slot.__table__.c.obj_guid == row.guid_val
                    )
                )
                _verify_delete(
                    book.session, Slot.__table__,
                    {"obj_guid": row.guid_val},
                    f"stale gnc-mcp frame children for {invoice_guid[:8]}",
                )
        if stale:
            book.session.execute(
                Slot.__table__.delete().where(
                    (Slot.__table__.c.obj_guid == invoice_guid)
                    & (Slot.__table__.c.name == "gnc-mcp")
                )
            )
            _verify_delete(
                book.session, Slot.__table__,
                {"obj_guid": invoice_guid, "name": "gnc-mcp"},
                f"stale gnc-mcp frame for {invoice_guid[:8]}",
            )

        frame_guid = uuid.uuid4().hex
        book.session.execute(
            Slot.__table__.insert().values(
                obj_guid=invoice_guid,
                name="gnc-mcp",
                slot_type=KVP_Type.KVP_TYPE_FRAME,
                guid_val=frame_guid,
            )
        )
        _verify_composite_write(
            book.session, Slot.__table__,
            {"obj_guid": invoice_guid, "name": "gnc-mcp"},
            f"gnc-mcp frame slot for {invoice_guid[:8]}",
        )
        book.session.execute(
            Slot.__table__.insert().values(
                obj_guid=frame_guid,
                name=BusinessMixin._APPLIES_TO_SLOT_KEY,
                slot_type=KVP_Type.KVP_TYPE_STRING,
                string_val=source_guid,
            )
        )
        _verify_composite_write(
            book.session, Slot.__table__,
            {"obj_guid": frame_guid,
             "name": BusinessMixin._APPLIES_TO_SLOT_KEY},
            f"applies-to slot for frame {frame_guid[:8]}",
        )

    @staticmethod
    def _drop_date_posted_slot(book, txn) -> None:
        """piecash writes a ``date-posted`` GDate slot on every
        transaction; desktop writes it on a posting transaction
        (xaccTransSetDatePostedGDate) but not on the payment and
        lot-link transactions it creates through
        xaccTransSetDatePostedSecs. Remove it where desktop has none."""
        from piecash.kvp import Slot
        from sqlalchemy import text

        book.flush()
        book.session.execute(
            Slot.__table__.delete().where(
                (Slot.__table__.c.obj_guid == txn.guid)
                & (Slot.__table__.c.name == "date-posted")
            )
        )
        _verify_delete(
            book.session, Slot.__table__,
            {"obj_guid": txn.guid, "name": "date-posted"},
            f"date-posted slot on {txn.guid[:8]}",
        )
        book.session.expire(txn, ["slots"])
        # A stale row would otherwise survive in the ORM collection.
        _ = book.session.execute(
            text("SELECT 1 FROM slots WHERE obj_guid = :g AND name = 'date-posted'"),
            {"g": txn.guid},
        ).first()

    @staticmethod
    def _drop_empty_lot_notes(book, lot) -> None:
        """piecash writes an empty ``notes`` slot when a Lot is
        constructed; desktop writes none until someone types one."""
        from piecash.kvp import Slot

        book.flush()
        book.session.execute(
            Slot.__table__.delete().where(
                (Slot.__table__.c.obj_guid == lot.guid)
                & (Slot.__table__.c.name == "notes")
                & ((Slot.__table__.c.string_val == "")
                   | (Slot.__table__.c.string_val.is_(None)))
            )
        )
        _verify_delete(
            book.session, Slot.__table__,
            {"obj_guid": lot.guid, "name": "notes"},
            f"empty notes slot on lot {lot.guid[:8]}",
        )
        book.session.expire(lot, ["slots"])

    @staticmethod
    def _write_due_date_slot(book, txn_guid: str, due: date) -> None:
        """Write ``trans-date-due`` the way GnuCash does — and only
        that way.

        ``xaccTransSetDateDue`` stores a ``Time64`` KVP value; the SQL
        backend writes it as a ``slot_type`` 6 (timespec) row with
        ``timespec_val`` at GnuCash's neutral clock time, 10:59:00
        UTC — the same convention as ``transactions.post_date``.
        Desktop-posted specimen (2026-09-28): ``6 |
        2026-10-28 10:59:00``. The server wrote this key as a GDate
        row (``slot_type`` 10, ``gdate_val`` ``YYYYMMDD``) from 1.2
        through the first cut of 1.5 — a shape ``xaccTransRetDateDue``
        cannot decode, so desktop showed no due date at all (Find
        Invoice's Due column empty, the Invoices Due Reminder silent,
        Receivable Aging all "Current"; bookkeeper report,
        2026-09-28). An existing row of either type is rewritten in
        place, never duplicated. The write is verified.
        """
        from datetime import timezone

        from piecash.kvp import KVP_Type, Slot
        from sqlalchemy import text

        stamp = _neutral_time(due)
        exists = book.session.execute(
            text(
                "SELECT 1 FROM slots WHERE obj_guid = :o "
                "AND name = 'trans-date-due'"
            ),
            {"o": txn_guid},
        ).first()
        if exists:
            book.session.execute(
                Slot.__table__.update()
                .where(
                    (Slot.__table__.c.obj_guid == txn_guid)
                    & (Slot.__table__.c.name == "trans-date-due")
                )
                .values(
                    slot_type=KVP_Type.KVP_TYPE_TIMESPEC,
                    timespec_val=stamp, gdate_val=None,
                )
            )
        else:
            book.session.execute(
                # Column for column what desktop's SQL backend wrote
                # for this key: the unused double is NULL there, and
                # piecash's default would make it 0.0.
                Slot.__table__.insert().values(
                    obj_guid=txn_guid,
                    name="trans-date-due",
                    slot_type=KVP_Type.KVP_TYPE_TIMESPEC,
                    timespec_val=stamp,
                    double_val=None,
                )
            )
        _verify_composite_write(
            book.session, Slot.__table__,
            {"obj_guid": txn_guid, "name": "trans-date-due",
             "slot_type": KVP_Type.KVP_TYPE_TIMESPEC},
            f"trans-date-due for {txn_guid[:8]}",
        )

    @staticmethod
    def _calculate_lot_balance(lot) -> Decimal:
        """A document lot's balance in the DOCUMENT's currency,
        skipping voided splits.

        A/R lots: positive = outstanding receivable. A/P lots:
        negative = outstanding payable.

        Voided splits (``reconcile_state == 'v'``) are GnuCash's
        zombie audit-trail records — zeroed but preserved. Skipping
        them matches the void-aware treatment everywhere else;
        summing them would be right only by accident, and
        inconsistent with callers that count splits.

        Each split contributes through ``_lot_split_amount``: a
        payment desktop (or, since 2026-09-30, the server) writes in
        the transfer account's currency carries the document's
        amount in its QUANTITY, not its value.
        """
        total = Decimal(0)
        doc_currency_guid: str | None = None
        resolved = False
        for split in lot.splits:
            if split.reconcile_state == "v":
                continue
            if (
                not resolved
                and split.transaction.currency != split.account.commodity
            ):
                doc_currency_guid = BusinessMixin._lot_document_currency_guid(
                    lot,
                )
                resolved = True
            total += BusinessMixin._lot_split_amount(split, doc_currency_guid)
        return total

    @staticmethod
    def _lot_document_currency_guid(lot) -> str | None:
        """GUID of the currency of the document a lot belongs to, or
        ``None`` when no document claims it."""
        from sqlalchemy import text
        from sqlalchemy.orm import object_session

        session = object_session(lot)
        if session is None:
            return None
        row = session.execute(
            text("SELECT currency FROM invoices WHERE post_lot = :g"),
            {"g": lot.guid},
        ).first()
        return row[0] if row else None

    @staticmethod
    def _lot_split_amount(split, doc_currency_guid: str | None) -> Decimal:
        """What one split in a document's lot settles, in the
        document's currency. The one reader of that amount.

        A split stores ``value`` in its transaction's currency and
        ``quantity`` in its account's commodity. When the two are
        the same currency the amounts are equal. When they differ,
        exactly one of them is in the document's currency:

        * the account's — a payment booked in the transfer account's
          currency (desktop's rule, and the server's since
          2026-09-30): the receivable/payable split's QUANTITY;
        * the transaction's — the posting and the server's earlier
          payments, and any document posted to an account in another
          currency (a state only pre-1.5 servers created): its VALUE.

        Summing values alone — what this read did before — mixes
        currencies the moment a desktop-written payment is in the
        lot."""
        if (
            doc_currency_guid is not None
            and split.transaction.currency != split.account.commodity
            and split.account.commodity.guid == doc_currency_guid
        ):
            return Decimal(str(split.quantity))
        return Decimal(str(split.value))

    @staticmethod
    def _posted_total(inv, lot, sign: int) -> Decimal | None:
        """What a POSTED document was booked at: its posting
        transaction's split(s) in the document's lot, in the
        document's currency, direction-normalized (``sign`` as in
        ``_document_settlement``). The one reader of a posted total.

        The posting is the record. A posted document's total used to
        be re-derived from its entries on every read, so anything
        that changed the derivation after posting — a tax table
        edited, a rounding rule corrected, a discount this server did
        not apply — moved the "total" away from what was booked and
        showed the difference as money paid (adversarial review
        2026-09-30, C10 / BL-14). Entries describe the document;
        the posting says what it came to.

        ``None`` when the posting can't be read — no posting
        transaction, its split voided (the zeroed zombie is not a
        total) or absent from the lot. Callers fall back to the
        entries then.
        """
        post_txn_guid = inv.post_txn_guid
        if not post_txn_guid:
            return None
        doc_currency_guid = inv.currency_guid
        total = None
        for split in lot.splits:
            if split.transaction_guid != post_txn_guid:
                continue
            if split.reconcile_state == "v":
                return None
            total = (total or Decimal(0)) + BusinessMixin._lot_split_amount(
                split, doc_currency_guid,
            )
        return None if total is None else sign * total

    @staticmethod
    def _calculate_lot_quantity(lot) -> Decimal:
        """Sum of split QUANTITIES in a lot, skipping voided splits.

        Companion to :meth:`_calculate_lot_balance` (which sums
        invoice-currency ``value``). Quantities are in the post
        account's commodity — what the receivable/payable account
        actually carries, and what a settlement must relieve exactly.
        """
        total = Decimal(0)
        for split in lot.splits:
            if split.reconcile_state == "v":
                continue
            total += Decimal(str(split.quantity))
        return total

    # GnuCash's two billing-term types, as the SQL backend stores
    # them in ``billterms.type`` (gnc-bill-term-sql.cpp, a string
    # column; gncBillTerm.c switches on the enum these name).
    # Pinned by tests/test_billterm_due_date.py.
    _TERM_TYPE_DAYS = "GNC_TERM_TYPE_DAYS"
    _TERM_TYPE_PROXIMO = "GNC_TERM_TYPE_PROXIMO"

    @staticmethod
    def _billterm_due_date(term, post_date: date) -> date:
        """``gncBillTermComputeDueDate``: ``compute_time`` over the
        term's due days. See ``_billterm_compute_time``."""
        if term is None:
            return post_date
        return BusinessMixin._billterm_compute_time(
            term, post_date, int(term.duedays or 0),
        )

    @staticmethod
    def _billterm_discount_date(term, post_date: date) -> date:
        """The last day of a term's early-payment window: the same
        ``compute_time`` over the term's DISCOUNT days, from the same
        posting date. GnuCash 5.12 computes no discount date (the
        engine exports only ``gncBillTermComputeDueDate``), so this
        is the server's rule, chosen to mean what the due date
        means: a "2/10 net 30" window closes ten days after posting
        as the due date falls thirty after, and on a proximo term the
        discount days name a day of the month as the due days do.
        Anchoring on ``date_opened`` let the window close before the
        document was posted (review C46)."""
        if term is None:
            return post_date
        return BusinessMixin._billterm_compute_time(
            term, post_date, int(term.discountdays or 0),
        )

    @staticmethod
    def _billterm_compute_time(term, post_date: date, days: int) -> date:
        """``compute_time`` / ``compute_monthyear``, ported verbatim from
        GnuCash ``libgnucash/engine/gncBillTerm.c`` (stable, read
        2026-09-28): ``compute_time`` / ``compute_monthyear``. A
        port, not a reinterpretation — like ``_recurrence_next``
        and Recurrence.cpp — so the server and desktop's Due Bills
        Reminder name the same day.

        ``days`` is the term's due days or discount days; the
        callers handle ``None`` terms (``if (!term) return
        post_date;``).

        - **DAYS**: posting date + ``days``.
        - **PROXIMO** (``compute_monthyear``): a ``cutoff`` of 0 or
          below is relative to the posting month's end (``cutoff +=
          gnc_date_get_last_mday(...)``: -3 is the 25th in February,
          the 27th in June). A posting day on or before the cutoff
          is due NEXT month; after it, the month after. The due
          day is ``due_days`` clamped to the due month's last day
          (``if (days < day) day = days``). ``gnc_dmy2time64_neutral``
          normalizes a day below 1 the way ``mktime`` does — day 0
          is the last day of the previous month — so a proximo
          term with ``due_days = 0`` follows that too.

        The C file's own worked example (cutoff 19, due day 20):
        posted 14-06-2010 → due 20-07-2010; posted 22-06-2010 →
        the month after next, the 20th (its comment says
        20-02-2010, a typo for 20-08-2010 — the code is what is
        ported here).
        """
        import calendar

        due_days = days
        term_type = term.type
        if term_type == BusinessMixin._TERM_TYPE_DAYS:
            return post_date + timedelta(days=due_days)
        if term_type == BusinessMixin._TERM_TYPE_PROXIMO:
            iday, imonth, iyear = post_date.day, post_date.month, post_date.year
            cutoff = int(term.cutoff or 0)
            if cutoff <= 0:
                cutoff += calendar.monthrange(iyear, imonth)[1]
            if iday <= cutoff:
                # We apply this to next month
                imonth += 1
            else:
                # We apply to the following month
                imonth += 2
            if imonth > 12:
                iyear += 1
                imonth -= 12
            day = calendar.monthrange(iyear, imonth)[1]
            if due_days < day:
                day = due_days
            if day < 1:
                # mktime normalization: day 0 = last day of the
                # month before, day -1 the one before that.
                return date(iyear, imonth, 1) + timedelta(days=day - 1)
            return date(iyear, imonth, day)
        # ``switch`` with no default: the neutral posting date.
        return post_date

    @staticmethod
    def _invoice_billterm(book, inv):
        """The document's Billterm row, or ``None``. Read via the raw
        ``terms`` column; the ORM relationship is unreliable through
        some access paths. A lookup failure clears an aborted
        PostgreSQL transaction and reads as no terms."""
        from sqlalchemy import text

        try:
            terms_row = book.session.execute(
                text("SELECT terms FROM invoices WHERE guid = :guid"),
                {"guid": inv.guid},
            ).first()
            term_guid = terms_row[0] if terms_row else None
            if not term_guid:
                return None
            from piecash.business.invoice import Billterm

            return (
                book.session.query(Billterm)
                .filter_by(guid=term_guid)
                .first()
            )
        except Exception:
            _rollback_if_aborted(book.session)
            return None

    @staticmethod
    def _resolve_invoice_due_date(book, inv) -> date | None:
        """A posted document's due date; ``None`` when unposted.

        1. The ``trans-date-due`` slot on the posting transaction —
           what desktop writes on every post
           (``gncInvoicePostToAccount`` → ``xaccTransSetDateDue``),
           and what ``post_document`` writes since 1.5.
        2. Otherwise the same math desktop would have used:
           ``_billterm_due_date`` over the document's terms, which
           is the posting date when there are none. A server-posted
           document without the slot is a shape desktop never
           writes; ``_backfill_due_dates`` adds the slot on the next
           business write, so both paths give one answer.

        The pre-1.5 30-day default is gone (spec A2, ruled
        2026-09-28): a document with no terms is due on its posting
        date, as in desktop. Single chokepoint so the warnings
        collector and ``get_outstanding_invoices`` produce identical
        due-date math.
        """
        from sqlalchemy import text

        if not _is_invoice_posted(inv):
            return None

        txn = inv.post_txn
        if txn is None:
            return None

        # Step 1: the slot. GnuCash's row is a timespec (slot_type
        # 6) at the neutral clock time, whose date is the due date;
        # the server's pre-fix rows were GDate (slot_type 10,
        # ``YYYYMMDD``), read here until the backfill rewrites them.
        row = book.session.execute(
            text(
                "SELECT timespec_val, gdate_val, slot_type FROM slots "
                "WHERE obj_guid = :guid "
                "AND name = 'trans-date-due'"
            ),
            {"guid": txn.guid},
        ).first()
        # The row's TYPE says which column holds the date. Every slot
        # row carries an epoch in ``timespec_val`` as filler, so a
        # GDate row read timespec-first is due 1970-01-01 — "20726
        # days past due" (adversarial review 2026-09-30, C64).
        is_gdate = bool(row) and int(row[2] or 0) == 10
        if row and row[0] and not is_gdate:
            ts = row[0]
            if isinstance(ts, datetime):
                return ts.date()
            digits = str(ts).strip().replace("-", "")[:8]
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        if row and row[1]:
            gdate_val = row[1]
            if isinstance(gdate_val, str):
                # GnuCash GDATE columns return a compact ``YYYYMMDD``
                # string; other paths yield ISO ``YYYY-MM-DD``. Python
                # 3.11+ ``date.fromisoformat`` accepts both, but 3.10
                # (a supported target) rejects the compact form and
                # raises — which the warnings collector's broad
                # ``except`` then swallows, silently dropping the
                # overdue warning. Normalize to digits first.
                digits = gdate_val.strip().replace("-", "")[:8]
                if len(digits) == 8 and digits.isdigit():
                    return date(
                        int(digits[:4]), int(digits[4:6]), int(digits[6:8]),
                    )
                return date.fromisoformat(gdate_val[:10])
            if isinstance(gdate_val, datetime):
                return gdate_val.date()
            return gdate_val

        # Step 2: the port, over the terms (posting date when none).
        posted = inv.date_posted
        if isinstance(posted, datetime):
            posted = posted.date()
        return BusinessMixin._billterm_due_date(
            BusinessMixin._invoice_billterm(book, inv), posted,
        )

    def _migrate_business_shapes(self, book) -> dict:
        """Write path only: bring every business row the server wrote
        before 2026-09-29 to the shape desktop writes, and say what
        moved. Found by the credit-note parity twin (the same flow on
        two identical books, one side desktop, diffed row by row):

        - ``credit_note_entries_migrated`` — a credit note's entry
          quantities are stored negated (gncEntrySetDocQuantity); the
          server stored them positive, so desktop showed a server
          credit note as a charge. A posted credit note converts
          when its stored entry sum disagrees in sign with its A/R or
          A/P posting split (customer side: same sign; bill side:
          opposite). An unposted one has no posting to read, so
          it converts ROW BY ROW on the pre-1.5 fingerprint: an
          entry the old server wrote carries ``i_disc_type = ''``
          (1.5 and desktop write PERCENT or VALUE), and exactly
          those rows are negated, whatever their sign. The first cut
          guessed from the signs ("every line positive means old")
          and so negated a current or desktop credit note whose
          lines were all entered negative — stored positive, as
          ``gncEntrySetDocQuantity`` stores them — turning a 40
          charge into a 40 credit on the next unrelated business
          write (adversarial review 2026-09-30, C9). The
          ``entries_normalized`` pass below then rewrites the
          fingerprint, in the same save, so a row converts once.
        - ``credit_applications_migrated`` — the server's payment-
          typed credit application becomes the TXN_TYPE_LINK
          transaction gncOwnerCreateLotLink writes.
        - ``document_dates_normalized`` — date_opened / date_posted at
          the neutral 10:59:00 UTC instead of local midnight.
        - ``entries_normalized`` — gncEntryCreate's defaults (discount
          PERCENT / PRETAX, the unpriced side's taxable flag, payment
          type CASH, no bill-to owner) and the entry date at local
          noon, the entry ledger's convention.
        - ``lot_flags_reset`` — document lots' closed flag back to
          -1, which desktop leaves for gnc_lot_is_closed to compute.
        - ``payment_memos_completed`` — the memo on both legs of a
          payment.
        - ``payment_slots_pruned`` — no date-posted slot on payment
          and lot-link transactions.
        - ``lot_notes_pruned`` — no empty notes slot on a document
          lot.

        Nothing posts; amounts never change. Runs through
        ``_upgrade_book_shapes`` on every converting write.
        """
        from datetime import time, timezone

        from piecash.business.invoice import Entry, Invoice
        from piecash.core.transaction import Transaction
        from piecash.kvp import Slot
        from sqlalchemy import text

        out: dict = {}
        book.flush()

        # ── whose rows are these? ──
        # Every pass below changes a row only if the OLD SERVER wrote
        # it, and it decides that from a mark the old server left —
        # never from what the values look like. The first cut of two
        # passes guessed from content, and each rewrote rows desktop
        # had made: a credit note stored the way desktop stores it
        # (review C9), and line dates written by desktop's Duplicate
        # Invoice, which are at 10:59 UTC exactly as the old server's
        # were (GUI gate 2026-10-01, G-1). The marks, read once here,
        # before any pass can erase one:
        #
        # * an ENTRY the old server wrote carries ``i_disc_type = ''``
        #   (desktop and 1.5 write PERCENT or VALUE);
        # * a DOCUMENT is the old server's if any of its entries is,
        #   or if its row carries ``billto_type = 0`` with no bill-to
        #   owner (the old insert wrote 0; desktop writes NULL);
        # * a SLOT ROW the old server wrote carries piecash's filler
        #   columns (``double_val`` 0, ``timespec_val`` NULL), which
        #   GnuCash's backend never writes — so its payments are the
        #   ``P`` transactions whose ``date-posted`` slot is such a
        #   row, and its lots the ones whose empty ``notes`` slot is.
        #
        # A row with no mark is left exactly as it is. Locked by
        # tests/test_converter_false_positives.py.
        old_entries = {
            r[0] for r in book.session.execute(
                text(
                    "SELECT guid FROM entries "
                    "WHERE LENGTH(COALESCE(i_disc_type, '')) = 0"
                ),
            ).fetchall()
        }
        old_documents = {
            g for r in book.session.execute(
                text(
                    "SELECT invoice, bill FROM entries "
                    "WHERE LENGTH(COALESCE(i_disc_type, '')) = 0"
                ),
            ).fetchall() for g in r if g
        } | {
            r[0] for r in book.session.execute(
                text(
                    "SELECT guid FROM invoices "
                    "WHERE billto_type = 0 AND billto_guid IS NULL"
                ),
            ).fetchall()
        }
        _PIECASH_FILLER = (
            "((double_val = 0 AND slot_type <> 2) OR "
            "(timespec_val IS NULL AND slot_type <> 6))"
        )
        old_payments = {
            r[0] for r in book.session.execute(
                text(
                    "SELECT obj_guid FROM slots WHERE name = 'date-posted' "
                    f"AND {_PIECASH_FILLER}"
                ),
            ).fetchall()
        }
        old_lots = {
            r[0] for r in book.session.execute(
                text(
                    "SELECT obj_guid FROM slots WHERE name = 'notes' "
                    "AND LENGTH(COALESCE(string_val, '')) = 0 "
                    f"AND {_PIECASH_FILLER}"
                ),
            ).fetchall()
        }

        # ── credit-note entries ──
        migrated = unresolved = 0
        for inv in book.session.query(Invoice).all():
            if not self._get_is_credit_note(inv):
                continue
            rows = book.session.execute(
                text(
                    "SELECT guid, quantity_num, quantity_denom, "
                    "i_price_num, i_price_denom, b_price_num, b_price_denom, "
                    "invoice, i_disc_type "
                    "FROM entries WHERE invoice = :g OR bill = :g"
                ),
                {"g": inv.guid},
            ).fetchall()
            if not rows:
                continue
            customer_side = rows[0][7] is not None
            stored_sum = Decimal("0")
            for r in rows:
                qty = Decimal(r[1] or 0) / Decimal(r[2] or 1)
                price = (
                    Decimal(r[3] or 0) / Decimal(r[4] or 1) if customer_side
                    else Decimal(r[5] or 0) / Decimal(r[6] or 1)
                )
                stored_sum += qty * price
            # Posted or not, the row says who wrote it: only a line
            # carrying the old server's mark is negated. The posted
            # branch used to compare the sign of the lines' sum with
            # the posting split's and negate every line when they
            # disagreed — the C9 guess again, surviving on the posted
            # path: a credit note whose tax or discount pushes its
            # total across zero (+100 untaxed, −95 taxed 10%, posting
            # −4.50 against lines summing −5) had its lines reversed on
            # the next converting write, by the 1.5 server and by
            # GnuCash's engine alike (scoped review 2026-10-06, BS-1).
            to_negate = [r for r in rows if (r[8] or "") == ""]
            if to_negate:
                for r in to_negate:
                    book.session.execute(
                        Entry.__table__.update()
                        .where(Entry.__table__.c.guid == r[0])
                        .values(quantity_num=-(r[1] or 0))
                    )
                    _verify_write(
                        book.session, Entry.__table__, r[0],
                        f"credit-note entry sign on {inv.id}",
                    )
                migrated += 1
        if migrated:
            out["credit_note_entries_migrated"] = migrated
        if unresolved:
            out["credit_note_entries_unresolved"] = unresolved

        # ── payment-typed credit applications → lot links ──
        p_txns = [
            r[0] for r in book.session.execute(
                text(
                    "SELECT obj_guid FROM slots WHERE name = 'trans-txn-type' "
                    "AND string_val = 'P'"
                ),
            ).fetchall()
        ]
        relinked = 0
        for guid in p_txns:
            txn = book.session.query(Transaction).filter_by(guid=guid).first()
            if txn is None or not (txn.description or "").startswith("Credit applied: "):
                continue
            if guid not in old_payments:
                continue  # the mark, not the words, says who wrote it
            splits = list(txn.splits)
            if len(splits) != 2 or any(sp.lot is None for sp in splits):
                continue
            if any(sp.account.type not in ("RECEIVABLE", "PAYABLE") for sp in splits):
                continue
            lot_inv = None
            for sp in splits:
                cand = self._find_invoice_for_lot(book, sp.lot)
                if cand is not None:
                    lot_inv = cand
                    break
            txn.description = (
                self._end_owner_name(book, lot_inv) if lot_inv is not None
                else "(Unknown)"
            )
            for sp in splits:
                sp.action = "Lot Link"
            txn["trans-txn-type"] = "L"
            self._set_lot_link_memo(txn)
            self._drop_date_posted_slot(book, txn)
            relinked += 1
        if relinked:
            out["credit_applications_migrated"] = relinked

        # ── document dates at the neutral time ──
        dated = 0
        for inv in book.session.query(Invoice).all():
            if inv.guid not in old_documents:
                continue
            changed = False
            for col in ("date_opened", "date_posted"):
                val = getattr(inv, col)
                if val is None or val == "":
                    continue
                if not isinstance(val, datetime):
                    continue
                as_utc = (
                    val.astimezone(timezone.utc) if val.tzinfo
                    else val.replace(tzinfo=timezone.utc)
                )
                if as_utc.time() == time(10, 59):
                    continue
                # Desktop's own stamp in a zone beyond UTC-10/UTC+13
                # (11:59 or 09:59 UTC) is already right; leave it.
                neutral = _neutral_time(as_utc.astimezone().date())
                if as_utc == neutral:
                    continue
                setattr(inv, col, neutral)
                changed = True
            if changed:
                dated += 1
        if dated:
            out["document_dates_normalized"] = dated

        # ── entry defaults and the entry date ──
        normalized = 0
        for e in book.session.query(Entry).all():
            if e.guid not in old_entries:
                continue
            changed = False
            if (e.i_disc_type or "") == "":
                e.i_disc_type = "PERCENT"; changed = True
            if (e.i_disc_how or "") == "":
                e.i_disc_how = "PRETAX"; changed = True
            if not e.b_paytype:
                e.b_paytype = 1; changed = True
            if e.billto_type is not None and int(e.billto_type) == 0 and not e.billto_guid:
                e.billto_type = None; changed = True
            if e.i_acct is not None and not e.b_taxable:
                e.b_taxable = 1; changed = True
            if e.b_acct is not None and not e.i_taxable:
                e.i_taxable = 1; changed = True
            d = e.date
            if isinstance(d, datetime):
                as_utc = d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)
                if as_utc.time() == time(10, 59):
                    e.date = datetime.combine(
                        as_utc.astimezone().date(), time(12, 0),
                    ).astimezone(timezone.utc)
                    changed = True
            if changed:
                normalized += 1
        for inv in book.session.query(Invoice).all():
            if inv.guid not in old_documents:
                continue
            if inv.billto_type is not None and int(inv.billto_type) == 0 and not inv.billto_guid:
                inv.billto_type = None
        if normalized:
            out["entries_normalized"] = normalized

        # ── document lots: closed flag left for GnuCash to compute ──
        reset = 0
        doc_lots = {
            r[0] for r in book.session.execute(
                text("SELECT obj_guid FROM slots WHERE name = 'gncInvoice' AND slot_type = 9"),
            ).fetchall()
        }
        from piecash.core.transaction import Lot
        # The stored flag is read here by SQL, not through the ORM:
        # ``_lot_is_closed`` is the one reader of the column.
        stored = {
            r[0] for r in book.session.execute(
                text("SELECT guid FROM lots WHERE is_closed >= 0"),
            ).fetchall()
        }
        for lot in book.session.query(Lot).all():
            if (
                lot.guid in doc_lots and lot.guid in stored
                and lot.guid in old_lots
            ):
                lot.is_closed = _LOT_CLOSED_UNKNOWN
                reset += 1
        if reset:
            out["lot_flags_reset"] = reset

        # ── payment memos on both legs; no date-posted on P/L ──
        memos = pruned = 0
        for guid, ttype in book.session.execute(
            text(
                "SELECT obj_guid, string_val FROM slots WHERE name = 'trans-txn-type' "
                "AND string_val IN ('P', 'L')"
            ),
        ).fetchall():
            # Desktop makes a payment out of a register transaction
            # too (Assign as Payment): that one has its own
            # date-posted slot and whatever memos the user typed.
            if guid not in old_payments:
                continue
            txn = book.session.query(Transaction).filter_by(guid=guid).first()
            if txn is None:
                continue
            if ttype == "P":
                doc_splits = [sp for sp in txn.splits if sp.account.type in ("RECEIVABLE", "PAYABLE")]
                others = [sp for sp in txn.splits if sp.account.type not in ("RECEIVABLE", "PAYABLE")]
                memo = next((sp.memo for sp in others if sp.memo), None)
                if memo:
                    for sp in doc_splits:
                        if not sp.memo:
                            sp.memo = memo
                            memos += 1
            if book.session.execute(
                text("SELECT 1 FROM slots WHERE obj_guid = :g AND name = 'date-posted'"),
                {"g": guid},
            ).first():
                self._drop_date_posted_slot(book, txn)
                pruned += 1
        if memos:
            out["payment_memos_completed"] = memos
        if pruned:
            out["payment_slots_pruned"] = pruned

        # ── billterm refcounts: documents + customers + vendors ──
        from piecash.business.invoice import Billterm
        recounted = 0
        for bt in book.session.query(Billterm).all():
            refs = book.session.execute(
                text(
                    "SELECT (SELECT COUNT(*) FROM invoices WHERE terms = :g) + "
                    "(SELECT COUNT(*) FROM customers WHERE terms = :g) + "
                    "(SELECT COUNT(*) FROM vendors WHERE terms = :g)"
                ),
                {"g": bt.guid},
            ).scalar()
            # A posted document's frozen copy carries no count
            # ("children don't need refcounts", gncBillTerm.c).
            if bt.parent_guid:
                continue
            # RAISED, never lowered. The old server left every count
            # at 0, which let desktop delete a term still in use;
            # that is the defect to repair. Desktop's own counts run
            # HIGH (it adds one for each reference it loads and saves
            # the sum), which only keeps a term from being deleted —
            # and lowering one is rewriting a row desktop wrote.
            if int(bt.refcount or 0) < int(refs):
                bt.refcount = int(refs)
                recounted += 1
        if recounted:
            out["billterm_refcounts_recomputed"] = recounted

        # ── credit-note 0 on every document that isn't one ──
        flagged = 0
        for inv in book.session.query(Invoice).all():
            if inv.guid not in old_documents:
                continue
            try:
                inv[self._CREDIT_NOTE_SLOT_KEY]
            except KeyError:
                self._set_is_credit_note(inv, False)
                flagged += 1
        if flagged:
            out["credit_note_flags_completed"] = flagged

        # ── no empty notes slot on a document lot ──
        empty_notes = [
            r[0] for r in book.session.execute(
                text(
                    "SELECT obj_guid FROM slots WHERE name = 'notes' "
                    "AND LENGTH(COALESCE(string_val, '')) = 0"
                ),
            ).fetchall()
            if r[0] in doc_lots and r[0] in old_lots
        ]
        for lot_guid in empty_notes:
            book.session.execute(
                Slot.__table__.delete().where(
                    (Slot.__table__.c.obj_guid == lot_guid)
                    & (Slot.__table__.c.name == "notes")
                )
            )
            _verify_delete(
                book.session, Slot.__table__,
                {"obj_guid": lot_guid, "name": "notes"},
                f"empty notes slot on lot {lot_guid[:8]}",
            )
        if empty_notes:
            out["lot_notes_pruned"] = len(empty_notes)

        book.flush()
        return out

    def _find_invoice_for_lot(self, book, lot):
        """The document a lot belongs to, through its gncInvoice link."""
        from piecash.business.invoice import Invoice
        return book.session.query(Invoice).filter_by(post_lot_guid=lot.guid).first()

    def _backfill_due_dates(self, book) -> int:
        """Write path only: give every posted document whose posting
        transaction lacks ``trans-date-due`` — or carries the
        server's old GDate row for it — the slot desktop would
        have written — ``_billterm_due_date`` over its terms, the
        posting date when there are none. Server posts before 1.5
        wrote the slot only when the caller passed ``due_date``;
        desktop writes it on every post. A rename of nothing, an
        insert of one slot per document, nothing posted; every
        business write calls it through ``_upgrade_book_shapes``.
        Returns how many slots were written.
        """
        from sqlalchemy import text
        from piecash.business.invoice import Invoice

        n = 0
        # Rows the server wrote as GDate (slot_type 10) before the
        # fix: rewrite each in place as GnuCash's timespec row,
        # keeping the date it holds (an explicit due date, or the
        # port's answer) — desktop can't decode the old row at all.
        with_slot: set[str] = set()
        for obj_guid, slot_type, gdate_val in book.session.execute(
            text(
                "SELECT obj_guid, slot_type, gdate_val FROM slots "
                "WHERE name = 'trans-date-due'"
            ),
        ).fetchall():
            with_slot.add(obj_guid)
            if int(slot_type) == 6 or not gdate_val:
                continue
            if isinstance(gdate_val, datetime):
                held = gdate_val.date()
            elif isinstance(gdate_val, date):
                held = gdate_val
            else:
                digits = str(gdate_val).strip().replace("-", "")[:8]
                held = date(
                    int(digits[:4]), int(digits[4:6]), int(digits[6:8]),
                )
            self._write_due_date_slot(book, obj_guid, held)
            n += 1
        for inv in book.session.query(Invoice).filter(
            Invoice.date_posted.isnot(None),
        ).all():
            if not _is_invoice_posted(inv):
                continue
            txn = inv.post_txn
            if txn is None or txn.guid in with_slot:
                continue
            posted = inv.date_posted
            if isinstance(posted, datetime):
                posted = posted.date()
            due = self._billterm_due_date(
                self._invoice_billterm(book, inv), posted,
            )
            self._write_due_date_slot(book, txn.guid, due)
            with_slot.add(txn.guid)
            n += 1
        return n

    def _document_settlement(
        self, book, inv, *, is_bill=None, is_credit_note=None,
    ) -> dict | None:
        """Payment state of a POSTED document, read from its A/R or
        A/P lot. ``None`` when the document is unposted or its lot
        cannot be found.

        This is the one place total/paid/due are derived.
        ``get_invoice``, the document lists, and
        ``get_outstanding_invoices`` all read from here so the
        surfaces agree by construction; ``pay_invoice`` derives
        ``total_paid`` from the same seam. ``grand_total`` is the
        amount the document was POSTED at (``_posted_total``), so
        ``amount_paid`` is always the sum of what the lot's other
        splits settled; the entries are summed only when the posting
        can't be read. Callers that already resolved the side may
        pass ``is_bill`` / ``is_credit_note`` to save a Job query.

        Returns a dict of ``post_account``, ``lot``, ``balance``
        (signed lot balance), ``grand_total``, ``amount_paid``,
        ``amount_due`` (direction-normalized: positive = still owed,
        NEGATIVE = overpaid, never abs()'d), ``overpaid``, and
        ``sign`` (``amount_due == sign * balance``).
        """
        if not _is_invoice_posted(inv):
            return None
        if is_credit_note is None:
            is_credit_note = self._get_is_credit_note(inv)
        if is_bill is None:
            is_bill = self._is_bill_side(
                self._effective_owner_type(book, inv)
            )
        # By primary key, so an account already in the session costs
        # no SQL — a listing asks once per document.
        post_acct = book.session.get(piecash.Account, inv.post_acc_guid)
        if not post_acct:
            return None
        lot_obj = next(
            (l for l in post_acct.lots if l.guid == inv.post_lot_guid),
            None,
        )
        if lot_obj is None:
            return None
        balance = self._calculate_lot_balance(lot_obj)
        # Every amount leaves here at the lot commodity's quantum, so
        # paid/due/total read alike (250.00, not 250 beside 200.00)
        # on every surface and in the audit line that echoes them.
        quantum = _commodity_quantum(post_acct.commodity)
        sign = -1 if (is_bill ^ is_credit_note) else 1
        amount_due = (sign * balance).quantize(quantum)
        grand_total = self._posted_total(inv, lot_obj, sign)
        if grand_total is not None:
            grand_total = grand_total.quantize(quantum)
        else:
            try:
                grand_total = self._get_invoice_entries_and_total(
                    book, inv,
                )["grand_total"].quantize(quantum)
            except ValueError:
                grand_total = max(amount_due, Decimal("0"))
        # Signed arithmetic keeps amount_paid honest when overpaid:
        # grand 3500, due -1000 -> paid 4500.
        return {
            "post_account": post_acct,
            "lot": lot_obj,
            "balance": balance,
            "grand_total": grand_total,
            "amount_paid": grand_total - amount_due + Decimal(0),
            "amount_due": amount_due + Decimal(0),  # never "-0.00"
            # More was paid than was owed. A document whose own total
            # is negative (lines that net to a refund) owes the party
            # from the moment it posts: that is its balance, not an
            # overpayment (adversarial review 2026-09-30, C44).
            "overpaid": (
                amount_due < 0 and not is_credit_note and grand_total >= 0
            ),
            "owed_to_party": grand_total < 0 and amount_due < 0,
            "sign": sign,
        }

    def _document_payments(self, book, inv, settlement) -> list[dict]:
        """What has settled a posted document: every non-voided split
        in its lot except the posting, oldest first.

        ``guid`` is the settling transaction, short, so the caller can
        void or delete it directly. ``amount`` is what it settled, in
        the lot's currency, in the direction ``amount_due`` reads.
        ``from`` names the other side: a lot's title when the other leg
        sits in one (a credit note applied, or the invoice it was
        applied to), otherwise the account the money moved through.
        """
        post_guid = inv.post_txn.guid if inv.post_txn is not None else None
        quantum = _commodity_quantum(settlement["post_account"].commodity)
        prefixes = self._transaction_prefix_map(book)
        doc_currency_guid = inv.currency.guid if inv.currency else None
        rows = []
        for split in settlement["lot"].splits:
            txn = split.transaction
            if txn.guid == post_guid or split.reconcile_state == "v":
                continue
            others = [o for o in txn.splits if o is not split]
            # A lot link names the other document. A payment names the
            # account the money moved through — never the sibling
            # receivable/payable split an overpayment (or a payment
            # shared between documents) leaves beside this one.
            in_lot = (
                next((o for o in others if o.lot is not None), None)
                if self._txn_type(txn) == "L" else None
            )
            elsewhere = [
                o for o in others if o.account_guid != split.account_guid
            ]
            if in_lot is not None:
                source = in_lot.lot.title or in_lot.account.fullname
            elif elsewhere:
                source = max(
                    elsewhere, key=lambda o: abs(o.value),
                ).account.fullname
            elif others:
                source = max(others, key=lambda o: abs(o.value)).account.fullname
            else:
                source = ""
            rows.append({
                "guid": prefixes.get(txn.guid, txn.guid[:8]),
                "date": txn.post_date.isoformat() if txn.post_date else None,
                "amount": str(
                    (-settlement["sign"] * self._lot_split_amount(
                        split, doc_currency_guid,
                    )).quantize(quantum)
                ),
                "from": source,
            })
        rows.sort(key=lambda r: (r["date"] or "", r["guid"]))
        return rows

    def _preload_document_lots(self, book, invoices) -> list:
        """Load the posting accounts of a page of documents with every
        lot and lot split, in one query per level; the caller holds the
        returned list for as long as it reads settlements. The session's
        identity map is weak, so without the reference each row reloaded
        its account, lots, and splits."""
        from sqlalchemy.orm import selectinload

        guids = {
            i.post_acc_guid for i in invoices
            if _is_invoice_posted(i) and i.post_acc_guid
        }
        if not guids:
            return []
        return (
            book.session.query(piecash.Account)
            .options(
                selectinload(piecash.Account.lots)
                .selectinload(piecash.Lot.splits)
            )
            .filter(piecash.Account.guid.in_(guids))
            .all()
        )

    def _document_currency(self, book, code: str):
        """The currency a party or document names: from the book, or
        added from the ISO table if unseen — the rule
        ``create_transaction`` and ``create_price`` already follow.
        Refusing an unseen code sent a caller to ``create_commodity``
        to invent one (a USD at fraction 10000). A code that isn't ISO
        4217 is refused."""
        try:
            return self._get_or_create_currency(book, code)
        except ValueError:
            raise ValueError(
                f"Currency not found: {code} is not an ISO 4217 code"
                + (
                    f" (did you mean {code.upper()}? codes are upper case)"
                    if code != code.upper() else ""
                )
            )

    def _document_status(
        self, book, inv, **known,
    ) -> tuple[str, dict | None]:
        """The shared status word and the settlement it came from.

        open = not yet booked; posted = booked, balance owed; paid =
        balance zero or below (``overpaid`` flags below); a credit note
        at zero reads applied, since it settles by application, not
        cash. The one rule every document surface speaks, read off
        ``_document_settlement``; a posted document whose lot can't be
        found reads posted with no settlement. ``known`` passes a
        caller's already-resolved ``is_bill`` through to the
        settlement.
        """
        if not _is_invoice_posted(inv):
            return "open", None
        settlement = self._document_settlement(book, inv, **known)
        if settlement is None or settlement["amount_due"] > 0:
            return "posted", settlement
        # A negative total still to be refunded is open, not paid.
        if settlement.get("owed_to_party"):
            return "posted", settlement
        settled = "applied" if self._get_is_credit_note(inv) else "paid"
        return settled, settlement

    def _get_invoice_entries_and_total(self, book, inv):
        """Query a document's entries and compute what it comes to —
        GnuCash's arithmetic, via ``_entry_math`` (ports of
        ``gncEntryComputeValueInt`` and
        ``gncInvoiceGetNetAndTaxesInternal``).

        Each line's net is rounded half-up to the document currency;
        tax is summed UNROUNDED per tax account across the document
        and rounded once; a line's discount (which only desktop
        writes) is applied the way the line says. This is the entry
        math for a DRAFT and for posting. A posted document's total
        is read from its posting (``_posted_total``), not from here.

        Aggregates revenue/expense AND tax-payable amounts into one
        ``acct_totals`` dict so ``post_invoice`` emits one split per
        account without knowing about tax.

        Returns:
            Dict with keys:

            - ``rows``: raw SQL rows from the entries table.
            - ``acct_totals``: ``{account_guid: Decimal}`` covering
              revenue/expense AND tax-payable accounts together.
            - ``grand_total``: gross customer-facing total
              (includes tax).
            - ``subtotal``: sum of per-line rounded net values.
            - ``tax_breakdown``: ``{account_guid: Decimal}`` —
              tax-only portion, as it posts.
            - ``tax_by_taxtable``: ``{taxtable_guid: Decimal}`` —
              tax by source taxtable, for display; zero-tax
              taxtables absent. Each is its own unrounded sum
              rounded once, so when two tables share an account
              these need not add up to ``tax_breakdown`` to the
              cent; ``tax_breakdown`` is what posts.

        Raises:
            ValueError: when the invoice has no entries.
        """
        from fractions import Fraction

        from sqlalchemy import text
        from piecash.business.tax import Taxtable

        is_bill = self._is_bill_side(self._effective_owner_type(book, inv))
        if is_bill:
            rows = book.session.execute(
                text("SELECT * FROM entries WHERE bill = :guid"),
                {"guid": inv.guid},
            ).fetchall()
        else:
            rows = book.session.execute(
                text("SELECT * FROM entries WHERE invoice = :guid"),
                {"guid": inv.guid},
            ).fetchall()

        if not rows:
            raise ValueError(
                f"Cannot post: {self._doc_noun(inv).lower()} {inv.id} "
                f"has no entries"
            )

        # Taxtable resolution is cached so an invoice with many
        # lines sharing the same taxtable hits SQL once per
        # distinct taxtable, not once per line.
        taxtable_cache: dict[str, list] = {}

        def _resolve_taxtable_entries(taxtable_guid):
            if not taxtable_guid:
                return []
            if taxtable_guid in taxtable_cache:
                return taxtable_cache[taxtable_guid]
            tt = book.session.query(Taxtable).filter_by(
                guid=taxtable_guid,
            ).first()
            if not tt:
                # Defensive: ``i_taxtable``/``b_taxtable`` points at
                # a missing row. Entry creation validates this; if
                # we land here the book is mid-corruption — treat
                # as no-tax rather than crash the math seam.
                taxtable_cache[taxtable_guid] = []
                return []
            resolved = [
                _entry_math.TaxEntry(
                    kind=(
                        _entry_math.AMT_PERCENT
                        if e.type == "percentage"
                        else _entry_math.AMT_VALUE
                    ),
                    amount=Fraction(e.amount),
                    account=e.account_guid,
                )
                for e in tt.entries
            ]
            taxtable_cache[taxtable_guid] = resolved
            return resolved

        fraction = inv.currency.fraction
        is_cn = self._get_is_credit_note(inv)
        sign = -1 if is_cn else 1

        lines = []
        raw_by_taxtable: dict[str, Fraction] = {}
        for row in rows:
            taxtable_guid = row.b_taxtable if is_bill else row.i_taxtable
            account, values = self._entry_line_values(
                row, is_bill, _resolve_taxtable_entries(taxtable_guid),
            )
            lines.append((account, values))
            if taxtable_guid and values.taxes:
                raw_by_taxtable[taxtable_guid] = (
                    raw_by_taxtable.get(taxtable_guid, Fraction(0))
                    + sign * values.tax_total
                )

        totals = _entry_math.document_totals(lines, fraction, is_cn)

        tax_by_taxtable = {}
        for taxtable_guid, raw in raw_by_taxtable.items():
            rounded = _entry_math.round_half_up(raw, fraction)
            if rounded != 0:
                tax_by_taxtable[taxtable_guid] = rounded

        return {
            "rows": rows,
            # ``(account_guid, EntryValues)`` per row, same order.
            "lines": lines,
            "acct_totals": totals.by_account,
            "grand_total": totals.total,
            "subtotal": totals.net,
            "tax_breakdown": totals.tax_by_account,
            "tax_by_taxtable": tax_by_taxtable,
        }

    # gncEntry.h GncEntryPaymentType, as stored in entries.b_paytype:
    # GNC_PAYMENT_CASH = 1, GNC_PAYMENT_CARD = 2.
    _PAYMENT_CARD = 2

    def _card_charges(self, book, inv, totals: dict | None = None) -> dict:
        """What an employee's expense voucher charges to the company
        card instead of owing to the employee — the
        ``GNC_PAYMENT_CARD`` branch of ``gncInvoicePostToAccount``.

        Applies only when the voucher's employee has a credit-card
        account (``employees.ccard_guid``): each line paid by card
        (``b_paytype`` 2) at its rounded value, plus the voucher's
        "extra to charge card" amount (``invoices.charge_amt``).
        Desktop sets both in its voucher window; this server writes
        neither, so they are only ever read here, off a voucher
        drafted in desktop.

        Returns ``{"account": Account | None, "lines": [(description,
        Decimal)], "extra": Decimal, "total": Decimal}`` in the
        document's sign; ``account`` is ``None`` (and the rest zero)
        when nothing goes to a card.
        """
        from fractions import Fraction

        nothing = {
            "account": None, "lines": [], "extra": Decimal(0),
            "total": Decimal(0),
        }
        if inv.owner_type != 5:
            return nothing
        employee = self._find_employee_by_guid(book, inv.owner_guid)
        card_guid = getattr(employee, "ccard_guid", None)
        if not card_guid:
            return nothing
        account = book.session.get(piecash.Account, card_guid)
        if account is None:
            return nothing
        if totals is None:
            try:
                totals = self._get_invoice_entries_and_total(book, inv)
            except ValueError:
                return nothing
        fraction = inv.currency.fraction
        sign = -1 if self._get_is_credit_note(inv) else 1
        lines = []
        for row, (_acct, values) in zip(totals["rows"], totals["lines"]):
            if int(row.b_paytype or 0) != self._PAYMENT_CARD:
                continue
            lines.append((
                row.description or "",
                _entry_math.round_half_up(sign * values.value, fraction),
            ))
        extra = Decimal(0)
        num = inv._charge_amt_num
        if num:
            extra = _entry_math.round_half_up(
                Fraction(int(num), int(inv._charge_amt_denom or 1)),
                fraction,
            )
        total = sum((v for _, v in lines), Decimal(0)) + extra
        if not lines and not extra:
            return nothing
        return {
            "account": account, "lines": lines, "extra": extra,
            "total": total,
        }

    def _billterm_return_child(self, book, term):
        """``gncBillTermReturnChild(term, TRUE)``: the frozen copy of
        a billing term that a POSTED document points at, so editing
        the term later changes what new documents get and not what
        old ones were posted under.

        A term that is already a child (or hidden) is returned as it
        is. Otherwise an existing child of this term is reused when
        it still matches the term field for field, and a new one is
        written when none does: the same name and values,
        ``invisible`` 1, ``parent`` the term, ``refcount`` 0
        ("children don't need refcounts", gncBillTerm.c). The
        engine tracks "the" child of a term in memory and forgets it
        when the term is edited; matching on the fields is that rule
        for a process that keeps nothing in memory.
        """
        import uuid
        from piecash.business.invoice import Billterm

        if term is None:
            return None
        if term.parent_guid or term.invisible:
            return term

        def fields(t):
            return (
                t.name, t.description, t.type, t.duedays, t.discountdays,
                t._discount_num, t._discount_denom, t.cutoff,
            )

        for child in book.session.query(Billterm).filter(
            Billterm.parent_guid == term.guid,
        ).order_by(Billterm.guid).all():
            if child.invisible and fields(child) == fields(term):
                return child
        child_guid = uuid.uuid4().hex
        book.session.execute(
            Billterm.__table__.insert().values(
                guid=child_guid,
                name=term.name,
                description=term.description,
                refcount=0,
                invisible=_gnc_bool(True),
                parent=term.guid,
                type=term.type,
                duedays=term.duedays,
                discountdays=term.discountdays,
                discount_num=term._discount_num,
                discount_denom=term._discount_denom,
                cutoff=term.cutoff,
            )
        )
        _verify_write(
            book.session, Billterm.__table__, child_guid,
            f"posted copy of billterm '{term.name}'",
        )
        return book.session.query(Billterm).filter_by(guid=child_guid).first()

    # ── Customer / Vendor / Billterm CRUD ─────────────────────────

    # piecash's names for the book's ID counters (``counters/gnc…``).
    _COUNTER_SLOTS = {
        "counter_customer": "counters/gncCustomer",
        "counter_vendor": "counters/gncVendor",
        "counter_employee": "counters/gncEmployee",
        "counter_invoice": "counters/gncInvoice",
        "counter_job": "counters/gncJob",
        "counter_bill": "counters/gncBill",
        "counter_exp_voucher": "counters/gncExpVoucher",
        "counter_order": "counters/gncOrder",
    }

    # A counter format as File > Properties > Counters stores it: a
    # printf format with exactly one integer conversion (li / lli /
    # I64i, GnuCash's PRIi64 spellings; ``%.6li`` is the default) and
    # optional literal text either side
    # (qof_book_validate_counter_format).
    _COUNTER_FORMAT = re.compile(
        r"(?P<prefix>(?:[^%]|%%)*)"
        r"%(?P<flags>[-+ #0']*)(?P<width>[0-9]*)(?:\.(?P<precision>[0-9]+))?"
        r"(?:lli|li|I64i|lld|ld|I64d|d|i)"
        r"(?P<suffix>(?:[^%]|%%)*)"
    )

    @classmethod
    def _counter_id(cls, book, counter_attr: str, value: int) -> str:
        """The ID GnuCash would issue for a counter value: the book's
        own format for that counter when it has one
        (``counter_formats/gncInvoice`` and its siblings,
        ``qof_book_increment_and_format_counter``), six zero-padded
        digits otherwise. The server ignored the format, so a book
        numbering its invoices ``INV-47`` got ``000048`` next and
        carried two schemes (adversarial review 2026-09-30, FC-17).
        """
        from sqlalchemy import text

        default = f"{int(value):06d}"
        key = cls._COUNTER_SLOTS.get(counter_attr)
        if not key:
            return default
        try:
            row = book.session.execute(
                text(
                    "SELECT c.string_val FROM slots f "
                    "JOIN slots c ON c.obj_guid = f.guid_val "
                    "WHERE f.obj_guid = :book AND f.slot_type = 9 "
                    "AND f.name = 'counter_formats' AND c.name = :name"
                ),
                {
                    "book": book.guid,
                    "name": "counter_formats/" + key.split("/", 1)[1],
                },
            ).first()
        except Exception:
            _rollback_if_aborted(book.session)
            return default
        fmt = row[0] if row else None
        match = cls._COUNTER_FORMAT.fullmatch(fmt) if fmt else None
        if match is None:
            return default
        spec = (
            "%" + match["flags"].replace("'", "") + match["width"]
            + (f".{match['precision']}" if match["precision"] else "") + "d"
        )
        return (
            match["prefix"].replace("%%", "%")
            + spec % int(value)
            + match["suffix"].replace("%%", "%")
        )

    @classmethod
    def _repair_double_counters(cls, book) -> int:
        """Rewrite any ID counter stored as a DOUBLE as the int64
        GnuCash means it to be. Called before every auto-numbered
        create.

        GnuCash 5.0 and 5.1 saved the counters set in File >
        Properties as doubles (bug 798930). Desktop reads such a
        counter anyway — ``qof_book_get_counter``: "Might be a double
        because of bug 798930", then a cast — and stores it back as
        an integer the next time it issues an ID. Here the float
        went into ``f"{cnt:06d}"`` (and piecash's own ``"{:06d}"``
        for parties and jobs) and every auto-numbered create raised
        ``Unknown format code 'd' for object of type 'float'``; a
        customer, which takes no ID of its own, could not be created
        at all (adversarial review 2026-09-30, FC-2). piecash will
        not put an int in a double slot, so the row is replaced.
        """
        repaired = 0
        for attr, key in cls._COUNTER_SLOTS.items():
            value = getattr(book, attr)
            if isinstance(value, float):
                # Drop the double row, then set through piecash's own
                # counter attribute — the path every counter advance
                # already takes — which writes the int64 row.
                del book[key]
                setattr(book, attr, int(value))
                repaired += 1
        return repaired

    def _create_business_person(
        self,
        cls,
        *,
        book,
        name: str,
        currency: str | None = None,
        address: dict | None = None,
        **extra_kwargs,
    ) -> dict:
        """Shared create path for Customer / Vendor / Employee.

        Currency resolution (explicit mnemonic or book default),
        optional Address construction, entity instantiation, save,
        and the canonical create response — in one place.

        Class-specific fields pass through ``**extra_kwargs``
        unexamined: Customer and Vendor take ``notes=""``; Employee
        has no ``notes`` column and rejects the kwarg.

        Returns:
            ``{"id": ..., "name": ..., "currency": ..., "status": "created"}``
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        from piecash.business.person import Address

        # Cap free-text byte lengths up front.
        notes_kwarg = extra_kwargs.get("notes")
        self._validate_business_freetext(
            notes=notes_kwarg, address=address,
        )

        if currency:
            currency_obj = self._document_currency(book, currency)
        else:
            currency_obj = self._require_default_currency(book)

        addr = None
        if address:
            addr = Address(
                name=address.get("name", name),
                addr1=address.get("addr1", ""),
                addr2=address.get("addr2", ""),
                addr3=address.get("addr3", ""),
                addr4=address.get("addr4", ""),
                phone=address.get("phone", ""),
                fax=address.get("fax", ""),
                email=address.get("email", ""),
            )

        self._repair_double_counters(book)
        entity = cls(
            name=name,
            currency=currency_obj,
            address=addr,
            book=book,
            **extra_kwargs,
        )
        # piecash issued six digits; the book's own format wins.
        counter_attr = getattr(cls, "_counter_name", None)
        if counter_attr:
            entity.id = self._counter_id(
                book, counter_attr, getattr(book, counter_attr),
            )
        book.save()

        # Business-object ``guid`` is omitted from write
        # responses — ``id`` is the working handle.
        return {
            "id": entity.id,
            "name": entity.name,
            "currency": currency_obj.mnemonic,
            "status": "created",
        }

    # Address sub-fields piecash exposes on the Address record. Used
    # both to validate caller-supplied dict keys and to iterate during
    # update.
    _ADDRESS_FIELDS = (
        "name", "addr1", "addr2", "addr3", "addr4",
        "phone", "fax", "email",
    )

    # Free-text caps on business-entity fields — same shape as the
    # caps on ``void_transaction(reason)`` and
    # ``set_account_slot(value)``. Notes can be paragraphs; address
    # sub-fields are one-liners; the bounds reflect that.
    _NOTES_MAX_BYTES = 4 * 1024
    _ADDRESS_FIELD_MAX_BYTES = 1024

    @classmethod
    def _validate_business_freetext(
        cls,
        *,
        notes: str | None = None,
        address: dict | None = None,
    ) -> None:
        """Validate notes / address sub-field byte lengths before
        they reach the ORM. UTF-8 byte length, not characters — the
        backing store is SQLite TEXT. Raises ValueError naming the
        offending field; empty/missing values pass through.
        """
        if notes is not None:
            # The notes columns are VARCHAR(2048) in GnuCash's schema;
            # a longer note fit the byte cap below and failed as a raw
            # DataError on PostgreSQL and MySQL (C65).
            _check_text(notes, _TEXT_WIDTH, "notes")
            byte_len = len(notes.encode("utf-8"))
            if byte_len > cls._NOTES_MAX_BYTES:
                raise ValueError(
                    f"notes exceeds {cls._NOTES_MAX_BYTES}-byte cap "
                    f"({byte_len} bytes supplied). Shorten the value "
                    f"and retry."
                )
        if address:
            for key in cls._ADDRESS_FIELDS:
                value = address.get(key)
                _check_text(value, _TEXT_WIDTH, f"address.{key}")
                if value is None:
                    continue
                if not isinstance(value, str):
                    raise ValueError(
                        f"address.{key} must be a string (got "
                        f"{type(value).__name__})."
                    )
                byte_len = len(value.encode("utf-8"))
                if byte_len > cls._ADDRESS_FIELD_MAX_BYTES:
                    raise ValueError(
                        f"address.{key} exceeds "
                        f"{cls._ADDRESS_FIELD_MAX_BYTES}-byte cap "
                        f"({byte_len} bytes supplied). Shorten and "
                        f"retry."
                    )

    def _update_business_person(
        self,
        *,
        book,
        entity,
        entity_label: str,
        name: str | None = None,
        currency: str | None = None,
        notes: str | None = None,
        active: bool | None = None,
        address: dict | None = None,
    ) -> dict:
        """Shared update path for Customer / Vendor / Employee.

        Mutates only the fields the caller supplies. Diff-style
        response: ``{id, status, ...changed_fields}`` — no full
        entity echo; address changes show only the sub-fields that
        actually changed.

        Address handling: ``address=None`` leaves the record
        untouched; ``address={...}`` merges the supplied sub-fields
        onto the existing record (creating one if absent). Missing
        sub-keys are unchanged; **to clear a sub-field, pass an
        empty string explicitly**. Unknown keys raise so a typo
        doesn't silently no-op.

        Other semantics: ``currency`` sets the default trading
        currency only (existing documents untouched); ``notes`` is
        Customer/Vendor only (Employee has no notes column);
        ``active=False`` archives without deleting.

        Raises:
            ValueError: Currency unknown, unknown address keys,
                notes on Employee, or no fields supplied.
        """
        # Validate address keys upfront — a typo like ``"addresss":
        # "..."`` would silently no-op without this check.
        if address is not None:
            unknown = set(address.keys()) - set(self._ADDRESS_FIELDS)
            if unknown:
                raise ValueError(
                    f"Unknown address field(s): {sorted(unknown)}. "
                    f"Valid keys: {', '.join(self._ADDRESS_FIELDS)}."
                )

        # Stage audit before-state — the decorator reads it from
        # the thread-local rather than reopening the book.
        before = {
            "id": entity.id,
            "name": entity.name,
            "currency": (
                entity.currency.mnemonic if entity.currency else None
            ),
            "active": bool(entity.active),
        }
        if hasattr(entity, "notes"):
            before["notes"] = entity.notes or ""
        before_addr = self._address_to_dict(entity)
        if before_addr:
            before["address"] = before_addr
        self._stage_audit_before(before)

        changed: dict = {}

        if name is not None and name != entity.name:
            entity.name = name
            changed["name"] = name

        if currency is not None:
            new_currency = self._document_currency(book, currency)
            if new_currency != entity.currency:
                entity.currency = new_currency
                changed["currency"] = currency

        if notes is not None:
            if not hasattr(entity, "notes"):
                # Employee has no notes column.
                raise ValueError(
                    f"{entity_label} has no notes field — drop "
                    f"``notes=`` from the update call."
                )
            # Cap notes byte length up front.
            self._validate_business_freetext(notes=notes)
            current_notes = entity.notes or ""
            if current_notes != notes:
                entity.notes = notes
                changed["notes"] = notes

        if active is not None and bool(active) != bool(entity.active):
            entity.active = _gnc_bool(active)
            changed["active"] = bool(active)

        if address is not None:
            # Cap address-field byte lengths up front.
            self._validate_business_freetext(address=address)
            # piecash's ``Address`` is a composite view over raw
            # ``addr_*`` columns on the Customer / Vendor / Employee
            # row. Mutation through the composite (``entity.address
            # .addr1 = ...``) doesn't flush the underlying column
            # change — only direct assignment to the raw column
            # attribute (``entity.addr_addr1 = ...``) persists. The
            # ``_address_to_dict`` reader already pulls from the raw
            # columns, so writes go to the same place reads come from.
            addr_changed: dict = {}
            for key in self._ADDRESS_FIELDS:
                if key not in address:
                    continue
                new_val = address[key]
                column = f"addr_{key}"
                if (getattr(entity, column) or "") != new_val:
                    setattr(entity, column, new_val)
                    addr_changed[key] = new_val
            if addr_changed:
                changed["address"] = addr_changed

        if not changed:
            raise ValueError(
                f"No changes supplied — pass at least one field to "
                f"update on {entity_label.lower()} {entity.id!r}."
            )

        book.save()

        # ``guid`` omitted — see _create_business_person.
        return {
            "id": entity.id,
            "status": "updated",
            **changed,
        }

    def create_customer(
        self,
        name: str,
        currency: str | None = None,
        notes: str = "",
        address: dict | None = None,
    ) -> dict:
        """Create a new customer.

        Args:
            name: Customer name.
            currency: ISO currency code. Defaults to book's default currency.
            notes: Optional notes.
            address: Optional address dict with keys: name, addr1, addr2,
                     addr3, addr4, phone, fax, email.

        Returns:
            Dict with id, name, currency, status.
        """
        from piecash.business.person import Customer

        with self.open(readonly=False) as book:
            return self._create_business_person(
                Customer, book=book, name=name,
                currency=currency, address=address, notes=notes,
            )

    def list_customers(
        self,
        active_only: bool = True,
        compact: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict | str:
        """List all customers.

        Leads with a ``Showing X-Y of Z customers`` indicator; page
        with ``offset``.

        Args:
            active_only: If True, only return active customers.
            compact: If True, return compact one-line-per-customer string.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return.

        Returns:
            Compact string or verbose envelope.
        """
        with self.open() as book:
            customers = sorted(book.customers, key=lambda c: c.name)
            if active_only:
                customers = [c for c in customers if c.active]

            page, indicator = _paginate(
                customers, offset=offset, limit=limit,
                entity_name="customers",
            )
            if compact:
                lines = [indicator]
                lines += [self._customer_to_compact_line(c) for c in page]
                return "\n".join(lines)
            else:
                return {
                    "showing": indicator,
                    "total": len(customers),
                    "offset": offset,
                    "count": len(page),
                    "customers": [self._customer_to_dict(c) for c in page],
                }

    def get_customer(self, customer_id: str) -> dict:
        """Get customer details by ID.

        Args:
            customer_id: Human-readable customer ID (e.g., '000001').

        Returns:
            Dict with full customer details.

        Raises:
            ValueError: If customer not found.
        """
        with self.open() as book:
            customer = self._find_customer(book, customer_id)
            if not customer:
                raise ValueError(f"Customer not found: {customer_id}")
            return self._customer_to_dict(customer)

    def create_vendor(
        self,
        name: str,
        currency: str | None = None,
        notes: str = "",
        address: dict | None = None,
    ) -> dict:
        """Create a new vendor.

        Args:
            name: Vendor name.
            currency: ISO currency code. Defaults to book's default currency.
            notes: Optional notes.
            address: Optional address dict with keys: name, addr1, addr2,
                     addr3, addr4, phone, fax, email.

        Returns:
            Dict with id, name, currency, status.
        """
        from piecash.business.person import Vendor

        with self.open(readonly=False) as book:
            return self._create_business_person(
                Vendor, book=book, name=name,
                currency=currency, address=address, notes=notes,
            )

    def list_vendors(
        self,
        active_only: bool = True,
        compact: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict | str:
        """List all vendors.

        Leads with a ``Showing X-Y of Z vendors`` indicator; page with
        ``offset``.

        Args:
            active_only: If True, only return active vendors.
            compact: If True, return compact one-line-per-vendor string.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return.

        Returns:
            Compact string or verbose envelope.
        """
        with self.open() as book:
            vendors = sorted(book.vendors, key=lambda v: v.name)
            if active_only:
                vendors = [v for v in vendors if v.active]

            page, indicator = _paginate(
                vendors, offset=offset, limit=limit, entity_name="vendors",
            )
            if compact:
                lines = [indicator]
                lines += [self._vendor_to_compact_line(v) for v in page]
                return "\n".join(lines)
            else:
                return {
                    "showing": indicator,
                    "total": len(vendors),
                    "offset": offset,
                    "count": len(page),
                    "vendors": [self._vendor_to_dict(v) for v in page],
                }

    def get_vendor(self, vendor_id: str) -> dict:
        """Get vendor details by ID.

        Args:
            vendor_id: Human-readable vendor ID (e.g., '000001').

        Returns:
            Dict with full vendor details.

        Raises:
            ValueError: If vendor not found.
        """
        with self.open() as book:
            vendor = self._find_vendor(book, vendor_id)
            if not vendor:
                raise ValueError(f"Vendor not found: {vendor_id}")
            return self._vendor_to_dict(vendor)

    def create_employee(
        self,
        name: str,
        currency: str | None = None,
        address: dict | None = None,
    ) -> dict:
        """Create a new employee.

        Employee has no ``notes`` field (unlike Customer/Vendor);
        ``acl``/``language``/``workday``/``rate`` are not exposed.

        Args:
            name: Employee name.
            currency: ISO currency code. Defaults to book's default currency.
            address: Optional address dict with keys: name, addr1, addr2,
                     addr3, addr4, phone, fax, email.

        Returns:
            Dict with id, name, currency, status.
        """
        from piecash.business.person import Employee

        with self.open(readonly=False) as book:
            return self._create_business_person(
                Employee, book=book, name=name,
                currency=currency, address=address,
            )

    def list_employees(
        self,
        active_only: bool = True,
        compact: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict | str:
        """List all employees.

        Leads with a ``Showing X-Y of Z employees`` indicator; page
        with ``offset``.

        Args:
            active_only: If True, only return active employees.
            compact: If True, return compact one-line-per-employee string.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return.

        Returns:
            Compact string or verbose envelope.
        """
        with self.open() as book:
            employees = sorted(book.employees, key=lambda e: e.name)
            if active_only:
                employees = [e for e in employees if e.active]

            page, indicator = _paginate(
                employees, offset=offset, limit=limit,
                entity_name="employees",
            )
            if compact:
                lines = [indicator]
                lines += [self._employee_to_compact_line(e) for e in page]
                return "\n".join(lines)
            else:
                return {
                    "showing": indicator,
                    "total": len(employees),
                    "offset": offset,
                    "count": len(page),
                    "employees": [self._employee_to_dict(e) for e in page],
                }

    def get_employee(self, employee_id: str) -> dict:
        """Get employee details by ID.

        Args:
            employee_id: Human-readable employee ID (e.g., '000001').

        Returns:
            Dict with full employee details.

        Raises:
            ValueError: If employee not found.
        """
        with self.open() as book:
            employee = self._find_employee(book, employee_id)
            if not employee:
                raise ValueError(f"Employee not found: {employee_id}")
            return self._employee_to_dict(employee)

    def update_customer(
        self,
        customer_id: str,
        name: str | None = None,
        currency: str | None = None,
        notes: str | None = None,
        active: bool | None = None,
        address: dict | None = None,
    ) -> dict:
        """Update an existing customer's mutable fields.

        ``None`` = no change on every parameter; pass an empty
        string to clear ``notes``. Currency change sets the
        customer's *default* trading currency for future documents
        only. See ``_update_business_person`` for address-merge
        semantics, the diff-style response, and failure modes.
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        with self.open(readonly=False) as book:
            customer = self._find_customer(book, customer_id)
            if not customer:
                raise ValueError(f"Customer not found: {customer_id}")
            return self._update_business_person(
                book=book, entity=customer, entity_label="Customer",
                name=name, currency=currency, notes=notes,
                active=active, address=address,
            )

    def update_vendor(
        self,
        vendor_id: str,
        name: str | None = None,
        currency: str | None = None,
        notes: str | None = None,
        active: bool | None = None,
        address: dict | None = None,
    ) -> dict:
        """Update an existing vendor's mutable fields.

        Same semantics as ``update_customer``; see
        ``_update_business_person`` for details.
        """
        with self.open(readonly=False) as book:
            vendor = self._find_vendor(book, vendor_id)
            if not vendor:
                raise ValueError(f"Vendor not found: {vendor_id}")
            return self._update_business_person(
                book=book, entity=vendor, entity_label="Vendor",
                name=name, currency=currency, notes=notes,
                active=active, address=address,
            )

    def update_employee(
        self,
        employee_id: str,
        name: str | None = None,
        currency: str | None = None,
        active: bool | None = None,
        address: dict | None = None,
    ) -> dict:
        """Update an existing employee's mutable fields.

        Employee has no ``notes`` column, so the parameter is
        omitted. Otherwise identical to ``update_customer``.
        """
        with self.open(readonly=False) as book:
            employee = self._find_employee(book, employee_id)
            if not employee:
                raise ValueError(f"Employee not found: {employee_id}")
            return self._update_business_person(
                book=book, entity=employee, entity_label="Employee",
                name=name, currency=currency, notes=None,
                active=active, address=address,
            )

    def create_billterm(
        self,
        name: str,
        due_days: int = 30,
        description: str = "",
        discount_days: int = 0,
        discount_percent: str = "0",
    ) -> dict:
        """Create a new billing term.

        Args:
            name: Billterm name (e.g., 'Net 30').
            due_days: Number of days until payment is due.
            description: Optional description.
            discount_days: Days within which early discount applies.
            discount_percent: Early payment discount percentage.

        Returns:
            Dict with name, due_days, status.
        """
        import uuid
        from piecash.business.invoice import Billterm

        _check_text(name, _TEXT_WIDTH, "Billterm name")
        _check_one_line(name, "Billterm name")
        _check_text(description, _TEXT_WIDTH, "Billterm description")
        discount = _to_decimal(discount_percent)
        # gncBillTerm has no meaning for a negative day count or a
        # discount outside 0–100%, and a discount window longer than
        # the term can never be met (adversarial review 2026-09-30,
        # BL-23).
        if due_days < 0 or discount_days < 0:
            raise ValueError(
                f"due_days and discount_days cannot be negative "
                f"(got {due_days} and {discount_days})"
            )
        if discount_days > due_days:
            raise ValueError(
                f"discount_days ({discount_days}) is longer than "
                f"due_days ({due_days}): the discount window would "
                f"outlast the term"
            )
        if due_days > 36500:
            # A century. An unbounded count overflowed the posting's
            # due-date arithmetic (scoped review 2026-10-06, IN-9).
            raise ValueError(f"due_days must be at most 36500, got {due_days}")
        if not Decimal(0) <= discount <= Decimal(100):
            raise ValueError(
                f"discount_percent must be between 0 and 100, got "
                f"{discount}"
            )
        disc_str = str(discount)
        if "." in disc_str:
            decimals = len(disc_str.split(".")[1])
            disc_denom = 10 ** decimals
            disc_num = int(discount * disc_denom)
        else:
            disc_num = int(discount)
            disc_denom = 1

        with self.open(readonly=False) as book:
            # Billterms are addressed by name everywhere else
            # (``term=`` on the document tools resolves the first
            # visible match) — a second row with the same name
            # would make every lookup silently ambiguous.
            existing = self._exact(
                book.session.query(Billterm).filter(
                    Billterm.name == name, Billterm.invisible == 0
                ),
                "name", name,
            )
            if existing is not None:
                raise ValueError(
                    f"Billterm already exists: '{name}' "
                    f"(due in {existing.duedays} days)"
                )

            bt_guid = uuid.uuid4().hex

            book.session.execute(
                Billterm.__table__.insert().values(
                    guid=bt_guid,
                    name=name,
                    description=description,
                    refcount=0,
                    invisible=0,
                    type="GNC_TERM_TYPE_DAYS",
                    duedays=due_days,
                    discountdays=discount_days,
                    discount_num=disc_num,
                    discount_denom=disc_denom,
                    cutoff=0,
                )
            )
            _verify_write(
                book.session, Billterm.__table__, bt_guid,
                f"Billterm '{name}'",
            )

            book.save()

            # ``guid`` omitted — billterms addressed by ``name``.
            return {
                "name": name,
                "due_days": due_days,
                "status": "created",
            }

    def list_billterms(
        self, compact: bool = True, limit: int = 50, offset: int = 0,
    ) -> dict | str:
        """List all billing terms.

        Leads with a ``Showing X-Y of Z billterms`` indicator; page
        with ``offset``.

        Args:
            compact: If True, return compact one-line-per-term string.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return.

        Returns:
            Compact string or verbose envelope.
        """
        from piecash.business.invoice import Billterm

        with self.open() as book:
            terms = book.session.query(Billterm).filter(
                Billterm.invisible == 0
            ).order_by(Billterm.name).all()

            page, indicator = _paginate(
                terms, offset=offset, limit=limit, entity_name="billterms",
            )
            if compact:
                lines = [indicator]
                lines += [
                    f"{_tsv_cell(t.name)}\t{t.duedays} days" for t in page
                ]
                return "\n".join(lines)
            else:
                return {
                    "showing": indicator,
                    "total": len(terms),
                    "offset": offset,
                    "count": len(page),
                    "billterms": [self._billterm_to_dict(t) for t in page],
                }

    # ── Taxtable CRUD ─────────────────────────────────────────────
    #
    # Taxtables route sales-tax math on document line entries. Each
    # ``TaxtableEntry`` contributes either a percentage rate (5.00 =
    # 5%) or a flat value routed to a specific GL account; a
    # multi-entry taxtable (GST 5% + PST 7%) produces one tax split
    # per tax account at posting (math in ``_entry_math``, GnuCash's
    # own, via ``_get_invoice_entries_and_total``; ``_add_entry``
    # wires entries to taxtables).
    #
    # **Refcount discipline.** GnuCash desktop maintains
    # ``Taxtable.refcount``; piecash does not. We bump it manually
    # on entry create/delete for desktop interop, but every
    # lifecycle check here uses ``_compute_taxtable_refcount`` — an
    # indexed COUNT over ``entries``, authoritative regardless of
    # the stored column. Voided invoices still pin their taxtables
    # (their entry rows persist for audit trail).

    @staticmethod
    def _compute_taxtable_refcount(book, taxtable_guid: str) -> int:
        """Count Entry rows referencing this taxtable via
        ``i_taxtable`` or ``b_taxtable``. Authoritative for delete
        guards and update warnings — independent of the stored
        ``Taxtable.refcount`` column which is maintained for desktop
        interop but not used for our own logic.
        """
        from sqlalchemy import text
        row = book.session.execute(
            text(
                "SELECT COUNT(*) FROM entries "
                "WHERE i_taxtable = :guid OR b_taxtable = :guid"
            ),
            {"guid": taxtable_guid},
        ).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _taxtable_entry_summary(e) -> str:
        """One-token compact summary of a taxtable entry.

        ``5%→GST Payable`` for percentage entries, ``$5→Eco Fee``
        for flat-value. The arrow makes the routing direction
        visually unmistakable.
        """
        acct_name = e.account.name if e.account else "?"
        if e.type == "percentage":
            return f"{e.amount}%→{acct_name}"
        return f"${e.amount}→{acct_name}"

    def _validate_taxtable_entries(
        self, book, entries: list[dict],
    ) -> list[dict]:
        """Validate a list of taxtable-entry dicts and resolve their
        accounts. Returns piecash-ready ``{type, amount, account}``
        records (``amount`` as Decimal, ``account`` as the piecash
        object). Raises ValueError naming the failing entry's index.

        Validations:
          - non-empty list
          - ``type`` in ``{"value", "percentage"}``
          - amount parses to Decimal, > 0; percentage < 100 (rates
            are percent, not fraction — >=100% is almost certainly
            user error)
          - account resolves and is ASSET or LIABILITY (sales-tax
            payable / input-tax-credit receivable; anything else
            books tax into the wrong section)
          - all entries share one commodity (one taxtable per
            jurisdiction/commodity is the supported model)
        """
        if not entries:
            raise ValueError(
                "Taxtable must have at least one entry"
            )

        resolved: list[dict] = []
        commodities_seen: set[str] = set()

        for i, e in enumerate(entries):
            type_val = e.get("type")
            if type_val not in ("value", "percentage"):
                raise ValueError(
                    f"Entry {i}: type must be 'value' or "
                    f"'percentage', got {type_val!r}"
                )

            try:
                amount = _to_decimal(str(e.get("amount", "")))
            except Exception:
                raise ValueError(
                    f"Entry {i}: amount {e.get('amount')!r} not a "
                    f"valid decimal"
                )
            # GnuCash's own rule (dialog-tax-table.c): a percentage
            # runs from -100 to 100 inclusive, and negative entries
            # are allowed on purpose — a reverse-charge table pairs
            # +20 with -20. Zero is a rate too (zero-rated supplies).
            # The server refused all three (adversarial review
            # 2026-09-30, C51).
            if type_val == "percentage" and abs(amount) > Decimal("100"):
                raise ValueError(
                    f"Entry {i}: percentage rate {amount} is outside "
                    f"-100 to 100. Rates are expressed as a percentage "
                    f"(5.0 for 5%, not 0.05)."
                )

            account_ref = e.get("account")
            if not account_ref:
                raise ValueError(f"Entry {i}: account is required")
            acct = self._resolve_account(book, account_ref)
            if not acct:
                raise ValueError(
                    f"Entry {i}: account not found: {account_ref!r}"
                )
            if acct.type not in ("ASSET", "LIABILITY"):
                raise ValueError(
                    f"Entry {i}: account {acct.fullname!r} has type "
                    f"{acct.type!r}; taxtable entries must reference "
                    f"ASSET (input-tax-credit receivable) or "
                    f"LIABILITY (output sales-tax payable) accounts. "
                    f"Got something else — verify the account "
                    f"hierarchy."
                )
            commodities_seen.add(acct.commodity.guid)
            resolved.append({
                "type": type_val,
                "amount": amount,
                "account": acct,
            })

        if len(commodities_seen) > 1:
            raise ValueError(
                f"Taxtable entries must all reference accounts in "
                f"the same commodity; got accounts in "
                f"{len(commodities_seen)} different commodities. "
                f"Multi-currency taxtables are rejected — split "
                f"into one taxtable per jurisdiction/commodity."
            )

        return resolved

    @staticmethod
    def _entry_line_values(row, is_bill: bool, tax_entries):
        """One ``entries`` row through ``_entry_math.entry_values``
        (GnuCash's ``gncEntryComputeValueInt``), the way
        ``gncEntryRecomputeValues`` calls it: the invoice side with
        the line's discount, the bill side with none, and the tax
        table only when the line is flagged taxable. Returns
        ``(account_guid, EntryValues)`` from the STORED quantity;
        ``_entry_math.document_totals`` applies the credit-note sign.
        """
        from fractions import Fraction

        qty = Fraction(row.quantity_num or 0, row.quantity_denom or 1)
        if is_bill:
            price = Fraction(row.b_price_num or 0, row.b_price_denom or 1)
            taxable = bool(row.b_taxable)
            tax_included = bool(row.b_taxincluded)
            account = row.b_acct
            # gncEntryRecomputeValues: the bill side is computed with
            # gnc_numeric_zero(), GNC_AMT_TYPE_VALUE, GNC_DISC_PRETAX.
            discount = Fraction(0)
            disc_type = _entry_math.AMT_VALUE
            disc_how = _entry_math.DISC_PRETAX
        else:
            price = Fraction(row.i_price_num or 0, row.i_price_denom or 1)
            taxable = bool(row.i_taxable)
            tax_included = bool(row.i_taxincluded)
            account = row.i_acct
            discount = Fraction(
                row.i_discount_num or 0, row.i_discount_denom or 1,
            )
            # A string GnuCash does not recognize keeps gncEntryCreate's
            # default (its loader warns and moves on); rows written by
            # server 1.2-1.4 hold ''.
            disc_type = (
                row.i_disc_type
                if row.i_disc_type in (
                    _entry_math.AMT_VALUE, _entry_math.AMT_PERCENT,
                ) else _entry_math.DEFAULT_DISC_TYPE
            )
            disc_how = (
                row.i_disc_how
                if row.i_disc_how in (
                    _entry_math.DISC_PRETAX, _entry_math.DISC_SAMETIME,
                    _entry_math.DISC_POSTTAX,
                ) else _entry_math.DEFAULT_DISC_HOW
            )
        return account, _entry_math.entry_values(
            qty, price,
            tax_entries if taxable else None,
            tax_included,
            discount, disc_type, disc_how,
        )

    def create_taxtable(
        self,
        name: str,
        entries: list[dict],
    ) -> dict:
        """Create a new tax table.

        Entries contribute either a percentage rate
        (``type='percentage'``, ``amount=5.00`` = 5%) or a flat
        value, each routed to an ASSET or LIABILITY account; at
        posting each entry produces its own split. Validation rules
        (account types, same-commodity constraint, amount bounds)
        live on ``_validate_taxtable_entries``.

        Args:
            name: Taxtable name. Must be unique within the book.
            entries: List of ``{type, amount, account}`` dicts.

        Returns:
            ``{name, entry_count, entries, status='created'}``.

        Raises:
            ValueError: duplicate name or any validation failure.
        """
        from piecash.business.tax import Taxtable, TaxtableEntry

        # taxtables.name is the narrowest text column GnuCash has.
        _check_text(name, _TAXTABLE_NAME_WIDTH, "Taxtable name")
        _check_one_line(name, "Taxtable name")
        with self.open(readonly=False) as book:
            existing = self._find_taxtable(book, name)
            if existing:
                raise ValueError(
                    f"Taxtable {name!r} already exists "
                    f"(guid={existing.guid[:8]})"
                )

            resolved = self._validate_taxtable_entries(book, entries)

            tt = Taxtable(
                name=name,
                entries=[
                    TaxtableEntry(
                        type=r["type"],
                        amount=r["amount"],
                        account=r["account"],
                    )
                    for r in resolved
                ],
            )
            book.session.add(tt)
            book.flush()

            # Capture before-close to avoid DetachedInstanceError
            # on attribute access after ``book.save()`` exits the
            # session.
            tt_guid = tt.guid
            tt_name = tt.name
            account_paths = {
                r["account"].guid: r["account"].fullname
                for r in resolved
            }
            entry_dicts = [
                self._taxtable_entry_to_dict(
                    e, account_paths=account_paths,
                )
                for e in tt.entries
            ]

            book.save()

            # ``guid`` omitted — taxtables addressed by ``name``.
            return {
                "name": tt_name,
                "entry_count": len(entry_dicts),
                "entries": entry_dicts,
                "status": "created",
            }

    def list_taxtables(
        self, compact: bool = True, limit: int = 50, offset: int = 0,
    ) -> dict | str:
        """List all tax tables.

        Leads with a ``Showing X-Y of Z taxtables`` indicator; page
        with ``offset``. Compact (default): one line per taxtable,
        ``name<TAB>N entries: 5%→GST Payable, 7%→PST Payable``.
        Verbose: envelope of full dicts with resolved account paths
        and computed refcount.
        """
        from piecash.business.tax import Taxtable

        with self.open() as book:
            # Live tables only; see _find_taxtable.
            tables = book.session.query(Taxtable).filter(
                Taxtable.invisible == 0,
                Taxtable.parent_guid.is_(None),
            ).order_by(Taxtable.name).all()

            page, indicator = _paginate(
                tables, offset=offset, limit=limit,
                entity_name="taxtables",
            )
            if compact:
                lines = [indicator]
                for tt in page:
                    summary = ", ".join(
                        self._taxtable_entry_summary(e)
                        for e in tt.entries
                    )
                    n = len(tt.entries)
                    suffix = "entry" if n == 1 else "entries"
                    lines.append(
                        f"{_tsv_cell(tt.name)}\t{n} {suffix}: {summary}"
                    )
                return "\n".join(lines)

            return {
                "showing": indicator,
                "total": len(tables),
                "offset": offset,
                "count": len(page),
                "taxtables": [
                    self._taxtable_to_dict(
                        tt,
                        account_paths={
                            e.account_guid: e.account.fullname
                            for e in tt.entries
                        },
                        refcount=self._compute_taxtable_refcount(
                            book, tt.guid,
                        ),
                    )
                    for tt in page
                ],
            }

    def get_taxtable(self, name: str) -> dict:
        """Full details for a tax table.

        Returns ``{name, refcount, entries: [...]}`` with resolved
        account paths; ``refcount`` is the SQL-computed count of
        Entry rows referencing this taxtable.

        Raises:
            ValueError: taxtable not found.
        """
        with self.open() as book:
            tt = self._find_taxtable(book, name)
            if not tt:
                raise ValueError(f"Taxtable not found: {name!r}")
            return self._taxtable_to_dict(
                tt,
                account_paths={
                    e.account_guid: e.account.fullname
                    for e in tt.entries
                },
                refcount=self._compute_taxtable_refcount(
                    book, tt.guid,
                ),
            )

    def update_taxtable(
        self,
        name: str,
        new_name: str | None = None,
        entries: list[dict] | None = None,
        force: bool = False,
    ) -> dict:
        """Update a tax table's name and/or entries.

        Diff-style response: only changed fields are returned.

        **Entry replacement on an in-use taxtable rewrites the
        displayed tax math live**: posted documents keep their
        stored splits, but their displayed totals recompute from
        the new entries. When the SQL-computed refcount > 0
        (voided invoices count too), replacing entries requires
        ``force=True``; prefer creating a new taxtable for future
        documents instead.

        Args:
            name: Current taxtable name.
            new_name: New name; rejected on collision.
            entries: Replacement list, validated like
                ``create_taxtable``. Old entries delete via the
                relation's ``delete-orphan`` cascade.
            force: Required to replace entries when refcount > 0.

        Raises:
            ValueError: not found; no fields supplied; name
                collision; validation failure; in-use without force.
        """
        if new_name is None and entries is None:
            raise ValueError(
                "update_taxtable requires at least one of "
                "new_name or entries."
            )

        from piecash.business.tax import TaxtableEntry

        with self.open(readonly=False) as book:
            tt = self._find_taxtable(book, name)
            if not tt:
                raise ValueError(f"Taxtable not found: {name!r}")
            tt_guid = tt.guid

            # Capture before-state for the audit log (entries
            # snapshot serialized eagerly so detach doesn't bite
            # the formatter at write time).
            before_entries = [
                self._taxtable_entry_to_dict(
                    e,
                    account_paths={
                        e.account_guid: e.account.fullname,
                    },
                )
                for e in tt.entries
            ]
            self._stage_audit_before({
                "name": tt.name,
                "entries": before_entries,
            })

            changed: dict = {}

            if new_name is not None and new_name != tt.name:
                _check_text(new_name, _TAXTABLE_NAME_WIDTH, "Taxtable name")
                _check_one_line(new_name, "Taxtable name")
                collision = self._find_taxtable(book, new_name)
                if collision and collision.guid != tt.guid:
                    raise ValueError(
                        f"Taxtable {new_name!r} already exists "
                        f"(guid={collision.guid[:8]})"
                    )
                changed["name"] = {
                    "before": tt.name, "after": new_name,
                }
                tt.name = new_name

            if entries is not None:
                refcount = self._compute_taxtable_refcount(
                    book, tt_guid,
                )
                if refcount > 0 and not force:
                    raise ValueError(
                        f"Taxtable {name!r} is referenced by "
                        f"{refcount} entries. Replacing its "
                        f"entries rewrites the tax math everywhere "
                        f"the table is read LIVE: already-posted "
                        f"documents keep their original splits, "
                        f"but their DISPLAYED totals recompute "
                        f"from the new entries — outstanding lists "
                        f"would show phantom amount_paid/amount_due "
                        f"(recomputed total vs the lot's real "
                        f"balance). Prefer creating a NEW taxtable "
                        f"for future documents; pass ``force=True`` "
                        f"only if you accept that historical-"
                        f"display skew."
                    )
                resolved = self._validate_taxtable_entries(
                    book, entries,
                )
                # Replacing via slice assignment relies on the
                # entries relation's ``cascade="all, delete-orphan"``
                # to remove the displaced rows. The new TaxtableEntry
                # objects auto-register with the taxtable via the
                # back_populates relation; no explicit session.add()
                # needed.
                tt.entries[:] = [
                    TaxtableEntry(
                        type=r["type"],
                        amount=r["amount"],
                        account=r["account"],
                    )
                    for r in resolved
                ]
                # Flush so the new entries' ``account_guid`` FK and
                # autoincrement ``id`` columns are populated before
                # we serialize the after-state. Pre-flush,
                # ``e.account_guid`` is None on the new entries and
                # ``_taxtable_entry_to_dict`` would drop the resolved
                # ``account`` path. Matches the explicit flush in
                # ``create_taxtable``.
                book.flush()
                after_entries = [
                    self._taxtable_entry_to_dict(
                        e,
                        account_paths={
                            r["account"].guid: r["account"].fullname
                            for r in resolved
                        },
                    )
                    for e in tt.entries
                ]
                changed["entries"] = {
                    "before": before_entries,
                    "after": after_entries,
                }

            book.save()

            if not changed:
                # ``guid`` omitted.
                return {
                    "name": name,
                    "status": "unchanged",
                }

            return {
                "guid": tt_guid,
                "name": new_name if new_name else name,
                "status": "updated",
                "changed": changed,
            }

    def delete_taxtable(self, name: str) -> dict:
        """Delete a tax table.

        Refuses when the SQL-computed refcount > 0 (voided invoices
        still pin their taxtables — see the section header). Child
        TaxtableEntry rows clean up via the delete-orphan cascade.

        Raises:
            ValueError: taxtable not found, or refcount > 0.
        """
        from piecash.business.tax import Taxtable

        with self.open(readonly=False) as book:
            tt = self._find_taxtable(book, name)
            if not tt:
                raise ValueError(f"Taxtable not found: {name!r}")
            tt_guid = tt.guid

            refcount = self._compute_taxtable_refcount(book, tt_guid)
            if refcount > 0:
                raise ValueError(
                    f"Cannot delete taxtable {name!r}: {refcount} "
                    f"entries reference it. Remove or re-assign "
                    f"those entries first. (Note: voided invoices "
                    f"still pin their taxtables — voided entry "
                    f"rows persist for audit-trail purposes.)"
                )

            # Capture serializable snapshot for the audit log
            # before delete (entries are detached after save).
            self._stage_audit_before({
                "name": name,
                "entries": [
                    self._taxtable_entry_to_dict(
                        e,
                        account_paths={
                            e.account_guid: e.account.fullname,
                        },
                    )
                    for e in tt.entries
                ],
            })

            book.session.delete(tt)
            book.save()

            from gnucash_mcp.book._base import _verify_delete
            _verify_delete(
                book.session, Taxtable.__table__,
                {"guid": tt_guid},
                f"Taxtable {name!r}",
            )

            return {
                "guid": tt_guid,
                "name": name,
                "status": "deleted",
            }

    # ── Invoice / Bill creation, posting, payment ─────────────────
    #
    # Customer invoices and vendor bills share the ``invoices`` table,
    # differing only in ``owner_type`` (2 vs 4) and a matched set of
    # label / counter / finder conventions. The config table below
    # captures those conventions; ``_create_business_document`` consumes
    # it and services both create paths from a single implementation.

    _BUSINESS_DOC_CONFIG: dict[int, dict] = {
        2: {  # customer invoice
            "owner_label": "Customer",
            "doc_label": "Invoice",
            "owner_id_key": "customer_id",
            "doc_id_param": "invoice_id",
            "counter_attr": "counter_invoice",
            "find_owner_method": "_find_customer",
        },
        4: {  # vendor bill
            "owner_label": "Vendor",
            "doc_label": "Bill",
            "owner_id_key": "vendor_id",
            "doc_id_param": "bill_id",
            "counter_attr": "counter_bill",
            "find_owner_method": "_find_vendor",
        },
        5: {  # employee expense voucher
            "owner_label": "Employee",
            "doc_label": "Voucher",
            "owner_id_key": "employee_id",
            "doc_id_param": "voucher_id",
            "counter_attr": "counter_exp_voucher",
            "find_owner_method": "_find_employee",
        },
    }

    # ── Owner-type label helpers ─────────────────────────────────
    # Three counterparty types — binary "is_bill = owner_type == 4"
    # idioms mislabel vouchers; these maps keep dispatch three-way.

    # Response ``type`` field — lowercase, used by the audit log
    # decorator to swap entity_type for the post/pay/unpost
    # polymorphism.
    _OWNER_TYPE_TO_RESPONSE_TYPE = {2: "invoice", 4: "bill", 5: "voucher"}

    # Compact-line type tag (short, all-caps). Invoices stay "INV"
    # for backward compat with existing render tests; bills /
    # vouchers get explicit tags.
    _OWNER_TYPE_TO_COMPACT_TAG = {2: "INV", 4: "BILL", 5: "VCHR"}

    # Audit log entity_type — matches the (entity_type, operation)
    # dispatch table in logging_config.py.
    _OWNER_TYPE_TO_AUDIT_ENTITY = {
        2: "invoice",
        4: "bill",
        5: "voucher",
    }

    @staticmethod
    def _is_bill_side(owner_type: int) -> bool:
        """Bills (4) and vouchers (5) both represent "company owes
        someone" semantics — same posting direction, same entry
        column group (``b_*``), same allowed account types.

        For job-attached invoices (owner_type=3), pass the job's
        owner_type instead — see ``_effective_owner_type``.
        """
        return owner_type in (4, 5)

    @staticmethod
    def _effective_owner_type(book, invoice) -> int:
        """Resolve a document's "semantic" owner_type.

        Direct documents return owner_type unchanged (2/4/5);
        job-attached invoices (owner_type=3) chase through the Job
        to its underlying 2/4 — the side every posting-direction /
        validation / label check actually cares about. Falls back
        to the raw owner_type on a dangling owner_guid.

        Callers that also need the Job should use
        ``_resolve_owner_type_and_job`` (single query, both outputs).
        """
        if invoice.owner_type != 3:
            return invoice.owner_type
        job = BusinessMixin._find_job_by_guid(book, invoice.owner_guid)
        if job is None:
            return invoice.owner_type
        return job.owner_type

    @staticmethod
    def _resolve_owner_type_and_job(book, invoice):
        """Single-query variant of ``_effective_owner_type`` that
        also returns the linked Job.

        Returns ``(effective_owner_type, job_or_none)`` — Job is
        None for direct documents and on dangling owner_guid.
        Callers needing both should use this rather than two
        side-by-side lookups chasing the same Job row.
        """
        if invoice.owner_type != 3:
            return invoice.owner_type, None
        job = BusinessMixin._find_job_by_guid(book, invoice.owner_guid)
        if job is None:
            return invoice.owner_type, None
        return job.owner_type, job

    # Title-case document label for errors / status / audit entries.
    _OWNER_TYPE_TO_DOC_LABEL = {2: "Invoice", 4: "Bill", 5: "Voucher"}

    @staticmethod
    def _doc_label_for(owner_type: int | None) -> str:
        """Title-case label naming the document type — used in
        error messages and status strings. ``None`` falls back to
        the generic ``"Document"`` since we don't know what kind
        the caller meant; the three known types map cleanly."""
        if owner_type is None:
            return "Document"
        return BusinessMixin._OWNER_TYPE_TO_DOC_LABEL.get(
            owner_type, "Document"
        )

    @staticmethod
    def _doc_noun(inv) -> str:
        """What to call THIS document in a sentence: ``Credit note``
        when its slot says so, else the owner type's label. A refusal
        on a credit note read "Invoice CN3" (bookkeeper, second-review
        loop)."""
        if BusinessMixin._get_is_credit_note(inv):
            return "Credit note"
        return BusinessMixin._doc_label_for(inv.owner_type)

    # ── Credit-note slot helpers ─────────────────────────────────
    #
    # GnuCash stores the credit-note flag in slots, not as a
    # column: KVP key ``credit-note``, integer value ``1`` for
    # credit notes, slot absent for normal documents. The flag
    # is owner-type-agnostic — a customer invoice or vendor bill
    # with ``credit-note=1`` is the credit-note form of that
    # document, with reversed posting direction at post time.
    #
    # We add a second slot, ``gnc-mcp/applies-to-invoice``, that
    # links a credit note back to its source document. GnuCash
    # desktop doesn't track this linkage — its Process Payment
    # dialog handles credit-vs-invoice netting through user
    # selection, not stored references. The ``gnc-mcp/`` prefix
    # signals this is an MCP-server extension (per our slot
    # convention: bare keys for universal concepts, namespaced
    # for tool-specific state). Stored value is the source
    # invoice's 32-char GUID; displayed as the human-readable
    # ``{id, type}`` pair via ``_resolve_applies_to``.

    _CREDIT_NOTE_SLOT_KEY = "credit-note"
    _APPLIES_TO_SLOT_KEY = "gnc-mcp/applies-to-invoice"

    @staticmethod
    def _get_is_credit_note(invoice) -> bool:
        """Read the GnuCash ``credit-note`` slot. True iff value=1."""
        from gnucash_mcp.book._base import _slot_bool
        return _slot_bool(
            invoice, BusinessMixin._CREDIT_NOTE_SLOT_KEY,
        ) is True

    @staticmethod
    def _set_is_credit_note(invoice, value: bool = True) -> None:
        """Set or clear the GnuCash ``credit-note`` slot.

        Stores integer ``1`` for credit notes and ``0`` otherwise, as
        gncInvoiceSetIsCreditNote does; the reader treats an absent
        slot as 0 too.
        """
        # Desktop stores 1 or 0 (g_value_set_int64 (&v, credit_note ?
        # 1 : 0)); the reader treats absence as 0.
        invoice[BusinessMixin._CREDIT_NOTE_SLOT_KEY] = 1 if value else 0

    @staticmethod
    def _get_applies_to_invoice_guid(invoice) -> str | None:
        """Read the source-invoice GUID this credit note applies
        to, if set. Returns None when no source is linked."""
        try:
            raw = invoice[BusinessMixin._APPLIES_TO_SLOT_KEY]
        except KeyError:
            return None
        val = _slot_value_str(raw)
        return val if val else None

    @staticmethod
    def _set_applies_to_invoice_guid(invoice, source_guid: str) -> None:
        """Link this credit note to a source invoice by GUID. The
        stored value is the canonical 32-char hex GUID; display
        helpers resolve it back to the human-readable ID."""
        invoice[BusinessMixin._APPLIES_TO_SLOT_KEY] = source_guid

    @staticmethod
    def _resolve_applies_to(book, invoice) -> dict | None:
        """Resolve the applies-to slot to a ``{id, type}`` dict
        suitable for display in tool responses. Returns None when:

        - no source is linked (normal credit note that floats),
        - the slot points at a GUID that doesn't exist anymore
          (dangling reference; surface as absent rather than
          crash the response).
        """
        guid = BusinessMixin._get_applies_to_invoice_guid(invoice)
        if not guid:
            return None
        from piecash.business.invoice import Invoice
        source = book.session.query(Invoice).filter_by(guid=guid).first()
        if not source:
            return None
        return {
            "id": source.id,
            "type": BusinessMixin._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                source.owner_type, "invoice"
            ),
        }

    def _create_business_document(
        self,
        *,
        owner_type: int,
        owner_id: str,
        date_opened: str | None = None,
        notes: str = "",
        currency: str | None = None,
        term: str | None = None,
        doc_id: str | None = None,
        extra_slots: dict | None = None,
        job_id: str | None = None,
        force: bool = False,
    ) -> dict:
        """Shared create path for invoices, bills, and vouchers.

        All three hit the ``invoices`` table with the same insert,
        differing only in the label / counter / finder conventions
        in ``_BUSINESS_DOC_CONFIG``. Resolves owner + currency +
        billterm, handles custom-ID vs auto-counter, writes with
        ``_verify_write``.

        Currency resolution when ``currency`` is omitted: the
        owner's trading currency first, book default as fallback —
        a USD vendor's bill should be USD even on a CNY book.

        Returns:
            ``{id, <owner_id_key>, date_opened, status}``
        """
        import uuid
        from piecash.business.invoice import Billterm, Invoice

        if owner_type not in self._BUSINESS_DOC_CONFIG:
            raise ValueError(f"Unknown owner_type: {owner_type}")
        config = self._BUSINESS_DOC_CONFIG[owner_type]
        find_owner = getattr(self, config["find_owner_method"])

        # Desktop: date_opened at the neutral time (10:59:00 UTC,
        # dialog-invoice.c gnc_time64_get_day_neutral).
        open_date = _neutral_time(
            date.fromisoformat(date_opened) if date_opened else date.today()
        )

        with self.open(readonly=False) as book:
            self._repair_double_counters(book)
            owner = find_owner(book, owner_id)
            if not owner:
                raise ValueError(
                    f"{config['owner_label']} not found: {owner_id}"
                )

            # Job linkage: the job must exist, belong to the named
            # owner, and match the owner_type. On success the insert
            # uses owner_type=3 / owner_guid=job.guid (GnuCash's
            # polymorphic owner encoding); the customer/vendor
            # relationship is preserved through the Job row.
            job_obj = None
            if job_id:
                if owner_type == 5:
                    raise ValueError(
                        "Employee vouchers cannot be grouped under "
                        "a job — piecash's job model is "
                        "customer/vendor only."
                    )
                job_obj = self._find_job(book, job_id)
                if not job_obj:
                    raise ValueError(f"Job not found: {job_id}")
                if job_obj.owner_type != owner_type:
                    expected = (
                        "customer" if owner_type == 2 else "vendor"
                    )
                    got = (
                        "customer" if job_obj.owner_type == 2
                        else "vendor"
                    )
                    raise ValueError(
                        f"Job {job_id!r} is a {got} job; this "
                        f"is a {expected} document. Customer "
                        f"invoices can only be grouped under "
                        f"customer jobs, vendor bills under "
                        f"vendor jobs."
                    )
                if job_obj.owner_guid != owner.guid:
                    job_owner = self._find_invoice_owner_by_guid(
                        book, job_obj.owner_type, job_obj.owner_guid,
                    )
                    raise ValueError(
                        f"Job {job_id!r} belongs to "
                        f"{(job_owner.id if job_owner else '?')!r}, "
                        f"not {owner_id!r}. The job and the "
                        f"document must reference the same "
                        f"customer/vendor."
                    )

            currency_warning = None
            if currency:
                currency_obj = self._document_currency(book, currency)
                currency_guid = currency_obj.guid
                # Desktop has no such document. Its invoice window
                # takes the currency from the owner
                # (dialog-invoice.c, gncInvoiceSetCurrency(invoice,
                # gncOwnerGetCurrency(owner)), bug 728074) and sets
                # it back when the document is saved there; and its
                # party balance (gncOwnerGetBalanceInCurrency) counts
                # only receivable/payable accounts in the OWNER's
                # currency, so the document is left out of what the
                # party owes — the engine answered 220 for a customer
                # with 220 in USD invoices and an unpaid EUR 100 one
                # (engine twin, 2026-09-30). The ruling on finding
                # C48 of the adversarial review was: warn, and refuse
                # by default if desktop is shown to misread it. It
                # was. ``force`` keeps the door open for a party
                # really billed in a second currency.
                owner_currency = getattr(owner, "currency", None)
                if (
                    owner_currency is not None
                    and owner_currency.guid != currency_guid
                ):
                    owner_label = getattr(owner, "name", owner_id)
                    divergence = (
                        f"GnuCash desktop only creates a document in "
                        f"its owner's currency: its invoice window "
                        f"sets the currency back to the owner's when "
                        f"the document is saved there, and its "
                        f"balance for {owner_label} counts only "
                        f"{owner_currency.mnemonic} receivables and "
                        f"payables, so this document would be left "
                        f"out of it."
                    )
                    if not force:
                        raise ValueError(
                            f"currency={currency_obj.mnemonic!r} is not "
                            f"{owner_label}'s currency "
                            f"({owner_currency.mnemonic}). {divergence} "
                            f"Omit currency to bill in "
                            f"{owner_currency.mnemonic}; or, if this "
                            f"party is billed in "
                            f"{currency_obj.mnemonic}, give it a party "
                            f"record in that currency (create_party "
                            f"with currency="
                            f"{currency_obj.mnemonic!r}). force=true "
                            f"creates the document as asked."
                        )
                    currency_warning = (
                        f"This document is in {currency_obj.mnemonic}, "
                        f"but {owner_label}'s currency is "
                        f"{owner_currency.mnemonic}. {divergence}"
                    )
            else:
                # Owner currency first, book default as defensive
                # fallback (see docstring). Falling back to the book
                # default unconditionally breaks cross-currency
                # posting: a USD vendor's bill on a CNY book would be
                # created in CNY, post_invoice would see matching
                # commodities and skip rate conversion — $500 booked
                # as ¥500.
                owner_currency = getattr(owner, "currency", None)
                if owner_currency is not None:
                    currency_guid = owner_currency.guid
                else:
                    currency_guid = self._require_default_currency(
                        book,
                    ).guid

            term_guid = None
            if term:
                bt = self._exact(
                    book.session.query(Billterm).filter(
                        Billterm.name == term, Billterm.invisible == 0
                    ),
                    "name", term,
                )
                if not bt:
                    raise ValueError(f"Billterm not found: {term}")
                term_guid = bt.guid

            if doc_id is not None:
                if not doc_id.strip():
                    raise ValueError(
                        f"{config['doc_id_param']} must not be blank"
                    )
                # One line, no padding, GnuCash's column width: a
                # caller-supplied ID skipped every gate and could
                # forge a listing row or be stored padded and then
                # not found (scoped review 2026-10-06, IN-2).
                _check_one_line(doc_id, config["doc_id_param"])
                _check_text(doc_id, _TEXT_WIDTH, config["doc_id_param"])
                if doc_id != doc_id.strip():
                    raise ValueError(
                        f"{config['doc_id_param']} {doc_id!r} begins or "
                        f"ends with whitespace"
                    )
                existing = self._find_invoice(
                    book, doc_id, owner_type=owner_type
                )
                if existing:
                    raise ValueError(
                        f"{config['doc_label']} with ID "
                        f"'{doc_id}' already exists"
                    )
            else:
                # Auto-generate the next document ID. The book
                # counter SHOULD be canonical, but it can drift below
                # the table's actual MAX(id) (raw-SQL imports,
                # out-of-band edits); trusting it alone auto-assigns
                # a colliding ID that routes every subsequent lookup
                # to the wrong record. Use max(counter, max numeric
                # id) + 1 and re-sync the counter. Non-numeric custom
                # IDs are skipped.
                book_counter = getattr(book, config["counter_attr"])
                existing_ids = book.session.query(Invoice.id).filter(
                    Invoice.owner_type == owner_type
                ).all()
                max_numeric = 0
                for (existing_id,) in existing_ids:
                    try:
                        max_numeric = max(max_numeric, int(existing_id))
                    except (ValueError, TypeError):
                        continue
                cnt = max(book_counter, max_numeric) + 1
                setattr(book, config["counter_attr"], cnt)
                doc_id = self._counter_id(book, config["counter_attr"], cnt)

            inv_guid = uuid.uuid4().hex
            book.session.execute(
                Invoice.__table__.insert().values(
                    guid=inv_guid,
                    id=doc_id,
                    date_opened=open_date,
                    date_posted=None,
                    notes=notes,
                    active=1,
                    currency=currency_guid,
                    # When linked to a job, the invoice's
                    # polymorphic owner pointer routes to the
                    # Job row (owner_type=3) — the job carries
                    # the underlying customer/vendor reference.
                    owner_type=3 if job_obj else owner_type,
                    owner_guid=(
                        job_obj.guid if job_obj else owner.guid
                    ),
                    terms=term_guid,
                    billing_id="",
                    post_txn=None,
                    post_lot=None,
                    post_acc=None,
                    billto_type=None,
                    billto_guid=None,
                    charge_amt_num=0,
                    charge_amt_denom=1,
                )
            )
            _verify_write(
                book.session, Invoice.__table__, inv_guid,
                f"{config['doc_label']} '{doc_id}'",
            )

            # Desktop's gncInvoiceSetTerms increments the term's
            # refcount; the column is the number of documents (and
            # customers, vendors) referencing it (billterm twin,
            # 2026-09-29).
            if term_guid:
                from piecash.business.invoice import Billterm
                bt = book.session.query(Billterm).filter_by(guid=term_guid).first()
                if bt is not None:
                    bt.refcount = (bt.refcount or 0) + 1

            # Apply caller-supplied slots BEFORE save so slot writes
            # and the row insert land in one transaction — preserves
            # the "one book open per write" invariant.
            new_inv = book.session.query(Invoice).filter_by(
                guid=inv_guid,
            ).first()
            if extra_slots:
                for key, value in extra_slots.items():
                    new_inv[key] = value
            # Desktop writes credit-note 0 on every document that is
            # not a credit note (gncInvoiceSetIsCreditNote(FALSE)
            # stores int64 0); absence is the server's old shape.
            if not self._get_is_credit_note(new_inv):
                self._set_is_credit_note(new_inv, False)

            book.save()

            # ``guid`` omitted — invoices/bills/vouchers/
            # credit notes addressed by ``id``.
            result = {
                "id": doc_id,
                config["owner_id_key"]: owner_id,
                # The audit CREATE line renders ``Name (id)`` from this.
                "owner_name": getattr(owner, "name", None),
                "date_opened": str(open_date.date()),
                "status": "created",
            }
            if currency_warning is not None:
                result["warnings"] = [currency_warning]
            return result

    def create_invoice(
        self,
        customer_id: str,
        date_opened: str | None = None,
        notes: str = "",
        currency: str | None = None,
        term: str | None = None,
        invoice_id: str | None = None,
        job_id: str | None = None,
        force: bool = False,
    ) -> dict:
        """Create a customer invoice.

        Args:
            customer_id: Customer ID (e.g., '000001').
            date_opened: ISO date. Defaults to today.
            notes: Optional notes.
            currency: ISO code. Defaults to the customer's currency,
                then the book default — see
                ``_create_business_document``.
            term: Billterm name (e.g., 'Net 30'). Optional.
            invoice_id: Custom invoice number; auto-generated when
                omitted.
            job_id: Optional Job to group this invoice under. Must
                be a customer-job belonging to the same customer.

        Returns:
            Dict with id, customer_id, date_opened, status.
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        return self._create_business_document(
            owner_type=2,
            owner_id=customer_id,
            date_opened=date_opened,
            notes=notes,
            currency=currency,
            term=term,
            doc_id=invoice_id,
            job_id=job_id,
            force=force,
        )

    def create_bill(
        self,
        vendor_id: str,
        date_opened: str | None = None,
        notes: str = "",
        currency: str | None = None,
        term: str | None = None,
        bill_id: str | None = None,
        job_id: str | None = None,
        force: bool = False,
    ) -> dict:
        """Create a vendor bill.

        Args:
            vendor_id: Vendor ID (e.g., '000001').
            date_opened: ISO date. Defaults to today.
            notes: Optional notes.
            currency: ISO code. Defaults to the vendor's currency,
                then the book default.
            term: Billterm name. Optional.
            bill_id: Custom bill number; auto-generated when omitted.
            job_id: Optional vendor-job to group this bill under.

        Returns:
            Dict with id, vendor_id, date_opened, status.
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        return self._create_business_document(
            owner_type=4,
            owner_id=vendor_id,
            date_opened=date_opened,
            notes=notes,
            currency=currency,
            term=term,
            doc_id=bill_id,
            job_id=job_id,
            force=force,
        )

    def create_voucher(
        self,
        employee_id: str,
        date_opened: str | None = None,
        notes: str = "",
        currency: str | None = None,
        term: str | None = None,
        voucher_id: str | None = None,
        force: bool = False,
    ) -> dict:
        """Create an employee expense voucher.

        A voucher is the document an employee submits for
        reimbursement; it posts as a liability like a vendor bill
        and ``pay_invoice`` settles it.

        Args:
            employee_id: Employee ID (e.g., '000001').
            date_opened: ISO date. Defaults to today.
            notes: Optional notes.
            currency: ISO code. Defaults to the employee's currency,
                then the book default.
            term: Billterm name. Optional.
            voucher_id: Custom number; auto-generated when omitted.

        Returns:
            Dict with id, employee_id, date_opened, status.
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        return self._create_business_document(
            owner_type=5,
            owner_id=employee_id,
            date_opened=date_opened,
            notes=notes,
            currency=currency,
            term=term,
            doc_id=voucher_id,
            force=force,
        )

    # ── Credit-note resolution ─────────────────────────────────
    #
    # Credit notes share the ``invoices`` table with their
    # non-credit twins; the ``credit-note`` slot is the only
    # differentiator. This helper centralizes lookup + validation.

    def _resolve_credit_note(
        self, book, credit_note_id: str, owner_type: str | None = None,
    ):
        """Find a credit note by ID, validating the document IS
        flagged as a credit note.

        ``owner_type`` disambiguates ID collisions; None lets
        ``_find_invoice`` resolve or raise its collision error.
        Employee owner_type raises — credit notes are
        customer/vendor only (see ``create_credit_note``).

        Raises:
            ValueError: not found, not a credit note, or ambiguous.
        """
        int_ot = (
            self._parse_owner_type(owner_type)
            if owner_type else None
        )
        if int_ot == 5:
            # The create path rejects employee credit notes;
            # surface the same constraint on lookup.
            raise ValueError(
                "Credit notes are not supported for employees. "
                "Use unpost_document + edit on the original voucher "
                "to amend an employee reimbursement."
            )
        inv = self._find_invoice(
            book, credit_note_id, owner_type=int_ot,
        )
        if not inv:
            raise ValueError(
                f"Credit note not found: {credit_note_id}"
            )
        if not self._get_is_credit_note(inv):
            # Regular invoice/bill/voucher with this ID: name the
            # right tool so the LLM course-corrects in one hop.
            # Three-way — a binary branch would misname voucher tools.
            _DOC_TYPES = {
                2: "invoice", 4: "bill", 5: "voucher",
            }
            doc_type = _DOC_TYPES.get(inv.owner_type, "invoice")
            raise ValueError(
                f"{self._doc_label_for(inv.owner_type)} "
                f"{credit_note_id} is not a credit note. Use "
                f"add_document_entry / delete_document with "
                f"document_type='{doc_type}' for the regular "
                f"document, or check the ID."
            )
        return inv

    def create_credit_note(
        self,
        owner_id: str,
        owner_type: str,
        applies_to_invoice_id: str | None = None,
        date_opened: str | None = None,
        notes: str = "",
        currency: str | None = None,
        term: str | None = None,
        credit_note_id: str | None = None,
        force: bool = False,
    ) -> dict:
        """Create a credit note against a customer invoice or
        vendor bill.

        A credit note is the audit-trail-preserving way to reverse
        part or all of a posted invoice. At post time the posting
        direction reverses: customer credit notes debit Income and
        credit A/R; vendor credit notes debit A/P and credit
        Expense.

        **Linking**: ``applies_to_invoice_id`` ties the credit note
        to its source (stored as the ``gnc-mcp/applies-to-invoice``
        slot, surfaced as ``applies_to={id, type}``). The source
        must exist, belong to the same owner, not itself be a
        credit note, and match any explicit ``currency``; when
        ``currency`` is omitted the source's is inherited. Omit the
        link for floating credit notes applied later via
        ``apply_credit_note``.

        **Employees excluded**: GnuCash desktop has no UI for
        employee credit notes; creating them here would produce
        documents the desktop can't view. Use ``unpost_document`` +
        edit instead.

        Args:
            owner_id: Customer or vendor ID.
            owner_type: 'customer' or 'vendor'.
            credit_note_id: Custom ID; auto-generates from the
                invoice/bill counter (GnuCash shares the sequence
                with credit notes).

        Returns:
            Create response plus ``is_credit_note=True`` and
            ``applies_to`` when linked.

        Raises:
            ValueError: invalid/employee owner_type, or any
                source-link validation failure.
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        int_owner_type = self._parse_owner_type(owner_type)
        if int_owner_type == 5:
            raise ValueError(
                "Credit notes are not supported for employees. "
                "GnuCash desktop has no UI for employee credit "
                "notes; supporting them at the MCP layer would "
                "create documents desktop users can't view or "
                "edit. Use unpost_document + edit on the original "
                "voucher to amend an employee reimbursement."
            )
        if int_owner_type not in (2, 4):
            # Defensive — _parse_owner_type would only return 2,
            # 4, or 5; this guards against a future addition.
            raise ValueError(
                f"Credit notes require party_type 'customer' or "
                f"'vendor', got {owner_type!r}."
            )

        # Always set the credit-note flag.
        extra_slots: dict = {self._CREDIT_NOTE_SLOT_KEY: 1}
        applies_to_dict: dict | None = None

        # Source validation is a read-only lookup — no conflict
        # with the create path's separate write session.
        if applies_to_invoice_id:
            with self.open(readonly=True) as book:
                source = self._find_invoice(
                    book, applies_to_invoice_id,
                    owner_type=int_owner_type,
                )
                if not source:
                    raise ValueError(
                        f"Source "
                        f"{self._doc_label_for(int_owner_type).lower()} "
                        f"not found: {applies_to_invoice_id}"
                    )
                # Cross-owner check — credit note for customer A
                # cannot apply to customer B's invoice.
                source_owner = self._find_invoice_owner_by_guid(
                    book, source.owner_type, source.owner_guid,
                )
                if source_owner is None:
                    raise ValueError(
                        f"Source {applies_to_invoice_id} has a "
                        f"dangling owner reference — can't verify "
                        f"it belongs to {owner_id}."
                    )
                # Compare effective type AND id — ids alone are
                # per-type sequences, so customer 000005 vs vendor
                # 000005 would false-pass an id-only check.
                if (self._effective_owner_type(book, source)
                        != int_owner_type
                        or source_owner.id != owner_id):
                    raise ValueError(
                        f"Source "
                        f"{self._doc_label_for(int_owner_type).lower()} "
                        f"{applies_to_invoice_id} belongs to "
                        f"{source_owner.id!r}, not {owner_id!r}. "
                        f"Credit notes must apply to a document "
                        f"from the same customer/vendor."
                    )
                # Chaining credit notes is semantically meaningless
                # — a credit reverses a posted document.
                if self._get_is_credit_note(source):
                    raise ValueError(
                        f"Source {applies_to_invoice_id} is "
                        f"itself a credit note. Link credit "
                        f"notes to regular invoices or bills, "
                        f"not to other credit notes."
                    )
                source_currency_mnemonic = (
                    source.currency.mnemonic
                    if source.currency else None
                )
                source_guid = source.guid

            # Explicit currency must match the source's; omitted
            # currency inherits it.
            if currency and source_currency_mnemonic and currency != source_currency_mnemonic:
                raise ValueError(
                    f"Credit note currency {currency!r} doesn't "
                    f"match source {applies_to_invoice_id}'s "
                    f"currency {source_currency_mnemonic!r}. "
                    f"Netting a credit against an invoice in a "
                    f"different currency would create an FX "
                    f"adjustment GnuCash doesn't track here."
                )
            if currency is None and source_currency_mnemonic:
                currency = source_currency_mnemonic
            # A credit note takes its source's currency, whatever the
            # party's own is: the source was already created in it.
            if currency and currency == source_currency_mnemonic:
                force = True

            extra_slots[self._APPLIES_TO_SLOT_KEY] = source_guid
            applies_to_dict = {
                "id": applies_to_invoice_id,
                "type": self._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                    int_owner_type, "invoice",
                ),
            }

        result = self._create_business_document(
            owner_type=int_owner_type,
            owner_id=owner_id,
            date_opened=date_opened,
            notes=notes,
            currency=currency,
            term=term,
            doc_id=credit_note_id,
            extra_slots=extra_slots,
            force=force,
        )

        # Augment with credit-note keys; the customer_id/vendor_id
        # key from _create_business_document is kept.
        result["is_credit_note"] = True
        if applies_to_dict:
            result["applies_to"] = applies_to_dict
        return result

    def add_credit_note_entry(
        self,
        credit_note_id: str,
        account: str,
        description: str,
        quantity: str,
        price: str,
        owner_type: str | None = None,
        taxtable: str | None = None,
        tax_included: bool = False,
        notes: str = "",
        action: str = "",
        discount: str | None = None,
        discount_type: str | None = None,
        discount_how: str = "pretax",
    ) -> dict:
        """Add a line item to a credit note.

        Validates the target IS a credit note, then delegates to
        ``_add_entry`` — the entry shape is identical to the
        corresponding regular document; only post-time direction
        differs. ``price`` stays positive; the credit-note flag
        inverts posting. Account types per side: INCOME for
        customer credit notes, EXPENSE/ASSET for vendor.

        A discount is customer-side only (vendor credit notes use
        the ``b_*`` columns, which have none), and
        ``discount_type='value'`` ENLARGES a credit note rather than
        shrinking it — GnuCash applies the raw amount to a negated
        line. The response warns when that is what was written;
        ``discount_type='percent'`` behaves as expected.

        Raises:
            ValueError: not found, not a credit note, wrong account
                type, or already posted.
        """
        with self.open(readonly=True) as book:
            inv = self._resolve_credit_note(
                book, credit_note_id, owner_type=owner_type,
            )
            # The SIDE (customer / vendor / employee), chased through
            # the Job when the credit note hangs off one: desktop
            # stores a job-attached document with owner_type 3, which
            # is not a side and raised KeyError: 3 downstream.
            resolved_owner_type = self._effective_owner_type(book, inv)

        # A vendor credit note stores its lines in the ``b_*``
        # columns, which have no discount. Say "vendor credit note"
        # rather than letting _add_entry's bill-shaped message
        # through.
        if discount is not None and resolved_owner_type != 2:
            raise ValueError(
                "A vendor credit note cannot carry a line discount "
                "— it stores its lines in GnuCash's bill columns, "
                "which have none. Lower ``price``, or add a second "
                "line for the reduction."
            )

        result = self._add_entry(
            owner_type=resolved_owner_type,
            doc_id=credit_note_id,
            account=account,
            description=description,
            quantity=quantity,
            price=price,
            taxtable=taxtable,
            tax_included=tax_included,
            notes=notes,
            action=action,
            discount=discount,
            discount_type=discount_type,
            discount_how=discount_how,
        )
        # Re-key invoice_id/bill_id → credit_note_id for clarity.
        legacy_key = (
            "invoice_id" if resolved_owner_type == 2 else "bill_id"
        )
        if legacy_key in result:
            result["credit_note_id"] = result.pop(legacy_key)
        return result

    def delete_credit_note(
        self,
        credit_note_id: str,
        owner_type: str | None = None,
    ) -> dict:
        """Delete an unposted credit note.

        Validates the target IS a credit note, then delegates to
        ``_delete_invoice_or_bill``. Posted credit notes must be
        unposted first via ``unpost_document``.

        Raises:
            ValueError: not found, not a credit note, or posted.
        """
        with self.open(readonly=True) as book:
            inv = self._resolve_credit_note(
                book, credit_note_id, owner_type=owner_type,
            )
            # The SIDE (customer / vendor / employee), chased through
            # the Job when the credit note hangs off one: desktop
            # stores a job-attached document with owner_type 3, which
            # is not a side and raised KeyError: 3 downstream.
            resolved_owner_type = self._effective_owner_type(book, inv)

        result = self._delete_invoice_or_bill(
            credit_note_id, owner_type=resolved_owner_type,
        )
        # Re-key type: the slot, not owner_type, is the truth here.
        result["type"] = "credit_note"
        return result

    # owner_type → per-document config table for ``_add_entry``.
    # Same dispatch idiom as ``_BUSINESS_DOC_CONFIG`` for create —
    # one row per document kind, the helper below stays generic.
    _ENTRY_CONFIG: dict[int, dict] = {
        2: {  # customer invoice
            "label": "Invoice",
            "id_param": "invoice_id",
            "twin_method": "add_document_entry with document_type='bill'",
            "twin_label": "vendor bill",
            "allowed_types": frozenset({"INCOME"}),
            "type_error_msg": (
                "Invoice entry account must be INCOME (got {got} on "
                "'{path}'). Customer invoices recognize revenue; "
                "non-INCOME accounts produce valid-looking "
                "transactions with broken posting math."
            ),
        },
        4: {  # vendor bill
            "label": "Bill",
            "id_param": "bill_id",
            "twin_method": "add_document_entry with document_type='invoice'",
            "twin_label": "customer invoice",
            "allowed_types": frozenset({"EXPENSE", "ASSET"}),
            "type_error_msg": (
                "Bill entry account must be EXPENSE or ASSET (got "
                "{got} on '{path}'). EXPENSE for normal line items, "
                "ASSET for inventory purchases that capitalize."
            ),
        },
        5: {  # employee expense voucher
            # Voucher entries route through the SAME ``b_*`` columns
            # and ``bill`` FK as vendor bills — GnuCash's schema
            # collapses "company owes someone" semantics into one
            # column group regardless of whether the someone is a
            # vendor or an employee. Only owner_type on the parent
            # row distinguishes them.
            "label": "Voucher",
            "id_param": "voucher_id",
            "twin_method": "add_document_entry with document_type='invoice'",
            "twin_label": "customer invoice",
            "allowed_types": frozenset({"EXPENSE", "ASSET"}),
            "type_error_msg": (
                "Voucher entry account must be EXPENSE or ASSET "
                "(got {got} on '{path}'). EXPENSE for normal "
                "reimbursable expenses (meals, supplies, travel); "
                "ASSET for employee-purchased inventory that "
                "capitalizes."
            ),
        },
    }

    def _add_entry(
        self,
        owner_type: int,
        doc_id: str,
        account: str,
        description: str,
        quantity: str,
        price: str,
        taxtable: str | None = None,
        tax_included: bool = False,
        notes: str = "",
        action: str = "",
        discount: str | None = None,
        discount_type: str | None = None,
        discount_how: str = "pretax",
    ) -> dict:
        """Write a line-item entry on an invoice, bill, voucher, or
        credit note.

        ``owner_type`` (2/4/5) selects the per-doc config in
        ``_ENTRY_CONFIG``: which entries-table column side gets the
        price/account, the allowed account types, and the response
        id key.

        ``notes`` is per-line free text (same 4096-byte cap as
        customer/vendor notes); ``action`` is GnuCash's line-type
        label (desktop suggests "Hours", "Material", "Project").

        Taxtable wire-up: ``taxtable`` marks the entry taxable and
        writes the resolved GUID to ``i_taxtable``/``b_taxtable``;
        ``tax_included`` flags whether the price is pre-tax (False)
        or gross (True) for the posting math.
        ``tax_included=True`` without ``taxtable`` raises — a
        silent no-op would drop the caller's signal that they
        thought tax was enabled.

        Discount wire-up: ``discount`` is the amount, read as a rate
        or a currency figure according to ``discount_type``
        ("percent" / "value") and applied at the point
        ``discount_how`` names ("pretax" / "sametime" / "posttax" —
        gncEntry.h's GncDiscountHow). The three land in
        ``i_discount_num``/``_denom``, ``i_disc_type`` and
        ``i_disc_how``; ``_entry_line_values`` reads them straight
        back out, so a line written here posts exactly what desktop
        posts for the same row. A discount on the bill side raises:
        GnuCash's entries table has no ``b_discount`` column, and
        desktop's bill ledger has no discount cell.

        Side effect: the taxtable's stored ``refcount`` is bumped
        for desktop interop (our checks use SQL-computed counts).
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        import uuid
        from piecash.business.invoice import Entry

        if tax_included and not taxtable:
            raise ValueError(
                "tax_included=True requires a taxtable. Specify "
                "which taxtable applies, or omit tax_included."
            )
        self._validate_business_freetext(notes=notes)

        cfg = self._ENTRY_CONFIG[owner_type]
        # Bills (4) and vouchers (5) share the ``b_*`` / ``bill``
        # column group — see the note on _ENTRY_CONFIG[5].
        is_bill_side = owner_type in (4, 5)
        qty = _to_decimal(quantity)
        unit_price = _to_decimal(price)

        # ── Line discount ────────────────────────────────────────
        # Defaults are gncEntryCreate's, as desktop stores them on a
        # line nobody discounted.
        disc: Decimal | None = None
        disc_num, disc_denom = 0, 1
        disc_type = _entry_math.DEFAULT_DISC_TYPE
        disc_how = _entry_math.DEFAULT_DISC_HOW
        if discount is None:
            # Type or how without an amount is the silent-kwarg-loss
            # class the ``tax_included`` guard above exists for: the
            # caller said something the write would drop.
            if discount_type is not None:
                raise ValueError(
                    "discount_type without discount has nothing to "
                    "apply. Pass the discount amount, or omit "
                    "discount_type."
                )
            if discount_how != "pretax":
                raise ValueError(
                    f"discount_how={discount_how!r} without discount "
                    f"has nothing to apply. Pass the discount "
                    f"amount, or omit discount_how."
                )
        else:
            if is_bill_side:
                raise ValueError(
                    f"A {cfg['label'].lower()} line cannot carry a "
                    f"discount — GnuCash keeps discount columns on "
                    f"the invoice side only, and desktop's "
                    f"{cfg['label'].lower()} ledger has no discount "
                    f"cell. Lower ``price``, or add a second line "
                    f"for the reduction."
                )
            if discount_type is None:
                raise ValueError(
                    "discount needs discount_type: 'percent' reads "
                    "it as a rate (discount='10' takes 10% off), "
                    "'value' as a currency amount (discount='10' "
                    "takes 10.00 off). They differ by orders of "
                    "magnitude, so there is no safe default."
                )
            if discount_type not in _DISC_TYPES:
                raise ValueError(
                    f"discount_type must be 'percent' or 'value', "
                    f"got {discount_type!r}."
                )
            if discount_how not in _DISC_HOWS:
                raise ValueError(
                    f"discount_how must be 'pretax', 'sametime', or "
                    f"'posttax', got {discount_how!r}."
                )
            disc = _to_decimal(discount)
            if disc < 0:
                raise ValueError(
                    f"discount cannot be negative (got {disc}). A "
                    f"negative discount is a surcharge — raise "
                    f"``price``, or add a second line."
                )
            if discount_type == "percent" and disc > 100:
                raise ValueError(
                    f"discount={disc} with discount_type='percent' "
                    f"means {disc}%, which drives the line past "
                    f"zero. Pass discount_type='value' if {disc} is "
                    f"a currency amount."
                )
            disc_num, disc_denom = self._decimal_to_num_denom(disc)
            disc_type = _DISC_TYPES[discount_type]
            disc_how = _DISC_HOWS[discount_how]

        with self.open(readonly=False) as book:
            inv = self._find_invoice(
                book, doc_id, owner_type=owner_type,
            )
            if not inv:
                raise ValueError(
                    f"{cfg['label']} not found: {doc_id}"
                )
            # _find_invoice already matches job-attached documents
            # for the requested side, so a mismatch here is a true
            # caller mistake (e.g. an invoice ID passed to
            # add_bill_entry).
            effective_owner_type = self._effective_owner_type(
                book, inv,
            )
            if effective_owner_type != owner_type:
                raise ValueError(
                    f"'{doc_id}' is a {cfg['twin_label']}, not a "
                    f"{cfg['label'].lower()}. Use "
                    f"{cfg['twin_method']} instead."
                )
            if _is_invoice_posted(inv):
                raise ValueError(
                    f"{cfg['label']} '{doc_id}' is already posted. "
                    f"Cannot add entries to posted "
                    f"{cfg['label'].lower()}s."
                )

            acct = self._resolve_account(book, account)
            if not acct:
                raise self._account_not_found_error(book, account)
            if acct.type not in cfg["allowed_types"]:
                raise ValueError(
                    cfg["type_error_msg"].format(
                        got=acct.type, path=account,
                    )
                )

            q_num, q_denom = self._decimal_to_num_denom(qty)
            p_num, p_denom = self._decimal_to_num_denom(unit_price)
            entry_guid = uuid.uuid4().hex

            # Resolve the taxtable upfront so a missing-taxtable
            # error fires before any write; kept for the refcount
            # bump below.
            tt_obj = None
            if taxtable:
                tt_obj = self._find_taxtable(book, taxtable)
                if not tt_obj:
                    raise ValueError(
                        f"Taxtable not found: {taxtable!r}"
                    )

            tt_guid = tt_obj.guid if tt_obj else None

            # Parallel ``i_*`` / ``b_*`` column groups: exactly one
            # side carries values, the other stays zeroed/NULL. Tax
            # fields land on the same side as the price/account.
            if is_bill_side:
                values = dict(
                    i_acct=None, i_price_num=0, i_price_denom=1,
                    invoice=None,
                    b_acct=acct.guid, b_price_num=p_num,
                    b_price_denom=p_denom, bill=inv.guid,
                    i_taxable=1, i_taxincluded=0, i_taxtable=None,
                    b_taxable=_gnc_bool(taxtable),
                    b_taxincluded=_gnc_bool(tax_included),
                    b_taxtable=tt_guid,
                )
            else:
                values = dict(
                    i_acct=acct.guid, i_price_num=p_num,
                    i_price_denom=p_denom, invoice=inv.guid,
                    b_acct=None, b_price_num=0, b_price_denom=1,
                    bill=None,
                    i_taxable=_gnc_bool(taxtable),
                    i_taxincluded=_gnc_bool(tax_included),
                    i_taxtable=tt_guid,
                    b_taxable=1, b_taxincluded=0, b_taxtable=None,
                )

            # Entry date follows the DOCUMENT's opened date, not the
            # wall clock — GnuCash desktop's default, and what a
            # backdated invoice's lines should carry. Anchored at
            # GnuCash's neutral time (10:59) as an explicit-UTC
            # datetime so piecash's _DateTime local→UTC conversion
            # is a no-op: a naive local timestamp here stored as
            # next-day UTC for evening-western users (battery bug 4
            # — every entry dated tomorrow) and prior-day for
            # eastern ones. date_entered stays a true "when was
            # this typed" timestamp.
            opened_dt = _safe_invoice_date(inv, "date_opened")
            # Desktop's entry ledger stores the line's date at LOCAL
            # noon (datecell-gnome.c: gnc_mktime of the cell's tm;
            # the twin specimen for a PDT desktop reads 19:00:00
            # UTC) — not the neutral time the document dates use.
            entry_date = datetime.combine(
                opened_dt.date() if opened_dt else date.today(),
                time(12, 0),
            ).astimezone(timezone.utc)
            # GnuCash stores a credit note's quantity NEGATED
            # (gncEntrySetDocQuantity: ``is_cn ? neg(quantity) :
            # quantity``) and negates it back on every read; the
            # document-facing quantity stays positive on both
            # surfaces. Stored positive, desktop showed a server
            # credit note as −1 × price — a charge (parity twin,
            # 2026-09-29).
            is_cn = self._get_is_credit_note(inv)
            book.session.execute(
                Entry.__table__.insert().values(
                    guid=entry_guid,
                    date=entry_date,
                    date_entered=datetime.now(),
                    description=description,
                    action=action,
                    notes=notes,
                    quantity_num=-q_num if is_cn else q_num,
                    quantity_denom=q_denom,
                    i_discount_num=disc_num,
                    i_discount_denom=disc_denom,
                    i_disc_type=disc_type,
                    i_disc_how=disc_how,
                    b_paytype=1,
                    billable=0,
                    billto_type=None,
                    billto_guid=None,
                    order_guid=None,
                    **values,
                )
            )
            _verify_write(
                book.session, Entry.__table__, entry_guid,
                f"{cfg['label']} entry '{description}' on "
                f"{cfg['label'].lower()} {doc_id}",
            )

            # Keep the stored refcount in sync for GnuCash desktop;
            # our own lifecycle checks use SQL-computed counts.
            if tt_obj is not None:
                tt_obj.refcount = (tt_obj.refcount or 0) + 1

            book.save()

            total = qty * unit_price
            # Entry ``guid`` omitted — no standalone tool surface.
            result = {
                cfg["id_param"]: doc_id,
                "description": description,
                "quantity": str(qty),
                "price": str(unit_price),
                "total": str(total),
                "status": "created",
            }
            # Conditional keys — plain entries keep their shape.
            # ``total`` stays the gross qty x price, as get_document
            # reports it; the discount sits beside it, and the
            # document total applies it. Reported only when it is
            # non-zero, so the write echoes what get_document will
            # read back (which gates on the same thing).
            if disc:
                result["discount"] = str(disc)
                result["discount_type"] = discount_type
                result["discount_how"] = discount_how
                # A 'value' discount on a credit note ENLARGES it:
                # gncEntryComputeValueInt subtracts the stored
                # positive discount from an already-negative pretax,
                # and the document view negates the result. Recorded
                # from the 5.12 engine, not inferred
                # (tests/fixtures/desktop_totals_5_12.json). A
                # 'percent' discount scales with the negative pretax
                # and shrinks the credit note, as one would expect.
                if is_cn and disc_type == _entry_math.AMT_VALUE:
                    result["warning"] = (
                        f"discount_type='value' on a credit note "
                        f"INCREASES it by {disc} — GnuCash applies "
                        f"the raw amount to a negated line. Use "
                        f"discount_type='percent' to shrink the "
                        f"credit note."
                    )
            if notes:
                result["notes"] = notes
            if action:
                result["action"] = action
            return result

    def add_invoice_entry(
        self,
        invoice_id: str,
        account: str,
        description: str,
        quantity: str,
        price: str,
        taxtable: str | None = None,
        tax_included: bool = False,
        notes: str = "",
        action: str = "",
        discount: str | None = None,
        discount_type: str | None = None,
        discount_how: str = "pretax",
    ) -> dict:
        """Add a line item entry to a customer invoice.

        Args:
            invoice_id: Invoice ID (e.g., '000001').
            account: Income account full path (e.g., 'Income:Sales').
            description: Line item description.
            quantity: Quantity as string (e.g., '1', '2.5').
            price: Unit price as string (e.g., '100.00').
            taxtable, tax_included, notes, action: See ``_add_entry``.
            discount, discount_type, discount_how: The line discount.
                See ``_add_entry``.

        Returns:
            Dict with guid, invoice_id, total, status.
        """
        return self._add_entry(
            owner_type=2,
            doc_id=invoice_id,
            account=account,
            description=description,
            quantity=quantity,
            price=price,
            taxtable=taxtable,
            tax_included=tax_included,
            notes=notes,
            action=action,
            discount=discount,
            discount_type=discount_type,
            discount_how=discount_how,
        )

    def add_bill_entry(
        self,
        bill_id: str,
        account: str,
        description: str,
        quantity: str,
        price: str,
        taxtable: str | None = None,
        tax_included: bool = False,
        notes: str = "",
        action: str = "",
    ) -> dict:
        """Add a line item entry to a vendor bill.

        Args:
            bill_id: Bill ID (e.g., '000001').
            account: Expense account full path (e.g., 'Expenses:Office Supplies').
            description: Line item description.
            quantity: Quantity as string (e.g., '1', '2.5').
            price: Unit price as string (e.g., '50.00').
            taxtable, tax_included, notes, action: See ``_add_entry``.

        Returns:
            Dict with bill_id, total, status.
        """
        return self._add_entry(
            owner_type=4,
            doc_id=bill_id,
            account=account,
            description=description,
            quantity=quantity,
            price=price,
            taxtable=taxtable,
            tax_included=tax_included,
            notes=notes,
            action=action,
        )

    def add_voucher_entry(
        self,
        voucher_id: str,
        account: str,
        description: str,
        quantity: str,
        price: str,
        taxtable: str | None = None,
        tax_included: bool = False,
        notes: str = "",
        action: str = "",
    ) -> dict:
        """Add a line item entry to an employee expense voucher.

        Storage uses the same ``b_*`` column group as vendor bills
        — see ``_add_entry``.

        Args:
            voucher_id: Voucher ID (e.g., '000001').
            account: EXPENSE or ASSET account path (e.g.,
                'Expenses:Meals & Entertainment').
            description: Line item description.
            quantity: Quantity as string (e.g., '1').
            price: Unit price as string (e.g., '42.50').
            taxtable, tax_included, notes, action: See ``_add_entry``.

        Returns:
            Dict with voucher_id, total, status.
        """
        return self._add_entry(
            owner_type=5,
            doc_id=voucher_id,
            account=account,
            description=description,
            quantity=quantity,
            price=price,
            taxtable=taxtable,
            tax_included=tax_included,
            notes=notes,
            action=action,
        )

    def list_invoices(
        self,
        owner_type: str | None = None,
        status: str | None = None,
        compact: bool = True,
        limit: int | None = None,
        job_id: str | None = None,
        offset: int = 0,
        doc_type: str | None = None,
    ) -> dict | str:
        """List invoices and/or bills.

        Leads with a ``Showing X-Y of Z invoices (date range)``
        indicator over the full filter set; page with ``offset``.

        Args:
            owner_type: 'customer', 'vendor', or None for all.
            status: 'posted', 'open', or None for all.
            compact: If True, one line per invoice.
            limit: Page size (default 50, max 250). 0 = count only.
            job_id: Filter to invoices grouped under a specific job.
            offset: 0-indexed first row to return.

        Returns:
            Compact string (indicator + rows) or the verbose envelope
            ``{invoices, showing, total, offset, count}``.
        """
        from piecash.business.invoice import Invoice

        ot = self._parse_owner_type(owner_type)
        with self.open() as book:
            query = book.session.query(Invoice)

            # job_id trumps owner_type in SQL: job-attached invoices
            # are owner_type=3 regardless of side, so the filter
            # becomes owner_guid == job.guid (cross-checked against
            # an explicit owner_type when both were passed).
            if job_id:
                job = self._find_job(book, job_id)
                if not job:
                    raise ValueError(f"Job not found: {job_id}")
                if ot is not None and ot != job.owner_type:
                    expected = (
                        "customer" if job.owner_type == 2 else "vendor"
                    )
                    raise ValueError(
                        f"Job {job_id!r} is a {expected} job; "
                        f"party_type={owner_type!r} doesn't match. "
                        f"Drop the party_type filter or pass a "
                        f"matching job_id."
                    )
                query = query.filter(
                    Invoice.owner_type == 3,
                    Invoice.owner_guid == job.guid,
                )
            elif ot is not None:
                # Job-aware: a customer listing must include the
                # customer's job-attached invoices (owner_type=3).
                query = query.filter(
                    self._document_owner_clause(book, owner_type=ot)
                )

            invoices = query.order_by(Invoice.date_opened.desc()).all()

            # Document-kind filter (consolidated surface): resolved
            # per row — credit notes are a slot flag, not a column,
            # and vouchers are the employee owner side.
            if doc_type is not None:
                def _kind(inv) -> str:
                    eot = self._effective_owner_type(book, inv)
                    if self._get_is_credit_note(inv):
                        return "credit_note"
                    if eot == 5:
                        return "voucher"
                    return "bill" if eot == 4 else "invoice"
                invoices = [i for i in invoices if _kind(i) == doc_type]

            if status == "posted":
                invoices = [i for i in invoices if _is_invoice_posted(i)]
            elif status == "open":
                invoices = [i for i in invoices if not _is_invoice_posted(i)]

            total = len(invoices)
            # The indicator noun follows the doc_type filter — a
            # voucher listing saying "0 of 0 invoices" reads as the
            # wrong tool answering (bookkeeper-pass finding,
            # 2026-08-30). Unfiltered listings span all four kinds,
            # so the generic noun is the honest one there.
            entity_noun = (
                f"{doc_type}s" if doc_type is not None else "documents"
            )
            page, indicator = _paginate(
                invoices,
                offset=offset,
                limit=limit,
                entity_name=entity_noun,
                date_key=lambda i: i.date_opened,
            )
            invoices = page
            # Held for the rows below: each reads its settlement.
            _held_accounts = self._preload_document_lots(book, invoices)

            if compact:
                lines = [indicator]
                lines += [self._invoice_to_compact_line(book, i) for i in invoices]
                return "\n".join(lines)
            else:
                # Verbose path resolves owner names per invoice.
                # Jobs are preloaded in one query (not N+1) and
                # looked up in memory per row.
                from piecash.business.invoice import Job
                job_attached_guids = [
                    i.owner_guid for i in invoices
                    if i.owner_type == 3 and i.owner_guid
                ]
                jobs_by_guid: dict = {}
                if job_attached_guids:
                    for j in book.session.query(Job).filter(
                        Job.guid.in_(set(job_attached_guids))
                    ).all():
                        jobs_by_guid[j.guid] = j

                results = []
                for i in invoices:
                    o = self._find_invoice_owner_by_guid(
                        book, i.owner_type, i.owner_guid,
                    )
                    j_dict = None
                    if i.owner_type == 3:
                        j_obj = jobs_by_guid.get(i.owner_guid)
                        if j_obj is not None:
                            j_dict = self._job_to_dict(j_obj)
                    row = self._invoice_to_dict(
                        i,
                        owner_name=o.name if o else None,
                        job=j_dict,
                    )
                    row["status"], _ = self._document_status(book, i)
                    results.append(row)
                # Envelope matches the other list tools: ``count`` =
                # page length, ``total`` = full filter-set size,
                # ``showing`` = the indicator compact leads with.
                return {
                    "showing": indicator,
                    "total": total,
                    "offset": offset,
                    "count": len(results),
                    "invoices": results,
                }

    def get_invoice(self, invoice_id: str, owner_type: str | None = None) -> dict:
        """Get full details for an invoice or bill, including entries.

        Args:
            invoice_id: Human-readable invoice/bill ID (e.g., '000001').
            owner_type: Filter by type: 'customer' or 'vendor'.
                        Useful when invoice and bill share the same ID.

        Returns:
            Dict with full invoice details and entry list.

        Raises:
            ValueError: If invoice not found.
        """
        from piecash.business.invoice import Invoice, Entry
        from sqlalchemy import text

        ot = self._parse_owner_type(owner_type)

        with self.open() as book:
            inv = self._find_invoice(book, invoice_id, owner_type=ot)
            if not inv:
                raise ValueError(f"Document not found: {invoice_id}")

            is_bill = self._is_bill_side(self._effective_owner_type(book, inv))

            # Get entries via raw SQL since ORM relationship doesn't
            # work for vendor bills (bill column is VARCHAR, not FK)
            if is_bill:
                rows = book.session.execute(
                    text("SELECT * FROM entries WHERE bill = :guid"),
                    {"guid": inv.guid},
                ).fetchall()
            else:
                rows = book.session.execute(
                    text("SELECT * FROM entries WHERE invoice = :guid"),
                    {"guid": inv.guid},
                ).fetchall()

            # One guid→fullname map shared across entries — readable
            # ``account`` paths instead of 32-char GUIDs.
            account_paths: dict[str, str] = {}
            for a in book.accounts:
                account_paths[a.guid] = a.fullname

            # Taxtable names: query only the GUIDs this invoice's
            # entries reference; skip entirely when none are
            # tax-bearing. Same preload pattern as list_invoices.
            if is_bill:
                needed_tt_guids = {
                    r.b_taxtable for r in rows if r.b_taxtable
                }
            else:
                needed_tt_guids = {
                    r.i_taxtable for r in rows if r.i_taxtable
                }
            taxtable_names: dict[str, str] = {}
            if needed_tt_guids:
                from piecash.business.tax import Taxtable
                for tt in book.session.query(Taxtable).filter(
                    Taxtable.guid.in_(needed_tt_guids),
                ).all():
                    taxtable_names[tt.guid] = tt.name

            entries = [
                self._entry_to_dict(
                    r,
                    is_bill=is_bill,
                    is_credit_note=self._get_is_credit_note(inv),
                    account_paths=account_paths,
                    taxtable_names=taxtable_names,
                )
                for r in rows
            ]

            # Tax summary via the posting-math seam so displayed
            # numbers match what posting produces. None when no
            # entries are tax-bearing (original response shape).
            tax_summary = None
            if rows:
                totals = self._get_invoice_entries_and_total(
                    book, inv,
                )
                if totals["tax_breakdown"]:
                    tax_summary = {
                        "subtotal": str(totals["subtotal"]),
                        "tax_total": str(
                            sum(
                                totals["tax_breakdown"].values(),
                                Decimal(0),
                            )
                        ),
                        "by_taxtable": {
                            taxtable_names.get(g, g): str(v)
                            for g, v in totals[
                                "tax_by_taxtable"
                            ].items()
                        },
                        "by_account": {
                            account_paths.get(g, g): str(v)
                            for g, v in totals[
                                "tax_breakdown"
                            ].items()
                        },
                        "total": str(totals["grand_total"]),
                    }
                # Customer-facing total is the seam's gross grand_total.
                total = totals["grand_total"]
            else:
                total = Decimal(0)

            # Three-way owner lookup — a binary is_bill check would
            # return None for vouchers.
            owner = self._find_invoice_owner_by_guid(
                book, inv.owner_type, inv.owner_guid,
            )
            owner_name = owner.name if owner else None

            # applies_to renders the GUID slot as {id, type}; only
            # emitted when the credit-note flag is set.
            applies_to = self._resolve_applies_to(book, inv)
            # The job dict feeds both the type field and the
            # surface ``job: {id, name}`` in _invoice_to_dict.
            job_dict = None
            if inv.owner_type == 3:
                job_obj = self._find_job_by_guid(
                    book, inv.owner_guid,
                )
                if job_obj is not None:
                    job_dict = self._job_to_dict(job_obj)
            result = self._invoice_to_dict(
                inv,
                entries=entries,
                owner_name=owner_name,
                applies_to=applies_to,
                job=job_dict,
                tax_summary=tax_summary,
            )
            result["total"] = str(total)

            # Payment state from the same lot arithmetic the unpaid
            # list uses, so the surfaces agree by construction.
            result["status"], settlement = self._document_status(book, inv)
            if settlement is not None:
                # A posted document's total is what it was posted at.
                # When the entries no longer sum to that (a tax table
                # edited since, or math this server did not apply at
                # posting), say so rather than show the difference as
                # a payment.
                posted_total = settlement["grand_total"]
                entries_total = total.quantize(posted_total)
                result["total"] = str(posted_total)
                # A voucher's card lines post to the card, not the
                # payable: its lot carries less than its entries by
                # exactly that, and that is not drift.
                card = self._card_charges(book, inv)
                if card["account"] is not None:
                    result["charged_to_card"] = {
                        "account": card["account"].fullname,
                        "amount": str(card["total"]),
                        "document_total": str(entries_total),
                    }
                    entries_total = (total - card["total"]).quantize(
                        posted_total
                    )
                if entries_total != posted_total:
                    result["total_note"] = (
                        f"Posted at {posted_total}; the entries now "
                        f"compute to {entries_total}. The posted "
                        f"amount is what was booked and what payments "
                        f"settle. Unpost and re-post to rebook at the "
                        f"entries' amount."
                    )
                result["amount_paid"] = str(settlement["amount_paid"])
                result["amount_due"] = str(settlement["amount_due"])
                if settlement["overpaid"]:
                    result["overpaid"] = True
                result["payments"] = self._document_payments(
                    book, inv, settlement,
                )
                if settlement["amount_due"] > 0:
                    owner_key = self._end_owner(book, inv)
                    on_account = sum(
                        (
                            u["amount"]
                            for u in self._unapplied_payments(book)
                            if u["owner"] == owner_key
                            and u["account"].guid
                            == settlement["post_account"].guid
                        ),
                        Decimal(0),
                    )
                    if on_account > 0:
                        result["unapplied_payments_available"] = str(
                            on_account
                        )

            # Forward signal: surface available (or just-expired)
            # early-payment discount so get_invoice is actionable
            # ("save $X by paying before Y") without the caller
            # reading the billterm and doing the math. Within the
            # window → ``discount_available``; past it →
            # ``discount_expired`` (same fields, for audit readers).
            disc_summary = self._compute_discount_summary(book, inv)
            if disc_summary is not None:
                today = date.today()
                block_key = (
                    "discount_available"
                    if today <= disc_summary["eligible_until"]
                    else "discount_expired"
                )
                result[block_key] = {
                    "amount": str(disc_summary["expected_discount"]),
                    "currency": disc_summary["currency"],
                    "percent": str(disc_summary["discount_percent"]),
                    "eligible_until": (
                        disc_summary["eligible_until"].isoformat()
                    ),
                }
            return result

    def _convert_invoice_amount(
        self,
        book,
        *,
        amount: Decimal,
        invoice_currency,
        target_commodity,
        as_of: date,
        context: str,
        force: bool = False,
    ) -> tuple[Decimal, Decimal | None, dict | None]:
        """Convert ``amount`` (in invoice currency) to the target
        commodity, quantized to that commodity's smallest fraction.

        Shared chokepoint for the cross-currency math behind
        ``post_invoice`` and ``pay_invoice`` — one helper, two
        callers, same error shape.

        **FX freshness guard.** GnuCash etches the exchange rate at
        post/pay time; ``create_price`` can't update an
        already-posted document. So this chokepoint refuses a rate
        more than ``GNUCASH_FX_GUARD_DAYS`` (default 7) from
        ``as_of`` unless ``force=True``. Together with the 90-day
        staleness cap in ``_find_exchange_rate`` that gives three
        bands: ≤7 proceed, 7–90 refuse-but-forceable, >90 hard
        error (no rate at all).

        Args:
            as_of: Date for the rate lookup (post or payment date).
            context: ``"posting"`` or ``"payment"`` — embedded in
                errors so the LLM sees which operation needs the
                rate.
            force: Apply a stale (7–90 day) rate anyway; its
                details come back in ``stale_meta``.

        Returns:
            ``(quantized_amount, rate, stale_meta)``. ``rate`` is
            None for same-currency (``amount`` returned untouched).
            ``stale_meta`` is None unless ``force`` overrode the
            guard — then it's the ``fx_stale`` dict.

        Raises:
            ValueError: no rate on file within the staleness cap.
            StaleFXRateError: rate in the 7–90 band and ``force``
                is False; carries structured ``fx_detail``.
        """
        if target_commodity == invoice_currency:
            return amount, None, None

        from gnucash_mcp.book._base import StaleFXRateError
        from gnucash_mcp.book._currency import (
            _fx_guard_days,
            _fx_staleness_days,
        )

        # The rate the server CHOOSES for a posting comes from quotes
        # somebody entered or fetched, never from a transaction's
        # implied rate. Valuation counts those rows, as desktop does;
        # but desktop asks a human for the rate at this point, and a
        # posting that priced itself off the last posting's echo
        # would refresh that echo forever — the guard below would
        # never see a stale rate again.
        with self._market_prices_only(book):
            aged = self._find_exchange_rate_aged(
                book,
                from_commodity=invoice_currency,
                to_commodity=target_commodity,
                as_of=as_of,
            )
        if aged is None:
            cap = _fx_staleness_days()
            staleness_note = (
                f" within ±{cap} days"
                if cap > 0 else ""
            )
            raise ValueError(
                f"Cross-currency {context} requires an exchange "
                f"rate: invoice currency "
                f"{invoice_currency.mnemonic} differs from "
                f"target commodity {target_commodity.mnemonic}, "
                f"and no matching price was found in the book "
                f"for {invoice_currency.mnemonic}/"
                f"{target_commodity.mnemonic}{staleness_note} of "
                f"{as_of}. Add a price with create_price, then "
                f"retry. (Override the staleness window via "
                f"GNUCASH_FX_STALENESS_DAYS env var; 0 disables.)"
            )

        rate, age_days, price_date = aged

        # FX freshness guard. The 90-day cap already excluded
        # anything further out, so age_days here is <= cap; this
        # catches the 7..90 day "stale but usable" band.
        guard = _fx_guard_days()
        stale_meta = None
        if guard > 0 and age_days > guard:
            if not force:
                raise StaleFXRateError(
                    f"{invoice_currency.mnemonic}/"
                    f"{target_commodity.mnemonic} rate is {age_days} "
                    f"days from the {context} date ({as_of}); last "
                    f"quoted {price_date.isoformat()} at "
                    f"{_format_number(rate, decimals=6, strip_trailing=True)}. "
                    f"This rate is locked at {context} time and cannot "
                    f"be updated retroactively. Either run create_price("
                    f"commodity='{invoice_currency.mnemonic}', "
                    f"namespace='CURRENCY', "
                    # Both sides named: left to its default, the
                    # price lands against the BOOK's currency, which
                    # is the wrong pair whenever that isn't the
                    # target (and a self-price when it is the
                    # invoice's own).
                    f"currency='{target_commodity.mnemonic}', "
                    f"value='...', "
                    f"date='{as_of}') to add a rate near {as_of}, or "
                    f"pass force=true to proceed with the stale rate.",
                    {
                        "currency": invoice_currency.mnemonic,
                        "rate": str(rate),
                        "rate_date": price_date.isoformat(),
                        "age_days": age_days,
                    },
                )
            stale_meta = {
                "currency": invoice_currency.mnemonic,
                "rate_used": str(rate),
                "rate_date": price_date.isoformat(),
                "age_days": age_days,
                "forced": True,
            }

        return (
            (amount * rate).quantize(
                _commodity_quantum(target_commodity)
            ),
            rate,
            stale_meta,
        )

    def post_invoice(
        self,
        invoice_id: str,
        post_account: str,
        post_date: str | None = None,
        due_date: str | None = None,
        description: str | None = None,
        owner_type: str | None = None,
        force: bool = False,
    ) -> dict:
        """Post a customer invoice or vendor bill.

        Posting creates a transaction in the A/R or A/P account, creates
        a lot for payment tracking, and marks the invoice as posted.

        Args:
            invoice_id: Human-readable ID (e.g., '000001').
            post_account: A/R or A/P account path.
            post_date: ISO date (YYYY-MM-DD). Defaults to today.
            due_date: Payment due date (YYYY-MM-DD). Optional.
            description: Description for the posting transaction.
            owner_type: 'customer', 'vendor', or 'employee' (vouchers)
                for disambiguation.

        Returns:
            Dict with invoice details, total, transaction_guid, lot_guid.

        Raises:
            ValueError: If invoice not found, already posted, no entries,
                        or invalid account type.
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-06, IN-3).
        for _field in ("description", "memo"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
        from piecash.business.invoice import Invoice
        from piecash.core.transaction import Lot

        ot = self._parse_owner_type(owner_type)

        parsed_date = (
            date.fromisoformat(post_date) if post_date
            else date.today()
        )
        _check_ledger_date(parsed_date, "post_date")

        with self.open(readonly=False) as book:
            # Every pre-1.5 shape in the book converts on this write
            # (nothing posted) — see _upgrade_book_shapes.
            shapes = self._upgrade_book_shapes(book)
            # Customer-invoice and vendor-bill ID sequences collide
            # in the shared ``invoices`` table — without an
            # owner_type filter, posting bill 000010 can fetch an
            # already-posted invoice 000010 and raise a spurious
            # "already posted". When the caller didn't pass
            # owner_type, infer it from the post account's type:
            # RECEIVABLE → customer invoice, PAYABLE → vendor bill
            # (the same predicate the later validation uses).
            inferred = False
            if ot is None:
                pa = self._resolve_account(book, post_account)
                if pa is not None:
                    if pa.type == "RECEIVABLE":
                        ot = 2
                    elif pa.type == "PAYABLE":
                        ot = 4
                        inferred = True

            inv = self._find_invoice(book, invoice_id, owner_type=ot)
            if not inv and inferred:
                # PAYABLE inference can't distinguish vendor bills
                # from employee vouchers — both post to A/P. Retry
                # the voucher side before declaring not-found (an
                # EXPLICIT owner_type never falls through here).
                inv = self._find_invoice(book, invoice_id, owner_type=5)
            if not inv:
                raise ValueError(
                    f"Document not found: {invoice_id}. If the ID "
                    f"is shared across document types, pass "
                    f"party_type ('customer', 'vendor', or "
                    f"'employee' for vouchers) explicitly."
                )

            # ``_is_invoice_posted`` treats None/"" as not-posted —
            # see _safe_invoice_date for the piecash hazard.
            if _is_invoice_posted(inv):
                raise ValueError(
                    f"{self._doc_label_for(inv.owner_type)} "
                    f"{invoice_id} is already posted"
                )

            is_bill = self._is_bill_side(self._effective_owner_type(book, inv))

            post_acct = self._resolve_account(book, post_account)
            if not post_acct:
                raise self._account_not_found_error(book, post_account)
            expected_type = "PAYABLE" if is_bill else "RECEIVABLE"
            if post_acct.type != expected_type:
                raise ValueError(
                    f"Post account must be {expected_type}, "
                    f"got {post_acct.type}"
                )

            # Battery ruling 1 (sunset shipped v1.5.0): a receivable
            # held in a different commodity than its document freezes
            # the balance at post-date FX and drifts from the
            # document's true value every day after. This was a
            # warning through v1.4.4; desktop GnuCash refuses the
            # pairing outright, and so do we now. Historical
            # mismatched postings from the warning era still exist in
            # real books — downstream guards (apply_credit_note,
            # pay_invoice FX settlement) keep handling those.
            if inv.currency_guid != post_acct.commodity.guid:
                side = "A/P" if is_bill else "A/R"
                raise ValueError(
                    f"Cannot post a {inv.currency.mnemonic} document "
                    f"to {post_acct.commodity.mnemonic}-denominated "
                    f"{post_acct.fullname!r}: the "
                    f"{side} balance would freeze at post-date FX "
                    f"and drift from the document's true value. "
                    f"Correct practice is one {side} account per "
                    f"document currency — post to (or create) a "
                    f"{inv.currency.mnemonic}-denominated "
                    f"{side} account instead."
                )

            totals = self._get_invoice_entries_and_total(book, inv)
            acct_totals = totals["acct_totals"]
            grand_total = totals["grand_total"]

            type_string = self._doc_type_string(book, inv)
            # Desktop leaves a lot's closed flag at -1 (recompute) and
            # resets it to -1 on every split change; a stored 0 or 1 is
            # a shape desktop never writes here (parity twin).
            lot = Lot(
                title=f"{type_string} {inv.id}",
                account=post_acct,
                is_closed=_LOT_CLOSED_UNKNOWN,
            )
            # Lot auto-registers via the account back-pop —
            # an explicit session.add would be redundant (see
            # the matching note in investments.py).

            # GnuCash UI uses the counterparty's name, not "Invoice
            # NNNNNN". Resolved through the polymorphic finder: a
            # side-keyed customer/vendor lookup returns None for
            # vouchers (employee owner) and job-attached documents
            # (owner_guid names the Job), which posted every such
            # document as "Invoice NNN" (whole-tree review, 1a).
            owner = self._find_invoice_owner_by_guid(
                book, inv.owner_type, inv.owner_guid,
            )
            owner_name = (
                owner.name if owner else f"{self._doc_noun(inv)} {inv.id}"
            )
            # description=None falls back to the owner name (GnuCash
            # UI convention); an explicit "" deliberately blanks the
            # field — ``or owner_name`` would collapse "" into the
            # fallback. Same pattern as pay_invoice.
            txn_desc = description if description is not None else owner_name

            # Desktop always writes trans-date-due on post, and
            # terms win: gncBillTermComputeDueDate overrides the
            # dialog's date. A tool response has no field for the
            # user to watch change, so a caller's due_date that
            # disagrees with the terms is refused instead of
            # overridden (spec A2). Without terms the caller's date
            # stands, defaulting to the posting date as in desktop.
            requested_due = (
                date.fromisoformat(due_date) if due_date else None
            )
            term = self._invoice_billterm(book, inv)
            if term is not None:
                parsed_due = self._billterm_due_date(term, parsed_date)
                if requested_due is not None and requested_due != parsed_due:
                    raise ValueError(
                        f"due_date {requested_due.isoformat()} disagrees "
                        f"with the document's terms '{term.name}', "
                        f"which put it due {parsed_due.isoformat()} "
                        f"for a {parsed_date.isoformat()} posting. Omit "
                        f"due_date to use the terms (as GnuCash does), "
                        f"or change the document's terms first."
                    )
            else:
                parsed_due = requested_due or parsed_date

            # Converts invoice-currency values to each account's
            # commodity via the shared ``_convert_invoice_amount``
            # chokepoint; collects stale_meta so the response can
            # surface ``fx_stale`` on forced overrides.
            fx_stale_overrides: list[dict] = []

            def _qty_for_split(acct, value_in_invoice_ccy):
                qty, _rate, stale_meta = self._convert_invoice_amount(
                    book,
                    amount=value_in_invoice_ccy,
                    invoice_currency=inv.currency,
                    target_commodity=acct.commodity,
                    as_of=parsed_date,
                    context="posting",
                    force=force,
                )
                if stale_meta is not None:
                    fx_stale_overrides.append(stale_meta)
                return qty

            # Build transaction splits
            # For customer invoice: A/R debit (positive), income credit (negative)
            # For vendor bill: A/P credit (negative), expense debit (positive)
            # For credit notes: posting direction reverses — customer
            # credit note credits A/R (reduces receivable) and debits
            # Income (reverses recognized revenue); vendor credit note
            # debits A/P (reduces payable) and credits Expense (reverses
            # recognized expense). Expressed as XOR: a credit note flips
            # whichever side it was on, so customer-credit-note behaves
            # like vendor-bill posting and vice-versa. ``effective_is_bill``
            # captures this — the rest of the math is unchanged.
            is_credit_note = self._get_is_credit_note(inv)
            effective_is_bill = is_bill ^ is_credit_note
            piecash_splits = []

            # An employee's voucher: lines paid with the company card,
            # and any "extra to charge card", go to the card account
            # and come off what is owed to the employee
            # (gncInvoicePostToAccount, GNC_PAYMENT_CARD). They used
            # to post to the payable with everything else — the
            # employee was owed, and later reimbursed, for what the
            # card had paid (adversarial review 2026-09-30, C3).
            card = self._card_charges(book, inv, totals)
            owed_total = grand_total - card["total"]

            if effective_is_bill:
                ar_ap_value = -owed_total
            else:
                ar_ap_value = owed_total
            # Desktop vocabulary on EVERY leg ("Invoice" / "Credit
            # Note"), not just A/R: a leg left with action="" gets
            # auto-stamped "Buy"/"Sell" by piecash when its account
            # commodity differs from the transaction currency —
            # brokerage vocabulary on a client bill. Forward-only:
            # existing transactions are never rewritten to conform.
            #
            # gnc_set_num_action (engine-helpers.c), which every one
            # of these legs and the transaction's number go through
            # in gncInvoicePostToAccount: with the book option "Use
            # Split Action Field for Number" on, the document's ID is
            # each split's action and the type is the transaction's
            # number; off, the other way round (review C67).
            num_on_split = self._num_is_split_action(book)
            doc_action = inv.id if num_on_split else type_string
            ar_ap_split = _new_split(
                post_acct, ar_ap_value,
                _qty_for_split(post_acct, ar_ap_value), inv.currency,
                memo="",
                action=doc_action,
            )
            piecash_splits.append(ar_ap_split)

            for acct_guid, acct_total in acct_totals.items():
                entry_acct = book.session.query(
                    piecash.Account
                ).filter_by(guid=acct_guid).first()
                if not entry_acct:
                    raise ValueError(
                        f"Entry account not found: {acct_guid}"
                    )

                if effective_is_bill:
                    split_value = acct_total
                else:
                    split_value = -acct_total

                piecash_splits.append(
                    _new_split(
                        entry_acct, split_value,
                        _qty_for_split(entry_acct, split_value),
                        inv.currency,
                        memo="",
                        action=doc_action,
                    )
                )

            # One split per card line, its memo the line's
            # description, on the same side as the payable; then the
            # extra, under desktop's memo.
            card_side = -1 if effective_is_bill else 1
            for memo_text, value in card["lines"] + (
                [("Extra to Charge Card", card["extra"])]
                if card["extra"] else []
            ):
                card_value = card_side * value
                piecash_splits.append(
                    _new_split(
                        card["account"], card_value,
                        _qty_for_split(card["account"], card_value),
                        inv.currency,
                        memo=memo_text,
                        action=doc_action,
                    )
                )

            # Stabilize the billing terms: the posted document points
            # at a frozen copy (gncBillTermReturnChild). Posting used
            # to leave it on the live term, so editing the term
            # changed the terms of documents already posted under it
            # (adversarial review 2026-09-30, C10). The tax table on
            # each line is NOT repointed here, and that is OPEN: the
            # source repoints it (gncTaxTableReturnChild), but in the
            # headless engine run the line was never re-saved and the
            # entries still named the parent table. Two oracles
            # disagree, so the GUI gate decides (bookkeeper ruling,
            # 2026-09-30 round 2, item 4). What a posted document
            # totals does not depend on the answer: it is read from
            # the posting (``_posted_total``).
            if term is not None:
                child_term = self._billterm_return_child(book, term)
                if child_term.guid != term.guid:
                    inv.term_guid = child_term.guid
                    if (term.refcount or 0) > 0:
                        term.refcount = term.refcount - 1

            # num = invoice ID (the type, with Num on split actions).
            txn = piecash.Transaction(
                currency=inv.currency,
                description=txn_desc,
                post_date=parsed_date,
                num=type_string if num_on_split else inv.id,
                splits=piecash_splits,
            )

            _lot_cache_flag(lot)
            ar_ap_split.lot = lot

            # Desktop: date_posted at the neutral time (10:59:00 UTC,
            # gnc_time64_get_day_neutral), the lot flag at -1, and no
            # notes slot on a lot nobody annotated (piecash writes an
            # empty one on construction).
            inv.date_posted = _neutral_time(parsed_date)
            lot.is_closed = _LOT_CLOSED_UNKNOWN
            inv.post_txn = txn
            inv.post_lot = lot
            inv.post_account = post_acct

            book.flush()

            # Metadata slots matching GnuCash UI behavior
            txn["trans-txn-type"] = "I"
            txn["trans-read-only"] = self._POSTING_READ_ONLY_REASON
            self._write_gncinvoice_slot(
                book, txn.guid, inv.guid
            )
            self._write_gncinvoice_slot(
                book, lot.guid, inv.guid
            )
            self._drop_empty_lot_notes(book, lot)
            # Every post carries trans-date-due, as desktop's does
            # (gncInvoicePostToAccount → xaccTransSetDateDue).
            self._write_due_date_slot(book, txn.guid, parsed_due)

            book.save()

            result = {
                "id": inv.id,
                # Credit notes surface type='credit_note' so the
                # audit decorator swaps entity_type; the owner-type
                # label wins otherwise.
                "type": (
                    "credit_note"
                    if is_credit_note
                    else self._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                        self._effective_owner_type(book, inv), "invoice"
                    )
                ),
                "status": "posted",
                # What the lot carries: all of it, or — a voucher with
                # card lines — what is owed to the employee.
                "total": str(owed_total),
                "post_date": str(parsed_date),
                # GUIDs emitted as short prefixes — consumers pass
                # them back through _resolve_guid (8+ chars accepted).
                "transaction_guid": _unique_prefix(
                    txn.guid,
                    self._transaction_prefix_map(book).keys(),
                ),
                "lot_guid": _unique_prefix(
                    lot.guid,
                    self._lot_prefix_map(book).keys(),
                ),
                "post_account": post_acct.fullname,
            }
            if card["account"] is not None:
                result["charged_to_card"] = {
                    "account": card["account"].fullname,
                    "amount": str(card["total"]),
                    "document_total": str(grand_total),
                }
            # Surface the worst-aged forced override (if any) as a
            # single fx_stale block — the common case is one foreign
            # currency, so there is usually exactly one.
            if fx_stale_overrides:
                result["fx_stale"] = max(
                    fx_stale_overrides, key=lambda m: m["age_days"]
                )
            closed = self._read_only_period_note(
                book, [parsed_date], "", dialog="Post Invoice dialog",
            )
            if closed:
                result["read_only_period"] = closed
            far = _far_date_warning(parsed_date)
            if far:
                result["date_warning"] = far
        result.update(shapes)
        return result

    def unpost_invoice(
        self,
        invoice_id: str,
        owner_type: str | None = None,
    ) -> dict:
        """Unpost a previously-posted document (invoice, bill,
        voucher, or credit note).

        Reverses ``post_invoice`` the way ``gncInvoiceUnpost`` does:
        deletes the posting transaction, clears the posted-state
        metadata, and returns the document to "open" — editable and
        re-postable.

        Payments are KEPT. A lot with payments in it loses its link
        to the document and is attached to the document's owner
        instead (``gncOwnerAttachToLot``): the money stays on the
        books as the party's unapplied payment, and after re-posting
        ``pay_invoice(from_prepayment=True)`` settles the document
        from it. A lot-link transaction (a credit note applied, or
        the document this one was applied to) is removed, and the
        lots it joined are balanced against each other again. An
        empty lot is destroyed. The old refusal ("void payments
        first") sent callers to void a bank line that may already be
        reconciled (adversarial review 2026-09-30, C49).

        Args:
            invoice_id: Human-readable ID (e.g., '000001').
            owner_type: 'customer' or 'vendor' for cross-sequence
                ID disambiguation.

        Returns:
            ``{"id": "000015", "type": "invoice", "status": "unposted"}``.

        Raises:
            ValueError: not found or not posted.
        """
        ot = self._parse_owner_type(owner_type)

        with self.open(readonly=False) as book:
            # Every pre-1.5 shape in the book converts on this write
            # (nothing posted) — see _upgrade_book_shapes.
            shapes = self._upgrade_book_shapes(book)
            inv = self._find_invoice(book, invoice_id, owner_type=ot)
            if not inv:
                raise ValueError(
                    f"Document not found: {invoice_id}"
                )

            if not _is_invoice_posted(inv):
                raise ValueError(
                    f"{self._doc_label_for(inv.owner_type)} "
                    f"{invoice_id} is not posted"
                )

            is_bill = self._is_bill_side(self._effective_owner_type(book, inv))
            # Three-way label dispatch — a binary "Bill if
            # is_bill else Invoice" mislabels vouchers as
            # bills.
            doc_label = self._doc_label_for(inv.owner_type)

            # Audit before-state, read pre-clear while the values
            # are still set ("was posted 2026-04-01 to Assets:...").
            prev_post_date = _safe_invoice_date(inv, "date_posted")
            prev_post_account = (
                inv.post_account.fullname if inv.post_account else None
            )
            self._stage_audit_before({
                "id": inv.id,
                "type": (
                    "credit_note"
                    if self._get_is_credit_note(inv)
                    else self._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                        self._effective_owner_type(book, inv), "invoice"
                    )
                ),
                "date_posted": (
                    str(prev_post_date.date()) if prev_post_date else None
                ),
                "post_account": prev_post_account,
            })

            txn = inv.post_txn
            lot = inv.post_lot

            # What else is in the lot besides the posting: payments
            # (kept, with the lot, as the owner's) and lot-link
            # transactions (removed; the lots they joined re-balanced)
            # — gncInvoiceUnpost. Captured before anything is deleted.
            posting_txn_guid = txn.guid if txn else None
            others = [
                s for s in (lot.splits if lot is not None else [])
                if s.transaction_guid != posting_txn_guid
            ]
            link_txns: list = []
            for s in others:
                if (
                    self._txn_type(s.transaction) == "L"
                    and s.transaction not in link_txns
                ):
                    link_txns.append(s.transaction)
            kept_splits = [
                s for s in others if s.transaction not in link_txns
            ]
            quantum = (
                _commodity_quantum(lot.account.commodity)
                if lot is not None else Decimal("0.01")
            )
            prefixes = self._transaction_prefix_map(book)
            payments_kept = [
                {
                    "guid": prefixes.get(
                        s.transaction_guid, s.transaction_guid[:8],
                    ),
                    "date": (
                        s.transaction.post_date.isoformat()
                        if s.transaction.post_date else None
                    ),
                    "amount": str(
                        abs(Decimal(str(s.quantity))).quantize(quantum)
                    ),
                }
                for s in kept_splits if s.reconcile_state != "v"
            ]
            kept_total = sum(
                (Decimal(p["amount"]) for p in payments_kept), Decimal(0),
            )
            kept_currency = (
                lot.account.commodity.mnemonic if lot is not None else ""
            )
            owner_name = self._end_owner_name(book, inv)
            lot_owner = (inv.owner_type, inv.owner_guid)

            # Clear posted-state pointers BEFORE deleting the
            # transaction/lot — the ORM cascade can otherwise
            # resurrect references and trip dangling FKs at flush.
            inv.date_posted = None
            inv.post_txn = None
            inv.post_lot = None
            inv.post_account = None
            book.flush()

            # Read what the response needs BEFORE deleting: slot reads
            # can flake ("Multiple rows returned with uselist=False")
            # while lots/transactions are being deleted in the same
            # session.
            is_credit_note = self._get_is_credit_note(inv)
            inv_id_snapshot = inv.id
            # The side the response names: a job-attached bill is a
            # bill, not the "invoice" its owner_type of 3 fell back to.
            owner_type_snapshot = self._effective_owner_type(book, inv)

            # Strip GUID-valued slots and frames off the posting
            # transaction, its splits, and the lot by raw SQL FIRST.
            # Each carries a ``gncInvoice/invoice-guid`` GUID slot
            # pointing at the invoice, and piecash's SlotGUID cascade
            # treats every slot on the referenced invoice as that
            # slot's children: an unstripped delete swept the
            # invoice's OWN slots — desktop's document link
            # (``assoc_uri``), the ``credit-note`` flag, the
            # applies-to link. gncInvoiceUnpost never touches them.
            # This site used to let the sweep happen and re-insert
            # two of the slots by hand, for credit notes only
            # (adversarial review 2026-09-30, C5).
            label = f"unpost of {doc_label} {inv_id_snapshot}"
            owners = []
            objects = []
            if txn is not None:
                txn_splits = list(txn.splits)
                owners += [txn.guid] + [s.guid for s in txn_splits]
                objects += [txn, *txn_splits]
            if owners:
                self._strip_guid_slots(book, owners, label, objects=objects)
            # The transaction delete cascades its splits.
            if txn is not None:
                book.session.delete(txn)
            book.flush()

            # Lot links: remember the lots each one joined, remove it,
            # and balance those lots against each other again.
            for link in link_txns:
                link_splits = list(link.splits)
                other_lots: list = []
                for s in link_splits:
                    if (
                        s.lot is not None and s.lot is not lot
                        and s.lot not in other_lots
                    ):
                        other_lots.append(s.lot)
                self._strip_guid_slots(
                    book, [link.guid] + [s.guid for s in link_splits],
                    label, objects=[link, *link_splits],
                )
                book.session.delete(link)
                book.flush()
                for other in other_lots:
                    book.session.expire(other, ["splits"])
                self._auto_apply_lots(book, other_lots, owner_name)
                book.flush()
                for other in other_lots:
                    if other in book.session.deleted:
                        continue
                    if not list(other.splits):
                        self._destroy_lot(book, other, label)
                    else:
                        other.is_closed = _LOT_CLOSED_UNKNOWN

            if lot is not None:
                book.session.expire(lot, ["splits"])
                if list(lot.splits):
                    # Payments remain: the lot stops being the
                    # document's and becomes its owner's.
                    self._detach_invoice_from_lot(book, lot)
                    self._attach_owner_to_lot(
                        book, lot.guid, lot_owner[0], lot_owner[1],
                    )
                    lot.is_closed = _LOT_CLOSED_UNKNOWN
                else:
                    self._destroy_lot(book, lot, label)

            book.save()

            result = {
                **shapes,
                "id": inv_id_snapshot,
                "type": (
                    "credit_note"
                    if is_credit_note
                    else self._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                        owner_type_snapshot, "invoice"
                    )
                ),
                "status": "unposted",
            }
            if payments_kept:
                n = len(payments_kept)
                result["payments_kept"] = payments_kept
                result["note"] = (
                    f"{n} payment{'' if n == 1 else 's'} totalling "
                    f"{kept_currency} {kept_total.quantize(quantum)} "
                    f"stay{'s' if n == 1 else ''} on the books as "
                    f"{owner_name}'s unapplied payment. After "
                    f"re-posting, settle the document from "
                    f"{'it' if n == 1 else 'them'} with pay_document "
                    f"(from_prepayment=true)."
                )
            if link_txns:
                result["links_removed"] = len(link_txns)
            closed = self._read_only_period_note(
                book,
                [prev_post_date.date() if prev_post_date else None],
                "", dialog="Unpost command",
                outcome="the posting it removed was dated inside the closed period",
            )
            if closed:
                result["read_only_period"] = closed
            return result

    def pay_invoice(
        self,
        invoice_id: str,
        payment_account: str | None = None,
        amount: str | None = None,
        payment_date: str | None = None,
        description: str | None = None,
        owner_type: str | None = None,
        fx_account: str | None = None,
        apply_discount: bool = False,
        discount_account: str | None = None,
        force: bool = False,
        memo: str = "",
        dry_run: bool = False,
        allow_prepayment: bool = False,
        from_prepayment: bool = False,
        payment_account_amount: str | None = None,
    ) -> dict:
        """Record a payment against a posted invoice or bill.

        Creates a payment transaction and assigns the A/R or A/P
        split to the invoice's lot. Partial payments are supported.

        ``dry_run=True`` is a full rehearsal: every validation,
        conversion, discount precondition, and FX computation runs
        identically (readonly session, nothing persists, no piecash
        objects constructed), returning the proposed splits,
        remaining balance after, and any FX/discount treatment. An
        account the real run would auto-create (FX gain/loss,
        discounts) is reported under ``would_create_accounts``
        rather than created. A dry run that succeeds is a payment
        that will book — same inputs, same code path.

        ``memo`` lands on the bank-account split (check number, wire
        reference). The A/R//A/P split keeps its ``action="Payment"``
        convention, and server-authored memos (FX drift, discount)
        are untouched.

        ``amount`` is always in the **invoice's currency**. For
        cross-currency payments the pay account's quantity comes
        from the book's price table at ``payment_date`` (via
        ``_convert_invoice_amount``, which also enforces the FX
        freshness guard), and any post→pay rate drift books a
        realized FX gain/loss split — account routing per
        ``_get_or_create_fx_account``, override via ``fx_account``.

        ``apply_discount=True`` settles using the billterm's
        early-payment discount: the shortfall (remaining balance −
        amount) must match the expected discount on pre-tax
        principal (``_compute_discount_summary``), within the
        window. Explicit opt-in; each failed precondition rejects
        with a specific error rather than downgrading to a partial
        payment. ``discount_account`` overrides the routed account
        (resolution mirrors ``fx_account``).

        ``payment_account_amount`` is what the payment account
        actually moved, for a cross-currency payment — the figure on
        the bank line, as desktop's payment dialog lets the user set
        it. The rate paid is then that amount over ``amount``; no
        quote is consulted (or needed), and it is the rate recorded
        as the day's price.

        ``allow_prepayment=True`` accepts an ``amount`` above what the
        document still owes: the balance settles the document and the
        excess stays in the receivable or payable account in a lot of
        its own, attached to the party — GnuCash's pre-payment lot
        (``gncOwnerApplyPaymentSecs``; the receivable/payable leg is
        split in two inside the one payment transaction, as
        ``gncOwnerReduceSplitTo`` splits it).

        ``from_prepayment=True`` settles the document from the party's
        unapplied payments instead of new money: no transaction is
        created — the earlier payment's own split moves into the
        document's lot, cut down first when it is more than is owed
        (``gncOwnerAutoApplyPaymentsWithLots``). ``payment_account``
        does not apply; ``amount`` is optional and defaults to all
        that can be applied.

        Returns:
            Payment details and remaining balance. ``status`` is
            ``"paid"`` when the lot settles to zero, ``"partial"``
            when a balance remains (``"would_pay"`` on dry runs).
            Plus ``exchange_rate`` / ``payment_account_amount`` /
            ``fx_realized`` on cross-currency, and a ``discount``
            block when a discount was booked.

        Raises:
            ValueError: not found, not posted, invalid account, no
                exchange rate, invalid ``fx_account``, or any
                ``apply_discount`` precondition failure (no terms,
                no discount, outside window, amount mismatch,
                overpayment, credit-note target).
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-06, IN-3).
        for _field in ("description", "memo"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
        ot = self._parse_owner_type(owner_type)

        if from_prepayment:
            # No money moves and no transaction is written, so every
            # argument that describes one is refused rather than
            # ignored.
            described = {
                "payment_account": payment_account,
                "payment_account_amount": payment_account_amount,
                "payment_date": payment_date,
                "description": description,
                "memo": memo,
                "fx_account": fx_account,
                "discount_account": discount_account,
                "apply_discount": apply_discount,
                "allow_prepayment": allow_prepayment,
            }
            given = [name for name, value in described.items() if value]
            if given:
                raise ValueError(
                    f"{', '.join(given)} "
                    f"{'does' if len(given) == 1 else 'do'} not apply "
                    f"with from_prepayment=True: no money moves and no "
                    f"transaction is created — the party's earlier "
                    f"payment is applied as it stands. Pass only the "
                    f"document and, optionally, amount."
                )
            return self._settle_from_prepayment(
                invoice_id, amount, ot, dry_run,
            )
        if payment_account is None or amount is None:
            raise ValueError(
                "payment_account and amount are required. (Only "
                "from_prepayment=True, which settles a document from "
                "the party's unapplied payments, goes without them.)"
            )

        payment_amount = _to_decimal(amount)
        if payment_amount <= 0:
            raise ValueError("Payment amount must be positive")
        received = None
        if payment_account_amount is not None:
            received = _to_decimal(payment_account_amount)
            if received <= 0:
                raise ValueError("payment_account_amount must be positive")

        parsed_date = (
            date.fromisoformat(payment_date) if payment_date
            else date.today()
        )
        _check_ledger_date(parsed_date, "payment_date")

        with self.open(readonly=dry_run) as book:
            # Every pre-1.5 shape in the book converts on a real
            # payment (nothing posted) — see _upgrade_book_shapes.
            shapes = {} if dry_run else self._upgrade_book_shapes(book)
            inv = self._find_invoice(book, invoice_id, owner_type=ot)
            if not inv:
                raise ValueError(
                    f"Document not found: {invoice_id}"
                )

            if not _is_invoice_posted(inv):
                raise ValueError(
                    f"{self._doc_label_for(inv.owner_type)} "
                    f"{invoice_id} is not posted — "
                    f"post it before recording payment"
                )

            # In the invoice's currency; a sub-unit amount is a typo,
            # and rounding it at storage would pay what the reply
            # didn't say.
            error = _money_precision_error(
                payment_amount, inv.currency, "Payment amount",
            )
            if error:
                raise error

            is_bill = self._is_bill_side(self._effective_owner_type(book, inv))

            pay_acct = self._resolve_account(book, payment_account)
            if pay_acct is not None and pay_acct.placeholder:
                raise self._placeholder_error(pay_acct)
            if not pay_acct:
                raise self._account_not_found_error(book, payment_account)
            # The payment account is where the money moved. A
            # receivable or payable there (the document's own A/R
            # included) moved nothing: the invoice read "paid", left
            # the outstanding list, and A/R still held the balance.
            # Desktop's payment dialog leaves these accounts out of
            # the transfer list (gnc_payment_set_account_types:
            # ``!xaccAccountIsAPARType``).
            if pay_acct.type in ("RECEIVABLE", "PAYABLE"):
                raise ValueError(
                    f"Payment account {pay_acct.fullname!r} is a "
                    f"{pay_acct.type.lower()} account. Name the "
                    f"account the money moved through (bank, cash, "
                    f"or card). To settle one document against "
                    f"another, use apply_credit_note."
                )

            post_acc_guid = inv.post_acc_guid
            post_acct = book.session.query(
                piecash.Account
            ).filter_by(guid=post_acc_guid).first()
            if not post_acct:
                raise ValueError(
                    f"Post account not found for invoice {invoice_id}"
                )

            lot_guid = inv.post_lot_guid
            lot_obj = None
            for lot in post_acct.lots:
                if lot.guid == lot_guid:
                    lot_obj = lot
                    break
            if not lot_obj:
                raise ValueError(
                    f"Lot not found for invoice {invoice_id}"
                )

            # Refuse to pay against a voided posting transaction:
            # voided splits read as zero, so the lot balance is 0
            # and the lot would auto-close on save with the new
            # payment split attached to it. Require unvoid (or
            # unpost + re-post) first.
            if inv.post_txn is not None:
                voided_post = all(
                    s.reconcile_state == "v"
                    for s in inv.post_txn.splits
                )
                if voided_post:
                    raise ValueError(
                        f"Cannot pay invoice {invoice_id}: its "
                        f"posting transaction has been voided. "
                        f"Unvoid the posting transaction first "
                        f"(or unpost the invoice and re-post), "
                        f"then retry payment."
                    )

            # Polymorphic owner lookup — the side-keyed finder
            # returned None for vouchers and job-attached documents,
            # and every such payment landed with an EMPTY description
            # (whole-tree review, 1b). Same fallback as post_invoice
            # so a dangling owner still yields a readable line.
            owner = self._find_invoice_owner_by_guid(
                book, inv.owner_type, inv.owner_guid,
            )
            owner_name = (
                owner.name if owner else f"{self._doc_noun(inv)} {inv.id}"
            )
            # description: None → owner name; explicit "" blanks the
            # field deliberately. Same pattern as post_invoice.
            txn_desc = description if description is not None else owner_name

            # Cross-currency: each account's quantity reflects its
            # own commodity, and BOTH legs convert — converting only
            # the bank side would liquidate a USD A/R holding a EUR
            # invoice in EUR-as-USD on payment. Rate lookup +
            # quantization route through _convert_invoice_amount;
            # pay also consumes the rate (it feeds
            # _compute_fx_gain_loss below) and collects stale_meta
            # for the fx_stale response block. The transaction's
            # currency is settled just below (``txn_currency``).
            fx_stale_overrides: list[dict] = []

            def _convert(amount, target_commodity):
                qty, rate, stale_meta = self._convert_invoice_amount(
                    book,
                    amount=amount,
                    invoice_currency=inv.currency,
                    target_commodity=target_commodity,
                    as_of=parsed_date,
                    context="payment",
                    force=force,
                )
                if stale_meta is not None:
                    fx_stale_overrides.append(stale_meta)
                return qty, rate

            if received is not None:
                # What the bank moved is a fact; the quote is a guess
                # at it. Desktop's payment dialog lets the user set
                # the transfer amount for exactly this reason
                # (adversarial review 2026-09-30, C22: a two-day-old
                # quote booked USD 1,120.00 against a statement line
                # of 1,003.47 and re-dated the quote as today's
                # price).
                if pay_acct.commodity == inv.currency:
                    raise ValueError(
                        f"payment_account_amount applies only when the "
                        f"payment account is in another currency than "
                        f"the document. {pay_acct.fullname!r} and "
                        f"{self._doc_label_for(inv.owner_type)} "
                        f"{invoice_id} are both in "
                        f"{inv.currency.mnemonic}: pass amount alone."
                    )
                error = _money_precision_error(
                    received, pay_acct.commodity,
                    "payment_account_amount",
                )
                if error:
                    raise error
                pay_quantity = received
                exchange_rate = received / payment_amount
            else:
                pay_quantity, exchange_rate = _convert(
                    payment_amount, pay_acct.commodity,
                )
            post_quantity, _post_rate = _convert(
                payment_amount, post_acct.commodity,
            )

            # Which currency the payment transaction is IN. Desktop
            # (gncOwnerCreatePaymentLotSecs, gncOwner.c) gives a new
            # payment transaction the TRANSFER account's commodity:
            # a EUR invoice paid from a USD account is a USD
            # transaction whose receivable split carries the USD
            # value and the EUR quantity (payment twin, 2026-09-30).
            # The server booked it in the invoice's currency until
            # then. The one state desktop cannot create keeps the
            # old form: a document posted to an account in a
            # currency other than its own (refused since 1.5.0),
            # where only the transaction's values are in the
            # invoice's currency at all.
            desktop_currency = (
                exchange_rate is not None
                and post_acct.commodity == inv.currency
            )
            txn_currency = (
                pay_acct.commodity if desktop_currency else inv.currency
            )
            txn_quantum = _commodity_quantum(txn_currency)

            # A tiny exchange rate can quantize the converted
            # quantity to zero — a "successful" payment recording
            # nothing on the bank side. Refuse.
            if pay_quantity == 0 or post_quantity == 0:
                raise ValueError(
                    f"Cross-currency payment quantizes to zero in "
                    f"the target commodity (payment_amount="
                    f"{payment_amount} {inv.currency.mnemonic}, "
                    f"pay_quantity={pay_quantity} "
                    f"{pay_acct.commodity.mnemonic}, post_quantity="
                    f"{post_quantity} {post_acct.commodity.mnemonic}). "
                    f"Likely an extreme exchange rate; check the "
                    f"price table for {inv.currency.mnemonic}/"
                    f"{pay_acct.commodity.mnemonic}."
                )

            # Credit-note refund reverses direction: paying a
            # customer credit note SENDS cash. Same XOR trick as
            # post_invoice.
            is_credit_note = self._get_is_credit_note(inv)
            effective_is_bill = is_bill ^ is_credit_note
            # So does a document whose own total is negative (lines
            # that net to a refund): it posts on the other side, and
            # settling it moves cash the other way. Nothing could
            # settle one before (adversarial review 2026-09-30, C44).
            posted_as = self._posted_total(
                inv, lot_obj, -1 if effective_is_bill else 1,
            )
            negative_document = posted_as is not None and posted_as < 0
            if negative_document:
                if apply_discount:
                    raise ValueError(
                        f"apply_discount does not apply to "
                        f"{self._doc_label_for(inv.owner_type)} "
                        f"{invoice_id}: its total is negative, so "
                        f"settling it is a refund, not a payment."
                    )
                effective_is_bill = not effective_is_bill

            # ── Overpayment guard ─────────────────────────────────
            # The lot balance is signed: positive for A/R invoices,
            # negative for A/P bills, flipped for credit notes.
            # Normalize to "amount still owed" via effective_is_bill
            # and reject any payment beyond it. Without this guard
            # nothing compares amount to remaining: an overpayment
            # drives the lot negative, lot-close (== 0 exactly) never
            # fires, and downstream abs() calls invert the sign — a
            # customer who overpaid by $1,000 renders as still OWING
            # $1,000 in the collections list.
            remaining_before_pay = self._calculate_lot_balance(lot_obj)
            if effective_is_bill:
                remaining_before_pay = -remaining_before_pay
            # The part of ``amount`` that settles this document, and
            # the part beyond it. The excess is refused unless the
            # caller says the money really moved
            # (``allow_prepayment``); it then stays in the post
            # account in a lot of its own, attached to the party, as
            # desktop keeps it. The refusal used to recommend a
            # credit note for the excess, which books cash the bank
            # never saw short and income the business never earned
            # down (adversarial review 2026-09-30, C37).
            settle_amount = payment_amount
            excess = Decimal("0")
            if payment_amount > remaining_before_pay:
                doc_label = self._doc_noun(inv)
                ccy = inv.currency.mnemonic
                if is_credit_note or negative_document:
                    # The document owes the party (a credit note, a
                    # refund). Paying more than it owes would hold the
                    # excess on the side where the PARTY owes us, which
                    # no surface lists as a prepayment and
                    # from_prepayment cannot use (scoped review
                    # 2026-10-06, BM-5).
                    raise ValueError(
                        f"{payment_amount} {ccy} exceeds what {doc_label} "
                        f"{invoice_id} owes ({remaining_before_pay} {ccy}); "
                        f"the excess cannot be held as a prepayment. "
                        f"Pay what is owed."
                    )
                owed_now = remaining_before_pay.quantize(
                    _commodity_quantum(inv.currency)
                )
                if not allow_prepayment:
                    raise ValueError(
                        f"Payment of {payment_amount} {ccy} exceeds "
                        f"the outstanding balance of "
                        f"{owed_now} {ccy} on {doc_label} "
                        f"{invoice_id}. If {payment_amount} {ccy} is "
                        f"what really moved, pass "
                        f"allow_prepayment=true: "
                        f"{max(owed_now, Decimal(0))} "
                        f"settles the document and the rest is held "
                        f"as the party's unapplied payment, which a "
                        f"later document can be settled from "
                        f"(from_prepayment=true). Otherwise pay at "
                        f"most the outstanding balance."
                    )
                if remaining_before_pay <= 0:
                    raise ValueError(
                        f"{doc_label} {invoice_id} has nothing left to "
                        f"pay (balance {owed_now} {ccy}). "
                        f"allow_prepayment holds the excess of a "
                        f"payment that also settles a document; record "
                        f"this payment against a document that is "
                        f"still open."
                    )
                if apply_discount:
                    raise ValueError(
                        f"apply_discount=True with an amount "
                        f"({payment_amount} {ccy}) above the "
                        f"outstanding balance ({owed_now} "
                        f"{ccy}): a payment cannot both fall short by "
                        f"a discount and exceed the balance."
                    )
                if post_acct.commodity != inv.currency:
                    raise ValueError(
                        f"allow_prepayment is not available on "
                        f"{doc_label} {invoice_id}: it is posted to "
                        f"{post_acct.fullname!r} "
                        f"({post_acct.commodity.mnemonic}), not an "
                        f"account in its own currency ({ccy}), and a "
                        f"prepayment is held in the account's "
                        f"currency. Pay the outstanding balance."
                    )
                settle_amount = remaining_before_pay
                excess = payment_amount - remaining_before_pay
            # The settled part's share of what the payment account
            # moved (all of it when nothing is in excess).
            settle_pay_quantity = pay_quantity
            if excess:
                settle_pay_quantity = (
                    pay_quantity * settle_amount / payment_amount
                ).quantize(
                    _commodity_quantum(pay_acct.commodity), ROUND_HALF_UP,
                )

            # ── Early-payment discount validation ────────────────
            # Five rejection cases, each with a distinct error.
            # Explicit opt-in: apply_discount=True either honors
            # all invariants and books the discount split, or
            # rejects.
            discount_split: piecash.Split | None = None
            discount_booked = False
            discount_acct = None
            discount_notice = None
            discount_amount_invoice_ccy = Decimal("0")
            disc_quantity: Decimal | None = None
            disc_value_sign = 1
            discount_value_txn = Decimal("0")
            if apply_discount:
                if is_credit_note:
                    raise ValueError(
                        "Discounts cannot be applied to credit note "
                        "settlements. A credit note is a reversal, "
                        "not a payment; discounting it has no "
                        "accounting meaning."
                    )
                disc_summary = self._compute_discount_summary(book, inv)
                if disc_summary is None:
                    # Two reasons _compute_discount_summary returns
                    # None: no billterm linked, or billterm has no
                    # discount. Distinguish for the caller.
                    bt = self._get_invoice_billterm(book, inv)
                    if bt is None:
                        raise ValueError(
                            f"apply_discount=True on invoice "
                            f"{invoice_id} which has no billterm "
                            f"linked. Set terms at invoice creation "
                            f"(via create_document's ``term`` "
                            f"parameter), repost, then retry."
                        )
                    raise ValueError(
                        f"apply_discount=True on invoice "
                        f"{invoice_id} whose billterm has no early-"
                        f"payment discount configured "
                        f"(discount_days={int(bt.discountdays) if bt.discountdays else 0}, "
                        f"discount_percent={Decimal(str(bt.discount)) if bt.discount else 0}). "
                        f"Recreate the billterm with both "
                        f"discount_days and discount_percent > 0 to "
                        f"enable early-payment discounts on invoices "
                        f"that use it."
                    )

                eligible_until = disc_summary["eligible_until"]
                if parsed_date > eligible_until:
                    posted = inv.date_posted
                    if isinstance(posted, datetime):
                        posted = posted.date()
                    raise ValueError(
                        f"Payment date {parsed_date.isoformat()} is "
                        f"beyond the billterm discount window "
                        f"(posted {posted.isoformat()}, "
                        f"{disc_summary['discount_days']} discount "
                        f"days; deadline was "
                        f"{eligible_until.isoformat()}). Pay without "
                        f"apply_discount for a normal late payment, "
                        f"or issue a credit note to formally write "
                        f"off the would-be discount amount with an "
                        f"audit trail."
                    )

                # Principal = CURRENT remaining lot balance, not the
                # original grand_total — so the closing payment of a
                # multi-pay invoice discount-settles naturally
                # (remaining 500, pay 480, shortfall 20 = expected).
                remaining_before = abs(
                    self._calculate_lot_balance(lot_obj)
                )
                shortfall = remaining_before - payment_amount
                expected = disc_summary["expected_discount"]
                quantum = _commodity_quantum(inv.currency)

                if shortfall < 0:
                    raise ValueError(
                        f"apply_discount=True with payment_amount "
                        f"{payment_amount} {inv.currency.mnemonic} "
                        f"exceeds the outstanding lot balance "
                        f"{remaining_before} {inv.currency.mnemonic}. "
                        f"Overpayment cannot be discount-settled."
                    )

                if abs(shortfall - expected) > quantum:
                    raise ValueError(
                        f"apply_discount=True but the payment "
                        f"shortfall doesn't match the expected "
                        f"discount. Outstanding balance: "
                        f"{remaining_before} {inv.currency.mnemonic}; "
                        f"amount: {payment_amount}; shortfall: "
                        f"{shortfall}; expected discount on pre-tax "
                        f"principal: {expected} "
                        f"{inv.currency.mnemonic} "
                        f"({disc_summary['discount_percent']}%). "
                        + (
                            f"Either adjust amount to "
                            f"{(remaining_before - expected).quantize(quantum)} "
                            f"to take the full discount, or pay "
                            f"without apply_discount for a partial "
                            f"payment."
                            # Never suggest paying a negative amount.
                            if remaining_before > expected else
                            f"The discount exceeds what is still "
                            f"owed; pay without apply_discount."
                        )
                    )

                # Book the ACTUAL shortfall, not the computed
                # expectation: the tolerance above admits a 1-quantum
                # mismatch, and booking ``expected`` would leave the
                # splits off by that quantum — an opaque
                # GncImbalanceError after validation blessed the input.
                expected = shortfall.quantize(quantum)

                # Validation passed — resolve the discount account
                # and build the split.
                discount_acct, discount_notice = (
                    self._get_or_create_discount_account(
                        book,
                        owner_type_is_bill=effective_is_bill,
                        discount_account=discount_account,
                        dry_run=dry_run,
                    )
                )
                if received is not None and discount_acct.commodity == txn_currency:
                    # The bank amount fixes the rate; no quote is
                    # needed, and a quote would value the discount at
                    # a rate nobody paid (scoped review 2026-10-06, BM-4).
                    disc_quantity = (expected * exchange_rate).quantize(
                        _commodity_quantum(discount_acct.commodity),
                        rounding=ROUND_HALF_UP,
                    )
                else:
                    disc_quantity, _disc_rate = _convert(
                        expected, discount_acct.commodity,
                    )
                # Customer payment: discount is EXPENSE (debit), +value
                # Vendor bill payment: discount is INCOME (credit), -value
                disc_value_sign = -1 if effective_is_bill else 1
                discount_booked = True
                # The discount's value in the transaction's currency:
                # the invoice-currency amount itself in the old form;
                # at the pay-date rate when the transaction is in the
                # pay account's currency (its own quantity when the
                # discount account shares that currency — value and
                # quantity must agree there).
                if not desktop_currency:
                    discount_value_txn = expected
                elif discount_acct.commodity == txn_currency:
                    discount_value_txn = disc_quantity
                else:
                    discount_value_txn = (
                        expected * exchange_rate
                    ).quantize(txn_quantum, rounding=ROUND_HALF_UP)
                if not dry_run:
                    discount_split = _new_split(
                        discount_acct, disc_value_sign * discount_value_txn,
                        disc_value_sign * disc_quantity, txn_currency,
                        memo="Early-payment discount",
                        action="Payment",
                    )
                discount_amount_invoice_ccy = expected

                # With a discount the A/R side absorbs the FULL
                # remaining balance; the discount split makes up the
                # difference so the transaction balances.
                full_settle_amount = remaining_before
                full_settle_post_qty, _ = _convert(
                    full_settle_amount, post_acct.commodity,
                )
            else:
                full_settle_amount = settle_amount
                # With an excess the post account is in the
                # document's currency (checked above), so the settled
                # quantity is the settled amount itself.
                full_settle_post_qty = (
                    settle_amount if excess else post_quantity
                )

            # When the post account's commodity differs from the
            # invoice currency, relieve the lot at the rate it is
            # CARRIED at (full settle → remaining quantity exactly;
            # partial → pro-rata), never the pay-date rate —
            # pay-date relief leaves the drift as a permanent
            # phantom A/R on a settled invoice while the same drift
            # is also booked as the explicit FX split.
            if (
                post_acct.commodity != inv.currency
                and remaining_before_pay > 0
            ):
                lot_qty_remaining = self._calculate_lot_quantity(
                    lot_obj
                )
                qty_owed = (
                    -lot_qty_remaining if effective_is_bill
                    else lot_qty_remaining
                )
                if full_settle_amount == remaining_before_pay:
                    full_settle_post_qty = qty_owed
                else:
                    full_settle_post_qty = (
                        qty_owed * full_settle_amount
                        / remaining_before_pay
                    ).quantize(_commodity_quantum(post_acct.commodity))

            # Sign-factored split data: a bill payment (or customer
            # credit-note refund) debits A/P and credits bank; the
            # customer receipt is the exact mirror. ONE set of
            # values feeds both the rehearsal's proposed-splits
            # table and the real Split construction below — the
            # rehearsal cannot diverge from the booking.
            # Values are in ``txn_currency``. In the pay account's
            # currency the bank leg's value is its own quantity, and
            # the receivable/payable leg's value is whatever balances
            # the transaction once the discount and FX legs are
            # known (set below): the pay-date amount when no FX is
            # booked, exactly desktop's split; its carrying amount
            # at the posting rate when the drift is booked beside it.
            sgn = 1 if effective_is_bill else -1
            proposed: list[dict] = [
                {
                    "account": post_acct.fullname,
                    "value": sgn * full_settle_amount,
                    "quantity": sgn * full_settle_post_qty,
                    "memo": "",
                    "action": "Payment",
                },
                {
                    "account": pay_acct.fullname,
                    "value": -sgn * (
                        pay_quantity if desktop_currency else payment_amount
                    ),
                    "quantity": -sgn * pay_quantity,
                    "memo": memo,
                },
            ]
            if discount_booked:
                proposed.append({
                    "account": discount_acct.fullname,
                    "value": disc_value_sign * discount_value_txn,
                    "quantity": disc_value_sign * disc_quantity,
                    "memo": "Early-payment discount",
                })
            # The excess: a second split in the post account, for its
            # own lot. Its value is its share of what the payment
            # account moved (gncOwnerReduceSplitTo: the remainder
            # keeps what is left of the original value).
            prepay_row: dict | None = None
            if excess:
                prepay_row = {
                    "account": post_acct.fullname,
                    "value": sgn * (
                        pay_quantity - settle_pay_quantity
                        if desktop_currency else excess
                    ),
                    "quantity": sgn * excess,
                    "memo": memo,
                    "action": "Payment",
                    "prepayment": True,
                }
                proposed.append(prepay_row)

            # Realized FX gain/loss on post→pay rate drift, factored
            # into _compute_fx_gain_loss (the four sign quadrants
            # are unit-testable there). In the pay account's
            # currency the split carries the drift as a real value;
            # in the old invoice-currency form it is value=0 with a
            # non-zero quantity in the FX account's commodity (book
            # default). One account both directions; sign decides
            # gain vs loss.
            fx_result: dict | None = None
            default_currency = self._require_default_currency(book)
            if exchange_rate is not None:
                # Direction follows THIS payment's effective_is_bill
                # — a customer credit-note refund behaves like a
                # bill payment (cash leaving on the bank side).
                fx_result = self._compute_fx_gain_loss(
                    book,
                    inv=inv,
                    is_bill=effective_is_bill,
                    pay_acct=pay_acct,
                    # Realized on what settles the document; an
                    # excess has no posting rate to drift from.
                    payment_amount=settle_amount,
                    pay_quantity=settle_pay_quantity,
                    parsed_date=parsed_date,
                    exchange_rate=exchange_rate,
                    fx_account=fx_account,
                    default_currency=default_currency,
                    discount_amount=discount_amount_invoice_ccy,
                    discount_quantity=(
                        disc_quantity if discount_booked else None
                    ),
                    discount_commodity=(
                        discount_acct.commodity
                        if discount_acct is not None else None
                    ),
                    dry_run=dry_run,
                    txn_currency=txn_currency,
                )
                if fx_result is not None:
                    proposed.append({
                        "account": fx_result["fx_acct"].fullname,
                        "value": fx_result["value"],
                        "quantity": fx_result["quantity"],
                        "memo": fx_result["memo"],
                    })
            if desktop_currency:
                proposed[0]["value"] = -sum(
                    (row["value"] for row in proposed[1:]), Decimal("0"),
                )

            # Shared result tail — identical blocks on the rehearsal
            # and the booked response, built from the same locals.
            def _attach_extras(result: dict) -> None:
                if exchange_rate is not None:
                    result["exchange_rate"] = str(exchange_rate)
                    result["payment_account_amount"] = str(pay_quantity)
                    result["invoice_currency"] = inv.currency.mnemonic
                    result["payment_account_currency"] = (
                        pay_acct.commodity.mnemonic
                    )
                    if fx_result is not None:
                        fx_diff_default = fx_result["fx_diff_default"]
                        # Label follows effective_is_bill (the
                        # direction the split was booked with) —
                        # keyed on is_bill, an FX loss on a customer
                        # credit-note refund would be labeled "gain".
                        direction = (
                            "loss"
                            if (effective_is_bill and fx_diff_default > 0)
                            or (
                                not effective_is_bill
                                and fx_diff_default < 0
                            )
                            else "gain"
                        )
                        result["fx_realized"] = {
                            # In the book default — the FX account's
                            # commodity.
                            "amount": str(
                                abs(fx_diff_default).quantize(
                                    _commodity_quantum(default_currency)
                                )
                            ),
                            "currency": default_currency.mnemonic,
                            "direction": direction,
                            "account": fx_result["fx_acct"].fullname,
                        }
                        if fx_result["fx_notice"] is not None:
                            result["fx_notice"] = fx_result["fx_notice"]
                if excess:
                    result["prepayment"] = {
                        "amount": str(excess),
                        "currency": inv.currency.mnemonic,
                        "party": owner_name,
                        "note": (
                            "Held in the post account as the party's "
                            "unapplied payment. Settle a later document "
                            "from it with from_prepayment=true."
                        ),
                    }
                if discount_booked:
                    # ``account`` is the canonical path — the resolver
                    # may have picked an account the caller didn't pass.
                    result["discount"] = {
                        "amount": str(discount_amount_invoice_ccy),
                        "currency": inv.currency.mnemonic,
                        "account": discount_acct.fullname,
                    }
                    if discount_notice is not None:
                        result["discount_notice"] = discount_notice
                # Surface the worst-aged forced FX override (if any).
                if fx_stale_overrides:
                    result["fx_stale"] = max(
                        fx_stale_overrides, key=lambda m: m["age_days"]
                    )

            doc_type = (
                "credit_note"
                if is_credit_note
                else self._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                    self._effective_owner_type(book, inv), "invoice"
                )
            )

            # ── Rehearsal exit: everything above ran; nothing books.
            # Projected remaining derives from the same directional
            # balance the overpayment guard used (invoice currency,
            # positive = still owed).
            if dry_run:
                remaining_after = (
                    remaining_before_pay - full_settle_amount
                ).quantize(_commodity_quantum(inv.currency))
                result = {
                    "dry_run": True,
                    "id": inv.id,
                    "type": doc_type,
                    "status": "would_pay",
                    "amount": str(payment_amount),
                    "remaining_balance_after": str(remaining_after),
                    "would_close_lot": remaining_after == Decimal(0),
                    "payment_account": pay_acct.fullname,
                    "payment_date": str(parsed_date),
                    "proposed_splits": [
                        {
                            k: (str(v) if isinstance(v, Decimal) else v)
                            for k, v in row.items()
                        }
                        for row in proposed
                    ],
                }
                would_create = sorted(
                    a.fullname
                    for a in (
                        discount_acct,
                        fx_result["fx_acct"] if fx_result else None,
                    )
                    if a is not None and getattr(a, "planned", False)
                )
                if would_create:
                    result["would_create_accounts"] = would_create
                _attach_extras(result)
                return result

            ar_ap_split = _new_split(
                post_acct, proposed[0]["value"], proposed[0]["quantity"],
                txn_currency,
                memo=memo,  # desktop puts the memo on both legs
                action="Payment",
            )
            # gncOwnerCreatePaymentLotSecs sends the transfer split
            # alone through gnc_set_num_action(NULL, xfer_split, num,
            # "Payment"): with Num on split actions its action is the
            # payment's number, which this tool never has, so it is
            # empty. The post-account split is "Payment" either way.
            bank_split = _new_split(
                pay_acct, proposed[1]["value"], proposed[1]["quantity"],
                txn_currency,
                memo=memo,
                action=(
                    "" if self._num_is_split_action(book) else "Payment"
                ),
            )
            splits = [ar_ap_split, bank_split]
            if discount_split is not None:
                splits.append(discount_split)
            if fx_result is not None:
                splits.append(fx_result["split"])
            prepay_split = None
            if prepay_row is not None:
                prepay_split = _new_split(
                    post_acct, prepay_row["value"], prepay_row["quantity"],
                    txn_currency, memo=memo, action="Payment",
                )
                splits.append(prepay_split)

            txn = piecash.Transaction(
                currency=txn_currency,
                description=txn_desc,
                post_date=parsed_date,
                num="",
                splits=splits,
            )

            _lot_cache_flag(lot_obj)
            ar_ap_split.lot = lot_obj
            prepay_lot = None
            if prepay_split is not None:
                # gncOwnerCreatePaymentLotSecs: a lot with no title,
                # attached to the END owner (the customer or vendor
                # behind a job).
                prepay_lot = piecash.Lot(
                    title=None, account=post_acct, notes=None,
                    is_closed=_LOT_OPEN,
                )
                _lot_cache_flag(prepay_lot)
                prepay_split.lot = prepay_lot

            if desktop_currency:
                # The day's price is the rate PAID, written once the
                # way desktop's payment dialog writes it. No split
                # may imply one: with the drift booked beside it the
                # receivable leg's value/quantity is the POSTING
                # rate, which is not today's price.
                from gnucash_mcp.book._piecash_shapes import (
                    SKIP_IMPLIED_PRICE_ATTR,
                )
                for s_ in splits:
                    setattr(s_, SKIP_IMPLIED_PRICE_ATTR, True)

            book.flush()

            if desktop_currency:
                self._record_payment_price(
                    book, inv.currency, pay_acct.commodity,
                    payment_amount, pay_quantity, parsed_date,
                    cash_leaves=effective_is_bill,
                )

            txn["trans-txn-type"] = "P"
            # Desktop's payment (gncOwnerApplyPaymentSecs) carries no
            # date-posted slot and leaves the lot flag at -1.
            self._drop_date_posted_slot(book, txn)
            lot_obj.is_closed = _LOT_CLOSED_UNKNOWN
            if prepay_lot is not None:
                end_type, end_guid = self._end_owner(book, inv)
                self._attach_owner_to_lot(
                    book, prepay_lot.guid, end_type, end_guid,
                )
                prepay_lot.is_closed = _LOT_CLOSED_UNKNOWN

            remaining = self._calculate_lot_balance(lot_obj)
            if remaining == Decimal(0):
                lot_obj.is_closed = _LOT_CLOSED_UNKNOWN

            book.save()

            # Direction-normalized: positive = still owed. Never
            # abs() a lot balance — if some other path left it
            # negative, a credit must surface as negative rather
            # than masquerade as money owed.
            quantum = _commodity_quantum(lot_obj.account.commodity)
            remaining_directional = (
                -remaining if effective_is_bill else remaining
            ).quantize(quantum)
            # Cumulative, from the settlement chokepoint: a second
            # partial payment must not read as the only one (the
            # per-call amount is ``payment``), and it must agree with
            # get_invoice's ``amount_paid`` — both measure from the
            # POSTED total.
            settlement = self._document_settlement(book, inv)
            total_paid = (
                settlement["amount_paid"] if settlement is not None
                else None
            )

            result = {
                "id": inv.id,
                "type": doc_type,
                # "paid" only when the lot is settled — a partial
                # payment reporting "paid" invites the caller to
                # stop collecting with a balance still open.
                "status": (
                    "partial" if remaining_directional > 0 else "paid"
                ),
                "payment": str(payment_amount),
                "remaining_balance": str(remaining_directional),
                # Transaction GUID emitted as a short prefix —
                # consumers (e.g. get_transaction lookup) accept
                # 8+ char prefixes via _resolve_guid.
                "transaction_guid": _unique_prefix(
                    txn.guid,
                    self._transaction_prefix_map(book).keys(),
                ),
                "payment_account": pay_acct.fullname,
                "payment_date": str(parsed_date),
            }
            if total_paid is not None:
                result["total_paid"] = str(total_paid)
            _attach_extras(result)
            closed = self._read_only_period_note(
                book, [parsed_date], "",
                dialog="Process Payment dialog",
            )
            if closed:
                result["read_only_period"] = closed
            far = _far_date_warning(parsed_date)
            if far:
                result["date_warning"] = far

        result.update(shapes)
        return result

    def _settle_from_prepayment(
        self, invoice_id: str, amount: str | None, ot, dry_run: bool,
    ) -> dict:
        """``pay_invoice(from_prepayment=True)``: settle a posted
        document from what its party has already paid.

        ``gncInvoiceAutoApplyPayments`` narrowed to payments: the
        party's payment lots in the document's post account, oldest
        first, each moved into the document's lot through
        ``_offset_lots`` until the document is settled, the payments
        run out, or ``amount`` (when given) is reached. Nothing is
        created: the earlier payment transaction's own split changes
        lot, and is cut in two first when it is more than is needed.
        A payment lot left empty is destroyed.
        """
        with self.open(readonly=dry_run) as book:
            shapes = {} if dry_run else self._upgrade_book_shapes(book)
            inv = self._find_invoice(book, invoice_id, owner_type=ot)
            if not inv:
                raise ValueError(f"Document not found: {invoice_id}")
            doc_label = self._doc_noun(inv)
            if not _is_invoice_posted(inv):
                raise ValueError(
                    f"{doc_label} {invoice_id} is not posted — post it "
                    f"before settling it from a prepayment"
                )
            settlement = self._document_settlement(book, inv)
            if settlement is None:
                raise ValueError(f"Lot not found for invoice {invoice_id}")
            post_acct = settlement["post_account"]
            doc_lot = settlement["lot"]
            if inv.post_txn is not None and all(
                s.reconcile_state == "v" for s in inv.post_txn.splits
            ):
                raise ValueError(
                    f"Cannot settle {doc_label} {invoice_id}: its "
                    f"posting transaction has been voided. Unvoid it "
                    f"(or unpost and re-post the document) first."
                )
            ccy = post_acct.commodity.mnemonic
            if post_acct.commodity != inv.currency:
                raise ValueError(
                    f"from_prepayment is not available on {doc_label} "
                    f"{invoice_id}: it is posted to "
                    f"{post_acct.fullname!r} ({ccy}), not an account in "
                    f"its own currency ({inv.currency.mnemonic})."
                )
            quantum = _commodity_quantum(post_acct.commodity)
            owed_signed = self._lot_amount(doc_lot)
            if owed_signed == 0:
                raise ValueError(
                    f"{doc_label} {invoice_id} has no remaining "
                    f"balance — nothing to settle."
                )
            owner_key = self._end_owner(book, inv)
            owner = self._find_invoice_owner_by_guid(
                book, owner_key[0], owner_key[1],
            )
            owner_name = owner.name if owner else "the party"
            # Usable: the same party's, in the same account, on the
            # other side of the ledger from what the document owes.
            lots = [
                p for p in self._payment_lots(book, post_acct)
                if p["owner"] == owner_key
                and (p["amount"] > 0) != (owed_signed > 0)
            ]
            available = sum((abs(p["amount"]) for p in lots), Decimal(0))
            if not lots:
                raise ValueError(
                    f"{owner_name} has no unapplied payment in "
                    f"{post_acct.fullname!r} to settle {doc_label} "
                    f"{invoice_id} from. Record the payment itself: "
                    f"pass payment_account and amount."
                )
            owed = abs(owed_signed)
            if amount is None:
                apply_amount = min(owed, available)
            else:
                apply_amount = _to_decimal(amount)
                if apply_amount <= 0:
                    raise ValueError("amount must be positive")
                error = _money_precision_error(
                    apply_amount, post_acct.commodity, "amount",
                )
                if error:
                    raise error
                if apply_amount > owed or apply_amount > available:
                    raise ValueError(
                        f"amount {apply_amount} {ccy} is more than can "
                        f"be applied: {doc_label} {invoice_id} owes "
                        f"{owed.quantize(quantum)} {ccy} and "
                        f"{owner_name} has "
                        f"{available.quantize(quantum)} {ccy} unapplied. "
                        f"Omit amount to apply "
                        f"{min(owed, available).quantize(quantum)}."
                    )
            is_credit_note = self._get_is_credit_note(inv)
            doc_type = (
                "credit_note" if is_credit_note
                else self._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                    self._effective_owner_type(book, inv), "invoice",
                )
            )
            prefixes = self._transaction_prefix_map(book)

            if dry_run:
                left = apply_amount
                plan = []
                for p in lots:
                    if left <= 0:
                        break
                    take = min(abs(p["amount"]), left)
                    left -= take
                    plan.append({
                        "since": p["since"].isoformat() if p["since"] else None,
                        "amount": str(take.quantize(quantum)),
                    })
                return {
                    "dry_run": True,
                    "id": inv.id,
                    "type": doc_type,
                    "status": "would_apply",
                    "applied_from_prepayment": str(
                        apply_amount.quantize(quantum)
                    ),
                    "remaining_balance_after": str(
                        (settlement["amount_due"] - apply_amount).quantize(
                            quantum
                        )
                    ),
                    "unapplied_after": str(
                        (available - apply_amount).quantize(quantum)
                    ),
                    "currency": ccy,
                    "from_payments": plan,
                }

            left = apply_amount
            used: list[dict] = []
            touched = [doc_lot]
            _lot_cache_flag(doc_lot)
            for p in lots:
                if left <= 0:
                    break
                lot = p["lot"]
                _lot_hold_open(lot)
                touched.append(lot)
                while left > 0:
                    split = self._offset_lots(lot, doc_lot, cap=left)
                    if split is None:
                        break
                    moved = abs(Decimal(str(split.quantity)))
                    left -= moved
                    txn = split.transaction
                    used.append({
                        "guid": prefixes.get(txn.guid, txn.guid[:8]),
                        "date": (
                            txn.post_date.isoformat()
                            if txn.post_date else None
                        ),
                        "amount": str(moved.quantize(quantum)),
                    })
            if left > 0:
                # Unreachable while the sums above hold; refuse rather
                # than report an application that did not happen.
                raise RuntimeError(
                    f"could not apply {left} of {apply_amount} {ccy} "
                    f"from {owner_name}'s unapplied payments"
                )
            book.flush()
            for lot in touched:
                if lot is not doc_lot and not list(lot.splits):
                    self._destroy_lot(book, lot, "emptied payment lot")
                else:
                    lot.is_closed = _LOT_CLOSED_UNKNOWN
            book.save()

            settlement = self._document_settlement(book, inv)
            remaining = settlement["amount_due"]
            result = {
                "id": inv.id,
                "type": doc_type,
                "status": "partial" if remaining > 0 else "paid",
                "applied_from_prepayment": str(
                    apply_amount.quantize(quantum)
                ),
                "remaining_balance": str(remaining),
                "total_paid": str(settlement["amount_paid"]),
                "unapplied_remaining": str(
                    (available - apply_amount).quantize(quantum)
                ),
                "currency": ccy,
                "from_payments": used,
            }
            closed = self._read_only_period_note(
                book,
                [date.fromisoformat(u["date"]) for u in used if u["date"]],
                "", dialog="Process Payment dialog",
            )
            if closed:
                result["read_only_period"] = closed
        result.update(shapes)
        return result

    @staticmethod
    def _lot_latest_split_date(lot) -> date | None:
        """``gnc_lot_get_latest_split``'s post date: the latest
        posting among the lot's splits."""
        dates = [
            s.transaction.post_date for s in lot.splits
            if s.transaction is not None and s.transaction.post_date
        ]
        return max(dates) if dates else None

    def _lot_link_date(self, from_lot, to_lot) -> date:
        """gncOwnerCreateLotLink: the later of the two lots' latest
        split dates."""
        a = self._lot_latest_split_date(from_lot)
        b = self._lot_latest_split_date(to_lot)
        return max(d for d in (a, b) if d is not None)

    @staticmethod
    def _lot_link_transaction(*lots):
        """``get_ll_transaction_from_lot``: an existing TXN_TYPE_LINK
        transaction on any of the lots, to extend rather than
        duplicate; ``None`` when there is none."""
        for lot in lots:
            for s in lot.splits:
                txn = s.transaction
                if txn is None:
                    continue
                try:
                    if str(txn.get("trans-txn-type") or "") == "L":
                        return txn
                except Exception:
                    continue
        return None

    @staticmethod
    def _set_lot_link_memo(txn) -> None:
        """``gncOwnerSetLotLinkMemo``: every split of a lot-link
        transaction carries one memo, the prefix plus the titles of
        the document lots it touches, sorted, joined by " - ". The
        prefix is the one the running desktop writes (GnuCash 5.x:
        "Offset between documents: "; the stable source now reads
        "Offset between business items: ")."""
        titles = sorted(
            {s.lot.title for s in txn.splits if s.lot is not None and s.lot.title}
        )
        if not titles:
            return
        memo = "Offset between documents: " + " - ".join(titles)
        for s in txn.splits:
            s.memo = memo

    def _end_owner_name(self, book, inv) -> str:
        """``gncOwnerGetName(gncOwnerGetEndOwner(owner))``: the
        customer or vendor behind the document, through a job."""
        eff_ot, job = self._resolve_owner_type_and_job(book, inv)
        if job is not None:
            owner = self._find_invoice_owner_by_guid(
                book, job.owner_type, job.owner_guid,
            )
        else:
            owner = self._find_invoice_owner_by_guid(
                book, inv.owner_type, inv.owner_guid,
            )
        return owner.name if owner is not None else "(Unknown)"

    def apply_credit_note(
        self,
        credit_note_id: str,
        applies_to_invoice_id: str,
        amount: str | None = None,
        apply_date: str | None = None,
        owner_type: str | None = None,
    ) -> dict:
        """Net a posted credit note against a posted invoice/bill
        from the same owner. No cash moves — the credit transfers
        between lots on the same A/R or A/P account.

        This is GnuCash desktop's "Process Payment with both
        checked" workflow as a dedicated tool. ``pay_invoice``
        handles the cash-refund case.

        Booking shape: two splits on the post account, summing to
        zero — one settles the credit note's lot, the other reduces
        the target's. Customer side debits the CN lot / credits the
        target lot; vendor side is symmetric.

        Validation: both posted; same owner; same currency; same
        post account; target not itself a credit note; ``amount``
        (when given) within the lesser of the two remaining
        balances. Defaults to applying as much as possible.

        Returns:
            Dict with ``credit_note_id``, ``applies_to_invoice_id``,
            ``amount_applied``, ``credit_note_remaining``,
            ``target_remaining``, ``transaction_guid``,
            ``apply_date``, ``status='applied'``.

        Raises:
            ValueError: any validation failure, or ``amount``
                quantizing to zero in the post-account commodity.
        """
        from datetime import datetime as _dt
        # piecash Transaction.post_date wants a ``date`` object, not
        # a ``datetime`` — passing a datetime raises GncValidationError.
        parsed_date = (
            _dt.strptime(apply_date, "%Y-%m-%d").date()
            if apply_date else _dt.now().date()
        )

        with self.open(readonly=False) as book:
            # Every pre-1.5 shape in the book converts on this write
            # (nothing posted) — see _upgrade_book_shapes.
            shapes = self._upgrade_book_shapes(book)
            # Resolve the credit note (validates it IS a credit note).
            cn = self._resolve_credit_note(
                book, credit_note_id, owner_type=owner_type,
            )
            # Resolve the target — use the credit note's owner_type
            # to disambiguate (they must match anyway).
            target = self._find_invoice(
                book, applies_to_invoice_id,
                # The side, not the raw owner_type: a job-attached
                # credit note (owner_type 3) applies to any document
                # on its customer's or vendor's side, job or not.
                owner_type=self._effective_owner_type(book, cn),
            )
            if not target:
                raise ValueError(
                    f"Target {self._doc_label_for(cn.owner_type).lower()} "
                    f"not found: {applies_to_invoice_id}"
                )

            # Target must NOT be a credit note itself — netting
            # credits against credits is semantically meaningless.
            if self._get_is_credit_note(target):
                raise ValueError(
                    f"Target {applies_to_invoice_id} is itself a "
                    f"credit note. Apply credit notes to regular "
                    f"invoices/bills, not to each other."
                )

            # Both must be posted (no lots to net otherwise).
            if not _is_invoice_posted(cn):
                raise ValueError(
                    f"Credit note {credit_note_id} is not posted "
                    f"— post it before applying."
                )
            if not _is_invoice_posted(target):
                raise ValueError(
                    f"Target {applies_to_invoice_id} is not "
                    f"posted — post it before applying credits."
                )

            # Same owner check — on the EFFECTIVE counterparty, not
            # the raw owner row. A job-attached invoice's owner_guid
            # points at the Job, so a raw comparison refuses a
            # legitimate netting while the error text (built from
            # the job-chasing helper) names the same customer on
            # both sides.
            cn_eff_ot, cn_job = self._resolve_owner_type_and_job(
                book, cn,
            )
            cn_eff_guid = cn_job.owner_guid if cn_job else cn.owner_guid
            t_eff_ot, t_job = self._resolve_owner_type_and_job(
                book, target,
            )
            t_eff_guid = t_job.owner_guid if t_job else target.owner_guid
            if (cn_eff_ot, cn_eff_guid) != (t_eff_ot, t_eff_guid):
                cn_owner = self._find_invoice_owner_by_guid(
                    book, cn_eff_ot, cn_eff_guid,
                )
                target_owner = self._find_invoice_owner_by_guid(
                    book, t_eff_ot, t_eff_guid,
                )
                # Owner IDs are per-type sequences: customer 000005
                # and vendor 000005 are different entities with the
                # same ID string. Without the type words this error
                # can read "belongs to '000005' but target belongs
                # to '000005'" — a contradiction.
                _kind = {2: "customer", 4: "vendor", 5: "employee"}
                raise ValueError(
                    f"Credit note belongs to "
                    f"{_kind.get(cn_eff_ot, 'owner')} "
                    f"{(cn_owner.id if cn_owner else '?')!r}"
                    f"{f' ({cn_owner.name})' if cn_owner else ''} "
                    f"but target belongs to "
                    f"{_kind.get(t_eff_ot, 'owner')} "
                    f"{(target_owner.id if target_owner else '?')!r}"
                    f"{f' ({target_owner.name})' if target_owner else ''}. "
                    f"Credit notes can only net against documents "
                    f"from the same customer/vendor."
                )

            # Same currency check.
            if cn.currency_guid != target.currency_guid:
                raise ValueError(
                    f"Credit note currency "
                    f"{cn.currency.mnemonic!r} doesn't match "
                    f"target currency {target.currency.mnemonic!r}. "
                    f"Cross-currency netting would create an FX "
                    f"adjustment outside GnuCash's tracking."
                )

            # Same A/R or A/P account.
            if cn.post_acc_guid != target.post_acc_guid:
                raise ValueError(
                    f"Credit note posted to "
                    f"{cn.post_account.fullname!r} but target "
                    f"posted to {target.post_account.fullname!r}. "
                    f"Both must use the same A/R or A/P account "
                    f"to net."
                )

            post_acct = cn.post_account

            # The netting transaction is in the post account's
            # commodity, so the document currency must match it.
            # post_invoice refuses this pairing since v1.5.0
            # (battery ruling 1), but books that posted under the
            # warning-era permissiveness still carry mismatched
            # lots — this guard is what protects them, so it stays.
            if cn.currency_guid != post_acct.commodity.guid:
                raise ValueError(
                    f"Cross-currency apply not supported: credit "
                    f"note currency {cn.currency.mnemonic!r} "
                    f"differs from post account commodity "
                    f"{post_acct.commodity.mnemonic!r}. The "
                    f"netting transaction must be in the post "
                    f"account's commodity. Most books have "
                    f"per-currency A/R accounts; check that the "
                    f"credit note was posted to the right one."
                )

            # Resolve lots by GUID — same pattern as pay_invoice.
            cn_lot = next(
                (l for l in post_acct.lots if l.guid == cn.post_lot_guid),
                None,
            )
            target_lot = next(
                (l for l in post_acct.lots if l.guid == target.post_lot_guid),
                None,
            )
            if cn_lot is None or target_lot is None:
                raise ValueError(
                    f"Could not resolve lots for credit note "
                    f"or target — book may be inconsistent."
                )

            # Signed lot balances (A/R positive, A/P negative);
            # abs() gives the available amount on each side.
            cn_balance = self._calculate_lot_balance(cn_lot)
            target_balance = self._calculate_lot_balance(target_lot)
            # An application offsets a credit against a debit. Two
            # lots on the SAME side have nothing to offset: abs() on
            # both hid that, and "applying" a credit note whose lines
            # net to a charge moved 70 of what the customer owed
            # into the note's lot and reported it as credit owed TO
            # them. gncOwnerAutoApplyPaymentsWithLots skips such a
            # pair (``if (gnc_numeric_positive_p (left_lot_bal) ==
            # gnc_numeric_positive_p (right_lot_bal)) continue;``).
            if cn_balance != 0 and target_balance != 0 \
                    and (cn_balance > 0) == (target_balance > 0):
                # A debit balance, on A/R or A/P alike, is theirs to pay.
                side = "owed by" if cn_balance > 0 else "owed to"
                raise ValueError(
                    f"Cannot apply {credit_note_id} to "
                    f"{applies_to_invoice_id}: both carry a balance "
                    f"{side} the counterparty, so there is nothing "
                    f"to offset. (A credit note whose lines net to a "
                    f"charge, or a document with a negative total, "
                    f"sits on the other side of the ledger from an "
                    f"ordinary one.)"
                )
            cn_remaining = abs(cn_balance)
            target_remaining = abs(target_balance)

            if cn_remaining == 0:
                raise ValueError(
                    f"Credit note {credit_note_id} has no "
                    f"remaining balance to apply (already fully "
                    f"netted or refunded)."
                )
            if target_remaining == 0:
                raise ValueError(
                    f"Target {applies_to_invoice_id} has no "
                    f"remaining balance — nothing to apply credit "
                    f"against."
                )

            max_apply = min(cn_remaining, target_remaining)
            if amount is None:
                apply_amount = max_apply
            else:
                apply_amount = _to_decimal(amount)
                if apply_amount <= 0:
                    raise ValueError(
                        f"Apply amount must be positive, got "
                        f"{apply_amount}."
                    )
                if apply_amount > max_apply:
                    raise ValueError(
                        f"Apply amount {apply_amount} exceeds the "
                        f"smaller of credit-note remaining "
                        f"({cn_remaining}) and target remaining "
                        f"({target_remaining}). Use {max_apply} "
                        f"or less."
                    )

            # Sub-quantum amounts ("0.001" on a 0.01-quantum
            # account) would produce a no-op netting transaction
            # that reports success. Same guard shape as pay_invoice.
            quantum_pre = _commodity_quantum(post_acct.commodity)
            # Finer than the currency's unit is a typo; it was
            # rounded without a word (MM-11).
            error = _money_precision_error(
                apply_amount, post_acct.commodity, "Apply amount",
            )
            if error:
                raise error
            apply_amount = apply_amount.quantize(quantum_pre)
            if apply_amount == 0:
                raise ValueError(
                    f"Apply amount quantizes to zero in "
                    f"{post_acct.commodity.mnemonic} "
                    f"(quantum={quantum_pre}). Pass an amount "
                    f"at or above the account's smallest "
                    f"divisible unit."
                )

            # Each lot moves toward zero: the link split's sign is the
            # opposite of the lot's balance (gncOwnerCreateLotLink
            # offsets the two balances). The signs used to be fixed
            # by side (customer: +apply on the credit note, −apply on
            # the target), which is right only while the credit note
            # holds the credit; a credit note whose lines net to a
            # charge, applied to an overpaid invoice, pushed both lots
            # further from zero and reported "applied" (scoped review
            # 2026-10-06, BM-1). The same-sign refusal above (C15)
            # guarantees the two signs differ, so the values still
            # sum to zero.
            cn_balance = self._lot_amount(cn_lot)
            target_balance = self._lot_amount(target_lot)
            cn_split_value = -apply_amount if cn_balance > 0 else apply_amount
            target_split_value = (
                -apply_amount if target_balance > 0 else apply_amount
            )

            # Quantize to the post-account's commodity.
            quantum = _commodity_quantum(post_acct.commodity)
            cn_split_value = cn_split_value.quantize(quantum)
            target_split_value = target_split_value.quantize(quantum)

            # gncOwnerCreateLotLink, shape for shape (gncOwner.c):
            # a TXN_TYPE_LINK transaction described by the owner's
            # name, dated at the later of the two lots' latest
            # splits, with one "Lot Link" split per lot whose memo
            # names both documents — or, when either lot already
            # carries a lot-link transaction, that transaction
            # extended. The caller's ``apply_date`` must agree with
            # GnuCash's date or the call is refused naming both;
            # desktop has no date to type here at all.
            link_date = self._lot_link_date(cn_lot, target_lot)
            if apply_date is not None and parsed_date != link_date:
                raise ValueError(
                    f"apply_date {parsed_date.isoformat()} disagrees with "
                    f"the date GnuCash gives a lot link — the later of "
                    f"the two documents' latest activity, "
                    f"{link_date.isoformat()}. Omit apply_date."
                )
            owner_name = self._end_owner_name(book, cn)
            txn = self._lot_link_transaction(cn_lot, target_lot)
            if txn is None:
                cn_split = _new_split(
                    post_acct, cn_split_value, cn_split_value,
                    post_acct.commodity, memo="", action="Lot Link",
                )
                target_split = _new_split(
                    post_acct, target_split_value, target_split_value,
                    post_acct.commodity, memo="", action="Lot Link",
                )
                txn = piecash.Transaction(
                    currency=post_acct.commodity,
                    description=owner_name,
                    post_date=link_date,
                    num="",
                    splits=[cn_split, target_split],
                )
            else:
                # One split per lot in a link (BS-4; see _merge_into_link).
                cn_split = self._merge_into_link(txn, cn_lot, post_acct, cn_split_value)
                target_split = self._merge_into_link(
                    txn, target_lot, post_acct, target_split_value,
                )
                if link_date > txn.post_date:
                    txn.post_date = link_date

            # Assign splits to the respective lots — this is what
            # tells GnuCash the lots are being settled.
            _lot_cache_flag(cn_lot)
            _lot_cache_flag(target_lot)
            cn_split.lot = cn_lot
            target_split.lot = target_lot

            book.flush()

            txn["trans-txn-type"] = "L"
            self._set_lot_link_memo(txn)
            self._drop_date_posted_slot(book, txn)

            new_cn_remaining = abs(
                self._calculate_lot_balance(cn_lot)
            )
            new_target_remaining = abs(
                self._calculate_lot_balance(target_lot)
            )
            # Desktop's shape: the closed flag is left for GnuCash to
            # recompute (gnc_lot_is_closed on -1), never stored.
            cn_lot.is_closed = _LOT_CLOSED_UNKNOWN
            target_lot.is_closed = _LOT_CLOSED_UNKNOWN

            book.save()

            # Quantize response amounts to the post-account
            # commodity — "$100.00", not "$100".
            result = {
                "credit_note_id": credit_note_id,
                "applies_to_invoice_id": applies_to_invoice_id,
                "amount_applied": str(apply_amount.quantize(quantum)),
                "credit_note_remaining": str(
                    new_cn_remaining.quantize(quantum)
                ),
                "target_remaining": str(
                    new_target_remaining.quantize(quantum)
                ),
                # Short prefix — see post_invoice.
                "transaction_guid": _unique_prefix(
                    txn.guid,
                    self._transaction_prefix_map(book).keys(),
                ),
                # The date the link transaction carries — GnuCash's,
                # the later of the two documents' latest activity —
                # not today's.
                "apply_date": str(link_date),
                "status": "applied",
            }
            closed = self._read_only_period_note(
                book, [link_date], "",
                dialog="Process Payment dialog",
            )
            if closed:
                result["read_only_period"] = closed
            # The stored applies-to link is provenance, not a
            # constraint — netting against whatever's open next is
            # the normal flow. When the applied target diverges
            # from the link, say so in the moment (and in the
            # audit log) rather than leaving it discoverable later.
            linked = self._resolve_applies_to(book, cn)
            if linked and linked["id"] != target.id:
                result["note"] = (
                    f"applied to {target.id} (credit note "
                    f"references {linked['id']})"
                )
            result.update(shapes)
            return result

    # ── Delete paths ──────────────────────────────────────────────

    def delete_invoice(self, invoice_id: str) -> dict:
        """Delete an unposted customer invoice.

        Automatically removes associated entries. Posted invoices cannot
        be deleted — void them or issue a credit note instead.

        Args:
            invoice_id: Invoice ID (e.g., '000001' or 'INV-2026-001').

        Returns:
            Dict with id, guid, entries_deleted, status.

        Raises:
            ValueError: If invoice not found or is posted.
        """
        return self._delete_invoice_or_bill(invoice_id, owner_type=2)

    def delete_bill(self, bill_id: str) -> dict:
        """Delete an unposted vendor bill.

        Automatically removes associated entries. Posted bills cannot
        be deleted — void them or issue a credit note instead.

        Args:
            bill_id: Bill ID (e.g., '000001' or 'BILL-2026-001').

        Returns:
            Dict with id, guid, entries_deleted, status.

        Raises:
            ValueError: If bill not found or is posted.
        """
        return self._delete_invoice_or_bill(bill_id, owner_type=4)

    def delete_voucher(self, voucher_id: str) -> dict:
        """Delete an unposted employee expense voucher.

        Automatically removes associated entries. Posted vouchers
        cannot be deleted — unpost first via ``unpost_document``,
        then delete.

        Args:
            voucher_id: Voucher ID (e.g., '000001').

        Returns:
            Dict with id, guid, entries_deleted, status.

        Raises:
            ValueError: If voucher not found or is posted.
        """
        return self._delete_invoice_or_bill(voucher_id, owner_type=5)

    def _delete_invoice_or_bill(self, doc_id: str, owner_type: int) -> dict:
        """Shared implementation for delete_invoice / delete_bill /
        delete_voucher.

        owner_type 2 (invoice) uses the ``invoice`` entry FK; 4
        (bill) and 5 (voucher) both use the ``bill`` entry FK —
        GnuCash's schema collapses bill-side semantics into one
        column group.
        """
        from sqlalchemy import func, select
        from piecash.business.invoice import Entry, Invoice

        from gnucash_mcp.book._base import _verify_delete

        _TYPE_LABELS = {2: "Invoice", 4: "Bill", 5: "Voucher"}
        type_label = _TYPE_LABELS[owner_type]
        # Bills (4) and vouchers (5) both write to the ``bill`` FK
        # column on entries — see ``_add_entry`` is_bill_side.
        entry_fk = "invoice" if owner_type == 2 else "bill"
        entry_fk_col = getattr(Entry.__table__.c, entry_fk)

        with self.open(readonly=False) as book:
            # Every pre-1.5 shape in the book converts on this write
            # (nothing posted) — see _upgrade_book_shapes.
            shapes = self._upgrade_book_shapes(book)
            inv = self._find_invoice(book, doc_id, owner_type=owner_type)
            if not inv:
                raise ValueError(f"{type_label} not found: {doc_id}")

            if _is_invoice_posted(inv):
                raise ValueError(
                    f"Cannot delete posted {type_label.lower()} '{doc_id}'. "
                    f"Unpost it first (unpost_document), or issue a "
                    f"credit note (create_document with "
                    f"document_type='credit_note') to reverse it."
                )

            inv_guid = inv.guid

            # Count first so the response reports how many entries
            # were removed; then delete via Core.
            entry_count = book.session.execute(
                select(func.count())
                .select_from(Entry.__table__)
                .where(entry_fk_col == inv_guid)
            ).scalar()
            if entry_count:
                # Decrement stored Taxtable.refcount per-table before
                # deleting tax-bearing entries (desktop interop only;
                # our logic uses live SQL counts). Both i_/b_ columns
                # checked defensively.
                from sqlalchemy import text
                tax_refs = book.session.execute(
                    text(
                        "SELECT taxtable_guid, COUNT(*) AS n FROM ("
                        "  SELECT i_taxtable AS taxtable_guid FROM entries "
                        f"  WHERE {entry_fk} = :guid AND i_taxtable IS NOT NULL "
                        "  UNION ALL "
                        "  SELECT b_taxtable AS taxtable_guid FROM entries "
                        f"  WHERE {entry_fk} = :guid AND b_taxtable IS NOT NULL "
                        ") AS refs GROUP BY taxtable_guid"
                    ),
                    {"guid": inv_guid},
                ).fetchall()
                for ref in tax_refs:
                    # Deliberately NOT paired with a _verify_*: the
                    # stored refcount has no in-process consumer
                    # (checks use _compute_taxtable_refcount's live
                    # COUNT), and the clamp at zero makes a miss a
                    # harmless no-op. The write-verification contract
                    # test scans Table.__table__ DML, not raw text() —
                    # this site is deliberately outside its scope.
                    #
                    # The clamp is a CASE, not MAX(0, …): the scalar
                    # two-argument MAX is SQLite-only. PostgreSQL and
                    # MySQL know MAX solely as an aggregate (their
                    # scalar form is GREATEST), so the old statement
                    # was rejected outright on every database book
                    # and no tax-bearing draft could be deleted.
                    book.session.execute(
                        text(
                            "UPDATE taxtables "
                            "SET refcount = CASE "
                            "WHEN refcount - :n < 0 THEN 0 "
                            "ELSE refcount - :n END "
                            "WHERE guid = :guid"
                        ),
                        {"n": int(ref.n), "guid": ref.taxtable_guid},
                    )

                book.session.execute(
                    Entry.__table__.delete().where(entry_fk_col == inv_guid)
                )
                _verify_delete(
                    book.session,
                    Entry.__table__,
                    {entry_fk: inv_guid},
                    f"Entries for {type_label.lower()} '{doc_id}'",
                )

            # gncInvoiceDestroy → gncBillTermDecRef on the document's term.
            from sqlalchemy import text as _sql_text
            term_guid = book.session.execute(
                _sql_text("SELECT terms FROM invoices WHERE guid = :g"),
                {"g": inv_guid},
            ).scalar()
            if term_guid:
                from piecash.business.invoice import Billterm
                bt = book.session.query(Billterm).filter_by(guid=term_guid).first()
                if bt is not None and (bt.refcount or 0) > 0:
                    bt.refcount = bt.refcount - 1
            book.session.execute(
                Invoice.__table__.delete().where(
                    Invoice.__table__.c.guid == inv_guid
                )
            )
            _verify_delete(
                book.session,
                Invoice.__table__,
                {"guid": inv_guid},
                f"{type_label} '{doc_id}'",
            )

            # Slots (credit-note flag, applies-to link, date slots)
            # have no ON DELETE CASCADE on obj_guid — clean up
            # explicitly, same as _delete_business_person.
            # Frames first (the ``gnc-mcp`` applies-to frame, any
            # frame desktop hung on the document): deleting only the
            # document's own rows orphaned their children.
            from piecash.kvp import Slot

            self._strip_guid_slots(
                book, [inv_guid],
                f"delete of {type_label.lower()} '{doc_id}'",
            )
            book.session.execute(
                Slot.__table__.delete().where(
                    Slot.__table__.c.obj_guid == inv_guid
                )
            )
            _verify_delete(
                book.session,
                Slot.__table__,
                {"obj_guid": inv_guid},
                f"Slots for {type_label.lower()} '{doc_id}'",
            )

            book.save()

            return {
                **shapes,
                "id": doc_id,
                "guid": inv_guid,
                "type": type_label.lower(),
                "entries_deleted": entry_count,
                "status": "deleted",
            }

    def _delete_business_person(
        self,
        *,
        entity_id: str,
        entity_label: str,
        find_entity_method: str,
        dependency_check=None,
    ) -> dict:
        """Shared delete path for Customer / Vendor / Employee.

        Runs the caller's ``dependency_check(book, entity_guid)``
        (raises ValueError to block deletion), cleans up the
        ``slots`` table explicitly (business-person rows accumulate
        slots and there's no ON DELETE CASCADE on ``obj_guid``),
        then ORM-deletes the entity.

        Args:
            entity_label: "Customer" / "Vendor" / "Employee" — error
                messages and the response ``type`` key (lowercased).
            find_entity_method: Finder method name on ``self``.
            dependency_check: Optional; None deletes unconditionally.

        Returns:
            ``{id, name, type, status}``
        """
        from piecash.kvp import Slot

        from gnucash_mcp.book._base import _verify_delete

        find_entity = getattr(self, find_entity_method)

        with self.open(readonly=False) as book:
            entity = find_entity(book, entity_id)
            if not entity:
                raise ValueError(f"{entity_label} not found: {entity_id}")

            entity_guid = entity.guid
            entity_name = entity.name

            if dependency_check is not None:
                dependency_check(book, entity_guid)

            # Frames first, the way gnc_sql_slots_delete walks them:
            # desktop hangs ``payment/last_acct`` (a GUID) off a
            # ``payment`` frame on customers and vendors, and deleting
            # only the owner's own rows left the frame's children
            # behind as orphans.
            self._strip_guid_slots(
                book, [entity_guid],
                f"delete of {entity_label.lower()} '{entity_id}'",
                objects=[entity],
            )
            book.session.execute(
                Slot.__table__.delete().where(
                    Slot.__table__.c.obj_guid == entity_guid
                )
            )
            _verify_delete(
                book.session,
                Slot.__table__,
                {"obj_guid": entity_guid},
                f"Slots for {entity_label.lower()} '{entity_id}'",
            )

            book.session.delete(entity)
            book.save()

            # ``guid`` omitted from delete responses too.
            return {
                "id": entity_id,
                "name": entity_name,
                "type": entity_label.lower(),
                "status": "deleted",
            }

    @staticmethod
    def _invoice_dependency_check(
        entity_label: str, owner_type: int, doc_label: str,
    ):
        """Build a dependency_check callback for business-person
        delete: raises ValueError (posted/unposted-specific wording)
        if any Invoice rows match the owner_type.
        """
        from piecash.business.invoice import Invoice, Job

        def check(book, entity_guid):
            # Job-aware: a job-attached document's owner_guid names
            # the Job, so a direct owner_guid match missed it and
            # delete_customer succeeded with POSTED invoices on the
            # books — leaving an owner that resolved to nothing
            # forever (whole-tree review, 1g).
            invoices = book.session.query(Invoice).filter(
                BusinessMixin._document_owner_clause(
                    book, owner_type=owner_type, owner_guid=entity_guid,
                )
            ).all()
            # Every blocker in ONE refusal. Raising on the first
            # match masked the rest — a customer with a posted
            # job-attached invoice AND the job was told only about
            # the invoice, voided it, and hit the job guard on the
            # retry (bookkeeper, PR #172).
            label = entity_label.lower()
            blockers: list[str] = []
            remedies: list[str] = []
            posted = [i for i in invoices if _is_invoice_posted(i)]
            unposted = [i for i in invoices if not _is_invoice_posted(i)]
            if posted:
                blockers.append(
                    f"posted {doc_label}: "
                    + ", ".join(i.id for i in posted)
                )
                # Credit notes are customer/vendor instruments; an
                # employee's only remedy is the void.
                credit = (
                    " or issue credit notes" if owner_type in (2, 4)
                    else ""
                )
                remedies.append(f"Void the {doc_label}{credit} first.")
            if unposted:
                blockers.append(
                    f"{doc_label}: " + ", ".join(i.id for i in unposted)
                )
                remedies.append(f"Delete the {doc_label} first.")
            # The party's jobs reference it by GUID too; deleting
            # underneath them leaves list_jobs / get_job_report
            # rendering "?" for the owner with no way to repair it.
            if owner_type in (2, 4):
                jobs = book.session.query(Job).filter(
                    Job.owner_guid == entity_guid,
                    Job.owner_type == owner_type,
                ).all()
                if jobs:
                    blockers.append(
                        "jobs: " + ", ".join(j.id for j in jobs)
                    )
                    remedies.append(
                        f"Delete the jobs first (delete_job), or "
                        f"retire the {label} with active=false."
                    )
            held = BusinessMixin._lots_held_for(book, entity_guid)
            if held:
                blockers.append(
                    f"{held} unapplied payment"
                    f"{'' if held == 1 else 's'} on the books"
                )
                remedies.append(
                    f"Settle a document from "
                    f"{'it' if held == 1 else 'them'} (pay_document "
                    f"from_prepayment=true), or retire the {label} "
                    f"with active=false."
                )
            if blockers:
                raise ValueError(
                    f"Cannot delete {label} with "
                    + "; ".join(blockers) + ". " + " ".join(remedies)
                )

        return check

    def delete_customer(self, customer_id: str) -> dict:
        """Delete a customer with no invoices.

        Customers with any invoices (posted or unposted) cannot be deleted.
        Delete the invoices first, or void posted ones.

        Args:
            customer_id: Customer ID (e.g., '000001').

        Returns:
            Dict with id, name, type, status.

        Raises:
            ValueError: If customer not found or has invoices.
        """
        return self._delete_business_person(
            entity_id=customer_id,
            entity_label="Customer",
            find_entity_method="_find_customer",
            dependency_check=self._invoice_dependency_check(
                entity_label="Customer",
                owner_type=2,
                doc_label="invoices",
            ),
        )

    def delete_vendor(self, vendor_id: str) -> dict:
        """Delete a vendor with no bills.

        Vendors with any bills (posted or unposted) cannot be deleted.
        Delete the bills first, or void posted ones.

        Args:
            vendor_id: Vendor ID (e.g., '000001').

        Returns:
            Dict with id, name, type, status.

        Raises:
            ValueError: If vendor not found or has bills.
        """
        return self._delete_business_person(
            entity_id=vendor_id,
            entity_label="Vendor",
            find_entity_method="_find_vendor",
            dependency_check=self._invoice_dependency_check(
                entity_label="Vendor",
                owner_type=4,
                doc_label="bills",
            ),
        )

    def delete_employee(self, employee_id: str) -> dict:
        """Delete an employee with no expense vouchers.

        Employees with any vouchers (posted or unposted) cannot be
        deleted — the same guard customers and vendors have had since
        their documents existed. Vouchers arrived in v1.3 and the
        guard did not follow until the whole-tree review (2026-09-04):
        an employee could be deleted from under a posted voucher.

        Args:
            employee_id: Employee ID (e.g., '000001').

        Returns:
            Dict with id, name, type, status.

        Raises:
            ValueError: If employee not found or has vouchers.
        """
        return self._delete_business_person(
            entity_id=employee_id,
            entity_label="Employee",
            find_entity_method="_find_employee",
            dependency_check=self._invoice_dependency_check(
                entity_label="Employee",
                owner_type=5,
                doc_label="vouchers",
            ),
        )

    # ── Job CRUD ─────────────────────────────────────────────────
    #
    # Jobs are a customer/vendor-level grouping over invoices or
    # bills. Three things make them simpler than the other
    # business entities we've built:
    #
    # 1. The ``piecash.Job(name, owner, reference, active)``
    #    constructor is OPEN — unlike Invoice / Customer / Vendor
    #    / Employee, which we wrestled into raw SQL inserts. We
    #    use the ORM directly here.
    # 2. The constructor auto-assigns the 6-digit ID via
    #    ``on_book_add`` calling ``_assign_id`` (advances
    #    ``counter_job``). No manual counter handling.
    # 3. Jobs have no posted state — only ``active`` (1) /
    #    ``inactive`` (0). No post / unpost / pay tools. The
    #    financial lifecycle remains on the linked invoices.
    #
    # Employee jobs are deliberately not supported — piecash's
    # ``PersonType`` map only has ``Customer: 2`` and
    # ``Vendor: 4``; passing an Employee to ``Job()`` would
    # raise ``KeyError``. Same desktop-parity principle as
    # credit notes (no GnuCash UI for them).

    def create_job(
        self,
        owner_id: str,
        owner_type: str,
        name: str,
        reference: str = "",
    ) -> dict:
        """Create a job for a customer or vendor.

        A job groups documents from one counterparty under a
        project-level container — organizational only, no posted
        state. Employees are not supported (see the Job CRUD
        section header).

        Args:
            owner_id: Customer or vendor ID (e.g., '000001').
            owner_type: 'customer' or 'vendor'.
            name: Human-readable job name (e.g., 'API Rewrite').
            reference: Optional reference string (PO number, etc.).

        Raises:
            ValueError: invalid/employee owner_type, or owner not
                found.
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        from piecash.business.invoice import Job

        int_owner_type = self._parse_owner_type(owner_type)
        if int_owner_type == 5:
            raise ValueError(
                "Jobs are not supported for employees. GnuCash "
                "desktop has no UI for employee jobs (piecash's "
                "PersonType map has only Customer and Vendor), "
                "so creating one here would produce a document "
                "desktop users can't view or edit. Job-track "
                "employee work via vouchers' notes field instead."
            )
        if int_owner_type not in (2, 4):
            raise ValueError(
                f"Jobs require owner_type 'customer' or 'vendor', "
                f"got {owner_type!r}."
            )

        find_owner = (
            self._find_customer
            if int_owner_type == 2
            else self._find_vendor
        )
        with self.open(readonly=False) as book:
            self._repair_double_counters(book)
            owner = find_owner(book, owner_id)
            if not owner:
                label = (
                    "Customer" if int_owner_type == 2 else "Vendor"
                )
                raise ValueError(f"{label} not found: {owner_id}")

            # The Job constructor handles owner_type/owner_guid and
            # auto-id (advances counter_job); piecash adds it to the
            # book via the owner relationship — no session.add needed.
            job = Job(
                name=name,
                owner=owner,
                reference=reference,
                active=1,
            )
            # piecash issued six digits; the book's own format wins.
            job.id = self._counter_id(book, "counter_job", book.counter_job)

            book.save()

            # Row-landed check, consistent with the module's
            # raw-SQL verification posture.
            from gnucash_mcp.book._base import _verify_write
            _verify_write(
                book.session, Job.__table__, job.guid,
                f"Job '{name}'",
            )

            # ``guid`` omitted — jobs addressed by ``id``.
            return {
                "id": job.id,
                "name": name,
                "reference": reference,
                "active": True,
                "party_type": owner_type,
                "owner_name": owner.name,
                "status": "created",
            }

    def list_jobs(
        self,
        owner_type: str | None = None,
        owner_id: str | None = None,
        active_only: bool = True,
        compact: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict | str:
        """List jobs, optionally filtered by owner_type and/or
        owner_id.

        Leads with a ``Showing X-Y of Z jobs`` indicator; page with
        ``offset``.

        Args:
            owner_type: 'customer' or 'vendor'; omit for all.
            owner_id: Requires owner_type (customer and vendor IDs
                share a sequence space).
            active_only: If True (default), exclude inactive jobs.
            compact: One line per job (default) or verbose envelope.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return.
        """
        from piecash.business.invoice import Job

        int_owner_type = (
            self._parse_owner_type(owner_type) if owner_type else None
        )
        if int_owner_type == 5:
            # Surface the no-employee-jobs constraint at the filter
            # boundary too, rather than silently returning [].
            raise ValueError(
                "Jobs are not supported for employees; "
                "owner_type='employee' has no jobs to list."
            )

        if owner_id and not owner_type:
            raise ValueError(
                "owner_id requires party_type to be set — "
                "customer and vendor IDs share a sequence space, "
                "so disambiguation is required."
            )

        with self.open() as book:
            query = book.session.query(Job)
            if int_owner_type is not None:
                query = query.filter(Job.owner_type == int_owner_type)
            if active_only:
                query = query.filter(Job.active == 1)
            if owner_id:
                find_owner = (
                    self._find_customer
                    if int_owner_type == 2
                    else self._find_vendor
                )
                owner = find_owner(book, owner_id)
                if not owner:
                    label = (
                        "Customer" if int_owner_type == 2
                        else "Vendor"
                    )
                    raise ValueError(
                        f"{label} not found: {owner_id}"
                    )
                query = query.filter(Job.owner_guid == owner.guid)

            jobs = sorted(query.all(), key=lambda j: j.id)

            page, indicator = _paginate(
                jobs, offset=offset, limit=limit, entity_name="jobs",
            )
            if compact:
                lines = [indicator]
                for job in page:
                    owner = self._find_invoice_owner_by_guid(
                        book, job.owner_type, job.owner_guid,
                    )
                    lines.append(
                        self._job_to_compact_line(
                            job, owner_name=(
                                owner.name if owner else None
                            ),
                        )
                    )
                return "\n".join(lines)

            results = []
            for job in page:
                owner = self._find_invoice_owner_by_guid(
                    book, job.owner_type, job.owner_guid,
                )
                results.append(
                    self._job_to_dict(
                        job,
                        owner_name=owner.name if owner else None,
                    )
                )
            return {
                "showing": indicator,
                "total": len(jobs),
                "offset": offset,
                "count": len(page),
                "jobs": results,
            }

    def get_job(self, job_id: str) -> dict:
        """Get a job's details by ID.

        Returns:
            Dict with guid, id, name, reference, active,
            owner_type, owner_name, plus a ``linked_invoices``
            summary (count + IDs) so the caller can see what's
            attached without a separate ``list_invoices`` call.

        Raises:
            ValueError: If job not found.
        """
        from piecash.business.invoice import Invoice, Job
        with self.open() as book:
            job = self._find_job(book, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")
            owner = self._find_invoice_owner_by_guid(
                book, job.owner_type, job.owner_guid,
            )
            result = self._job_to_dict(
                job, owner_name=owner.name if owner else None,
            )
            # owner_type=3 + owner_guid=job.guid is the polymorphic
            # link. Sorted by ID for stable output.
            linked = book.session.query(Invoice).filter(
                Invoice.owner_type == 3,
                Invoice.owner_guid == job.guid,
            ).order_by(Invoice.id).all()
            result["linked_invoices"] = {
                "count": len(linked),
                "ids": [inv.id for inv in linked],
            }
            return result

    def update_job(
        self,
        job_id: str,
        name: str | None = None,
        reference: str | None = None,
        active: bool | None = None,
    ) -> dict:
        """Update a job's name, reference, or active state.

        Any subset of fields; unspecified fields unchanged.
        Diff-style response (changed fields only), same convention
        as ``update_account``.

        Raises:
            ValueError: If job not found or no fields supplied.
        """
        # Every free-text argument through the one text gate (scoped
        # review 2026-10-05, I-4): no control characters, GnuCash's
        # column width.
        for _field in ("name", "description", "notes", "title", "reference", "fullname", "mnemonic", "memo", "action", "billing_id"):
            _check_text(locals().get(_field), _TEXT_WIDTH, _field)
            if _field in ("name", "title", "reference", "fullname", "mnemonic", "action", "billing_id"):
                _check_one_line(locals().get(_field), _field)
        if name is None and reference is None and active is None:
            raise ValueError(
                "update_job requires at least one of name, "
                "reference, or active."
            )
        with self.open(readonly=False) as book:
            job = self._find_job(book, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")
            # Capture before-state for audit log staging.
            before = {
                "id": job.id,
                "name": job.name,
                "reference": job.reference or "",
                "active": bool(job.active),
            }
            self._stage_audit_before(before)

            changed = {}
            if name is not None and name != job.name:
                job.name = name
                changed["name"] = name
            if reference is not None and reference != (job.reference or ""):
                job.reference = reference
                changed["reference"] = reference
            if active is not None and bool(job.active) != active:
                job.active = _gnc_bool(active)
                changed["active"] = active

            book.save()

            # ``guid`` omitted from update responses.
            return {
                "id": job.id,
                "status": "updated",
                **changed,
            }

    def delete_job(self, job_id: str, force: bool = False) -> dict:
        """Delete a job.

        Refuses by default when documents are linked. ``force=True``
        re-parents every linked invoice back to the underlying
        customer/vendor (rewriting owner_type/owner_guid) before
        deleting, preserving invoice history.

        Returns:
            Dict with id, name, reparented_count, status.

        Raises:
            ValueError: not found, or linked documents without force.
        """
        from piecash.business.invoice import Invoice, Job
        with self.open(readonly=False) as book:
            job = self._find_job(book, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")
            job_name = job.name
            job_guid = job.guid
            underlying_owner_type = job.owner_type
            underlying_owner_guid = job.owner_guid

            linked = book.session.query(Invoice).filter(
                Invoice.owner_type == 3,
                Invoice.owner_guid == job.guid,
            ).all()

            # A lot left behind by unposting one of the job's paid
            # documents is attached to the JOB (gncInvoiceUnpost
            # attaches the document's own owner).
            held = self._lots_held_for(book, job.guid)
            if held:
                raise ValueError(
                    f"Job '{job_id}' has {held} unapplied payment"
                    f"{'' if held == 1 else 's'} on the books (kept "
                    f"when one of its documents was unposted). Settle "
                    f"a document from "
                    f"{'it' if held == 1 else 'them'} first "
                    f"(pay_document from_prepayment=true), or retire "
                    f"the job with active=false."
                )

            reparented_count = 0
            if linked:
                if not force:
                    raise ValueError(
                        f"Job '{job_id}' has {len(linked)} linked "
                        f"invoice(s)/bill(s). Pass force=True to "
                        f"re-parent them back to the underlying "
                        f"customer/vendor before deleting the "
                        f"job, or unlink/delete the documents "
                        f"first."
                    )
                # Re-parent each linked invoice to the job's
                # underlying owner — history preserved, indirection
                # removed.
                for inv in linked:
                    inv.owner_type = underlying_owner_type
                    inv.owner_guid = underlying_owner_guid
                    reparented_count += 1

            book.session.delete(job)
            book.save()

            from gnucash_mcp.book._base import _verify_delete
            _verify_delete(
                book.session, Job.__table__, {"guid": job_guid},
                f"Job '{job_id}'",
            )

            # ``guid`` omitted from delete response.
            return {
                "id": job_id,
                "name": job_name,
                "reparented_count": reparented_count,
                "status": "deleted",
            }

    # ── Reporting ────────────────────────────────────────────────

    def get_outstanding_invoices(
        self,
        owner_type: str | None = None,
        customer_id: str | None = None,
        vendor_id: str | None = None,
        compact: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict | str:
        """Get all posted invoices/bills with outstanding balances.

        Leads with a ``Showing X-Y of Z invoices (date range)``
        indicator, most-overdue first; page with ``offset``.

        Args:
            owner_type: 'customer' or 'vendor'; omit for all.
            customer_id: Filter by specific customer ID.
            vendor_id: Filter by specific vendor ID.
            compact: One line per doc with action columns (due
                date, days past due, (BILL)/(CN) tags),
                most-overdue first. Verbose returns the envelope
                with the full original_amount / amount_paid /
                amount_due breakdown per doc.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return.
        """
        from piecash.business.invoice import Invoice

        today = date.today()
        ot = self._parse_owner_type(owner_type)

        with self.open() as book:
            query = book.session.query(Invoice).filter(
                Invoice.date_posted.isnot(None)
            )

            # Every owner filter is job-aware via the chokepoint —
            # a plain owner_type / owner_guid match dropped every
            # job-attached document from the collections list
            # (whole-tree review, 1e).
            if ot is not None:
                query = query.filter(
                    self._document_owner_clause(book, owner_type=ot)
                )

            if customer_id:
                customer = self._find_customer(book, customer_id)
                if not customer:
                    raise ValueError(
                        f"Customer not found: {customer_id}"
                    )
                query = query.filter(
                    self._document_owner_clause(
                        book, owner_type=2, owner_guid=customer.guid,
                    )
                )

            if vendor_id:
                vendor = self._find_vendor(book, vendor_id)
                if not vendor:
                    raise ValueError(
                        f"Vendor not found: {vendor_id}"
                    )
                query = query.filter(
                    self._document_owner_clause(
                        book, owner_type=4, owner_guid=vendor.guid,
                    )
                )

            invoices = query.order_by(
                Invoice.date_posted.desc()
            ).all()

            results = []
            for inv in invoices:
                # One Job query feeds both the job annotation and
                # the effective side (which drives the lot-balance
                # direction below).
                is_credit_note = self._get_is_credit_note(inv)
                effective_ot, job_for_inv = (
                    self._resolve_owner_type_and_job(book, inv)
                )
                job_id_field = (
                    job_for_inv.id if job_for_inv else None
                )
                is_bill = self._is_bill_side(effective_ot)

                settlement = self._document_settlement(
                    book, inv, is_bill=is_bill,
                    is_credit_note=is_credit_note,
                )
                # Unposted, lot missing, or settled: not outstanding.
                if settlement is None or settlement["balance"] == Decimal(0):
                    continue
                post_acct = settlement["post_account"]
                lot_obj = settlement["lot"]
                balance = settlement["balance"]
                amount_due = settlement["amount_due"]
                overpaid = settlement["overpaid"]
                grand_total = settlement["grand_total"]
                amount_paid = settlement["amount_paid"]

                # Polymorphic owner dispatch — the direct finders
                # return None on job-attached invoices (owner_guid
                # points at a Job).
                owner = self._find_invoice_owner_by_guid(
                    book, inv.owner_type, inv.owner_guid,
                )
                owner_name = owner.name if owner else None

                posted_dt = _safe_invoice_date(inv, "date_posted")
                # Same three-step due-date chain as the warnings
                # collector. No aging clock on credit notes (nothing
                # past due about money the business owes) or
                # overpaid docs (nothing left to collect).
                due_date = self._resolve_invoice_due_date(book, inv)
                days_past_due = (
                    (today - due_date).days
                    if due_date is not None
                    and not is_credit_note
                    and not overpaid
                    and amount_due > 0
                    else None
                )
                currency = (
                    inv.currency.mnemonic if inv.currency else None
                )
                # type agrees with get_document / delete / unpost:
                # credit notes are their own type everywhere
                # (battery bug 6 — verbose mode here was the one
                # surface still tagging them by owner type). The
                # redundant is_credit_note key stays for callers
                # already keyed on it. No due_date either — credit
                # is available, not owed by a date.
                row = {
                    "id": inv.id,
                    "type": (
                        "credit_note" if is_credit_note
                        else self._OWNER_TYPE_TO_RESPONSE_TYPE.get(
                            effective_ot, "invoice"
                        )
                    ),
                    "is_credit_note": is_credit_note,
                    "owner_name": owner_name,
                    "currency": currency,
                    "date_posted": (
                        str(posted_dt.date()) if posted_dt else None
                    ),
                    "due_date": (
                        str(due_date)
                        if due_date is not None and not is_credit_note
                        else None
                    ),
                    "days_past_due": days_past_due,
                    "original_amount": str(grand_total),
                    "amount_paid": str(amount_paid),
                    "amount_due": str(amount_due),
                    "job_id": job_id_field,
                }
                if overpaid:
                    row["overpaid"] = True
                results.append(row)

            # Most overdue first — urgent receivables at the top.
            results.sort(
                key=lambda r: -(r["days_past_due"] or 0),
            )

            # What parties have paid that no document has absorbed —
            # the other half of "what is outstanding". Without it a
            # customer who prepaid reads as owing the whole invoice
            # (adversarial review 2026-09-30, C50).
            wanted_side = (
                None if ot is None else self._is_bill_side(ot)
            )
            wanted_owner = (
                customer.guid if customer_id
                else vendor.guid if vendor_id else None
            )
            unapplied = [
                {
                    "party_type": u["owner_type"],
                    "party_id": u["owner_id"],
                    "party_name": u["owner_name"],
                    "account": u["account"].fullname,
                    "currency": u["currency"],
                    "amount": str(u["amount"]),
                    "since": u["since"].isoformat() if u["since"] else None,
                }
                for u in self._unapplied_payments(book)
                if (
                    wanted_side is None
                    or self._is_bill_side(u["owner"][0]) == wanted_side
                )
                and (wanted_owner is None or u["owner"][1] == wanted_owner)
            ]

            page, indicator = _paginate(
                results,
                offset=offset,
                limit=limit,
                entity_name="documents",
                date_key=lambda r: r["date_posted"],
            )
            if compact:
                body = _format_outstanding_invoices_compact(page)
                text_out = f"{indicator}\n{body}" if body else indicator
                if unapplied:
                    lines = [
                        "Unapplied payments (settle a document from one "
                        "with pay_document from_prepayment=true):"
                    ]
                    for u in unapplied:
                        lines.append("\t".join([
                            _tsv_cell(u["party_name"] or ""),
                            f"{u['currency']} {u['amount']}",
                            f"since {u['since']}",
                            _one_line(u["account"]),
                        ]))
                    text_out += "\n" + "\n".join(lines)
                return text_out
            envelope = {
                "showing": indicator,
                "total": len(results),
                "offset": offset,
                "count": len(page),
                "invoices": page,
            }
            if unapplied:
                envelope["unapplied_payments"] = unapplied
            return envelope

    def get_job_report(self, job_id: str) -> dict:
        """Per-job summary: billed / paid / outstanding totals
        across all linked invoices, plus the per-invoice breakdown.

        **Currency**: a job's invoices can span currencies, so
        totals come back as ``totals_by_currency`` — ``{ccy:
        {billed, paid, outstanding}}`` — even for single-currency
        jobs (a consistent shape beats branching on cardinality).

        **Posted vs unposted**: both included. Posted invoices use
        their lot balance; drafts contribute face value as billed
        and outstanding with paid=0 — a job's pipeline includes
        drafts.

        Returns:
            ``{job_id, job_name, owner_type, owner_name,
            linked_invoices_count, posted_count, open_count,
            totals_by_currency, invoices}``.

        Raises:
            ValueError: If job not found.
        """
        from piecash.business.invoice import Invoice
        with self.open() as book:
            job = self._find_job(book, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")
            owner = self._find_invoice_owner_by_guid(
                book, job.owner_type, job.owner_guid,
            )
            owner_name = owner.name if owner else None
            owner_type = (
                "customer" if job.owner_type == 2 else "vendor"
            )
            # Lot-balance direction follows the job's side; credit
            # notes flip per-invoice below.
            job_is_bill = self._is_bill_side(job.owner_type)

            invoices = book.session.query(Invoice).filter(
                Invoice.owner_type == 3,
                Invoice.owner_guid == job.guid,
            ).order_by(Invoice.date_opened).all()

            totals_by_currency: dict[str, dict[str, Decimal]] = {}
            invoice_rows = []
            posted_count = 0
            open_count = 0

            for inv in invoices:
                ccy = inv.currency.mnemonic if inv.currency else "?"
                # Posted: billed / paid / outstanding straight off
                # the settlement chokepoint (billed is the POSTED
                # amount; outstanding is direction-normalized, never
                # abs()'d, so an overpaid invoice keeps ``paid``
                # honest). This loop used to carry its own copy of
                # the lot arithmetic, measured from the entries.
                settlement = self._document_settlement(
                    book, inv, is_bill=job_is_bill,
                )
                if settlement is not None:
                    billed = settlement["grand_total"]
                    outstanding = settlement["amount_due"]
                    paid = settlement["amount_paid"]
                else:
                    # A draft — or a posted document whose lot is
                    # missing: fully owed rather than a crash. Face
                    # value falls back to 0 on entry-load failure
                    # rather than aborting the whole report.
                    try:
                        billed = self._get_invoice_entries_and_total(
                            book, inv,
                        )["grand_total"]
                    except (ValueError, AttributeError):
                        billed = Decimal("0")
                    outstanding = billed
                    paid = Decimal("0")

                if _is_invoice_posted(inv):
                    posted_count += 1
                    status = "posted"
                else:
                    open_count += 1
                    status = "open"

                posted_dt = _safe_invoice_date(inv, "date_posted")
                opened_dt = _safe_invoice_date(inv, "date_opened")
                invoice_rows.append({
                    "id": inv.id,
                    "status": status,
                    "currency": ccy,
                    "billed": str(billed),
                    "paid": str(paid),
                    "outstanding": str(outstanding),
                    "date_opened": (
                        str(opened_dt.date()) if opened_dt else None
                    ),
                    "date_posted": (
                        str(posted_dt.date()) if posted_dt else None
                    ),
                })

                bucket = totals_by_currency.setdefault(ccy, {
                    "billed": Decimal("0"),
                    "paid": Decimal("0"),
                    "outstanding": Decimal("0"),
                })
                bucket["billed"] += billed
                bucket["paid"] += paid
                bucket["outstanding"] += outstanding

            # Stringify Decimal totals for JSON-friendly output.
            return {
                "job_id": job.id,
                "job_name": job.name,
                "party_type": owner_type,
                "owner_name": owner_name,
                "linked_invoices_count": len(invoices),
                "posted_count": posted_count,
                "open_count": open_count,
                "totals_by_currency": {
                    ccy: {k: str(v) for k, v in bucket.items()}
                    for ccy, bucket in totals_by_currency.items()
                },
                "invoices": invoice_rows,
            }

    def _posting_split_in_default(
        self, book, split, default_currency,
    ) -> tuple[Decimal, bool]:
        """Value one posting/payment split in the book's default
        currency, trusting the ledger.

        A split stores ``quantity`` in its account's commodity and
        ``value`` in its transaction's currency. Whichever of those
        is the book default IS the base-currency amount — the rate
        was applied when the row was written, so re-deriving it from
        face value is unnecessary and re-deriving it at a *report-time*
        rate is wrong (it drifts with the rate). Only a split whose
        account AND transaction are both non-default has no stored
        base-currency amount; there a live conversion is required, and
        it uses the rate AS OF THE POSTING DATE (what was booked), not
        a report-period rate.

        Returns ``(amount, converted_ok)``; ``converted_ok`` is False
        only when a rate was required and none is on file.
        """
        if split.account.commodity == default_currency:
            return Decimal(str(split.quantity)), True
        txn_currency = split.transaction.currency
        if txn_currency == default_currency:
            return Decimal(str(split.value)), True
        # Both-foreign: no base-currency amount is stored. Convert the
        # transaction-currency value at the posting-date rate.
        rate = self._cross_rate(
            book, txn_currency, default_currency,
            as_of=split.transaction.post_date,
        )
        if rate is None:
            return Decimal(str(split.value)), False
        quantum = _commodity_quantum(default_currency)
        return (
            (Decimal(str(split.value)) * rate).quantize(
                quantum, rounding=ROUND_HALF_UP,
            ),
            True,
        )

    def _bill_amounts_in_default(
        self, book, bill, default_currency,
    ) -> tuple[Decimal, Decimal, Decimal, str | None]:
        """Billed / paid / outstanding for one bill, in the book's
        default currency, read from the posting ledger.

        Sums the posting transaction's contra (non-A/P) splits for
        the billed total and the post-lot balance for outstanding —
        both valued via :meth:`_posting_split_in_default`, so a
        foreign-currency bill posted against a default-currency A/P
        account needs no rate at all: the CNY amounts computed at
        posting time are read straight off the ledger. ``paid`` is
        the difference. This is the same principle as the contra-split
        fix: report what the book contains, not a re-derivation of
        what it should contain.

        Returns ``(billed, paid, outstanding, unconverted_ccy)``.
        ``unconverted_ccy`` is the bill currency's mnemonic when a
        split could not be valued (no rate on file) — None on
        success; the amounts are then in that raw foreign currency
        and the caller routes them to the per-currency bucket.
        """
        converted_ok = True

        # Total billed = magnitude of the contra (non-A/P) side of
        # the posting transaction.
        billed = Decimal(0)
        txn = bill.post_txn
        if txn is not None:
            for s in txn.splits:
                if s.reconcile_state == "v":
                    continue
                if s.account.guid == bill.post_acc_guid:
                    continue
                amt, ok = self._posting_split_in_default(
                    book, s, default_currency,
                )
                converted_ok = converted_ok and ok
                billed += amt
        billed = abs(billed)

        # Outstanding: what the settlement chokepoint says is due, in
        # the document's currency, converted at the POSTING rate.
        # Summing the lot splits' default-currency values mixed a
        # payment's pay-date amount with the posting's, which only
        # tied when the server's own FX split sat beside it; a
        # desktop-paid EUR bill read as 100 outstanding with nothing
        # due (scoped review 2026-10-06, BM-3).
        outstanding = Decimal(0)
        settlement = self._document_settlement(book, bill, is_bill=True)
        if settlement is not None:
            due = abs(settlement["amount_due"])
            if bill.currency != default_currency and due:
                # The posting's own rate; when the posting is entirely
                # in the bill's currency, the price on file for its day.
                rate = (
                    self._rate_from_post_transaction(
                        bill.post_txn, default_currency,
                    ) if bill.post_txn is not None else None
                )
                if rate is None:
                    posted = _safe_invoice_date(bill, "date_posted")
                    as_of = posted.date() if posted is not None else date.today()
                    rate = self._rates_as_of(
                        book, as_of, default_currency,
                    ).get(bill.currency.guid)
                if rate is None:
                    converted_ok = False
                else:
                    due = due * rate
            outstanding = due
        else:
            # No lot to read: the ledger sum, as before.
            post_acct = book.session.query(
                piecash.Account
            ).filter_by(guid=bill.post_acc_guid).first()
            if post_acct:
                for lot in post_acct.lots:
                    if lot.guid != bill.post_lot_guid:
                        continue
                    for s in lot.splits:
                        if s.reconcile_state == "v":
                            continue
                        amt, ok = self._posting_split_in_default(
                            book, s, default_currency,
                        )
                        converted_ok = converted_ok and ok
                        outstanding += amt
                    break
            outstanding = abs(outstanding)

        paid = billed - outstanding
        unconverted = None if converted_ok else bill.currency.mnemonic
        return billed, paid, outstanding, unconverted

    def _grouped_vendor_spending(
        self,
        book,
        *,
        bills,
        start_date: date,
        end_date: date,
        group_by: str,
        default_currency,
    ) -> str:
        """Bucket total-billed per vendor into sub-period columns.

        Each bill lands in its ``date_posted`` sub-period, billed in
        the book default read off the posting ledger (see
        :meth:`_bill_amounts_in_default`). Bills that can't be valued
        (foreign A/P account, no FX rate on file) are excluded from
        the converted totals and surfaced in a trailing warning,
        exactly as the single-period report handles them.
        """
        periods = _enumerate_periods(start_date, end_date, group_by)
        period_labels = [pl for pl, _ in periods]
        label_set = set(period_labels)

        totals: dict[str, dict[str, Decimal]] = {}
        unconverted: dict[str, dict] = {}
        for bill in bills:
            posted = _safe_invoice_date(bill, "date_posted")
            if posted is None:
                continue
            plabel = _period_label(posted.date(), group_by)
            if plabel not in label_set:
                # The caller filters bills to [start, end]; a stray
                # label means that invariant broke upstream. Skip
                # rather than KeyError the period-totals pass below —
                # and leave a trace, matching the sibling guards in
                # reporting.py: a silently dropped bill is a vendor
                # total that's short with nothing to debug.
                debug_logger.warning(
                    f"group_by bill outside enumerated periods: "
                    f"{plabel}"
                )
                continue
            total, _paid, _out, unconv = self._bill_amounts_in_default(
                book, bill, default_currency,
            )

            if unconv is not None:
                u = unconverted.setdefault(
                    unconv,
                    {"total_billed": Decimal(0), "bill_count": 0},
                )
                u["total_billed"] += total
                u["bill_count"] += 1
                continue

            v = self._find_invoice_owner_by_guid(
                book, bill.owner_type, bill.owner_guid,
            )
            v_name = v.name if v else "Unknown"
            bucket = totals.setdefault(v_name, {})
            bucket[plabel] = bucket.get(plabel, Decimal(0)) + total

        row_totals = {
            name: sum(per.values(), Decimal(0))
            for name, per in totals.items()
        }
        # Billed totals are non-negative, so there is no net-negative
        # exclusion here (unlike the category breakdowns).
        displayed_names = sorted(
            row_totals, key=lambda n: row_totals[n], reverse=True,
        )
        period_totals = {pl: Decimal(0) for pl in period_labels}
        for per in totals.values():
            for pl, v in per.items():
                period_totals[pl] += v
        grand_total = sum(row_totals.values(), Decimal(0))

        out = _format_grouped_tsv(
            period_labels=period_labels,
            displayed_names=displayed_names,
            totals=totals,
            row_totals=row_totals,
            period_totals=period_totals,
            grand_total=grand_total,
            excluded=[],
            label="Vendor",
            partial_labels=_partial_period_labels(
                start_date, end_date, group_by,
            ),
            currency=default_currency,
        )
        if unconverted:
            mnem = default_currency.mnemonic
            for ccy, d in unconverted.items():
                out += (
                    f"\n⚠ {d['bill_count']} bill(s) in {ccy} excluded from "
                    f"{mnem} totals — no exchange rate on file "
                    f"(raw {ccy}: billed {d['total_billed']})"
                )
        return out

    def vendor_spending_report(
        self,
        start_date: str,
        end_date: str,
        vendor_id: str | None = None,
        compact: bool = True,
        group_by: str | None = None,
    ) -> dict | str:
        """Get spending breakdown by vendor for a period.

        Analyzes posted vendor bills: total billed, paid, and
        outstanding per vendor in the book's default currency, read
        off the ledger as booked — each amount at the rate applied
        when it was posted or paid, never a report-time rate. A split
        with no default-currency side converts at its own
        transaction's date (``_posting_split_in_default``); a bill
        with no rate on file is left out of the totals and warned.

        Args:
            start_date / end_date: Period bounds (YYYY-MM-DD).
            vendor_id: Optional filter to one vendor.
            compact: Aligned text table with TOTAL row (default),
                or the structured dict.
            group_by: ``None`` (default) for the single-period
                billed/paid/outstanding view; ``"month"`` /
                ``"quarter"`` / ``"year"`` to split the range into
                sub-period columns of **total billed** per vendor and
                return a multi-period TSV table — surfaces per-vendor
                spend trends (a spike at one vendor in one month).
        """
        from piecash.business.invoice import Invoice

        if group_by is not None and group_by not in _GROUP_BY_VALUES:
            raise ValueError(
                f"Invalid group_by '{group_by}'. Must be one of: "
                f"{', '.join(_GROUP_BY_VALUES)}."
            )

        parsed_start = date.fromisoformat(start_date)
        parsed_end = date.fromisoformat(end_date)
        _check_report_range(parsed_start, parsed_end)

        with self.open() as book:
            # Capture default currency for the compact formatter —
            # a hardcoded ``$`` breaks on non-USD books.
            default_currency = self._require_default_currency(book)
            default_currency_mnemonic = default_currency.mnemonic

            # Job-aware (chokepoint): a vendor bill grouped under a
            # job is owner_type=3 and was excluded from spend totals
            # by the direct owner_type match (whole-tree review, 1f).
            vendor_guid = None
            if vendor_id:
                vendor = self._find_vendor(book, vendor_id)
                if not vendor:
                    raise ValueError(
                        f"Vendor not found: {vendor_id}"
                    )
                vendor_guid = vendor.guid
            query = book.session.query(Invoice).filter(
                self._document_owner_clause(
                    book, owner_type=4, owner_guid=vendor_guid,
                ),
                Invoice.date_posted.isnot(None),
            )

            bills = query.all()

            # ``_safe_invoice_date`` returns None for missing or
            # malformed date_posted; those rows drop out.
            filtered_bills = []
            for b in bills:
                posted = _safe_invoice_date(b, "date_posted")
                if posted is None:
                    continue
                if parsed_start <= posted.date() <= parsed_end:
                    filtered_bills.append(b)
            bills = filtered_bills

            if group_by is not None:
                return self._grouped_vendor_spending(
                    book,
                    bills=bills,
                    start_date=parsed_start,
                    end_date=parsed_end,
                    group_by=group_by,
                    default_currency=default_currency,
                )

            vendor_data: dict[str, dict] = {}
            # Bills that can't be valued in the book default (foreign
            # A/P account with no FX rate on file) are EXCLUDED from
            # default-currency totals (folding raw foreign units
            # corrupts the sum); tracked per currency and surfaced
            # as a warning.
            unconverted: dict[str, dict] = {}
            for bill in bills:
                v = self._find_invoice_owner_by_guid(
                    book, bill.owner_type, bill.owner_guid,
                )
                v_name = v.name if v else "Unknown"
                v_id = v.id if v else ""

                if v_name not in vendor_data:
                    vendor_data[v_name] = {
                        "vendor_id": v_id,
                        "vendor_name": v_name,
                        "total_billed": Decimal(0),
                        "total_paid": Decimal(0),
                        "outstanding": Decimal(0),
                        "bill_count": 0,
                    }

                # Billed/paid/outstanding read off the posting ledger
                # in the book default — for a foreign-currency bill
                # against a default-currency A/P account this is the
                # rate-at-posting amount, never today's drifted rate.
                total, paid, outstanding, unconv = (
                    self._bill_amounts_in_default(
                        book, bill, default_currency,
                    )
                )

                if unconv is not None:
                    u = unconverted.setdefault(
                        unconv,
                        {
                            "total_billed": Decimal(0),
                            "total_paid": Decimal(0),
                            "outstanding": Decimal(0),
                            "bill_count": 0,
                        },
                    )
                    u["total_billed"] += total
                    u["total_paid"] += paid
                    u["outstanding"] += outstanding
                    u["bill_count"] += 1
                else:
                    vendor_data[v_name]["total_billed"] += total
                    vendor_data[v_name]["total_paid"] += paid
                    vendor_data[v_name]["outstanding"] += outstanding
                    vendor_data[v_name]["bill_count"] += 1

            vendors_list = []
            grand_billed = Decimal(0)
            grand_paid = Decimal(0)
            grand_outstanding = Decimal(0)

            for vd in vendor_data.values():
                grand_billed += vd["total_billed"]
                grand_paid += vd["total_paid"]
                grand_outstanding += vd["outstanding"]
                vendors_list.append({
                    "vendor_id": vd["vendor_id"],
                    "vendor_name": vd["vendor_name"],
                    "total_billed": str(vd["total_billed"]),
                    "total_paid": str(vd["total_paid"]),
                    "outstanding": str(vd["outstanding"]),
                    "bill_count": vd["bill_count"],
                })

            vendors_list.sort(
                key=lambda x: Decimal(x["total_billed"]),
                reverse=True,
            )

        # Warn (once per currency) about bills excluded from the
        # default-currency totals for lack of a rate, naming the raw
        # amount so the reader knows the magnitude of what's missing.
        warnings = [
            f"{d['bill_count']} bill(s) in {mn} excluded from "
            f"{default_currency_mnemonic} totals — no exchange rate on "
            f"file (raw {mn}: billed {d['total_billed']}, outstanding "
            f"{d['outstanding']})"
            for mn, d in unconverted.items()
        ]

        full = {
            "vendors": vendors_list,
            "totals": {
                "total_billed": str(grand_billed),
                "total_paid": str(grand_paid),
                "outstanding": str(grand_outstanding),
                "vendor_count": len(vendors_list),
                "bill_count": sum(
                    v["bill_count"] for v in vendors_list
                ),
            },
        }
        if unconverted:
            full["unconverted"] = {
                mn: {
                    "total_billed": str(d["total_billed"]),
                    "total_paid": str(d["total_paid"]),
                    "outstanding": str(d["outstanding"]),
                    "bill_count": d["bill_count"],
                }
                for mn, d in unconverted.items()
            }
            full["warnings"] = warnings

        if not compact:
            return full

        out = _format_vendor_spending_compact(
            vendors_list,
            grand_billed=grand_billed,
            grand_paid=grand_paid,
            grand_outstanding=grand_outstanding,
            currency=default_currency_mnemonic,
        )
        if warnings:
            out += "\n" + "\n".join(f"⚠ {w}" for w in warnings)
        return out
