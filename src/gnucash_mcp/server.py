"""MCP server definition for GnuCash."""

import importlib
import json
import logging
import os
import sys
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

from pydantic import Field

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

# Strict tool-argument validation: reject unknown kwargs at the MCP
# boundary instead of silently ignoring them.
#
# FastMCP's per-tool Pydantic models inherit ``ArgModelBase``, whose
# config doesn't set ``extra`` — Pydantic falls back to "ignore", so
# typo'd or stale-spec parameter names silently no-op. Example:
# calling ``reconcile_account`` with ``except=[...]`` (the spec's
# name) instead of ``except_guids=[...]`` ran the tool with no
# exclusion at all, surfacing only as a balance mismatch downstream.
# Patching ``extra="forbid"`` in makes the arg models reject unknown
# fields loudly. Applied at import, before any tool module loads.
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase

ArgModelBase.model_config = {
    **ArgModelBase.model_config,
    "extra": "forbid",
}

# The advanced-options passthrough (GNUCASH_MCP_ADVANCED) lives in
# gnucash_mcp/_env.py and is applied at the top of the package
# __init__ — before this module or any sibling imports — so the
# seeds below already see its overrides. main() fail-fasts on any
# recorded _env_errors; harnesses that bypass main() (mcp dev,
# pytest) still see them on stderr at import.
from gnucash_mcp._env import (
    _apply_advanced_env,
    _env_errors,
    _parse_env_toggle,
)

from gnucash_mcp._format import (
    _book_display_name,
    _parse_book_url,
    _scrub_credentials,
)
from gnucash_mcp.book import (
    BookSource,
    GnuCashBook,
    build_book_class,
    extracted_modules,
)
from gnucash_mcp.logging_config import audit_log, debug_log, setup_logging
from gnucash_mcp.tools._helpers import _json, safe_tool

# Set up logging
logger = logging.getLogger(__name__)

# Create FastMCP server
mcp = FastMCP(
    "gnucash-mcp",
    instructions="""GnuCash MCP Server — Double-Entry Accounting Tools
ORIENTATION:
- Call get_book_summary first. It returns structure, currency, balances, warnings, and reconciliation status.
- Use list_accounts to get exact paths and short GUIDs before writing.
- Use search_transactions before creating to avoid duplicates.
- Every transaction has splits that MUST sum to zero.
STATEMENT ENTRY (the headline workflow):
- For a COMPLETE bank/card statement, use enter_statement — not create_transactions + reconcile_account. Dry-run (default) classifies every line against the book and projects the balance tie; commit enters, claims, and reconciles atomically against the closing balance.
- Transcribe amounts and balances EXACTLY as the statement prints them (credit cards included) — the server applies the sign convention. Your judgment pass between dry-run and commit is the one step the server cannot do.
ACCOUNT REFERENCES:
- Tools accept full paths ("Expenses:Groceries"), short GUIDs ("%xxxxxxx" form), or full 32-char GUIDs.
- list_accounts emits short GUIDs at line start: "%xxxxxxx\\tAssets:Savings [BANK]" (x's are a placeholder — copy real GUIDs from list_accounts output). Reuse them — ~80% smaller than paths.
- Paths are colon-delimited, case-sensitive. Use paths when naming new accounts or reasoning about hierarchy; short GUIDs for everything else.
- Account short GUIDs: 7+ hex chars with leading "%". Transaction/split GUIDs: 8+ bare hex prefix, no marker.
ANNOTATIONS (visibility order in GnuCash's register):
- description = clean payee/name. notes = what the purchase was, interpreted (double-line view — what humans read). Bank-leg split memo = raw statement line (provenance; only visible in expanded splits).
DOUBLE-ENTRY SIGN CONVENTION:
- Positive = debit (increases Asset/Expense, decreases Liability/Income/Equity).
- Negative = credit (reverse).
- Credit card payment: checking -200, card +200. Income: checking +3000, income -3000.
INVESTMENT FLOW: create_lot → create_transactions (a one-row batch with qty/cost columns) → assign_split_to_lot → create_price → calculate_lot_gain.
SLOTS: get_account_slots / set_account_slot store per-account metadata (APR, credit limit, statement day) as strings.
BUSINESS (accounts receivable / accounts payable):
- Parties (*_party tools, party_type + ID): customer = client who pays you; vendor = supplier, contractor, or payee you pay; employee = expense-voucher claimant.
- Documents (*_document tools, document_type + ID): invoice = customer (A/R); bill = vendor (A/P); voucher = employee expense claim; credit_note = credit memo on either side (party_type required).
- Lifecycle: create_document → add_document_entry (one call per line item) → post_document (puts it on the books) → pay_document (receive a customer payment, pay a bill, refund a credit note). get_outstanding_documents is the unpaid list.
- ID counters are PER TYPE: invoice 000001 and bill 000001 can both exist. Pass document_type (and party_type for credit notes) whenever an ID could collide; an ambiguous ID is refused with the candidates listed.
OUTPUT: every tool's compact default is complete — verbose=true adds structure (JSON), not information. Compact is cheaper; prefer it unless you need machine-readable fields.
SAFETY: Reconciled splits are protected (use force=true to override). Prefer void_transaction over delete for audit trail. delete_account is blocked if account has children or transactions.
""",
)

# ---------------------------------------------------------------------------
# MODULE_GROUPS — composition aliases expanding to underlying module
# keys; the role-aligned partition (core / bookkeeper / investor;
# ``business`` is a single leaf). Expansion is single-pass — groups
# don't reference other groups; add cycle detection if nesting ever
# lands.
# ---------------------------------------------------------------------------
MODULE_GROUPS: dict[str, list[str]] = {
    # ``core`` is always-on (force-added in _apply_module_filter).
    # ``reconciliation`` belongs here: reconciliation touches money
    # and every configuration touches money — excluding it from any
    # persona cut produces a server that can't reconcile statements.
    "core": [
        "summary", "accounts", "transactions", "slots",
        "audit", "backup", "balance_sheet", "diagnostic",
        "reconciliation",
    ],
    # Everything except business: the persona that wants the whole
    # ledger, reports, planning, and investment surface but never
    # invoices anyone. Members stay separately selectable, and
    # ``investor`` remains its own group for the subset.
    "bookkeeper": [
        "reporting", "budgets", "scheduling",
        "tax_lots", "portfolio",
    ],
    # Both halves of the legacy ``investments`` module — tax-lot
    # accounting is meaningless without prices, but a multi-currency
    # household without a brokerage can still pick portfolio alone.
    "investor": [
        "tax_lots", "portfolio",
    ],
}

# Retired module names, accepted on --modules / GNUCASH_MCP_MODULES
# so a config file written for an earlier release keeps starting the
# server. ``freelancer`` and ``business_complete`` were the two halves
# of the business surface until the party/document tools went
# polymorphic; the split then reduced to a runtime gate on
# ``owner_type`` plus one report, and was merged into the single
# ``business`` leaf. Both names resolve to the whole business surface.
MODULE_ALIASES: dict[str, str] = {
    "freelancer": "business",
    "business_complete": "business",
}


# ---------------------------------------------------------------------------
# MODULE_BACKED_BY — per public module, the legacy tool-file / mixin
# names backing its tools. The public partition no longer maps 1:1
# onto files (e.g. ``transactions`` spans core.py + reconciliation.py);
# this dict tells ``_apply_module_filter`` which tool files to
# lazy-load and ``main()`` which mixins to compose. A missing entry
# means 1:1 with the module's own name.
# ---------------------------------------------------------------------------
MODULE_BACKED_BY: dict[str, set[str]] = {
    # diagnostic's one tool registers inline in server.py — no
    # backing file.
    "summary": {"core"},
    "accounts": {"core"},
    "transactions": {"core", "reconciliation"},
    "slots": {"admin"},
    "audit": {"admin"},
    "backup": {"backup"},
    "balance_sheet": {"reporting"},
    "diagnostic": set(),
    "portfolio": {"investments"},
    "tax_lots": {"investments"},
    # ``business`` is 1:1 with tools/business.py (the default).
}


TOOL_MODULES: dict[str, list[str]] = {
    # ── Core ledger sub-modules (composed via MODULE_GROUPS["core"]) ──
    "summary": [
        "get_book_summary",
    ],
    "accounts": [
        "list_accounts",
        "get_account",
        "get_balance",
        "create_account",
        "update_account",
        "move_account",
        "delete_account",
    ],
    "transactions": [
        "list_transactions",
        "get_transaction",
        "create_transactions",
        "enter_statement",
        "update_transactions",
        "delete_transaction",
        "replace_splits",
        "search_transactions",
        # Void / unvoid: the audit-preserving erasure path, paired
        # with delete_transaction.
        "void_transaction",
        "unvoid_transaction",
    ],
    "slots": [
        # Per-account metadata (APR, credit_limit, statement day).
        "get_account_slots",
        "set_account_slot",
        "delete_account_slot",
    ],
    "audit": [
        "get_audit_log",
    ],
    "backup": [
        # On-demand snapshot only; the auto-snapshot hook and staged
        # retention are always-on regardless. The store is APPEND-ONLY
        # from the model's side by design — no tool lists or deletes
        # backups (the safety net must survive model mistakes;
        # list_backups/prune_backups were removed for exactly that).
        "create_backup",
    ],
    "balance_sheet": [
        # THE canonical report; analytical reports stay in
        # ``reporting``.
        "balance_sheet",
    ],
    "diagnostic": [
        "get_server_config",
    ],
    "reconciliation": [
        "get_reconciliation_status",
        "get_unreconciled_splits",
        "set_reconcile_state",
        "reconcile_account",
    ],
    "reporting": [
        "spending_by_category",
        "income_by_source",
        "net_worth",
        "cash_flow",
        "debt_payoff_plan",
    ],
    "budgets": [
        "list_budgets",
        "get_budget",
        "create_budget",
        "set_budget_amount",
        "get_budget_report",
        "delete_budget",
    ],
    "scheduling": [
        "create_scheduled_transaction",
        "list_scheduled_transactions",
        "get_upcoming_transactions",
        "create_transaction_from_scheduled",
        "update_scheduled_transaction",
        "delete_scheduled_transaction",
    ],
    # ``investments`` split: portfolio = the multi-currency
    # primitive (commodities + prices); tax_lots = cost basis.
    "portfolio": [
        "list_commodities",
        "create_commodity",
        "create_price",
        "create_prices",
        "get_prices",
        "get_latest_price",
        "delete_price",
    ],
    "tax_lots": [
        "create_lot",
        "list_lots",
        "get_lot",
        "assign_split_to_lot",
        "calculate_lot_gain",
        "close_lot",
    ],
    # The whole business surface. Party and document tools are
    # polymorphic (customer / vendor / employee; invoice / bill /
    # voucher / credit note), so there is no customer-only half to
    # carve out — see MODULE_ALIASES for the retired split.
    "business": [
        "create_party",
        "list_parties",
        "get_party",
        "update_party",
        "delete_party",
        "create_document",
        "add_document_entry",
        "list_documents",
        "get_document",
        "post_document",
        "unpost_document",
        "pay_document",
        "delete_document",
        "get_outstanding_documents",
        "create_taxtable",
        "list_taxtables",
        "update_taxtable",
        "delete_taxtable",
        "create_billterm",
        "list_billterms",
        "create_job",
        "list_jobs",
        "update_job",
        "delete_job",
        "get_job_report",
        "apply_credit_note",
        "vendor_spending_report",
    ],
}


# Inline tools registered at import that are deliberately NOT part of
# the TOOL_MODULES partition. ``switch_book`` is a conditional
# meta-tool: registered inline like get_server_config, but kept only
# when 2+ books are configured (added to the keep set in
# _apply_module_filter), so it can't live in a static module list. The
# validators and the contract tests exclude it.
_INLINE_UNMAPPED_TOOLS: set[str] = {"switch_book"}


