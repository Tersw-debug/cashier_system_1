"""Cashier operations for MyShop ERP (MySQL 8, migrations 1-6).

Public functions and return shapes are kept compatible with the existing UI.
Money is stored in integer minor currency units. Each business operation writes
its database changes in one transaction; Excel export happens after commit.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from collections.abc import Mapping
from threading import Lock

from difflib import SequenceMatcher
import re
import unicodedata

from Database.Schema import db

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CASHIER_REPORTS_ROOT = PROJECT_ROOT / "Cashier_Reports"

# Prevent concurrent cashier windows in this process from overwriting one
# another's daily workbook updates. Database transactions remain authoritative.
_EXPORT_LOCKS: dict[str, Lock] = {}
_EXPORT_LOCKS_GUARD = Lock()


def _export_lock(path: Path) -> Lock:
    key = str(path.resolve())
    with _EXPORT_LOCKS_GUARD:
        return _EXPORT_LOCKS.setdefault(key, Lock())

# ---------------------------------------------------------------------------
# Shared validation, conversion, SQL and audit helpers
# ---------------------------------------------------------------------------
def _money_round(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _decimal_value(value: Any, field_name: str = "القيمة") -> Decimal:
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, TypeError, ValueError):
        raise ValueError(f"{field_name} غير صحيحة") from None
    if not result.is_finite():
        raise ValueError(f"{field_name} غير صحيحة")
    return result

def _exact_int(value: Any, field_name: str) -> int:
    """Convert an integer-like value without silently truncating decimals."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} يجب أن يكون عددًا صحيحًا")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, TypeError, ValueError):
        raise ValueError(f"{field_name} يجب أن يكون عددًا صحيحًا") from None
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError(f"{field_name} يجب أن يكون عددًا صحيحًا")
    return int(number)


def _quantity_decimal(
    value: Any,
    field_name: str,
    *,
    max_places: int = 3,
    allow_zero: bool = False,
) -> Decimal:
    result = _decimal_value(value, field_name)
    if result < 0 or (result == 0 and not allow_zero):
        raise ValueError(
            f"{field_name} يجب أن يكون {'غير سالب' if allow_zero else 'أكبر من صفر'}"
        )
    normalized = result.normalize()
    if normalized.as_tuple().exponent < -max_places:
        raise ValueError(
            f"{field_name} يدعم حتى {max_places} منازل عشرية فقط"
        )
    return result


def _allocate_proportionally(total: int, weights: list[int]) -> list[int]:
    """Allocate integer minor units by largest remainder, never exceeding weights."""
    if total < 0 or any(weight < 0 for weight in weights):
        raise ValueError("قيم التوزيع غير صحيحة")
    capacity = sum(weights)
    if total > capacity:
        raise ValueError("المبلغ المطلوب توزيعه يتجاوز الرصيد المتاح")
    if not weights:
        if total:
            raise ValueError("لا توجد طرق دفع أصلية لتوزيع المبلغ")
        return []

    if capacity == 0:
        if total:
            raise ValueError("لا يوجد رصيد متاح لرد المبلغ")
        return [0] * len(weights)

    exact = [Decimal(total) * Decimal(w) / Decimal(capacity) for w in weights]
    allocated = [int(value) for value in exact]  # floor; all values are nonnegative
    remainder = total - sum(allocated)
    order = sorted(
        range(len(weights)),
        key=lambda i: (exact[i] - Decimal(allocated[i]), weights[i], -i),
        reverse=True,
    )
    for i in order[:remainder]:
        allocated[i] += 1

    if any(value > weight for value, weight in zip(allocated, weights)):
        raise RuntimeError("فشل التوزيع النسبي الآمن للمبلغ")
    return allocated




def _setting(
    c,
    key: str,
    default: str | None = None,
    *,
    lock: bool = True,
) -> str | None:
    sql = "SELECT value FROM settings WHERE `key` = %s LIMIT 1"
    if lock:
        sql += " FOR SHARE"
    row = c.execute(sql, (key,)).fetchone()
    return row[0] if row else default



def get_currency_decimals() -> int:
    row = db.fetch_one(
        "SELECT value FROM settings WHERE `key` = 'currency_decimals' LIMIT 1"
    )
    if not row or row[0] in (None, ""):
        return 2

    try:
        decimals = _exact_int(row[0], "عدد المنازل العشرية للعملة")
    except ValueError:
        raise ValueError("إعداد currency_decimals غير صحيح") from None

    if not 0 <= decimals <= 6:
        raise ValueError("إعداد currency_decimals يجب أن يكون بين 0 و6")
    return decimals



def _decimals_or_default(decimals: int | None) -> int:
    if decimals is None:
        return get_currency_decimals()
    try:
        result = _exact_int(decimals, "عدد المنازل العشرية")
    except ValueError:
        raise ValueError("عدد المنازل العشرية غير صحيح") from None
    if not 0 <= result <= 6:
        raise ValueError("عدد المنازل العشرية يجب أن يكون بين 0 و6")
    return result



def money_to_minor(
    value: str | int | float | Decimal,
    decimals: int | None = None,
) -> int:
    """Convert major currency units to integer minor units using HALF_UP."""
    places = _decimals_or_default(decimals)
    if value is None or isinstance(value, bool):
        raise ValueError("أدخل مبلغًا رقميًا صحيحًا")

    raw = str(value).strip()
    # Thousands separators must be grouped correctly; simply removing commas
    # would turn malformed input such as '1,2' into a different amount.
    if not re.fullmatch(
        r"[+]?(?:(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d*)?|\.\d+)",
        raw,
    ):
        raise ValueError("صيغة المبلغ غير صحيحة. مثال: 1,250.50")

    try:
        amount = Decimal(raw.replace(",", ""))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("أدخل مبلغًا رقميًا صحيحًا") from None

    if not amount.is_finite() or amount < 0:
        raise ValueError("المبلغ يجب أن يكون رقمًا غير سالب")

    return _money_round(amount * (Decimal(10) ** places))



def minor_to_money(
    value: int | float | Decimal,
    decimals: int | None = None,
) -> str:
    """Format a stored integer-minor-unit amount using configured precision."""
    places = _decimals_or_default(decimals)
    minor = _exact_int(value, "القيمة النقدية المخزنة")
    amount = Decimal(minor) / (Decimal(10) ** places)
    return f"{amount:.{places}f}"



def _next_number(c, sequence_name: str) -> str:
    """Lock and advance one document sequence inside the current transaction."""
    sequence_name = str(sequence_name or "").strip()
    if not sequence_name:
        raise ValueError("اسم تسلسل الترقيم غير صحيح")

    row = c.execute(
        """
        SELECT prefix, next_number, padding
        FROM doc_sequences
        WHERE name = %s
        FOR UPDATE
        """,
        (sequence_name,),
    ).fetchone()
    if row is None:
        raise ValueError(f"تسلسل الترقيم غير موجود: {sequence_name}")

    prefix, number_raw, padding_raw = row
    number = _exact_int(number_raw, "الرقم التالي")
    padding = _exact_int(padding_raw, "عدد خانات الترقيم")
    if number < 1:
        raise ValueError(f"الرقم التالي غير صالح في التسلسل: {sequence_name}")
    if not 1 <= padding <= 20:
        raise ValueError(f"عدد خانات الترقيم غير صالح في التسلسل: {sequence_name}")

    c.execute(
        "UPDATE doc_sequences SET next_number = %s WHERE name = %s",
        (number + 1, sequence_name),
    )
    return f"{str(prefix or '')}{number:0{padding}d}"



def _configured_account_id(c, key: str) -> int:
    key = str(key or "").strip()
    if not key:
        raise ValueError("مفتاح الحساب غير صحيح")

    code = _setting(c, key)
    if code in (None, ""):
        raise ValueError(f"إعداد الحساب غير موجود: {key}")

    row = c.execute(
        """
        SELECT id
        FROM accounts
        WHERE code = %s AND is_active = 1
        LIMIT 1
        FOR SHARE
        """,
        (str(code),),
    ).fetchone()
    if not row:
        raise ValueError(f"الحساب {code} غير موجود أو غير نشط")
    return _exact_int(row[0], "معرف الحساب")




def _audit(
    c,
    user_id: int | None,
    action: str,
    entity: str,
    entity_id: int,
    new_values: dict[str, Any] | None = None,
    note: str | None = None,
) -> None:
    if user_id is not None:
        user_id = _exact_int(user_id, "معرف المستخدم")
        if user_id <= 0:
            raise ValueError("معرف المستخدم غير صحيح")

    entity_id = _exact_int(entity_id, "معرف السجل")
    if entity_id <= 0:
        raise ValueError("معرف السجل غير صحيح")

    action = str(action or "").strip()
    entity = str(entity or "").strip()
    if not action or not entity:
        raise ValueError("بيانات سجل التدقيق غير مكتملة")

    payload = (
        json.dumps(
            new_values,
            ensure_ascii=False,
            default=str,
            sort_keys=True,
        )
        if new_values is not None else None
    )
    c.execute(
        """
        INSERT INTO audit_log
            (user_id, action, entity, entity_id, new_values, note)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (user_id, action, entity, entity_id, payload, str(note).strip() if note else None),
    )



def _require_active_user(
    c,
    user_id: int,
    message: str = "حساب المستخدم غير موجود أو غير نشط",
    *,
    exclusive: bool = False,
) -> None:
    user_id = _exact_int(user_id, "معرف المستخدم")
    if user_id <= 0:
        raise ValueError(message)

    lock_clause = "FOR UPDATE" if exclusive else "FOR SHARE"
    row = c.execute(
        f"""
        SELECT is_active
        FROM users
        WHERE id = %s
        {lock_clause}
        """,
        (user_id,),
    ).fetchone()
    if not row or not row[0]:
        raise ValueError(message)




def _require_open_shift(c, shift_id: int, user_id: int):
    shift_id = _exact_int(shift_id, "معرف الوردية")
    user_id = _exact_int(user_id, "معرف المستخدم")
    if shift_id <= 0 or user_id <= 0:
        raise ValueError("بيانات الوردية غير صحيحة")

    row = c.execute(
        """
        SELECT user_id, status
        FROM cash_shifts
        WHERE id = %s
        FOR SHARE
        """,
        (shift_id,),
    ).fetchone()
    if (
        not row
        or _exact_int(row[0], "صاحب الوردية") != user_id
        or row[1] != "OPEN"
    ):
        raise ValueError("الوردية المحددة ليست مفتوحة لهذا الكاشير")
    return row




def _post_journal(
    c,
    description: str,
    source_type: str,
    source_id: int,
    user_id: int | None,
    lines: list[dict[str, Any]],
) -> int:
    """Insert and post a balanced immutable journal in the caller's transaction."""
    if not isinstance(lines, list) or len(lines) < 2:
        raise ValueError("القيد المحاسبي يجب أن يحتوي على بندين على الأقل")

    normalized: list[dict[str, Any]] = []
    for line in lines:
        if not isinstance(line, Mapping):
            raise ValueError("بيانات بند القيد غير صحيحة")

        debit = _exact_int(line.get("debit", 0) or 0, "المبلغ المدين")
        credit = _exact_int(line.get("credit", 0) or 0, "المبلغ الدائن")
        account_id = _exact_int(line.get("account_id"), "معرف الحساب")

        if account_id <= 0:
            raise ValueError("معرف الحساب غير صحيح")
        if (
            debit < 0
            or credit < 0
            or (debit > 0 and credit > 0)
            or (debit == 0 and credit == 0)
        ):
            raise ValueError(
                "كل بند قيد يجب أن يكون مدينًا أو دائنًا فقط وبقيمة موجبة"
            )

        partner_id = line.get("partner_id")
        if partner_id is not None:
            partner_id = _exact_int(partner_id, "معرف الشريك")
            if partner_id <= 0:
                raise ValueError("معرف الشريك غير صحيح")

        normalized.append({
            **line,
            "account_id": account_id,
            "partner_id": partner_id,
            "debit": debit,
            "credit": credit,
        })

    total_debit = sum(line["debit"] for line in normalized)
    total_credit = sum(line["credit"] for line in normalized)
    if total_debit <= 0 or total_debit != total_credit:
        raise ValueError(
            f"القيد غير متوازن: المدين {minor_to_money(total_debit)}، "
            f"الدائن {minor_to_money(total_credit)}"
        )

    number = _next_number(c, "JOURNAL")
    c.execute(
        """
        INSERT INTO journal_entries
            (number, entry_date, description, source_type, source_id, status, user_id)
        VALUES (%s, %s, %s, %s, %s, 'DRAFT', %s)
        """,
        (
            number,
            date.today().isoformat(),
            str(description).strip(),
            str(source_type).strip(),
            _exact_int(source_id, "معرف المستند"),
            user_id,
        ),
    )
    entry_id = int(c.lastrowid)

    for line in normalized:
        c.execute(
            """
            INSERT INTO journal_lines
                (entry_id, account_id, partner_id, debit, credit, description)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                entry_id,
                line["account_id"],
                line["partner_id"],
                line["debit"],
                line["credit"],
                line.get("description") or None,
            ),
        )

    c.execute(
        "UPDATE journal_entries SET status = 'POSTED' WHERE id = %s AND status = 'DRAFT'",
        (entry_id,),
    )
    if c.rowcount != 1:
        raise RuntimeError("تعذر ترحيل القيد المحاسبي")
    return entry_id



# ---------------------------------------------------------------------------
# Cashier context, product lookup and customer lookup
# ---------------------------------------------------------------------------
def get_cashier_context(user_id: int) -> dict[str, Any]:
    user_id = _exact_int(user_id, "معرف المستخدم")
    if user_id <= 0:
        raise ValueError("معرف المستخدم غير صحيح")

    return {
        "warehouses": db.fetch_all(
            """
            SELECT id, name, is_default
            FROM warehouses
            WHERE is_active = 1
            ORDER BY is_default DESC, name
            """
        ) or [],
        "customers": db.fetch_all(
            """
            SELECT id, name, COALESCE(phone, '')
            FROM partners
            WHERE is_customer = 1 AND is_active = 1
            ORDER BY name
            """
        ) or [],
        "payment_methods": db.fetch_all(
            """
            SELECT pm.id, pm.name, pm.kind
            FROM payment_methods pm
            JOIN accounts a
              ON a.id = pm.account_id
             AND a.is_active = 1
            WHERE pm.is_active = 1
            ORDER BY pm.name, pm.id
            """
        ) or [],
        "open_shift": get_open_shift(user_id),
        "last_shift": db.fetch_one(
            """
            SELECT id, opening_cash, opened_at
            FROM cash_shifts
            WHERE user_id = %s
            ORDER BY id DESC
            LIMIT 1
            """,
            (user_id,),
        ),
        "currency_decimals": get_currency_decimals(),
    }




def _normalize_cashier_product_text(value: Any) -> str:
    """Normalize Arabic/English names for forgiving cashier product matching."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = text.translate(str.maketrans({
        "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
        "ى": "ي", "ؤ": "و", "ئ": "ي", "ة": "ه",
    }))

    normalized_chars: list[str] = []
    for char in text:
        # Remove Arabic diacritics and tatweel.
        if "\u064b" <= char <= "\u065f" or char in {"\u0670", "\u0640"}:
            continue
        # Treat Arabic-Indic and Persian digits like their ASCII equivalents.
        if char.isdigit():
            try:
                normalized_chars.append(str(unicodedata.digit(char)))
                continue
            except (TypeError, ValueError):
                pass
        normalized_chars.append(char)

    text = "".join(normalized_chars)
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def _cashier_product_name_score(query: str, product_name: str) -> float:
    """Return a 0..1 score describing how well a name matches the query."""
    query_norm = _normalize_cashier_product_text(query)
    name_norm = _normalize_cashier_product_text(product_name)
    if not query_norm or not name_norm:
        return 0.0
    if query_norm == name_norm:
        return 1.0

    # A full query contained in a product name is a strong partial match.
    if len(query_norm) >= 3 and query_norm in name_norm:
        return 0.96
    if len(name_norm) >= 3 and name_norm in query_norm:
        return 0.92

    sequence_score = SequenceMatcher(None, query_norm, name_norm).ratio()
    query_tokens = query_norm.split()
    name_tokens = name_norm.split()
    if not query_tokens or not name_tokens:
        return sequence_score

    # Match each query token against the closest token in the product name.
    token_scores = [
        max(SequenceMatcher(None, token, candidate).ratio() for candidate in name_tokens)
        for token in query_tokens
    ]
    close_token_coverage = sum(score >= 0.72 for score in token_scores) / len(token_scores)
    average_token_score = sum(token_scores) / len(token_scores)
    return max(
        sequence_score,
        average_token_score * 0.88,
        close_token_coverage * 0.90,
    )


