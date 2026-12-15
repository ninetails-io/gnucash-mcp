"""Business tools: customers, vendors, billterms, invoices, bills.

Registered only when the 'business' module is enabled via --modules.
"""

from gnucash_mcp.logging_config import audit_log
from gnucash_mcp.tools._helpers import (
    DiscountHow,
    DiscountType,
    DocumentType,
    PartyType,
    BusinessAddressInput,
    BusinessNotes,
    BusinessNotesOptional,
    _json,
    _resolve_id_alias,
    safe_tool,
)


def _document_owner_type(document_type, party_type):
    """The owner side a document tool passes to the book: the caller's
    ``party_type`` when given, else the side ``document_type`` implies
    (invoice → customer, bill → vendor, voucher → employee). None for
    a credit note, which exists on both sides, or no type at all —
    the book resolves the id or asks for ``party_type``."""
    if party_type:
        return party_type
    return {
        "invoice": "customer", "bill": "vendor", "voucher": "employee",
    }.get(document_type)


def register(mcp, get_book) -> None:
    """Attach business tools to the FastMCP server."""

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="create", entity_type="customer")
    def create_party(
        party_type: PartyType,
        name: str,
        currency: str | None = None,
        notes: BusinessNotes = "",
        address: BusinessAddressInput | None = None,
    ) -> str:
        """Create a customer (client), vendor (supplier, contractor,
        payee), or employee record.

        Additive: each call creates a fresh party — names are NOT
        checked for duplicates, so list_parties first when unsure.
        Returns the assigned ID (e.g., "000001"), the handle every
        later call wants. ID counters are PER TYPE: customer 000001
        and vendor 000001 are different parties, which is why
        party_type is required everywhere.

        Args:
            party_type: "customer" (a client who pays you — accounts
                receivable), "vendor" (a supplier, contractor, or
                payee you pay — accounts payable), or "employee"
                (expense-voucher workflows).
            name: Party name (e.g., "Acme Corp", "Jane Smith").
            currency: ISO currency code (e.g., "USD", "EUR").
                Defaults to book's default currency.
            notes: Optional notes (max 4096 characters). Employees
                have no notes field — rejected, not ignored.
            address: Optional address with keys: name, addr1, addr2,
                addr3, addr4, phone, fax, email. Each sub-field
                capped at 1024 characters.
        """
        book = get_book()
        addr = address.model_dump() if address else None
        if party_type == "employee":
            if notes:
                raise ValueError(
                    "Employees have no notes field in GnuCash. "
                    "Omit notes, or keep employee context elsewhere."
                )
            result = book.create_employee(
                name=name, currency=currency, address=addr,
            )
        elif party_type == "vendor":
            result = book.create_vendor(
                name=name, currency=currency, notes=notes,
                address=addr,
            )
        else:
            result = book.create_customer(
                name=name, currency=currency, notes=notes,
                address=addr,
            )
        result["type"] = party_type
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def list_parties(
        party_type: PartyType | None = None,
        active_only: bool = True,
        verbose: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """List customers, vendors, and/or employees.

        Leads with a ``Showing X-Y of Z`` line per type, then a
        compact one-line-per-party format by default. Page with
        ``offset``; ``limit=0`` returns the count only. Use
        verbose=true for full JSON with guid, address, notes, etc.

        Args:
            party_type: "customer", "vendor", or "employee". Omit
                for all three (sections in that order).
            active_only: If True, only show active parties. Default True.
            verbose: If false (default), compact text output — optimized
                for reading and token efficiency. If true, structured
                JSON, for when you need machine-readable fields rather
                than a report.
            limit: Page size per type (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return (default 0).
        """
        book = get_book()
        routes = {
            "customer": book.list_customers,
            "vendor": book.list_vendors,
            "employee": book.list_employees,
        }
        kinds = [party_type] if party_type else list(routes)
        results = {
            k: routes[k](
                active_only=active_only, compact=not verbose,
                limit=limit, offset=offset,
            )
            for k in kinds
        }
        if verbose:
            return _json(
                results[party_type] if party_type
                else {f"{k}s": v for k, v in results.items()}
            )
        if party_type:
            return results[party_type]
        return "\n\n".join(
            f"{k.upper()}S:\n{v}" for k, v in results.items()
        )

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def get_party(
        party_type: PartyType,
        id: str,
    ) -> str:
        """Get details for one customer, vendor, or employee by ID.

        Args:
            party_type: "customer", "vendor", or "employee" —
                required because ID counters collide across types
                (customer 000001 ≠ vendor 000001).
            id: Party ID (e.g., "000001"). This is the human-readable
                ID shown in GnuCash, not the internal GUID.
        """
        book = get_book()
        if party_type == "employee":
            result = book.get_employee(employee_id=id)
        elif party_type == "vendor":
            result = book.get_vendor(vendor_id=id)
        else:
            result = book.get_customer(customer_id=id)
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="update", entity_type="customer")
    def update_party(
        party_type: PartyType,
        id: str,
        name: str | None = None,
        currency: str | None = None,
        notes: BusinessNotesOptional = None,
        active: bool | None = None,
        address: BusinessAddressInput | None = None,
    ) -> str:
        """Update a customer's, vendor's, or employee's mutable fields.

        ``None`` = no change on every parameter; pass an empty
        string to clear ``notes``. Returns a diff-style response
        with the changed fields only.

        Args:
            party_type: "customer", "vendor", or "employee" (ID
                counters collide across types — always required).
            id: Party ID (e.g., "000001").
            name: New display name.
            currency: New ISO currency code (future documents only).
            notes: New notes; "" clears. Employees have no notes
                field — rejected, not ignored.
            active: Set active/inactive (inactive parties hide from
                default listings but keep their history).
            address: Full replacement address (see create_party).
        """
        book = get_book()
        addr = address.model_dump() if address else None
        if party_type == "employee":
            if notes is not None:
                raise ValueError(
                    "Employees have no notes field in GnuCash — "
                    "the notes parameter cannot be updated for "
                    "party_type='employee'."
                )
            result = book.update_employee(
                employee_id=id, name=name, currency=currency,
                active=active, address=addr,
            )
        elif party_type == "vendor":
            result = book.update_vendor(
                vendor_id=id, name=name, currency=currency,
                notes=notes, active=active, address=addr,
            )
        else:
            result = book.update_customer(
                customer_id=id, name=name, currency=currency,
                notes=notes, active=active, address=addr,
            )
        result["type"] = party_type
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="delete", entity_type="customer")
    def delete_party(
        party_type: PartyType,
        id: str,
    ) -> str:
        """Delete a customer, vendor, or employee.

        Blocked while the party has documents (invoices, bills,
        vouchers, credit notes) — the audit trail outranks tidiness.
        Prefer update_party(active=false) to retire a party while
        keeping its history.

        Args:
            party_type: "customer", "vendor", or "employee" (ID
                counters collide across types — always required).
            id: Party ID (e.g., "000001").
        """
        book = get_book()
        if party_type == "employee":
            result = book.delete_employee(employee_id=id)
        elif party_type == "vendor":
            result = book.delete_vendor(vendor_id=id)
        else:
            result = book.delete_customer(customer_id=id)
        result["type"] = party_type
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="create", entity_type="billterm")
    def create_billterm(
        name: str,
        due_days: int = 30,
        description: str = "",
        discount_days: int = 0,
        discount_percent: str = "0",
    ) -> str:
        """Create a new billing term.

        Args:
            name: Billterm name (e.g., "Net 30").
            due_days: Number of days until payment is due. Default 30.
            description: Optional description.
            discount_days: Days within which early discount applies.
            discount_percent: Early payment discount percentage (e.g., "2" for 2%).
        """
        book = get_book()
        result = book.create_billterm(
            name=name, due_days=due_days, description=description,
            discount_days=discount_days, discount_percent=discount_percent,
        )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def list_billterms(
        verbose: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """List all billing terms.

        Leads with a ``Showing X-Y of Z billterms`` line, then a compact
        one-line-per-term format by default. Page with ``offset``;
        ``limit=0`` returns the count only. Use verbose=true for full
        JSON with guid, discount details, etc.

        Args:
            verbose: If false (default), compact text output — optimized
                for reading and token efficiency. If true, structured
                JSON, for when you need machine-readable fields rather
                than a report.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return (default 0).
        """
        book = get_book()
        result = book.list_billterms(
            compact=not verbose, limit=limit, offset=offset
        )
        if verbose:
            return _json(result)
        return result

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="create", entity_type="taxtable")
    def create_taxtable(
        name: str,
        entries: list[dict],
    ) -> str:
        """Create a new sales-tax table.

        A taxtable holds one or more entries. Each entry contributes
        either a percentage rate or a flat-value surcharge routed to
        a specific GL account (ASSET for input-tax credit, LIABILITY
        for output sales tax payable). Multi-entry composites (e.g.,
        GST 5% + PST 7%) post one tax split per tax account, each
        the document's tax for that account rounded once, the way
        GnuCash desktop totals an invoice.

        Args:
            name: Taxtable name, unique within the book
                (e.g., "CA Sales 7.25%", "BC GST+PST").
            entries: List of {type, amount, account} dicts.
                ``type``: "value" or "percentage".
                ``amount``: positive decimal as string. Percentages
                are the rate ("5.00" = 5%, not "0.05").
                ``account``: Account name ("Assets:Checking") or %short guid ("%d53d547").
                Must be ASSET or LIABILITY type. All entries on a
                single taxtable must reference accounts in the same
                commodity.

        Example:
            create_taxtable(
                name="BC GST+PST",
                entries=[
                    {"type": "percentage", "amount": "5.00",
                     "account": "Liabilities:GST Payable"},
                    {"type": "percentage", "amount": "7.00",
                     "account": "Liabilities:PST Payable"},
                ],
            )
        """
        book = get_book()
        result = book.create_taxtable(name=name, entries=entries)
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def list_taxtables(
        name: str | None = None,
        verbose: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """List all sales-tax tables, or get one by name.

        Leads with a ``Showing X-Y of Z taxtables`` line. Compact format
        (default): one line per taxtable with name, entry count, and
        per-entry rate→account routing. Page with ``offset``; ``limit=0``
        returns the count only. Verbose: structured JSON with resolved account
        paths and refcount.

        Args:
            name: Tax table name for a single-table detail lookup
                (entries, rates, account routing, refcount). All
                other parameters are ignored.
            verbose: If false (default), compact text output — optimized
                for reading and token efficiency. If true, structured
                JSON, for when you need machine-readable fields rather
                than a report.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return (default 0).
        """
        book = get_book()
        if name is not None:
            return _json(book.get_taxtable(name=name))
        result = book.list_taxtables(
            compact=not verbose, limit=limit, offset=offset
        )
        if verbose:
            return _json(result)
        return result

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="update", entity_type="taxtable")
    def update_taxtable(
        name: str,
        new_name: str | None = None,
        entries: list[dict] | None = None,
        force: bool = False,
    ) -> str:
        """Update a sales-tax table's name and/or entries.

        Diff-style response: only changed fields are returned.

        **Entry replacement on a taxtable that's already in use** is
        destructive to FUTURE entries' tax math. Existing posted
        invoices retain their original splits (splits are stored,
        not derived), but new entries on any document will use the
        replacement entries' rates. When refcount > 0 and
        ``entries`` is given, ``force=True`` is required to proceed.

        Args:
            name: Current taxtable name.
            new_name: New name (optional).
            entries: Replacement entry list (optional). Same shape
                and validation as ``create_taxtable``.
            force: Required to replace entries when the taxtable
                is already referenced by document entries.
        """
        book = get_book()
        result = book.update_taxtable(
            name=name,
            new_name=new_name,
            entries=entries,
            force=force,
        )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="delete", entity_type="taxtable")
    def delete_taxtable(name: str) -> str:
        """Delete a sales-tax table.

        Refuses when any Entry row references the taxtable (computed
        via SQL on the entries table). Voided invoices still pin
        their taxtables — voided entry rows persist for audit-trail
        purposes. Remove or re-assign referencing entries first.

        Args:
            name: Taxtable name.
        """
        book = get_book()
        result = book.delete_taxtable(name=name)
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="create", entity_type="invoice")
    def create_document(
        document_type: DocumentType,
        owner_id: str,
        party_type: PartyType | None = None,
        date_opened: str | None = None,
        notes: BusinessNotes = "",
        currency: str | None = None,
        term: str | None = None,
        id: str | None = None,
        job_id: str | None = None,
        applies_to_id: str | None = None,
        force: bool = False,
    ) -> str:
        """Create a customer invoice (accounts receivable), vendor
        bill (accounts payable), employee expense voucher, or credit
        note (credit memo).

        The owner side derives from the document type — invoice →
        customer, bill → vendor, voucher → employee. Credit notes
        exist on both sides, so they alone require ``party_type``
        ("customer" or "vendor"). After creating, add line items
        with add_document_entry, then post_document to put it on
        the books.

        Args:
            document_type: "invoice", "bill", "voucher", or
                "credit_note".
            owner_id: The owning party's ID (customer ID for
                invoices, vendor ID for bills, employee ID for
                vouchers). ID counters are per type.
            party_type: Required for credit notes only ("customer"
                or "vendor" — which side the credit belongs to).
                Omit for invoices, bills, and vouchers; it is
                derived from document_type.
            date_opened: ISO date. Defaults to today (echoed in the
                response).
            notes: Optional notes (max 4096 characters).
            currency: ISO code. Defaults to the owner's currency,
                then the book default. Normally omitted: GnuCash
                keeps a document in its owner's currency, and a
                currency other than the owner's is refused unless
                ``force`` is set. To bill a party in another
                currency, create a party record in that currency.
            term: Billterm name (e.g., "Net 30"). Optional.
            id: Custom document number; auto-generated when omitted.
            job_id: Optional Job to group under (invoices and bills;
                must belong to the same owner).
            applies_to_id: Credit notes only — the invoice/bill this
                credit note reverses. The link is PROVENANCE, not a
                constraint: apply_credit_note can net the credit
                against any open document from the same owner (its
                response notes the divergence when the applied
                target differs from this link).
            force: Create the document in ``currency`` even though
                it is not the owner's. GnuCash desktop leaves such a
                document out of the party's balance and resets its
                currency when the document is saved there; the
                response carries a warning saying so.
        """
        # Type-scoped parameters refuse loudly when inapplicable.
        # These are DECLARED parameters, so extra="forbid" can't
        # catch them — without this check a supplied value would be
        # silently dropped by the dispatch below (the silent-kwarg
        # loss class the forbid work exists to kill).
        if applies_to_id is not None and document_type != "credit_note":
            raise ValueError(
                f"applies_to_id only applies to "
                f"document_type='credit_note' — a {document_type} "
                f"cannot link a document it reverses. Omit it, or "
                f"create a credit_note."
            )
        if job_id is not None and document_type not in (
            "invoice", "bill",
        ):
            raise ValueError(
                f"job_id only applies to invoices and bills — a "
                f"{document_type} cannot be grouped under a job. "
                f"Omit job_id."
            )
        book = get_book()
        if document_type == "credit_note":
            if party_type is None:
                raise ValueError(
                    "Credit notes exist on both sides — pass "
                    "party_type='customer' (reduces a receivable) "
                    "or party_type='vendor' (reduces a payable)."
                )
            if party_type == "employee":
                raise ValueError(
                    "party_type='employee' is not valid for credit "
                    "notes — use 'customer' or 'vendor'."
                )
            result = book.create_credit_note(
                owner_id=owner_id, owner_type=party_type,
                applies_to_invoice_id=applies_to_id,
                date_opened=date_opened, notes=notes,
                currency=currency, term=term, credit_note_id=id,
                force=force,
            )
        elif document_type == "bill":
            result = book.create_bill(
                vendor_id=owner_id, date_opened=date_opened,
                notes=notes, currency=currency, term=term,
                bill_id=id, job_id=job_id, force=force,
            )
        elif document_type == "voucher":
            result = book.create_voucher(
                employee_id=owner_id, date_opened=date_opened,
                notes=notes, currency=currency, term=term,
                voucher_id=id, force=force,
            )
        else:
            result = book.create_invoice(
                customer_id=owner_id, date_opened=date_opened,
                notes=notes, currency=currency, term=term,
                invoice_id=id, job_id=job_id, force=force,
            )
        result["type"] = document_type
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="create", entity_type="entry")
    def add_document_entry(
        document_type: DocumentType,
        id: str,
        account: str,
        description: str,
        quantity: str,
        price: str,
        party_type: PartyType | None = None,
        taxtable: str | None = None,
        tax_included: bool = False,
        notes: BusinessNotes = "",
        action: str = "",
        discount: str | None = None,
        discount_type: DiscountType | None = None,
        discount_how: DiscountHow = "pretax",
    ) -> str:
        """Add a line item to a customer invoice, vendor bill,
        employee voucher, or credit note.

        Only unposted documents accept entries — unpost_document
        first to amend a posted one. Amounts are decimal strings;
        the line total is quantity × price (plus tax when a
        taxtable is attached).

        Args:
            document_type: "invoice", "bill", "voucher", or
                "credit_note".
            id: Document ID (e.g., "000001").
            account: Income account for invoices / credit notes;
                expense account for bills and vouchers.
                Account name ("Assets:Checking") or %short guid ("%d53d547").
            description: Line item description.
            quantity: Quantity as a decimal string (e.g., "3").
            price: Unit price as a decimal string (e.g., "125.00").
            party_type: Credit notes only — disambiguates when a
                customer and vendor credit note share an ID.
            taxtable: Tax table name to apply. Optional.
            tax_included: Whether price already includes tax. The net and each tax are then rounded separately, as in GnuCash, so the document total can differ from the summed prices by a cent.
            notes: Optional entry notes.
            action: Optional entry action label (e.g., "Hours").
            discount: Line discount as a decimal string. Invoices
                and customer credit notes only — GnuCash has no
                discount column on the bill side. Requires
                ``discount_type``. The line's ``total`` is still
                reported gross; the document total applies the
                discount.
            discount_type: How ``discount`` reads — "percent" (a
                rate: "10" is 10% off) or "value" (a currency
                amount: "10" is 10.00 off). Required with
                ``discount``; no default, because the two differ by
                orders of magnitude.
            discount_how: When the discount bites, GnuCash's
                GncDiscountHow. "pretax" (default) discounts the
                line and taxes what is left — the ordinary case, and
                what a sales-tax regime expects. "sametime" taxes
                the undiscounted line. "posttax" discounts the
                tax-inclusive amount. Only matters on a taxed line.
        """
        # Type-scoped parameters refuse loudly when inapplicable —
        # same reasoning as create_document's applies_to_id/job_id
        # guards: these are DECLARED, so extra="forbid" cannot catch
        # them, and a dropped discount is a wrong invoice.
        if (
            discount is not None
            or discount_type is not None
            or discount_how != "pretax"
        ) and document_type in ("bill", "voucher"):
            raise ValueError(
                f"Line discounts are invoice-side only — GnuCash's "
                f"entries table has no discount column for a "
                f"{document_type}, and desktop's ledger has no "
                f"discount cell. Lower ``price``, or add a second "
                f"line for the reduction."
            )
        book = get_book()
        if document_type == "credit_note":
            result = book.add_credit_note_entry(
                credit_note_id=id, account=account,
                description=description, quantity=quantity,
                price=price, owner_type=party_type,
                taxtable=taxtable, tax_included=tax_included,
                notes=notes, action=action, discount=discount,
                discount_type=discount_type,
                discount_how=discount_how,
            )
        elif document_type == "bill":
            result = book.add_bill_entry(
                bill_id=id, account=account,
                description=description, quantity=quantity,
                price=price, taxtable=taxtable,
                tax_included=tax_included, notes=notes,
                action=action,
            )
        elif document_type == "voucher":
            result = book.add_voucher_entry(
                voucher_id=id, account=account,
                description=description, quantity=quantity,
                price=price, taxtable=taxtable,
                tax_included=tax_included, notes=notes,
                action=action,
            )
        else:
            result = book.add_invoice_entry(
                invoice_id=id, account=account,
                description=description, quantity=quantity,
                price=price, taxtable=taxtable,
                tax_included=tax_included, notes=notes,
                action=action, discount=discount,
                discount_type=discount_type,
                discount_how=discount_how,
            )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="delete", entity_type="invoice")
    def delete_document(
        document_type: DocumentType,
        id: str,
        party_type: PartyType | None = None,
    ) -> str:
        """Delete an UNPOSTED customer invoice, vendor bill,
        employee voucher, or credit note.

        Posted documents are on the books — unpost_document first
        (payments block unposting; the audit trail outranks
        tidiness).

        Args:
            document_type: "invoice", "bill", "voucher", or
                "credit_note".
            id: Document ID (e.g., "000001").
            party_type: Owner side, credit notes only — pass it when
                a credit note's ID collides with a document of the
                same ID on the other side (ID counters are per
                type).
        """
        # The typed species imply their side; only credit notes
        # exist on both sides and can collide. Refuse a meaningless
        # party_type loudly rather than silently ignoring it.
        if party_type is not None and document_type != "credit_note":
            raise ValueError(
                f"party_type only applies to "
                f"document_type='credit_note' (a "
                f"{document_type}'s owner side is implied by its "
                f"type). Omit party_type."
            )
        book = get_book()
        if document_type == "credit_note":
            result = book.delete_credit_note(
                credit_note_id=id,
                owner_type=party_type or None,
            )
        elif document_type == "bill":
            result = book.delete_bill(bill_id=id)
        elif document_type == "voucher":
            result = book.delete_voucher(voucher_id=id)
        else:
            result = book.delete_invoice(invoice_id=id)
        result["type"] = document_type
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="apply", entity_type="credit_note")
    def apply_credit_note(
        id: str,
        applies_to_id: str,
        amount: str | None = None,
        apply_date: str | None = None,
        party_type: PartyType | None = None,
    ) -> str:
        """Net a posted credit note against a posted invoice or
        bill from the same owner. No cash moves — the credit
        balance transfers between lots on the same A/R or A/P
        account.

        This is the most common credit-note settlement path: the
        bookkeeper issues a credit note against an overcharge,
        then nets it against the next invoice from that customer
        (or applies it to an outstanding bill on the vendor side).
        Use ``pay_document`` instead when the credit note will be
        settled by sending or receiving cash.

        Args:
            id: The credit note to apply (must be posted) — the
                same ``id`` every document tool takes.
            applies_to_id: The target invoice/bill (must
                be posted, same owner, same currency, same A/R
                or A/P post account). Need not be the document
                the credit note was created against — that link
                is provenance, and the response notes the
                divergence when this target differs from it.
            amount: Decimal-string amount to apply, in the
                document currency. Defaults to ``min(credit_note_
                remaining, target_remaining)`` — apply as much
                as possible.
            apply_date: ISO date for the netting transaction.
                Defaults to today.
            party_type: Optional 'customer' or 'vendor'
                disambiguator for ID collisions.
        """
        book = get_book()
        result = book.apply_credit_note(
            credit_note_id=id,
            applies_to_invoice_id=applies_to_id,
            amount=amount,
            apply_date=apply_date,
            owner_type=party_type,
        )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def list_documents(
        document_type: DocumentType | None = None,
        party_type: PartyType | None = None,
        status: str | None = None,
        verbose: bool = False,
        limit: int = 50,
        job_id: str | None = None,
        offset: int = 0,
    ) -> str:
        """List customer invoices, vendor bills, employee vouchers,
        and credit notes.

        Leads with a ``Showing X-Y of Z invoices (date range)`` line,
        then a compact one-line-per-invoice format by default. Page with
        ``offset``; ``limit=0`` returns the count only. Use verbose=true
        for structured JSON with GUIDs, dates, notes, etc.

        Status vocabulary (shared by every invoice/bill tool):
        **open** = created and editable, not yet booked to A/R//A/P —
        not payable. **posted** = booked to A/R//A/P with a lot
        tracking its balance — payable. **paid** = posted with a zero
        remaining balance (lot closed); a credit note at zero balance
        reads **applied** instead, since it settles by application,
        not cash. **outstanding** = posted with
        a remaining balance — the unpaid subset; get it directly from
        ``get_outstanding_documents`` rather than deriving it here.
        The ``status`` filter below covers document state
        (open/posted) only; settlement state lives on the lot.

        Args:
            status: Filter by status: "posted" or "open", or omit for all.
            document_type: Filter to one document kind
                ("invoice", "bill", "voucher", "credit_note").
                Omit for all.
            party_type: Filter by owner side ("customer",
                "vendor"). Omit for all.
            verbose: If false (default), compact text output — optimized
                for reading and token efficiency. If true, structured
                JSON, for when you need machine-readable fields rather
                than a report.
            limit: Page size (default 50, max 250). 0 = count only.
            job_id: Filter to invoices grouped under a specific
                job — useful for the "what's part of this
                engagement?" listing pattern.
            offset: 0-indexed first row to return (default 0).
        """
        owner_type = _document_owner_type(document_type, party_type)
        book = get_book()
        result = book.list_invoices(
            doc_type=document_type,
            owner_type=owner_type,
            status=status,
            compact=not verbose,
            limit=limit,
            job_id=job_id,
            offset=offset,
        )
        if verbose:
            return _json(result)
        return result

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def get_document(
        id: str,
        document_type: DocumentType | None = None,
        party_type: PartyType | None = None,
    ) -> str:
        """Get full details for a customer invoice, vendor bill,
        employee voucher, or credit note, including line items.

        Returns all entries with quantities, prices, and totals;
        the response's ``type`` field names the document kind.

        The response carries ``status`` (open = editable, not yet
        booked; posted = on the books, balance owed; paid = balance
        zero; applied = a credit note fully consumed against its
        target) and, once posted, ``amount_paid`` and ``amount_due``
        from the same lot arithmetic ``get_outstanding_documents``
        uses; ``overpaid: true`` marks a negative balance. A paid
        document keeps its amounts here after it leaves the unpaid
        list. A posted document's ``total`` is the amount it was
        posted at; ``total_note`` appears when its entries no longer
        add up to that (a tax table edited since posting).

        Once posted it also lists ``payments``, oldest first:
        ``{guid, date, amount, from}`` per settlement. ``guid`` is
        the settling transaction — pass it to ``void_transaction`` for
        a bounced payment. ``from`` is the account the money moved
        through, or the other document's title when a credit note was
        applied. Voided payments are left out, as they are from the
        balance.

        Args:
            id: Document ID (e.g., "000001"). This is the
                human-readable ID, not the internal GUID.
            document_type: "invoice", "bill", "voucher", or
                "credit_note". ID counters are PER TYPE, so invoice
                "000001" and bill "000001" can both exist; an ID
                that matches more than one document is refused
                with the candidates listed unless this (plus
                party_type for a credit note) is given.
            party_type: Owner side ("customer"/"vendor") — needed
                only for credit notes, which exist on both sides.
        """
        owner_type = _document_owner_type(document_type, party_type)
        book = get_book()
        result = book.get_invoice(invoice_id=id, owner_type=owner_type)
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="post", entity_type="invoice")
    def post_document(
        id: str,
        post_account: str,
        post_date: str | None = None,
        due_date: str | None = None,
        description: str | None = None,
        document_type: DocumentType | None = None,
        party_type: PartyType | None = None,
        force: bool = False,
    ) -> str:
        """Post a customer invoice, vendor bill, employee voucher,
        or credit note to A/R or A/P.

        Posting creates a transaction in the A/R or A/P account and makes
        the invoice official. Once posted, entries cannot be added.

        For a foreign-currency document, the exchange rate is etched
        at posting and cannot be updated retroactively. If the latest
        price for the invoice currency is more than 7 days from the
        post date (the ``GNUCASH_FX_GUARD_DAYS`` window), posting is
        refused with a ``stale_fx_rate`` error — run ``create_price``
        for a rate near the post date, then retry, or pass
        ``force=True`` to post with the stale rate (recorded in the
        response and audit log as ``fx_stale``/"forced"). A rate
        beyond the 90-day staleness cap cannot be forced.

        Args:
            id: Document ID (e.g., "000001").
            post_account: The A/R or A/P account. Account name ("Assets:Checking") or %short guid ("%d53d547").
            post_date: Date in ISO format (YYYY-MM-DD). Defaults to today.
            due_date: Payment due date (YYYY-MM-DD). Optional.
            description: Description for the posting transaction. Optional.
            document_type: "invoice", "bill", "voucher", or
                "credit_note". ID counters are PER TYPE, so invoice
                "000001" and bill "000001" can both exist; an ID
                that matches more than one document is refused
                with the candidates listed unless this (plus
                party_type for a credit note) is given.
            party_type: Owner side, credit notes only.
            force: Override the stale-FX-rate guard and post with a
                7–90 day stale rate. Default False.
        """
        owner_type = _document_owner_type(document_type, party_type)
        book = get_book()
        result = book.post_invoice(
            invoice_id=id,
            post_account=post_account,
            post_date=post_date,
            due_date=due_date,
            description=description,
            owner_type=owner_type,
            force=force,
        )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="unpost", entity_type="invoice")
    def unpost_document(
        id: str,
        document_type: DocumentType | None = None,
        party_type: PartyType | None = None,
    ) -> str:
        """Reverse a posted customer invoice, vendor bill, employee
        voucher, or credit note (each keeps its type through the
        round-trip).

        Deletes the posting transaction and clears the document's
        posted-state metadata. The document returns to "open" state
        and can be edited or re-posted.

        Payments are kept, as GnuCash keeps them: the money stays on
        the books as the party's unapplied payment (``payments_kept``
        in the response), and after re-posting the document is
        settled from it with ``pay_document(from_prepayment=true)``.
        Do NOT void a payment in order to unpost — the bank line is
        real. A credit-note application is removed
        (``links_removed``); re-apply it with ``apply_credit_note``
        after re-posting.

        Args:
            id: Document ID (e.g., "000001").
            document_type: "invoice", "bill", "voucher", or
                "credit_note". ID counters are PER TYPE, so invoice
                "000001" and bill "000001" can both exist; an ID
                that matches more than one document is refused
                with the candidates listed unless this (plus
                party_type for a credit note) is given.
            party_type: Owner side, credit notes only.
        """
        owner_type = _document_owner_type(document_type, party_type)
        book = get_book()
        result = book.unpost_invoice(
            invoice_id=id,
            owner_type=owner_type,
        )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="pay", entity_type="invoice")
    def pay_document(
        id: str,
        payment_account: str | None = None,
        amount: str | None = None,
        payment_date: str | None = None,
        description: str | None = None,
        document_type: DocumentType | None = None,
        party_type: PartyType | None = None,
        fx_account: str | None = None,
        apply_discount: bool = False,
        discount_account: str | None = None,
        force: bool = False,
        memo: str = "",
        dry_run: bool = False,
        allow_prepayment: bool = False,
        from_prepayment: bool = False,
        payment_account_amount: str | None = None,
    ) -> str:
        """Record a payment against a posted customer invoice
        (receive a customer payment), vendor bill (pay a supplier),
        employee voucher (reimburse an employee), or credit note
        (refund). Handles partial payments, early-payment discounts,
        cross-currency FX gain/loss, and prepayments.

        Creates a payment transaction from the specified bank/cash account
        to the document's A/R or A/P account. Partial payments are supported:
        the response's ``payment`` is this call's amount, ``total_paid``
        is cumulative across all payments, and ``remaining_balance`` is
        what is still owed; ``status`` is ``partial`` until the balance
        reaches zero, then ``paid``.

        ``dry_run=true`` rehearses the payment without booking it:
        the full validation, conversion, discount, and FX pipeline
        runs and the response shows the proposed splits, the
        remaining balance after, whether the invoice would settle in
        full, and any account the real call would auto-create. Same
        inputs, same code path — a rehearsal that succeeds is a
        payment that will book. Recommended before complex payments
        (cross-currency, discounts, credit-note refunds).

        For cross-currency payments where the rate moved between
        post-date and pay-date, a realized FX gain/loss split is
        booked. Pass ``fx_account`` to control routing; otherwise
        the server picks the unique INCOME/EXPENSE account whose
        leaf name matches "fx", "forex", "foreign exchange",
        "currency gain/loss", "exchange gain/loss", or "currency
        translation". When zero or multiple match, the canonical
        ``Income:Foreign Exchange Gain/Loss`` is used (auto-created
        if absent), and an ``fx_notice`` is returned listing
        ambiguous candidates so you can pass ``fx_account``
        explicitly next time.

        For invoices with early-payment-discount terms (e.g.,
        "2/10 Net 30" = 2% off if paid within 10 days), pass
        ``apply_discount=True`` to settle via discount. The tool
        validates that the invoice has discount terms, the payment
        date is within the discount window, and the shortfall
        matches the expected discount on pre-tax principal. Each
        failure mode rejects with a specific error rather than
        silently downgrading to a partial payment. ``discount_account``
        controls routing the same way ``fx_account`` does
        (auto-resolves to ``Expenses:Sales Discounts`` for customer
        payments, ``Income:Purchase Discounts Taken`` for vendor
        bill payments).

        OVERPAYMENT: when the party paid more than the document
        owes, record what actually moved and pass
        ``allow_prepayment=true``. The balance settles the document;
        the excess is held in the receivable/payable account as the
        party's unapplied payment (GnuCash's pre-payment lot). Never
        book the excess as a credit note — that understates the bank
        and the income.

        PREPAYMENT: ``from_prepayment=true`` settles the document
        from the party's unapplied payments (an earlier overpayment,
        a payment made in GnuCash before the invoice existed, or the
        payments kept when a document was unposted). No money moves
        and no transaction is created, so ``payment_account`` is
        omitted; ``amount`` is optional and defaults to everything
        that can be applied. ``get_outstanding_documents`` lists
        unapplied payments, and ``get_document`` shows
        ``unapplied_payments_available`` on a document that could
        use one.

        CROSS-CURRENCY: ``amount`` is in the document's currency.
        When the bank line is known, pass it as
        ``payment_account_amount`` (in the payment account's
        currency): that is what books, the rate paid is recorded as
        the day's price, and no quote is needed. Without it the
        amount is derived from the latest quote.

        Args:
            id: Document ID (e.g., "000001").
            payment_account: Bank or cash account the payment moves
                through. Account name ("Assets:Checking") or %short guid ("%d53d547").
                Required unless ``from_prepayment``.
            amount: Payment amount as decimal string (e.g., "500.00"),
                in the document's currency. Required unless
                ``from_prepayment``.
            payment_date: Payment date (YYYY-MM-DD). Defaults to today.
            description: Description for the payment transaction. Optional.
            document_type: "invoice", "bill", "voucher", or
                "credit_note". ID counters are PER TYPE, so invoice
                "000001" and bill "000001" can both exist; an ID
                that matches more than one document is refused
                with the candidates listed unless this (plus
                party_type for a credit note) is given.
            party_type: Owner side, credit notes only.
            fx_account: Optional INCOME or EXPENSE account to receive
                realized FX gain/loss (cross-currency payments only).
                Account name ("Assets:Checking") or %short guid ("%d53d547").
            apply_discount: When True, treat this payment as the
                final settlement and absorb the early-payment
                discount from the invoice's billterm. Default False
                — explicit opt-in. Hard-rejects on credit notes
                (refunds don't take discounts).
            discount_account: Optional INCOME or EXPENSE account to
                receive the discount split. Auto-resolves when
                omitted. Account name ("Assets:Checking") or %short guid ("%d53d547").
            force: Override the stale-FX-rate guard. A cross-currency
                payment etches the rate at pay time; if the latest
                price is 7–90 days from the payment date the payment
                is refused with ``stale_fx_rate`` unless ``force=True``
                (the override is recorded as ``fx_stale``/"forced").
                A rate beyond the 90-day cap cannot be forced.
            memo: Optional memo for the bank-account split (e.g.,
                check number or wire reference). ``description``
                names the whole transaction; ``memo`` annotates the
                cash movement.
            dry_run: When True, rehearse without writing — returns
                the proposed splits and projected outcome instead of
                booking. Default False.
            allow_prepayment: Accept an ``amount`` above the
                outstanding balance and hold the excess as the
                party's unapplied payment. Default False (an
                overpayment is refused, since it is usually a typo).
            from_prepayment: Settle from the party's unapplied
                payments instead of new money. Default False.
            payment_account_amount: What the payment account actually
                moved, in ITS currency — cross-currency payments
                only.

        Returns:
            ``status`` is ``"paid"`` when the document settles to
            zero, ``"partial"`` when a balance remains, and
            ``"would_pay"`` / ``"would_apply"`` on dry runs — plus
            the amount paid, remaining balance, and transaction
            reference. ``prepayment`` reports an excess held;
            ``applied_from_prepayment`` / ``from_payments`` /
            ``unapplied_remaining`` report a settlement from
            unapplied payments.
        """
        owner_type = _document_owner_type(document_type, party_type)
        book = get_book()
        result = book.pay_invoice(
            invoice_id=id,
            payment_account=payment_account,
            amount=amount,
            payment_date=payment_date,
            description=description,
            owner_type=owner_type,
            fx_account=fx_account,
            apply_discount=apply_discount,
            discount_account=discount_account,
            force=force,
            memo=memo,
            dry_run=dry_run,
            allow_prepayment=allow_prepayment,
            from_prepayment=from_prepayment,
            payment_account_amount=payment_account_amount,
        )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="create", entity_type="job")
    def create_job(
        owner_id: str,
        party_type: str,
        name: str,
        reference: str = "",
    ) -> str:
        """Create a job for a customer or vendor.

        A job groups invoices (or bills) from one counterparty
        under a project-level container. Useful when a single
        customer has multiple distinct engagements (e.g., 'API
        Rewrite' and 'Q3 Maintenance') that should be reported
        on separately even though invoices flow to the same A/R.

        Args:
            owner_id: Customer or vendor ID (e.g., "000001").
            party_type: "customer" or "vendor". Employees are
                not supported (no GnuCash desktop UI for
                employee jobs).
            name: Human-readable job name (e.g., "API Rewrite").
            reference: Optional reference string (PO number,
                project code).
        """
        book = get_book()
        result = book.create_job(
            owner_id=owner_id,
            owner_type=party_type,
            name=name,
            reference=reference,
        )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def list_jobs(
        id: str | None = None,
        party_type: str | None = None,
        owner_id: str | None = None,
        active_only: bool = True,
        verbose: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """List jobs, optionally filtered.

        Leads with a ``Showing X-Y of Z jobs`` line; page with
        ``offset``, or pass ``limit=0`` for the count only.

        Pass ``id`` for one job's full details (name, owner,
        active state, linked invoice/bill IDs) — the exact-lookup
        mode that replaced ``get_job``.

        Args:
            id: Job ID for a single-job detail lookup (e.g.,
                "000001"). All other filters are ignored.
            party_type: Filter by "customer" or "vendor". Omit
                for all.
            owner_id: Filter by specific customer or vendor ID
                (requires party_type).
            active_only: If True (default), exclude inactive jobs.
            verbose: If false (default), compact text output — optimized
                for reading and token efficiency. If true, structured
                JSON, for when you need machine-readable fields rather
                than a report.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return (default 0).
        """
        book = get_book()
        if id is not None:
            return _json(book.get_job(job_id=id))
        result = book.list_jobs(
            owner_type=party_type,
            owner_id=owner_id,
            active_only=active_only,
            compact=not verbose,
            limit=limit,
            offset=offset,
        )
        # Match the other list_* tools' verbose pattern: all
        # list_* verbose returns route through
        # _json so the response shape is uniform; a
        # ``json.dumps(indent=2)`` form adds 40-60% bloat from
        # indentation and skips the ``_strip_noise`` pass.
        if verbose:
            return _json(result)
        return result

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="update", entity_type="job")
    def update_job(
        job_id: str,
        name: str | None = None,
        reference: str | None = None,
        active: bool | None = None,
    ) -> str:
        """Update a job's name, reference, or active state.

        Any subset of fields can be passed; unspecified fields
        are left unchanged. Returns a diff-style response.

        Args:
            job_id: Job ID.
            name: New name (optional).
            reference: New reference (optional).
            active: New active flag — pass False to deactivate a
                completed job without deleting it (preserves
                history).
        """
        book = get_book()
        result = book.update_job(
            job_id=job_id,
            name=name,
            reference=reference,
            active=active,
        )
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def get_job_report(job_id: str) -> str:
        """Per-job summary: billed / paid / outstanding totals
        across all linked invoices, plus the per-invoice
        breakdown.

        Totals are returned as ``totals_by_currency`` (a dict
        keyed by ISO currency code) so the same shape works
        whether the job's invoices share a currency or span
        multiple. Both posted and unposted (draft) invoices are
        included — drafts contribute their face value as
        ``billed`` + ``outstanding`` with ``paid=0``, so the
        report shows the full pipeline.

        Args:
            job_id: Job ID (e.g., "000001").
        """
        book = get_book()
        result = book.get_job_report(job_id=job_id)
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="write", operation="delete", entity_type="job")
    def delete_job(job_id: str, force: bool = False) -> str:
        """Delete a job.

        Refuses by default when invoices/bills are linked to the
        job (data-loss prevention). ``force=True`` re-parents
        every linked invoice back to its underlying customer or
        vendor before deleting the job row, preserving invoice
        history. Use ``update_job(active=False)`` instead if you
        want to keep the job in place but mark the project done.

        Args:
            job_id: Job ID.
            force: If True, re-parent linked invoices instead of
                refusing. Default False.
        """
        book = get_book()
        result = book.delete_job(job_id=job_id, force=force)
        return _json(result)

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def get_outstanding_documents(
        party_type: PartyType | None = None,
        customer_id: str | None = None,
        vendor_id: str | None = None,
        verbose: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """Get all posted customer invoices, vendor bills, employee
        vouchers, and credit notes with outstanding balances.

        This is the authoritative unpaid list: outstanding = posted
        with a remaining balance > 0. One call answers "what is
        actually unpaid?" — no need to combine ``list_documents`` and
        ``get_document`` (full status vocabulary on ``list_documents``).

        Leads with a ``Showing X-Y of Z invoices (date range)`` line,
        then a compact one-line-per-doc format by default with action
        columns (due date, days past due, currency, BILL tag, owner).
        Sorted most-overdue-first so the bookkeeper sees the urgent
        items at the top. Page with ``offset``; ``limit=0`` returns the
        count only.

        Use verbose=true for structured JSON with ``original_amount`` /
        ``amount_paid`` / ``amount_due`` breakdown — the shape
        ``pay_document`` workflows expect.

        Args:
            party_type: Filter by "customer" or "vendor". Omit for all.
            customer_id: Filter by specific customer ID.
            vendor_id: Filter by specific vendor ID.
            verbose: If false (default), compact text output — optimized
                for reading and token efficiency. If true, structured
                JSON, for when you need machine-readable fields rather
                than a report.
            limit: Page size (default 50, max 250). 0 = count only.
            offset: 0-indexed first row to return (default 0).
        """
        owner_type = party_type
        book = get_book()
        result = book.get_outstanding_invoices(
            owner_type=owner_type,
            customer_id=customer_id,
            vendor_id=vendor_id,
            compact=not verbose,
            limit=limit,
            offset=offset,
        )
        if verbose:
            return _json(result)
        return result

    @mcp.tool()
    @safe_tool
    @audit_log(classification="read")
    def vendor_spending_report(
        start_date: str,
        end_date: str,
        vendor_id: str | None = None,
        verbose: bool = False,
        group_by: str | None = None,
    ) -> str:
        """Get spending breakdown by vendor for a period.

        Analyzes posted vendor bills to show total billed, total paid,
        and outstanding amounts per vendor.

        Returns a compact aligned text table by default. Use verbose=true
        for the structured dict (programmatic consumers).

        Args:
            start_date: Start of period (YYYY-MM-DD).
            end_date: End of period (YYYY-MM-DD).
            vendor_id: Optional filter to a specific vendor.
            verbose: If false (default), compact text output — optimized
                for reading and token efficiency. If true, structured
                JSON, for when you need machine-readable fields rather
                than a report.
            group_by: Optional "month", "quarter", or "year" — split the
                range into sub-period columns of total billed per vendor
                and return a multi-period TSV table. Overrides verbose.
        """
        book = get_book()
        result = book.vendor_spending_report(
            start_date=start_date,
            end_date=end_date,
            vendor_id=vendor_id,
            compact=not verbose,
            group_by=group_by,
        )
        if group_by:
            return result
        if verbose:
            return _json(result)
        return result