def _validate_module_groups() -> None:
    """Every member of a MODULE_GROUPS expansion must exist in
    TOOL_MODULES — a typo'd member would otherwise silently drop
    out of the expansion, surfacing only as "tool X not available"
    with no hint that the alias was the cause. Fires at startup
    alongside ``_validate_tool_modules``.
    """
    known = set(TOOL_MODULES.keys())
    bad: dict[str, list[str]] = {}
    for group, members in MODULE_GROUPS.items():
        missing = [m for m in members if m not in known]
        if missing:
            bad[group] = missing
    if bad:
        report = "; ".join(
            f"{g}={sorted(ms)}" for g, ms in sorted(bad.items())
        )
        raise RuntimeError(
            f"MODULE_GROUPS references unknown module(s) in "
            f"TOOL_MODULES: {report}. Add the modules to "
            f"TOOL_MODULES or correct the group definition."
        )


def _validate_tool_modules() -> None:
    """Verify every registered tool belongs to a module in TOOL_MODULES.

    Developer guard: catches the case where a tool is added in server.py
    or a tools/<module>.py file but not placed in TOOL_MODULES, and the
    case where TOOL_MODULES lists a tool that isn't defined anywhere.

    With lazy loading, extracted modules register their tools only when
    enabled — so 'phantom' (unregistered) tools from an extracted module
    are expected unless that module has been loaded. The 'unmapped'
    check still catches real typos.
    """
    all_mapped: set[str] = set()
    for tools in TOOL_MODULES.values():
        all_mapped.update(tools)

    registered = set(mcp._tool_manager._tools.keys())
    unmapped = registered - all_mapped - _INLINE_UNMAPPED_TOOLS
    if unmapped:
        raise RuntimeError(
            f"Tools registered but not in TOOL_MODULES: {sorted(unmapped)}. "
            f"Add them to the appropriate module."
        )

    # Phantom check scoped to modules whose backing files aren't
    # extracted (tools shipping at import time, not lazy-load).
    extracted = extracted_modules()
    expected_now = set()
    for mod_name, tools in TOOL_MODULES.items():
        backing = MODULE_BACKED_BY.get(mod_name, {mod_name})
        if not (backing & extracted):
            # No backing file is extracted → tools must register at
            # import time; expect them to be present already.
            expected_now.update(tools)
    phantom = expected_now - registered
    if phantom:
        raise RuntimeError(
            f"Tools in TOOL_MODULES but not registered: {sorted(phantom)}. "
            f"Remove them from TOOL_MODULES or register the tools."
        )


# Tool files whose register() has run. Tracked explicitly — an
# "any tool from this module already registered" heuristic breaks
# because modules span files (void_transaction is in Core's list
# but lives in tools/reconciliation.py; with reconciliation loaded
# first, the heuristic would skip tools/core.py entirely).
_loaded_tool_files: set[str] = set()


def _lazy_load_tool_module(module_name: str) -> None:
    """Import and register an extracted tool module if not already loaded.

    ``module_name`` is the tool-file name under ``gnucash_mcp.tools``
    (matches the legacy module name; the public TOOL_MODULES keys may
    differ post-restructure).
    """
    if module_name in _loaded_tool_files:
        return
    tool_mod = importlib.import_module(f"gnucash_mcp.tools.{module_name}")
    tool_mod.register(mcp, get_book)
    _loaded_tool_files.add(module_name)


def _reset_lazy_load_state() -> None:
    """Reset the ``_loaded_tool_files`` tracker.

    Test-only helper. Production code never calls this. Tests that
    manipulate ``mcp._tool_manager._tools`` directly (e.g. clearing it
    between cases) must also reset the lazy-load tracker, otherwise
    subsequent ``_lazy_load_tool_module`` calls become no-ops while
    the registry is empty.
    """
    _loaded_tool_files.clear()


# Snapshot of which public module names are enabled in the current
# run. Populated by ``_apply_module_filter``; read by anything that
# needs to gate behavior on module availability.
_LOADED_MODULES: set[str] = set()


def is_module_enabled(name: str) -> bool:
    """True iff the given public module is in the current run's
    enabled set. Tool wrappers call this to gate per-module behavior.
    """
    return name in _LOADED_MODULES


def _module_tool_count(name: str) -> int:
    """Tool count for a module or group name — display/help only.

    ``"all"`` counts every mapped tool. Group names expand via
    MODULE_GROUPS; leaf names count their own TOOL_MODULES entry.
    Inline conditional tools (switch_book) are not included — they
    exist outside the module partition.
    """
    if name == "all":
        return sum(len(tools) for tools in TOOL_MODULES.values())
    members = MODULE_GROUPS.get(name, [name])
    return len({t for m in members for t in TOOL_MODULES.get(m, [])})


def _apply_module_filter(modules_str: str | None) -> list[str]:
    """Enable the requested modules and remove tools not in that set.

    For extracted modules this also lazy-imports the matching
    ``gnucash_mcp/tools/<name>.py`` and calls its ``register()``
    function — so disabled extracted modules never parse their tool
    definitions.

    Args:
        modules_str: Comma-separated module/group names, ``"all"``,
            or ``None`` (core only).

    Returns:
        Sorted list of TOOL_MODULES sub-module names that were
        actually loaded. ``_LOADED_MODULES`` (the global) holds the
        same set plus the group names that expanded into it, so
        ``is_module_enabled("core")`` works alongside
        ``is_module_enabled("transactions")``.
    """
    if modules_str is None:
        requested = {"core"}
    else:
        requested = {m.strip() for m in modules_str.split(",")}
    # Retired names map to their successor before validation, so an
    # old config file neither fails fast nor loads a partial surface.
    requested = {MODULE_ALIASES.get(m, m) for m in requested}

    # Fail fast on unknown names — a stderr warning + partial load
    # is silent in practice (Claude Desktop buries MCP stderr), so
    # a typo'd ``--modules=bookeeper`` would just look like missing
    # tools. Same principle as ``extra="forbid"`` on tool kwargs.
    # Validation runs BEFORE the ``all`` check: ``all`` is a
    # loading instruction, not a validation bypass.
    known = set(TOOL_MODULES.keys()) | set(MODULE_GROUPS.keys())
    unknown = requested - known - {"all"}
    if unknown:
        # did-you-mean via difflib — close enough without a
        # Levenshtein dependency.
        import difflib
        lines = ["Unknown module name(s) on --modules / GNUCASH_MCP_MODULES:"]
        for bad in sorted(unknown):
            matches = difflib.get_close_matches(
                bad, sorted(known), n=1, cutoff=0.6,
            )
            if matches:
                lines.append(f"  - {bad!r}  (did you mean {matches[0]!r}?)")
            else:
                lines.append(f"  - {bad!r}")
        lines.append("")
        lines.append(
            f"Valid names: {', '.join(sorted(known))}, all"
        )
        lines.append("")
        lines.append(
            "Fix the typo and restart the server. Partial-load "
            "was the previous behavior; v1.3 fails fast so "
            "configuration errors surface at startup instead "
            "of as missing tools downstream."
        )
        message = "\n".join(lines)
        print(message, file=sys.stderr)
        raise SystemExit(2)

    if "all" in requested:
        enabled_modules = set(TOOL_MODULES.keys())
        groups_used: list[str] = ["all"]
    else:
        # core is always-on — force-add before group expansion.
        requested.add("core")

        # Single-pass group expansion (flat partition).
        enabled_modules: set[str] = set()
        groups_used = []
        for name in requested:
            if name in MODULE_GROUPS:
                enabled_modules.update(MODULE_GROUPS[name])
                groups_used.append(name)
            else:
                enabled_modules.add(name)

    # Drop names a stale group def may have introduced.
    enabled_modules &= set(TOOL_MODULES.keys())

    # Group-aware display string for get_server_config:
    # ``group[member1, ...]``, standalone sub-modules bare.
    accounted_for: set[str] = set()
    display_parts: list[str] = []
    for group_name in sorted(groups_used):
        if group_name == "all":
            display_parts.append("all")
            accounted_for.update(enabled_modules)
            continue
        members = sorted(MODULE_GROUPS.get(group_name, []))
        display_parts.append(f"{group_name}[{', '.join(members)}]")
        accounted_for.update(members)
    standalone = sorted(enabled_modules - accounted_for)
    display_parts.extend(standalone)
    _server_state["modules_display"] = ", ".join(display_parts)

    # Lazy-load each enabled module's extracted backing files.
    backing_files: set[str] = set()
    for mod_name in enabled_modules:
        backing_files.update(
            MODULE_BACKED_BY.get(mod_name, {mod_name})
        )
    extracted = extracted_modules()
    for file_name in sorted(backing_files):
        if file_name in extracted:
            _lazy_load_tool_module(file_name)

    # Build the set of tool names to keep
    keep: set[str] = set()
    for mod_name in sorted(enabled_modules):
        keep.update(TOOL_MODULES[mod_name])

    # switch_book is an inline meta-tool outside the module partition;
    # keep it only when there are 2+ books to switch between. Otherwise
    # the removal pass below drops it (single-book sessions have
    # nothing to switch to).
    if multi_book_active():
        keep.add("switch_book")

    # Remove tools not in the keep set (covers server.py-registered tools
    # that belong to non-enabled modules, and any stale entries)
    for tool_name in list(mcp._tool_manager._tools.keys()):
        if tool_name not in keep:
            mcp.remove_tool(tool_name)

    # Snapshot for is_module_enabled; fully-loaded groups register
    # too so group and sub-module checks both work.
    _LOADED_MODULES.clear()
    _LOADED_MODULES.update(enabled_modules)
    for group_name, members in MODULE_GROUPS.items():
        if set(members) <= enabled_modules:
            _LOADED_MODULES.add(group_name)

    _apply_tool_annotations()

    return sorted(enabled_modules)


# ---------------------------------------------------------------------------
# MCP ToolAnnotations — derived from the @audit_log declaration each
# tool already carries, not from a second per-tool table that could
# drift. classification="read" → readOnlyHint; write operations map
# through _WRITE_VERB_HINTS. openWorldHint is False across the board:
# every tool operates on a closed local book, never the network.
# ---------------------------------------------------------------------------

# operation verb → (destructiveHint, idempotentHint).
# destructive means "modifies or removes EXISTING book data";
# purely additive writes (new entities, new transactions) are False.
# idempotent means "repeating the same call adds nothing further":
# overwrites and removals converge, additions accumulate.
_WRITE_VERB_HINTS: dict[str, tuple[bool, bool]] = {
    "create": (False, False),
    "create_batch": (False, False),
    "create_from_scheduled": (False, False),
    "delete": (True, True),
    "delete_slot": (True, True),
    "set_slot": (True, True),
    "update_batch": (True, True),
    "update": (True, True),
    "void": (True, True),
    "unvoid": (True, True),
    "unpost": (True, True),        # removes the posting transaction
    "set_state": (True, True),
    "replace_splits": (True, True),
    "reconcile": (True, True),
    # Statement entry adds transactions but also claims and
    # reconciles EXISTING splits (annotations + state) — destructive.
    # Repeating the same commit refuses on the opening precondition
    # (the base moved), adding nothing further.
    "enter": (True, True),
    "post": (False, True),         # additive; re-post errors, adds nothing
    "pay": (False, False),         # paying twice records two payments
    "apply": (False, False),
}

# Inline tools registered without @audit_log. switch_book mutates
# server state (the active book), not book data.
_INLINE_TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "get_server_config": ToolAnnotations(
        readOnlyHint=True, openWorldHint=False,
    ),
    "switch_book": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=False,
    ),
}


def _derive_tool_annotations(name: str, fn) -> "ToolAnnotations | None":
    """Annotations for one registered tool, or None if underivable."""
    if name in _INLINE_TOOL_ANNOTATIONS:
        return _INLINE_TOOL_ANNOTATIONS[name]
    meta = getattr(fn, "__audit_meta__", None)
    if meta is None:
        return None
    if meta["classification"] == "read":
        return ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    destructive, idempotent = _WRITE_VERB_HINTS.get(
        meta["operation"] or "", (True, False),  # unknown verb: safest hints
    )
    return ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=destructive,
        idempotentHint=idempotent,
        openWorldHint=False,
    )