def _cashier_product_relation_score(first_name: str, second_name: str) -> float:
    """Measure how closely two product names are related to one another."""
    first = _normalize_cashier_product_text(first_name)
    second = _normalize_cashier_product_text(second_name)
    if not first or not second:
        return 0.0
    if first == second:
        return 1.0

    sequence_score = SequenceMatcher(None, first, second).ratio()
    first_tokens = set(first.split())
    second_tokens = set(second.split())
    if not first_tokens or not second_tokens:
        return sequence_score

    shared = first_tokens & second_tokens
    if not shared:
        # A modest character-level resemblance alone can connect unrelated
        # Arabic words, so require a much stronger score when no word is shared.
        return sequence_score if sequence_score >= 0.55 else 0.0

    union = first_tokens | second_tokens
    jaccard_score = len(shared) / len(union)
    shorter_name_coverage = len(shared) / min(len(first_tokens), len(second_tokens))
    return max(sequence_score, jaccard_score, shorter_name_coverage * 0.72)


def search_cashier_products(
    query: str,
    warehouse_id: int | None = None,
    *,
    limit: int = 30,
    primary_threshold: float = 0.72,
    related_threshold: float = 0.34,
) -> tuple[tuple | None, list[tuple]]:
    """Return one confident product match and a ranked list of related products."""
    query = str(query or "").strip()
    if not query:
        return None, []

    limit = _exact_int(limit, "حد نتائج البحث")
    if limit < 1:
        return None, []
    if warehouse_id is not None:
        warehouse_id = _exact_int(warehouse_id, "معرف المخزن")
        if warehouse_id <= 0:
            raise ValueError("معرف المخزن غير صحيح")

    try:
        primary_threshold = float(primary_threshold)
        related_threshold = float(related_threshold)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("حدود مطابقة البحث غير صحيحة") from None

    if not (0 <= primary_threshold <= 1 and 0 <= related_threshold <= 1):
        raise ValueError("حدود مطابقة البحث يجب أن تكون بين 0 و1")

    query_norm = _normalize_cashier_product_text(query)
    if not query_norm:
        return None, []

    # Include direct SQL matches (including identifiers) plus the bounded
    # catalogue for fuzzy matching. Product tuple layout remains unchanged.
    candidates_by_id: dict[int, tuple] = {}
    for product in get_cashier_products(query, warehouse_id):
        candidates_by_id[int(product[0])] = product
    for product in get_cashier_products("", warehouse_id):
        candidates_by_id[int(product[0])] = product

    candidates = list(candidates_by_id.values())
    if not candidates:
        return None, []

    code_matches = [
        product
        for product in candidates
        if query_norm in {
            _normalize_cashier_product_text(
                product[2] if len(product) > 2 else ""
            ),
            _normalize_cashier_product_text(
                product[3] if len(product) > 3 else ""
            ),
        }
    ]

    if code_matches:
        code_matches.sort(
            key=lambda product: (
                _normalize_cashier_product_text(
                    product[3] if len(product) > 3 else ""
                ) != query_norm,
                str(product[1] or "").casefold(),
            )
        )
        primary = code_matches[0]
    else:
        ranked = sorted(
            (
                (
                    _cashier_product_name_score(query, str(product[1] or "")),
                    product,
                )
                for product in candidates
            ),
            key=lambda item: (
                -item[0],
                str(item[1][1] or "").casefold(),
                int(item[1][0]),
            ),
        )
        best_score, best_product = ranked[0]
        second_score = ranked[1][0] if len(ranked) > 1 else 0.0
        exact_name = (
            _normalize_cashier_product_text(best_product[1]) == query_norm
        )
        confident = (
            best_score >= primary_threshold
            and (
                exact_name
                or len(ranked) == 1
                or best_score - second_score >= 0.04
            )
        )
        primary = best_product if confident else None

    if primary is not None:
        related_ranked = [
            (
                _cashier_product_relation_score(
                    str(primary[1] or ""),
                    str(product[1] or ""),
                ),
                product,
            )
            for product in candidates
            if int(product[0]) != int(primary[0])
        ]
        related = [
            product
            for score, product in sorted(
                related_ranked,
                key=lambda item: (
                    -item[0],
                    str(item[1][1] or "").casefold(),
                    int(item[1][0]),
                ),
            )
            if score >= related_threshold
        ][:limit]
        return primary, related

    relevant_ranked = [
        (_cashier_product_name_score(query, str(product[1] or "")), product)
        for product in candidates
    ]
    relevant = [
        product
        for score, product in sorted(
            relevant_ranked,
            key=lambda item: (
                -item[0],
                str(item[1][1] or "").casefold(),
                int(item[1][0]),
            ),
        )
        if score >= 0.30
    ][:limit]
    return None, relevant



def get_cashier_products(
    query: str = "",
    warehouse_id: int | None = None,
) -> list[tuple]:
    """Return active products with live effective prices and warehouse stock.

    Tuple positions are preserved for the existing cashier UI:
    0=id, 1=name, 2=sku, 3=barcode, 4=sell price, 5=stock,
    6=min quantity, 7=track stock, 8=cost price, 9=tax rate bp,
    10=section, 11=color, 12=full section path.
    """
    query = str(query or "").strip()
    params: list[Any] = []

    if warehouse_id is None:
        stock_expr = """
            COALESCE(
                (
                    SELECT SUM(sl.quantity)
                    FROM stock_levels AS sl
                    WHERE sl.product_id = p.id
                ),
                0
            )
        """
    else:
        warehouse_id = _exact_int(warehouse_id, "معرف المخزن")
        if warehouse_id <= 0:
            raise ValueError("معرف المخزن غير صحيح")
        stock_expr = """
            COALESCE(
                (
                    SELECT sl.quantity
                    FROM stock_levels AS sl
                    WHERE sl.product_id = p.id
                      AND sl.warehouse_id = %s
                ),
                0
            )
        """
        params.append(warehouse_id)

    sql = f"""
        WITH RECURSIVE section_paths AS (
            SELECT
                s.id,
                s.parent_id,
                CAST(s.name AS CHAR(1000)) AS full_path
            FROM sections AS s
            WHERE s.parent_id IS NULL

            UNION ALL

            SELECT
                child.id,
                child.parent_id,
                CONCAT(parent.full_path, ' / ', child.name)
            FROM sections AS child
            JOIN section_paths AS parent
              ON child.parent_id = parent.id
        )
        SELECT
            p.id,
            p.name,
            COALESCE(p.sku, ''),
            COALESCE((
                SELECT pb.barcode
                FROM product_barcodes AS pb
                WHERE pb.product_id = p.id
                ORDER BY pb.is_primary DESC, pb.id
                LIMIT 1
            ), ''),
            COALESCE(pps.effective_sell_price, p.sell_price),
            {stock_expr},
            p.min_quantity,
            p.track_stock,
            COALESCE(pps.effective_cost_price, p.cost_price),
            COALESCE((
                SELECT tr.rate_bp
                FROM tax_rates AS tr
                WHERE tr.id = p.tax_rate_id
                  AND tr.is_active = 1
            ), 0),
            COALESCE(s.name, ''),
            COALESCE(p.color, ''),
            COALESCE(sp.full_path, s.name, '')
        FROM products AS p
        LEFT JOIN product_price_summary AS pps
          ON pps.product_id = p.id
        LEFT JOIN sections AS s
          ON s.id = p.section_id
        LEFT JOIN section_paths AS sp
          ON sp.id = p.section_id
        WHERE p.is_active = 1
    """

    if query:
        sql += """
            AND (
                p.name LIKE %s
                OR p.sku = %s
                OR EXISTS (
                    SELECT 1
                    FROM product_barcodes AS pb
                    WHERE pb.product_id = p.id
                      AND pb.barcode = %s
                )
            )
            ORDER BY
                CASE
                    WHEN p.sku = %s THEN 0
                    WHEN EXISTS (
                        SELECT 1
                        FROM product_barcodes AS pb
                        WHERE pb.product_id = p.id
                          AND pb.barcode = %s
                    ) THEN 0
                    ELSE 1
                END,
                p.name
            LIMIT 100
        """
        params.extend([
            f"%{query}%",
            query,
            query,
            query,
            query,
        ])
    else:
        sql += " ORDER BY p.name LIMIT 500"

    return db.fetch_all(sql, tuple(params)) or []





def get_cashier_product_groups(warehouse_id: int | None = None):
    """Group the current cashier catalogue by its first three section levels."""
    rows = get_cashier_products("", warehouse_id)
    grouped: dict[str, list[tuple]] = {}
    ungrouped: list[tuple] = []

    for row in rows:
        path = str(row[12] or "").strip() if len(row) > 12 else ""
        parts = [part.strip() for part in path.split(" / ") if part.strip()]
        if not parts:
            ungrouped.append(row)
            continue
        group_name = " / ".join(parts[:3])
        grouped.setdefault(group_name, []).append(row)

    return (
        sorted(grouped.items(), key=lambda item: item[0].casefold()),
        ungrouped,
    )




def get_customer_by_name_phone(name: str, phone: str | None = None) -> int | None:
    name = str(name or "").strip()
    phone = str(phone or "").strip()
    if not name:
        return None

    if phone:
        row = db.fetch_one(
            """
            SELECT id
            FROM partners
            WHERE is_customer = 1
              AND is_active = 1
              AND LOWER(name) = LOWER(%s)
              AND COALESCE(phone, '') = %s
            LIMIT 1
            """,
            (name, phone),
        )
    else:
        row = db.fetch_one(
            """
            SELECT id
            FROM partners
            WHERE is_customer = 1
              AND is_active = 1
              AND LOWER(name) = LOWER(%s)
            LIMIT 1
            """,
            (name,),
        )
    return _exact_int(row[0], "معرف العميل") if row else None



