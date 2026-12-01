"""Native PySide6 administration screens for raw materials and product BOMs.

These screens call RawMaterialService and ProductBOMService directly. They do
not add either table to admin_service's generic resource browser.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from UI.common import is_dark
from Services.admin_service import (
    get_field_choices,
    get_currency_decimals,
    money_to_minor,
    minor_to_money,
    RawMaterialService,
    ProductBOMService,
)


raw_material_service = RawMaterialService()
product_bom_service = ProductBOMService()


def _colors() -> dict[str, str]:
    dark = is_dark()
    return {
        "bg": "#121212" if dark else "#f4f6f8",
        "card": "#1e1e1e" if dark else "#ffffff",
        "text": "#ffffff" if dark else "#18212b",
        "subtext": "#b8c0cc" if dark else "#5b6572",
        "accent": "#1f6aa5",
        "accent_hover": "#185785",
        "success": "#218c62",
        "danger": "#c0392b",
        "border": "#333943" if dark else "#dce2e8",
        "input": "#171d26" if dark else "#fbfcfd",
    }


def _label(text: str, parent: QWidget, *, bold: bool = False, color: str | None = None) -> QLabel:
    palette = _colors()
    label = QLabel(text, parent)
    label.setFont(QFont("Segoe UI", 10, QFont.Bold if bold else QFont.Normal))
    label.setStyleSheet(f"color: {color or palette['text']}; background: transparent;")
    return label


def _button(parent: QWidget, text: str, callback: Callable | None = None, *,
            kind: str = "primary", width: int | None = None) -> QPushButton:
    palette = _colors()
    bg = palette["success"] if kind == "success" else palette["danger"] if kind == "danger" else "#6b7280" if kind == "muted" else palette["accent"]
    hover = "#176c4b" if kind == "success" else "#a93226" if kind == "danger" else "#555e6b" if kind == "muted" else palette["accent_hover"]
    button = QPushButton(text, parent)
    button.setCursor(Qt.PointingHandCursor)
    button.setMinimumHeight(35)
    if width:
        button.setFixedWidth(width)
    button.setStyleSheet(
        "QPushButton {"
        f"background: {bg}; color: white; border: 0; border-radius: 7px; padding: 6px 12px; font-weight: 600;"
        "}"
        f"QPushButton:hover {{ background: {hover}; }}"
        "QPushButton:disabled { background: #858b94; color: #e5e7eb; }"
    )
    if callback is not None:
        button.clicked.connect(callback)
    return button


def _line_edit(parent: QWidget, value: str = "", placeholder: str = "") -> QLineEdit:
    palette = _colors()
    edit = QLineEdit(parent)
    edit.setText(value)
    edit.setPlaceholderText(placeholder)
    edit.setAlignment(Qt.AlignRight)
    edit.setMinimumHeight(34)
    edit.setStyleSheet(
        f"QLineEdit {{ background: {palette['input']}; color: {palette['text']}; "
        f"border: 1px solid {palette['border']}; border-radius: 6px; padding: 5px 8px; }}"
        f"QLineEdit:focus {{ border: 1px solid {palette['accent']}; }}"
    )
    return edit


def _combo(parent: QWidget, choices: list[tuple[Any, str]], current: Any = None,
           placeholder: str = "اختر...") -> QComboBox:
    palette = _colors()
    combo = QComboBox(parent)
    combo.setMinimumHeight(34)
    combo.setStyleSheet(
        f"QComboBox {{ background: {palette['accent']}; color: white; border: 0; "
        "border-radius: 7px; padding: 5px 9px; }"
        f"QComboBox:hover {{ background: {palette['accent_hover']}; }}"
        f"QComboBox QAbstractItemView {{ background: {palette['card']}; color: {palette['text']}; "
        f"selection-background-color: {palette['accent']}; }}"
    )
    combo.addItem(placeholder, None)
    for value, label in choices:
        combo.addItem(str(label), value)
    if current is not None:
        index = combo.findData(current)
        if index < 0:
            index = combo.findData(str(current))
        if index >= 0:
            combo.setCurrentIndex(index)
    return combo


def _style_table(table: QTableWidget) -> None:
    palette = _colors()
    table.setLayoutDirection(Qt.RightToLeft)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setAlternatingRowColors(True)
    table.setWordWrap(False)
    table.setShowGrid(True)
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(32)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.setStyleSheet(
        f"QTableWidget {{ background: {palette['card']}; color: {palette['text']}; "
        f"alternate-background-color: {palette['bg']}; gridline-color: {palette['border']}; border: 0; "
        f"selection-background-color: {palette['accent']}; selection-color: white; }}"
        f"QHeaderView::section {{ background: {palette['bg']}; color: {palette['text']}; "
        "padding: 7px; border: 0; font-weight: 600; }}"
    )


def _message(kind: str, title: str, message: str, parent: QWidget) -> None:
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(str(message))
    box.setIcon({
        "info": QMessageBox.Information,
        "warning": QMessageBox.Warning,
        "error": QMessageBox.Critical,
    }.get(kind, QMessageBox.Information))
    box.setLayoutDirection(Qt.RightToLeft)
    box.exec()


def _confirm(title: str, message: str, parent: QWidget) -> bool:
    answer = QMessageBox.question(
        parent, title, message,
        QMessageBox.Yes | QMessageBox.No,
        QMessageBox.No,
    )
    return answer == QMessageBox.Yes


def _unit_choices() -> list[tuple[Any, str]]:
    """Use the existing admin-service choice provider for catalog units."""
    result = []
    for item in get_field_choices("unit_id") or []:
        if len(item) >= 2:
            result.append((item[0], str(item[1])))
    return result


def _product_choices() -> list[tuple[Any, str]]:
    result = []
    for item in get_field_choices("product_id") or []:
        if len(item) >= 2:
            result.append((item[0], str(item[1])))
    return result


def _material_choices() -> list[tuple[Any, str]]:
    return [
        (row["id"], f"{row['name']} — {row.get('unit_symbol') or row.get('unit_name') or ''}")
        for row in raw_material_service.get_all(active_only=True)
    ]

def _money_placeholder() -> str:
    """Return a zero amount in the configured major-unit currency format."""
    decimals = get_currency_decimals()
    return f"0.{'0' * decimals}" if decimals else "0"


def _normalize_money_input(value: str, field_name: str) -> str:
    """
    Validate a major-unit amount and normalize it to the configured
    currency precision.

    The returned value is still in major units because RawMaterialService
    performs the actual major-to-minor conversion before database storage.
    """
    try:
        decimals = get_currency_decimals()
        amount_minor = money_to_minor(value, decimals)

        if amount_minor < 0:
            raise ValueError("المبلغ لا يمكن أن يكون سالبًا.")

        return minor_to_money(amount_minor, decimals)

    except ValueError as exc:
        raise ValueError(
            f"قيمة غير صحيحة في {field_name}: {exc}"
        ) from exc

def _raw_material_form(
    parent: QWidget,
    record: dict[str, Any] | None = None,
) -> dict[str, Any] | None:

    editing = record is not None
    palette = _colors()

    win = QDialog(parent)
    win.setWindowTitle(
        "تعديل مادة خام" if editing else "إضافة مادة خام"
    )
    win.resize(580, 560)
    win.setMinimumSize(480, 460)
    win.setLayoutDirection(Qt.RightToLeft)
    win.setModal(True)
    win.setStyleSheet(
        f"QDialog {{ background: {palette['bg']}; color: {palette['text']}; }}"
    )

    layout = QVBoxLayout(win)
    layout.addWidget(_label(win.windowTitle(), win, bold=True))

    form_body = QWidget(win)
    form_body.setStyleSheet(
        f"background: {palette['card']}; border-radius: 9px;"
    )

    form = QFormLayout(form_body)
    form.setContentsMargins(14, 14, 14, 14)
    form.setVerticalSpacing(12)

    record = record or {}

    sku = _line_edit(
        form_body,
        str(record.get("sku") or ""),
        "اختياري",
    )

    name = _line_edit(
        form_body,
        str(record.get("name") or ""),
    )

    description = QPlainTextEdit(form_body)
    description.setPlainText(
        str(record.get("description") or "")
    )
    description.setFixedHeight(82)
    description.setStyleSheet(
        f"QPlainTextEdit {{ background: {palette['input']}; "
        f"color: {palette['text']}; border: 1px solid {palette['border']}; "
        "border-radius: 6px; padding: 5px; }"
    )

    units = _unit_choices()

    if not units:
        _message(
            "error",
            "لا توجد وحدات قياس",
            "أضف وحدة قياس أولًا من شاشة وحدات القياس.",
            parent,
        )
        win.deleteLater()
        return None

    unit = _combo(
        form_body,
        units,
        record.get("unit_id"),
    )

    placeholder = _money_placeholder()

    # Values returned by RawMaterialService are already major-unit strings.
    unit_cost = _line_edit(
        form_body,
        str(record.get("unit_cost", placeholder)),
        placeholder,
    )

    unit_profit = _line_edit(
        form_body,
        str(record.get("unit_profit", placeholder)),
        placeholder,
    )

    active = QCheckBox("مادة خام نشطة", form_body)
    active.setChecked(bool(record.get("is_active", 1)))
    active.setLayoutDirection(Qt.RightToLeft)
    active.setStyleSheet(
        f"color: {palette['text']};"
    )

    form.addRow(
        _label("كود المادة (SKU)", form_body),
        sku,
    )

    form.addRow(
        _label("اسم المادة الخام *", form_body),
        name,
    )

    form.addRow(
        _label("الوصف", form_body),
        description,
    )

    form.addRow(
        _label("وحدة القياس *", form_body),
        unit,
    )

    form.addRow(
        _label("تكلفة الوحدة بالعملة", form_body),
        unit_cost,
    )

    form.addRow(
        _label("ربح الوحدة بالعملة", form_body),
        unit_profit,
    )

    form.addRow("", active)

    layout.addWidget(form_body, 1)

    note = _label(
        "أدخل التكلفة والربح بالوحدة الرئيسية للعملة، "
        "مثل 125.50. الربح يمثل مبلغًا ثابتًا لكل وحدة من المادة الخام.",
        win,
        color=palette["subtext"],
    )
    note.setWordWrap(True)
    layout.addWidget(note)

    footer = QHBoxLayout()
    footer.addStretch(1)

    result: dict[str, Any] = {}

    def save() -> None:
        material_name = name.text().strip()

        if not material_name:
            _message(
                "warning",
                "بيانات مطلوبة",
                "أدخل اسم المادة الخام.",
                win,
            )
            return

        if unit.currentData() is None:
            _message(
                "warning",
                "بيانات مطلوبة",
                "اختر وحدة القياس.",
                win,
            )
            return

        try:
            cost_major = _normalize_money_input(
                unit_cost.text().strip(),
                "تكلفة الوحدة",
            )

            profit_major = _normalize_money_input(
                unit_profit.text().strip(),
                "ربح الوحدة",
            )

        except ValueError as exc:
            _message(
                "warning",
                "قيمة نقدية غير صحيحة",
                str(exc),
                win,
            )
            return

        result.update({
            "sku": sku.text().strip() or None,
            "name": material_name,
            "description": description.toPlainText().strip() or None,
            "unit_id": int(unit.currentData()),

            # These are major-unit strings.
            # RawMaterialService converts them to minor units.
            "unit_cost": cost_major,
            "unit_profit": profit_major,

            "is_active": active.isChecked(),
        })

        win.accept()

    footer.addWidget(
        _button(win, "حفظ", save, kind="success", width=100)
    )

    footer.addWidget(
        _button(win, "إلغاء", win.reject, kind="muted", width=100)
    )

    layout.addLayout(footer)

    return result if win.exec() == QDialog.Accepted else None


def open_raw_materials_window(parent: QWidget | None = None, on_change: Callable | None = None):
    """Open raw-material CRUD screen using RawMaterialService directly."""
    palette = _colors()
    win = QDialog(parent)
    win.setWindowTitle("إدارة المواد الخام")
    win.resize(1180, 680)
    win.setMinimumSize(820, 500)
    win.setLayoutDirection(Qt.RightToLeft)
    win.setAttribute(Qt.WA_DeleteOnClose, True)
    win.setStyleSheet(f"QDialog {{ background: {palette['bg']}; color: {palette['text']}; }}")

    layout = QVBoxLayout(win)
    layout.addWidget(_label("المواد الخام", win, bold=True))

    toolbar_widget = QWidget(win)
    toolbar = QHBoxLayout(toolbar_widget)
    toolbar.setContentsMargins(0, 4, 0, 4)
    search = _line_edit(toolbar_widget, placeholder="بحث بالاسم أو الكود أو الوصف...")
    toolbar.addWidget(search, 1)
    count = _label("", toolbar_widget, color=palette["subtext"])
    toolbar.addWidget(count)
    layout.addWidget(toolbar_widget)

    table = QTableWidget(0, 8, win)

    table.setHorizontalHeaderLabels([
        "ID",
        "الكود",
        "اسم المادة الخام",
        "الوحدة",
        "تكلفة الوحدة",
        "ربح الوحدة",
        "الحالة",
        "آخر تحديث",
    ])
    _style_table(table)
    layout.addWidget(table, 1)

    footer = QHBoxLayout()
    add_btn = _button(win, "إضافة مادة", kind="success")
    edit_btn = _button(win, "تعديل المحدد")
    deactivate_btn = _button(win, "تعطيل المحدد", kind="danger")
    refresh_btn = _button(win, "تحديث", kind="muted")
    close_btn = _button(win, "إغلاق", kind="muted")
    footer.addWidget(add_btn)
    footer.addWidget(edit_btn)
    footer.addWidget(deactivate_btn)
    footer.addWidget(refresh_btn)
    footer.addStretch(1)
    footer.addWidget(close_btn)
    layout.addLayout(footer)

    def selected_id() -> int | None:
        row = table.currentRow()
        if row < 0:
            return None
        item = table.item(row, 0)
        try:
            return int(item.text()) if item else None
        except ValueError:
            return None

    def refresh() -> None:
        try:
            rows = raw_material_service.get_all(active_only=None, search=search.text().strip() or None)
        except Exception as exc:
            _message("error", "تعذر تحميل المواد الخام", str(exc), win)
            return
        table.setRowCount(0)
        for record in rows:
            row_index = table.rowCount()
            table.insertRow(row_index)
            values = [
                record.get("id"),
                record.get("sku") or "",
                record.get("name") or "",
                record.get("unit_symbol") or record.get("unit_name") or "",

                # Already converted to major-unit display strings by RawMaterialService.
                record.get("unit_cost", "0"),
                record.get("unit_profit", "0"),

                "نشطة" if record.get("is_active") else "معطلة",
                record.get("updated_at") or "",
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem("" if value is None else str(value))
                item.setTextAlignment(Qt.AlignCenter)
                table.setItem(row_index, column, item)
        count.setText(f"عدد السجلات: {len(rows)}")

    def add_material() -> None:
        values = _raw_material_form(win)
        if values is None:
            return
        try:
            raw_material_service.create(values)
        except Exception as exc:
            _message("error", "تعذر إضافة المادة", str(exc), win)
            return
        refresh()
        if on_change:
            on_change()
        _message("info", "تم", "تمت إضافة المادة الخام بنجاح.", win)

    def edit_material() -> None:
        material_id = selected_id()
        if material_id is None:
            _message("warning", "تنبيه", "اختر مادة خام أولًا.", win)
            return
        try:
            record = raw_material_service.get_by_id(material_id)
            if not record:
                _message("error", "غير موجود", "لم يتم العثور على المادة الخام.", win)
                refresh()
                return
            values = _raw_material_form(win, record)
            if values is None:
                return
            if not raw_material_service.update(material_id, values):
                raise ValueError("لم يتم العثور على المادة الخام المطلوب تعديلها.")
        except Exception as exc:
            _message("error", "تعذر تعديل المادة", str(exc), win)
            return
        refresh()
        if on_change:
            on_change()
        _message("info", "تم", "تم تحديث المادة الخام بنجاح.", win)

    def deactivate_material() -> None:
        material_id = selected_id()
        if material_id is None:
            _message("warning", "تنبيه", "اختر مادة خام أولًا.", win)
            return
        if not _confirm("تأكيد التعطيل", "سيتم تعطيل المادة الخام مع الاحتفاظ بها في تركيبات المنتجات السابقة. هل تريد المتابعة؟", win):
            return
        try:
            if not raw_material_service.delete(material_id):
                raise ValueError("لم يتم العثور على المادة الخام.")
        except Exception as exc:
            _message("error", "تعذر تعطيل المادة", str(exc), win)
            return
        refresh()
        if on_change:
            on_change()
        _message("info", "تم", "تم تعطيل المادة الخام. لم تُحذف تركيبات المنتجات المرتبطة بها.", win)

    add_btn.clicked.connect(add_material)
    edit_btn.clicked.connect(edit_material)
    deactivate_btn.clicked.connect(deactivate_material)
    refresh_btn.clicked.connect(refresh)
    close_btn.clicked.connect(win.accept)
    search.returnPressed.connect(refresh)
    table.doubleClicked.connect(lambda _index: edit_material())
    refresh()
    win.show()
    return win


def _bom_line_form(
    parent: QWidget,
    record: dict[str, Any] | None = None,
) -> dict[str, Any] | None:

    editing = record is not None
    palette = _colors()
    record = record or {}

    win = QDialog(parent)

    win.setWindowTitle(
        "تعديل مكون في التركيبة" if editing
        else "إضافة مكون للتركيبة"
    )

    win.resize(590, 440)
    win.setMinimumSize(490, 390)
    win.setLayoutDirection(Qt.RightToLeft)
    win.setModal(True)
    win.setStyleSheet(
        f"QDialog {{ background: {palette['bg']}; color: {palette['text']}; }}"
    )

    products = _product_choices()
    materials = _material_choices()

    if not products:
        _message(
            "error",
            "لا توجد منتجات نهائية",
            "أضف منتجًا نهائيًا أولًا من شاشة المنتجات.",
            parent,
        )
        win.deleteLater()
        return None

    if not materials:
        _message(
            "error",
            "لا توجد مواد خام نشطة",
            "أضف مادة خام نشطة أولًا من شاشة المواد الخام.",
            parent,
        )
        win.deleteLater()
        return None

    layout = QVBoxLayout(win)

    layout.addWidget(
        _label(win.windowTitle(), win, bold=True)
    )

    body = QWidget(win)
    body.setStyleSheet(
        f"background: {palette['card']}; border-radius: 9px;"
    )

    form = QFormLayout(body)
    form.setContentsMargins(14, 14, 14, 14)
    form.setVerticalSpacing(14)

    product = _combo(
        body,
        products,
        record.get("product_id"),
        "اختر المنتج النهائي...",
    )

    material = _combo(
        body,
        materials,
        record.get("raw_material_id"),
        "اختر المادة الخام...",
    )

    quantity = _line_edit(
        body,
        str(record.get("quantity", "1")),
        "مثال: 50 أو 0.25",
    )

    dynamic_entry = QCheckBox(
        "طلب إدخال الكمية عند البيع",
        body,
    )

    dynamic_entry.setChecked(
        bool(record.get("dynamic_entry", False))
    )

    dynamic_entry.setLayoutDirection(Qt.RightToLeft)
    dynamic_entry.setStyleSheet(
        f"color: {palette['text']};"
    )

    dynamic_entry.setToolTip(
        "عند تفعيل هذا الخيار، سيطلب نظام البيع من الكاشير "
        "إدخال الكمية الفعلية لهذه المادة عند بيع المنتج."
    )

    form.addRow(
        _label("المنتج النهائي *", body),
        product,
    )

    form.addRow(
        _label("المادة الخام *", body),
        material,
    )

    form.addRow(
        _label("الكمية القياسية لكل وحدة منتج *", body),
        quantity,
    )

    form.addRow(
        "",
        dynamic_entry,
    )

    layout.addWidget(body, 1)

    layout.addWidget(
        _label(
            "التكلفة والربح المعروضان للمكون محسوبان على أساس الكمية القياسية. "
            "عند تفعيل الإدخال الديناميكي، يعاد حسابهما باستخدام الكمية "
            "التي يدخلها الكاشير أثناء البيع.",
            win,
            color=palette["subtext"],
        )
    )

    note = _label(
        "الكمية القياسية تستخدم تلقائيًا عند إيقاف الإدخال الديناميكي. "
        "عند تفعيله، تصبح الكمية قيمة افتراضية مرجعية ويطلب النظام "
        "من الكاشير إدخال الكمية الفعلية عند البيع. "
        "الكمية تكون بوحدة قياس المادة الخام.",
        win,
        color=palette["subtext"],
    )
    note.setWordWrap(True)

    layout.addWidget(note)

    footer = QHBoxLayout()
    footer.addStretch(1)

    result: dict[str, Any] = {}

    def save() -> None:
        if product.currentData() is None:
            _message(
                "warning",
                "بيانات مطلوبة",
                "اختر المنتج النهائي.",
                win,
            )
            return

        if material.currentData() is None:
            _message(
                "warning",
                "بيانات مطلوبة",
                "اختر المادة الخام.",
                win,
            )
            return

        try:
            qty = Decimal(quantity.text().strip())

            if (
                not qty.is_finite()
                or qty <= 0
                or qty.as_tuple().exponent < -6
            ):
                raise InvalidOperation

        except (InvalidOperation, ValueError):
            _message(
                "warning",
                "كمية غير صحيحة",
                "أدخل كمية أكبر من صفر وبحد أقصى 6 منازل عشرية.",
                win,
            )
            return

        result.update({
            "product_id": int(product.currentData()),
            "raw_material_id": int(material.currentData()),
            "quantity": str(qty),

            # ProductBOMService converts this to 0 or 1.
            "dynamic_entry": dynamic_entry.isChecked(),
        })

        win.accept()

    footer.addWidget(
        _button(win, "حفظ", save, kind="success", width=100)
    )

    footer.addWidget(
        _button(win, "إلغاء", win.reject, kind="muted", width=100)
    )

    layout.addLayout(footer)

    return result if win.exec() == QDialog.Accepted else None


def open_product_bom_window(parent: QWidget | None = None, on_change: Callable | None = None):
    """Open BOM CRUD screen using ProductBOMService directly."""
    palette = _colors()
    win = QDialog(parent)
    win.setWindowTitle("تركيبات المنتجات — قائمة المواد (BOM)")
    win.resize(1000, 500)
    win.setMinimumSize(850, 520)
    win.setLayoutDirection(Qt.RightToLeft)
    win.setAttribute(Qt.WA_DeleteOnClose, True)
    win.setStyleSheet(f"QDialog {{ background: {palette['bg']}; color: {palette['text']}; }}")

    layout = QVBoxLayout(win)
    layout.addWidget(_label("تركيبات المنتجات (BOM)", win, bold=True))

    toolbar_widget = QWidget(win)
    toolbar = QHBoxLayout(toolbar_widget)
    toolbar.setContentsMargins(0, 4, 0, 4)
    product_filter = _combo(toolbar_widget, _product_choices(), placeholder="كل المنتجات النهائية")
    product_filter.setMinimumWidth(280)
    toolbar.addWidget(_label("تصفية حسب المنتج:", toolbar_widget))
    toolbar.addWidget(product_filter)
    count = _label("", toolbar_widget, color=palette["subtext"])
    toolbar.addWidget(count)
    toolbar.addStretch(1)
    layout.addWidget(toolbar_widget)

    table = QTableWidget(0, 11, win)

    table.setHorizontalHeaderLabels([
        "معرف السطر",
        "المنتج النهائي",
        "المادة الخام",
        "الكمية القياسية",
        "وحدة المادة",
        "تكلفة الوحدة",
        "تكلفة المكون",
        "ربح الوحدة",
        "ربح المكون",
        "التكلفة + الربح",
        "إدخال ديناميكي",
    ])

    _style_table(table)
    layout.addWidget(table, 1)

    footer = QHBoxLayout()
    add_btn = _button(win, "إضافة مكون", kind="success")
    edit_btn = _button(win, "تعديل المحدد")
    delete_btn = _button(win, "حذف المحدد", kind="danger")
    refresh_btn = _button(win, "تحديث", kind="muted")
    close_btn = _button(win, "إغلاق", kind="muted")
    footer.addWidget(add_btn)
    footer.addWidget(edit_btn)
    footer.addWidget(delete_btn)
    footer.addWidget(refresh_btn)
    footer.addStretch(1)
    footer.addWidget(close_btn)
    layout.addLayout(footer)

    def selected_id() -> int | None:
        row = table.currentRow()
        if row < 0:
            return None
        item = table.item(row, 0)
        try:
            return int(item.text()) if item else None
        except ValueError:
            return None

    def refresh() -> None:
        try:
            product_id = product_filter.currentData()

            rows = (
                product_bom_service.get_all(product_id=int(product_id))
                if product_id is not None
                else product_bom_service.get_all()
            )

        except Exception as exc:
            _message(
                "error",
                "تعذر تحميل تركيبات المنتجات",
                str(exc),
                win,
            )
            return

        table.setRowCount(0)

        for record in rows:
            row_index = table.rowCount()
            table.insertRow(row_index)

            values = [
                record.get("id"),
                record.get("product_name"),
                record.get("raw_material_name"),

                record.get("quantity"),
                record.get("unit_symbol") or record.get("unit_name"),

                # These monetary values are already converted by ProductBOMService.
                record.get("unit_cost"),
                record.get("line_material_cost"),

                record.get("unit_profit"),
                record.get("line_profit"),
                record.get("line_bom_amount"),

                "مطلوب عند البيع"
                if record.get("dynamic_entry")
                else "ثابت",
            ]

            for column, value in enumerate(values):
                item = QTableWidgetItem(
                    "" if value is None else str(value)
                )

                item.setTextAlignment(Qt.AlignCenter)

                if column == 10 and record.get("dynamic_entry"):
                    item.setForeground(Qt.darkGreen if not is_dark() else Qt.green)

                table.setItem(row_index, column, item)

        count.setText(f"عدد المكونات: {len(rows)}")

    def add_line() -> None:
        values = _bom_line_form(win)
        if values is None:
            return
        try:
            product_bom_service.create(values)
        except Exception as exc:
            _message("error", "تعذر إضافة المكون", str(exc), win)
            return
        if values["product_id"] == product_filter.currentData() or product_filter.currentData() is None:
            refresh()
        else:
            # A newly added line may belong to another product than the current filter.
            product_filter.setCurrentIndex(product_filter.findData(values["product_id"]))
            refresh()
        if on_change:
            on_change()
        _message("info", "تم", "تمت إضافة المكون إلى تركيبة المنتج.", win)

    def edit_line() -> None:
        line_id = selected_id()
        if line_id is None:
            _message("warning", "تنبيه", "اختر مكونًا من الجدول أولًا.", win)
            return
        try:
            record = product_bom_service.get_by_id(line_id)
            if not record:
                _message("error", "غير موجود", "لم يتم العثور على سطر التركيبة.", win)
                refresh()
                return
            values = _bom_line_form(win, record)
            if values is None:
                return
            if not product_bom_service.update(line_id, values):
                raise ValueError("لم يتم العثور على سطر التركيبة المطلوب تعديله.")
        except Exception as exc:
            _message("error", "تعذر تعديل المكون", str(exc), win)
            return
        if product_filter.currentData() != values["product_id"]:
            index = product_filter.findData(values["product_id"])
            product_filter.setCurrentIndex(index if index >= 0 else 0)
        refresh()
        if on_change:
            on_change()
        _message("info", "تم", "تم تحديث تركيبة المنتج بنجاح.", win)

    def delete_line() -> None:
        line_id = selected_id()
        if line_id is None:
            _message("warning", "تنبيه", "اختر مكونًا من الجدول أولًا.", win)
            return
        if not _confirm("تأكيد الحذف", "هل تريد حذف هذا المكون من تركيبة المنتج؟", win):
            return
        try:
            if not product_bom_service.delete(line_id):
                raise ValueError("لم يتم العثور على سطر التركيبة.")
        except Exception as exc:
            _message("error", "تعذر حذف المكون", str(exc), win)
            return
        refresh()
        if on_change:
            on_change()
        _message("info", "تم", "تم حذف المكون من تركيبة المنتج.", win)

    add_btn.clicked.connect(add_line)
    edit_btn.clicked.connect(edit_line)
    delete_btn.clicked.connect(delete_line)
    refresh_btn.clicked.connect(refresh)
    close_btn.clicked.connect(win.accept)
    product_filter.currentIndexChanged.connect(refresh)
    table.doubleClicked.connect(lambda _index: edit_line())
    refresh()
    win.show()
    return win