def _apply_tool_annotations() -> None:
    """Set ToolAnnotations on every registered tool.

    Runs at the end of _apply_module_filter — the chokepoint every
    enabled tool passes through — so lazy-loaded and inline tools
    alike are annotated before any client lists them. Tools without
    a derivable classification are left as-is; the contract test
    (TestToolAnnotations) is the loud gate for that.
    """
    for name, tool in mcp._tool_manager._tools.items():
        ann = _derive_tool_annotations(name, tool.fn)
        if ann is not None:
            tool.annotations = ann


# Runtime server state — populated by main(), read by get_server_config tool
_server_state: dict = {}

# ── Multi-book registry ────────────────────────────────────────────
# GNUCASH_BOOK_PATH may hold a single path OR an os.pathsep-separated
# list (``:`` on POSIX, ``;`` on Windows — the PATH convention).
# The server keeps one "current" book and switches between them
# in-session via the switch_book tool (no restart, no re-registration —
# every tool calls get_book() per operation, so repointing _book is
# transparent to all of them).
#
# - _book_paths:    resolved, validated paths in declared order.
# - _current_path:  the active book's resolved path.
# - _book_registry: lazy instance cache keyed by resolved-path str, so
#                   re-selecting a book reuses its instance (and its
#                   GUID-prefix caches).
# - _book:          the CURRENT instance. Resetting it to None is the
#                   re-init point tests rely on.
#
# _book is an UNLOCKED global read by get_book() and written by
# switch_book. That is safe only while every tool is a sync function
# and the installed MCP SDK runs sync tools inline on the event loop
# (mcp's FuncMetadata does; standalone fastmcp 2.x thread-pools them
# instead). Under that scheduling, a whole tool call — audit staging
# included — is atomic with respect to switch_book. If a tool ever
# becomes async, or the SDK changes, reads of _book mid-call can see
# a different book than the call started on (cross-book audit
# attribution, wrong-book writes). test_all_tools_are_sync in
# tests/test_modules.py pins our half of that contract.
_book_paths: list[Path] = []
_current_path: Path | None = None
_book_registry: dict[str, GnuCashBook] = {}
_book = None
# The exact GNUCASH_BOOK_PATH string _book_paths was derived from (or
# mirrored into). get_book() re-parses the env ONLY when the live value
# differs from this — re-splitting our own mirror would corrupt any
# validated path containing os.pathsep and re-stat every book.
_book_paths_source: str | None = None

# ── Database-backed books ─────────────────────────────────────────
# GNUCASH_BOOK_URI / --book-uri serve a book GnuCash keeps in a
# database (PostgreSQL, MySQL) instead of a SQLite file. It is
# mutually exclusive with the path interface and holds exactly ONE
# book: multi-book is an os.pathsep list of FILES, and switch_book
# matches on filenames, neither of which a connection string has. So
# ``_book_paths`` stays empty in URI mode — which is also what keeps
# multi_book_active() False, switch_book unregistered, and the
# ruling-6 write disarm inactive, with no special-casing in any of
# them.
_BOOK_URI_ENV = "GNUCASH_BOOK_URI"
_book_uri: str | None = None

# ── Restart safety (Sabine battery ruling 6, 2026-08-31) ──────────
# A client config reload restarts this process SILENTLY mid-session:
# the LLM may still believe it is on the book it switched to, while
# the active book has reset to the first configured entry — the next
# write lands in the wrong ledger. Process-global state is the
# detection mechanism on purpose: a fresh process IS the event.
#
# - _startup_notice_pending: the first tool result of every process
#   carries a one-line notice naming the active book.
# - _writes_armed: None = undetermined; determined at first use.
#   Single-book configs arm permanently (there is no wrong ledger).
#   Multi-book configs start DISARMED — mutating tools refuse until
#   switch_book (including a no-op "Already on" call) confirms the
#   target. safe_tool consults the gate before @audit_log runs, so
#   a refused write never consumes rate-limit tokens, never triggers
#   auto-backup, and never stages audit state.
_startup_notice_pending: bool = True
_writes_armed: bool | None = None


def _configured_paths() -> list[Path]:
    """The configured book paths, without mutating the get_book()
    globals: returns ``_book_paths`` when populated, else parses the
    env directly. The restart-safety helpers may run before any tool
    has called get_book(), so they can't rely on the globals being
    warm. Unset/invalid env → [] (the tool body will surface the
    real error itself)."""
    if _book_paths:
        return _book_paths
    try:
        return _parse_book_paths(os.environ.get("GNUCASH_BOOK_PATH"))
    except Exception:
        return []


def _determine_writes_armed() -> bool:
    """Resolve (and cache) the disarm state on first use.

    Caches ONLY when the book config is actually visible
    (release-review finding 6): _configured_paths() returns [] both
    for an unset env and for a transiently unresolvable path (cloud
    sync, unmounted volume), and permanently caching armed=True off
    that blank would disable the multi-book disarm for the process —
    a wrong-ledger write sailing through minutes later when the
    mount returns. An empty view arms THIS call (there is nothing to
    gate against) but leaves the verdict undetermined, so the gate
    re-asks until the config can be seen. main()-run servers
    fail-fast on bad paths before serving; this guards the entry
    points that skip main() (mcp dev, tests, SDK embedding).
    """
    global _writes_armed
    if _writes_armed is None:
        paths = _configured_paths()
        if not paths:
            return True  # fail open for this call, but don't cache
        _writes_armed = len(paths) < 2
    return _writes_armed


def _write_gate_message() -> str | None:
    """Refusal text while mutating tools are disarmed, else None.

    Ruling 6 piece 2: with 2+ books configured, a process start
    disarms every write-classified tool until switch_book confirms
    which ledger the session means to be in.
    """
    if _determine_writes_armed():
        return None
    paths = _configured_paths()
    active = _current_path if _current_path else (
        paths[0] if paths else None
    )
    active_name = active.name if active else "unknown"
    available = ", ".join(p.name for p in paths)
    # Addressed to the calling model: the fix is one tool call it
    # can make itself, so the copy names the call and the retry —
    # the user should never have to notice this exchange happened.
    return (
        f"Write blocked — the server (re)started and the active "
        f"book reset to {active_name!r}, which may not be the book "
        f"this session was writing to. Call switch_book with the "
        f"intended book ({active_name!r} itself is a valid "
        f"confirmation), then retry this call. Available books: "
        f"{available}."
    )


def _mutation_book_stamp() -> str | None:
    """Ruling 6 piece 3: the filename every mutating response should
    name as the book it wrote to. None on single-book configs — with
    one ledger there is no ambiguity for the stamp to resolve, and
    every response byte must earn its keep."""
    if len(_configured_paths()) < 2:
        return None
    return _current_path.name if _current_path else None


def _consume_startup_notice() -> str | None:
    """Ruling 6 piece 1: one-line notice for the first tool result
    of this process, naming the active book. Returns None after the
    first call (and when no book is configured at all)."""
    global _startup_notice_pending
    if not _startup_notice_pending:
        return None
    _startup_notice_pending = False
    paths = _configured_paths()
    active = _current_path if _current_path else (
        paths[0] if paths else None
    )
    if active is None:
        # A database book has no path, but a bounce is just as
        # invisible there — the notice is how a bookkeeper knows one
        # took. Password-masked, like everywhere a book is named.
        if _book_uri:
            return (
                f"ℹ GnuCash MCP server (re)started — active book: "
                f"{_book_display_name(_book_uri)}."
            )
        return None
    if len(paths) >= 2 and not _determine_writes_armed():
        # Coaching for the calling model, not the user: perform the
        # confirmation as part of the opening turn so the person
        # never has to notice it happened.
        return (
            f"⚠ Server (re)started — active book reset to "
            f"{active.name}. Writes are disarmed: before your next "
            f"write, confirm the intended book with switch_book "
            f"(confirming {active.name} itself works). Account "
            f"names and GUIDs from before this notice may belong "
            f"to a different book."
        )
    return (
        f"ℹ GnuCash MCP server (re)started — active book: "
        f"{active.name}."
    )

# Effective logging mode. Seeded from env at import; main() may widen
# it via the --debug / --noaudit CLI flags. switch_book reads these to
# re-point logging at the newly-active book.
_logging_debug: bool = False
_logging_audit: bool = True

# Class used to construct the book — set by main() to match enabled modules.
# Defaults to the "all modules" class so tests and direct imports still work.
_book_class: type = GnuCashBook


class _BookPathError(FileNotFoundError):
    """Invalid GNUCASH_BOOK_PATH entry (missing file / not a file /
    duplicate filename).

    Subclasses FileNotFoundError so a missing book surfaces at runtime
    with the same ``file_not_found`` error_type the single-book path
    always produced (the book constructor raised FileNotFoundError).
    main() catches the specific type to fail fast with SystemExit at
    startup. The *unset/empty* env case is a plain ValueError instead
    — that path's "GNUCASH_BOOK_PATH ... not set" contract predates
    multi-book and is never reached from main() (which guards on a
    non-empty value first).
    """


def _parse_book_paths(value: str | None) -> list[Path]:
    """Parse GNUCASH_BOOK_PATH (one path, or an os.pathsep-separated list).

    The separator is ``os.pathsep`` — ``:`` on POSIX, ``;`` on Windows
    — the same convention PATH/PYTHONPATH use. Comma was rejected as a
    separator because it is a common filename character (a book named
    ``financials, invoicing.gnucash`` would have mis-split, and no
    shell escaping could prevent it — the shell can't signal "this
    separator byte is literal" to a downstream parser). The one
    residual limit, a literal ``os.pathsep`` inside a path, is rare and
    identical to PATH's own constraint.

    Splits on ``os.pathsep``, strips, drops empties, and resolves each
    entry to an absolute path that must exist and be a regular file.

    Raises:
        ValueError: value unset or empty.
        _BookPathError: any entry missing or not a regular file; or two
            entries sharing a filename (basename collisions make
            switch_book's prefix matching ambiguous).
    """
    if not value or not value.strip():
        raise ValueError(
            "GNUCASH_BOOK_PATH environment variable not set"
        )
    raw = [p.strip() for p in value.split(os.pathsep) if p.strip()]
    if not raw:
        # Separator-only (e.g. ":") is an invalid VALUE, not an unset
        # variable — _BookPathError so both fail-fast sites (import
        # block and main()) catch it instead of an uncaught
        # ValueError traceback.
        raise _BookPathError(
            "Invalid GNUCASH_BOOK_PATH: contains only separators, "
            "no paths"
        )
    return _validate_book_paths(raw)


def _validate_book_paths(
    raw: list[str], *, source: str = "GNUCASH_BOOK_PATH"
) -> list[Path]:
    """Resolve and validate a list of book path strings.

    The single chokepoint for inbound book lists — both the
    GNUCASH_BOOK_PATH env var (via _parse_book_paths) and the --book
    CLI argument land here, so existence, regular-file, and
    filename-stem uniqueness rules cannot diverge between the two
    interfaces. ``source`` names the interface in error messages.

    Empty entries are dropped rather than resolved — an MCPB host
    expanding an unset multi-file config could hand --book an empty
    string, and ``Path("").resolve(strict=True)`` would otherwise
    "find" the working directory.
    """
    raw = [p for p in (s.strip() for s in raw) if p]
    if not raw:
        raise _BookPathError(f"Invalid {source}: no paths given")
    paths: list[Path] = []
    errors: list[str] = []
    for p in raw:
        try:
            resolved = Path(p).resolve(strict=True)
        except (FileNotFoundError, OSError):
            errors.append(f"  - {p!r}: not found")
            continue
        if not resolved.is_file():
            errors.append(f"  - {p!r}: not a regular file")
            continue
        paths.append(resolved)

    # Filenames must be unique — switch_book matches on them, and it
    # matches case-INSENSITIVELY, so uniqueness must be checked the
    # same way: Ledger.gnucash + ledger.gnucash would make every
    # prefix ambiguous and the second book permanently unswitchable.
    # STEMS must be unique too (also case-insensitively): backup
    # state files, retention scoping, and backup filenames are all
    # keyed by stem, so ledger.gnucash + ledger.xac sharing a
    # GNUCASH_LOG_DIR would share .state-ledger.json and prune each
    # other's snapshots — the cross-book data-loss class the stem
    # scoping exists to prevent.
    seen: dict[str, Path] = {}
    for path in paths:
        stem_key = path.stem.lower()
        if stem_key in seen:
            errors.append(
                f"  - duplicate book filename stem {path.stem!r}: "
                f"{seen[stem_key]} and {path} (book filename stems "
                f"must be unique, case-insensitively — switch_book "
                f"matches by name and backups are scoped by stem)"
            )
        else:
            seen[stem_key] = path

    if errors:
        raise _BookPathError(
            f"Invalid {source}:\n" + "\n".join(errors)
        )
    return paths