def get_username_id(username: str) -> int | None:
    """Return an active user's ID for a username."""
    username = str(username or "").strip()
    if not username:
        return None

    row = db.fetch_one(
        """
        SELECT id
        FROM users
        WHERE LOWER(username) = LOWER(%s)
          AND is_active = 1
        LIMIT 1
        """,
        (username,),
    )
    return _exact_int(row[0], "معرف المستخدم") if row else None



def get_open_shift(user_id: int):
    user_id = _exact_int(user_id, "معرف المستخدم")
    if user_id <= 0:
        return None
    return db.fetch_one(
        """
        SELECT id, opening_cash, opened_at
        FROM cash_shifts
        WHERE user_id = %s AND status = 'OPEN'
        ORDER BY id DESC
        LIMIT 1
        """,
        (user_id,),
    )



def _session_date_from_value(opened_at: Any) -> str:
    if opened_at:
        text = str(opened_at).strip()
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            try:
                return date.fromisoformat(text[:10]).isoformat()
            except ValueError:
                pass
    return date.today().isoformat()


def get_cashier_session_folder(shift_id: int, create: bool = True) -> str:
    shift_id = _exact_int(shift_id, "معرف الوردية")
    if shift_id <= 0:
        raise ValueError("معرف الوردية غير صحيح")

    shift = db.fetch_one(
        "SELECT opened_at FROM cash_shifts WHERE id = %s",
        (shift_id,),
    )
    if not shift:
        raise ValueError("الوردية غير موجودة")

    folder = CASHIER_REPORTS_ROOT / _session_date_from_value(shift[0])
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return str(folder)



# ---------------------------------------------------------------------------
# Shift open / close
# ---------------------------------------------------------------------------
def open_cashier_shift(user_id: int, opening_cash_minor: int = 0) -> int:
    user_id = _exact_int(user_id, "معرف المستخدم")
    opening_cash_minor = _exact_int(opening_cash_minor, "رصيد بداية الوردية")
    if user_id <= 0:
        raise ValueError("معرف المستخدم غير صحيح")
    if opening_cash_minor < 0:
        raise ValueError("رصيد بداية الوردية لا يمكن أن يكون سالبًا")

    with db.transaction() as c:
        # The exclusive user-row lock serializes two simultaneous attempts to
        # open a shift even when neither transaction can see an existing shift.
        _require_active_user(c, user_id, exclusive=True)
        existing = c.execute(
            """
            SELECT id
            FROM cash_shifts
            WHERE user_id = %s AND status = 'OPEN'
            LIMIT 1
            FOR UPDATE
            """,
            (user_id,),
        ).fetchone()
        if existing:
            raise ValueError("لديك وردية مفتوحة بالفعل")

        c.execute(
            """
            INSERT INTO cash_shifts (user_id, opening_cash, note, status)
            VALUES (%s, %s, %s, 'OPEN')
            """,
            (user_id, opening_cash_minor, "بدأت من صفحة الكاشير"),
        )
        shift_id = int(c.lastrowid)

        shift = c.execute(
            "SELECT opened_at FROM cash_shifts WHERE id = %s",
            (shift_id,),
        ).fetchone()
        folder_date = _session_date_from_value(shift[0] if shift else None)
        # Create the report directory before commit. An empty directory is
        # harmless if a later database statement causes rollback.
        (CASHIER_REPORTS_ROOT / folder_date).mkdir(parents=True, exist_ok=True)

        _audit(
            c,
            user_id,
            "OPEN_SHIFT",
            "cash_shifts",
            shift_id,
            {"opening_cash": opening_cash_minor, "status": "OPEN"},
        )

    return shift_id



def close_cashier_shift(
    shift_id: int,
    closing_cash_minor: int,
    user_id: int,
) -> int:
    shift_id = _exact_int(shift_id, "معرف الوردية")
    user_id = _exact_int(user_id, "معرف المستخدم")
    closing_cash_minor = _exact_int(closing_cash_minor, "النقد الفعلي")
    if shift_id <= 0 or user_id <= 0:
        raise ValueError("بيانات الوردية غير صحيحة")
    if closing_cash_minor < 0:
        raise ValueError("النقد الفعلي لا يمكن أن يكون سالبًا")

    with db.transaction() as c:
        # This exclusive lock waits for all cashier transactions holding the
        # shared shift lock, and prevents new sales/returns from joining it.
        shift = c.execute(
            """
            SELECT opening_cash, status
            FROM cash_shifts
            WHERE id = %s AND user_id = %s
            FOR UPDATE
            """,
            (shift_id, user_id),
        ).fetchone()
        if not shift or shift[1] != "OPEN":
            raise ValueError("الوردية غير موجودة أو مغلقة")

        cash_in = c.execute(
            """
            SELECT COALESCE(SUM(py.amount), 0)
            FROM payments py
            JOIN payment_methods pm ON pm.id = py.method_id
            WHERE py.shift_id = %s AND py.direction = 'IN' AND pm.kind = 'CASH'
            """,
            (shift_id,),
        ).fetchone()[0]

        cash_out = c.execute(
            """
            SELECT COALESCE(SUM(py.amount), 0)
            FROM payments py
            JOIN payment_methods pm ON pm.id = py.method_id
            WHERE py.shift_id = %s AND py.direction = 'OUT' AND pm.kind = 'CASH'
            """,
            (shift_id,),
        ).fetchone()[0]

        cash_expenses = c.execute(
            """
            SELECT COALESCE(SUM(e.amount), 0)
            FROM expenses e
            JOIN payment_methods pm ON pm.id = e.method_id
            WHERE e.shift_id = %s AND pm.kind = 'CASH'
            """,
            (shift_id,),
        ).fetchone()[0]

        # Compatibility for returns posted by older versions of the cashier
        # service: those returns credited the first original receipt account
        # but did not create an OUT payment record. New returns create OUT
        # payments, so they are already included in cash_out and excluded here.
        legacy_cash_returns = c.execute(
            """
            SELECT COALESCE(SUM(r.total), 0)
            FROM sales r
            JOIN sales original ON original.id = r.original_sale_id
            JOIN payment_allocations original_alloc
              ON original_alloc.document_type = 'SALE'
             AND original_alloc.document_id = original.id
            JOIN payments original_payment
              ON original_payment.id = original_alloc.payment_id
             AND original_payment.direction = 'IN'
            JOIN payment_methods original_method
              ON original_method.id = original_payment.method_id
             AND original_method.kind = 'CASH'
            WHERE r.shift_id = %s
              AND r.status = 'POSTED'
              AND r.sale_type = 'RETURN'
              AND r.customer_id IS NULL
              AND original.customer_id IS NULL
              AND original_payment.id = (
                    SELECT MIN(first_payment.id)
                    FROM payment_allocations first_alloc
                    JOIN payments first_payment
                      ON first_payment.id = first_alloc.payment_id
                     AND first_payment.direction = 'IN'
                    WHERE first_alloc.document_type = 'SALE'
                      AND first_alloc.document_id = original.id
              )
              AND NOT EXISTS (
                    SELECT 1
                    FROM payment_allocations refund_alloc
                    JOIN payments refund_payment
                      ON refund_payment.id = refund_alloc.payment_id
                     AND refund_payment.direction = 'OUT'
                    WHERE refund_alloc.document_type = 'SALE'
                      AND refund_alloc.document_id = r.id
              )
            """,
            (shift_id,),
        ).fetchone()[0]

        expected = (
            _exact_int(shift[0] or 0, "رصيد بداية الوردية")
            + _exact_int(cash_in or 0, "المقبوضات النقدية")
            - _exact_int(cash_out or 0, "المدفوعات النقدية")
            - _exact_int(cash_expenses or 0, "المصروفات النقدية")
            - _exact_int(legacy_cash_returns or 0, "المرتجعات النقدية القديمة")
        )

        c.execute(
            """
            UPDATE cash_shifts
            SET closed_at = CURRENT_TIMESTAMP,
                closing_cash = %s,
                expected_cash = %s,
                status = 'CLOSED'
            WHERE id = %s AND status = 'OPEN'
            """,
            (closing_cash_minor, expected, shift_id),
        )
        if c.rowcount != 1:
            raise RuntimeError("تعذر إغلاق الوردية")

        _audit(
            c,
            user_id,
            "CLOSE_SHIFT",
            "cash_shifts",
            shift_id,
            {
                "status": "CLOSED",
                "closing_cash": closing_cash_minor,
                "expected_cash": expected,
            },
        )
        return expected