def _parse_book_uri(
    value: str | None, *, source: str = _BOOK_URI_ENV
) -> str:
    """Validate a database connection string for use as the book.

    The chokepoint both interfaces (the env var and --book-uri) land
    on, so their acceptance rules cannot drift. Returns the stripped
    URI.

    Raises:
        _BookPathError: unset, empty, or not a parseable SQLAlchemy
            URL.
    """
    if not value or not value.strip():
        raise _BookPathError(f"Invalid {source}: no connection string given")
    try:
        _parse_book_url(value)
    except ValueError as e:
        raise _BookPathError(f"Invalid {source}: {e}") from None
    return value.strip()


def _book_uri_warnings(uri: str) -> list[str]:
    """Non-fatal notes about a URI config, for stderr at startup.

    A ``sqlite:`` URI is accepted rather than rejected — it is a real
    SQLAlchemy URL and refusing it would be arbitrary — but it costs
    the user every file-shaped feature (automatic and manual backups
    above all) for no gain, because GNUCASH_BOOK_PATH serves the same
    file with them. Saying so once at startup is cheaper than the
    support question later.
    """
    try:
        backend = _parse_book_url(uri).get_backend_name()
    except ValueError:
        return []
    if backend != "sqlite":
        return []
    return [
        f"Note: {_BOOK_URI_ENV} names a SQLite file, which disables "
        f"automatic and manual backups (they snapshot files, and a "
        f"URI book is treated as a database). To keep backups, serve "
        f"the same file with GNUCASH_BOOK_PATH instead."
    ]


def _install_book_uri(uri: str, *, activate: bool) -> None:
    """Install ``uri`` as the single active book.

    The URI-mode counterpart of ``_install_book_list``, owning the
    same invariant set: the globals, the env mirror get_book() reads
    back, and (when ``activate``) logging activation.
    """
    global _book_uri, _book, _book_paths, _current_path, _book_paths_source
    _book_uri = uri
    _book_paths = []
    _current_path = None
    _book = None
    _book_paths_source = None
    os.environ[_BOOK_URI_ENV] = uri
    # Clear the path mirror too. main() has already decided the URI
    # wins (and said so on stderr); leaving GNUCASH_BOOK_PATH set
    # would make the environment describe a config that isn't
    # running, and any later re-entry would read it as the
    # both-are-set error.
    os.environ.pop("GNUCASH_BOOK_PATH", None)
    if activate:
        _activate_logging(BookSource.from_uri(uri))


def _install_book_list(paths: list[Path], *, activate: bool) -> None:
    """Install ``paths`` as the active book list.

    The single owner of the book-list invariant triple — the
    ``_book_paths``/``_current_path`` globals, the GNUCASH_BOOK_PATH
    env mirror, and (when ``activate``) logging activation. Every
    composition site (--book args, the env var, demo append, and any
    future source) must route here rather than hand-sync the triple.

    The mirror exists because get_book() re-reads the env whenever
    ``_book`` is reset; the mirrored string is also cached in
    ``_book_paths_source`` so get_book() can tell "the value I
    mirrored" from a genuinely swapped one — re-splitting our own
    mirror on os.pathsep would shatter a validated path that happens
    to contain the separator (a ``Budget: 2026.gnucash`` picked in
    the bundle's file dialog).

    ``_current_path`` survives when it appears in the new list (demo
    append behind an active book); otherwise it resets to the first
    entry and the cached ``_book`` instance is dropped.

    Pass ``activate=True`` when this install is the moment logging
    should (re-)point at the current book: books arriving via CLI
    (the import-time logging block never saw them), pure demo mode,
    or CLI logging flags changing the effective modes.
    """
    global _book_paths, _current_path, _book, _book_paths_source, _book_uri
    _book_paths = list(paths)
    if _current_path not in _book_paths:
        _current_path = _book_paths[0]
        _book = None
    mirrored = os.pathsep.join(str(p) for p in _book_paths)
    os.environ["GNUCASH_BOOK_PATH"] = mirrored
    _book_paths_source = mirrored
    # Symmetric to _install_book_uri clearing the path mirror: the
    # installed mode owns the environment, so get_book()'s URI branch
    # cannot fire off a variable this config isn't using.
    _book_uri = None
    os.environ.pop(_BOOK_URI_ENV, None)
    if activate:
        _activate_logging(_current_path)


def _apply_book_args(book_args: list[str]) -> None:
    """Install --book CLI paths as the active book list.

    Args win over GNUCASH_BOOK_PATH. Always activates logging: when
    the books arrive via CLI, the import-time logging block never ran
    (it reads the env, which was unset or different at import) — and
    main() folds CLI logging flags into the effective modes before
    calling here, so the activation sees the final debug/audit state.
    """
    _install_book_list(
        _validate_book_paths(book_args, source="--book"),
        activate=True,
    )


def _require_log_dir_for_uri() -> None:
    """Refuse to serve a DB book with logging on but nowhere to put it.

    Audit and debug files live beside the book: ``resolve_mcp_dir``
    derives ``{book}.mcp`` from the book file's own directory. A
    connection string has no directory, and defaulting to the process
    CWD would scatter a bookkeeping audit trail into whatever folder
    the MCP host happened to launch from — findable by nobody, and
    different on the next launch.

    GNUCASH_LOG_DIR already supplies exactly the missing piece (it
    resolves to a per-book ``{log_dir}/{name}.mcp`` subdirectory), so
    URI mode requires it whenever either log is enabled. With both
    disabled there is nothing to place and the check is skipped.

    Raises:
        _BookPathError: logging enabled and GNUCASH_LOG_DIR unset.
    """
    if not (_logging_audit or _logging_debug):
        return
    if os.environ.get("GNUCASH_LOG_DIR", "").strip():
        return
    raise _BookPathError(
        f"{_BOOK_URI_ENV} needs GNUCASH_LOG_DIR. A database book has "
        f"no directory to keep its audit and debug logs beside, and "
        f"defaulting to the working directory would hide the audit "
        f"trail somewhere different on every launch. Set "
        f"GNUCASH_LOG_DIR to a directory you keep (for example "
        f"~/gnucash-mcp-logs), or start with --noaudit and "
        f"GNUCASH_MCP_DEBUG unset to run without logs."
    )


def _demo_book_paths() -> list[Path]:
    """Bundled demo books to serve alongside the user's own.

    The MCPB manifest sets GNUCASH_DEMO_DIR to the bundle's samples/
    directory and maps the "Include demo books" checkbox onto
    GNUCASH_DEMO_BOOKS. Returns the directory's *.gnucash files in
    sorted order (Alex first, alphabetically) when the toggle is
    truthy; [] when the toggle is absent/false or the directory is
    unset or missing — a broken demo must degrade, never brick the
    user's real books.

    Raises ValueError on an unparseable toggle value (fail fast,
    same contract as the GNUCASH_ENABLE_* toggles).
    """
    if not _parse_env_toggle("GNUCASH_DEMO_BOOKS"):
        return []
    demo_dir = os.environ.get("GNUCASH_DEMO_DIR")
    if not demo_dir or not demo_dir.strip():
        return []
    d = Path(demo_dir).expanduser()
    if not d.is_dir():
        print(
            f"Note: demo books enabled but {d} is not a directory; "
            "continuing without them.",
            file=sys.stderr,
        )
        return []
    # A single ".gnucash" only: opening a demo in GnuCash writes
    # timestamped backups (x.gnucash.20260823120000.gnucash) beside
    # it, which match the glob and would balloon the roster with
    # near-identical books and make switch_book prefixes ambiguous.
    return sorted(
        p.resolve() for p in d.glob("*.gnucash")
        if p.is_file() and p.name.count(".gnucash") == 1
    )


def _append_demo_books() -> None:
    """Append bundled demo books to the active book list.

    Demos always follow the user's own books, so the user's first
    pick stays the startup default. A demo whose filename stem
    collides with a configured book is skipped with a stderr note
    rather than tripping the stem-uniqueness fail-fast — the demo is
    an optional extra and must not brick startup over a name. When
    no user books are configured at all, the demos alone become the
    book list (pure demo mode) and logging activates on the first.
    List installation (globals, env mirror, activation) is
    _install_book_list's job.
    """
    if _book_uri:
        # Nothing to append to: URI mode holds one book and
        # get_book() never consults _book_paths. Silent rather than a
        # note — a bundle install that leaves the demo checkbox on
        # while pointing at a database hasn't done anything wrong.
        return
    demos = _demo_book_paths()
    if not demos:
        return
    seen = {p.stem.lower() for p in _book_paths}
    added: list[Path] = []
    for p in demos:
        if p.stem.lower() in seen:
            print(
                f"Note: bundled demo book {p.name} skipped — a "
                "configured book shares its filename.",
                file=sys.stderr,
            )
            continue
        # Same degrade rule for format: a corrupted or XML demo
        # (truncated extension update, stray file in the demo dir)
        # is skipped, never fatal — main()'s fatal format check runs
        # on USER books only, before demos are appended.
        if _book_format_error(p) is not None:
            print(
                f"Note: bundled demo book {p.name} skipped — not a "
                "readable SQLite book.",
                file=sys.stderr,
            )
            continue
        seen.add(p.stem.lower())
        added.append(p)
    if not added:
        return
    demo_only = not _book_paths
    _install_book_list(_book_paths + added, activate=demo_only)


_SQLITE_MAGIC = b"SQLite format 3\x00"


def _book_format_error(path: Path) -> str | None:
    """Detect a non-SQLite book at startup; return a message a
    non-developer can act on, or None when the header looks right.

    The #1 predictable mistake in the bundle's file picker is a book
    saved in GnuCash's XML format (uncompressed ``<?xml`` or the
    gzip default) — piecash would otherwise fail on it at first tool
    call with a DatabaseError a non-developer can't decode.
    Unreadable files return None: the real open surfaces its own
    error with the existing error_type contract.

    A SQLite file is then asked for its ``versions`` table
    (``_book_tables_error``): a file that is not a GnuCash book, or
    one last saved by GnuCash 2.6, used to pass startup and fail
    every tool call with piecash's bare "Unsupported table versions"
    (adversarial review 2026-09-30, FC-14).

    A path with a ``?`` in it is refused by name first: piecash
    builds an unescaped ``sqlite:///`` URI from it, reads the rest as
    a query string, and every tool call then failed with "Database …
    does not exist" (scoped review 2026-10-05, S-9).
    """
    if "?" in str(path):
        return (
            f"The path to {path.name} contains a '?', which the "
            "database library this server uses cannot open. Rename "
            "the file, or the folder it is in, without the '?', then "
            "point the server at the new path."
        )
    try:
        with open(path, "rb") as fh:
            head = fh.read(len(_SQLITE_MAGIC))
    except OSError:
        return None
    if head.startswith(_SQLITE_MAGIC):
        return _book_tables_error(path)
    if head.startswith(b"\x1f\x8b") or head.lstrip().startswith(b"<?xml"):
        return (
            f"{path.name} is in GnuCash's XML format. Open it in "
            "GnuCash and use File > Save As with the sqlite3 format, "
            "then pick the new file."
        )
    return (
        f"{path.name} does not look like a GnuCash book in SQLite "
        "format (unrecognized file header). In GnuCash, use "
        "File > Save As with the sqlite3 format, then pick the "
        "new file."
    )