# ---------------------------------------------------------------------------
# Sale posting
# ---------------------------------------------------------------------------
def create_cashier_sale(
    items: list[dict[str, Any]],
    cashier_id: int,
    warehouse_id: int,
    payment_method_id: int | None,
    amount_paid_minor: int,
    customer_id: int | None = None,
    new_customer_name: str | None = None,
    new_customer_phone: str | None = None,
    shift_id: int | None = None,
    note: str = "",
    expected_total_minor: int | None = None,
) -> dict[str, Any]:
    """Atomically post a sale, product stock movements, payment and journals.

    ``dynamic_bom_quantities`` is a mapping of product_bom.id -> material
    quantity per sold finished-product unit. Missing BOM lines use the saved
    BOM quantity. Raw materials in this schema are cost inputs, not warehouse
    stock items; therefore the sale snapshots their cost into sale_items.unit_cost
    and audit_log rather than inventing raw-material stock movements.
    """
    if not isinstance(items, list) or not items:
        raise ValueError("السلة فارغة")
    if shift_id is None:
        raise ValueError("ابدأ وردية الكاشير قبل إتمام البيع حتى يمكن تسوية النقدية")

    try:
        cashier_id = _exact_int(cashier_id, "معرف الكاشير")
        warehouse_id = _exact_int(warehouse_id, "معرف المخزن")
        shift_id = _exact_int(shift_id, "معرف الوردية")
        amount_paid_minor = _exact_int(amount_paid_minor, "المبلغ المدفوع")
        if customer_id is not None:
            customer_id = _exact_int(customer_id, "معرف العميل")
        if payment_method_id is not None:
            payment_method_id = _exact_int(payment_method_id, "طريقة الدفع")
        if expected_total_minor is not None:
            expected_total_minor = _exact_int(expected_total_minor, "الإجمالي المتوقع")
    except (TypeError, ValueError, OverflowError):
        raise ValueError("بيانات البيع غير صحيحة") from None

    if min(cashier_id, warehouse_id, shift_id) <= 0:
        raise ValueError("بيانات البيع غير صحيحة")
    if customer_id is not None and customer_id <= 0:
        raise ValueError("معرف العميل غير صحيح")
    if payment_method_id is not None and payment_method_id <= 0:
        raise ValueError("طريقة الدفع غير صحيحة")
    if amount_paid_minor < 0:
        raise ValueError("المبلغ المدفوع لا يمكن أن يكون سالبًا")

    # The UI stores one cart row per product. Keep this invariant at the
    # service boundary because sale_items and returns identify a product line
    # by product_id, not by a cart-row/BOM-variant identifier.
    normalized: dict[int, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("بيانات المنتجات غير صحيحة")
        try:
            pid = _exact_int(item["product_id"], "معرف المنتج")
            quantity = _quantity_decimal(item["quantity"], "الكمية", max_places=3)
        except (KeyError, TypeError, ValueError):
            raise ValueError("بيانات المنتجات أو الكميات غير صحيحة") from None
        if pid <= 0:
            raise ValueError("معرف المنتج غير صحيح")

        raw_dynamic = item.get("dynamic_bom_quantities") or {}
        if not isinstance(raw_dynamic, Mapping):
            raise ValueError("بيانات كميات BOM الديناميكية غير صحيحة")

        dynamic: dict[int, Decimal] = {}
        for raw_line_id, raw_quantity in raw_dynamic.items():
            line_id = _exact_int(raw_line_id, "معرف بند BOM")
            if line_id <= 0 or line_id in dynamic:
                raise ValueError("معرف بند BOM غير صحيح أو مكرر")
            dynamic[line_id] = _quantity_decimal(
                raw_quantity,
                "كمية مادة BOM",
                max_places=6,
                allow_zero=True,
            )

        if pid in normalized:
            existing = normalized[pid]
            if existing["dynamic_bom_quantities"] != dynamic:
                raise ValueError(
                    "لا يمكن إضافة المنتج نفسه إلى السلة بأكثر من تركيبة BOM. "
                    "اجمع الكميات في بند واحد أو استخدم إعداد BOM واحدًا."
                )
            existing["quantity"] += quantity
        else:
            normalized[pid] = {
                "quantity": quantity,
                "dynamic_bom_quantities": dynamic,
            }

    with db.transaction() as c:
        warehouse = c.execute(
            "SELECT is_active FROM warehouses WHERE id = %s FOR SHARE",
            (warehouse_id,),
        ).fetchone()
        if not warehouse or not warehouse[0]:
            raise ValueError("اختر مخزنًا نشطًا")

        _require_active_user(c, cashier_id, "حساب الكاشير غير موجود أو غير نشط")
        _require_open_shift(c, shift_id, cashier_id)

        method = None
        if amount_paid_minor > 0:
            if payment_method_id is None:
                raise ValueError("اختر طريقة الدفع")
            method = c.execute(
                """
                SELECT pm.account_id, pm.kind, pm.is_active
                FROM payment_methods pm
                JOIN accounts a
                  ON a.id = pm.account_id
                 AND a.is_active = 1
                WHERE pm.id = %s
                FOR SHARE
                """,
                (payment_method_id,),
            ).fetchone()
            if not method or not method[2] or not method[0]:
                raise ValueError(
                    "طريقة الدفع غير نشطة أو غير مرتبطة بحساب أستاذ نشط"
                )

        new_customer_name = str(new_customer_name or "").strip()
        new_customer_phone = str(new_customer_phone or "").strip() or None
        if customer_id is not None and (new_customer_name or new_customer_phone):
            raise ValueError(
                "اختر عميلًا موجودًا أو أدخل بيانات عميل جديد، وليس الاثنين معًا"
            )
        if new_customer_phone and not new_customer_name:
            raise ValueError("أدخل اسم العميل مع رقم الهاتف")

        if new_customer_name:
            if customer_id is not None:
                raise ValueError(
                    "اختر عميلًا موجودًا أو أدخل عميلًا جديدًا، وليس الاثنين معًا"
                )
            existing = c.execute(
                """
                SELECT id, is_active
                FROM partners
                WHERE is_customer = 1
                  AND LOWER(name) = LOWER(%s)
                  AND COALESCE(phone, '') = COALESCE(%s, '')
                LIMIT 1
                FOR UPDATE
                """,
                (new_customer_name, new_customer_phone),
            ).fetchone()
            if existing:
                if not existing[1]:
                    raise ValueError("العميل الموجود بهذا الاسم ورقم الهاتف غير نشط")
                customer_id = int(existing[0])
            else:
                c.execute(
                    """
                    INSERT INTO partners (name, phone, is_customer, is_supplier)
                    VALUES (%s, %s, 1, 0)
                    """,
                    (new_customer_name, new_customer_phone),
                )
                customer_id = int(c.lastrowid)
                _audit(
                    c,
                    cashier_id,
                    "CREATE",
                    "partners",
                    customer_id,
                    {
                        "name": new_customer_name,
                        "phone": new_customer_phone,
                        "is_customer": True,
                    },
                    "إنشاء عميل من صفحة الكاشير",
                )

        if customer_id is not None:
            customer_id = _exact_int(customer_id, "معرف العميل")
            customer = c.execute(
                """
                SELECT is_customer, is_active
                FROM partners
                WHERE id = %s
                FOR UPDATE
                """,
                (customer_id,),
            ).fetchone()
            if not customer or not customer[0] or not customer[1]:
                raise ValueError("العميل غير موجود أو غير نشط")

        allow_negative = _setting(c, "allow_negative_stock", "0") == "1"
        line_rows: list[dict[str, Any]] = []
        subtotal = tax_total = cogs_total = 0

        # Lock products in ascending order. This serializes stock checks for a
        # product (even when stock_levels is an aggregate view) and avoids two
        # concurrent checkouts overselling the same product.
        for pid in sorted(normalized):
            cart_line = normalized[pid]
            quantity = cart_line["quantity"]
            dynamic = cart_line["dynamic_bom_quantities"]

            product = c.execute(
                """
                SELECT
                    p.name,
                    p.sell_price,
                    p.cost_price,
                    p.track_stock,
                    p.is_active,
                    p.tax_rate_id,
                    p.cost_price_mode,
                    p.sell_price_mode,
                    COALESCE(p.additional_cost, 0),
                    COALESCE(p.additional_profit, 0)
                FROM products p
                WHERE p.id = %s
                FOR UPDATE
                """,
                (pid,),
            ).fetchone()
            if not product or not product[4]:
                raise ValueError(f"المنتج رقم {pid} غير موجود أو غير نشط")

            (
                name,
                manual_sell_price,
                manual_cost_price,
                track_stock,
                _is_active,
                tax_rate_id,
                cost_price_mode,
                sell_price_mode,
                additional_cost,
                additional_profit,
            ) = product

            if manual_sell_price is None or _exact_int(manual_sell_price, "سعر البيع") < 0:
                raise ValueError(f"سعر البيع غير صحيح للمنتج {name}")
            if manual_cost_price is None or _exact_int(manual_cost_price, "تكلفة المنتج") < 0:
                raise ValueError(f"تكلفة المنتج غير صحيحة للمنتج {name}")
            additional_cost_minor = _exact_int(
                additional_cost or 0, "التكلفة الإضافية"
            )
            additional_profit_minor = _exact_int(
                additional_profit or 0, "الربح الإضافي"
            )

            if additional_cost_minor < 0 or additional_profit_minor < 0:
                raise ValueError(
                    f"التكلفة أو الربح الإضافي غير صحيح للمنتج {name}"
                )
            tax_bp = 0
            if tax_rate_id is not None:
                tax_row = c.execute(
                    """
                    SELECT rate_bp, is_active
                    FROM tax_rates
                    WHERE id = %s
                    FOR SHARE
                    """,
                    (int(tax_rate_id),),
                ).fetchone()
                if not tax_row or not tax_row[1]:
                    raise ValueError(
                        f"معدل الضريبة غير موجود أو غير نشط للمنتج {name}"
                    )
                tax_bp = _exact_int(tax_row[0], "معدل الضريبة")
                if tax_bp < 0:
                    raise ValueError(f"معدل الضريبة غير صحيح للمنتج {name}")

            bom_rows = c.execute(
                """
                SELECT
                    pb.id,
                    pb.quantity,
                    pb.raw_material_id,
                    rm.name,
                    rm.unit_cost,
                    rm.unit_profit
                FROM product_bom pb
                JOIN raw_materials rm ON rm.id = pb.raw_material_id
                WHERE pb.product_id = %s
                ORDER BY pb.id
                FOR SHARE
                """,
                (pid,),
            ).fetchall()

            known_bom_ids = {int(row[0]) for row in bom_rows}
            unknown_ids = set(dynamic) - known_bom_ids
            if unknown_ids:
                raise ValueError(
                    f"بند BOM لا ينتمي إلى المنتج {name}: "
                    + ", ".join(str(value) for value in sorted(unknown_ids))
                )

            material_cost_exact = Decimal("0")
            material_profit_exact = Decimal("0")
            bom_snapshot: list[dict[str, Any]] = []

            for bom_row in bom_rows:
                bom_line_id = int(bom_row[0])
                standard_qty = _quantity_decimal(
                    bom_row[1],
                    f"كمية BOM للمنتج {name}",
                    max_places=6,
                )
                material_id = int(bom_row[2])
                material_name = str(bom_row[3])
                material_unit_cost = _exact_int(
                    bom_row[4], f"تكلفة مادة {material_name}"
                )
                material_profit = _exact_int(
                    bom_row[5], f"ربح مادة {material_name}"
                )

                if material_unit_cost < 0 or material_profit < 0:
                    raise ValueError(f"تكلفة أو ربح مادة {material_name} غير صحيح")

                applied_qty = dynamic.get(bom_line_id, standard_qty)

                material_cost_exact += (
                    applied_qty * Decimal(material_unit_cost)
                )
                material_profit_exact += (
                    applied_qty * Decimal(material_profit)
                )
                bom_snapshot.append({
                    "bom_line_id": bom_line_id,
                    "raw_material_id": material_id,
                    "raw_material_name": material_name,
                    "standard_quantity": str(standard_qty),
                    "applied_quantity_per_product": str(applied_qty),
                    "total_consumed_quantity": str(applied_qty * quantity),
                    "unit_cost_minor": material_unit_cost,
                    "unit_profit_minor": material_profit,
                })

            if dynamic and not bom_rows:
                raise ValueError(f"المنتج {name} لا يحتوي على بنود BOM")
            
            calculated_bom_cost = _money_round(material_cost_exact)
            calculated_bom_profit = _money_round(material_profit_exact)

            calculated_bom_sell = (
                calculated_bom_cost
                + calculated_bom_profit
                + additional_cost_minor
                + additional_profit_minor
            )

            if cost_price_mode == "bom":
                if not bom_rows:
                    raise ValueError(
                        f"المنتج {name} مضبوط على تكلفة BOM لكنه لا يحتوي على BOM"
                    )
                unit_cost = calculated_bom_cost
            else:
                unit_cost = _exact_int(manual_cost_price, "تكلفة المنتج")

            if sell_price_mode == "bom":
                if not bom_rows:
                    raise ValueError(
                        f"المنتج {name} مضبوط على سعر BOM لكنه لا يحتوي على BOM"
                    )
                unit_price = calculated_bom_sell
            else:
                unit_price = _exact_int(manual_sell_price, "سعر البيع")

            if unit_cost < 0 or unit_price < 0:
                raise ValueError(f"سعر أو تكلفة المنتج {name} غير صحيحة")

            if track_stock:
                stock = c.execute(
                    """
                    SELECT quantity
                    FROM stock_levels
                    WHERE product_id = %s AND warehouse_id = %s
                    """,
                    (pid, warehouse_id),
                ).fetchone()
                available = (
                    _decimal_value(stock[0], "رصيد المخزون")
                    if stock else Decimal("0")
                )
                if not available.is_finite():
                    raise ValueError(f"رصيد المخزون غير صحيح للمنتج {name}")
                if quantity > available and not allow_negative:
                    raise ValueError(
                        f"المخزون غير كافٍ للمنتج {name}: المتاح {available}"
                    )

            base = _money_round(quantity * Decimal(unit_price))
            tax = _money_round(
                Decimal(base) * Decimal(tax_bp) / Decimal(10000)
            )
            line_total = base + tax
            cogs = (
                _money_round(quantity * Decimal(unit_cost))
                if track_stock else 0
            )

            subtotal += base
            tax_total += tax
            cogs_total += cogs

            line_rows.append({
                "product_id": pid,
                "name": str(name),
                "quantity": quantity,
                "unit_price": unit_price,
                "unit_cost": unit_cost,
                "tax_rate_bp": tax_bp,
                "tax_amount": tax,
                "line_total": line_total,
                "base": base,
                "cogs": cogs,
                "track_stock": bool(track_stock),
                "bom_snapshot": bom_snapshot,
                "cost_price_mode": str(cost_price_mode),
                "sell_price_mode": str(sell_price_mode),
            })
        total = subtotal + tax_total
        print(
            f"[SALE DEBUG] "
            f"amount_tendered={amount_paid_minor}, "
            f"calculated_total={total}, "
            f"difference={amount_paid_minor - total}, "
            f"currency_decimals={get_currency_decimals()}"
        )
        if total <= 0:
            raise ValueError("لا يمكن إتمام فاتورة بقيمة صفر")

        if expected_total_minor is not None and expected_total_minor != total:
            raise ValueError(
                "تغير إجمالي الفاتورة بسبب تحديث الأسعار أو الضرائب أو كميات BOM. "
                "حدّث السلة وراجع المبلغ المدفوع قبل إتمام البيع."
            )

        # Preserve the actual amount received from the customer.
        amount_tendered_minor = amount_paid_minor

        # Anonymous customers must pay the full invoice.
        # Registered customers may pay partially.
        if customer_id is None and amount_tendered_minor < total:
            raise ValueError(
                "يجب دفع إجمالي الفاتورة بالكامل للعميل النقدي؛ "
                "اختر عميلًا مسجلًا للسماح بالدفع الآجل."
            )

        # Calculate change when the customer pays more than required.
        change_due_minor = max(0, amount_tendered_minor - total)

        if change_due_minor > 0:
            if method is None or str(method[1]).upper() != "CASH":
                raise ValueError(
                    "الدفع بأكثر من إجمالي الفاتورة متاح فقط عند اختيار الدفع النقدي."
                )

        # Only the invoice amount is recorded as payment.
        amount_paid_minor = min(amount_tendered_minor, total)

        sale_number = _next_number(c, "SALE")
        c.execute(
            """
            INSERT INTO sales
                (number, sale_type, customer_id, warehouse_id, cashier_id, shift_id,
                 status, subtotal, tax_total, discount, total, note)
            VALUES (%s, 'SALE', %s, %s, %s, %s, 'POSTED', %s, %s, 0, %s, %s)
            """,
            (
                sale_number,
                customer_id,
                warehouse_id,
                cashier_id,
                shift_id,
                subtotal,
                tax_total,
                total,
                str(note or "").strip() or None,
            ),
        )
        sale_id = int(c.lastrowid)

        for line in line_rows:
            c.execute(
                """
                INSERT INTO sale_items
                    (sale_id, product_id, product_name, quantity, unit_price, unit_cost,
                     line_discount, tax_rate_bp, tax_amount, line_total)
                VALUES (%s, %s, %s, %s, %s, %s, 0, %s, %s, %s)
                """,
                (
                    sale_id,
                    line["product_id"],
                    line["name"],
                    line["quantity"],
                    line["unit_price"],
                    line["unit_cost"],
                    line["tax_rate_bp"],
                    line["tax_amount"],
                    line["line_total"],
                ),
            )
            if line["track_stock"]:
                c.execute(
                    """
                    INSERT INTO stock_movements
                        (product_id, warehouse_id, movement_type, quantity_change,
                         unit_cost, reference_type, reference_id, user_id, note)
                    VALUES (%s, %s, 'SALE', %s, %s, 'SALE', %s, %s, %s)
                    """,
                    (
                        line["product_id"],
                        warehouse_id,
                        -line["quantity"],
                        line["unit_cost"],
                        sale_id,
                        cashier_id,
                        str(note or "").strip() or None,
                    ),
                )

        ar_id = _configured_account_id(c, "account.receivable")
        sales_account_id = _configured_account_id(c, "account.sales")
        sale_journal_lines: list[dict[str, Any]] = [
            {
                "account_id": ar_id,
                "debit": total,
                "credit": 0,
                "partner_id": customer_id,
            },
            {
                "account_id": sales_account_id,
                "debit": 0,
                "credit": subtotal,
                "partner_id": customer_id,
            },
        ]

        if tax_total:
            tax_account_id = _configured_account_id(c, "account.tax_payable")
            sale_journal_lines.append({
                "account_id": tax_account_id,
                "debit": 0,
                "credit": tax_total,
                "partner_id": customer_id,
            })

        if cogs_total:
            cogs_account_id = _configured_account_id(c, "account.cogs")
            inventory_account_id = _configured_account_id(c, "account.inventory")
            sale_journal_lines.extend([
                {
                    "account_id": cogs_account_id,
                    "debit": cogs_total,
                    "credit": 0,
                    "partner_id": customer_id,
                },
                {
                    "account_id": inventory_account_id,
                    "debit": 0,
                    "credit": cogs_total,
                    "partner_id": customer_id,
                },
            ])

        _post_journal(
            c,
            f"فاتورة بيع {sale_number}",
            "SALE",
            sale_id,
            cashier_id,
            sale_journal_lines,
        )

        payment_id = None
        if amount_paid_minor > 0:
            payment_number = _next_number(c, "PAYMENT")
            c.execute(
                """
                INSERT INTO payments
                    (number, direction, partner_id, method_id, shift_id,
                     amount, note, user_id)
                VALUES (%s, 'IN', %s, %s, %s, %s, %s, %s)
                """,
                (
                    payment_number,
                    customer_id,
                    payment_method_id,
                    shift_id,
                    amount_paid_minor,
                    f"تحصيل فاتورة {sale_number}",
                    cashier_id,
                ),
            )
            payment_id = int(c.lastrowid)

            c.execute(
                """
                INSERT INTO payment_allocations
                    (payment_id, document_type, document_id, amount)
                VALUES (%s, 'SALE', %s, %s)
                """,
                (payment_id, sale_id, amount_paid_minor),
            )

            _post_journal(
                c,
                f"تحصيل {payment_number} للفاتورة {sale_number}",
                "PAYMENT",
                payment_id,
                cashier_id,
                [
                    {
                        "account_id": int(method[0]),
                        "debit": amount_paid_minor,
                        "credit": 0,
                        "partner_id": customer_id,
                    },
                    {
                        "account_id": ar_id,
                        "debit": 0,
                        "credit": amount_paid_minor,
                        "partner_id": customer_id,
                    },
                ],
            )
            _audit(
                c,
                cashier_id,
                "CREATE",
                "payments",
                payment_id,
                {
                    "number": payment_number,
                    "direction": "IN",
                    "sale_id": sale_id,
                    "amount": amount_paid_minor,
                    "method_id": payment_method_id,
                },
            )

        _audit(
            c,
            cashier_id,
            "POST",
            "sales",
            sale_id,
            {
                "number": sale_number,
                "customer_id": customer_id,
                "warehouse_id": warehouse_id,
                "subtotal": subtotal,
                "tax_total": tax_total,
                "total": total,
                "amount_paid": amount_paid_minor,
                "payment_id": payment_id,
                "items": [
                    {
                        "product_id": line["product_id"],
                        "quantity": str(line["quantity"]),
                        "unit_price": line["unit_price"],
                        "unit_cost": line["unit_cost"],
                        "bom": line["bom_snapshot"],
                    }
                    for line in line_rows
                ],
            },
        )

        return {
            "sale_id": sale_id,
            "number": sale_number,
            "subtotal": subtotal,
            "tax_total": tax_total,
            "total": total,
            "amount_paid": amount_paid_minor,
            "remaining": total - amount_paid_minor,
            "payment_id": payment_id,
            "item_count": len(line_rows),
            "customer_id": customer_id,
        }



# ---------------------------------------------------------------------------
# Sales returns
# ---------------------------------------------------------------------------
def get_returnable_sales_items(sale_identifier: str | int) -> tuple[int, str, list[tuple]]:
    """Return quantities still eligible for return from one posted sale.

    Return tuple compatibility is preserved:
        (sale_id, sale_number, [(product_id, name, remaining_qty, unit_price, unit_cost), ...])
    """
    identifier = str(sale_identifier or "").strip()
    if not identifier:
        raise ValueError("أدخل رقم الفاتورة أو معرفها")

    numeric_id = -1
    if identifier.isdigit():
        try:
            numeric_id = _exact_int(identifier, "رقم الفاتورة")
        except ValueError:
            numeric_id = -1

    with db.transaction() as c:
        sale = c.execute(
            """
            SELECT id, number, status, sale_type
            FROM sales
            WHERE id = %s OR number = %s
            ORDER BY id DESC
            LIMIT 1
            """,
            (numeric_id, identifier),
        ).fetchone()

        if not sale or sale[2] != "POSTED" or sale[3] != "SALE":
            raise ValueError("فاتورة البيع الأصلية غير موجودة أو غير مرحلة")

        sale_id, sale_number = int(sale[0]), str(sale[1])
        sold_items = c.execute(
            """
            SELECT
                si.product_id,
                MIN(si.product_name),
                SUM(si.quantity),
                MIN(si.unit_price),
                MAX(si.unit_price),
                MIN(si.unit_cost),
                MAX(si.unit_cost)
            FROM sale_items si
            WHERE si.sale_id = %s
            GROUP BY si.product_id
            ORDER BY MIN(si.product_name), si.product_id
            """,
            (sale_id,),
        ).fetchall()

        result: list[tuple] = []
        for row in sold_items:
            pid = int(row[0])
            sold_qty = _decimal_value(row[2] or 0, "كمية الفاتورة")
            returned_row = c.execute(
                """
                SELECT COALESCE(SUM(ri.quantity), 0)
                FROM sales r
                JOIN sale_items ri ON ri.sale_id = r.id
                WHERE r.original_sale_id = %s
                  AND r.sale_type = 'RETURN'
                  AND r.status = 'POSTED'
                  AND ri.product_id = %s
                """,
                (sale_id, pid),
            ).fetchone()
            returned_qty = _decimal_value(
                returned_row[0] if returned_row else 0,
                "كمية المرتجعات",
            )
            remaining = sold_qty - returned_qty

            # The UI contract has one row per product. A historical sale that
            # contains different prices/costs for the same product cannot be
            # represented faithfully by this legacy tuple contract.
            if row[3] != row[4] or row[5] != row[6]:
                raise ValueError(
                    f"المنتج {row[1]} له أكثر من سعر أو تكلفة في الفاتورة القديمة؛ "
                    "يلزم تحديد بند الفاتورة بدل المنتج لإتمام المرتجع بدقة."
                )

            if remaining > 0:
                result.append((
                    pid,
                    str(row[1]),
                    float(remaining),
                    _exact_int(row[3], "سعر الوحدة"),
                    _exact_int(row[5], "تكلفة الوحدة"),
                ))

        return sale_id, sale_number, result



def create_cashier_return(
    original_sale_id: int,
    product_id: int,
    quantity: float,
    cashier_id: int,
    shift_id: int | None = None,
    note: str = "",
) -> int:
    """Post a return using the original sale's historic price, tax and cost.

    Return quantity, discount, tax and COGS are calculated as cumulative
    deltas. This guarantees that several partial returns add up to the exact
    original line totals instead of accumulating independent rounding errors.
    Walk-in refunds are returned to the original payment methods and recorded
    as OUT payments, allowing shift cash reconciliation to remain ledger-based.
    """
    try:
        original_sale_id = _exact_int(original_sale_id, "معرف فاتورة البيع")
        product_id = _exact_int(product_id, "معرف المنتج")
        cashier_id = _exact_int(cashier_id, "معرف الكاشير")
        qty = _quantity_decimal(quantity, "كمية المرتجع", max_places=3)
        if shift_id is None:
            raise ValueError("ابدأ وردية الكاشير قبل تسجيل المرتجع")
        shift_id = _exact_int(shift_id, "معرف الوردية")
    except (TypeError, ValueError, OverflowError):
        raise ValueError("بيانات المرتجع غير صحيحة") from None

    if min(original_sale_id, product_id, cashier_id, shift_id) <= 0:
        raise ValueError("بيانات المرتجع غير صحيحة")

    note = str(note or "").strip() or None

    with db.transaction() as c:
        _require_active_user(c, cashier_id, "حساب الكاشير غير موجود أو غير نشط")
        _require_open_shift(c, shift_id, cashier_id)

        # The original sale row serializes returns against this invoice. A
        # second cashier cannot validate the same remaining quantity in parallel.
        original = c.execute(
            """
            SELECT number, customer_id, warehouse_id, status, sale_type, total
            FROM sales
            WHERE id = %s
            FOR UPDATE
            """,
            (original_sale_id,),
        ).fetchone()
        if not original or original[3] != "POSTED" or original[4] != "SALE":
            raise ValueError("فاتورة البيع الأصلية غير موجودة أو غير مرحلة")

        line = c.execute(
            """
            SELECT
                MIN(si.product_name),
                SUM(si.quantity),
                SUM(ROUND(si.quantity * si.unit_price, 0)),
                MIN(si.unit_price),
                MAX(si.unit_price),
                MIN(si.unit_cost),
                MAX(si.unit_cost),
                SUM(si.line_discount),
                SUM(si.tax_amount),
                MAX(si.tax_rate_bp)
            FROM sale_items si
            WHERE si.sale_id = %s AND si.product_id = %s
            GROUP BY si.product_id
            """,
            (original_sale_id, product_id),
        ).fetchone()

        if not line or line[1] is None:
            raise ValueError("المنتج غير موجود ضمن فاتورة البيع الأصلية")

        (
            product_name,
            sold_qty_raw,
            original_base_raw,
            min_unit_price,
            max_unit_price,
            min_unit_cost,
            max_unit_cost,
            original_discount_raw,
            original_tax_raw,
            tax_rate_bp_raw,
        ) = line

        sold_qty = _decimal_value(sold_qty_raw, "كمية البيع الأصلية")
        original_base = _exact_int(original_base_raw or 0, "إجمالي أساس المنتج")
        original_discount = _exact_int(original_discount_raw or 0, "خصم المنتج الأصلي")
        original_tax = _exact_int(original_tax_raw or 0, "ضريبة المنتج الأصلية")
        if sold_qty <= 0 or min_unit_price is None or min_unit_cost is None:
            raise ValueError("بيانات بند الفاتورة الأصلية غير صالحة")
        if original_discount < 0 or original_discount > original_base or original_tax < 0:
            raise ValueError("بيانات الخصم أو الضريبة في الفاتورة الأصلية غير صالحة")

        returned_row = c.execute(
            """
            SELECT COALESCE(SUM(ri.quantity), 0)
            FROM sales r
            JOIN sale_items ri ON ri.sale_id = r.id
            WHERE r.original_sale_id = %s
              AND r.sale_type = 'RETURN'
              AND r.status = 'POSTED'
              AND ri.product_id = %s
            """,
            (original_sale_id, product_id),
        ).fetchone()
        returned_before = _decimal_value(
            returned_row[0] if returned_row else 0,
            "الكمية المرتجعة سابقًا",
        )
        remaining = sold_qty - returned_before
        if qty > remaining:
            raise ValueError(
                f"الكمية المتبقية للمرتجع {max(remaining, Decimal('0')):g} فقط"
            )

        # Legacy UI returns one row per product. Modern sale posting writes one
        # row per product. Reject old multi-price rows rather than manufacture
        # a false unit price/cost in the return history.
        if min_unit_price != max_unit_price or min_unit_cost != max_unit_cost:
            raise ValueError(
                f"المنتج {product_name} له أكثر من سعر أو تكلفة في الفاتورة؛ "
                "لا يمكن إرجاعه باستخدام واجهة المرتجع الحالية."
            )

        returned_after = returned_before + qty

        def cumulative_share(total_value: int, cumulative_qty: Decimal) -> int:
            return _money_round(
                Decimal(total_value) * cumulative_qty / sold_qty
            )

        base_before = cumulative_share(original_base, returned_before)
        base_after = cumulative_share(original_base, returned_after)
        base = base_after - base_before

        discount_before = cumulative_share(original_discount, returned_before)
        discount_after = cumulative_share(original_discount, returned_after)
        discount = discount_after - discount_before

        tax_before = cumulative_share(original_tax, returned_before)
        tax_after = cumulative_share(original_tax, returned_after)
        tax_amount = tax_after - tax_before

        if base < 0 or discount < 0 or discount > base or tax_amount < 0:
            raise ValueError("تعذر توزيع قيم الفاتورة الأصلية على كمية المرتجع")

        total = base - discount + tax_amount
        if total <= 0:
            raise ValueError("لا يمكن إنشاء مرتجع بقيمة صفر")

        # Determine whether the original sale actually reduced finished-goods
        # stock. Current products.track_stock may have changed since the sale.
        stock_origin = c.execute(
            """
            SELECT
                COUNT(*),
                COALESCE(SUM(-quantity_change), 0),
                COALESCE(SUM(ROUND(ABS(quantity_change) * unit_cost, 0)), 0)
            FROM stock_movements
            WHERE product_id = %s
              AND movement_type = 'SALE'
              AND reference_type = 'SALE'
              AND reference_id = %s
            """,
            (product_id, original_sale_id),
        ).fetchone()

        has_stock_movement = bool(stock_origin and int(stock_origin[0] or 0) > 0)
        original_stock_qty = (
            _decimal_value(stock_origin[1] or 0, "كمية حركة المخزون الأصلية")
            if has_stock_movement else Decimal("0")
        )
        original_cogs = (
            _exact_int(stock_origin[2] or 0, "تكلفة المخزون الأصلية")
            if has_stock_movement else 0
        )

        if has_stock_movement and original_stock_qty != sold_qty:
            raise ValueError(
                "حركة مخزون الفاتورة الأصلية لا تطابق كمية بند البيع؛ "
                "يلزم فحص سجل حركة المخزون قبل تسجيل المرتجع."
            )

        cogs_before = cumulative_share(original_cogs, returned_before) if has_stock_movement else 0
        cogs_after = cumulative_share(original_cogs, returned_after) if has_stock_movement else 0
        cogs_reversal = cogs_after - cogs_before
        average_unit_cost = (
            _money_round(Decimal(original_cogs) / sold_qty)
            if has_stock_movement else _exact_int(min_unit_cost, "تكلفة الوحدة")
        )

        number = _next_number(c, "SALE_RETURN")
        c.execute(
            """
            INSERT INTO sales
                (number, sale_type, original_sale_id, customer_id, warehouse_id,
                 cashier_id, shift_id, status, subtotal, tax_total, discount, total, note)
            VALUES (%s, 'RETURN', %s, %s, %s, %s, %s, 'POSTED', %s, %s, %s, %s, %s)
            """,
            (
                number,
                original_sale_id,
                original[1],
                original[2],
                cashier_id,
                shift_id,
                base,
                tax_amount,
                discount,
                total,
                note or f"مرتجع من {original[0]}",
            ),
        )
        return_id = int(c.lastrowid)

        c.execute(
            """
            INSERT INTO sale_items
                (sale_id, product_id, product_name, quantity, unit_price, unit_cost,
                 line_discount, tax_rate_bp, tax_amount, line_total)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                return_id,
                product_id,
                str(product_name),
                qty,
                _exact_int(min_unit_price, "سعر الوحدة"),
                average_unit_cost,
                discount,
                _exact_int(tax_rate_bp_raw or 0, "معدل الضريبة"),
                tax_amount,
                total,
            ),
        )

        if has_stock_movement:
            # Product row lock prevents a concurrent sale from passing a stale
            # stock check while this return adds units back to the warehouse.
            product = c.execute(
                "SELECT id FROM products WHERE id = %s FOR UPDATE",
                (product_id,),
            ).fetchone()
            if not product:
                raise ValueError("المنتج المرتبط بالفاتورة لم يعد موجودًا")

            c.execute(
                """
                INSERT INTO stock_movements
                    (product_id, warehouse_id, movement_type, quantity_change,
                     unit_cost, reference_type, reference_id, user_id, note)
                VALUES (%s, %s, 'SALE_RETURN', %s, %s, 'SALE_RETURN', %s, %s, %s)
                """,
                (
                    product_id,
                    int(original[2]),
                    qty,
                    average_unit_cost,
                    return_id,
                    cashier_id,
                    note,
                ),
            )

        returns_account = _configured_account_id(c, "account.sales_returns")
        tax_account = (
            _configured_account_id(c, "account.tax_payable")
            if tax_amount else None
        )
        lines: list[dict[str, Any]] = [{
            "account_id": returns_account,
            "debit": base - discount,
            "credit": 0,
            "partner_id": original[1],
        }]
        if tax_amount:
            lines.append({
                "account_id": tax_account,
                "debit": tax_amount,
                "credit": 0,
                "partner_id": original[1],
            })

        if original[1] is not None:
            # Customer-account returns become a customer credit against AR.
            counter_account = _configured_account_id(c, "account.receivable")
            lines.append({
                "account_id": counter_account,
                "debit": 0,
                "credit": total,
                "partner_id": original[1],
            })
        else:
            # Walk-in returns are paid back through the same tender methods
            # used by the original receipt. Keep a per-method ceiling so total
            # refunds can never exceed the original tender amount.
            original_tenders = c.execute(
                """
                SELECT py.method_id, pm.account_id, SUM(a.amount)
                FROM payment_allocations a
                JOIN payments py
                  ON py.id = a.payment_id
                 AND py.direction = 'IN'
                JOIN payment_methods pm ON pm.id = py.method_id
                WHERE a.document_type = 'SALE'
                  AND a.document_id = %s
                GROUP BY py.method_id, pm.account_id
                ORDER BY py.method_id
                """,
                (original_sale_id,),
            ).fetchall()

            tender_by_method: dict[int, dict[str, int]] = {}
            for method_id_raw, account_id_raw, amount_raw in original_tenders:
                method_id = _exact_int(method_id_raw, "طريقة الدفع الأصلية")
                account_id = _exact_int(account_id_raw, "حساب طريقة الدفع الأصلية")
                amount = _exact_int(amount_raw or 0, "مبلغ الدفع الأصلي")
                if amount <= 0:
                    continue
                tender_by_method[method_id] = {
                    "account_id": account_id,
                    "original": amount,
                    "refunded": 0,
                }

            if not tender_by_method:
                raise ValueError(
                    "لا توجد إيصالات دفع أصلية لهذه الفاتورة؛ "
                    "لا يمكن تحديد طريقة رد المبلغ."
                )

            # Refunds written by this service are allocated to their RETURN
            # sale. Account for them by tender method before allocating more.
            previous_refunds = c.execute(
                """
                SELECT py.method_id, COALESCE(SUM(a.amount), 0)
                FROM sales r
                JOIN payment_allocations a
                  ON a.document_type = 'SALE'
                 AND a.document_id = r.id
                JOIN payments py
                  ON py.id = a.payment_id
                 AND py.direction = 'OUT'
                WHERE r.original_sale_id = %s
                  AND r.sale_type = 'RETURN'
                  AND r.status = 'POSTED'
                GROUP BY py.method_id
                """,
                (original_sale_id,),
            ).fetchall()
            for method_id_raw, amount_raw in previous_refunds:
                method_id = int(method_id_raw)
                if method_id in tender_by_method:
                    tender_by_method[method_id]["refunded"] += _exact_int(
                        amount_raw or 0, "المرتجعات المدفوعة سابقًا"
                    )

            # Older cashier versions created no OUT payment record and credited
            # the first original payment method in the return journal. Attribute
            # those legacy refunds to that same method to avoid double refunds.
            legacy = c.execute(
                """
                SELECT COALESCE(SUM(r.total), 0)
                FROM sales r
                WHERE r.original_sale_id = %s
                  AND r.sale_type = 'RETURN'
                  AND r.status = 'POSTED'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM payment_allocations a
                      JOIN payments py
                        ON py.id = a.payment_id
                       AND py.direction = 'OUT'
                      WHERE a.document_type = 'SALE'
                        AND a.document_id = r.id
                  )
                """,
                (original_sale_id,),
            ).fetchone()
            legacy_amount = _exact_int(
                legacy[0] if legacy else 0,
                "المرتجعات القديمة",
            )
            first_method_id = min(tender_by_method)
            tender_by_method[first_method_id]["refunded"] += legacy_amount

            method_ids = sorted(tender_by_method)
            remaining_capacities = [
                tender_by_method[method_id]["original"]
                - tender_by_method[method_id]["refunded"]
                for method_id in method_ids
            ]
            if any(capacity < 0 for capacity in remaining_capacities):
                raise ValueError(
                    "سجل المرتجعات السابقة يتجاوز قيمة إيصال الدفع الأصلي؛ "
                    "راجع حركات المرتجع قبل المتابعة."
                )

            refund_amounts = _allocate_proportionally(total, remaining_capacities)
            for method_id, refund_amount in zip(method_ids, refund_amounts):
                if refund_amount <= 0:
                    continue

                payment_number = _next_number(c, "PAYMENT")
                c.execute(
                    """
                    INSERT INTO payments
                        (number, direction, partner_id, method_id, shift_id,
                         amount, note, user_id)
                    VALUES (%s, 'OUT', NULL, %s, %s, %s, %s, %s)
                    """,
                    (
                        payment_number,
                        method_id,
                        shift_id,
                        refund_amount,
                        f"رد قيمة مرتجع {number}",
                        cashier_id,
                    ),
                )
                payment_id = int(c.lastrowid)
                c.execute(
                    """
                    INSERT INTO payment_allocations
                        (payment_id, document_type, document_id, amount)
                    VALUES (%s, 'SALE', %s, %s)
                    """,
                    (payment_id, return_id, refund_amount),
                )

                account_id = tender_by_method[method_id]["account_id"]
                lines.append({
                    "account_id": account_id,
                    "debit": 0,
                    "credit": refund_amount,
                    "partner_id": None,
                })
                _audit(c, cashier_id, "CREATE", "payments", payment_id, {
                    "number": payment_number,
                    "direction": "OUT",
                    "return_id": return_id,
                    "original_sale_id": original_sale_id,
                    "amount": refund_amount,
                    "method_id": method_id,
                })

        if cogs_reversal:
            inventory_account = _configured_account_id(c, "account.inventory")
            cogs_account = _configured_account_id(c, "account.cogs")
            lines.extend([
                {
                    "account_id": inventory_account,
                    "debit": cogs_reversal,
                    "credit": 0,
                    "partner_id": original[1],
                },
                {
                    "account_id": cogs_account,
                    "debit": 0,
                    "credit": cogs_reversal,
                    "partner_id": original[1],
                },
            ])

        _post_journal(
            c,
            f"مرتجع بيع {number}",
            "SALE_RETURN",
            return_id,
            cashier_id,
            lines,
        )
        _audit(c, cashier_id, "POST_RETURN", "sales", return_id, {
            "number": number,
            "original_sale_id": original_sale_id,
            "product_id": product_id,
            "quantity": str(qty),
            "base": base,
            "discount": discount,
            "tax": tax_amount,
            "total": total,
            "stock_restored": has_stock_movement,
            "cogs_reversal": cogs_reversal,
        })
        return return_id


# ---------------------------------------------------------------------------
# Excel sales register (called only after the sale transaction commits)
# ---------------------------------------------------------------------------
def _export_cashier_sale_to_excel_unlocked(sale_id: int, shift_id: int | None = None) -> str:
    """Create/update the daily Excel sales register without changing the ERP DB."""
    try:
        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise RuntimeError("تصدير Excel يحتاج تثبيت المكتبة: pip install openpyxl") from exc

    sale_id = _exact_int(sale_id, "معرف فاتورة البيع")
    sale = db.fetch_one(
        """SELECT id, number, sale_type, customer_id, warehouse_id, cashier_id,
                  shift_id, status, subtotal, tax_total, discount, total, note
           FROM sales WHERE id = %s""",
        (sale_id,),
    )
    if not sale:
        raise ValueError("لم يتم العثور على الفاتورة المطلوبة لتصديرها")
    if sale[7] != "POSTED" or sale[2] != "SALE":
        raise ValueError("تصدير Excel متاح لفواتير البيع المرحلة فقط")

    sale_shift_id = int(sale[6]) if sale[6] is not None else None
    if sale_shift_id is None:
        raise ValueError("لا توجد وردية مرتبطة بالفاتورة")
    if shift_id is not None and int(shift_id) != sale_shift_id:
        raise ValueError("رقم الوردية لا يطابق الوردية المسجلة على الفاتورة")

    folder = Path(get_cashier_session_folder(sale_shift_id, create=True))
    output_path = folder / "Sales_Register.xlsx"
    labels = db.fetch_one(
        """SELECT COALESCE(p.name, 'عميل نقدي'), COALESCE(p.phone, ''),
                  COALESCE(w.name, ''), COALESCE(u.username, '')
           FROM sales s
           LEFT JOIN partners p ON p.id = s.customer_id
           LEFT JOIN warehouses w ON w.id = s.warehouse_id
           LEFT JOIN users u ON u.id = s.cashier_id
           WHERE s.id = %s""",
        (sale_id,),
    )
    customer_name, customer_phone, warehouse_name, cashier_name = labels or ("عميل نقدي", "", "", "")
    shift_row = db.fetch_one(
        "SELECT opened_at FROM cash_shifts WHERE id = %s", (sale_shift_id,)
    )
    session_started = str(shift_row[0]) if shift_row and shift_row[0] else date.today().isoformat()

    items = db.fetch_all(
        """SELECT si.product_id, si.product_name, si.quantity, si.unit_price,
                  si.line_discount, si.tax_rate_bp, si.tax_amount, si.line_total,
                  COALESCE(p.sku, ''),
                  COALESCE((SELECT pb.barcode FROM product_barcodes pb
                            WHERE pb.product_id = si.product_id
                            ORDER BY pb.is_primary DESC, pb.id LIMIT 1), '')
           FROM sale_items si LEFT JOIN products p ON p.id = si.product_id
           WHERE si.sale_id = %s ORDER BY si.id""",
        (sale_id,),
    )
    payments = db.fetch_all(
        """SELECT py.number, pm.name, py.amount, a.amount, py.direction
           FROM payment_allocations a
           JOIN payments py ON py.id = a.payment_id
           JOIN payment_methods pm ON pm.id = py.method_id
           WHERE a.document_type = 'SALE' AND a.document_id = %s
           ORDER BY py.id""",
        (sale_id,),
    )

    # Fetch the currency precision once; pass it to minor_to_money so it does
    # not query the settings table for every value.
    decimals = get_currency_decimals()
    money_format = "#,##0" + ("." + ("0" * decimals) if decimals else "")

    def money(minor: Any) -> str:
        """Display string, e.g. 1050 -> '10.50'."""
        return minor_to_money(int(minor or 0), decimals)

    def major(minor: Any) -> float:
        """Numeric value for Excel cells so sums and number formats still work."""
        return float(money(minor))

    def qty_text(value: Any) -> str:
        return format(Decimal(str(value or 0)).normalize(), "f")

    def safe_text(value: Any) -> str:
        """Prevent user-controlled text from being evaluated as an Excel formula."""
        result = "" if value is None else str(value)
        if result.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + result
        return result

    item_lines: list[str] = []
    for item in items:
        pid, name, qty, unit_price, discount, _tax_bp, tax_amount, line_total, sku, barcode = item
        identifiers = [f"ID {pid}"]
        if sku:
            identifiers.append(f"SKU {safe_text(sku)}")
        if barcode:
            identifiers.append(f"باركود {safe_text(barcode)}")
        item_lines.append(
            f"{safe_text(name)} ({' | '.join(identifiers)}) — "
            f"الكمية: {qty_text(qty)}؛ سعر الوحدة: {money(unit_price)}؛ "
            f"الخصم: {money(discount)}؛ "
            f"الضريبة: {money(tax_amount)}؛ "
            f"إجمالي السطر: {money(line_total)}"
        )
    item_details = safe_text("\n".join(item_lines) if item_lines else "لا توجد تفاصيل أصناف")
    incoming_paid = sum(
        int(payment[3] or 0)
        for payment in payments
        if str(payment[4]).upper() == "IN"
    )
    payment_details = safe_text("\n".join(
        f"{safe_text(payment[0])} — {safe_text(payment[1])}: {money(payment[3])}"
        for payment in payments
    ) or "—")
    remaining = max(0, int(sale[11] or 0) - incoming_paid)

    headers = [
        "رقم العملية / الفاتورة (للمرتجع)", "تاريخ بدء الوردية", "رقم الوردية",
        "الكاشير", "العميل", "هاتف العميل", "المخزن", "تفاصيل الأصناف المباعة",
        "عدد بنود الأصناف", "الإجمالي قبل الضريبة", "الخصم", "الضريبة",
        "إجمالي الفاتورة", "المدفوع", "المتبقي", "الإيصالات وطرق الدفع", "ملاحظات",
    ]
    row_values = [
        safe_text(sale[1]), session_started, sale_shift_id, safe_text(cashier_name),
        safe_text(customer_name), safe_text(customer_phone), safe_text(warehouse_name),
        item_details, len(items), major(sale[8]), major(sale[10]), major(sale[9]),
        major(sale[11]), major(incoming_paid), major(remaining), payment_details,
        safe_text(sale[12] or "—"),
    ]

    wb = None
    if output_path.exists():
        try:
            wb = load_workbook(output_path)
        except Exception as exc:
            raise RuntimeError(
                "تعذر فتح سجل المبيعات الحالي. أغلق ملف Excel إن كان مفتوحًا ثم أعد المحاولة."
            ) from exc
    else:
        wb = Workbook()

    try:
        # Reuse a sheet whose register header is valid, even if an earlier
        # unrelated worksheet forced the register to be named "سجل المبيعات 2".
        ws = next(
            (
                wb[name]
                for name in wb.sheetnames
                if wb[name].max_row >= 3
                and wb[name].cell(row=3, column=1).value == headers[0]
            ),
            None,
        )
        if ws is None:
            default_sheet_is_empty = (
                len(wb.sheetnames) == 1
                and wb.active.max_row == 1
                and wb.active.cell(1, 1).value is None
            )
            if default_sheet_is_empty:
                ws = wb.active
                ws.title = "سجل المبيعات"
            else:
                base_name = "سجل المبيعات"
                sheet_name = base_name
                suffix = 2
                while sheet_name in wb.sheetnames:
                    sheet_name = f"{base_name} {suffix}"
                    suffix += 1
                ws = wb.create_sheet(sheet_name)

        ws.sheet_view.rightToLeft = True
        ws.freeze_panes = "A4"
        navy, pale, white, dark = "17365D", "F3F6FA", "FFFFFF", "263238"
        thin_gray = Side(style="thin", color="D7DEE8")
        border = Border(bottom=thin_gray)
        title_font = Font(name="Arial", size=16, bold=True, color=white)
        header_font = Font(name="Arial", size=10, bold=True, color=white)
        body_font = Font(name="Arial", size=10, color=dark)

        header_is_valid = ws.max_row >= 3 and ws.cell(row=3, column=1).value == headers[0]
        if not header_is_valid:
            ws.sheet_view.rightToLeft = True
            ws.freeze_panes = "A4"
            ws.merge_cells("A1:Q1")
            ws["A1"] = "سجل عمليات البيع — MyShop ERP"
            ws["A1"].fill = PatternFill("solid", fgColor=navy)
            ws["A1"].font = title_font
            ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
            ws.row_dimensions[1].height = 30
            ws.merge_cells("A2:Q2")
            ws["A2"] = (
                "لإرجاع منتج: انسخ رقم العملية من العمود الأول وأدخله في نافذة مرتجع بيع. "
                "يُسجل كل بيع في صف واحد وتظهر تفاصيل الأصناف داخل عمودها."
            )
            ws["A2"].font = Font(name="Arial", size=10, italic=True, color=dark)
            ws["A2"].alignment = Alignment(horizontal="right", vertical="center", wrap_text=True)
            ws.row_dimensions[2].height = 30
            for col_index, heading in enumerate(headers, start=1):
                cell = ws.cell(row=3, column=col_index, value=heading)
                cell.fill = PatternFill("solid", fgColor=navy)
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                cell.border = border
            ws.row_dimensions[3].height = 36

        target_row = None
        for row_index in range(4, ws.max_row + 1):
            if str(ws.cell(row=row_index, column=1).value or "") == str(sale[1]):
                target_row = row_index
                break
        if target_row is None:
            target_row = max(4, ws.max_row + 1)

        for col_index, value in enumerate(row_values, start=1):
            cell = ws.cell(row=target_row, column=col_index, value=value)
            cell.font = body_font
            cell.alignment = Alignment(
                horizontal="right" if col_index in (4, 5, 6, 8, 16, 17) else "center",
                vertical="top", wrap_text=True,
            )
            cell.border = border
            if target_row % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=pale)
            if col_index in (10, 11, 12, 13, 14, 15):
                cell.number_format = money_format

        wrapped_lines = max(1, len(item_lines), len(payment_details.splitlines()))
        ws.row_dimensions[target_row].height = min(180, max(34, wrapped_lines * 28))
        widths = [27, 22, 12, 18, 24, 17, 22, 68, 15, 19, 15, 15, 19, 17, 17, 38, 32]
        for col_index, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(col_index)].width = width
        ws.auto_filter.ref = f"A3:Q{max(3, ws.max_row)}"
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.sheet_properties.outlinePr.summaryBelow = True

        fd, temp_name = tempfile.mkstemp(
            prefix=".sales_register_", suffix=".xlsx", dir=str(folder)
        )
        os.close(fd)
        try:
            wb.save(temp_name)
            os.replace(temp_name, output_path)
        except PermissionError as exc:
            raise RuntimeError(
                "تعذر تحديث سجل المبيعات. أغلق Sales_Register.xlsx في Excel ثم أعد تصدير العملية."
            ) from exc
        finally:
            try:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            except OSError:
                pass
    finally:
        if wb is not None:
            wb.close()
    return str(output_path)

def export_cashier_sale_to_excel(
    sale_id: int,
    shift_id: int | None = None,
) -> str:
    """Serialize updates to the shift's shared Excel sales register."""
    sale_id = _exact_int(sale_id, "معرف فاتورة البيع")
    if sale_id <= 0:
        raise ValueError("معرف الفاتورة غير صحيح")

    row = db.fetch_one(
        "SELECT shift_id FROM sales WHERE id = %s",
        (sale_id,),
    )
    if not row or row[0] is None:
        raise ValueError("لم يتم العثور على الفاتورة أو لا توجد وردية مرتبطة بها")

    sale_shift_id = _exact_int(row[0], "معرف وردية الفاتورة")
    if shift_id is not None:
        requested_shift_id = _exact_int(shift_id, "معرف الوردية")
        if requested_shift_id != sale_shift_id:
            raise ValueError("رقم الوردية لا يطابق الوردية المسجلة على الفاتورة")

    folder = Path(get_cashier_session_folder(sale_shift_id, create=True))
    target = folder / "Sales_Register.xlsx"
    with _export_lock(target):
        return _export_cashier_sale_to_excel_unlocked(
            sale_id,
            shift_id=sale_shift_id,
        )


# ---------------------------------------------------------------------------
# Customer debt operations
# Debt = customer balance view + append-only manual debt adjustments.
# Every mutation is transactional and writes a journal entry plus audit event.
# ---------------------------------------------------------------------------
DEBT_JOURNAL_SOURCE = "DEBT_ADJUSTMENT"
NOT_CUSTOMER_MSG = (
    "هذا الشخص ليس عميلًا مسجلًا؛ لا يُسمح بالدين إلا للعملاء المسجلين، "
    "ويجب دفع ثمن المنتجات كاملًا."
)


def _require_debtor_customer(
    c,
    customer_id: int | None,
    lock: bool = False,
) -> str:
    if customer_id is None:
        raise ValueError(NOT_CUSTOMER_MSG)

    customer_id = _exact_int(customer_id, "معرف العميل")
    if customer_id <= 0:
        raise ValueError(NOT_CUSTOMER_MSG)

    sql = """
        SELECT name, is_customer, is_active
        FROM partners
        WHERE id = %s
    """
    if lock:
        sql += " FOR UPDATE"

    row = c.execute(sql, (customer_id,)).fetchone()
    if not row or not row[1]:
        raise ValueError(NOT_CUSTOMER_MSG)
    if not row[2]:
        raise ValueError("العميل غير نشط")
    return str(row[0])



def _customer_debt(c, customer_id: int) -> int:
    """Return the customer receivable balance plus manual debt adjustments."""
    customer_id = _exact_int(customer_id, "معرف العميل")
    row = c.execute(
        """
        SELECT COALESCE(balance, 0)
        FROM v_customer_balances
        WHERE partner_id = %s
        """,
        (customer_id,),
    ).fetchone()
    base = _exact_int(row[0] if row and row[0] is not None else 0, "رصيد العميل")

    adjustment_row = c.execute(
        """
        SELECT COALESCE(
            SUM(CASE kind WHEN 'ADD' THEN amount ELSE -amount END),
            0
        )
        FROM customer_debt_adjustments
        WHERE partner_id = %s
        """,
        (customer_id,),
    ).fetchone()
    adjustment = _exact_int(
        adjustment_row[0] if adjustment_row else 0,
        "تسويات دين العميل",
    )
    return base + adjustment



def _first_configured_account(c, *keys: str) -> int:
    for key in keys:
        code = _setting(c, key)
        if code in (None, ""):
            continue
        row = c.execute(
            """
            SELECT id
            FROM accounts
            WHERE code = %s AND is_active = 1
            LIMIT 1
            FOR SHARE
            """,
            (str(code),),
        ).fetchone()
        if row:
            return _exact_int(row[0], "معرف حساب التسوية")

    raise ValueError(
        "إعداد حساب تسوية الديون غير موجود: " + " / ".join(keys)
    )



def _clean_reason(reason: str | None) -> str:
    text = str(reason or "").strip()
    if not text:
        raise ValueError("اكتب سببًا لتعديل الدين (يظهر في سجل المدير)")
    return text



def _positive_minor(value: Any, message: str) -> int:
    try:
        amount = _exact_int(value, "المبلغ")
    except ValueError:
        raise ValueError(message) from None
    if amount <= 0:
        raise ValueError(message)
    return amount



def _apply_debt_adjustment(
    c,
    customer_id: int,
    customer_name: str,
    kind: str,
    amount: int,
    reason: str,
    user_id: int | None,
    shift_id: int | None,
    audit_action: str,
    debt_before: int,
) -> dict[str, Any]:
    if kind not in {"ADD", "REMOVE"}:
        raise ValueError("نوع تسوية الدين غير صالح")

    customer_id = _exact_int(customer_id, "معرف العميل")
    amount = _positive_minor(amount, "مبلغ التسوية يجب أن يكون أكبر من صفر")
    debt_before = _exact_int(debt_before, "الدين قبل التسوية")
    if debt_before < 0 and kind == "REMOVE":
        raise ValueError("لا يمكن حذف مبلغ من رصيد دائن للعميل")
    if kind == "REMOVE" and amount > debt_before:
        raise ValueError("المبلغ المراد حذفه أكبر من الدين الحالي")

    number = _next_number(c, "DEBT_ADJ")
    c.execute(
        """
        INSERT INTO customer_debt_adjustments
            (number, partner_id, kind, amount, reason, user_id, shift_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (number, customer_id, kind, amount, reason, user_id, shift_id),
    )
    adjustment_id = int(c.lastrowid)
    receivable_id = _configured_account_id(c, "account.receivable")

    if kind == "ADD":
        offset_id = _first_configured_account(
            c, "account.debt_adjustment", "account.sales"
        )
        lines = [
            {
                "account_id": receivable_id,
                "debit": amount,
                "credit": 0,
                "partner_id": customer_id,
            },
            {
                "account_id": offset_id,
                "debit": 0,
                "credit": amount,
                "partner_id": customer_id,
            },
        ]
        debt_after = debt_before + amount
    else:
        offset_id = _first_configured_account(
            c,
            "account.bad_debt",
            "account.debt_adjustment",
            "account.sales_returns",
        )
        lines = [
            {
                "account_id": offset_id,
                "debit": amount,
                "credit": 0,
                "partner_id": customer_id,
            },
            {
                "account_id": receivable_id,
                "debit": 0,
                "credit": amount,
                "partner_id": customer_id,
            },
        ]
        debt_after = debt_before - amount

    _post_journal(
        c,
        f"تسوية دين العميل {customer_name} ({number})",
        DEBT_JOURNAL_SOURCE,
        adjustment_id,
        user_id,
        lines,
    )
    _audit(
        c,
        user_id,
        audit_action,
        "customer_debt_adjustments",
        adjustment_id,
        {
            "number": number,
            "customer_id": customer_id,
            "customer": customer_name,
            "kind": kind,
            "amount": amount,
            "debt_before": debt_before,
            "debt_after": debt_after,
        },
        reason,
    )
    return {
        "adjustment_id": adjustment_id,
        "number": number,
        "kind": kind,
        "amount": amount,
        "debt_before": debt_before,
        "debt_after": debt_after,
    }



def get_debt_customers() -> list[tuple[int, str, str, int]]:
    """Return active registered customers with a positive receivable balance."""
    rows = db.fetch_all(
        """
        SELECT id, name, phone, debt
        FROM (
            SELECT
                p.id AS id,
                p.name AS name,
                COALESCE(p.phone, '') AS phone,
                COALESCE(b.balance, 0) + COALESCE(adj.net, 0) AS debt
            FROM partners p
            LEFT JOIN v_customer_balances b ON b.partner_id = p.id
            LEFT JOIN (
                SELECT
                    partner_id,
                    SUM(CASE kind WHEN 'ADD' THEN amount ELSE -amount END) AS net
                FROM customer_debt_adjustments
                GROUP BY partner_id
            ) adj ON adj.partner_id = p.id
            WHERE p.is_customer = 1 AND p.is_active = 1
        ) AS debt_rows
        WHERE debt > 0
        ORDER BY debt DESC, name
        """
    ) or []
    return [
        (
            _exact_int(row[0], "معرف العميل"),
            str(row[1]),
            str(row[2] or ""),
            _exact_int(row[3], "رصيد العميل"),
        )
        for row in rows
    ]



def get_customer_debt(customer_id: int) -> int:
    customer_id = _exact_int(customer_id, "معرف العميل")
    with db.transaction() as c:
        _require_debtor_customer(c, customer_id)
        return _customer_debt(c, customer_id)



def pay_customer_debt(
    customer_id: int,
    payment_method_id: int,
    user_id: int,
    shift_id: int | None,
    amount_minor: int | None = None,
) -> dict[str, Any]:
    """Collect customer debt, allocating receipt value to the oldest open sales."""
    if shift_id is None:
        raise ValueError("ابدأ وردية الكاشير قبل تسديد الدين")

    customer_id = _exact_int(customer_id, "معرف العميل")
    payment_method_id = _exact_int(payment_method_id, "طريقة الدفع")
    user_id = _exact_int(user_id, "معرف المستخدم")
    shift_id = _exact_int(shift_id, "معرف الوردية")
    if min(customer_id, payment_method_id, user_id, shift_id) <= 0:
        raise ValueError("بيانات تسديد الدين غير صحيحة")

    with db.transaction() as c:
        # The customer lock serializes debt payments and manual adjustments for
        # the same account, preventing two windows from collecting the same debt.
        name = _require_debtor_customer(c, customer_id, lock=True)
        _require_active_user(c, user_id, "حساب المستخدم غير موجود أو غير نشط")
        _require_open_shift(c, shift_id, user_id)

        method = c.execute(
            """
            SELECT pm.account_id, pm.is_active
            FROM payment_methods pm
            JOIN accounts a
              ON a.id = pm.account_id
             AND a.is_active = 1
            WHERE pm.id = %s
            FOR SHARE
            """,
            (payment_method_id,),
        ).fetchone()
        if not method or not method[1] or not method[0]:
            raise ValueError("طريقة الدفع غير نشطة أو غير مرتبطة بحساب أستاذ نشط")

        debt = _customer_debt(c, customer_id)
        if debt <= 0:
            raise ValueError("لا يوجد دين على هذا العميل")

        amount = (
            debt
            if amount_minor is None
            else _positive_minor(
                amount_minor,
                "مبلغ التسديد يجب أن يكون أكبر من صفر",
            )
        )
        if amount > debt:
            raise ValueError("مبلغ التسديد أكبر من الدين المستحق")

        number = _next_number(c, "PAYMENT")
        c.execute(
            """
            INSERT INTO payments
                (number, direction, partner_id, method_id, shift_id,
                 amount, note, user_id)
            VALUES (%s, 'IN', %s, %s, %s, %s, %s, %s)
            """,
            (
                number,
                customer_id,
                payment_method_id,
                shift_id,
                amount,
                f"تسديد دين العميل {name}",
                user_id,
            ),
        )
        payment_id = int(c.lastrowid)

        # Use original sales as the locking rows. Returns reduce the amount
        # allocatable to an invoice; manual adjustments remain on-account.
        unpaid_sales = c.execute(
            """
            SELECT
                s.id,
                GREATEST(
                    s.total
                    - COALESCE((
                        SELECT SUM(a.amount)
                        FROM payment_allocations a
                        WHERE a.document_type = 'SALE'
                          AND a.document_id = s.id
                    ), 0)
                    - COALESCE((
                        SELECT SUM(r.total)
                        FROM sales r
                        WHERE r.original_sale_id = s.id
                          AND r.sale_type = 'RETURN'
                          AND r.status = 'POSTED'
                    ), 0),
                    0
                ) AS outstanding
            FROM sales s
            WHERE s.customer_id = %s
              AND s.sale_type = 'SALE'
              AND s.status = 'POSTED'
            ORDER BY s.id
            FOR UPDATE
            """,
            (customer_id,),
        ).fetchall()

        remaining = amount
        allocated_sales: list[int] = []
        for sale_id_raw, outstanding_raw in unpaid_sales:
            if remaining <= 0:
                break
            sale_id = _exact_int(sale_id_raw, "معرف فاتورة البيع")
            outstanding = max(
                0,
                _exact_int(outstanding_raw or 0, "الرصيد المستحق للفاتورة"),
            )
            part = min(remaining, outstanding)
            if part <= 0:
                continue

            c.execute(
                """
                INSERT INTO payment_allocations
                    (payment_id, document_type, document_id, amount)
                VALUES (%s, 'SALE', %s, %s)
                """,
                (payment_id, sale_id, part),
            )
            allocated_sales.append(sale_id)
            remaining -= part

        receivable_id = _configured_account_id(c, "account.receivable")
        _post_journal(
            c,
            f"تسديد دين العميل {name} ({number})",
            "PAYMENT",
            payment_id,
            user_id,
            [
                {
                    "account_id": _exact_int(method[0], "حساب طريقة الدفع"),
                    "debit": amount,
                    "credit": 0,
                    "partner_id": customer_id,
                },
                {
                    "account_id": receivable_id,
                    "debit": 0,
                    "credit": amount,
                    "partner_id": customer_id,
                },
            ],
        )
        _audit(
            c,
            user_id,
            "DEBT_PAY",
            "payments",
            payment_id,
            {
                "number": number,
                "customer_id": customer_id,
                "customer": name,
                "amount": amount,
                "method_id": payment_method_id,
                "shift_id": shift_id,
                "debt_before": debt,
                "debt_after": debt - amount,
                "allocated_sales": allocated_sales,
                "on_account": remaining,
            },
            "تسديد دين عميل",
        )
        return {
            "payment_id": payment_id,
            "number": number,
            "amount": amount,
            "debt_before": debt,
            "remaining_debt": debt - amount,
        }



def update_customer_debt(
    customer_id: int,
    new_debt_minor: int,
    user_id: int,
    reason: str,
    shift_id: int | None = None,
) -> dict[str, Any]:
    """Set current debt via an auditable ADD or REMOVE adjustment."""
    customer_id = _exact_int(customer_id, "معرف العميل")
    user_id = _exact_int(user_id, "معرف المستخدم")
    target = _exact_int(new_debt_minor, "قيمة الدين الجديدة")
    if min(customer_id, user_id) <= 0:
        raise ValueError("بيانات تسوية الدين غير صحيحة")
    if target < 0:
        raise ValueError("قيمة الدين الجديدة لا يمكن أن تكون سالبة")
    reason = _clean_reason(reason)

    if shift_id is not None:
        shift_id = _exact_int(shift_id, "معرف الوردية")
        if shift_id <= 0:
            raise ValueError("معرف الوردية غير صحيح")

    with db.transaction() as c:
        _require_active_user(c, user_id, "حساب المستخدم غير موجود أو غير نشط")
        name = _require_debtor_customer(c, customer_id, lock=True)
        if shift_id is not None:
            _require_open_shift(c, shift_id, user_id)

        current = _customer_debt(c, customer_id)
        delta = target - current
        if delta == 0:
            raise ValueError("قيمة الدين الجديدة مطابقة للدين الحالي")

        return _apply_debt_adjustment(
            c,
            customer_id,
            name,
            "ADD" if delta > 0 else "REMOVE",
            abs(delta),
            reason,
            user_id,
            shift_id,
            "DEBT_UPDATE",
            current,
        )



def remove_customer_debt(
    customer_id: int,
    user_id: int,
    reason: str,
    amount_minor: int | None = None,
    shift_id: int | None = None,
) -> dict[str, Any]:
    """Write off part or all of an existing customer's outstanding debt."""
    customer_id = _exact_int(customer_id, "معرف العميل")
    user_id = _exact_int(user_id, "معرف المستخدم")
    if min(customer_id, user_id) <= 0:
        raise ValueError("بيانات تسوية الدين غير صحيحة")
    reason = _clean_reason(reason)

    if shift_id is not None:
        shift_id = _exact_int(shift_id, "معرف الوردية")
        if shift_id <= 0:
            raise ValueError("معرف الوردية غير صحيح")

    with db.transaction() as c:
        _require_active_user(c, user_id, "حساب المستخدم غير موجود أو غير نشط")
        name = _require_debtor_customer(c, customer_id, lock=True)
        if shift_id is not None:
            _require_open_shift(c, shift_id, user_id)

        current = _customer_debt(c, customer_id)
        if current <= 0:
            raise ValueError("لا يوجد دين على هذا العميل")
        amount = (
            current
            if amount_minor is None
            else _positive_minor(
                amount_minor,
                "المبلغ المراد حذفه يجب أن يكون أكبر من صفر",
            )
        )
        if amount > current:
            raise ValueError("المبلغ أكبر من الدين الحالي")

        return _apply_debt_adjustment(
            c,
            customer_id,
            name,
            "REMOVE",
            amount,
            reason,
            user_id,
            shift_id,
            "DEBT_REMOVE",
            current,
        )



def add_customer_debt(
    customer_id: int,
    amount_minor: int,
    user_id: int,
    reason: str,
    shift_id: int | None = None,
) -> dict[str, Any]:
    """Add an auditable debit adjustment to an active registered customer."""
    customer_id = _exact_int(customer_id, "معرف العميل")
    user_id = _exact_int(user_id, "معرف المستخدم")
    if min(customer_id, user_id) <= 0:
        raise ValueError("بيانات تسوية الدين غير صحيحة")

    reason = _clean_reason(reason)
    amount = _positive_minor(
        amount_minor,
        "مبلغ الدين يجب أن يكون أكبر من صفر",
    )
    if shift_id is not None:
        shift_id = _exact_int(shift_id, "معرف الوردية")
        if shift_id <= 0:
            raise ValueError("معرف الوردية غير صحيح")

    with db.transaction() as c:
        _require_active_user(c, user_id, "حساب المستخدم غير موجود أو غير نشط")
        name = _require_debtor_customer(c, customer_id, lock=True)
        if shift_id is not None:
            _require_open_shift(c, shift_id, user_id)

        current = _customer_debt(c, customer_id)
        return _apply_debt_adjustment(
            c,
            customer_id,
            name,
            "ADD",
            amount,
            reason,
            user_id,
            shift_id,
            "DEBT_ADD",
            current,
        )



def get_debt_log(limit: int = 200) -> list[tuple]:
    """Return latest debt audit events for the admin page."""
    try:
        bounded_limit = _exact_int(limit, "الحد الأقصى")
    except ValueError:
        bounded_limit = 200
    bounded_limit = max(1, min(2000, bounded_limit))
    return db.fetch_all(
        """
        SELECT
            a.id,
            COALESCE(u.username, ''),
            a.action,
            a.entity,
            a.entity_id,
            a.new_values,
            COALESCE(a.note, '')
        FROM audit_log a
        LEFT JOIN users u ON u.id = a.user_id
        WHERE a.action LIKE 'DEBT%'
        ORDER BY a.id DESC
        LIMIT %s
        """,
        (bounded_limit,),
    ) or []