def _book_tables_error(path: Path) -> str | None:
    """Would piecash open this SQLite file's tables? The same
    comparison piecash makes at open (``version_supported``, the
    "Gnucash" rows aside), made once at startup so the answer comes
    with something to do about it. None when the tables are a set
    the server reads, and None when the file cannot be read at all:
    the real open reports that."""
    import sqlite3
    from urllib.parse import quote

    from piecash.core.session import version_supported

    try:
        con = sqlite3.connect(
            f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1,
        )
        try:
            has_table = con.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'versions'"
            ).fetchone()
            rows = con.execute(
                "SELECT table_name, table_version FROM versions"
            ).fetchall() if has_table else None
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if rows is None:
        return (
            f"{path.name} is a SQLite file but not a GnuCash book (it "
            "has no versions table). Pick the file GnuCash saves, in "
            "the sqlite3 format."
        )
    book = {
        name: version for name, version in rows if "Gnucash" not in name
    }
    matched = None
    for release, tables in version_supported.items():
        if book == {k: v for k, v in tables.items() if "Gnucash" not in k}:
            matched = release
            break
    if matched is not None and matched != "2.6":
        return None
    if matched == "2.6":
        return (
            f"{path.name} was last saved by GnuCash 2.6 or older, and "
            "its tables are in a form this server does not read. Open "
            "it in GnuCash 3 or later and save it once; that upgrades "
            "the file."
        )
    newest = version_supported[list(version_supported)[-1]]
    differing = sorted(
        name for name in set(book) | {
            k for k in newest if "Gnucash" not in k
        }
        if book.get(name) != newest.get(name)
    )
    return (
        f"{path.name} has GnuCash tables in versions this server does "
        f"not read ({', '.join(differing[:6])}"
        f"{', ...' if len(differing) > 6 else ''}). Open it in a "
        "current GnuCash and save it, then try again."
    )


def _registry_key(source) -> str:
    """The ``_book_registry`` key for a Path or BookSource.

    The single derivation — ``_book_for`` writes it and
    ``_switch_book_impl``'s already-on-this-book check reads it, and
    they must not drift. (They did, briefly: the key became the
    source URI while the reader still built ``str(path)``, so every
    no-op switch took the full context-reset path instead of the
    cheap "Already on" one.)
    """
    if isinstance(source, BookSource):
        return source.uri
    return BookSource.from_path(source).uri


def _book_for(source) -> GnuCashBook:
    """Get-or-create the cached book instance for a book source.

    Accepts a resolved Path (every pre-existing caller, tests
    included) or a :class:`BookSource`. Keyed by ``_registry_key``,
    which is 1:1 with the path for file books and is the only
    available identity for database books.
    """
    if not isinstance(source, BookSource):
        source = BookSource.from_path(source)
    key = _registry_key(source)
    inst = _book_registry.get(key)
    if inst is None:
        inst = _book_class(source)
        _book_registry[key] = inst
    return inst


def multi_book_active() -> bool:
    """True when more than one valid book path is configured.

    Read by tool wrappers (e.g. get_book_summary) to decide whether to
    surface the current-book marker, and by _apply_module_filter to
    gate switch_book's visibility.
    """
    return len(_book_paths) > 1


def get_book():
    """Get or create the current GnuCashBook instance.

    Honors an os.pathsep-separated GNUCASH_BOOK_PATH: when no book is
    selected yet, the first valid path becomes current. switch_book
    repoints the selection mid-session. Resetting ``_book`` to None
    forces re-initialization from the environment — the reset point
    tests rely on.
    """
    global _book, _current_path, _book_paths, _book_paths_source, _book_uri
    if _book is None and (_book_uri or os.environ.get(_BOOK_URI_ENV)):
        # URI mode short-circuits the whole path pipeline: one book,
        # no list to select from, nothing to re-stat. The env re-read
        # mirrors the path branch below so a test that swaps
        # GNUCASH_BOOK_URI and resets _book picks up the new value.
        _book_uri = _parse_book_uri(
            os.environ.get(_BOOK_URI_ENV) or _book_uri
        )
        _book = _book_for(BookSource.from_uri(_book_uri))
        return _book
    if _book is None:
        # Re-read the env so a test that swapped GNUCASH_BOOK_PATH and
        # reset _book picks up the new value — but ONLY when the value
        # actually differs from the one _book_paths came from.
        # Re-splitting our own mirror would corrupt a validated path
        # containing os.pathsep and re-stat every book per reset.
        env_val = os.environ.get("GNUCASH_BOOK_PATH")
        if not _book_paths or env_val != _book_paths_source:
            _book_paths = _parse_book_paths(env_val)
            _book_paths_source = env_val
        if _current_path not in _book_paths:
            _current_path = _book_paths[0]
        _book = _book_for(_current_path)
    return _book


def _activate_logging(target) -> None:
    """(Re-)point audit/debug logging at ``target``.

    Takes a Path (file books, and every pre-existing caller) or a
    :class:`BookSource`. A DB book has no path, so it supplies a
    synthetic ``log_name`` — ``{database}.gnucash`` — which
    ``resolve_mcp_dir`` turns into the same ``{name}.mcp``
    subdirectory layout file books get under GNUCASH_LOG_DIR.

    Used on book switch so each book's writes land in its own
    .mcp/audit trail. setup_logging clears its handlers on every call,
    so repeated invocations don't stack handlers — and with both
    modes off it clears WITHOUT reinstalling, which is why this call
    is unconditional: a --noaudit startup must tear down handlers the
    import-time block already installed, not skip past them.
    """
    setup_logging(
        book_path=(
            target.log_name if isinstance(target, BookSource)
            else str(target)
        ),
        debug=_logging_debug,
        audit=_logging_audit,
        get_book=get_book,
        display_name=(
            target.display_name if isinstance(target, BookSource)
            else None
        ),
    )


def _book_orientation(book_instance) -> str:
    """One-line snapshot of a book for post-switch reorientation:
    ``N transactions | N customers | N vendors | N employees | CUR
    base currency``.

    Transactions exclude scheduled-transaction template recipes (the
    same filter get_book_summary uses, so the counts agree). Business
    counts are omitted when zero so personal books stay uncluttered.
    Best-effort — a locked or unreadable book yields a soft fallback
    rather than failing the switch.
    """
    try:
        with book_instance.open(readonly=True) as book:
            template_guids = book_instance._template_account_guids(book)
            txns = sum(
                1 for t in book.transactions
                if not book_instance._is_template_transaction(
                    t, template_guids
                )
            )
            parts = [f"{txns:,} transaction{'s' if txns != 1 else ''}"]
            for label, coll in (
                ("customer", book.customers),
                ("vendor", book.vendors),
                ("employee", book.employees),
            ):
                n = len(coll)
                if n:
                    parts.append(f"{n} {label}{'s' if n != 1 else ''}")
            cur = book.default_currency
            parts.append(f"{cur.mnemonic if cur else '?'} base currency")
            return " | ".join(parts)
    except Exception:
        return "(book ready; orientation snapshot unavailable)"


def _switch_book_impl(name: str) -> str:
    """Make the book whose filename uniquely prefix-matches ``name``
    the current book. See the switch_book tool docstring.
    """
    global _book, _current_path, _writes_armed
    if not _book_paths:
        # Cold start (direct single-call use): populate the registry.
        get_book()

    needle = name.strip().lower()
    if not needle:
        raise ValueError("switch_book requires a book name")

    matches = [p for p in _book_paths if p.name.lower().startswith(needle)]
    available = ", ".join(p.name for p in _book_paths)
    if not matches:
        raise ValueError(
            f"No book matches {name!r}. Available books: {available}"
        )
    if len(matches) > 1:
        ambiguous = ", ".join(p.name for p in matches)
        raise ValueError(
            f"Book name {name!r} is ambiguous — matches: {ambiguous}. "
            f"Use a longer prefix."
        )

    target = matches[0]
    previous = _current_path

    # No-op switch — already on this book. Don't emit the reset
    # banner (nothing changed); just reaffirm and reorient. The
    # identity check on _book (not just _current_path) matters: a
    # previously-failed switch may have left _current_path pointing
    # at a book _book never became, and trusting the path alone
    # would report success while every tool still operates on the
    # old book. A torn state falls through to the full switch,
    # which heals it.
    if (
        previous is not None
        and target == previous
        and _book is not None
        and _book is _book_registry.get(_registry_key(target))
    ):
        # Debug-visible, not audited: retries after client timeouts
        # are exactly what incident forensics needs to see, and this
        # branch was invisible during the 2026-07-10 investigation.
        logging.getLogger("gnucash_mcp.debug").info(
            f"switch_book: no-op, already on {target.name}"
        )
        # A no-op switch is still a CONFIRMATION — the session named
        # the book it means to be in, which is exactly what the
        # restart disarm (ruling 6) is waiting to hear.
        _writes_armed = True
        return (
            f"Already on: {target.name}\n"
            f"{_book_orientation(_book)}"
        )

    # Transactional order: everything fallible runs BEFORE the
    # globals move, and they move together. _book_for can raise
    # (constructor resolves the file strictly — transiently missing
    # under cloud sync / external drives); _activate_logging can
    # raise (resolve_mcp_dir refuses unsafe log dirs). A failure at
    # either point must leave the server fully on the previous
    # book — never a half-switched state where reads, writes, and
    # audit logs disagree about which book is current.
    new_book = _book_for(target)

    # The switch is THE event a multi-book audit trail exists to
    # record (bookkeeper finding F1: silent switches turned a
    # five-minute question into an hour of forensics). Departure is
    # written to the PREVIOUS book's trail while logging still
    # points there — after the target proved constructible, so a
    # missing-file failure never forges a departure line — and
    # arrival to the NEW book's trail after activation.
    def _audit_line(text: str) -> None:
        if _logging_audit:
            stamp = datetime.now().astimezone().isoformat()
            stamp = stamp.split("T")[1][:8]
            logging.getLogger("gnucash_mcp.audit").info(
                f"{stamp}  SWITCH BOOK  {text}"
            )
        logging.getLogger("gnucash_mcp.debug").info(
            f"switch_book: {text}"
        )

    if previous is not None:
        _audit_line(f"→ {target.name}")
    try:
        _activate_logging(target)  # logs follow the active book
    except Exception:
        # This fallback is LOAD-BEARING, not defensive: setup_logging
        # clears the audit/debug handlers BEFORE its fallible steps
        # (mkdir, FileHandler open), so a failure there leaves logging
        # disabled entirely — re-asserting the previous book is what
        # keeps its writes audited after a failed switch.
        if previous is not None:
            try:
                _activate_logging(previous)
                # The departure line above is now false — correct
                # the record on the trail that carries it.
                _audit_line(f"FAILED → {target.name} (still on "
                            f"{previous.name})")
            except Exception:
                # Both failed: there is no audit file for the book
                # the session is still on. The trail goes to stderr
                # rather than nowhere, and the error says so (it was
                # swallowed, and every later write went unrecorded:
                # adversarial review 2026-09-30, DS-10).
                from gnucash_mcp.logging_config import audit_to_stderr
                if _logging_audit:
                    audit_to_stderr()
                    _audit_line(f"FAILED → {target.name} (still on "
                                f"{previous.name}; audit file "
                                f"unavailable, trail on stderr)")
                    raise RuntimeError(
                        f"Could not switch to {target.name}, and the "
                        f"audit log for {previous.name} could not be "
                        f"reopened either. Still on {previous.name}; "
                        f"its audit entries go to the server's stderr "
                        f"until a switch_book succeeds or the server "
                        f"restarts."
                    ) from None
        raise
    _audit_line(
        f"← now active (from "
        f"{previous.name if previous else 'startup'})"
    )

    _current_path = target
    _book = new_book
    _writes_armed = True  # explicit book choice re-arms writes
    _server_state["book_path"] = str(target)
    _server_state["current_book"] = target.name

    # Loud context-reset banner: the LLM may be carrying account
    # names, GUIDs, and entity refs from the previous book — all
    # invalid here, and a stale GUID prefix could even mis-resolve to
    # a DIFFERENT entity in this book. Naming the previous book makes
    # the boundary explicit. Snapshot reorients in one line.
    prev_name = previous.name if previous else "the previous book"
    return (
        f"⚠ CONTEXT RESET: All account names, GUIDs, and entity "
        f"references from the previous book ({prev_name}) are now "
        f"invalid. Do not reuse them.\n\n"
        f"Switched to: {target.name}\n"
        f"{_book_orientation(_book)}"
    )


# Initialize logging at module import time
# Use GNUCASH_MCP_DEBUG=1 env var to enable debug logging
# Use GNUCASH_MCP_NOAUDIT=1 env var to disable audit logging
# Logs are stored alongside the book file: {book_path}.mcp/audit/ and {book_path}.mcp/debug/
def _seed_toggle(var: str, *, default: bool) -> bool:
    """Import-time toggle read. Accepts the full toggle vocabulary
    (so GNUCASH_MCP_DEBUG=true from the Advanced box works, not just
    =1). Import must not raise, so a garbage value is recorded in
    _env_errors — main() fail-fasts on it — and the default applies
    meanwhile."""
    try:
        value = _parse_env_toggle(var)
    except ValueError as exc:
        _env_errors.append(str(exc))
        return default
    return default if value is None else value


_debug_mode = _seed_toggle("GNUCASH_MCP_DEBUG", default=False)
# ``--noaudit`` is read here as well as in main(): logging is set up
# below, at import, and with only the environment consulted it
# created the day's audit file — header and all — for a server told
# on its command line to keep none (adversarial review 2026-09-30,
# side-finding 5).
_audit_mode = (
    not _seed_toggle("GNUCASH_MCP_NOAUDIT", default=False)
    and "--noaudit" not in sys.argv[1:]
)
_logging_debug = _debug_mode
_logging_audit = _audit_mode
# Initial logging points at the first valid book. Best-effort at
# import (a bad path is left for main() to fail-fast on); switch_book
# repoints it per active book later.
_book_path = None
_raw_book_path = os.environ.get("GNUCASH_BOOK_PATH")
if _raw_book_path:
    try:
        _book_path = str(_parse_book_paths(_raw_book_path)[0])
    except _BookPathError:
        _book_path = None
if _book_path and (_audit_mode or _debug_mode):
    setup_logging(
        book_path=_book_path,
        debug=_debug_mode,
        audit=_audit_mode,
        get_book=get_book,
    )
    if _debug_mode:
        debug_log(f"Server module loaded. Book path: {_book_path}")


# Tool registration lives in gnucash_mcp/tools/<module>.py — every
# module has its own file and registers lazily via
# _apply_module_filter.


# ============== Resources ==============


@mcp.resource("gnucash://accounts")
def accounts_resource() -> str:
    """Full chart of accounts from the GnuCash book.

    Resources are whole-snapshot reads, so this unwraps the paginated
    envelope and returns the bare account list (up to the server cap).
    """
    book = get_book()
    envelope = book.list_accounts(compact=False, limit=book.MAX_LIST_LIMIT)
    return _json(envelope["accounts"])


# ============== Server Diagnostic Tool ==============


def _get_server_config_impl() -> str:
    """Return current server configuration and runtime state.

    Reports loaded modules, tool count, book filename, debug mode,
    and version so the client can verify its own tool inventory.
    The book is shown as filename only — see
    ``_book_display_name`` for the privacy rationale.
    """
    from gnucash_mcp import __version__
    from gnucash_mcp._format import _book_display_name
    lines = [
        f"Modules loaded: {_server_state.get('modules', 'unknown')}",
        f"Tools available: {_server_state.get('tool_count', 'unknown')}",
        f"Book: {_book_display_name(_server_state.get('book_path'))}",
        f"Debug mode: {str(_server_state.get('debug', False)).lower()}",
        f"Version: {__version__}",
    ]
    # Multi-book sessions: name the current book and list the rest so
    # the client knows what switch_book can target. Single-book runs
    # keep the bare ``Book:`` line above and add nothing.
    book_paths = _server_state.get("book_paths") or []
    if len(book_paths) > 1:
        lines.append(
            f"Current book: {_server_state.get('current_book', 'unknown')}"
        )
        lines.append(f"Available books: {', '.join(book_paths)}")
    # Named explicitly rather than left for the model to infer from
    # the URI: "is this book backed up?" is the one question whose
    # wrong answer costs data, and create_backup only reports its
    # refusal once someone calls it.
    if _server_state.get("book_is_uri"):
        lines.append(
            "Backend: database — MCP backups unavailable "
            f"(snapshot with {_server_state.get('book_dump_tool')})"
        )
    dc_ok = _server_state.get("default_currency_ok")
    if dc_ok is False:
        lines.append("Warning: Book has no default currency set")
    return "\n".join(lines)


# Registered unconditionally at import so it survives
# _apply_module_filter's keep-set pass.
#
# Deliberately omits ``@audit_log`` — the omission IS the contract.
# This zero-side-effect config inspection is called reflexively
# during orientation; logging it adds noise without answering any
# bookkeeping question, cluttering the trail the bookkeeper reviews.
# A contributor adding @audit_log here should confirm a real reason
# to override.
@mcp.tool()
@safe_tool
def get_server_config() -> str:
    """Get the server's loaded configuration.

    Returns loaded modules, tool count, book path, debug mode,
    and version. Use this to verify which tools are available in
    this session.
    """
    return _get_server_config_impl()


# Registered inline at import, but OUTSIDE the TOOL_MODULES partition
# (see _INLINE_UNMAPPED_TOOLS). _apply_module_filter adds it to the
# keep set only when 2+ books are configured; single-book sessions
# have nothing to switch to, so the keep pass drops it.
#
# No @audit_log — the switch is session config, not a book write. And
# because logging follows the active book, every subsequent write is
# attributed to the correct book's trail without a marker here.
@mcp.tool()
@safe_tool
def switch_book(
    name: Annotated[
        str,
        Field(
            description="Book to activate, matched as a "
            "case-insensitive prefix of its filename. Must uniquely "
            "identify one configured book (see get_server_config for "
            "the list)."
        ),
    ],
) -> str:
    """Switch the active GnuCash book (multi-book sessions only).

    All subsequent tool calls — and the audit/debug logs — operate on
    the newly-selected book until the next switch. Only present when
    GNUCASH_BOOK_PATH lists 2+ books.
    """
    return _switch_book_impl(name)


# ============== Main ==============


class _CliParseError(ValueError):
    """Unusable command line. The message is the complete user-facing
    text; main() prints it and exits 2."""


def _parse_cli_argv(
    argv: list[str],
) -> tuple[list[str], str | None, bool, bool, str | None]:
    """Parse CLI arguments:
    (book_args, book_uri, debug, noaudit, modules_value).

    ``--book`` consumes every following token up to the next option
    (the MCPB manifest expands a multi-file picker to ``--book A B``);
    it also repeats, and accepts the ``--book=PATH`` form.
    ``--book-uri`` takes exactly one connection string and is
    mutually exclusive with ``--book`` (checked in main(), alongside
    the env-var pair, so both interfaces report it identically).
    Unrecognized
    tokens are fatal: a silently ignored flag means the server runs
    with the wrong tool surface (``--modules all`` once passed
    unnoticed and served core-only while looking configured). Same
    fail-fast principle as the unknown-module-NAME check in
    _apply_module_filter and ``extra="forbid"`` on tool kwargs.
    """
    debug_flag = False
    noaudit_flag = False
    modules_value: str | None = None
    book_args: list[str] = []
    book_uri_arg: str | None = None
    unknown_args: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--debug":
            debug_flag = True
        elif arg == "--noaudit":
            noaudit_flag = True
        elif arg.startswith("--modules="):
            modules_value = arg.split("=", 1)[1]
        elif arg.startswith("--book-uri="):
            value = arg.split("=", 1)[1]
            if value.strip():
                book_uri_arg = value
        elif arg == "--book-uri":
            # Single-valued, unlike --book: one connection string is
            # one book. An empty token is consumed and dropped for
            # the same reason --book drops empties (an MCPB host can
            # expand an unset field to ""), a missing one is a typo.
            if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
                raise _CliParseError(
                    "--book-uri requires a connection string, e.g. "
                    "--book-uri postgresql://user@host:5432/gnucash"
                )
            if argv[i + 1].strip():
                book_uri_arg = argv[i + 1]
            i += 2
            continue
        elif arg.startswith("--book="):
            value = arg.split("=", 1)[1]
            if value.strip():
                book_args.append(value)
        elif arg == "--book":
            # Empty tokens are consumed but dropped: an MCPB host
            # expanding an unset multi-file config to --book "" must
            # fall through to the env var / demo books, not brick
            # startup. A bare --book with NO following token stays a
            # loud error — that's a human's CLI typo.
            j = i + 1
            while j < len(argv) and not argv[j].startswith("--"):
                if argv[j].strip():
                    book_args.append(argv[j])
                j += 1
            if j == i + 1:
                raise _CliParseError(
                    "--book requires at least one path, e.g. "
                    "--book /path/to/ledger.gnucash"
                )
            i = j
            continue
        else:
            unknown_args.append(arg)
        i += 1
    if unknown_args:
        lines = [f"Unrecognized argument(s): {' '.join(unknown_args)}"]
        if "--modules" in unknown_args:
            lines.append(
                'The module list must be attached with "=", '
                "e.g. --modules=all or --modules=core,reporting."
            )
        lines.append(
            "Accepted options: --modules=MODULES, --book PATH ..., "
            "--book-uri URI, --debug, --noaudit, --help"
        )
        raise _CliParseError("\n".join(lines))
    return book_args, book_uri_arg, debug_flag, noaudit_flag, modules_value


# The MCPB bundle's module interface: each manifest checkbox lands
# as one of these env vars, rendered "true"/"false" by the host app.
# Values map to module/group names in TOOL_MODULES / MODULE_GROUPS.
# GNUCASH_ENABLE_BUSINESS is the only var the CURRENT manifest sets
# (the one question). GNUCASH_ENABLE_FREELANCER is retired from the
# manifest but still HONORED: the invoicing surface is not in the
# always-on base, so ignoring a stored freelancer=true would subtract
# it from a pre-#163 bundle install that answered freelancer=yes,
# business=no. Since the freelancer/business_complete merge the
# toggle unlocks the whole business surface (the customer-only half
# no longer exists).
_ENV_MODULE_TOGGLES: dict[str, tuple[str, ...]] = {
    "GNUCASH_ENABLE_BUSINESS": ("business",),
    "GNUCASH_ENABLE_FREELANCER": ("business",),
}

# Honored when present in the environment, but deliberately absent
# from the current manifest's installer UI. The manifest contract
# test exempts these; everything else in _ENV_MODULE_TOGGLES must
# appear in manifest.json.
_RETIRED_ENV_TOGGLES: frozenset[str] = frozenset(
    {"GNUCASH_ENABLE_FREELANCER"}
)

# The bundle base: what every install gets before the one question.
# It is the ``bookkeeper`` group — everything except business.
# Planning and investments joined it 2026-08-31 (maintainer ruling:
# too common a need to gate — even a 401(k) wants the portfolio
# surface, and budgets/scheduling are too small a set to be worth an
# installer decision). The retired GNUCASH_ENABLE_PLANNING /
# _INVESTMENTS variables are ignored if present — their surfaces are
# in the base, so an old install's stored config cannot subtract.
_ENV_TOGGLE_BASE = ("bookkeeper",)


def _modules_from_env_toggles() -> str | None:
    """Compose a --modules value from the GNUCASH_ENABLE_* booleans.

    Returns None when no toggle variable is present at all, so CLI
    and GNUCASH_MCP_MODULES users (and the core-only default) are
    untouched. When a toggle is present, the selection is the bundle
    base (``bookkeeper``: everything but business) plus every enabled
    toggle's modules — core is force-added downstream by
    _apply_module_filter, matching the bundle design where the base
    surface is always on and business is the one question.

    Raises ValueError on an unparseable value: a typo'd toggle must
    not silently serve the wrong tool surface.
    """
    if not any(v in os.environ for v in _ENV_MODULE_TOGGLES):
        return None
    selected: list[str] = list(_ENV_TOGGLE_BASE)
    for var, modules in _ENV_MODULE_TOGGLES.items():
        if _parse_env_toggle(var):
            selected.extend(modules)
    return ",".join(selected)


def _build_help_text() -> str:
    """Render ``--help`` output.

    Tool counts derive from TOOL_MODULES / MODULE_GROUPS at call
    time so this text cannot drift from the registry (the counts
    were literals once and went stale: "107 tools" shipped while
    the server served 110).
    """
    core = _module_tool_count("core")
    bookkeeper = _module_tool_count("bookkeeper")
    investor = _module_tool_count("investor")
    business = _module_tool_count("business")
    total = _module_tool_count("all")
    n_core = len(MODULE_GROUPS["core"])
    n_bookkeeper = len(MODULE_GROUPS["bookkeeper"])
    n_investor = len(MODULE_GROUPS["investor"])
    return f"""GnuCash MCP Server

Usage: gnucash-mcp [OPTIONS]

Options:
  --book PATH [PATH ...]
                       GnuCash SQLite book(s) to serve. Overrides
                       GNUCASH_BOOK_PATH; repeatable, and multiple
                       paths may follow one flag. Two or more books
                       add the switch_book tool. Filename stems must
                       be unique (switch_book matches by name).
  --book-uri URI       Serve a book GnuCash keeps in a DATABASE
                       instead of a file, as a SQLAlchemy connection
                       string:
                         postgresql://user@host:5432/gnucash
                         mysql+pymysql://user@host:3306/gnucash
                       A password given HERE is visible to every
                       user of this machine in the process list
                       (ps). Put a connection string that carries a
                       password in GNUCASH_BOOK_URI instead, or
                       leave it out and let the driver find it
                       (PostgreSQL: PGPASSWORD or ~/.pgpass).
                       Overrides GNUCASH_BOOK_URI, and is mutually
                       exclusive with --book. Exactly one book — a
                       connection string has no filename for
                       switch_book to match. Requires the driver
                       (from the clone: `uv tool install -e
                       ".[postgres]"` or `".[mysql]"`) and
                       GNUCASH_LOG_DIR.
                       Backups are the server's one unavailable
                       feature there: snapshot the database with
                       pg_dump / mysqldump instead.
  --modules=MODULES    Tool modules to load (comma-separated).
                       Default: core ({core} tools, always-on). Use "all"
                       for every module ({total} tools; configuring
                       multiple books adds switch_book on top).

                       Role-based selections (start here; the first
                       three are group aliases that expand to
                       underlying modules, business is one module):
                         core         Ledger primitives + reconciliation.
                                      Always on regardless. {core} tools.
                         bookkeeper   Everything except business:
                                      reporting, budgets, scheduling,
                                      prices, tax lots. {bookkeeper} tools.
                         investor     tax_lots + portfolio (cost basis
                                      + prices). {investor} tools.
                         business     Customers, vendors, employees;
                                      invoices, bills, vouchers, credit
                                      notes; sales tax, payment terms,
                                      jobs, vendor reports.
                                      {business} tools. (freelancer and
                                      business_complete are accepted as
                                      retired names for this module.)

                       Leaf modules (pick individually for finer
                       control, or as members of the groups above):

                       Core sub-modules ({n_core}): summary, accounts,
                       transactions, slots, audit, backup,
                       balance_sheet, diagnostic, reconciliation.

                       Bookkeeper members ({n_bookkeeper}): reporting, budgets,
                       scheduling, tax_lots, portfolio.

                       Investor members ({n_investor}): tax_lots, portfolio.

                       Example: --modules=bookkeeper for personal
                       finance; --modules=business for invoicing and
                       vendor/employee management; --modules=all for
                       everything. ``core`` is always added regardless.
  --debug              Enable debug logging (MCP protocol traffic, timing)
  --noaudit            Disable audit logging
  -h, --help           Show this help message

Environment variables:
  GNUCASH_BOOK_PATH          Path to GnuCash SQLite book (required). May
                             be an os.pathsep-separated list of books
                             (":" on macOS/Linux, ";" on Windows — same
                             as PATH); the first is current at startup
                             and switch_book changes the active one
                             in-session. Filenames must be unique
                             (switch_book matches by name).
  GNUCASH_BOOK_URI           Connection string for a database-backed
                             book, as an alternative to
                             GNUCASH_BOOK_PATH — see --book-uri.
                             Setting both is an error.
  GNUCASH_LOG_DIR            Directory for audit and debug logs, each
                             book in its own "{{name}}.mcp" subdirectory.
                             Optional for file books (they default to
                             a subdirectory beside the book); REQUIRED
                             with GNUCASH_BOOK_URI, which has no
                             directory of its own.
  GNUCASH_MCP_MODULES        Tool modules to load — same values as
                             --modules (e.g. "bookkeeper" or "core,reporting")
  GNUCASH_ENABLE_BUSINESS    Boolean (true/false) — the MCPB bundle's one
                             module question ("Do you invoice clients?").
                             When set, modules = core + bookkeeper
                             (everything but business), plus the
                             business suite when true. The retired
                             _PLANNING/_INVESTMENTS toggles are ignored
                             (their surface is now always on); the
                             retired _FREELANCER toggle is still honored
                             and now unlocks the whole business suite
                             (its surface is NOT in the base, so old
                             freelancer-only installs keep invoicing).
                             --modules / GNUCASH_MCP_MODULES win when set.
  GNUCASH_MCP_DEBUG=true     Enable debug logging (true/1/yes/on)
  GNUCASH_MCP_NOAUDIT=true   Disable audit logging (true/1/yes/on)
  GNUCASH_MCP_TRANSPORT      stdio (default), sse, or streamable-http. The
                             networked transports let one long-lived
                             process serve several clients. They carry
                             no authentication and serve ONE book per
                             process (2+ books are refused).
  GNUCASH_MCP_HOST           Bind address for a networked transport
                             (default 127.0.0.1 — loopback on purpose)
  GNUCASH_MCP_PORT           Bind port for a networked transport
                             (default 8000)
  GNUCASH_MCP_ALLOWED_HOSTS  Comma-separated Host headers to accept (host
                             or host:port). Defaults to the bind address;
                             a loopback bind keeps the SDK's list. Required
                             for a 0.0.0.0 / :: bind, and for reaching the
                             server through a proxy or a hostname.
  GNUCASH_DEMO_BOOKS         true/false — serve the demo books found in
                             GNUCASH_DEMO_DIR (*.gnucash, sorted) after
                             the user's own books. The MCPB bundle's
                             "Include demo books" checkbox; with no other
                             books configured, the demos serve alone.
  GNUCASH_MCP_ADVANCED       Shell-style GNUCASH_*=value pairs applied to
                             the environment before any other setting is
                             read (quoted values may contain spaces). The
                             MCPB bundle's "Advanced options" field maps
                             here; pairs override already-set variables.
  GNUCASH_LOG_DIR            Relocate .mcp storage (audit, debug, backups).
                             Each book gets its own subdirectory:
                             {{GNUCASH_LOG_DIR}}/{{book}}.mcp
                             Default location: {{book_path}}.mcp
  GNUCASH_REDACT_PATHS=true  Collapse absolute paths to basenames in tool
                             responses and error messages (safe to share)
  GNUCASH_FX_GUARD_DAYS      Refuse a cross-currency invoice/bill post or pay
                             when the chosen rate is this many days from the
                             document's own date (default 7; force=true
                             overrides, up to the staleness cap)
  GNUCASH_FX_STALENESS_DAYS  Max distance in days a price may sit from the
                             valuation/as-of date before it is rejected
                             (default 90; 0 or negative disables the cap)
  GNUCASH_WRITE_RATE_LIMIT   Write throttle in tokens/sec (token bucket).
                             Absent or non-positive disables limiting
  GNUCASH_WRITE_BURST        Token-bucket size for the write throttle
                             (default 10; applies only when the rate is set)

Logs and backups live under the .mcp directory — beside the book file by
default, or per-book under GNUCASH_LOG_DIR if set:
  {{book_path}}.mcp/audit/YYYY-MM-DD.txt
  {{book_path}}.mcp/debug/YYYY-MM-DD.log   (when debug enabled)
  {{book_path}}.mcp/backups/               (auto + manual snapshots)
"""


def main() -> None:
    """Run the MCP server."""
    if "--help" in sys.argv or "-h" in sys.argv:
        print(_build_help_text())
        sys.exit(0)

    global _logging_debug, _logging_audit, _book_class

    # Env-configuration errors surfaced first: advanced-option pairs
    # and toggle seeds were applied (or rejected) at import, but a
    # typo'd option must kill startup loudly, not silently run with
    # the default it meant to change.
    if _env_errors:
        print("\n".join(_env_errors), file=sys.stderr)
        raise SystemExit(2)

    # Parse CLI flags first — --book must win over GNUCASH_BOOK_PATH
    # below. Fail-fast rationale lives on _parse_cli_argv.
    try:
        book_args, book_uri_arg, debug_flag, noaudit_flag, modules_value = (
            _parse_cli_argv(sys.argv[1:])
        )
    except _CliParseError as exc:
        print(_scrub_credentials(str(exc)), file=sys.stderr)
        raise SystemExit(2) from None
    del sys.argv[1:]

    # Fold CLI logging flags into the effective modes BEFORE any book
    # installation can activate logging — activation must see the
    # final debug/audit state. (Activating first and re-initializing
    # later left --noaudit's teardown unreachable: the old re-init
    # guard skipped setup_logging when both modes were off, and
    # setup_logging is the only handler-clearing path.)
    if debug_flag or noaudit_flag:
        _logging_debug = debug_flag or _debug_mode
        _logging_audit = (not noaudit_flag) and _audit_mode

    # Resolve the book list: --book args win; otherwise
    # GNUCASH_BOOK_PATH (one path or an os.pathsep-separated list).
    # Fail fast on any invalid/duplicate entry (neither set is
    # tolerated — tools error at call time, matching the prior
    # behavior). ``book_path`` below is the CURRENT book, used for
    # logging / health / display.
    raw_book_path = os.environ.get("GNUCASH_BOOK_PATH")
    raw_book_uri = os.environ.get(_BOOK_URI_ENV)
    has_env_path = bool(raw_book_path and raw_book_path.strip())
    has_env_uri = bool(raw_book_uri and raw_book_uri.strip())

    # A book is a file OR a database, never both — picking silently
    # would put writes in whichever ledger won a coin toss, the exact
    # wrong-book class the restart guards exist to prevent. Two
    # explicit CLI flags, or two env vars, are equally ambiguous and
    # both fail fast. A CLI flag beating the OTHER interface's env
    # var is not ambiguous, though: that is the same "args win over
    # the environment" rule --book already has, so it proceeds — with
    # a note, because the ignored variable is exactly the kind of
    # leftover config that makes a wrong-book scare.
    if book_args and book_uri_arg:
        print(
            "--book and --book-uri are mutually exclusive: a book is "
            "either a SQLite file or a database, not both.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if has_env_path and has_env_uri and not (book_args or book_uri_arg):
        print(
            f"GNUCASH_BOOK_PATH and {_BOOK_URI_ENV} are both set, and "
            f"they are mutually exclusive: a book is either a SQLite "
            f"file or a database, not both. Unset whichever one this "
            f"server should not use.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    use_uri = bool(book_uri_arg) or (has_env_uri and not book_args)
    if use_uri and (book_args or has_env_path):
        ignored = "--book" if book_args else "GNUCASH_BOOK_PATH"
        print(
            f"Note: serving the database book; {ignored} is ignored.",
            file=sys.stderr,
        )
    elif book_args and has_env_uri:
        print(
            f"Note: serving the book file(s) named by --book; "
            f"{_BOOK_URI_ENV} is ignored.",
            file=sys.stderr,
        )

    if use_uri:
        try:
            uri = _parse_book_uri(
                book_uri_arg or raw_book_uri,
                source="--book-uri" if book_uri_arg else _BOOK_URI_ENV,
            )
            _require_log_dir_for_uri()
        except _BookPathError as exc:
            print(_scrub_credentials(str(exc)), file=sys.stderr)
            raise SystemExit(2) from None
        for note in _book_uri_warnings(uri):
            print(note, file=sys.stderr)
        # Always activate: the import-time logging block only ever
        # looks at GNUCASH_BOOK_PATH, so a URI book has no handlers
        # installed yet regardless of which flags were passed.
        _install_book_uri(uri, activate=True)
    elif book_args or has_env_path:
        try:
            if book_args:
                _apply_book_args(book_args)
            else:
                # Env-configured books: import-time logging already
                # points at the first one, so re-activate only when
                # the CLI flags changed the effective modes.
                _install_book_list(
                    _parse_book_paths(raw_book_path),
                    activate=debug_flag or noaudit_flag,
                )
        except _BookPathError as exc:
            print(_scrub_credentials(str(exc)), file=sys.stderr)
            raise SystemExit(2) from None

    # Startup format check on the USER's books: an XML-format book
    # (the #1 predictable file-picker mistake) fails here with a
    # message a non-developer can act on, instead of a piecash
    # DatabaseError at first tool call. Runs BEFORE demos append —
    # demo books get the soft skip inside _append_demo_books instead,
    # because a broken demo must degrade, never brick the user's
    # real books.
    format_errors = [
        msg for p in _book_paths
        if (msg := _book_format_error(p)) is not None
    ]
    if format_errors:
        print("\n".join(format_errors), file=sys.stderr)
        raise SystemExit(2)

    # Bundled demo books (MCPB "Include demo books" checkbox) append
    # AFTER the user's own, so their first pick stays the startup
    # default; with no user books configured, the demos alone serve
    # (pure demo mode).
    try:
        _append_demo_books()
    except ValueError as exc:
        print(_scrub_credentials(str(exc)), file=sys.stderr)
        raise SystemExit(2) from None

    # The book identity the health check and get_server_config
    # report. For a DB book this is the raw URI — every consumer
    # renders it through _book_display_name, which masks the
    # password; nothing may print this value directly.
    if _book_uri:
        book_path = _book_uri
    else:
        book_path = str(_current_path) if _book_paths else None

    # Module selection precedence: --modules, then GNUCASH_MCP_MODULES,
    # then the MCPB bundle's GNUCASH_ENABLE_* checkbox toggles.
    if modules_value is None:
        modules_value = os.environ.get("GNUCASH_MCP_MODULES")
    if modules_value is None:
        try:
            modules_value = _modules_from_env_toggles()
        except ValueError as exc:
            print(_scrub_credentials(str(exc)), file=sys.stderr)
            raise SystemExit(2) from None

    # Logging was activated (or torn down) by the book-list install
    # above with the flag-merged modes; only the breadcrumbs remain.
    if book_path and _logging_debug:
        # Through _book_display_name, never raw: in URI mode this
        # value carries the database password.
        debug_log(
            f"Server starting via CLI. Book: {_book_display_name(book_path)}"
        )
        debug_log(
            "Debug logging enabled, audit="
            f"{'enabled' if _logging_audit else 'disabled'}"
        )

    # Validate and apply module filter (also lazy-loads extracted modules)
    _validate_module_groups()
    _validate_tool_modules()
    loaded_modules = _apply_module_filter(modules_value)

    # Build a GnuCashBook class that includes only the mixins for enabled
    # modules. If get_book() has already been called (tests / module
    # import), leave the existing instance alone; otherwise subsequent
    # get_book() calls will use this class.
    # Expand each loaded module to its backing mixin set via
    # MODULE_BACKED_BY (default 1:1).
    backing_mixins: set[str] = set()
    for mod_name in loaded_modules:
        backing_mixins.update(
            MODULE_BACKED_BY.get(mod_name, {mod_name})
        )
    _book_class = build_book_class(backing_mixins)

    # Check book health (non-fatal)
    currency_ok = None
    if book_path:
        try:
            b = get_book()
            with b.open(readonly=True) as bk:
                dc = bk.default_currency
                if dc is None:
                    currency_ok = False
                    print(
                        "Warning: Book has no default currency. "
                        "Set one in GnuCash under Preferences > Accounts "
                        "(Edit menu on Linux/Windows, GnuCash menu on macOS), "
                        "or pass the currency parameter explicitly to each tool.",
                        file=sys.stderr,
                    )
                else:
                    currency_ok = True
        except Exception:
            pass  # Book may be locked — don't block startup

    # ``modules_display`` carries _apply_module_filter's group-aware
    # rendering; fall back to a bare join if unset.
    tool_count = len(mcp._tool_manager._tools)
    modules_display = _server_state.get(
        "modules_display", ", ".join(loaded_modules)
    )
    _server_state.update({
        "modules": modules_display,
        "tool_count": tool_count,
        "book_path": book_path or "not set",
        "book_paths": [p.name for p in _book_paths],
        "current_book": _current_path.name if _current_path else None,
        # Effective mode, not just the CLI flag — debug enabled via
        # GNUCASH_MCP_DEBUG (or the advanced-options box) must not
        # display as "Debug mode: false".
        "debug": _logging_debug,
        "default_currency_ok": currency_ok,
        "book_is_uri": bool(_book_uri),
        # Named per dialect so the line never tells a MySQL user to
        # run pg_dump. from_uri only parses; it opens nothing.
        "book_dump_tool": (
            BookSource.from_uri(_book_uri).dump_tool if _book_uri else None
        ),
    })

    if debug_flag or _debug_mode:
        debug_log(f"Modules: {modules_display}")
        debug_log(f"Tools loaded: {tool_count}")

    _run_server()


_TRANSPORTS = ("stdio", "sse", "streamable-http")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]"})


def _resolve_transport(
    environ: Mapping[str, str], book_count: int
) -> tuple[str, str | None, int | None, list[str] | None]:
    """Read the transport configuration from ``environ`` and validate it.

    Returns ``(transport, host, port, allowed_hosts)``. For stdio the
    last three are None. ``allowed_hosts`` is None when the SDK's own
    Host allow list should stand — a loopback bind, where the SDK has
    already enabled DNS-rebinding protection for ``127.0.0.1``,
    ``localhost`` and ``[::1]`` on any port, and replacing that list
    would refuse ``http://localhost:PORT``.

    Raises SystemExit with the complete user-facing message on an
    unusable value; main() lets it exit.

    GNUCASH_MCP_TRANSPORT  stdio (default) | sse | streamable-http
    GNUCASH_MCP_HOST       bind address for the networked transports
                           (default 127.0.0.1)
    GNUCASH_MCP_PORT       bind port for the networked transports
                           (default 8000)
    GNUCASH_MCP_ALLOWED_HOSTS
                           comma-separated Host headers to accept
                           (host or host:port). Defaults to the bind
                           address, with and without the port; a
                           loopback bind keeps the SDK's list. REQUIRED
                           for a wildcard bind (0.0.0.0 / ::), since no
                           request carries that address in its Host
                           header and every request would be refused.

    A networked transport serves ONE book per process. The current-book
    global, switch_book and the multi-book write disarm are process-wide
    by design (restart safety, ruling 6), so a shared process with two
    books would move every client's book at once; a second book is
    refused rather than served wrong.
    """
    transport = environ.get("GNUCASH_MCP_TRANSPORT", "stdio").strip().lower()
    if transport not in _TRANSPORTS:
        raise SystemExit(
            f"GNUCASH_MCP_TRANSPORT must be one of {', '.join(_TRANSPORTS)} "
            f"(got {transport!r})"
        )
    if transport == "stdio":
        return transport, None, None, None

    if book_count > 1:
        raise SystemExit(
            f"GNUCASH_MCP_TRANSPORT={transport} serves one book per process, "
            f"but GNUCASH_BOOK_PATH lists {book_count}. switch_book and the "
            "write disarm are process-wide, so a shared server would move "
            "every connected client's book at once. Configure one book, or "
            "run one process per book."
        )

    host = environ.get("GNUCASH_MCP_HOST", "127.0.0.1").strip()
    port_raw = environ.get("GNUCASH_MCP_PORT", "8000").strip()
    try:
        port = int(port_raw)
    except ValueError:
        raise SystemExit(f"GNUCASH_MCP_PORT must be an integer (got {port_raw!r})")
    if not 1 <= port <= 65535:
        raise SystemExit(f"GNUCASH_MCP_PORT must be between 1 and 65535 (got {port})")

    configured = environ.get("GNUCASH_MCP_ALLOWED_HOSTS", "")
    allowed = [h.strip() for h in configured.split(",") if h.strip()]
    if allowed:
        return transport, host, port, allowed
    if host in _LOOPBACK_HOSTS:
        return transport, host, port, None
    if host in _WILDCARD_HOSTS:
        raise SystemExit(
            f"GNUCASH_MCP_HOST={host} listens on every interface, but no "
            "request carries that address in its Host header, so every "
            "request would be refused. Set GNUCASH_MCP_ALLOWED_HOSTS to the "
            "names and addresses clients will use (host or host:port, "
            "comma-separated)."
        )
    # The DNS-rebinding protection refuses any Host header it was not
    # told about, and the SDK's default list covers loopback only. Trust
    # the address we were asked to bind to, so a LAN or VPN bind works;
    # GNUCASH_MCP_ALLOWED_HOSTS is the escape hatch for a proxy or a
    # hostname. An IPv6 literal appears bracketed in a Host header.
    header_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return transport, host, port, [f"{header_host}:{port}", header_host]


def _configure_transport(environ: Mapping[str, str], book_count: int) -> str:
    """Apply the transport the environment names to ``mcp.settings`` and
    return its name. Separate from _run_server so a test can build the
    configured app and bind it to a port of its own; the rules are on
    _resolve_transport.

    The host default is loopback on purpose: this server exposes tools
    that write to the book and the HTTP transports carry no
    authentication, so binding anywhere reachable has to be a
    deliberate act.
    """
    transport, host, port, allowed = _resolve_transport(environ, book_count)
    if transport != "stdio":
        mcp.settings.host = host
        mcp.settings.port = port
        if allowed is not None:
            from mcp.server.transport_security import TransportSecuritySettings

            mcp.settings.transport_security = TransportSecuritySettings(
                allowed_hosts=allowed,
                allowed_origins=allowed + [f"http://{h}" for h in allowed],
            )
    return transport


def _transport_notice(transport: str, host: str, port: int) -> str | None:
    """The line a networked start prints to stderr: where the server
    listens and that nothing authenticates a caller. None for stdio.

    The README promises a local process; a networked bind is the one
    way to make that untrue, so the person who started it is told who
    can now reach the book's write tools, every time.
    """
    if transport == "stdio":
        return None
    where = f"[{host}]" if ":" in host and not host.startswith("[") else host
    if host in _LOOPBACK_HOSTS:
        who = "any program on this machine"
    else:
        who = "anyone who can reach this address"
    return (
        f"gnucash-mcp: {transport} on {where}:{port}. No authentication: "
        f"{who} can read and write the book."
    )


def _run_server() -> None:
    """Start the server on the transport named by the environment.

    Defaults to stdio, so existing stdio launchers are unaffected. The
    networked transports exist so one long-lived process can serve
    several clients instead of one process per client.
    """
    transport = _configure_transport(os.environ, len(_configured_paths()))
    notice = _transport_notice(transport, mcp.settings.host, mcp.settings.port)
    if notice:
        print(notice, file=sys.stderr)
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
